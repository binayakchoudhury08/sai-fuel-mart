"""FleetPump console: Pricing (owner only), Billing & renewals board, invoice PDF / share / WhatsApp."""
import io
import json
import re
from datetime import date, timedelta
from urllib.parse import quote

from flask import abort, flash, redirect, render_template, request, send_file, url_for

from .. import db
from .. import fleet_billing as fb
from ..security import audit, claim_form_token, current_user, login_required
from ..util import UserError
from .fleet import _master_only, _pump, bp
from .fleet_biz import _next_number, _seller, compute, words


def _owner_only():
    if (current_user() or {}).get("role") != "owner":
        raise UserError("Only the owner can change pricing and billing.")


def _num(v, what):
    s = str(v or "").replace(",", "").replace("₹", "").strip()
    if not s:
        return 0.0
    try:
        x = round(float(s), 2)
    except ValueError:
        raise UserError(f"{what}: “{v}” is not a number.")
    if x < 0:
        raise UserError(f"{what} cannot be negative.")
    return x


# ------------------------------------------------------------------ pricing (Settings → Pricing)
@bp.route("/fleet/pricing", methods=["GET", "POST"])
@login_required("owner")
def pricing():
    _master_only()
    with db.tx() as cur:
        pr = fb.pricing(cur)
        if request.method == "POST":
            _owner_only()
            claim_form_token(cur)
            f = request.form
            plans, seen = [], set()
            for i, name in enumerate(f.getlist("p_name")):
                name = (name or "").strip()[:60]
                if not name or (f.getlist("p_delete")[i] if i < len(f.getlist("p_delete")) else "") == "1":
                    continue
                pid = (f.getlist("p_id")[i] or "").strip() or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
                while pid in seen:
                    pid += "-2"
                seen.add(pid)
                g = lambda k: _num(f.getlist(k)[i], f"{name} — {k[2:].replace('_', ' ')}")
                outl = f.getlist("p_outlets")[i] if i < len(f.getlist("p_outlets")) else "1"
                plans.append({"id": pid, "name": name, "outlets": max(1, min(20, int(outl) if str(outl).isdigit() else 1)), "desc": (f.getlist("p_desc")[i] or "").strip()[:300],
                              "first": {"monthly": g("p_f_monthly"), "quarterly": g("p_f_quarterly"), "yearly": g("p_f_yearly")},
                              "loyalty": {"monthly": g("p_l_monthly"), "quarterly": g("p_l_quarterly"), "yearly": g("p_l_yearly")},
                              "setup": g("p_setup")})
            days = sorted({int(x) for x in re.findall(r"\d+", f.get("remind_days") or "") if int(x) <= 120}, reverse=True)
            wa = fb.wa_number(f.get("admin_whatsapp"))
            if wa and len(wa) < 11:
                raise UserError("WhatsApp number: write 10 digits, e.g. 7008246057.")
            pr.update({"plans": plans, "product": (f.get("product") or "").strip()[:80] or fb.DEFAULT["product"], "gst_rate": _num(f.get("gst_rate"), "GST rate"),
                       "prices_include_gst": f.get("prices_include_gst") == "1", "admin_whatsapp": wa,
                       "remind_days": days or [30, 15, 7, 3, 1, 0], "sac": (f.get("sac") or "").strip()[:10],
                       "offer_note": (f.get("offer_note") or "").strip()[:1500]})
            fb.save_pricing(cur, pr)
            audit(cur, "update", "fleet_pricing", 0, f"Fleet: pricing saved ({len(plans)} plan(s), GST {pr['gst_rate']}%)")
            flash("Pricing saved. Every pump on a plan now uses these prices.", "success")
            return redirect(url_for("fleet.pricing"))
        cur.execute("SELECT bill_plan, COUNT(*) AS n FROM fleet_pumps WHERE NOT bill_free GROUP BY bill_plan")
        used = {r["bill_plan"]: r["n"] for r in cur.fetchall()}
    return render_template("fleet/pricing.html", pr=pr, used=used, can_edit=current_user()["role"] == "owner")


