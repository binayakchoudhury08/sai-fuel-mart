"""Tanker sale: a whole or part load sold straight to a customer (factory, contractor) — the pump's tanks are
not touched. Records loading and delivery litres, density and temperature, transit loss, freight and the
margin over the purchase rate. Also the e-way bill register: drafts filled from a sale (or typed), exported
as a JSON file for the e-way bill portal's bulk upload, and the EWB number written back afterwards."""
import json
from datetime import datetime, timedelta
from decimal import Decimal

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from .. import db
from ..books import OUT_MODES, bowser_book, fuel_cost, load_left, q2
from ..exports import workbook_bytes
from ..security import assert_writable, audit, can, claim_form_token, current_user, login_required
from ..services import fuels, party_balance, rates_for, settings_map
from ..util import ZERO, UserError, clean, fy_label, inr, money, parse_date, to_dec, today
from ._common import int_arg, period

bp = Blueprint("tanker", __name__)
STATES = {"01": "Jammu & Kashmir", "02": "Himachal Pradesh", "03": "Punjab", "04": "Chandigarh", "05": "Uttarakhand",
          "06": "Haryana", "07": "Delhi", "08": "Rajasthan", "09": "Uttar Pradesh", "10": "Bihar", "11": "Sikkim",
          "12": "Arunachal Pradesh", "13": "Nagaland", "14": "Manipur", "15": "Mizoram", "16": "Tripura", "17": "Meghalaya",
          "18": "Assam", "19": "West Bengal", "20": "Jharkhand", "21": "Odisha", "22": "Chhattisgarh", "23": "Madhya Pradesh",
          "24": "Gujarat", "26": "Dadra & Nagar Haveli and Daman & Diu", "27": "Maharashtra", "29": "Karnataka", "30": "Goa",
          "31": "Lakshadweep", "32": "Kerala", "33": "Tamil Nadu", "34": "Puducherry", "35": "Andaman & Nicobar",
          "36": "Telangana", "37": "Andhra Pradesh", "38": "Ladakh", "97": "Other Territory"}


def _user():
    return current_user()["username"]


def _next_bill(cur, d):
    fy = fy_label(d)
    cur.execute("""INSERT INTO counters(name, value) VALUES (%s, 1) ON CONFLICT (name) DO UPDATE SET value=counters.value+1
                   RETURNING value""", (f"tanker_sale:{fy}",))
    return f"TS/{fy[2:4]}-{fy[-2:]}/{cur.fetchone()['value']:04d}"


@bp.route("/tanker-sales")
@login_required("tanker_sales|bowser")
def index():
    start, end = period(30)
    with db.tx() as cur:
        cur.execute("""SELECT s.*, p.name AS party_name,
                              (SELECT e.id FROM eway_bills e WHERE e.source='tanker_sale' AND e.source_id=s.id
                               AND e.status<>'cancelled' ORDER BY e.id DESC LIMIT 1) AS ewb_id,
                              (SELECT e.ewb_no FROM eway_bills e WHERE e.source='tanker_sale' AND e.source_id=s.id
                               AND e.status<>'cancelled' ORDER BY e.id DESC LIMIT 1) AS ewb_no
                       FROM tanker_sales s LEFT JOIN parties p ON p.id=s.party_id
                       WHERE s.business_date BETWEEN %s AND %s ORDER BY s.business_date DESC, s.id DESC""", (start, end))
        sales = cur.fetchall()
    live = [s for s in sales if not s["voided"]]
    tot = {"litres": sum((Decimal(s["litres"]) for s in live), ZERO), "amount": sum((Decimal(s["amount"]) for s in live), ZERO),
           "loss": sum((Decimal(s["litres"]) - Decimal(s["delivered_l"]) for s in live if s["delivered_l"] is not None), ZERO),
           "margin": sum(((Decimal(s["rate"]) - Decimal(s["cost_rate"])) * Decimal(s["litres"]) for s in live
                          if Decimal(s["cost_rate"]) > 0), ZERO)}
    return render_template("books/tanker_sales.html", sales=sales, tot=tot, start=start, end=end)


