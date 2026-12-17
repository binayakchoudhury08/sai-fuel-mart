"""Bank statements and POS / UPI settlements.
Upload the bank's statement (Excel or CSV, as downloaded from net banking). Each line is matched with what
the books expect: digital collections of a day settling a day or two later, party payments by bank transfer
or cheque, vendor payments, cash deposits and bank charges. What is left unmatched is what needs a look."""
import csv
import hashlib
import io
import re
from collections import OrderedDict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from .. import db
from ..books import norm
from ..security import audit, claim_form_token, current_user, login_required
from ..util import ZERO, UserError, clean, inr, parse_date
from ._common import go_back, int_arg, period

bp = Blueprint("bank", __name__)
MATCH_KINDS = OrderedDict([("collection", "Digital collection settled"), ("party_payment", "Party payment"),
                           ("vendor_payment", "Vendor payment"), ("cash_deposit", "Cash deposited"),
                           ("charges", "Bank / MDR charges"), ("other", "Other (explained)")])
DEFAULT_WORDS = {"phonepe": "PHONEPE", "card": "CARD SETTL,POS,MERCH", "hp pay": "HPPAY,HP PAY,HPCL",
                 "fleet": "FLEET,HPCL", "upi": "UPI"}


# ------------------------------------------------------------------ reading a statement
def _dec(v):
    if v is None:
        return ZERO
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v)).quantize(Decimal("0.01"))
    s = str(v).replace(",", "").replace("₹", "").replace("INR", "").strip()
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()").replace("Cr", "").replace("CR", "").replace("Dr", "").replace("DR", "").strip()
    if s in ("", "-", "--"):
        return ZERO
    try:
        d = Decimal(s).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None
    return -d if neg else d


def _date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v or "").strip()
    if not s:
        return None
    s = s.split(" ")[0] if re.match(r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}\s", s) else s
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y", "%Y-%m-%d", "%d-%b-%Y", "%d %b %Y",
                "%d-%b-%y", "%d %b %y", "%d/%b/%Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def _rows_from_file(fs):
    name = (fs.filename or "").lower()
    data = fs.read()
    if not data:
        raise UserError("The file is empty.")
    if name.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb.active
        return [list(r) for r in ws.iter_rows(values_only=True)]
    if name.endswith(".xls"):
        raise UserError("Old .xls files can't be read. Open it in Excel and save it as .xlsx (or download CSV).")
    text = data.decode("utf-8-sig", errors="replace")
    return [r for r in csv.reader(io.StringIO(text))]


def parse_statement(rows):
    """Find the header row, then read date / narration / reference / debit / credit / balance."""
    def low(c):
        return str(c or "").strip().lower()
    head_i, cols = None, {}
    for i, r in enumerate(rows[:40]):
        cells = [low(c) for c in r]
        if any("date" in c for c in cells) and any(k in c for c in cells for k in ("debit", "withdraw", "credit", "deposit",
                                                                                  "amount")):
            head_i = i
            for j, c in enumerate(cells):
                if "date" in c and "value" not in c and "date" not in cols:
                    cols["date"] = j
                elif "value" in c and "date" in c:
                    cols.setdefault("vdate", j)
                elif any(k in c for k in ("narration", "description", "particular", "remark", "details")):
                    cols.setdefault("narr", j)
                elif any(k in c for k in ("ref", "chq", "cheque", "utr")):
                    cols.setdefault("ref", j)
                elif any(k in c for k in ("withdraw", "debit")) or c in ("dr", "dr amount"):
                    cols.setdefault("debit", j)
                elif any(k in c for k in ("deposit", "credit")) or c in ("cr", "cr amount"):
                    cols.setdefault("credit", j)
                elif "balance" in c:
                    cols.setdefault("bal", j)
                elif "amount" in c:
                    cols.setdefault("amount", j)
                elif c in ("type", "cr/dr", "dr/cr", "txn type"):
                    cols.setdefault("type", j)
            break
    if head_i is None or "date" not in cols or not ({"debit", "credit"} <= set(cols) or "amount" in cols):
        raise UserError("Could not find the Date / Debit / Credit columns in this file. Download the statement as "
                        "Excel or CSV from net banking and upload that file as it is.")
    out = []
    for r in rows[head_i + 1:]:
        if not r or all(c in (None, "") for c in r):
            continue
        def g(k):
            j = cols.get(k)
            return r[j] if j is not None and j < len(r) else None
        d = _date(g("date"))
        if not d:
            continue
        if "amount" in cols and not ({"debit", "credit"} <= set(cols)):
            amt = _dec(g("amount")) or ZERO
            t = low(g("type"))
            dr = abs(amt) if (t.startswith("d") or amt < 0) else ZERO
            cr = abs(amt) if not dr else ZERO
        else:
            dr, cr = abs(_dec(g("debit")) or ZERO), abs(_dec(g("credit")) or ZERO)
        if dr == 0 and cr == 0:
            continue
        out.append({"date": d, "narr": clean(str(g("narr") or ""), 300), "ref": clean(str(g("ref") or ""), 60),
                    "debit": dr, "credit": cr, "bal": _dec(g("bal")) if g("bal") not in (None, "") else None})
    if not out:
        raise UserError("No transactions found under the header row.")
    return out