# ------------------------------------------------------------------ billing board
@bp.route("/fleet/billing")
@login_required("owner")
def billing():
    _master_only()
    with db.tx() as cur:
        pr, rows, unpaid, k = fb.board(cur)
        last = fb._get(cur, "fleet_billing_last", {}) or {}
    show = request.args.get("show", "all")
    order = {"expired": 0, "due": 1, "nodate": 2, "noplan": 3, "ok": 4, "free": 5}
    rows.sort(key=lambda r: (order.get(r["state"], 9), r["left"] if r["left"] is not None else 99999))
    if show != "all":
        rows_f = [r for r in rows if r["state"] == show or (show == "paying" and r["state"] not in ("free",))]
    else:
        rows_f = rows
    text, _ = fb.summary_text(rows, unpaid, k, pr)
    from .. import wa
    return render_template("fleet/billing.html", pr=pr, rows=rows_f, all_rows=rows, unpaid=unpaid, k=k, show=show,
                           cycles=fb.CYCLES, wa_text=text, admin_wa=fb.wa_number(pr.get("admin_whatsapp")),
                           wa_ready=wa.ready(), last=last, today=date.today(), can_edit=current_user()["role"] == "owner")


@bp.route("/fleet/billing/<int:pid>", methods=["POST"])
@login_required("owner")
def billing_save(pid):
    _master_only()
    _owner_only()
    f = request.form
    with db.tx() as cur:
        claim_form_token(cur)
        p = _pump(cur, pid)
        pr = fb.pricing(cur)
        free = f.get("bill_free") == "1"
        plan = f.get("bill_plan") or ""
        if plan and not fb.plan_of(pr, plan):
            raise UserError("Choose a plan from the list (Settings → Pricing).")
        cyc = f.get("bill_cycle") if f.get("bill_cycle") in fb.CYCLES else "yearly"
        try:
            start = date.fromisoformat(f["bill_start"]) if f.get("bill_start") else None
            until = date.fromisoformat(f["valid_until"]) if f.get("valid_until") else p["valid_until"]
        except ValueError:
            raise UserError("Dates must be real dates.")
        price = _num(f.get("bill_price"), "Special price")
        cur.execute("""UPDATE fleet_pumps SET bill_plan=%s, bill_cycle=%s, bill_start=%s, bill_free=%s, bill_free_note=%s,
                       bill_price=%s, bill_gst=%s, valid_until=%s WHERE id=%s""",
                    (plan, cyc, start, free, (f.get("bill_free_note") or "").strip()[:120], price,
                     f.get("bill_gst") == "1", until, pid))
        audit(cur, "update", "fleet_pump", pid,
              f"Fleet: billing for “{p['name']}” — " + ("FREE pump" if free else f"{plan or 'no plan'} · {cyc}"
                                                       + (f" · special ₹{price:,.0f}" if price else "")))
    flash(f"Billing saved for {p['name']}.", "success")
    return redirect(url_for("fleet.billing", show=request.args.get("show", "all")) + f"#p{pid}")