@bp.route("/tanker-sales/new")
@login_required("tanker_sales|bowser")
def new():
    with db.tx() as cur:
        cur.execute("SELECT id, name, gstin, address FROM parties WHERE active ORDER BY name")
        parties = cur.fetchall()
        fl = fuels(cur)
        rates = rates_for(cur, today())
        cur.execute("""SELECT b.id, b.bill_no, b.business_date, v.name FROM purchase_bills b JOIN vendors v ON v.id=b.vendor_id
                       WHERE NOT b.voided AND b.business_date >= %s AND EXISTS (SELECT 1 FROM jsonb_array_elements(b.lines) l
                       WHERE l->>'type'='fuel' AND l->>'dest'='direct') ORDER BY b.business_date DESC""",
                    (today() - timedelta(days=60),))
        loads = []
        for b in cur.fetchall():
            left, ln = load_left(cur, b["id"])
            if left > 0 or b["id"] == int_arg("bill", request.args):
                loads.append(dict(b, left=left, fuel=ln["ref"] if ln else "", rate=ln["rate"] if ln else ""))
        cur.execute("SELECT * FROM bowsers WHERE active ORDER BY id")
        bowsers = [dict(w, book=bowser_book(cur, w["id"]), cost=fuel_cost(cur, w["fuel_code"])) for w in cur.fetchall()]
    return render_template("books/tanker_form.html", parties=parties, fuels=fl, rates=rates, loads=loads, bowsers=bowsers,
                           OUT_MODES=OUT_MODES, sel_bill=int_arg("bill", request.args), sel_bowser=int_arg("bowser", request.args))