# ------------------------------------------------------------------ matching
def _words(mode):
    w = (mode["match_words"] or "").strip()
    if not w:
        n = mode["name"].lower()
        w = next((v for k, v in DEFAULT_WORDS.items() if k in n), "")
    return [norm(x) for x in w.split(",") if x.strip()]


def auto_match(cur, account_id, start, end):
    """Match unmatched lines of one account between start and end. Returns how many were matched."""
    cur.execute("""SELECT * FROM bank_lines WHERE account_id=%s AND match_kind IS NULL AND txn_date BETWEEN %s AND %s
                   ORDER BY txn_date, id FOR UPDATE""", (account_id, start, end))
    lines = [dict(r) for r in cur.fetchall()]
    if not lines:
        return 0
    cur.execute("SELECT match_ref FROM bank_lines WHERE match_ref IS NOT NULL")
    used = {r["match_ref"] for r in cur.fetchall()}
    cur.execute("SELECT * FROM collection_modes")
    modes = {m["id"]: m for m in cur.fetchall()}
    cur.execute("""SELECT business_date, mode_id, amount FROM day_collections WHERE amount > 0
                   AND business_date BETWEEN %s AND %s""", (start - timedelta(days=7), end))
    colls = cur.fetchall()
    cur.execute("""SELECT t.id, t.business_date, t.credit, t.reference, p.name FROM party_txns t JOIN parties p ON p.id=t.party_id
                   WHERE t.kind='payment' AND NOT t.voided AND t.pay_mode IN ('Bank transfer','Cheque')
                   AND t.business_date BETWEEN %s AND %s""", (start - timedelta(days=10), end))
    pays = cur.fetchall()
    cur.execute("""SELECT t.id, t.business_date, t.debit, t.reference, v.name FROM vendor_txns t JOIN vendors v ON v.id=t.vendor_id
                   WHERE t.kind='payment' AND NOT t.voided AND t.pay_mode IN ('Bank transfer','Cheque','UPI')
                   AND t.business_date BETWEEN %s AND %s""", (start - timedelta(days=10), end + timedelta(days=3)))
    vpays = cur.fetchall()
    n = 0

    def put(line, kind, ref, note):
        nonlocal n
        cur.execute("""UPDATE bank_lines SET match_kind=%s, match_ref=%s, match_note=%s, matched_by='auto', matched_at=NOW()
                       WHERE id=%s""", (kind, ref, note, line["id"]))
        used.add(ref)
        n += 1

    for ln in lines:
        txt = norm(ln["narration"] + " " + ln["reference"])
        amt = Decimal(ln["credit"]) or Decimal(ln["debit"])
        if ln["credit"] > 0:
            # 1. a party's bank payment: same amount, within 10 days after it was booked; reference seen in the narration wins
            cands = [p for p in pays if Decimal(p["credit"]) == amt and f"pp:{p['id']}" not in used
                     and 0 <= (ln["txn_date"] - p["business_date"]).days <= 10]
            cands.sort(key=lambda p: (0 if p["reference"] and norm(p["reference"]) in txt else 1,
                                      abs((ln["txn_date"] - p["business_date"]).days)))
            if cands and (len(cands) == 1 or (cands[0]["reference"] and norm(cands[0]["reference"]) in txt)):
                p = cands[0]
                put(ln, "party_payment", f"pp:{p['id']}", f"{p['name']} {p['business_date']:%d %b}")
                continue
            # 2. a day's digital collection settling (net of charges up to 3%)
            best = None
            for c in colls:
                m = modes.get(c["mode_id"])
                key = f"col:{c['business_date']}:{c['mode_id']}"
                if not m or key in used:
                    continue
                lag = (ln["txn_date"] - c["business_date"]).days
                if not (0 <= lag <= int(m["settle_days"] or 1) + 3):
                    continue
                want = Decimal(c["amount"])
                if not (want * Decimal("0.97") <= amt <= want):
                    continue
                words = _words(m)
                if words and not any(w in txt for w in words):
                    continue
                score = (want - amt, abs(lag - int(m["settle_days"] or 1)))
                if best is None or score < best[0]:
                    best = (score, c, m, key)
            if best:
                _, c, m, key = best
                fee = Decimal(c["amount"]) - amt
                put(ln, "collection", key, f"{m['name']} of {c['business_date']:%d %b}"
                    + (f" · charges {inr(fee)}" if fee else ""))
                continue
            if re.search(r"\b(cash dep|by cash|cash deposit|csh dep)", txt):
                put(ln, "cash_deposit", f"cd:{ln['id']}", "Cash deposit")
                continue
        else:
            cands = [v for v in vpays if Decimal(v["debit"]) == amt and f"vp:{v['id']}" not in used
                     and -3 <= (ln["txn_date"] - v["business_date"]).days <= 10]
            if len(cands) == 1:
                v = cands[0]
                put(ln, "vendor_payment", f"vp:{v['id']}", f"{v['name']} {v['business_date']:%d %b}")
                continue
            if amt <= 5000 and re.search(r"\b(charge|chrg|chgs|mdr|sms|gst|commission|fee)", txt):
                put(ln, "charges", f"ch:{ln['id']}", "Bank charges")
                continue
    return n


