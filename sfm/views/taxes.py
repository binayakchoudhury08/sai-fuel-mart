"""GST & VAT reports. Petrol and diesel are outside GST and carry state VAT inside the pump price, so the VAT
report splits each fuel's sale into value and VAT. Lube and store sales carry GST inside the selling price:
B2B (party with GSTIN), B2C (everyone else) and the HSN summary, as GSTR-1 asks. The purchase register
gives the GST paid on purchase bills (input tax)."""
from collections import OrderedDict
from decimal import Decimal

from flask import Blueprint, flash, render_template, request, url_for

from .. import db
from ..books import q2
from ..exports import workbook_bytes
from ..security import audit, login_required
from ..util import ZERO, to_dec
from ._common import go_back, period

bp = Blueprint("taxes", __name__)


def _split(gross, rate):
    """Price includes tax → (taxable, tax)."""
    gross, rate = Decimal(gross), Decimal(rate)
    taxable = q2(gross * 100 / (100 + rate)) if rate else q2(gross)
    return taxable, q2(gross - taxable)


def build(cur, start, end):
    cur.execute("""SELECT f.code, f.name, f.vat_rate, f.hsn,
                          COALESCE(SUM(r.closing-r.opening-r.testing),0) AS qty,
                          COALESCE(SUM(ROUND((r.closing-r.opening-r.testing)*r.rate,2)),0) AS amount
                   FROM fuels f LEFT JOIN nozzles n ON n.fuel_code=f.code
                   LEFT JOIN nozzle_readings r ON r.nozzle_id=n.id AND r.business_date BETWEEN %s AND %s
                   GROUP BY f.code ORDER BY f.sort""", (start, end))
    vat = []
    for f in cur.fetchall():
        tx, t = _split(f["amount"], f["vat_rate"])
        vat.append(dict(f, taxable=tx, tax=t))
    # outward GST lines: lube sales and store sales
    cur.execute("""SELECT m.business_date, m.id, 'Lube' AS src, p.name AS item, p.hsn, p.gst_rate, p.unit, -m.qty AS qty, m.amount,
                          pa.name AS party, pa.gstin
                   FROM lube_moves m JOIN lube_products p ON p.id=m.product_id
                   LEFT JOIN party_txns pt ON pt.id=m.party_txn_id LEFT JOIN parties pa ON pa.id=pt.party_id
                   WHERE m.kind='sale' AND NOT m.voided AND m.business_date BETWEEN %s AND %s
                   UNION ALL
                   SELECT m.business_date, m.id, 'Store', i.name, i.hsn, i.gst_rate, i.unit, -m.qty, m.amount, NULL, NULL
                   FROM store_moves m JOIN store_items i ON i.id=m.item_id
                   WHERE m.kind='sale' AND NOT m.voided AND m.business_date BETWEEN %s AND %s
                   ORDER BY 1, 2""", (start, end, start, end))
    b2b, b2c, hsn = [], OrderedDict(), OrderedDict()
    for r in cur.fetchall():
        tx, t = _split(r["amount"], r["gst_rate"])
        line = dict(r, taxable=tx, tax=t)
        if r["gstin"]:
            b2b.append(line)
        else:
            k = Decimal(r["gst_rate"])
            b = b2c.setdefault(k, {"rate": k, "taxable": ZERO, "tax": ZERO, "gross": ZERO})
            b["taxable"] += tx
            b["tax"] += t
            b["gross"] += Decimal(r["amount"])
        h = hsn.setdefault((r["hsn"] or "—", Decimal(r["gst_rate"]), r["unit"]),
                           {"hsn": r["hsn"] or "—", "rate": Decimal(r["gst_rate"]), "unit": r["unit"], "qty": ZERO,
                            "taxable": ZERO, "tax": ZERO, "desc": r["item"]})
        h["qty"] += Decimal(r["qty"])
        h["taxable"] += tx
        h["tax"] += t
    cur.execute("""SELECT b.business_date, b.bill_no, b.igst, b.taxable, b.tax, b.total, v.name, v.gstin
                   FROM purchase_bills b JOIN vendors v ON v.id=b.vendor_id
                   WHERE NOT b.voided AND b.business_date BETWEEN %s AND %s ORDER BY b.business_date, b.id""", (start, end))
    purchases = [dict(r) for r in cur.fetchall()]
    for p in purchases:
        t = Decimal(p["tax"])
        p["igst_amt"] = t if p["igst"] else ZERO
        p["cgst"] = ZERO if p["igst"] else q2(t / 2)
        p["sgst"] = ZERO if p["igst"] else t - q2(t / 2)
    out_tax = sum((x["tax"] for x in hsn.values()), ZERO)
    in_tax = sum((Decimal(p["tax"]) for p in purchases if p["gstin"]), ZERO)
    return {"vat": vat, "b2b": b2b, "b2c": list(b2c.values()), "hsn": list(hsn.values()), "purchases": purchases,
            "out_tax": out_tax, "in_tax": in_tax, "net": out_tax - in_tax,
            "vat_total": sum((v["tax"] for v in vat), ZERO)}