@bp.route("/fleet/billing/<int:pid>/invoice", methods=["POST"])
@login_required("owner")
def billing_invoice(pid):
    """One click: invoice for the pump's next cycle at its plan price (first-year or loyalty), with or without GST."""
    _master_only()
    f = request.form
    with db.tx() as cur:
        claim_form_token(cur)
        p = dict(_pump(cur, pid))
        pr = fb.pricing(cur)
        r = fb.row(pr, p)
        if p["bill_free"]:
            raise UserError(f"{p['name']} is a free pump — no invoice.")
        if r["price"] <= 0:
            raise UserError(f"No price for {p['name']}. Choose a plan (or a special price) first.")
        mode = f.get("gst_mode") if f.get("gst_mode") in ("cgst_sgst", "igst", "none") else "cgst_sgst"
        rate = float(pr.get("gst_rate") or 0)
        price = r["price"]
        if mode != "none" and pr.get("prices_include_gst") and rate:
            price = round(price / (1 + rate / 100), 2)            # line shows the taxable value; GST is added on top
        phase = "first-year price" if r["phase"] == "first" else "loyalty renewal (after 12 months)"
        desc = fb.line_desc(pr, r["cycle"], r["phase"], (r["period_from"], r["period_to"]))
        lines = [{"desc": desc, "pump_id": pid, "qty": 1, "rate": price, "discount": f.get("discount") or 0,
                  "hsn": pr.get("sac") or ""}]
        setup = float((r["plan"] or {}).get("setup") or 0)
        if f.get("add_setup") == "1" and setup > 0:
            lines.append({"desc": f"One-time setup — {p['name']}", "pump_id": pid, "qty": 1, "rate": setup,
                          "discount": 0, "hsn": pr.get("sac") or ""})
        out, sub, disc, taxable, grate, gst, total = compute(lines, mode, rate)
        if p["owner_id"]:
            cur.execute("SELECT * FROM fleet_owners WHERE id=%s", (p["owner_id"],))
            o = cur.fetchone()
            bill = (o["name"], o["address"] or o["area"], o["phone"], o["gstin"], "owner")
        else:
            bill = (p["owner_name"] or p["name"], p["address"] or p["place"], p["owner_phone"] or p["phone"], p["gstin"], "pump")
        d = date.today()
        due = p["valid_until"] if p["valid_until"] and p["valid_until"] >= d else d + timedelta(days=7)
        number = _next_number(cur, d)
        cur.execute("""INSERT INTO fleet_invoices (number, inv_date, due_date, owner_id, bill_to, bill_name, bill_address,
                       bill_phone, bill_gstin, gst_mode, gst_rate, lines, subtotal, discount, taxable, gst_amount, total,
                       renew_months, notes, created_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       RETURNING id""",
                    (number, d, due, p["owner_id"], bill[4], bill[0], bill[1] or "", bill[2] or "", (bill[3] or "").upper(),
                     mode, grate, json.dumps(out), sub, disc, taxable, gst, total, r["months"],
                     f"{r['cycle_label']} plan · {phase}." + (f" Loyalty pricing starts {r['switch']:%d %b %Y}." if r["switch"] and r["phase"] == "first" else ""),
                     current_user()["username"]))
        iid = cur.fetchone()["id"]
        audit(cur, "create", "fleet_invoice", iid, f"Fleet: invoice {number} from billing — {p['name']} — ₹{total:,.2f}")
    flash(f"Invoice {number} made for {p['name']} — ₹{total:,.2f}. Download the PDF or send it on WhatsApp.", "success")
    return redirect(url_for("fleet.invoice", iid=iid))


@bp.route("/fleet/billing/whatsapp", methods=["POST"])
@login_required("owner")
def billing_whatsapp():
    """Send today's billing update to the admin's WhatsApp now."""
    _master_only()
    from .. import wa
    with db.tx() as cur:                       # no single-use form token: pressing it twice is harmless
        pr, rows, unpaid, k = fb.board(cur)
        text, _ = fb.summary_text(rows, unpaid, k, pr)
    to = fb.wa_number(pr.get("admin_whatsapp"))
    if not to:
        raise UserError("Write your WhatsApp number in Pricing first.")
    if wa.ready() and wa.send_text(to, text):
        flash(f"Sent to WhatsApp +{to}.", "success")
        return redirect(url_for("fleet.billing"))
    return redirect(f"https://wa.me/{to}?text={quote(text, safe='')}")


# ------------------------------------------------------------------ owner's signature (printed on every invoice)
def signature(cur):
    v = fb._get(cur, "fleet_signature", "") or ""
    return v if isinstance(v, str) and v.startswith("data:image/png;base64,") else ""