# ------------------------------------------------------------------ pages
@bp.route("/bank")
@login_required("bank")
def index():
    start, end = period(30)
    acc = int_arg("account", request.args)
    show = request.args.get("show") or "open"
    with db.tx() as cur:
        cur.execute("SELECT * FROM bank_accounts ORDER BY active DESC, id")
        accounts = cur.fetchall()
        if not acc and accounts:
            acc = accounts[0]["id"]
        where = "account_id=%s AND txn_date BETWEEN %s AND %s"
        if show == "open":
            where += " AND match_kind IS NULL"
        cur.execute(f"SELECT * FROM bank_lines WHERE {where} ORDER BY txn_date DESC, id DESC LIMIT 600", (acc, start, end))
        lines = cur.fetchall()
        cur.execute("""SELECT COUNT(*) AS n, COUNT(*) FILTER (WHERE match_kind IS NULL) AS open,
                              COALESCE(SUM(credit),0) AS cr, COALESCE(SUM(debit),0) AS dr,
                              COALESCE(SUM(credit) FILTER (WHERE match_kind IS NULL),0) AS open_cr,
                              COALESCE(SUM(debit) FILTER (WHERE match_kind IS NULL),0) AS open_dr
                       FROM bank_lines WHERE account_id=%s AND txn_date BETWEEN %s AND %s""", (acc, start, end))
        stats = cur.fetchone()
        cur.execute("SELECT * FROM bank_uploads WHERE account_id=%s ORDER BY id DESC LIMIT 8", (acc,))
        uploads = cur.fetchall()
        cur.execute("SELECT * FROM collection_modes WHERE active ORDER BY sort, name")
        modes = cur.fetchall()
        settle = settlement(cur, start, end)
    return render_template("books/bank.html", accounts=accounts, acc=acc, lines=lines, stats=stats, uploads=uploads,
                           start=start, end=end, show=show, KINDS=MATCH_KINDS, modes=modes, settle=settle,
                           words={m["id"]: ", ".join(_words(m)).upper() for m in modes})


