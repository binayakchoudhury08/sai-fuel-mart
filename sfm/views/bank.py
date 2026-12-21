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
DEFAULT_WORDS = {"phonepe": "PHONEPE", "paytm": "PAYTM", "card": "CARD SETTL,POS,MERCH", "hp pay": "HPPAY,HP PAY",
                 "otp": "HPCL OTP,FLEET", "fleet": "FLEET", "bharatpe": "BHARATPE", "gpay": "GOOGLE PAY,GPAY"}
SETTLE_TO = OrderedDict([("bank", "Comes into the bank"), ("oil", "Adjusted in the oil company (HPCL) account"),
                         ("none", "Don't check")])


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
                cc = c.replace(" ", "")
                if cc in ("debit/credit", "credit/debit", "dr/cr", "cr/dr", "type", "txntype", "drcr", "crdr",
                          "transactiontype"):
                    cols.setdefault("type", j)
                    continue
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
            if not t and "amount" in cols and "type" not in cols:
                t = "dr" if amt < 0 else "cr"
            dr = abs(amt) if (t.startswith("d") or (not t and amt < 0)) else ZERO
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


# ------------------------------------------------------------------ digital receipts: auto reconcile
def _words(mode):
    w = (mode["match_words"] or "").strip()
    if not w:
        n = mode["name"].lower()
        w = next((v for k, v in DEFAULT_WORDS.items() if k in n), "")
    return [norm(x) for x in w.split(",") if x.strip()]


def mode_of(text, modes):
    """The collection mode whose narration words appear in a bank line (the longest word wins)."""
    t = norm(text)
    best = None
    for m in modes:
        for w in _words(m):
            if w and w in t and (best is None or len(w) > best[0]):
                best = (len(w), m)
    return best[1] if best else None


def _slack(want, m):
    """How far below the collection a settlement may be (charges) and how far either side (rounding)."""
    want = Decimal(want)
    fee = want * Decimal(m["fee_pct"] or 0) / 100
    r = max(Decimal("2"), (want * Decimal("0.001")).quantize(Decimal("0.01")))
    return fee, r


def _fits(want, got, m):
    fee, r = _slack(want, m)
    return want - fee - r <= got <= want + r