def create_sale(cur, f, u):
    """One bulk fuel sale, from a depot load (purchase bill) or from the bowser. Puts it on the party's account (credit)
    or in the counter (cash), takes the litres out of the bowser, and gives it a bill number."""
    d = parse_date(f.get("business_date") or today().isoformat())
    if d > today():
        raise UserError("You cannot enter a future date.")
    source = "bowser" if f.get("source") == "bowser" else "depot"
    litres = to_dec(f.get("litres"), "Litres")
    ms, me = to_dec(f.get("meter_start"), "Meter start"), to_dec(f.get("meter_end"), "Meter end")
    if ms and me:
        if me < ms:
            raise UserError("Meter end is less than meter start.")
        litres = me - ms
    if litres <= 0 or litres > 60000:
        raise UserError("Write the litres (or the meter start and end).")
    freight = to_dec(f.get("freight"), "Freight")
    mode = f.get("pay_mode") or "Credit"
    if mode not in OUT_MODES:
        raise UserError("Choose how the customer pays.")
    pid = int(f.get("party_id") or 0) or None
    bill_id, bw, code, cost = None, None, f.get("fuel_code") or "HSD", to_dec(f.get("cost_rate"), "Purchase rate")
    if source == "bowser":
        cur.execute("SELECT * FROM bowsers WHERE id=%s AND active FOR UPDATE", (int(f.get("bowser_id") or 0),))
        bw = cur.fetchone()
        if not bw:
            raise UserError("Choose the bowser.")
        code = bw["fuel_code"]
        have = bowser_book(cur, bw["id"])
        if litres > have + Decimal("0.5"):
            raise UserError(f"{bw['name']} has only {have} L by the book. Record a dip check if that is wrong.")
        cost = cost or fuel_cost(cur, code)
    else:
        bill_id = int(f.get("purchase_bill_id") or 0) or None
        if bill_id:
            left, ln = load_left(cur, bill_id)
            if not ln:
                raise UserError("That purchase bill has no fuel marked 'sold straight to a customer'.")
            if litres > left * Decimal("1.005") + 1:
                raise UserError(f"Only {left} L of that load is left to sell.")
            code = ln["ref"] or code
            cost = cost or Decimal(str(ln.get("rate") or 0))
    rate = to_dec(f.get("rate"), "Rate") or rates_for(cur, d).get(code) or ZERO
    if rate <= 0:
        raise UserError("Write the selling rate per litre.")
    amount = money(litres * rate + freight)
    p = None
    if pid:
        cur.execute("SELECT * FROM parties WHERE id=%s FOR UPDATE", (pid,))
        p = cur.fetchone()
    if mode == "Credit" and not p:
        raise UserError("Choose the party for a credit sale.")
    customer = clean(f.get("customer"), 100) or (p["name"] if p else "")
    if not customer:
        raise UserError("Write the customer's name.")
    site = clean(f.get("site"), 120)
    row = {"business_date": d, "bill_no": _next_bill(cur, d), "party_id": pid, "customer": customer,
           "customer_gstin": clean(f.get("customer_gstin"), 15).upper() or (p["gstin"] if p else ""),
           "customer_address": clean(f.get("customer_address"), 300) or (p["address"] if p else ""),
           "fuel_code": code, "vehicle_no": (bw["vehicle_no"] if bw else clean(f.get("vehicle_no"), 20).upper().replace(" ", "")),
           "driver": clean(f.get("driver"), 60) or (bw["driver"] if bw else ""), "litres": litres,
           "delivered_l": to_dec(f.get("delivered_l"), "Litres delivered") or (litres if bw else None),
           "density_load": to_dec(f.get("density_load"), "Density at loading") or None,
           "temp_load": to_dec(f.get("temp_load"), "Temperature at loading") or None,
           "density_drop": to_dec(f.get("density_drop"), "Density at delivery") or None,
           "temp_drop": to_dec(f.get("temp_drop"), "Temperature at delivery") or None,
           "rate": rate, "freight": freight, "amount": amount, "cost_rate": cost, "purchase_bill_id": bill_id,
           "pay_mode": mode, "counter": mode == "Counter cash", "party_txn_id": None, "source": source,
           "bowser_id": bw["id"] if bw else None, "site": site,
           "from_place": clean(f.get("from_place"), 80), "to_place": clean(f.get("to_place"), 80) or site,
           "distance_km": int(to_dec(f.get("distance_km"), "Distance") or 0),
           "remarks": clean(f.get("remarks"), 200), "created_by": u}
    if mode == "Credit":
        if Decimal(p["credit_limit"]) > 0 and party_balance(cur, pid) + amount > Decimal(p["credit_limit"]) \
                and not can("credit_limit_override"):
            raise UserError(f"Credit limit crossed for {p['name']} (limit {inr(p['credit_limit'])}).")
        assert_writable(cur, d)
        cur.execute("""INSERT INTO party_txns (party_id, business_date, kind, fuel_code, qty, rate, debit, vehicle_no,
                                               challan_no, remarks, created_by)
                       VALUES (%s,%s,'tanker_sale',%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (pid, d, code, litres, rate, amount, row["vehicle_no"], row["bill_no"],
                     (f"Bowser {bw['name']}" + (f" at {site}" if site else "") if bw else f"Tanker sale {row['bill_no']}")
                     + (f" + freight {freight}" if freight else ""), u))
        row["party_txn_id"] = cur.fetchone()["id"]
    if row["counter"]:
        assert_writable(cur, d)
        cur.execute("INSERT INTO days (business_date) VALUES (%s) ON CONFLICT DO NOTHING", (d,))
    cols = list(row)
    cur.execute(f"INSERT INTO tanker_sales ({', '.join(cols)}) VALUES ({', '.join('%(' + c + ')s' for c in cols)}) RETURNING *",
                row)
    s = cur.fetchone()
    if bw:
        cur.execute("""INSERT INTO bowser_moves (bowser_id, business_date, kind, litres, rate, amount, meter_start, meter_end,
                                                 customer, site, party_id, party_txn_id, pay_mode, counter, tanker_sale_id,
                                                 remarks, created_by)
                       VALUES (%s,%s,'delivery',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,FALSE,%s,%s,%s)""",
                    (bw["id"], d, -litres, rate, amount, ms or None, me or None, customer, site, pid, row["party_txn_id"],
                     mode, s["id"], f"Bill {s['bill_no']}", u))
    audit(cur, "create", "tanker_sale", s["id"], f"{'Bowser' if bw else 'Tanker'} sale {s['bill_no']}: {litres} L {code} to "
          f"{customer}, {inr(amount)} ({mode})", after=s, business_date=d)
    return s


@bp.route("/tanker-sales/new", methods=["POST"])
@login_required("tanker_sales|bowser")
def save():
    with db.tx() as cur:
        claim_form_token(cur)
        s = create_sale(cur, request.form, _user())
    flash(f"{'Bowser' if s['source'] == 'bowser' else 'Tanker'} sale {s['bill_no']} saved: {inr(s['amount'])} ({s['pay_mode']})."
          + (" Added to today's counter cash." if s["counter"] else ""), "success")
    back = request.form.get("_back")
    if back and back.startswith("/") and not back.startswith("//"):
        return redirect(back)
    return redirect(url_for("tanker.sale", sid=s["id"]))


@bp.route("/tanker-sales/<int:sid>")
@login_required("tanker_sales|bowser")
def sale(sid):
    with db.tx() as cur:
        cur.execute("SELECT s.*, p.name AS party_name FROM tanker_sales s LEFT JOIN parties p ON p.id=s.party_id WHERE s.id=%s",
                    (sid,))
        s = cur.fetchone()
        if not s:
            abort(404)
        cur.execute("SELECT * FROM eway_bills WHERE source='tanker_sale' AND source_id=%s ORDER BY id DESC", (sid,))
        ewbs = cur.fetchall()
        st = settings_map(cur)
    return render_template("books/tanker_sale.html", s=s, ewbs=ewbs, st=st, print_mode=request.args.get("print") == "1")


@bp.route("/tanker-sales/<int:sid>/delivery", methods=["POST"])
@login_required("tanker_sales")
def delivery(sid):
    """Write the delivery figures after the load reached the customer."""
    dl = to_dec(request.form.get("delivered_l"), "Litres delivered", allow_blank=False)
    with db.tx() as cur:
        cur.execute("""UPDATE tanker_sales SET delivered_l=%s, density_drop=%s, temp_drop=%s WHERE id=%s AND NOT voided
                       RETURNING *""", (dl, to_dec(request.form.get("density_drop"), "Density") or None,
                                        to_dec(request.form.get("temp_drop"), "Temperature") or None, sid))
        s = cur.fetchone()
        if not s:
            abort(404)
        audit(cur, "update", "tanker_sale", sid, f"Delivery of {s['bill_no']}: {dl} L (loaded {s['litres']} L)",
              after=s, business_date=s["business_date"])
    flash(f"Delivery saved. Transit {'loss' if dl < s['litres'] else 'gain'}: {abs(Decimal(s['litres']) - dl)} L.", "success")
    return redirect(url_for("tanker.sale", sid=sid))


@bp.route("/tanker-sales/<int:sid>/void", methods=["POST"])
@login_required("tanker_sales")
def void(sid):
    if not can("cancel_entries"):
        abort(403)
    reason = clean(request.form.get("reason"), 200)
    if not reason:
        raise UserError("Write why it is cancelled.")
    with db.tx() as cur:
        cur.execute("SELECT * FROM tanker_sales WHERE id=%s FOR UPDATE", (sid,))
        s = cur.fetchone()
        if not s or s["voided"]:
            abort(404)
        if s["counter"] or s["party_txn_id"]:
            assert_writable(cur, s["business_date"])
        cur.execute("""UPDATE bowser_moves SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW()
                       WHERE tanker_sale_id=%s AND NOT voided""", (f"Sale cancelled: {reason}", _user(), sid))
        cur.execute("UPDATE tanker_sales SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW() WHERE id=%s",
                    (reason, _user(), sid))
        if s["party_txn_id"]:
            cur.execute("UPDATE party_txns SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW() WHERE id=%s",
                        (f"Tanker sale cancelled: {reason}", _user(), s["party_txn_id"]))
        cur.execute("UPDATE eway_bills SET status='cancelled' WHERE source='tanker_sale' AND source_id=%s AND status='draft'",
                    (sid,))
        audit(cur, "void", "tanker_sale", sid, f"Cancelled tanker sale {s['bill_no']}: {reason}", before=s,
              business_date=s["business_date"])
    flash(f"Tanker sale {s['bill_no']} cancelled.", "success")
    return redirect(url_for("tanker.sale", sid=sid))


# ------------------------------------------------------------------ e-way bills
@bp.route("/eway-bills")
@login_required("tanker_sales")
def eway():
    start, end = period(30)
    with db.tx() as cur:
        cur.execute("""SELECT * FROM eway_bills WHERE doc_date BETWEEN %s AND %s ORDER BY doc_date DESC, id DESC""", (start, end))
        rows = cur.fetchall()
        st = settings_map(cur)
    now = datetime.now().astimezone()
    return render_template("books/eway.html", rows=rows, st=st, start=start, end=end, STATES=STATES, now=now,
                           ready=bool(st.get("station_gstin") and st.get("station_pincode") and st.get("station_state_code")))


@bp.route("/eway-bills/from-sale/<int:sid>", methods=["POST"])
@login_required("tanker_sales")
def eway_from_sale(sid):
    with db.tx() as cur:
        cur.execute("SELECT s.*, p.pincode, p.state_code FROM tanker_sales s LEFT JOIN parties p ON p.id=s.party_id "
                    "WHERE s.id=%s AND NOT s.voided", (sid,))
        s = cur.fetchone()
        if not s:
            abort(404)
        cur.execute("SELECT name, hsn FROM fuels WHERE code=%s", (s["fuel_code"],))
        f = cur.fetchone()
        gstin = s["customer_gstin"] or "URP"
        cur.execute("""INSERT INTO eway_bills (source, source_id, doc_no, doc_date, to_name, to_gstin, to_address, to_place,
                         to_pincode, to_state, item_name, hsn, qty, unit, taxable, gst_rate, total, vehicle_no, distance_km,
                         transporter, created_by)
                       VALUES ('tanker_sale',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'LTR',%s,0,%s,%s,%s,%s,%s) RETURNING id""",
                    (sid, s["bill_no"], s["business_date"], s["customer"], gstin, s["customer_address"], s["to_place"],
                     s["pincode"] or "", (gstin[:2] if gstin != "URP" else s["state_code"]) or "", f["name"], f["hsn"],
                     s["litres"], s["amount"], s["amount"], s["vehicle_no"], s["distance_km"], s["driver"], _user()))
        eid = cur.fetchone()["id"]
        audit(cur, "create", "eway_bill", eid, f"E-way bill draft for {s['bill_no']}")
    flash("E-way bill draft made. Check the PIN code, state and HSN, then download it for the portal.", "success")
    return redirect(url_for("tanker.eway_edit", eid=eid))


@bp.route("/eway-bills/new", methods=["POST"])
@login_required("tanker_sales")
def eway_new():
    with db.tx() as cur:
        cur.execute("""INSERT INTO eway_bills (source, doc_no, doc_date, created_by) VALUES ('manual', %s, %s, %s) RETURNING id""",
                    (clean(request.form.get("doc_no"), 16) or "NEW", today(), _user()))
        eid = cur.fetchone()["id"]
    return redirect(url_for("tanker.eway_edit", eid=eid))


@bp.route("/eway-bills/<int:eid>", methods=["GET", "POST"])
@login_required("tanker_sales")
def eway_edit(eid):
    with db.tx() as cur:
        cur.execute("SELECT * FROM eway_bills WHERE id=%s", (eid,))
        e = cur.fetchone()
        if not e:
            abort(404)
        if request.method == "POST":
            f = request.form
            if f.get("action") == "status":
                ewb = clean(f.get("ewb_no"), 20)
                status = f.get("status") if f.get("status") in ("draft", "generated", "cancelled") else e["status"]
                if status == "generated" and not ewb:
                    raise UserError("Write the e-way bill number the portal gave.")
                vu = parse_date(f.get("valid_until"), "Valid until") if f.get("valid_until") else None
                cur.execute("""UPDATE eway_bills SET ewb_no=%s, status=%s, ewb_date=COALESCE(ewb_date, NOW()),
                               valid_until=%s WHERE id=%s""", (ewb, status, vu, eid))
                audit(cur, "update", "eway_bill", eid, f"E-way bill {e['doc_no']}: {status} {ewb}")
                flash("Saved.", "success")
                return redirect(url_for("tanker.eway"))
            gstin = clean(f.get("to_gstin"), 15).upper() or "URP"
            pin = "".join(ch for ch in f.get("to_pincode", "") if ch.isdigit())[:6]
            vals = {"doc_type": f.get("doc_type") if f.get("doc_type") in ("INV", "BIL", "CHL") else "INV",
                    "doc_no": clean(f.get("doc_no"), 16), "doc_date": parse_date(f.get("doc_date"), "Document date"),
                    "supply_type": "I" if f.get("supply_type") == "I" else "O",
                    "to_name": clean(f.get("to_name"), 100), "to_gstin": gstin, "to_address": clean(f.get("to_address"), 120),
                    "to_place": clean(f.get("to_place"), 50), "to_pincode": pin,
                    "to_state": (gstin[:2] if gstin != "URP" else f.get("to_state", ""))[:2],
                    "item_name": clean(f.get("item_name"), 100), "hsn": "".join(ch for ch in f.get("hsn", "") if ch.isdigit())[:8],
                    "qty": to_dec(f.get("qty"), "Quantity"), "unit": f.get("unit") if f.get("unit") in ("LTR", "KLR", "NOS", "KGS") else "LTR",
                    "taxable": to_dec(f.get("taxable"), "Taxable value"), "gst_rate": to_dec(f.get("gst_rate"), "GST %"),
                    "igst": f.get("igst") == "1", "vehicle_no": clean(f.get("vehicle_no"), 15).upper().replace(" ", ""),
                    "distance_km": int(to_dec(f.get("distance_km"), "Distance") or 0),
                    "transporter": clean(f.get("transporter"), 100), "transporter_id": clean(f.get("transporter_id"), 15).upper()}
            vals["total"] = money(vals["taxable"] * (1 + vals["gst_rate"] / Decimal(100)))
            sets = ", ".join(f"{k}=%({k})s" for k in vals)
            cur.execute(f"UPDATE eway_bills SET {sets} WHERE id=%(id)s", dict(vals, id=eid))
            audit(cur, "update", "eway_bill", eid, f"Edited e-way bill draft {vals['doc_no']}")
            flash("E-way bill details saved.", "success")
            return redirect(url_for("tanker.eway"))
    return render_template("books/eway_form.html", e=e, STATES=STATES)


def _ewb_problems(e, st):
    p = []
    if not st.get("station_gstin"):
        p.append("your GSTIN (Settings)")
    if not st.get("station_pincode") or not st.get("station_state_code"):
        p.append("your PIN code and state")
    if not e["hsn"]:
        p.append("HSN code")
    if not e["vehicle_no"]:
        p.append("vehicle number")
    if not e["to_pincode"] or len(e["to_pincode"]) != 6:
        p.append("customer PIN code")
    if not e["to_state"]:
        p.append("customer state")
    if not e["distance_km"]:
        p.append("distance")
    return p


def _ewb_json(e, st):
    rate = Decimal(e["gst_rate"])
    tax = q2(Decimal(e["taxable"]) * rate / 100)
    igst = e["igst"] or (e["to_state"] and e["to_state"] != st.get("station_state_code"))
    my_state = int(st.get("station_state_code") or 0)
    return {
        "userGstin": st.get("station_gstin", ""), "supplyType": e["supply_type"], "subSupplyType": 1, "subSupplyDesc": "",
        "docType": e["doc_type"], "docNo": e["doc_no"], "docDate": e["doc_date"].strftime("%d/%m/%Y"),
        "transType": 1,
        "fromGstin": st.get("station_gstin", ""), "fromTrdName": st.get("station_name", ""),
        "fromAddr1": (st.get("station_address") or "")[:120], "fromAddr2": "",
        "fromPlace": (st.get("station_place") or "")[:50], "fromPincode": int(st.get("station_pincode") or 0),
        "fromStateCode": my_state, "actFromStateCode": my_state,
        "toGstin": e["to_gstin"] or "URP", "toTrdName": e["to_name"], "toAddr1": e["to_address"][:120], "toAddr2": "",
        "toPlace": e["to_place"], "toPincode": int(e["to_pincode"] or 0), "toStateCode": int(e["to_state"] or 0),
        "actToStateCode": int(e["to_state"] or 0),
        "totalValue": float(e["taxable"]), "cgstValue": 0 if igst else float(q2(tax / 2)),
        "sgstValue": 0 if igst else float(tax - q2(tax / 2)), "igstValue": float(tax) if igst else 0, "cessValue": 0,
        "cessNonAdvolValue": 0, "otherValue": 0, "totInvValue": float(Decimal(e["taxable"]) + tax),
        "transMode": 1, "transDistance": int(e["distance_km"]), "transporterName": e["transporter"],
        "transporterId": e["transporter_id"], "transDocNo": "", "transDocDate": "", "vehicleNo": e["vehicle_no"],
        "vehicleType": "R",
        "itemList": [{"itemNo": 1, "productName": e["item_name"], "productDesc": e["item_name"], "hsnCode": int(e["hsn"] or 0),
                      "quantity": float(e["qty"]), "qtyUnit": e["unit"], "taxableAmount": float(e["taxable"]),
                      "sgstRate": 0 if igst else float(rate / 2), "cgstRate": 0 if igst else float(rate / 2),
                      "igstRate": float(rate) if igst else 0, "cessRate": 0, "cessNonAdvol": 0}],
    }


@bp.route("/eway-bills/export", methods=["POST"])
@login_required("tanker_sales")
def eway_export():
    ids = [int(x) for x in request.form.getlist("ids") if x.isdigit()]
    if not ids:
        raise UserError("Tick the drafts to download.")
    with db.tx() as cur:
        cur.execute("SELECT * FROM eway_bills WHERE id = ANY(%s) AND status='draft' ORDER BY id", (ids,))
        rows = cur.fetchall()
        st = settings_map(cur)
    bad = [(e["doc_no"], _ewb_problems(e, st)) for e in rows if _ewb_problems(e, st)]
    if bad:
        raise UserError("Fill in first — " + "; ".join(f"{n}: {', '.join(p)}" for n, p in bad))
    body = json.dumps({"version": "1.0.0621", "billLists": [_ewb_json(e, st) for e in rows]}, indent=1)
    return Response(body, mimetype="application/json",
                    headers={"Content-Disposition": f"attachment; filename=ewaybills_{today():%d%m%Y}.json"})


@bp.route("/eway-bills/station", methods=["POST"])
@login_required("setup")
def eway_station():
    vals = {"station_pincode": "".join(ch for ch in request.form.get("pincode", "") if ch.isdigit())[:6],
            "station_state_code": (request.form.get("state_code") or "")[:2],
            "station_place": clean(request.form.get("place"), 50)}
    with db.tx() as cur:
        for k, v in vals.items():
            cur.execute("INSERT INTO settings (key, value) VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
                        (k, v))
        cur.execute("SELECT code FROM fuels")
        for f in cur.fetchall():
            h = request.form.get(f"hsn_{f['code']}")
            if h is not None:
                cur.execute("UPDATE fuels SET hsn=%s WHERE code=%s", ("".join(ch for ch in h if ch.isdigit())[:8], f["code"]))
        audit(cur, "update", "settings", "eway", "E-way bill station details")
    flash("Saved.", "success")
    return redirect(url_for("tanker.eway"))


@bp.route("/tanker-sales/register.xlsx")
@login_required("tanker_sales")
def register_xlsx():
    start, end = period(30)
    with db.tx() as cur:
        cur.execute("SELECT * FROM tanker_sales WHERE NOT voided AND business_date BETWEEN %s AND %s ORDER BY business_date, id",
                    (start, end))
        rows = cur.fetchall()
    data = [[s["business_date"], s["bill_no"], s["customer"], s["fuel_code"], s["vehicle_no"], s["litres"], s["delivered_l"],
             (Decimal(s["litres"]) - Decimal(s["delivered_l"])) if s["delivered_l"] is not None else None, s["rate"], s["freight"],
             s["amount"], s["cost_rate"], s["pay_mode"]] for s in rows]
    buf = workbook_bytes([("Tanker sales", ["Date", "Bill", "Customer", "Fuel", "Vehicle", "Loaded L", "Delivered L", "Transit loss L",
                                            "Rate", "Freight", "Amount", "Purchase rate", "Paid by"], data, (9, 10, 11, 12))])
    from ..storage import deliver
    return deliver(buf, f"Tanker sales {start:%d-%m-%Y} to {end:%d-%m-%Y}.xlsx",
                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


