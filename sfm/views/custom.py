"""Custom reports: pick what to look at (sales, party entries, expenses, purchases …), the dates, the columns,
how to group it, and a word to search — see it as a table with totals, download it, and save it to reuse.
Only the columns listed here can be asked for, so a report can never reach anything else in the database."""
import csv
import io
import json
from collections import OrderedDict

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from .. import db
from ..exports import workbook_bytes
from ..security import audit, claim_form_token, current_user, login_required
from ..util import UserError, clean
from ._common import period

bp = Blueprint("custom", __name__)

# key: (label, sql with a date column "d", [(col, label, type)])   type: text | date | num | money
DATASETS = OrderedDict([
    ("sales", ("Fuel sales by nozzle", """
        SELECT r.business_date AS d, n.name AS nozzle, n.fuel_code AS fuel, r.opening, r.closing, r.testing,
               (r.closing-r.opening-r.testing) AS litres, r.rate, ROUND((r.closing-r.opening-r.testing)*r.rate,2) AS amount
        FROM nozzle_readings r JOIN nozzles n ON n.id=r.nozzle_id""",
        [("d", "Date", "date"), ("nozzle", "Nozzle", "text"), ("fuel", "Fuel", "text"), ("opening", "Opening", "num"),
         ("closing", "Closing", "num"), ("testing", "Testing", "num"), ("litres", "Litres", "num"), ("rate", "Rate", "num"),
         ("amount", "Amount", "money")])),
    ("party", ("Party entries (credit, payments …)", """
        SELECT t.business_date AS d, p.name AS party, t.kind, t.fuel_code AS fuel, t.qty, t.rate, t.debit, t.credit,
               t.pay_mode, t.vehicle_no AS vehicle, t.challan_no AS challan, t.slip_no AS slip, t.receipt_no AS receipt,
               t.remarks
        FROM party_lines t JOIN parties p ON p.id=t.party_id WHERE NOT t.voided""",
        [("d", "Date", "date"), ("party", "Party", "text"), ("kind", "Type", "text"), ("fuel", "Fuel", "text"),
         ("qty", "Qty", "num"), ("rate", "Rate", "num"), ("debit", "Debit", "money"), ("credit", "Credit", "money"),
         ("pay_mode", "Paid by", "text"), ("vehicle", "Vehicle", "text"), ("challan", "Challan", "text"),
         ("slip", "Slip", "text"), ("receipt", "Receipt", "text"), ("remarks", "Remarks", "text")])),
    ("expenses", ("Expenses", """
        SELECT business_date AS d, category, description, amount,
               CASE WHEN from_counter THEN 'Counter' ELSE 'Owner' END AS paid_from, created_by AS by_user
        FROM expenses WHERE NOT voided""",
        [("d", "Date", "date"), ("category", "Category", "text"), ("description", "Description", "text"),
         ("amount", "Amount", "money"), ("paid_from", "Paid from", "text"), ("by_user", "Entered by", "text")])),
    ("digital", ("Digital collections", """
        SELECT dc.business_date AS d, cm.name AS mode, dc.amount FROM day_collections dc
        JOIN collection_modes cm ON cm.id=dc.mode_id WHERE dc.amount > 0""",
        [("d", "Date", "date"), ("mode", "Mode", "text"), ("amount", "Amount", "money")])),
    ("lube", ("Lube stock moves", """
        SELECT m.business_date AS d, p.name AS product, m.kind, m.qty, m.rate, m.amount, m.pay_mode
        FROM lube_moves m JOIN lube_products p ON p.id=m.product_id WHERE NOT m.voided""",
        [("d", "Date", "date"), ("product", "Product", "text"), ("kind", "Type", "text"), ("qty", "Qty", "num"),
         ("rate", "Rate", "num"), ("amount", "Amount", "money"), ("pay_mode", "Paid by", "text")])),
    ("purchases", ("Purchase bills", """
        SELECT b.business_date AS d, v.name AS vendor, b.bill_no, b.taxable, b.tax, b.other, b.total
        FROM purchase_bills b JOIN vendors v ON v.id=b.vendor_id WHERE NOT b.voided""",
        [("d", "Date", "date"), ("vendor", "Vendor", "text"), ("bill_no", "Bill no.", "text"), ("taxable", "Taxable", "money"),
         ("tax", "GST", "money"), ("other", "Other", "money"), ("total", "Total", "money")])),
    ("vendor", ("Vendor payments & bills", """
        SELECT t.business_date AS d, v.name AS vendor, t.kind, t.debit AS paid, t.credit AS billed, t.pay_mode, t.reference
        FROM vendor_txns t JOIN vendors v ON v.id=t.vendor_id WHERE NOT t.voided""",
        [("d", "Date", "date"), ("vendor", "Vendor", "text"), ("kind", "Type", "text"), ("paid", "Paid", "money"),
         ("billed", "Billed", "money"), ("pay_mode", "Paid by", "text"), ("reference", "Reference", "text")])),
    ("tanker", ("Tanker receipts (into your tanks)", """
        SELECT r.business_date AS d, t.name AS tank, t.fuel_code AS fuel, r.invoice_no, r.vehicle_no AS vehicle,
               r.invoice_qty_l AS invoice_litres, r.received_qty_l AS received_litres,
               (r.received_qty_l - r.invoice_qty_l) AS difference, r.invoice_amount
        FROM fuel_receipts r JOIN tanks t ON t.id=r.tank_id WHERE NOT r.voided""",
        [("d", "Date", "date"), ("tank", "Tank", "text"), ("fuel", "Fuel", "text"), ("invoice_no", "Invoice", "text"),
         ("vehicle", "Vehicle", "text"), ("invoice_litres", "Invoice L", "num"), ("received_litres", "Received L", "num"),
         ("difference", "Difference L", "num"), ("invoice_amount", "Invoice ₹", "money")])),
    ("staff", ("Staff payments", """
        SELECT sp.business_date AS d, s.name AS staff, sp.for_month AS month, sp.kind, sp.amount, sp.pay_mode
        FROM staff_payments sp JOIN staff s ON s.id=sp.staff_id WHERE NOT sp.voided""",
        [("d", "Date", "date"), ("staff", "Staff", "text"), ("month", "For month", "text"), ("kind", "Type", "text"),
         ("amount", "Amount", "money"), ("pay_mode", "Paid by", "text")])),
    ("bowser", ("Bowser", """
        SELECT m.business_date AS d, b.name AS bowser, m.kind, m.litres, m.rate, m.amount, m.customer, m.site, m.pay_mode
        FROM bowser_moves m JOIN bowsers b ON b.id=m.bowser_id WHERE NOT m.voided""",
        [("d", "Date", "date"), ("bowser", "Bowser", "text"), ("kind", "Type", "text"), ("litres", "Litres", "num"),
         ("rate", "Rate", "num"), ("amount", "Amount", "money"), ("customer", "Customer", "text"), ("site", "Site", "text"),
         ("pay_mode", "Paid by", "text")])),
    ("tanker_sales", ("Tanker sales", """
        SELECT business_date AS d, bill_no, customer, fuel_code AS fuel, vehicle_no AS vehicle, litres, delivered_l,
               rate, freight, amount, pay_mode FROM tanker_sales WHERE NOT voided""",
        [("d", "Date", "date"), ("bill_no", "Bill", "text"), ("customer", "Customer", "text"), ("fuel", "Fuel", "text"),
         ("vehicle", "Vehicle", "text"), ("litres", "Loaded L", "num"), ("delivered_l", "Delivered L", "num"),
         ("rate", "Rate", "num"), ("freight", "Freight", "money"), ("amount", "Amount", "money"),
         ("pay_mode", "Paid by", "text")])),
    ("store", ("Warehouse moves", """
        SELECT m.business_date AS d, i.name AS item, i.category, l.name AS place, m.kind, m.qty, m.amount, m.issued_to
        FROM store_moves m JOIN store_items i ON i.id=m.item_id JOIN store_locations l ON l.id=m.location_id
        WHERE NOT m.voided""",
        [("d", "Date", "date"), ("item", "Item", "text"), ("category", "Category", "text"), ("place", "Place", "text"),
         ("kind", "Type", "text"), ("qty", "Qty", "num"), ("amount", "Amount", "money"), ("issued_to", "Given to", "text")])),
    ("loyalty", ("Loyalty points", """
        SELECT t.business_date AS d, m.card_no, m.name AS member, t.kind, t.litres, t.points, t.value
        FROM loyalty_txns t JOIN loyalty_members m ON m.id=t.member_id WHERE NOT t.voided""",
        [("d", "Date", "date"), ("card_no", "Card", "text"), ("member", "Member", "text"), ("kind", "Type", "text"),
         ("litres", "Litres", "num"), ("points", "Points", "num"), ("value", "₹ redeemed", "money")])),
    ("bank", ("Bank statement lines", """
        SELECT l.txn_date AS d, a.name AS account, l.narration, l.debit, l.credit, COALESCE(l.match_kind, 'not matched') AS matched
        FROM bank_lines l JOIN bank_accounts a ON a.id=l.account_id""",
        [("d", "Date", "date"), ("account", "Account", "text"), ("narration", "Narration", "text"), ("debit", "Out", "money"),
         ("credit", "In", "money"), ("matched", "Matched", "text")])),
])
GROUPS = [("", "No grouping (every row)"), ("d", "Day"), ("month", "Month")]