def clean_signature(raw):
    """Any picture of a signature → transparent PNG, ink only, trimmed, max 640×220."""
    from PIL import Image, ImageOps
    img = Image.open(io.BytesIO(raw))
    img = ImageOps.exif_transpose(img).convert("RGBA")
    if img.width * img.height > 25_000_000:
        raise UserError("That picture is too big.")
    gray = ImageOps.grayscale(img.convert("RGB"))
    alpha = img.getchannel("A")
    # ink = dark pixels; paper (light) becomes transparent
    ink = gray.point(lambda v: 255 if v < 150 else (0 if v > 200 else int((200 - v) * 255 / 50)))
    from PIL import ImageChops
    mask = ImageChops.multiply(ink, alpha)
    box = mask.getbbox()
    if not box:
        raise UserError("No signature found in that picture — sign with a dark pen on white paper, or draw it here.")
    mask = mask.crop(box)
    out = Image.new("RGBA", mask.size, (12, 28, 77, 0))
    out.putalpha(mask)
    out.thumbnail((640, 220))
    buf = io.BytesIO()
    out.save(buf, "PNG")
    import base64
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


@bp.route("/fleet/signature", methods=["POST"])
@login_required("owner")
def save_signature():
    _master_only()
    _owner_only()
    import base64
    with db.tx() as cur:
        claim_form_token(cur)
        if request.form.get("act") == "remove":
            fb._put(cur, "fleet_signature", "")
            audit(cur, "update", "fleet_pricing", 0, "Fleet: invoice signature removed")
            flash("Signature removed from invoices.", "success")
            return redirect(url_for("fleet.invoices") + "#sign")
        up = request.files.get("sig_file")
        if up and up.filename:
            raw = up.read(8_000_001)
            if len(raw) > 8_000_000:
                raise UserError("Picture is over 8 MB.")
        else:
            d = request.form.get("sig_data") or ""
            if not d.startswith("data:image/png;base64,"):
                raise UserError("Sign in the box first (or upload a photo of your signature).")
            raw = base64.b64decode(d.split(",", 1)[1][:3_000_000])
        try:
            png = clean_signature(raw)
        except UserError:
            raise
        except Exception:
            raise UserError("Could not read that picture. Use a PNG or JPG photo.")
        fb._put(cur, "fleet_signature", png)
        audit(cur, "update", "fleet_pricing", 0, "Fleet: invoice signature saved")
    flash("Signature saved — it is now on every invoice and PDF.", "success")
    return redirect(url_for("fleet.invoices") + "#sign")


# ------------------------------------------------------------------ invoice PDF + share link
def _inv_ctx(cur, inv):
    seller = _seller(cur)
    ids = [ln.get("pump_id") for ln in inv["lines"] if ln.get("pump_id")]
    cur.execute("SELECT name FROM fleet_pumps WHERE id = ANY(%s) ORDER BY name", (ids or [0],))
    return seller, [r["name"] for r in cur.fetchall()]