def reconcile_digital(cur, start, end, account_id=None):
    """Tie every unmatched bank credit that carries a mode's narration words to the day(s) it paid.
    Order of tries, for each mode: (1) one credit = one day, same amount to the rupee, (2) one credit = one day within
    charges, (3) two or three credits = one day (split settlements), (4) one credit = two or three days in a row
    (weekend / holiday batches). Earlier settlement lag counts first: same day, then the mode's usual days, then up to 4 more."""
    cur.execute("SELECT * FROM collection_modes WHERE active AND settle_to='bank' ORDER BY sort, id")
    modes = [m for m in cur.fetchall() if _words(m)]
    if not modes:
        return 0
    span = max(int(m["settle_days"] or 1) for m in modes) + 5
    q = """SELECT * FROM bank_lines WHERE match_kind IS NULL AND credit > 0 AND txn_date BETWEEN %s AND %s"""
    args = [start, end + timedelta(days=span)]
    if account_id:
        q += " AND account_id=%s"
        args.append(account_id)
    cur.execute(q + " ORDER BY txn_date, id FOR UPDATE", args)
    by_mode = {}
    for ln in cur.fetchall():
        m = mode_of(ln["narration"] + " " + ln["reference"], modes)
        if m:
            by_mode.setdefault(m["id"], []).append(dict(ln, credit=Decimal(ln["credit"])))
    cur.execute("""SELECT dc.business_date, dc.mode_id, dc.amount - COALESCE((SELECT SUM(k.amount) FROM bank_col_links k
                       WHERE k.business_date=dc.business_date AND k.mode_id=dc.mode_id), 0) AS left
                   FROM day_collections dc WHERE dc.amount > 0 AND dc.business_date BETWEEN %s AND %s
                   ORDER BY dc.business_date""", (start - timedelta(days=span), end))
    days = {}
    for r in cur.fetchall():
        if Decimal(r["left"]) > 1:
            days.setdefault(r["mode_id"], []).append({"d": r["business_date"], "want": Decimal(r["left"]), "done": False})
    n = 0
    for m in modes:
        lines, ds = by_mode.get(m["id"], []), days.get(m["id"], [])
        if not lines or not ds:
            continue
        sd = int(m["settle_days"] or 1)

        def window(d):
            return [ln for ln in lines if not ln.get("used") and 0 <= (ln["txn_date"] - d).days <= sd + 4]

        def lag_rank(ln, d):
            lag = (ln["txn_date"] - d).days
            return 0 if lag == 0 else (1 if lag == sd else 2 + lag)

        def link(day_list, line_list, how):
            nonlocal n
            total_want = sum((x["want"] for x in day_list), ZERO)
            for ln in line_list:
                ln["used"] = True
                for x in day_list:
                    share = (ln["credit"] * x["want"] / total_want).quantize(Decimal("0.01")) if len(day_list) > 1 else ln["credit"]
                    cur.execute("INSERT INTO bank_col_links (line_id, business_date, mode_id, amount) VALUES (%s,%s,%s,%s)",
                                (ln["id"], x["d"], m["id"], share))
                note = f"{m['name']} of " + " + ".join(f"{x['d']:%d %b}" for x in day_list) + \
                       (f" ({how})" if how else "")
                got = sum((y["credit"] for y in line_list), ZERO)
                fee = total_want - got
                if fee > 1:
                    note += f" · charges {inr(fee)}"
                cur.execute("""UPDATE bank_lines SET match_kind='collection', match_ref=%s, match_note=%s, matched_by='auto',
                               matched_at=NOW() WHERE id=%s""", (f"col:{ln['id']}", note, ln["id"]))
                n += 1
            for x in day_list:
                x["done"] = True

        # 1 + 2: one credit for one day — exact first, then within charges
        for exact in (True, False):
            for x in ds:
                if x["done"]:
                    continue
                c = [ln for ln in window(x["d"]) if (abs(ln["credit"] - x["want"]) <= 1 if exact else _fits(x["want"], ln["credit"], m))]
                if c:
                    c.sort(key=lambda ln: (lag_rank(ln, x["d"]), abs(ln["credit"] - x["want"])))
                    link([x], [c[0]], "")
        # 3: several credits for one day
        from itertools import combinations
        for x in ds:
            if x["done"]:
                continue
            w = sorted(window(x["d"]), key=lambda ln: lag_rank(ln, x["d"]))[:10]
            hit = None
            for k in (2, 3):
                for combo in combinations(w, k):
                    if _fits(x["want"], sum((ln["credit"] for ln in combo), ZERO), m):
                        hit = combo
                        break
                if hit:
                    break
            if hit:
                link([x], list(hit), f"in {len(hit)} parts")
        # 4: one credit for two or three days in a row
        open_days = [x for x in ds if not x["done"]]
        for i, x in enumerate(open_days):
            if x["done"]:
                continue
            for k in (2, 3):
                group = open_days[i:i + k]
                if len(group) < k or any(g["done"] for g in group) or (group[-1]["d"] - group[0]["d"]).days != k - 1:
                    continue
                want = sum((g["want"] for g in group), ZERO)
                c = [ln for ln in window(group[-1]["d"]) if _fits(want, ln["credit"], m)]
                if c:
                    c.sort(key=lambda ln: (lag_rank(ln, group[-1]["d"]), abs(ln["credit"] - want)))
                    link(group, [c[0]], f"{k} days together")
                    break
    return n


