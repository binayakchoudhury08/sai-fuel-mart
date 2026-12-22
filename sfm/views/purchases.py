"""Purchase bill book, vendors, vendor payments and vendor statements.
A bill posts to the vendor's ledger; its lube lines add lube stock, its store lines add warehouse stock,
and a fuel line can be tied to the tanker receipt it paid for. A vendor paid in cash from the counter
comes off that day's Daily Closing cash."""
import json
from datetime import timedelta
from decimal import Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from .. import db
from ..books import (PURCHASE_LINE_TYPES, VENDOR_KINDS, VENDOR_PAY_MODES, bills_due, vendor_balance,
                     vendor_balances, vendor_statement)
from ..exports import report_pdf, workbook_bytes
from ..security import assert_writable, audit, can, claim_form_token, current_user, login_required
from ..services import settings_map
from ..util import ZERO, UserError, clean, inr, money, parse_date, to_dec, today
from ._common import go_back, int_arg, period

bp = Blueprint("purchases", __name__)


def _user():
    return current_user()["username"]


def _not_future(d):
    if d > today():
        raise UserError("You cannot enter a future date.")


# ------------------------------------------------------------------ bill book
@bp.route("/purchases")
@login_required("purchases")
def index():
    start, end = period(30)
    vid = int_arg("vendor", request.args)
    q = (request.args.get("q") or "").strip()
    with db.tx() as cur:
        params = [start, end]
        where = "b.business_date BETWEEN %s AND %s"
        if vid:
            where += " AND b.vendor_id=%s"
            params.append(vid)
        if q:
            where += " AND (b.bill_no ILIKE %s OR v.name ILIKE %s OR b.remarks ILIKE %s)"
            params += [f"%{q}%"] * 3
        cur.execute(f"""SELECT b.*, v.name AS vendor_name FROM purchase_bills b JOIN vendors v ON v.id=b.vendor_id
                        WHERE {where} ORDER BY b.business_date DESC, b.id DESC""", params)
        bills = cur.fetchall()
        vendors = vendor_balances(cur)
        due = bills_due(cur)
    live = [b for b in bills if not b["voided"]]
    tot = {"taxable": sum((Decimal(b["taxable"]) for b in live), ZERO), "tax": sum((Decimal(b["tax"]) for b in live), ZERO),
           "total": sum((Decimal(b["total"]) for b in live), ZERO)}
    overdue = [b for b in due if b["due_date"] and b["due_date"] < today()]
    return render_template("books/purchases.html", bills=bills, vendors=vendors, tot=tot, start=start, end=end,
                           vid=vid, q=q, due=due, overdue=overdue,
                           total_due=sum((Decimal(v["due"]) for v in vendors if Decimal(v["due"]) > 0), ZERO))


@bp.route("/purchases/new")
@login_required("purchases")
def new_bill():
    with db.tx() as cur:
        cur.execute("SELECT * FROM vendors WHERE active ORDER BY name")
        vendors = cur.fetchall()
        cur.execute("SELECT id, name, unit, purchase_rate, gst_rate, hsn FROM lube_products WHERE active ORDER BY name")
        lubes = cur.fetchall()
        cur.execute("SELECT id, name, unit, purchase_rate, gst_rate, hsn FROM store_items WHERE active ORDER BY name")
        items = cur.fetchall()
        cur.execute("SELECT * FROM store_locations WHERE active ORDER BY id")
        locs = cur.fetchall()
        cur.execute("""SELECT r.id, r.business_date, r.invoice_no, r.received_qty_l, r.invoice_qty_l, r.invoice_amount,
                              t.fuel_code, t.name AS tank FROM fuel_receipts r JOIN tanks t ON t.id=r.tank_id
                       WHERE NOT r.voided AND r.business_date >= %s
                         AND NOT EXISTS (SELECT 1 FROM purchase_bills b WHERE b.fuel_receipt_id=r.id AND NOT b.voided)
                       ORDER BY r.business_date DESC, r.id DESC LIMIT 60""", (today() - timedelta(days=90),))
        receipts = cur.fetchall()
        cur.execute("SELECT code, name, unit, hsn FROM fuels WHERE active ORDER BY sort")
        fl = cur.fetchall()
        cur.execute("SELECT id, name, fuel_code FROM bowsers WHERE active ORDER BY id")
        bowsers = cur.fetchall()
        from ..books import counter_place
        counter = counter_place(cur)
    catalog = {"lube": [dict(id=r["id"], name=r["name"], unit=r["unit"], rate=float(r["purchase_rate"]),
                             gst=float(r["gst_rate"]), hsn=r["hsn"]) for r in lubes],
               "store": [dict(id=r["id"], name=r["name"], unit=r["unit"], rate=float(r["purchase_rate"]),
                              gst=float(r["gst_rate"]), hsn=r["hsn"]) for r in items],
               "fuel": [dict(id=f["code"], name=f["name"], unit=f["unit"], rate=0, gst=0, hsn=f["hsn"]) for f in fl]}
    return render_template("books/purchase_form.html", vendors=vendors, catalog=catalog, locs=locs, receipts=receipts,
                           TYPES=PURCHASE_LINE_TYPES, MODES=VENDOR_PAY_MODES, vid=int_arg("vendor", request.args),
                           bowsers=bowsers, counter=counter)