def _spec(src):
    ds = src.get("ds") if src.get("ds") in DATASETS else "sales"
    cols_ok = [c for c, _, _ in DATASETS[ds][2]]
    cols = [c for c in (src.getlist("cols") if hasattr(src, "getlist") else src.get("cols", [])) if c in cols_ok] or cols_ok
    group = src.get("group") or ""
    if group not in [g for g, _ in GROUPS] + [c for c, _, t in DATASETS[ds][2] if t == "text"]:
        group = ""
    return {"ds": ds, "cols": cols, "group": group, "q": (src.get("q") or "").strip()[:60],
            "sort": src.get("sort") if src.get("sort") in cols_ok + ["month"] else "d", "desc": src.get("desc") == "1"}


def run(cur, spec, start, end):
    label, base, columns = DATASETS[spec["ds"]]
    types = {c: t for c, _, t in columns}
    labels = {c: lab for c, lab, _ in columns}
    params = [start, end]
    where = "x.d BETWEEN %s AND %s"
    if spec["q"]:
        texts = [c for c, _, t in columns if t == "text"]
        if texts:
            where += " AND (" + " OR ".join(f"CAST(x.{c} AS TEXT) ILIKE %s" for c in texts) + ")"
            params += [f"%{spec['q']}%"] * len(texts)
    g = spec["group"]
    if g:
        key = "to_char(x.d, 'YYYY-MM')" if g == "month" else f"x.{g}"
        glabel = "Month" if g == "month" else labels[g]
        nums = [c for c in spec["cols"] if types[c] in ("num", "money") and c != g]
        sel = ", ".join([f"{key} AS grp", "COUNT(*) AS n"] + [f"SUM(x.{c}) AS {c}" for c in nums])
        cur.execute(f"SELECT {sel} FROM ({base}) x WHERE {where} GROUP BY 1 ORDER BY 1 {'DESC' if spec['desc'] else ''}", params)
        heads = [("grp", glabel, "date" if g == "d" else "text"), ("n", "Entries", "num")] + \
                [(c, labels[c], types[c]) for c in nums]
    else:
        sel = ", ".join(f"x.{c}" for c in spec["cols"])
        order = spec["sort"] if spec["sort"] in spec["cols"] else "d"
        cur.execute(f"SELECT {sel} FROM ({base}) x WHERE {where} ORDER BY x.{order} {'DESC' if spec['desc'] else ''} LIMIT 20000",
                    params)
        heads = [(c, labels[c], types[c]) for c in spec["cols"]]
    rows = cur.fetchall()
    totals = {h[0]: sum((r[h[0]] or 0) for r in rows) for h in heads if h[2] in ("num", "money")}
    return {"title": label, "heads": heads, "rows": rows, "totals": totals}