def auto_match(cur, account_id, start, end):
    """Digital receipts first, then party / vendor bank payments, cash deposits and charges."""
    n = reconcile_digital(cur, start, end, account_id)
    cur.execute("""SELECT * FROM bank_lines WHERE account_id=%s AND match_kind IS NULL AND txn_date BETWEEN %s AND %s
                   ORDER BY txn_date, id FOR UPDATE""", (account_id, start, end))
    lines = [dict(r) for r in cur.fetchall()]
    if not lines:
        return n
    cur.execute("SELECT match_ref FROM bank_lines WHERE match_ref IS NOT NULL")
    used = {r["match_ref"] for r in cur.fetchall()}
    cur.execute("""SELECT t.id, t.business_date, t.credit, t.reference, p.name FROM party_txns t JOIN parties p ON p.id=t.party_id
                   WHERE t.kind='payment' AND NOT t.voided AND t.pay_mode IN ('Bank transfer','Cheque')
                   AND t.business_date BETWEEN %s AND %s""", (start - timedelta(days=10), end))
    pays = cur.fetchall()
    cur.execute("""SELECT t.id, t.business_date, t.debit, t.reference, v.name FROM vendor_txns t JOIN vendors v ON v.id=t.vendor_id
                   WHERE t.kind='payment' AND NOT t.voided AND t.pay_mode IN ('Bank transfer','Cheque','UPI')
                   AND t.business_date BETWEEN %s AND %s""", (start - timedelta(days=10), end + timedelta(days=3)))
    vpays = cur.fetchall()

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
            cands = [p for p in pays if Decimal(p["credit"]) == amt and f"pp:{p['id']}" not in used
                     and 0 <= (ln["txn_date"] - p["business_date"]).days <= 10]
            cands.sort(key=lambda p: (0 if p["reference"] and norm(p["reference"]) in txt else 1,
                                      abs((ln["txn_date"] - p["business_date"]).days)))
            if cands and (len(cands) == 1 or (cands[0]["reference"] and norm(cands[0]["reference"]) in txt)):
                p = cands[0]
                put(ln, "party_payment", f"pp:{p['id']}", f"{p['name']} {p['business_date']:%d %b}")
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
            if amt <= 5000 and re.search(r"\b(charge|chrg|chgs|mdr|sms|gst|commission|fee|int coll)", txt):
                put(ln, "charges", f"ch:{ln['id']}", "Bank charges")
                continue
    return n


def settlement(cur, start, end, mode_ids=None):
    """Our digital collection of each day vs what reached the bank for it."""
    cur.execute("SELECT * FROM collection_modes WHERE active ORDER BY sort, id")
    modes = [m for m in cur.fetchall() if m["settle_to"] != "none"]
    if mode_ids:
        modes = [m for m in modes if m["id"] in mode_ids]
    mids = [m["id"] for m in modes] or [0]
    cur.execute("""SELECT business_date, mode_id, amount FROM day_collections
                   WHERE amount > 0 AND business_date BETWEEN %s AND %s AND mode_id = ANY(%s)""", (start, end, mids))
    col = {(r["business_date"], r["mode_id"]): Decimal(r["amount"]) for r in cur.fetchall()}
    cur.execute("""SELECT k.business_date, k.mode_id, SUM(k.amount) AS got, ARRAY_AGG(DISTINCT l.txn_date) AS on_dates
                   FROM bank_col_links k JOIN bank_lines l ON l.id=k.line_id
                   WHERE k.business_date BETWEEN %s AND %s AND k.mode_id = ANY(%s) GROUP BY 1, 2""", (start, end, mids))
    got = {(r["business_date"], r["mode_id"]): r for r in cur.fetchall()}
    t = today_()
    dates = sorted({d for d, _ in col} | {d for d, _ in got}, reverse=True)
    rows, summary = [], {m["id"]: {"mode": m, "collected": ZERO, "settled": ZERO, "diff": ZERO, "ok": 0, "bad": 0, "wait": 0}
                         for m in modes}
    for d in dates:
        cells = {}
        for m in modes:
            want = col.get((d, m["id"]), ZERO)
            g = got.get((d, m["id"]))
            have = Decimal(g["got"]) if g else ZERO
            if not want and not have:
                continue
            c = {"want": want, "have": have, "on": sorted(g["on_dates"]) if g else [], "diff": want - have}
            if m["settle_to"] == "oil":
                c["status"] = "oil"
            elif have and _fits(want, have, m):
                c["status"] = "ok"
            elif have and have < want:
                c["status"] = "short"
            elif have:
                c["status"] = "over"
            elif (t - d).days <= int(m["settle_days"] or 1) + 1:
                c["status"] = "wait"
            else:
                c["status"] = "missing"
            cells[m["id"]] = c
            s = summary[m["id"]]
            s["collected"] += want
            s["settled"] += have
            if m["settle_to"] == "bank":
                s["diff"] += want - have if c["status"] != "wait" else ZERO
                s["ok" if c["status"] == "ok" else ("wait" if c["status"] == "wait" else "bad")] += 1
        if cells:
            rows.append({"d": d, "cells": cells})
    if not mode_ids:     # nothing picked: show only the modes that had money in these dates
        busy = {mid for r in rows for mid in r["cells"]}
        modes = [m for m in modes if m["id"] in busy]
        summary = {k: v for k, v in summary.items() if k in busy}
    return {"modes": modes, "rows": rows, "summary": summary}


