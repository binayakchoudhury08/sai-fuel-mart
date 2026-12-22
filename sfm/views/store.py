"""Warehouse: every item the pump stocks — lube (the same stock as the Lube page and Daily Closing lube sales) and
store items (filters, AdBlue, spares, uniforms …) — at named places. Stock comes in by purchase bill or by hand, goes out
when sold (lube from Daily Closing, from the sales counter), issued or counted short, and moves between places."""
import uuid
from decimal import Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from .. import db
from ..books import OUT_MODES, STORE_KIND, all_stock, counter_place, lube_at, stock_at
from ..exports import workbook_bytes
from ..security import assert_writable, audit, can, claim_form_token, current_user, login_required
from ..util import ZERO, UserError, clean, inr, money, parse_date, to_dec, today
from ._common import go_back, int_arg, period

bp = Blueprint("store", __name__)
CATEGORIES = ["Filters", "AdBlue / DEF", "Spares", "Consumables", "Uniforms", "Safety", "Stationery", "General"]


def _user():
    return current_user()["username"]


@bp.route("/warehouse")
@login_required("warehouse")
def index():
    start, end = period(30)
    with db.tx() as cur:
        items = all_stock(cur)
        cur.execute("SELECT * FROM store_locations ORDER BY active DESC, id")
        locs = cur.fetchall()
        counter = counter_place(cur)
        cur.execute("""SELECT * FROM (
                         SELECT m.id, 's' AS t, m.business_date, m.kind, m.qty, m.amount, m.pay_mode, m.issued_to, m.remarks,
                                m.created_by, m.voided, m.void_reason, m.purchase_bill_id, i.name AS item, i.unit, l.name AS loc
                         FROM store_moves m JOIN store_items i ON i.id=m.item_id JOIN store_locations l ON l.id=m.location_id
                         WHERE m.business_date BETWEEN %s AND %s
                         UNION ALL
                         SELECT m.id, 'l', m.business_date, m.kind, m.qty, m.amount, m.pay_mode, '', m.remarks, m.created_by,
                                m.voided, m.void_reason, m.purchase_bill_id, p.name, p.unit, COALESCE(l.name, '—')
                         FROM lube_moves m JOIN lube_products p ON p.id=m.product_id
                         LEFT JOIN store_locations l ON l.id=m.location_id
                         WHERE m.business_date BETWEEN %s AND %s) x
                       ORDER BY business_date DESC, id DESC LIMIT 500""", (start, end, start, end))
        moves = cur.fetchall()
        fuel = fuel_overview(cur)
        cur.execute("SELECT id, name FROM parties WHERE active ORDER BY name")
        parties = cur.fetchall()
    live = [i for i in items if i["active"]]
    return render_template("books/warehouse.html", items=items, locs=locs, moves=moves, start=start, end=end,
                           value=sum((i["value"] for i in live), ZERO), low=[i for i in live if i["low"]],
                           CATS=CATEGORIES, KIND=dict(STORE_KIND, sale="Sold", adjust="Count / used", **{"return": "Returned"}),
                           OUT_MODES=OUT_MODES, parties=parties, counter=counter, fuel=fuel)


