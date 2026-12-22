"""Bowser: the pump's own mobile diesel tanker. Filled from a nozzle (those litres are inside the meter sale,
so their value is taken out of the counter maths), then delivered to customers on credit, for counter cash
or to the bank. A dip check records the bowser's own gain or loss."""
from decimal import Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from .. import db
from ..books import OUT_MODES, bowser_book
from ..security import assert_writable, audit, can, claim_form_token, current_user, login_required
from ..services import party_balance, rates_for
from ..util import ZERO, UserError, clean, inr, money, parse_date, to_dec, today
from ._common import go_back, int_arg, period

bp = Blueprint("bowser", __name__)


def _user():
    return current_user()["username"]


@bp.route("/bowser")
@login_required("bowser")
def index():
    start, end = period(7)
    with db.tx() as cur:
        cur.execute("SELECT * FROM bowsers ORDER BY active DESC, id")
        bowsers = [dict(b) for b in cur.fetchall()]
        for b in bowsers:
            b["book"] = bowser_book(cur, b["id"])
            cur.execute("""SELECT COALESCE(SUM(litres - book_litres),0) AS g FROM bowser_moves
                           WHERE bowser_id=%s AND kind='dip' AND NOT voided AND business_date >= date_trunc('month', CURRENT_DATE)""",
                        (b["id"],))
            b["gain_month"] = Decimal(cur.fetchone()["g"])
        cur.execute("""SELECT m.*, b.name AS bowser, p.name AS party_name, ts.bill_no FROM bowser_moves m
                       JOIN bowsers b ON b.id=m.bowser_id LEFT JOIN parties p ON p.id=m.party_id
                       LEFT JOIN tanker_sales ts ON ts.id=m.tanker_sale_id WHERE m.business_date BETWEEN %s AND %s
                       ORDER BY m.business_date DESC, m.id DESC""", (start, end))
        moves = cur.fetchall()
        cur.execute("SELECT id, name, fuel_code FROM nozzles WHERE active ORDER BY sort, id")
        nozzles = cur.fetchall()
        cur.execute("SELECT id, name, credit_limit FROM parties WHERE active ORDER BY name")
        parties = cur.fetchall()
        rates = rates_for(cur, today())
    live = [m for m in moves if not m["voided"]]
    tot = {"filled": sum((Decimal(m["litres"]) for m in live if m["kind"] == "fill"), ZERO),
           "delivered": sum((-Decimal(m["litres"]) for m in live if m["kind"] == "delivery"), ZERO),
           "sales": sum((Decimal(m["amount"]) for m in live if m["kind"] == "delivery"), ZERO)}
    return render_template("books/bowser.html", bowsers=bowsers, moves=moves, nozzles=nozzles, parties=parties,
                           rates=rates, start=start, end=end, tot=tot, OUT_MODES=OUT_MODES)


@bp.route("/bowser/save", methods=["POST"])
@login_required("setup")
def save():
    name = clean(request.form.get("name"), 60)
    if not name:
        raise UserError("Name the bowser.")
    bid = int_arg("id")
    f = (name, clean(request.form.get("vehicle_no"), 20).upper().replace(" ", ""), request.form.get("fuel_code") or "HSD",
         to_dec(request.form.get("capacity_l"), "Capacity"), clean(request.form.get("driver"), 60))
    with db.tx() as cur:
        claim_form_token(cur)
        if bid:
            cur.execute("""UPDATE bowsers SET name=%s, vehicle_no=%s, fuel_code=%s, capacity_l=%s, driver=%s, active=%s
                           WHERE id=%s""", f + (request.form.get("active", "1") == "1", bid))
        else:
            cur.execute("INSERT INTO bowsers (name, vehicle_no, fuel_code, capacity_l, driver) VALUES (%s,%s,%s,%s,%s)", f)
        audit(cur, "update" if bid else "create", "bowser", bid or name, f"Bowser {name}")
    flash("Bowser saved.", "success")
    return redirect(url_for("bowser.index"))