def today_():
    from ..util import today
    return today()


def side_by_side(cur, mode, start, end, account_id=None):
    """Website (Daily Closing) on the left, bank statement on the right, one row per day, for one mode."""
    cur.execute("""SELECT business_date, amount FROM day_collections WHERE mode_id=%s AND amount > 0
                   AND business_date BETWEEN %s AND %s""", (mode["id"], start, end))
    web = {r["business_date"]: Decimal(r["amount"]) for r in cur.fetchall()}
    cur.execute("""SELECT k.business_date, l.id, l.txn_date, l.credit, k.amount FROM bank_col_links k
                   JOIN bank_lines l ON l.id=k.line_id WHERE k.mode_id=%s AND k.business_date BETWEEN %s AND %s
                   ORDER BY l.txn_date, l.id""", (mode["id"], start, end))
    bank = {}
    for r in cur.fetchall():
        bank.setdefault(r["business_date"], []).append(r)
    rows = []
    t = today_()
    for d in sorted(set(web) | set(bank), reverse=True):
        w = web.get(d, ZERO)
        b = bank.get(d, [])
        got = sum((Decimal(x["amount"]) for x in b), ZERO)
        if mode["settle_to"] == "oil":
            st = "oil"
        elif b and _fits(w, got, mode):
            st = "ok"
        elif b:
            st = "diff"
        elif (t - d).days <= int(mode["settle_days"] or 1) + 1:
            st = "wait"
        else:
            st = "missing"
        rows.append({"d": d, "web": w, "bank": b, "got": got, "diff": got - w, "st": st})
    # bank credits of this mode tied to no day
    cur.execute("SELECT * FROM collection_modes WHERE active AND settle_to='bank'")
    allm = cur.fetchall()
    q = "SELECT * FROM bank_lines WHERE match_kind IS NULL AND credit > 0 AND txn_date BETWEEN %s AND %s"
    args = [start, end + timedelta(days=int(mode["settle_days"] or 1) + 4)]
    if account_id:
        q += " AND account_id=%s"
        args.append(account_id)
    cur.execute(q + " ORDER BY txn_date DESC", args)
    loose = []
    for ln in cur.fetchall():
        mm = mode_of(ln["narration"] + " " + ln["reference"], allm)
        if mm and mm["id"] == mode["id"]:
            loose.append(ln)
    tot = {"web": sum((r["web"] for r in rows), ZERO), "bank": sum((r["got"] for r in rows), ZERO)
           + sum((Decimal(x["credit"]) for x in loose), ZERO)}
    tot["diff"] = tot["bank"] - tot["web"]
    tot["ok"] = sum(1 for r in rows if r["st"] == "ok")
    tot["bad"] = sum(1 for r in rows if r["st"] in ("diff", "missing")) + len(loose)
    return {"rows": rows, "loose": loose, "tot": tot}