@bp.route("/gst-vat")
@login_required("reports")
def index():
    start, end = period(30)
    if not request.args.get("start") and not request.args.get("preset"):
        from ..util import today
        t = today()
        start, end = t.replace(day=1), t
    with db.tx() as cur:
        r = build(cur, start, end)
    return render_template("books/taxes.html", r=r, start=start, end=end)


@bp.route("/gst-vat/rates", methods=["POST"])
@login_required("setup")
def rates():
    with db.tx() as cur:
        cur.execute("SELECT code FROM fuels")
        for f in cur.fetchall():
            if f"vat_{f['code']}" in request.form:
                v = to_dec(request.form.get(f"vat_{f['code']}"), f"VAT % of {f['code']}")
                cur.execute("UPDATE fuels SET vat_rate=%s WHERE code=%s", (v, f["code"]))
        cur.execute("SELECT id FROM lube_products")
        for p in cur.fetchall():
            if f"gst_{p['id']}" in request.form:
                cur.execute("UPDATE lube_products SET gst_rate=%s, hsn=%s WHERE id=%s",
                            (to_dec(request.form.get(f"gst_{p['id']}"), "GST %"),
                             "".join(ch for ch in request.form.get(f"hsn_{p['id']}", "") if ch.isdigit())[:8], p["id"]))
        audit(cur, "update", "settings", "tax_rates", "VAT / GST rates")
    flash("Tax rates saved.", "success")
    return go_back(url_for("taxes.index"))


@bp.route("/gst-vat/rates")
@login_required("setup")
def rates_page():
    with db.tx() as cur:
        cur.execute("SELECT * FROM fuels ORDER BY sort")
        fl = cur.fetchall()
        cur.execute("SELECT * FROM lube_products WHERE active ORDER BY name")
        lubes = cur.fetchall()
    return render_template("books/tax_rates.html", fuels=fl, lubes=lubes)


@bp.route("/gst-vat.xlsx")
@login_required("reports")
def xlsx():
    start, end = period(30)
    with db.tx() as cur:
        r = build(cur, start, end)
    sheets = [
        ("VAT on fuel", ["Fuel", "Litres", "Sale (incl. VAT)", "VAT %", "Value", "VAT"],
         [[v["name"], v["qty"], v["amount"], v["vat_rate"], v["taxable"], v["tax"]] for v in r["vat"]], (3, 5, 6)),
        ("B2B", ["Date", "Source", "Party", "GSTIN", "Item", "HSN", "Qty", "GST %", "Taxable", "IGST/CGST+SGST", "Total"],
         [[x["business_date"], x["src"], x["party"], x["gstin"], x["item"], x["hsn"], x["qty"], x["gst_rate"], x["taxable"],
           x["tax"], x["amount"]] for x in r["b2b"]], (9, 10, 11)),
        ("B2C", ["GST %", "Taxable", "Tax", "Total"], [[b["rate"], b["taxable"], b["tax"], b["gross"]] for b in r["b2c"]],
         (2, 3, 4)),
        ("HSN summary", ["HSN", "Description", "Unit", "Qty", "GST %", "Taxable", "Tax"],
         [[h["hsn"], h["desc"], h["unit"], h["qty"], h["rate"], h["taxable"], h["tax"]] for h in r["hsn"]], (6, 7)),
        ("Purchases (input GST)", ["Date", "Bill", "Vendor", "GSTIN", "Taxable", "CGST", "SGST", "IGST", "Total"],
         [[p["business_date"], p["bill_no"], p["name"], p["gstin"], p["taxable"], p["cgst"], p["sgst"], p["igst_amt"],
           p["total"]] for p in r["purchases"]], (5, 6, 7, 8, 9)),
    ]
    from ..storage import deliver
    return deliver(workbook_bytes(sheets), f"GST VAT {start:%d-%m-%Y} to {end:%d-%m-%Y}.xlsx",
                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