def _lines_from_form():
    """Lines arrive as parallel lists: type[], ref[], name[], qty[], rate[], gst[], hsn[], unit[]."""
    f = request.form
    types, refs, names = f.getlist("l_type"), f.getlist("l_ref"), f.getlist("l_name")
    qtys, rates, gsts = f.getlist("l_qty"), f.getlist("l_rate"), f.getlist("l_gst")
    hsns, units, dests = f.getlist("l_hsn"), f.getlist("l_unit"), f.getlist("l_dest")
    out = []
    for i, t in enumerate(types):
        q = to_dec(qtys[i] if i < len(qtys) else "", f"Line {i + 1} quantity")
        r = to_dec(rates[i] if i < len(rates) else "", f"Line {i + 1} rate")
        if q == 0 and r == 0:
            continue
        if t not in PURCHASE_LINE_TYPES:
            raise UserError(f"Line {i + 1}: choose what was bought.")
        if q <= 0:
            raise UserError(f"Line {i + 1}: quantity must be more than zero.")
        g = to_dec(gsts[i] if i < len(gsts) else "", f"Line {i + 1} GST %")
        if g > 40:
            raise UserError(f"Line {i + 1}: GST {g}% looks wrong.")
        ref = (refs[i] if i < len(refs) else "").strip()
        if t in ("lube", "store") and not ref.isdigit():
            raise UserError(f"Line {i + 1}: choose the {'lube product' if t == 'lube' else 'store item'}.")
        taxable = money(q * r)
        tax = money(taxable * g / Decimal(100))
        dest = (dests[i] if i < len(dests) else "") if t == "fuel" else ""
        if t == "fuel" and dest not in ("tank", "direct", "bowser"):
            dest = "tank"
        out.append({"type": t, "ref": ref, "dest": dest, "name": clean(names[i] if i < len(names) else "", 80),
                    "hsn": clean(hsns[i] if i < len(hsns) else "", 10), "unit": clean(units[i] if i < len(units) else "", 10),
                    "qty": q, "rate": r, "gst_rate": g, "taxable": taxable, "tax": tax, "total": taxable + tax})
    if not out:
        raise UserError("Add at least one line with quantity and rate.")
    return out