def running_check(cur, m, start, end, account_id):
    """Money in = money out, the way a settlement really works: PhonePe / Paytm cut their batches at their own times,
    so one website day rarely equals one bank credit. Add up everything collected on the website and everything that
    reached the bank, oldest first. Whatever was collected more than the usual days ago must be in the bank by now."""
    sd = int(m["settle_days"] or 1)
    fee = Decimal(m["fee_pct"] or 0) / 100
    cur.execute("SELECT MIN(txn_date) AS a, MAX(txn_date) AS b FROM bank_lines WHERE account_id=%s", (account_id,))
    cov = cur.fetchone()
    if not cov["a"]:
        return None
    s0 = max(start, cov["a"])                  # the statement starts here
    e0 = min(end, cov["b"])                    # … and ends here
    cur.execute("SELECT * FROM collection_modes WHERE active AND settle_to='bank'")
    allm = cur.fetchall()
    cur.execute("""SELECT * FROM bank_lines WHERE account_id=%s AND credit > 0 AND txn_date BETWEEN %s AND %s
                   AND (match_kind IS NULL OR match_kind='collection') ORDER BY txn_date, id""",
                (account_id, s0, min(cov["b"], e0 + timedelta(days=sd + 4))))
    credits = [ln for ln in cur.fetchall() if (mo := mode_of(ln["narration"] + " " + ln["reference"], allm)) and mo["id"] == m["id"]]
    # a credit on the statement's first days may pay for days before it: start the website side a little earlier
    cur.execute("""SELECT business_date AS d, amount FROM day_collections WHERE mode_id=%s AND amount > 0
                   AND business_date BETWEEN %s AND %s ORDER BY business_date""", (m["id"], s0 - timedelta(days=sd), e0))
    days = [(r["d"], Decimal(r["amount"])) for r in cur.fetchall()]
    web_total = sum((a for d, a in days if d >= s0), ZERO)
    if not credits:
        return {"mode": m, "state": "none", "web": web_total, "bank": ZERO, "rows": [], "gap": ZERO}
    bank_total = sum((Decimal(c["credit"]) for c in credits), ZERO)
    wd = dict(days)
    # compare like with like: website days s0 … (statement end − usual days) against bank credits s0 + usual days … end
    B = cov["b"] - timedelta(days=sd)
    web_w = sum((a for d, a in days if s0 <= d <= B), ZERO)
    bank_w = sum((Decimal(c["credit"]) for c in credits if s0 + timedelta(days=sd) <= c["txn_date"] <= cov["b"]), ZERO)
    gross = (bank_w / (1 - fee)).quantize(Decimal("0.01")) if fee else bank_w
    diff = gross - web_w                     # + bank more, − bank less
    # PhonePe / Paytm close their batches at their own time, so the first and last day can be split across two credits:
    # up to one day's collection at each end is not a real difference
    ends = [wd.get(s0 + timedelta(days=k), ZERO) for k in range(sd + 1)] + [wd.get(B - timedelta(days=k), ZERO) for k in range(sd + 1)]
    edge = max(ends) if ends else ZERO
    exact = Decimal("10")
    # running difference by bank date: collected up to (date − usual days) minus received up to date
    by_day = {}
    for c in credits:
        by_day.setdefault(c["txn_date"], ZERO)
        by_day[c["txn_date"]] += Decimal(c["credit"])
    rows, cb = [], ZERO
    for d in sorted({d for d, _ in days if d >= s0} | set(by_day)):
        cb += by_day.get(d, ZERO)
        cw = sum((a for dd, a in days if s0 <= dd <= d - timedelta(days=sd)), ZERO)
        rows.append({"d": d, "web": wd.get(d, ZERO), "bank": by_day.get(d, ZERO),
                     "pending": cw - cb if d >= s0 + timedelta(days=sd) else None})
    # if it is a real difference: where does the running difference step up / down and stay there?
    gap_from = None
    if abs(diff) > edge:
        series = [(r["d"], r["pending"]) for r in rows if s0 + timedelta(days=sd) <= r["d"] <= cov["b"]]
        best = None
        for i in range(2, len(series) - 1):
            before = sum(v for _, v in series[:i]) / i
            after = sum(v for _, v in series[i:]) / (len(series) - i)
            jump = after - before
            if (diff < 0) == (jump > 0) and (best is None or abs(jump) > best[0]):
                best = (abs(jump), series[i][0])
        gap_from = best[1] - timedelta(days=sd) if best else None
    if abs(diff) <= exact:
        state = "ok"
    elif abs(diff) <= edge:
        state = "near"
    else:
        state = "short" if diff < 0 else "extra"
    return {"mode": m, "state": state, "web": web_total, "bank": bank_total, "rows": list(reversed(rows)),
            "web_w": web_w, "bank_w": bank_w, "diff": diff, "edge": edge, "from": s0, "to": B, "bank_from": s0 + timedelta(days=sd),
            "bank_to": cov["b"], "sd": sd, "gap_from": gap_from, "credits": len(credits)}