@bp.route("/warehouse/counter", methods=["POST"])
@login_required("setup")
def set_counter():
    lid = int_arg("location_id")
    with db.tx() as cur:
        cur.execute("SELECT name FROM store_locations WHERE id=%s AND active", (lid,))
        r = cur.fetchone()
        if not r:
            raise UserError("Choose the place.")
        cur.execute("INSERT INTO settings (key, value) VALUES ('lube_counter_location', %s) "
                    "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (str(lid),))
        audit(cur, "update", "settings", "lube_counter_location", f"Lube is sold from {r['name']}")
    flash(f"Daily Closing lube sales now come out of {r['name']}.", "success")
    return redirect(url_for("store.index") + "#places")


@bp.route("/warehouse/location", methods=["POST"])
@login_required("warehouse")
def save_location():
    name = clean(request.form.get("name"), 60)
    if not name:
        raise UserError("Name the place (e.g. Store room, Forecourt rack).")
    lid = int_arg("id")
    with db.tx() as cur:
        claim_form_token(cur)
        cur.execute("SELECT id FROM store_locations WHERE LOWER(TRIM(name))=LOWER(TRIM(%s)) AND id<>%s", (name, lid))
        if cur.fetchone():
            raise UserError(f"'{name}' already exists.")
        if lid:
            active = request.form.get("active", "1") == "1"
            if not active:
                cur.execute("""SELECT (SELECT COALESCE(SUM(qty),0) FROM store_moves WHERE location_id=%s AND NOT voided)
                                    + (SELECT COALESCE(SUM(qty),0) FROM lube_moves WHERE location_id=%s AND NOT voided) AS q""",
                            (lid, lid))
                if Decimal(cur.fetchone()["q"]) != 0:
                    raise UserError("Move the stock out of this place before hiding it.")
            cur.execute("UPDATE store_locations SET name=%s, active=%s WHERE id=%s", (name, active, lid))
        else:
            cur.execute("INSERT INTO store_locations (name) VALUES (%s)", (name,))
        audit(cur, "update" if lid else "create", "store_location", lid or name, f"Store place '{name}'")
    flash("Place saved.", "success")
    return redirect(url_for("store.index") + "#places")


@bp.route("/warehouse/item", methods=["POST"])
@login_required("warehouse")
def save_item():
    name = clean(request.form.get("name"), 80)
    if not name:
        raise UserError("Item name is required.")
    iid = int_arg("id")
    f = {"name": name, "category": request.form.get("category") if request.form.get("category") in CATEGORIES else "General",
         "unit": clean(request.form.get("unit"), 10) or "pcs", "hsn": clean(request.form.get("hsn"), 10),
         "gst_rate": to_dec(request.form.get("gst_rate"), "GST %"),
         "purchase_rate": to_dec(request.form.get("purchase_rate"), "Purchase rate"),
         "sale_rate": to_dec(request.form.get("sale_rate"), "Selling rate"),
         "min_stock": to_dec(request.form.get("min_stock"), "Minimum stock")}
    with db.tx() as cur:
        claim_form_token(cur)
        cur.execute("SELECT id FROM store_items WHERE LOWER(TRIM(name))=LOWER(TRIM(%s)) AND id<>%s", (name, iid))
        if cur.fetchone():
            raise UserError(f"'{name}' already exists.")
        if iid:
            f["active"] = request.form.get("active", "1") == "1"
            cur.execute("""UPDATE store_items SET name=%(name)s, category=%(category)s, unit=%(unit)s, hsn=%(hsn)s,
                           gst_rate=%(gst_rate)s, purchase_rate=%(purchase_rate)s, sale_rate=%(sale_rate)s,
                           min_stock=%(min_stock)s, active=%(active)s WHERE id=%(id)s RETURNING *""", dict(f, id=iid))
            it = cur.fetchone()
            if not it:
                abort(404)
            audit(cur, "update", "store_item", iid, f"Edited store item '{name}'", after=it)
        else:
            cur.execute("""INSERT INTO store_items (name, category, unit, hsn, gst_rate, purchase_rate, sale_rate, min_stock)
                           VALUES (%(name)s,%(category)s,%(unit)s,%(hsn)s,%(gst_rate)s,%(purchase_rate)s,%(sale_rate)s,%(min_stock)s)
                           RETURNING *""", f)
            it = cur.fetchone()
            q = to_dec(request.form.get("opening"), "Opening stock")
            if q > 0:
                lid = int_arg("location_id")
                cur.execute("SELECT 1 FROM store_locations WHERE id=%s AND active", (lid,))
                if not cur.fetchone():
                    raise UserError("Choose where the opening stock is kept.")
                cur.execute("""INSERT INTO store_moves (item_id, location_id, business_date, kind, qty, rate, amount, remarks,
                                                        created_by) VALUES (%s,%s,%s,'opening',%s,%s,%s,'Opening stock',%s)""",
                            (it["id"], lid, today(), q, f["purchase_rate"], money(q * f["purchase_rate"]), _user()))
            audit(cur, "create", "store_item", it["id"], f"Added store item '{name}'", after=it)
    flash(f"'{name}' saved.", "success")
    return redirect(url_for("store.index"))


def fuel_overview(cur):
    """Fuel the pump holds: book stock of each tank today, and litres in each bowser."""
    from ..books import bowser_book
    from ..services import tank_series
    out = []
    try:
        for r in tank_series(cur, today(), today()):
            q = r.get("actual") if r.get("actual") is not None else r.get("book")
            out.append({"name": r["tank"]["name"] if isinstance(r.get("tank"), dict) else r.get("tank_name", "Tank"),
                        "fuel": r.get("fuel_code") or (r["tank"]["fuel_code"] if isinstance(r.get("tank"), dict) else ""),
                        "litres": q, "kind": "Tank"})
    except Exception:
        pass
    cur.execute("SELECT * FROM bowsers WHERE active ORDER BY id")
    for b in cur.fetchall():
        out.append({"name": b["name"], "fuel": b["fuel_code"], "litres": bowser_book(cur, b["id"]), "kind": "Bowser"})
    return out


@bp.route("/warehouse/move", methods=["POST"])
@login_required("warehouse")
def move():
    kind = request.form.get("kind")
    if kind not in ("purchase", "issue", "sale", "transfer", "count", "return"):
        raise UserError("Choose what happened.")
    d = parse_date(request.form.get("business_date") or today().isoformat())
    if d > today():
        raise UserError("You cannot enter a future date.")
    key = request.form.get("item") or ""
    if key.startswith("l:") and key[2:].isdigit():
        return _lube_move(kind, int(key[2:]), d)
    iid = int(key[2:]) if key.startswith("s:") and key[2:].isdigit() else int_arg("item_id")
    lid, to_lid = int_arg("location_id"), int_arg("to_location_id")
    q = to_dec(request.form.get("qty"), "Quantity", allow_blank=False)
    remarks = clean(request.form.get("remarks"), 200)
    u = _user()
    with db.tx() as cur:
        claim_form_token(cur)
        cur.execute("SELECT * FROM store_items WHERE id=%s FOR UPDATE", (iid,))
        it = cur.fetchone()
        if not it:
            raise UserError("Choose the item.")
        cur.execute("SELECT * FROM store_locations WHERE id=%s AND active", (lid,))
        loc = cur.fetchone()
        if not loc:
            raise UserError("Choose the place.")
        have = stock_at(cur, iid, lid)
        msg = ""
        if kind == "count":
            if q < 0:
                raise UserError("The count cannot be below zero.")
            diff = q - have
            if diff == 0:
                flash(f"{it['name']} at {loc['name']}: count matches the book ({q}).", "info")
                return go_back(url_for("store.index"))
            cur.execute("""INSERT INTO store_moves (item_id, location_id, business_date, kind, qty, remarks, created_by)
                           VALUES (%s,%s,%s,'count',%s,%s,%s)""",
                        (iid, lid, d, diff, remarks or f"Counted {q}, book {have}", u))
            msg = f"Count saved: {it['name']} at {loc['name']} is {q} ({'+' if diff > 0 else ''}{diff} against the book)."
        else:
            if q <= 0:
                raise UserError("Quantity must be more than zero.")
            if kind in ("issue", "sale", "transfer") and q > have:
                raise UserError(f"Only {have} {it['unit']} of {it['name']} at {loc['name']}.")
            if kind == "transfer":
                cur.execute("SELECT * FROM store_locations WHERE id=%s AND active", (to_lid,))
                to = cur.fetchone()
                if not to or to_lid == lid:
                    raise UserError("Choose a different place to move it to.")
                tid = uuid.uuid4().hex[:12]
                for l2, sign in ((lid, -1), (to_lid, 1)):
                    cur.execute("""INSERT INTO store_moves (item_id, location_id, business_date, kind, qty, transfer_id,
                                                            remarks, created_by) VALUES (%s,%s,%s,'transfer',%s,%s,%s,%s)""",
                                (iid, l2, d, sign * q, tid, remarks or f"{loc['name']} → {to['name']}", u))
                msg = f"Moved {q} {it['unit']} of {it['name']} from {loc['name']} to {to['name']}."
            elif kind == "sale":
                rate = to_dec(request.form.get("rate"), "Rate") or Decimal(it["sale_rate"])
                if rate <= 0:
                    raise UserError("Write the selling rate.")
                mode = request.form.get("pay_mode") or "Counter cash"
                if mode not in OUT_MODES:
                    raise UserError("Choose how the customer paid.")
                amt = money(q * rate)
                counter = mode == "Counter cash"
                ptid = None
                if counter:
                    assert_writable(cur, d)
                    cur.execute("INSERT INTO days (business_date) VALUES (%s) ON CONFLICT DO NOTHING", (d,))
                if mode == "Credit":
                    pid = int_arg("party_id")
                    cur.execute("SELECT * FROM parties WHERE id=%s AND active", (pid,))
                    p = cur.fetchone()
                    if not p:
                        raise UserError("Choose the party for a credit sale.")
                    assert_writable(cur, d)
                    cur.execute("""INSERT INTO party_txns (party_id, business_date, kind, qty, rate, debit, remarks, created_by)
                                   VALUES (%s,%s,'adjustment',%s,%s,%s,%s,%s) RETURNING id""",
                                (pid, d, q, rate, amt, f"Store sale: {it['name']} × {q}", u))
                    ptid = cur.fetchone()["id"]
                cur.execute("""INSERT INTO store_moves (item_id, location_id, business_date, kind, qty, rate, amount, pay_mode,
                                                        counter, issued_to, remarks, created_by)
                               VALUES (%s,%s,%s,'sale',%s,%s,%s,%s,%s,%s,%s,%s)""",
                            (iid, lid, d, -q, rate, amt, mode, counter, clean(request.form.get("issued_to"), 80),
                             (remarks + (f" (party entry {ptid})" if ptid else "")).strip(), u))
                msg = f"Sold {q} {it['unit']} of {it['name']} for {inr(amt)} ({mode})."
            else:
                rate = to_dec(request.form.get("rate"), "Rate") or (Decimal(it["purchase_rate"]) if kind != "issue" else ZERO)
                sign = -1 if kind == "issue" else 1
                cur.execute("""INSERT INTO store_moves (item_id, location_id, business_date, kind, qty, rate, amount,
                                                        issued_to, remarks, created_by)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                            (iid, lid, d, kind, sign * q, rate, money(q * rate), clean(request.form.get("issued_to"), 80),
                             remarks, u))
                msg = f"{STORE_KIND[kind]}: {q} {it['unit']} of {it['name']} at {loc['name']}."
        audit(cur, "create", "store_move", iid, msg, business_date=d)
    flash(msg, "success")
    return go_back(url_for("store.index"))

def _lube_move(kind, pid, d):
    """Lube moved in the warehouse: same stock as the Lube page and Daily Closing."""
    lid, to_lid = int_arg("location_id"), int_arg("to_location_id")
    q = to_dec(request.form.get("qty"), "Quantity", allow_blank=False)
    remarks = clean(request.form.get("remarks"), 200)
    u = _user()
    with db.tx() as cur:
        claim_form_token(cur)
        cur.execute("SELECT * FROM lube_products WHERE id=%s FOR UPDATE", (pid,))
        p = cur.fetchone()
        if not p:
            raise UserError("Choose the item.")
        cur.execute("SELECT * FROM store_locations WHERE id=%s AND active", (lid,))
        loc = cur.fetchone()
        if not loc:
            raise UserError("Choose the place.")
        have = lube_at(cur, pid, lid)
        assert_writable(cur, d)          # lube moves are part of the day's books
        cur.execute("INSERT INTO days (business_date) VALUES (%s) ON CONFLICT DO NOTHING", (d,))
        def ins(k, qty, rate=ZERO, amount=ZERO, place=lid, pay=None, tid=None, rem=remarks):
            cur.execute("""INSERT INTO lube_moves (product_id, business_date, kind, qty, rate, amount, pay_mode, location_id,
                                                   transfer_id, remarks, created_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (pid, d, k, qty, rate, amount, pay, place, tid, rem, u))
        if kind == "count":
            if q < 0:
                raise UserError("The count cannot be below zero.")
            diff = q - have
            if diff == 0:
                flash(f"{p['name']} at {loc['name']}: count matches the book ({q}).", "info")
                return go_back(url_for("store.index"))
            ins("adjust", diff, rem=remarks or f"Shelf count {q} at {loc['name']}, book {have}")
            msg = f"Count saved: {p['name']} at {loc['name']} is {q} ({'+' if diff > 0 else ''}{diff})."
        else:
            if q <= 0:
                raise UserError("Quantity must be more than zero.")
            if kind in ("issue", "sale", "transfer") and q > have:
                raise UserError(f"Only {have} {p['unit']} of {p['name']} at {loc['name']}.")
            if kind == "transfer":
                cur.execute("SELECT * FROM store_locations WHERE id=%s AND active", (to_lid,))
                to = cur.fetchone()
                if not to or to_lid == lid:
                    raise UserError("Choose a different place to move it to.")
                tid = uuid.uuid4().hex[:12]
                ins("transfer", -q, place=lid, tid=tid, rem=remarks or f"{loc['name']} → {to['name']}")
                ins("transfer", q, place=to_lid, tid=tid, rem=remarks or f"{loc['name']} → {to['name']}")
                msg = f"Moved {q} {p['unit']} of {p['name']} from {loc['name']} to {to['name']}."
            elif kind == "sale":
                mode = request.form.get("pay_mode") or "Counter cash"
                if mode != "Counter cash":
                    raise UserError("Lube sold on credit is entered in Daily Closing → Lube (it goes on the party's account there).")
                rate = to_dec(request.form.get("rate"), "Rate") or Decimal(p["sale_rate"])
                if rate <= 0:
                    raise UserError("Write the selling rate.")
                amt = money(q * rate)
                ins("sale", -q, rate, amt, pay="Cash")
                msg = f"Sold {q} {p['unit']} of {p['name']} for {inr(amt)} — counted in Daily Closing lube sales (cash)."
            elif kind == "purchase":
                rate = to_dec(request.form.get("rate"), "Rate") or Decimal(p.get("purchase_rate") or 0)
                ins("purchase", q, rate, money(q * rate), rem=remarks or "Arrived without a bill")
                msg = f"{q} {p['unit']} of {p['name']} arrived at {loc['name']}."
            elif kind == "return":
                ins("return", q)
                msg = f"{q} {p['unit']} of {p['name']} returned to {loc['name']}."
            else:
                ins("adjust", -q, rem=remarks or f"Used / issued{(' to ' + clean(request.form.get('issued_to'), 60)) if request.form.get('issued_to') else ''}")
                msg = f"Issued {q} {p['unit']} of {p['name']} from {loc['name']}."
        audit(cur, "create", "lube_move", pid, msg, business_date=d)
    flash(msg, "success")
    return go_back(url_for("store.index"))


@bp.route("/warehouse/lube-move/<int:mid>/void", methods=["POST"])
@login_required("warehouse")
def void_lube_move(mid):
    if not can("cancel_entries"):
        abort(403)
    reason = clean(request.form.get("reason"), 200)
    if not reason:
        raise UserError("Write why it is cancelled.")
    with db.tx() as cur:
        cur.execute("SELECT * FROM lube_moves WHERE id=%s FOR UPDATE", (mid,))
        m = cur.fetchone()
        if not m or m["voided"]:
            abort(404)
        if m["purchase_bill_id"]:
            raise UserError("This came from a purchase bill. Cancel the bill instead.")
        if m["kind"] == "sale" and m["party_txn_id"]:
            raise UserError("A credit lube sale is cancelled in Daily Closing.")
        assert_writable(cur, m["business_date"])
        cur.execute("""UPDATE lube_moves SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW()
                       WHERE id=%s OR (transfer_id IS NOT NULL AND transfer_id=%s)""", (reason, _user(), mid, m["transfer_id"]))
        audit(cur, "void", "lube_move", mid, f"Cancelled lube entry: {reason}", before=m, business_date=m["business_date"])
    flash("Entry cancelled.", "success")
    return redirect(url_for("store.index"))


@bp.route("/warehouse/move/<int:mid>/void", methods=["POST"])
@login_required("warehouse")
def void_move(mid):
    if not can("cancel_entries"):
        abort(403)
    reason = clean(request.form.get("reason"), 200)
    if not reason:
        raise UserError("Write why it is cancelled.")
    with db.tx() as cur:
        cur.execute("SELECT * FROM store_moves WHERE id=%s FOR UPDATE", (mid,))
        m = cur.fetchone()
        if not m or m["voided"]:
            abort(404)
        if m["purchase_bill_id"]:
            raise UserError("This came from a purchase bill. Cancel the bill instead.")
        if m["counter"]:
            assert_writable(cur, m["business_date"])
        if m["transfer_id"]:
            cur.execute("""UPDATE store_moves SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW()
                           WHERE transfer_id=%s""", (reason, _user(), m["transfer_id"]))
        else:
            cur.execute("UPDATE store_moves SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW() WHERE id=%s",
                        (reason, _user(), mid))
        audit(cur, "void", "store_move", mid, f"Cancelled store entry: {reason}", before=m, business_date=m["business_date"])
    flash("Entry cancelled." + (" A credit sale's party entry must be cancelled on the party's statement." if m["kind"] == "sale" and m["pay_mode"] == "Credit" else ""), "success")
    return redirect(url_for("store.index"))


@bp.route("/warehouse/stock.xlsx")
@login_required("warehouse")
def stock_xlsx():
    with db.tx() as cur:
        items = all_stock(cur)
        cur.execute("SELECT id, name FROM store_locations ORDER BY id")
        locs = cur.fetchall()
    rows = [[i["name"], i["category"], i["unit"], i["stock"], *[i["at"].get(lo["id"], 0) for lo in locs],
             i["purchase_rate"], i["value"], i["min_stock"], "LOW" if i["low"] else ""] for i in items if i["active"]]
    head = ["Item", "Category", "Unit", "Total stock", *[lo["name"] for lo in locs], "Purchase rate", "Value", "Min stock", ""]
    buf = workbook_bytes([("Warehouse stock", head, rows, (len(locs) + 5, len(locs) + 6))])
    from ..storage import deliver
    return deliver(buf, f"Warehouse stock {today():%d-%m-%Y}.xlsx",
                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