@bp.route("/bowser/move", methods=["POST"])
@login_required("bowser")
def move():
    kind = request.form.get("kind")
    if kind not in ("opening", "fill", "delivery", "dip"):
        raise UserError("Choose what happened.")
    d = parse_date(request.form.get("business_date") or today().isoformat())
    if d > today():
        raise UserError("You cannot enter a future date.")
    bid = int_arg("bowser_id")
    u = _user()
    if kind == "delivery":            # a delivery is a bulk sale: bill, party credit / counter cash, e-way bill
        from .tanker import create_sale
        f = request.form.to_dict()
        f["source"] = "bowser"
        with db.tx() as cur:
            claim_form_token(cur)
            sale = create_sale(cur, f, u)
        flash(f"Delivered {sale['litres']} L to {sale['customer']}: bill {sale['bill_no']}, {inr(sale['amount'])} "
              f"({sale['pay_mode']}).", "success")
        return go_back(url_for("bowser.index"))
    with db.tx() as cur:
        claim_form_token(cur)
        cur.execute("SELECT * FROM bowsers WHERE id=%s AND active FOR UPDATE", (bid,))
        b = cur.fetchone()
        if not b:
            raise UserError("Choose the bowser.")
        book = bowser_book(cur, bid)
        ms, me = to_dec(request.form.get("meter_start"), "Meter start"), to_dec(request.form.get("meter_end"), "Meter end")
        litres = to_dec(request.form.get("litres"), "Litres")
        if ms and me:
            if me < ms:
                raise UserError("Meter end is less than meter start.")
            litres = me - ms
        rate = rates_for(cur, d).get(b["fuel_code"]) or ZERO
        row = {"bowser_id": bid, "business_date": d, "kind": kind, "litres": ZERO, "rate": ZERO, "amount": ZERO,
               "nozzle_id": None, "meter_start": ms or None, "meter_end": me or None,
               "customer": clean(request.form.get("customer"), 80), "site": clean(request.form.get("site"), 120),
               "party_id": None, "party_txn_id": None, "pay_mode": None, "counter": False, "book_litres": None,
               "remarks": clean(request.form.get("remarks"), 200), "created_by": u}
        if kind == "dip":
            if litres < 0:
                raise UserError("Litres in the bowser cannot be below zero.")
            row.update(litres=litres, book_litres=book)
            msg = f"{b['name']} dip: {litres} L (book {book} L, {'+' if litres >= book else ''}{litres - book} L)."
        else:
            if litres <= 0:
                raise UserError("Write the litres (or the meter start and end).")
            if kind in ("opening", "fill"):
                if b["capacity_l"] and book + litres > Decimal(b["capacity_l"]) * Decimal("1.02"):
                    raise UserError(f"{b['name']} holds {b['capacity_l']} L; it already has {book} L.")
                row["litres"] = litres
                if kind == "fill":
                    if not rate:
                        raise UserError(f"No {b['fuel_code']} rate set for {d:%d %b}.")
                    nid = int_arg("nozzle_id") or None
                    assert_writable(cur, d)
                    cur.execute("INSERT INTO days (business_date) VALUES (%s) ON CONFLICT DO NOTHING", (d,))
                    row.update(nozzle_id=nid, rate=rate, amount=money(litres * rate))
                msg = f"{b['name']}: {'filled' if kind == 'fill' else 'opening'} {litres} L."
            else:
                if litres > book + Decimal("0.5"):
                    raise UserError(f"{b['name']} has only {book} L by the book. Record a dip check if that is wrong.")
                mode = request.form.get("pay_mode") or "Credit"
                if mode not in OUT_MODES:
                    raise UserError("Choose how the customer pays.")
                r = to_dec(request.form.get("rate"), "Rate") or rate
                if not r:
                    raise UserError(f"No {b['fuel_code']} rate set for {d:%d %b}.")
                amt = money(litres * r)
                row.update(litres=-litres, rate=r, amount=amt, pay_mode=mode, counter=mode == "Counter cash")
                if mode == "Credit":
                    pid = int_arg("party_id")
                    cur.execute("SELECT * FROM parties WHERE id=%s AND active FOR UPDATE", (pid,))
                    p = cur.fetchone()
                    if not p:
                        raise UserError("Choose the party for a credit delivery.")
                    if Decimal(p["credit_limit"]) > 0 and party_balance(cur, pid) + amt > Decimal(p["credit_limit"]) \
                            and not can("credit_limit_override"):
                        raise UserError(f"Credit limit crossed for {p['name']} (limit {inr(p['credit_limit'])}).")
                    assert_writable(cur, d)
                    cur.execute("""INSERT INTO party_txns (party_id, business_date, kind, fuel_code, qty, rate, debit,
                                                           vehicle_no, remarks, created_by)
                                   VALUES (%s,%s,'bowser',%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                                (pid, d, b["fuel_code"], litres, r, amt, b["vehicle_no"],
                                 f"Bowser {b['name']}" + (f" at {row['site']}" if row["site"] else ""), u))
                    row.update(party_id=pid, party_txn_id=cur.fetchone()["id"], customer=row["customer"] or p["name"])
                if row["counter"]:
                    assert_writable(cur, d)
                    cur.execute("INSERT INTO days (business_date) VALUES (%s) ON CONFLICT DO NOTHING", (d,))
                msg = f"{b['name']} delivered {litres} L to {row['customer'] or 'customer'}: {inr(amt)} ({mode})."
        cur.execute("""INSERT INTO bowser_moves (bowser_id, business_date, kind, litres, rate, amount, nozzle_id, meter_start,
                         meter_end, customer, site, party_id, party_txn_id, pay_mode, counter, book_litres, remarks, created_by)
                       VALUES (%(bowser_id)s,%(business_date)s,%(kind)s,%(litres)s,%(rate)s,%(amount)s,%(nozzle_id)s,
                         %(meter_start)s,%(meter_end)s,%(customer)s,%(site)s,%(party_id)s,%(party_txn_id)s,%(pay_mode)s,
                         %(counter)s,%(book_litres)s,%(remarks)s,%(created_by)s) RETURNING id""", row)
        mid = cur.fetchone()["id"]
        audit(cur, "create", "bowser_move", mid, msg, business_date=d)
    flash(msg + (" Its value comes out of today's counter cash (it is inside the meter sale)." if kind == "fill" else ""),
          "success")
    return go_back(url_for("bowser.index"))


@bp.route("/bowser/move/<int:mid>/void", methods=["POST"])
@login_required("bowser")
def void(mid):
    if not can("cancel_entries"):
        abort(403)
    reason = clean(request.form.get("reason"), 200)
    if not reason:
        raise UserError("Write why it is cancelled.")
    with db.tx() as cur:
        cur.execute("SELECT * FROM bowser_moves WHERE id=%s FOR UPDATE", (mid,))
        m = cur.fetchone()
        if not m or m["voided"]:
            abort(404)
        if m["tanker_sale_id"]:
            raise UserError("This delivery is a bulk sale — cancel the sale (its bill) and the bowser entry goes with it.")
        if m["purchase_bill_id"]:
            raise UserError("This fill came from a purchase bill. Cancel the bill instead.")
        if m["counter"] or m["kind"] == "fill" or m["party_txn_id"]:
            assert_writable(cur, m["business_date"])
        cur.execute("UPDATE bowser_moves SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW() WHERE id=%s",
                    (reason, _user(), mid))
        if m["party_txn_id"]:
            cur.execute("""UPDATE party_txns SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW()
                           WHERE id=%s AND NOT voided""", (f"Bowser entry cancelled: {reason}", _user(), m["party_txn_id"]))
        audit(cur, "void", "bowser_move", mid, f"Cancelled bowser {m['kind']} {m['litres']} L: {reason}", before=m,
              business_date=m["business_date"])
    flash("Entry cancelled." + (" Its party entry was cancelled too." if m["party_txn_id"] else ""), "success")
    return redirect(url_for("bowser.index"))