def day_problems(cur, modes, start, end, account_id):
    """The one-glance answer: is every digital day in the bank? Problems in plain words, oldest first."""
    probs, ok, wait, days = [], 0, 0, set()
    for m in modes:
        r = side_by_side(cur, m, start, end, account_id)
        for row in r["rows"]:
            days.add(row["d"])
            on = ", ".join(f"{x['txn_date']:%d %b}" for x in row["bank"])
            if row["st"] == "ok":
                ok += 1
            elif row["st"] == "wait":
                wait += 1
            elif row["st"] == "diff":
                less = row["diff"] < 0
                probs.append({"d": row["d"], "mode": m, "kind": "diff", "web": row["web"], "bank": row["got"],
                              "text": f"Website {inr(row['web'])}, bank {inr(row['got'])} (on {on}) — {inr(abs(row['diff']))} "
                                      f"{'less' if less else 'more'} in the bank.",
                              "hint": f"Check the {m['name']} amount typed in Daily Closing for this day."})
            elif row["st"] == "missing":
                probs.append({"d": row["d"], "mode": m, "kind": "missing", "web": row["web"],
                              "text": f"Website {inr(row['web'])} — not found in the bank.",
                              "hint": "Not settled yet, or settled in a credit that does not match. See “Only in bank” below."})
        for ln in r["loose"]:
            probs.append({"d": ln["txn_date"], "mode": m, "kind": "loose", "line": ln, "bank": Decimal(ln["credit"]),
                          "text": f"Bank credit {inr(ln['credit'])} on {ln['txn_date']:%d %b} matches no day on the website.",
                          "hint": "Tie it to the day it was collected."})
    # pair a day "not in bank" with a near-same bank credit a few days later: most likely the same money, typed differently
    for p in [x for x in probs if x["kind"] == "missing"]:
        sd = int(p["mode"]["settle_days"] or 1)
        near = [q for q in probs if q["kind"] == "loose" and q["mode"]["id"] == p["mode"]["id"] and not q.get("paired")
                and 0 <= (q["d"] - p["d"]).days <= sd + 4 and abs(q["bank"] - p["web"]) <= p["web"] * Decimal("0.05")]
        if near:
            near.sort(key=lambda q: (abs(q["bank"] - p["web"]), (q["d"] - p["d"]).days))
            q = near[0]
            q["paired"] = True
            diff = q["bank"] - p["web"]
            p.update(kind="pair", line=q["line"], bank=q["bank"],
                     text=f"Website {inr(p['web'])}, bank {inr(q['bank'])} on {q['d']:%d %b} — {inr(abs(diff))} "
                          f"{'less' if diff < 0 else 'more'} in the bank.",
                     hint="Looks like the same settlement with a different amount. Tie them, then correct the amount in "
                          "Daily Closing if the bank is right.")
    probs = [p for p in probs if not p.get("paired")]
    probs.sort(key=lambda p: (p["d"], p["mode"]["name"]))
    return {"probs": probs, "ok": ok, "wait": wait, "days": len(days), "modes": modes}




def day_wise(cur, m, start, end):
    """Most days of this mode settle as one exact amount → check day by day; otherwise check running totals."""
    cur.execute("""SELECT COUNT(*) AS n FROM day_collections WHERE mode_id=%s AND amount > 0
                   AND business_date BETWEEN %s AND %s""", (m["id"], start, end))
    n = cur.fetchone()["n"]
    cur.execute("""SELECT COUNT(DISTINCT business_date) AS k FROM bank_col_links WHERE mode_id=%s
                   AND business_date BETWEEN %s AND %s""", (m["id"], start, end))
    return n > 0 and cur.fetchone()["k"] >= n * 0.7


def check_all(cur, modes, start, end, account_id):
    """One answer per mode. Modes whose days settle one-to-one are checked day by day (a ₹500 slip on one day is
    found); modes whose batches cut across days are checked on running totals."""
    res = []
    for m in modes:
        if day_wise(cur, m, start, end):
            d = day_problems(cur, [m], start, end, account_id)
            res.append({"mode": m, "state": "days_ok" if not d["probs"] else "days", "probs": d["probs"], "okn": d["ok"],
                        "wait": d["wait"], "rows": []})
        else:
            r = running_check(cur, m, start, end, account_id)
            if r:
                res.append(r)
    probs = [r for r in res if r["state"] in ("short", "extra", "none", "days")]
    return {"res": res, "probs": probs, "modes": modes, "ok": len(res) - len(probs)}