@bp.route("/purchases/new", methods=["POST"])
@login_required("purchases")
def save_bill():
    vid = int_arg("vendor_id")
    d = parse_date(request.form.get("business_date") or today().isoformat(), "Bill date")
    _not_future(d)
    bill_no = clean(request.form.get("bill_no"), 40)
    if not bill_no:
        raise UserError("Write the vendor's bill number.")
    lines = _lines_from_form()
    other = to_dec(request.form.get("other"), "Freight / round off", allow_negative=True)
    igst = request.form.get("igst") == "1"
    loc = int_arg("location_id")
    rid = int_arg("fuel_receipt_id") or None
    paid = to_dec(request.form.get("paid_now"), "Paid now")
    mode = request.form.get("pay_mode") or "Counter cash"
    ref = clean(request.form.get("reference"), 60)
    with db.tx() as cur:
        claim_form_token(cur)
        cur.execute("SELECT * FROM vendors WHERE id=%s FOR UPDATE", (vid,))
        v = cur.fetchone()
        if not v:
            raise UserError("Choose the vendor.")
        cur.execute("""SELECT 1 FROM purchase_bills WHERE vendor_id=%s AND LOWER(bill_no)=LOWER(%s) AND NOT voided""",
                    (vid, bill_no))
        if cur.fetchone():
            raise UserError(f"Bill {bill_no} of {v['name']} is already in the book.")
        if any(ln["type"] == "store" for ln in lines):
            cur.execute("SELECT id FROM store_locations WHERE id=%s AND active", (loc,))
            if not cur.fetchone():
                raise UserError("Choose where the store items are kept.")
        if rid:
            cur.execute("""SELECT receipt_group FROM fuel_receipts WHERE id=%s AND NOT voided""", (rid,))
            rr = cur.fetchone()
            if not rr:
                raise UserError("That tanker receipt is not available.")
            cur.execute("SELECT bill_no FROM purchase_bills WHERE fuel_receipt_id=%s AND NOT voided", (rid,))
            x = cur.fetchone()
            if x:
                raise UserError(f"That tanker receipt already has purchase bill {x['bill_no']}.")
        if any(ln["type"] == "fuel" and ln["dest"] == "tank" for ln in lines) and not rid:
            raise UserError("Choose the tanker receipt this fuel went into (enter the receipt in Tank Level first — "
                            "with the invoice amount it makes this bill by itself).")
        bw = None
        if any(ln["type"] == "fuel" and ln["dest"] == "bowser" for ln in lines):
            cur.execute("SELECT * FROM bowsers WHERE id=%s AND active FOR UPDATE", (int_arg("bowser_id"),))
            bw = cur.fetchone()
            if not bw:
                raise UserError("Choose the bowser the fuel went into.")
        taxable = sum((ln["taxable"] for ln in lines), ZERO)
        tax = sum((ln["tax"] for ln in lines), ZERO)
        total = money(taxable + tax + other)
        if total <= 0:
            raise UserError("The bill total must be more than zero.")
        due = d + timedelta(days=int(v["pay_days"] or 0))
        jl = [{k: (str(x) if isinstance(x, Decimal) else x) for k, x in ln.items()} for ln in lines]
        cur.execute("""INSERT INTO purchase_bills (vendor_id, business_date, bill_no, due_date, lines, taxable, tax, other,
                                                   total, igst, fuel_receipt_id, receipt_group, remarks, created_by)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                    (vid, d, bill_no, due, json.dumps(jl), taxable, tax, other, total, igst, rid,
                     rr["receipt_group"] if rid else None, clean(request.form.get("remarks"), 200), _user()))
        b = cur.fetchone()
        cur.execute("""INSERT INTO vendor_txns (vendor_id, business_date, kind, bill_id, credit, reference, remarks, created_by)
                       VALUES (%s,%s,'bill',%s,%s,%s,%s,%s)""", (vid, d, b["id"], total, bill_no, "Purchase bill", _user()))
        for ln in lines:
            if ln["type"] == "lube":
                pid = int(ln["ref"])
                cur.execute("SELECT name FROM lube_products WHERE id=%s", (pid,))
                if not cur.fetchone():
                    raise UserError("A lube product on this bill no longer exists.")
                assert_writable(cur, d)
                cur.execute("""INSERT INTO lube_moves (product_id, business_date, kind, qty, rate, amount, remarks,
                                                       purchase_bill_id, location_id, created_by)
                               VALUES (%s,%s,'purchase',%s,%s,%s,%s,%s,%s,%s)""",
                            (pid, d, ln["qty"], ln["rate"], ln["taxable"], f"Bill {bill_no} – {v['name']}", b["id"],
                             loc or None, _user()))
                cur.execute("UPDATE lube_products SET purchase_rate=%s WHERE id=%s", (ln["rate"], pid))
            elif ln["type"] == "store":
                iid = int(ln["ref"])
                cur.execute("SELECT name FROM store_items WHERE id=%s", (iid,))
                if not cur.fetchone():
                    raise UserError("A store item on this bill no longer exists.")
                cur.execute("""INSERT INTO store_moves (item_id, location_id, business_date, kind, qty, rate, amount,
                                                        purchase_bill_id, remarks, created_by)
                               VALUES (%s,%s,%s,'purchase',%s,%s,%s,%s,%s,%s)""",
                            (iid, loc, d, ln["qty"], ln["rate"], ln["taxable"], b["id"], f"Bill {bill_no} – {v['name']}", _user()))
                cur.execute("UPDATE store_items SET purchase_rate=%s WHERE id=%s", (ln["rate"], iid))
            elif ln["type"] == "fuel" and ln["dest"] == "bowser":
                from ..books import bowser_book
                have = bowser_book(cur, bw["id"])
                if bw["capacity_l"] and have + ln["qty"] > Decimal(bw["capacity_l"]) * Decimal("1.02"):
                    raise UserError(f"{bw['name']} holds {bw['capacity_l']} L and already has {have} L.")
                cur.execute("""INSERT INTO bowser_moves (bowser_id, business_date, kind, litres, rate, amount, fill_source,
                                                         purchase_bill_id, remarks, created_by)
                               VALUES (%s,%s,'fill',%s,%s,%s,'depot',%s,%s,%s)""",
                            (bw["id"], d, ln["qty"], ln["rate"], ln["taxable"], b["id"], f"From depot – bill {bill_no}", _user()))
        if paid > 0:
            _post_payment(cur, v, d, paid, mode, ref or bill_no, f"Paid with bill {bill_no}", b["id"])
        audit(cur, "create", "purchase_bill", b["id"], f"Purchase bill {bill_no} from {v['name']} {inr(total)}"
              + (f", paid {inr(paid)} ({mode})" if paid > 0 else ""), after=b, business_date=d)
    flash(f"Bill {bill_no} saved: {inr(total)}." + (f" Paid {inr(paid)}." if paid > 0 else ""), "success")
    if request.form.get("another"):
        return redirect(url_for("purchases.new_bill", vendor=vid))
    return redirect(url_for("purchases.bill", bid=b["id"]))


@bp.route("/purchases/<int:bid>")
@login_required("purchases")
def bill(bid):
    with db.tx() as cur:
        cur.execute("""SELECT b.*, v.name AS vendor_name, v.gstin AS vendor_gstin, v.address AS vendor_address
                       FROM purchase_bills b JOIN vendors v ON v.id=b.vendor_id WHERE b.id=%s""", (bid,))
        b = cur.fetchone()
        if not b:
            abort(404)
        cur.execute("SELECT * FROM vendor_txns WHERE bill_id=%s ORDER BY id", (bid,))
        txns = cur.fetchall()
        rec = None
        if b["fuel_receipt_id"]:
            cur.execute("""SELECT r.*, t.name AS tank, t.fuel_code FROM fuel_receipts r JOIN tanks t ON t.id=r.tank_id
                           WHERE r.id=%s""", (b["fuel_receipt_id"],))
            rec = cur.fetchone()
        due = [x for x in bills_due(cur, b["vendor_id"]) if x["id"] == bid]
        cur.execute("SELECT id, bill_no, customer, litres, source FROM tanker_sales WHERE purchase_bill_id=%s AND NOT voided", (bid,))
        sales = cur.fetchall()
        cur.execute("""SELECT m.*, w.name FROM bowser_moves m JOIN bowsers w ON w.id=m.bowser_id
                       WHERE m.purchase_bill_id=%s AND NOT m.voided""", (bid,))
        fills = cur.fetchall()
        from ..books import load_left
        left, _ = load_left(cur, bid)
    return render_template("books/purchase_bill.html", b=b, txns=txns, rec=rec, due=due[0]["due"] if due else ZERO,
                           TYPES=PURCHASE_LINE_TYPES, MODES=VENDOR_PAY_MODES, sales=sales, fills=fills, left=left)


@bp.route("/purchases/<int:bid>/void", methods=["POST"])
@login_required("purchases")
def void_bill(bid):
    if not can("cancel_entries"):
        abort(403)
    reason = clean(request.form.get("reason"), 200)
    if not reason:
        raise UserError("Write why the bill is cancelled.")
    with db.tx() as cur:
        cur.execute("SELECT * FROM purchase_bills WHERE id=%s FOR UPDATE", (bid,))
        b = cur.fetchone()
        if not b or b["voided"]:
            abort(404)
        u = _user()
        cur.execute("SELECT bill_no FROM tanker_sales WHERE purchase_bill_id=%s AND NOT voided", (bid,))
        ts = [r["bill_no"] for r in cur.fetchall()]
        if ts:
            raise UserError("Fuel of this bill is sold in tanker sale " + ", ".join(ts) + ". Cancel those first.")
        # its stock must still be on the shelf where the bill put it
        cur.execute("""SELECT p.name, m.qty, (SELECT COALESCE(SUM(x.qty),0) FROM lube_moves x WHERE x.product_id=m.product_id
                              AND x.location_id IS NOT DISTINCT FROM m.location_id AND NOT x.voided) AS have, l.name AS place
                       FROM lube_moves m JOIN lube_products p ON p.id=m.product_id LEFT JOIN store_locations l ON l.id=m.location_id
                       WHERE m.purchase_bill_id=%s AND NOT m.voided
                       UNION ALL
                       SELECT i.name, m.qty, (SELECT COALESCE(SUM(x.qty),0) FROM store_moves x WHERE x.item_id=m.item_id
                              AND x.location_id=m.location_id AND NOT x.voided), l.name
                       FROM store_moves m JOIN store_items i ON i.id=m.item_id JOIN store_locations l ON l.id=m.location_id
                       WHERE m.purchase_bill_id=%s AND NOT m.voided""", (bid, bid))
        for r in cur.fetchall():
            if Decimal(r["have"]) - Decimal(r["qty"]) < 0:
                raise UserError(f"{r['name']}: only {r['have']} left at {r['place'] or 'its place'}, so the {r['qty']} on this "
                                f"bill can't be taken back out (some was sold, used or moved). Correct the stock first.")
        cur.execute("""SELECT w.name, m.litres FROM bowser_moves m JOIN bowsers w ON w.id=m.bowser_id
                       WHERE m.purchase_bill_id=%s AND NOT m.voided""", (bid,))
        cur.execute("""UPDATE purchase_bills SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW() WHERE id=%s""",
                    (reason, u, bid))
        cur.execute("""UPDATE vendor_txns SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW()
                       WHERE bill_id=%s AND kind='bill' AND NOT voided""", (f"Bill cancelled: {reason}", u, bid))
        cur.execute("""UPDATE lube_moves SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW()
                       WHERE purchase_bill_id=%s AND NOT voided""", (f"Bill cancelled: {reason}", u, bid))
        cur.execute("""UPDATE store_moves SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW()
                       WHERE purchase_bill_id=%s AND NOT voided""", (f"Bill cancelled: {reason}", u, bid))
        cur.execute("""UPDATE bowser_moves SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW()
                       WHERE purchase_bill_id=%s AND NOT voided""", (f"Bill cancelled: {reason}", u, bid))
        audit(cur, "void", "purchase_bill", bid, f"Cancelled purchase bill {b['bill_no']}: {reason}", before=b,
              business_date=b["business_date"])
    flash(f"Bill {b['bill_no']} cancelled. Payments made against it stay on the vendor's account.", "success")
    return redirect(url_for("purchases.bill", bid=bid))


# ------------------------------------------------------------------ vendors
@bp.route("/vendors")
@login_required("purchases")
def vendors():
    with db.tx() as cur:
        rows = vendor_balances(cur)
        due = bills_due(cur)
    by_v = {}
    for b in due:
        by_v.setdefault(b["vendor_id"], []).append(b)
    return render_template("books/vendors.html", rows=rows, by_v=by_v, KINDS=VENDOR_KINDS,
                           total_due=sum((Decimal(v["due"]) for v in rows if Decimal(v["due"]) > 0), ZERO),
                           overdue=sum((b["due"] for b in due if b["due_date"] and b["due_date"] < today()), ZERO))


def _vendor_form():
    name = clean(request.form.get("name"), 100)
    if not name:
        raise UserError("Vendor name is required.")
    mobile = "".join(ch for ch in request.form.get("mobile", "") if ch.isdigit())[-10:]
    gstin = clean(request.form.get("gstin"), 15).upper()
    if gstin and len(gstin) != 15:
        raise UserError("GSTIN has 15 characters.")
    try:
        pay_days = max(0, min(365, int(request.form.get("pay_days") or 0)))
    except ValueError:
        raise UserError("Pay within (days) must be a number.")
    kind = request.form.get("kind") if request.form.get("kind") in VENDOR_KINDS else "Supplier"
    return {"name": name, "kind": kind, "mobile": mobile, "email": clean(request.form.get("email"), 120),
            "address": clean(request.form.get("address"), 300), "gstin": gstin,
            "state_code": gstin[:2] if gstin else clean(request.form.get("state_code"), 2), "pay_days": pay_days}


@bp.route("/vendors/save", methods=["POST"])
@login_required("purchases")
def save_vendor():
    f = _vendor_form()
    vid = int_arg("id")
    with db.tx() as cur:
        claim_form_token(cur)
        cur.execute("SELECT id FROM vendors WHERE LOWER(TRIM(name))=LOWER(TRIM(%s)) AND id<>%s", (f["name"], vid))
        if cur.fetchone():
            raise UserError(f"A vendor named '{f['name']}' already exists.")
        if vid:
            cur.execute("SELECT * FROM vendors WHERE id=%s FOR UPDATE", (vid,))
            old = cur.fetchone()
            if not old:
                abort(404)
            f["active"] = request.form.get("active", "1") == "1"
            cur.execute("""UPDATE vendors SET name=%(name)s, kind=%(kind)s, mobile=%(mobile)s, email=%(email)s,
                           address=%(address)s, gstin=%(gstin)s, state_code=%(state_code)s, pay_days=%(pay_days)s,
                           active=%(active)s WHERE id=%(id)s RETURNING *""", dict(f, id=vid))
            audit(cur, "update", "vendor", vid, f"Edited vendor {f['name']}", before=old, after=cur.fetchone())
            flash("Vendor saved.", "success")
        else:
            cur.execute("""INSERT INTO vendors (name, kind, mobile, email, address, gstin, state_code, pay_days)
                           VALUES (%(name)s,%(kind)s,%(mobile)s,%(email)s,%(address)s,%(gstin)s,%(state_code)s,%(pay_days)s)
                           RETURNING *""", f)
            v = cur.fetchone()
            vid = v["id"]
            ob = to_dec(request.form.get("opening_due"), "Opening amount due")
            if ob > 0:
                cur.execute("""INSERT INTO vendor_txns (vendor_id, business_date, kind, credit, remarks, created_by)
                               VALUES (%s,%s,'opening',%s,'Opening balance due',%s)""",
                            (vid, parse_date(request.form.get("opening_date") or today().isoformat()), ob, _user()))
            audit(cur, "create", "vendor", vid, f"Added vendor {f['name']}" + (f", opening due {inr(ob)}" if ob else ""),
                  after=v)
            flash(f"Vendor {f['name']} added.", "success")
    return go_back(url_for("purchases.vendor", vid=vid))


@bp.route("/vendors/<int:vid>")
@login_required("purchases")
def vendor(vid):
    start, end = period(90)
    with db.tx() as cur:
        cur.execute("SELECT * FROM vendors WHERE id=%s", (vid,))
        v = cur.fetchone()
        if not v:
            abort(404)
        stmt = vendor_statement(cur, vid, start, end)
        due = bills_due(cur, vid)
        bal = vendor_balance(cur, vid)
    return render_template("books/vendor.html", v=v, stmt=stmt, due=due, bal=bal, start=start, end=end,
                           MODES=VENDOR_PAY_MODES, KINDS=VENDOR_KINDS)


def _post_payment(cur, v, d, amt, mode, ref, remarks, bill_id=None):
    if mode not in VENDOR_PAY_MODES:
        raise UserError("Choose how the vendor was paid.")
    if mode in ("Bank transfer", "Cheque") and not ref:
        raise UserError("Write the UTR / cheque number.")
    counter = mode == "Counter cash"
    if counter:
        assert_writable(cur, d)
        cur.execute("INSERT INTO days (business_date) VALUES (%s) ON CONFLICT DO NOTHING", (d,))
    cur.execute("""INSERT INTO vendor_txns (vendor_id, business_date, kind, bill_id, debit, pay_mode, reference, remarks,
                                            counter, created_by)
                   VALUES (%s,%s,'payment',%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                (v["id"], d, bill_id, amt, mode, ref, remarks, counter, _user()))
    return cur.fetchone()


@bp.route("/vendors/<int:vid>/pay", methods=["POST"])
@login_required("purchases")
def pay(vid):
    d = parse_date(request.form.get("business_date") or today().isoformat())
    _not_future(d)
    amt = to_dec(request.form.get("amount"), "Amount paid", allow_blank=False)
    if amt <= 0:
        raise UserError("Amount must be more than zero.")
    kind = request.form.get("kind") or "payment"
    with db.tx() as cur:
        claim_form_token(cur)
        cur.execute("SELECT * FROM vendors WHERE id=%s FOR UPDATE", (vid,))
        v = cur.fetchone()
        if not v:
            abort(404)
        remarks = clean(request.form.get("remarks"), 200)
        if kind == "debit_note":
            if not remarks:
                raise UserError("Write why the vendor gave the debit note (short supply, rate difference …).")
            cur.execute("""INSERT INTO vendor_txns (vendor_id, business_date, kind, debit, reference, remarks, created_by)
                           VALUES (%s,%s,'debit_note',%s,%s,%s,%s) RETURNING *""",
                        (vid, d, amt, clean(request.form.get("reference"), 60), remarks, _user()))
            t = cur.fetchone()
            what = "Debit note"
        elif kind == "adjustment":
            if not can("adjustments"):
                abort(403)
            if not remarks:
                raise UserError("Write why this adjustment is needed.")
            up = request.form.get("direction") == "increase"
            cur.execute(f"""INSERT INTO vendor_txns (vendor_id, business_date, kind, {'credit' if up else 'debit'}, remarks, created_by)
                            VALUES (%s,%s,'adjustment',%s,%s,%s) RETURNING *""", (vid, d, amt, remarks, _user()))
            t = cur.fetchone()
            what = "Adjustment"
        else:
            bill_id = int_arg("bill_id") or None
            t = _post_payment(cur, v, d, amt, request.form.get("pay_mode") or "", clean(request.form.get("reference"), 60),
                              remarks, bill_id)
            what = f"Payment ({t['pay_mode']})"
        audit(cur, "create", "vendor_txn", t["id"], f"{what} {inr(amt)} – {v['name']}", after=t, business_date=d)
    flash(f"{what} of {inr(amt)} saved for {v['name']}."
          + (" It comes off the counter cash in Daily Closing." if t.get("counter") else ""), "success")
    return go_back(url_for("purchases.vendor", vid=vid))


@bp.route("/vendor-txn/<int:tid>/void", methods=["POST"])
@login_required("purchases")
def void_vendor_txn(tid):
    if not can("cancel_entries"):
        abort(403)
    reason = clean(request.form.get("reason"), 200)
    if not reason:
        raise UserError("Write why it is cancelled.")
    with db.tx() as cur:
        cur.execute("SELECT * FROM vendor_txns WHERE id=%s FOR UPDATE", (tid,))
        t = cur.fetchone()
        if not t or t["voided"]:
            abort(404)
        if t["kind"] == "bill":
            raise UserError("Cancel the bill itself (open the bill → Cancel bill).")
        if t["counter"]:
            assert_writable(cur, t["business_date"])
        cur.execute("UPDATE vendor_txns SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW() WHERE id=%s",
                    (reason, _user(), tid))
        audit(cur, "void", "vendor_txn", tid, f"Cancelled vendor {t['kind']} {inr(t['debit'] or t['credit'])}: {reason}",
              before=t, business_date=t["business_date"])
    flash("Entry cancelled.", "success")
    return go_back(url_for("purchases.vendor", vid=t["vendor_id"]))


@bp.route("/vendors/<int:vid>/statement.<fmt>")
@login_required("purchases")
def statement_file(vid, fmt):
    if fmt not in ("pdf", "xlsx"):
        abort(404)
    start, end = period(90)
    with db.tx() as cur:
        cur.execute("SELECT * FROM vendors WHERE id=%s", (vid,))
        v = cur.fetchone()
        if not v:
            abort(404)
        stmt = vendor_statement(cur, vid, start, end)
        st = settings_map(cur)
    label = {"opening": "Opening balance", "bill": "Bill", "payment": "Payment", "debit_note": "Debit note",
             "adjustment": "Adjustment"}
    rows = [[start, "Opening balance", "", None, None, stmt["opening"]]]
    for r in stmt["rows"]:
        if r["voided"]:
            continue
        rows.append([r["business_date"], label.get(r["kind"], r["kind"]) + (f" {r['bill_no']}" if r.get("bill_no") else "")
                     + (f" – {r['pay_mode']}" if r["pay_mode"] else ""), r["reference"] or r["remarks"],
                     r["debit"] or None, r["credit"] or None, r["running"]])
    from ..storage import deliver
    name = f"Vendor statement {v['name']} {start:%d-%m-%Y} to {end:%d-%m-%Y}".replace("/", "-")
    if fmt == "xlsx":
        buf = workbook_bytes([("Statement", ["Date", "Particulars", "Reference", "Paid (Dr)", "Bill (Cr)", "Balance due"],
                               rows + [[None, "Closing balance due", "", stmt["totals"]["debit"], stmt["totals"]["credit"],
                                        stmt["closing"]]], (4, 5, 6))])
        return deliver(buf, name + ".xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    buf = report_pdf(st, f"Vendor statement – {v['name']}", f"{start:%d %b %Y} to {end:%d %b %Y}"
                     + (f" · GSTIN {v['gstin']}" if v["gstin"] else ""),
                     ["Date", "Particulars", "Reference", "Paid", "Bill", "Balance due"], rows, right_cols=(3, 4, 5),
                     totals=["", "Closing balance due", "", stmt["totals"]["debit"], stmt["totals"]["credit"], stmt["closing"]],
                     widths=[11, 40, 22, 14, 14, 16], landscape_mode=False)
    return deliver(buf, name + ".pdf", "application/pdf")


@bp.route("/purchases/register.xlsx")
@login_required("purchases")
def register_xlsx():
    start, end = period(30)
    with db.tx() as cur:
        cur.execute("""SELECT b.*, v.name AS vendor_name, v.gstin FROM purchase_bills b JOIN vendors v ON v.id=b.vendor_id
                       WHERE NOT b.voided AND b.business_date BETWEEN %s AND %s ORDER BY b.business_date, b.id""",
                    (start, end))
        bills = cur.fetchall()
    rows, lines = [], []
    for b in bills:
        rows.append([b["business_date"], b["bill_no"], b["vendor_name"], b["gstin"], b["taxable"], b["tax"], b["other"],
                     b["total"]])
        for ln in b["lines"] or []:
            lines.append([b["business_date"], b["bill_no"], b["vendor_name"], PURCHASE_LINE_TYPES.get(ln.get("type"), ""),
                          ln.get("name"), ln.get("hsn"), Decimal(ln.get("qty") or 0), Decimal(ln.get("rate") or 0),
                          Decimal(ln.get("gst_rate") or 0), Decimal(ln.get("taxable") or 0), Decimal(ln.get("tax") or 0),
                          Decimal(ln.get("total") or 0)])
    buf = workbook_bytes([("Bills", ["Date", "Bill no.", "Vendor", "GSTIN", "Taxable", "GST", "Other", "Total"], rows,
                           (5, 6, 7, 8)),
                          ("Lines", ["Date", "Bill no.", "Vendor", "Type", "Item", "HSN", "Qty", "Rate", "GST %", "Taxable",
                                     "GST", "Total"], lines, (8, 10, 11, 12))])
    from ..storage import deliver
    return deliver(buf, f"Purchase register {start:%d-%m-%Y} to {end:%d-%m-%Y}.xlsx",
                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