def _draw_paid(c, cx, cy, size, when=""):
    """Red PAID — THANK YOU rubber stamp, drawn as vectors (no outside image)."""
    import math
    from reportlab.lib import colors
    red = colors.HexColor("#E3061B")
    c.saveState()
    c.translate(cx, cy)
    c.rotate(14)
    try:
        c.setFillAlpha(0.88); c.setStrokeAlpha(0.88)
    except Exception:
        pass
    R = size / 2
    p = c.beginPath()
    for i in range(72):
        a = i * math.pi / 36
        r = R if i % 2 == 0 else R * 0.91
        (p.moveTo if i == 0 else p.lineTo)(r * math.cos(a), r * math.sin(a))
    p.close()
    c.setFillColor(red); c.drawPath(p, stroke=0, fill=1)
    c.setFillColor(colors.white); c.circle(0, 0, R * 0.84, stroke=0, fill=1)
    c.setStrokeColor(red); c.setLineWidth(R * 0.04); c.circle(0, 0, R * 0.80, stroke=1, fill=0)
    c.setLineWidth(R * 0.03); c.arc(-R * .57, -R * .57, R * .57, R * .57, 200, 250)
    c.setFillColor(red)
    fs = R * 0.17
    c.setFont("Helvetica-Bold", fs)
    for top in (True, False):                                  # THANK YOU around the ring
        word = "THANK YOU"
        span = 95.0
        rr = R * (0.66 if top else 0.70)
        for k, ch in enumerate(word):
            ang = (90 + span / 2 - k * span / (len(word) - 1)) if top else (270 - span / 2 + k * span / (len(word) - 1))
            a = math.radians(ang)
            c.saveState()
            c.translate(rr * math.cos(a), rr * math.sin(a))
            c.rotate(ang - 90 if top else ang + 90)
            c.drawCentredString(0, -fs * (0.35 if top else 0.35), ch)
            c.restoreState()
    for x, y in ((-R * .66, 0), (R * .66, 0)):
        c.circle(x, y, R * 0.03, stroke=0, fill=1)
    c.setFont("Helvetica-Bold", R * 0.50)
    c.drawCentredString(0, -R * 0.16, "PAID")
    if when:
        c.setFont("Helvetica-Bold", R * 0.10)
        c.drawCentredString(0, -R * 0.38, when)
    c.restoreState()