# ------------------------------------------------------------------ pages
def _mode_filter(modes):
    raw = request.args.getlist("m")
    ids = {int(x) for x in raw if x.isdigit()}
    return ids or None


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
        cur.execute("SELECT * FROM collection_modes WHERE active ORDER BY sort, name")
        modes = cur.fetchall()
        sel = _mode_filter(modes)
        cur.execute("""SELECT * FROM bank_lines WHERE account_id=%s AND txn_date BETWEEN %s AND %s
                       ORDER BY txn_date DESC, id DESC LIMIT 1500""", (acc, start, end))
        all_lines = cur.fetchall()
        for ln in all_lines:
            mm = mode_of(ln["narration"] + " " + ln["reference"], [m for m in modes if m["settle_to"] == "bank"]) \
                if ln["credit"] else None
            ln["mode_id"] = mm["id"] if mm else None
        if show == "open":
            lines = [x for x in all_lines if not x["match_kind"]]
        elif show.startswith("m") and show[1:].isdigit():
            lines = [x for x in all_lines if x["mode_id"] == int(show[1:])]
        else:
            lines = all_lines
        cur.execute("""SELECT COUNT(*) AS n, COUNT(*) FILTER (WHERE match_kind IS NULL) AS open,
                              COALESCE(SUM(credit) FILTER (WHERE match_kind IS NULL),0) AS open_cr,
                              COALESCE(SUM(debit) FILTER (WHERE match_kind IS NULL),0) AS open_dr
                       FROM bank_lines WHERE account_id=%s AND txn_date BETWEEN %s AND %s""", (acc, start, end))
        stats = cur.fetchone()
        cur.execute("SELECT * FROM bank_uploads WHERE account_id=%s ORDER BY id DESC LIMIT 6", (acc,))
        uploads = cur.fetchall()
        settle = settlement(cur, start, end, sel)
        tabs = [m for m in modes if m["settle_to"] != "none"]
        cur.execute("""SELECT mode_id, COUNT(*) AS n FROM day_collections WHERE amount > 0 AND business_date BETWEEN %s AND %s
                       GROUP BY 1""", (start, end))
        busy = {r["mode_id"]: r["n"] for r in cur.fetchall()}
        tab = int_arg("mode", request.args) or next((m["id"] for m in tabs if busy.get(m["id"]) and m["settle_to"] == "bank"),
                                                     tabs[0]["id"] if tabs else 0)
        cur_mode = next((m for m in tabs if m["id"] == tab), None)
        sbs = side_by_side(cur, cur_mode, start, end, acc) if cur_mode else None
        verdict = check_all(cur, [m for m in tabs if m["settle_to"] == "bank" and busy.get(m["id"])], start, end, acc)
    extra = {}
    for ln in all_lines:
        if ln["mode_id"] and not ln["match_kind"] and (not sel or ln["mode_id"] in sel):
            extra.setdefault(ln["mode_id"], []).append(ln)
    return render_template("books/bank.html", accounts=accounts, acc=acc, lines=lines, stats=stats, uploads=uploads,
                           start=start, end=end, show=show, KINDS=MATCH_KINDS, modes=modes, settle=settle, sel=sel or set(),
                           extra=extra, SETTLE_TO=SETTLE_TO, words={m["id"]: ", ".join(_words(m)).upper() for m in modes},
                           mname={m["id"]: m["name"] for m in modes}, timedelta1=timedelta(days=1), tabs=tabs, tab=tab, cur_mode=cur_mode, sbs=sbs, busy=busy,
                           verdict=verdict)