@bp.route("/custom-reports")
@login_required("reports")
def index():
    start, end = period(30)
    spec = _spec(request.args)
    with db.tx() as cur:
        res = run(cur, spec, start, end) if request.args.get("ds") else None
        cur.execute("SELECT * FROM saved_reports ORDER BY name")
        saved = cur.fetchall()
    fmt = request.args.get("fmt")
    if res and fmt in ("csv", "xlsx"):
        name = f"{res['title']} {start:%d-%m-%Y} to {end:%d-%m-%Y}"
        if fmt == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow([h[1] for h in res["heads"]])
            for r in res["rows"]:
                w.writerow([r[h[0]] for h in res["heads"]])
            return Response(buf.getvalue(), mimetype="text/csv",
                            headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})
        money_cols = tuple(i + 1 for i, h in enumerate(res["heads"]) if h[2] == "money")
        from ..storage import deliver
        return deliver(workbook_bytes([(res["title"][:31], [h[1] for h in res["heads"]],
                                        [[r[h[0]] for h in res["heads"]] for r in res["rows"]], money_cols)]),
                       name + ".xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    return render_template("books/custom.html", DATASETS=DATASETS, GROUPS=GROUPS, spec=spec, res=res, saved=saved,
                           start=start, end=end)


@bp.route("/custom-reports/save", methods=["POST"])
@login_required("reports")
def save():
    name = clean(request.form.get("name"), 80)
    if not name:
        raise UserError("Name the report.")
    spec = _spec(request.form)
    spec["days"] = int(request.form.get("days") or 30)
    with db.tx() as cur:
        claim_form_token(cur)
        cur.execute("INSERT INTO saved_reports (name, spec, created_by) VALUES (%s,%s,%s) RETURNING id",
                    (name, json.dumps(spec), current_user()["username"]))
        audit(cur, "create", "saved_report", cur.fetchone()["id"], f"Saved report '{name}'")
    flash(f"Report '{name}' saved.", "success")
    return redirect(url_for("custom.index"))


@bp.route("/custom-reports/<int:rid>")
@login_required("reports")
def open_saved(rid):
    with db.tx() as cur:
        cur.execute("SELECT * FROM saved_reports WHERE id=%s", (rid,))
        r = cur.fetchone()
    if not r:
        abort(404)
    s = r["spec"]
    from datetime import timedelta
    from ..util import today
    args = {"ds": s["ds"], "cols": s["cols"], "group": s.get("group", ""), "q": s.get("q", ""), "sort": s.get("sort", "d"),
            "desc": "1" if s.get("desc") else "", "start": (today() - timedelta(days=int(s.get("days") or 30))).isoformat(),
            "end": today().isoformat()}
    return redirect(url_for("custom.index", **args))


@bp.route("/custom-reports/<int:rid>/delete", methods=["POST"])
@login_required("reports")
def delete(rid):
    with db.tx() as cur:
        cur.execute("DELETE FROM saved_reports WHERE id=%s RETURNING name", (rid,))
        r = cur.fetchone()
        if r:
            audit(cur, "delete", "saved_report", rid, f"Deleted saved report '{r['name']}'")
    flash("Saved report removed.", "success")
    return redirect(url_for("custom.index"))