def settlement(cur, start, end):
    """POS / UPI settlement: what each digital mode collected per day vs what reached the bank."""
    cur.execute("""SELECT dc.business_date, dc.mode_id, cm.name, dc.amount FROM day_collections dc
                   JOIN collection_modes cm ON cm.id=dc.mode_id
                   WHERE dc.amount > 0 AND dc.business_date BETWEEN %s AND %s ORDER BY dc.business_date DESC, cm.sort""",
                (start, end))
    rows = [dict(r) for r in cur.fetchall()]
    cur.execute("""SELECT match_ref, SUM(credit) AS got, MIN(txn_date) AS on_date FROM bank_lines
                   WHERE match_kind='collection' GROUP BY match_ref""")
    got = {r["match_ref"]: r for r in cur.fetchall()}
    tot = {"collected": ZERO, "settled": ZERO, "charges": ZERO, "pending": ZERO}
    for r in rows:
        g = got.get(f"col:{r['business_date']}:{r['mode_id']}")
        r["settled"] = Decimal(g["got"]) if g else ZERO
        r["on"] = g["on_date"] if g else None
        r["charges"] = (Decimal(r["amount"]) - r["settled"]) if g else ZERO
        r["pending"] = ZERO if g else Decimal(r["amount"])
        tot["collected"] += Decimal(r["amount"])
        tot["settled"] += r["settled"]
        tot["charges"] += r["charges"]
        tot["pending"] += r["pending"]
    return {"rows": rows, "tot": tot}


@bp.route("/bank/account", methods=["POST"])
@login_required("bank")
def save_account():
    name = clean(request.form.get("name"), 60)
    if not name:
        raise UserError("Name the account (e.g. SBI current account).")
    aid = int_arg("id")
    with db.tx() as cur:
        claim_form_token(cur)
        last4 = "".join(ch for ch in request.form.get("acc_last4", "") if ch.isdigit())[-4:]
        if aid:
            cur.execute("UPDATE bank_accounts SET name=%s, acc_last4=%s, active=%s WHERE id=%s",
                        (name, last4, request.form.get("active", "1") == "1", aid))
        else:
            cur.execute("INSERT INTO bank_accounts (name, acc_last4) VALUES (%s,%s) RETURNING id", (name, last4))
            aid = cur.fetchone()["id"]
        audit(cur, "update", "bank_account", aid, f"Bank account {name}")
    flash("Account saved.", "success")
    return redirect(url_for("bank.index", account=aid))


@bp.route("/bank/upload", methods=["POST"])
@login_required("bank")
def upload():
    acc = int_arg("account_id")
    fs = request.files.get("file")
    if not fs or not fs.filename:
        raise UserError("Choose the statement file.")
    rows = parse_statement(_rows_from_file(fs))
    added = 0
    with db.tx() as cur:
        cur.execute("SELECT * FROM bank_accounts WHERE id=%s", (acc,))
        a = cur.fetchone()
        if not a:
            raise UserError("Choose the bank account.")
        cur.execute("""INSERT INTO bank_uploads (account_id, file_name, created_by) VALUES (%s,%s,%s) RETURNING id""",
                    (acc, clean(fs.filename, 120), current_user()["username"]))
        uid = cur.fetchone()["id"]
        seen = {}
        for r in rows:
            base = f"{r['date']}|{r['narr']}|{r['ref']}|{r['debit']}|{r['credit']}|{r['bal']}"
            seen[base] = seen.get(base, 0) + 1
            fp = hashlib.sha1(f"{base}|{seen[base]}".encode()).hexdigest()
            cur.execute("""INSERT INTO bank_lines (account_id, upload_id, txn_date, narration, reference, debit, credit, balance,
                             fingerprint) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (account_id, fingerprint) DO NOTHING
                           RETURNING id""", (acc, uid, r["date"], r["narr"], r["ref"], r["debit"], r["credit"], r["bal"], fp))
            if cur.fetchone():
                added += 1
        lo, hi = min(r["date"] for r in rows), max(r["date"] for r in rows)
        cur.execute("UPDATE bank_uploads SET rows=%s, date_from=%s, date_to=%s WHERE id=%s", (added, lo, hi, uid))
        matched = auto_match(cur, acc, lo, hi)
        audit(cur, "create", "bank_upload", uid, f"Bank statement {fs.filename}: {added} new lines, {matched} matched")
    flash(f"{added} new line(s) read ({len(rows) - added} already there). {matched} matched by themselves.", "success")
    return redirect(url_for("bank.index", account=acc, start=lo.isoformat(), end=hi.isoformat()))