def invoice_pdf(inv, seller, pump_names, sign=""):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm, topMargin=12 * mm, bottomMargin=12 * mm,
                            title=f"Invoice {inv['number']}", author=seller.get("name", "BR LABS"))
    navy, blue = colors.HexColor("#0A1630"), colors.HexColor("#1E4FD8")
    st = lambda size=9, bold=False, color=navy, align=0: ParagraphStyle("x", fontName="Helvetica-Bold" if bold else "Helvetica",
                                                                         fontSize=size, leading=size * 1.3, textColor=color, alignment=align)
    m = lambda v: f"Rs. {float(v):,.2f}"
    gst = inv["gst_mode"] != "none"
    left = [Paragraph(seller.get("name", "BR LABS"), st(15, True)), Paragraph(seller.get("address", "") or "", st()),
            Paragraph(" · ".join(x for x in (seller.get("phone"), seller.get("email")) if x), st())]
    if seller.get("gstin"):
        left.append(Paragraph(f"<b>GSTIN:</b> {seller['gstin']}" + (f" · {seller['state']}" if seller.get("state") else ""), st()))
    right = [Paragraph("TAX INVOICE" if gst else "INVOICE", st(17, True, blue, 2)), Paragraph(f"<b>{inv['number']}</b>", st(10, align=2)),
             Paragraph(f"Date: {inv['inv_date']:%d %b %Y}", st(align=2))]
    if inv.get("due_date"):
        right.append(Paragraph(f"Due: {inv['due_date']:%d %b %Y}", st(align=2)))
    if inv["status"] in ("paid", "cancelled"):
        right.append(Paragraph(inv["status"].upper(), st(12, True, colors.HexColor("#E3061B"), 2)))
    head = Table([[left, right]], colWidths=[110 * mm, 72 * mm])
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, 0), 1.5, navy),
                              ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    bill = [Paragraph("BILL TO", st(8, True, colors.HexColor("#6B7394"))), Paragraph(inv["bill_name"], st(11, True)),
            Paragraph(inv.get("bill_address") or "", st())]
    if inv.get("bill_phone"):
        bill.append(Paragraph(f"Phone: {inv['bill_phone']}", st()))
    if inv.get("bill_gstin"):
        bill.append(Paragraph(f"<b>GSTIN:</b> {inv['bill_gstin']}", st()))
    forp = [Paragraph("FOR", st(8, True, colors.HexColor("#6B7394"))), Paragraph(", ".join(pump_names) or "—", st())]
    parties = Table([[bill, forp]], colWidths=[100 * mm, 82 * mm])
    parties.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 8)]))
    rows = [["#", "Description", "HSN/SAC", "Qty", "Rate", "Discount", "Amount"]]
    for i, ln in enumerate(inv["lines"], 1):
        rows.append([str(i), Paragraph(ln.get("desc", ""), st()), ln.get("hsn") or "", f"{float(ln.get('qty') or 1):g}",
                     m(ln.get("rate")), m(ln["discount"]) if float(ln.get("discount") or 0) else "—", m(ln.get("amount"))])
    t = Table(rows, colWidths=[8 * mm, 80 * mm, 18 * mm, 10 * mm, 24 * mm, 20 * mm, 24 * mm], repeatRows=1)
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EEF3FF")), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                           ("FONTSIZE", (0, 0), (-1, -1), 8.5), ("ALIGN", (3, 0), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                           ("LINEBELOW", (0, 0), (-1, -1), 0.4, colors.HexColor("#DDE2F2"))]))
    sums = [["Subtotal", m(inv["subtotal"])]]
    if float(inv["discount"] or 0):
        sums.append(["Discount", "- " + m(inv["discount"])])
    if gst:
        sums.append(["Taxable value", m(inv["taxable"])])
        if inv["gst_mode"] == "cgst_sgst":
            half = round(float(inv["gst_amount"]) / 2, 2)
            sums += [[f"CGST {float(inv['gst_rate']) / 2:g}%", m(half)], [f"SGST {float(inv['gst_rate']) / 2:g}%", m(float(inv["gst_amount"]) - half)]]
        else:
            sums.append([f"IGST {float(inv['gst_rate']):g}%", m(inv["gst_amount"])])
    sums.append(["TOTAL", m(inv["total"])])
    if float(inv["paid"] or 0):
        sums += [["Paid", m(inv["paid"])], ["Balance", m(float(inv["total"]) - float(inv["paid"]))]]
    s = Table(sums, colWidths=[40 * mm, 34 * mm], hAlign="RIGHT")
    ti = [i for i, x in enumerate(sums) if x[0] == "TOTAL"][0]
    s.setStyle(TableStyle([("ALIGN", (1, 0), (1, -1), "RIGHT"), ("FONTSIZE", (0, 0), (-1, -1), 9),
                           ("FONTNAME", (0, ti), (-1, ti), "Helvetica-Bold"), ("FONTSIZE", (0, ti), (-1, ti), 11),
                           ("LINEABOVE", (0, ti), (-1, ti), 1.2, navy)]))
    story = [head, parties, Spacer(1, 4), t, Spacer(1, 6), s, Spacer(1, 6),
             Paragraph(f"<b>In words:</b> {words(float(inv['total']))}", st())]
    pay = [x for x in (f"UPI: {seller['upi']}" if seller.get("upi") else "", seller.get("bank") or "") if x]
    if pay:
        story += [Spacer(1, 8), Paragraph("<b>Pay to</b><br/>" + "<br/>".join(pay).replace("\n", "<br/>"), st())]
    if inv.get("notes"):
        story += [Spacer(1, 6), Paragraph(f"<b>Note:</b> {inv['notes']}", st())]
    if seller.get("terms"):
        story += [Spacer(1, 6), Paragraph(seller["terms"].replace("\n", "<br/>"), st(8, color=colors.HexColor("#6B7394")))]
    story += [Spacer(1, 14), Paragraph(f"For {seller.get('name', 'BR LABS')}", st(9, align=2))]
    if sign:
        import base64
        from reportlab.platypus import Image as RLImage
        from PIL import Image as PILImage
        raw = base64.b64decode(sign.split(",", 1)[1])
        w, h = PILImage.open(io.BytesIO(raw)).size
        sw = min(48 * mm, 18 * mm * w / max(h, 1))
        story.append(RLImage(io.BytesIO(raw), width=sw, height=sw * h / max(w, 1), hAlign="RIGHT"))
    else:
        story.append(Spacer(1, 18))
    story.append(Paragraph("Authorised signatory", st(9, align=2)))
    if not gst:
        story += [Spacer(1, 10), Paragraph("GST not charged on this invoice.", st(8, color=colors.HexColor("#6B7394")))]
    paid = inv["status"] == "paid"
    last = (inv.get("payments") or [{}])[-1].get("date", "") if paid else ""
    try:
        when = date.fromisoformat(last).strftime("%d %b %Y") if last else ""
    except ValueError:
        when = ""

    from reportlab.pdfgen.canvas import Canvas

    class StampCanvas(Canvas):                     # stamp goes ON TOP of page 1, like a real rubber stamp
        def showPage(self):
            if paid and self.getPageNumber() == 1:
                _draw_paid(self, 62 * mm, A4[1] - 158 * mm, 56 * mm, when)
            super().showPage()
    doc.build(story, canvasmaker=StampCanvas)
    return buf.getvalue()