@bp.route("/bank/account", methods=["POST"])
@login_required("bank")
def save_account():
    name = clean(request.form.get("name"), 60)
    if not name:
        raise UserError("Name the account (e.g. Axis current account).")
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
        matched = auto_match(cur, acc, lo - timedelta(days=10), hi)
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
        if request.form.get("fresh"):
            cur.execute("""DELETE FROM bank_col_links WHERE line_id IN (SELECT id FROM bank_lines WHERE account_id=%s
                           AND matched_by='auto' AND txn_date BETWEEN %s AND %s)""", (acc, start, end + timedelta(days=10)))
            cur.execute("""UPDATE bank_lines SET match_kind=NULL, match_ref=NULL, match_note='', matched_by=NULL, matched_at=NULL
                           WHERE account_id=%s AND matched_by='auto' AND txn_date BETWEEN %s AND %s""",
                        (acc, start, end + timedelta(days=10)))
        n = auto_match(cur, acc, start, end)
    flash(f"{n} line(s) matched.", "success" if n else "info")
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
        cur.execute("DELETE FROM bank_col_links WHERE line_id=%s", (lid,))
        if kind == "clear":
            cur.execute("UPDATE bank_lines SET match_kind=NULL, match_ref=NULL, match_note='', matched_by=NULL, matched_at=NULL "
                        "WHERE id=%s", (lid,))
            msg = "Match removed."
        else:
            if kind not in MATCH_KINDS:
                raise UserError("Choose what this line is.")
            ref = f"m:{lid}"
            if kind == "collection":
                if not ln["credit"]:
                    raise UserError("Only money coming in can be a digital collection.")
                mid = int_arg("mode_id")
                cur.execute("SELECT name FROM collection_modes WHERE id=%s", (mid,))
                mo = cur.fetchone()
                if not mo:
                    raise UserError("Choose the mode.")
                ds = sorted({parse_date(x, "Collection date") for x in request.form.getlist("col_date") if x})
                if not ds:
                    raise UserError("Choose the day it paid for.")
                cur.execute("SELECT business_date, amount FROM day_collections WHERE mode_id=%s AND business_date = ANY(%s)",
                            (mid, ds))
                w = {r["business_date"]: Decimal(r["amount"]) for r in cur.fetchall()}
                tot = sum(w.values(), ZERO) or Decimal(len(ds))
                for d in ds:
                    share = (Decimal(ln["credit"]) * (w.get(d, ZERO) or 1) / tot).quantize(Decimal("0.01")) if len(ds) > 1 \
                        else Decimal(ln["credit"])
                    cur.execute("INSERT INTO bank_col_links (line_id, business_date, mode_id, amount) VALUES (%s,%s,%s,%s)",
                                (lid, d, mid, share))
                ref = f"col:{lid}"
                note = note or f"{mo['name']} of " + " + ".join(f"{d:%d %b}" for d in ds)
            elif kind == "other" and not note:
                raise UserError("Write what this line is.")
            cur.execute("""UPDATE bank_lines SET match_kind=%s, match_ref=%s, match_note=%s, matched_by=%s, matched_at=NOW()
                           WHERE id=%s""", (kind, ref, note or MATCH_KINDS[kind], current_user()["username"], lid))
            msg = f"Marked as {MATCH_KINDS[kind]}."
        audit(cur, "update", "bank_line", lid, f"{msg} {ln['txn_date']} {ln['credit'] or ln['debit']}")
    flash(msg, "success")
    return go_back(url_for("bank.index", account=ln["account_id"]))


@bp.route("/bank/mode/<int:mid>/to", methods=["POST"])
@login_required("bank")
def mode_to(mid):
    to = request.form.get("to") if request.form.get("to") in SETTLE_TO else "bank"
    with db.tx() as cur:
        cur.execute("UPDATE collection_modes SET settle_to=%s WHERE id=%s RETURNING name", (to, mid))
        r = cur.fetchone()
        if not r:
            abort(404)
        audit(cur, "update", "collection_modes", mid, f"{r['name']}: {SETTLE_TO[to]}")
    flash(f"{r['name']}: {SETTLE_TO[to].lower()}.", "success")
    return go_back(url_for("bank.index"))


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
                to = request.form.get(f"to_{m['id']}") if request.form.get(f"to_{m['id']}") in SETTLE_TO else "bank"
                try:
                    fee = max(Decimal(0), min(Decimal(5), Decimal(request.form.get(f"fee_{m['id']}") or 0)))
                except Exception:
                    fee = Decimal(0)
                cur.execute("UPDATE collection_modes SET settle_days=%s, match_words=%s, settle_to=%s, fee_pct=%s WHERE id=%s",
                            (dd, clean(request.form.get(f"words_{m['id']}"), 200), to, fee, m["id"]))
        audit(cur, "update", "collection_modes", "bank", "Digital receipts: settlement days / bank words / where it settles")
    flash("Saved. Press “Match again” to use the new settings on lines already uploaded.", "success")
    return go_back(url_for("bank.index"))