@bp.route("/bank/rematch", methods=["POST"])
@login_required("bank")
def rematch():
    acc = int_arg("account_id")
    start = parse_date(request.form.get("start"))
    end = parse_date(request.form.get("end"))
    with db.tx() as cur:
        n = auto_match(cur, acc, start, end)
    flash(f"{n} more line(s) matched.", "success" if n else "info")
    return go_back(url_for("bank.index", account=acc))


@bp.route("/bank/line/<int:lid>", methods=["POST"])
@login_required("bank")
def mark(lid):
    kind = request.form.get("kind") or ""
    note = clean(request.form.get("note"), 200)
    with db.tx() as cur:
        cur.execute("SELECT * FROM bank_lines WHERE id=%s FOR UPDATE", (lid,))
        ln = cur.fetchone()
        if not ln:
            abort(404)
        if kind == "clear":
            cur.execute("UPDATE bank_lines SET match_kind=NULL, match_ref=NULL, match_note='', matched_by=NULL, matched_at=NULL "
                        "WHERE id=%s", (lid,))
            msg = "Match removed."
        else:
            if kind not in MATCH_KINDS:
                raise UserError("Choose what this line is.")
            ref = f"m:{lid}"
            if kind == "collection":
                d = parse_date(request.form.get("col_date"), "Collection date")
                mid = int_arg("mode_id")
                ref = f"col:{d}:{mid}"
                cur.execute("SELECT 1 FROM bank_lines WHERE match_ref=%s AND id<>%s", (ref, lid))
                if cur.fetchone() and not request.form.get("part"):
                    raise UserError("That day's collection is already matched to another line.")
            elif kind == "other" and not note:
                raise UserError("Write what this line is.")
            cur.execute("""UPDATE bank_lines SET match_kind=%s, match_ref=%s, match_note=%s, matched_by=%s, matched_at=NOW()
                           WHERE id=%s""", (kind, ref, note or MATCH_KINDS[kind], current_user()["username"], lid))
            msg = f"Marked as {MATCH_KINDS[kind]}."
        audit(cur, "update", "bank_line", lid, f"{msg} {ln['txn_date']} {ln['credit'] or ln['debit']}")
    flash(msg, "success")
    return go_back(url_for("bank.index", account=ln["account_id"]))


@bp.route("/bank/modes", methods=["POST"])
@login_required("bank")
def modes():
    with db.tx() as cur:
        cur.execute("SELECT id FROM collection_modes")
        for m in cur.fetchall():
            if f"days_{m['id']}" in request.form:
                try:
                    dd = max(0, min(15, int(request.form.get(f"days_{m['id']}") or 1)))
                except ValueError:
                    dd = 1
                cur.execute("UPDATE collection_modes SET settle_days=%s, match_words=%s WHERE id=%s",
                            (dd, clean(request.form.get(f"words_{m['id']}"), 200), m["id"]))
        audit(cur, "update", "collection_modes", "bank", "Settlement days / bank words")
    flash("Settlement settings saved.", "success")
    return go_back(url_for("bank.index"))