def _send_pdf(cur, inv):
    seller, names = _inv_ctx(cur, inv)
    pdf = invoice_pdf(inv, seller, names, signature(cur))
    if inv["status"] == "paid":
        fn_ = "PAID "
    else:
        fn_ = ""
    fn = f"{fn_}Invoice {inv['number'].replace('/', '-')}.pdf"
    return send_file(io.BytesIO(pdf), mimetype="application/pdf", download_name=fn,
                     as_attachment=request.args.get("dl") == "1")


@bp.route("/fleet/invoices/<int:iid>/pdf")
@login_required("owner")
def invoice_pdf_view(iid):
    _master_only()
    with db.tx() as cur:
        cur.execute("SELECT * FROM fleet_invoices WHERE id=%s", (iid,))
        inv = cur.fetchone()
        if not inv:
            abort(404)
        return _send_pdf(cur, inv)


@bp.route("/fleet/invoices/<int:iid>/share", methods=["POST"])
@login_required("owner")
def invoice_share(iid):
    """WhatsApp the invoice: a private PDF link + summary, to the customer or to the admin's own number."""
    _master_only()
    with db.tx() as cur:                       # opens in a new tab; may be pressed again, so no single-use token
        cur.execute("SELECT * FROM fleet_invoices WHERE id=%s", (iid,))
        inv = cur.fetchone()
        if not inv:
            abort(404)
        tok = fb.share_token(cur, iid)
        seller = _seller(cur)
        pr = fb.pricing(cur)
        audit(cur, "update", "fleet_invoice", iid, f"Fleet: invoice {inv['number']} shared on WhatsApp ({request.form.get('to')})")
    link = url_for("fleet.invoice_public_pdf", token=tok, _external=True)
    due = float(inv["total"]) - float(inv["paid"])
    text = (f"*{seller.get('name', 'BR LABS')}* — Invoice {inv['number']}\n{inv['bill_name']}\n"
            f"Amount: ₹{float(inv['total']):,.2f}" + (f"\nDue: ₹{due:,.2f}" + (f" by {inv['due_date']:%d %b %Y}" if inv['due_date'] else "") if due > 0.5 else "\nPaid ✅")
            + (f"\nPay by UPI: {seller['upi']}" if seller.get("upi") and due > 0.5 else "") + f"\n\nInvoice PDF: {link}")
    to = fb.wa_number(pr.get("admin_whatsapp")) if request.form.get("to") == "me" else fb.wa_number(inv["bill_phone"])
    if not to:
        raise UserError("No phone number on this invoice. Use “Send to my WhatsApp” or add the phone.")
    return redirect(f"https://wa.me/{to}?text={quote(text, safe='')}")


@bp.route("/inv/<token>.pdf")
def invoice_public_pdf(token):
    """Private link sent on WhatsApp: only someone with the long random link can open the PDF."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,40}", token or ""):
        abort(404)
    with db.tx() as cur:
        cur.execute("SELECT * FROM fleet_invoices WHERE share_token=%s AND status <> 'cancelled'", (token,))
        inv = cur.fetchone()
        if not inv:
            abort(404)
        return _send_pdf(cur, inv)
