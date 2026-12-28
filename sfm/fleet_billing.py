"""FleetPump money: pricing plans, what each pump pays, when it expires, what it will bring in.

Pricing lives in settings (key fleet_pricing) and only the console owner edits it:
  plans[]: {id, name, desc, first: {monthly, quarterly, yearly}, loyalty: {monthly, quarterly, yearly}, setup}
  - "first" = price per billing cycle during the pump's first 12 months
  - "loyalty" = loyalty renewal price per cycle after 12 months
  gst_rate, prices_include_gst, admin_whatsapp, remind_days
A pump marked free (e.g. Sai Fuel Mart, our own) is never billed, reminded or counted as revenue."""
import secrets
from datetime import date

from .fleet import _get, _put

CYCLES = {"monthly": ("Monthly", 1), "quarterly": ("Quarterly", 3), "yearly": ("Yearly", 12)}
# BR LABS offer letter (Dec 2026). First 12 months, then the exclusive loyalty renewal. No setup charge.
OFFER_PLANS = [
    {"id": "1-outlet", "name": "1 Outlet", "outlets": 1, "setup": 0,
     "desc": "Own website, dashboard, daily closing, tanks, credit & transport, lube, attendance, reports, setup",
     "first": {"monthly": 3499, "quarterly": 9999, "yearly": 35699},
     "loyalty": {"monthly": 999, "quarterly": 2799, "yearly": 10199}},
    {"id": "2-outlets", "name": "2 Outlets", "outlets": 2, "setup": 0,
     "desc": "Same as 1 Outlet, for two pumps of one owner (each pump billed half)",
     "first": {"monthly": 6499, "quarterly": 18999, "yearly": 66299},
     "loyalty": {"monthly": 1999, "quarterly": 5499, "yearly": 20399}},
]
DEFAULT = {"product": "FleetPump Software Advanced", "gst_rate": 18, "prices_include_gst": False, "admin_whatsapp": "917008246057",
           "remind_days": [30, 15, 7, 3, 1, 0], "sac": "998314", "plans": OFFER_PLANS,
           "offer_note": "BR LABS offer letter: plans for 1 and 2 outlets; loyalty renewal after the first 12 months. "
                         "No hidden charges, no extra costs."}


def pricing(cur):
    p = dict(DEFAULT)
    p.update(_get(cur, "fleet_pricing", {}) or {})
    p["plans"] = [dict(x) for x in (p.get("plans") or [])]
    return p


def save_pricing(cur, p):
    _put(cur, "fleet_pricing", p)


def plan_of(pr, pid):
    return next((x for x in pr["plans"] if x.get("id") == pid), None)


def add_months(d, n):
    y, m = divmod(d.month - 1 + n, 12)
    y += d.year
    m += 1
    import calendar
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def months_between(a, b):
    """Whole months from a to b (b later)."""
    n = (b.year - a.year) * 12 + (b.month - a.month)
    return n - (1 if b.day < a.day else 0)


def phase_on(p, day):
    start = p.get("bill_start")
    if not start or months_between(start, day) < 12:
        return "first"
    return "loyalty"


def cycle_price(pr, p, phase=None, day=None):
    """Price for one billing cycle, before GST (if the plan prices exclude GST)."""
    if p.get("bill_free"):
        return 0.0
    if float(p.get("bill_price") or 0) > 0:
        return float(p["bill_price"])
    plan = plan_of(pr, p.get("bill_plan"))
    if not plan:
        return float(p.get("fee_monthly") or 0) * CYCLES.get(p.get("bill_cycle") or "yearly", ("", 12))[1]
    ph = phase or phase_on(p, day or date.today())
    full = float((plan.get(ph) or {}).get(p.get("bill_cycle") or "yearly") or 0)
    return round(full / max(1, int(plan.get("outlets") or 1)), 2)      # 2-outlet plan: each pump pays its share


CYCLE_WORDS = {"monthly": "1 Month", "quarterly": "Quarterly (3 months)", "yearly": "Yearly (12 months)"}


def line_desc(pr, cycle, phase, period=None):
    """Invoice line text, e.g. “FleetPump Software Advanced — Yearly (12 months)” or
    “FleetPump Software Advanced — Loyalty Renewal — Quarterly (3 months)”. Never the plan's outlet name."""
    d = (pr.get("product") or DEFAULT["product"]) + (" — Loyalty Renewal" if phase == "loyalty" else "")
    d += " — " + CYCLE_WORDS.get(cycle, cycle)
    if period:
        d += f" ({period[0]:%d %b %Y} – {period[1]:%d %b %Y})"
    return d


def price_options(pr):
    """Every sellable price for the invoice form: plan × stage × cycle, already split per pump."""
    out = []
    for pl in pr["plans"]:
        n = max(1, int(pl.get("outlets") or 1))
        for ph in ("first", "loyalty"):
            for cyc, (lbl, months) in CYCLES.items():
                full = float((pl.get(ph) or {}).get(cyc) or 0)
                if full <= 0:
                    continue
                out.append({"key": f"{pl['id']}|{ph}|{cyc}", "plan": pl["name"], "phase": ph, "cycle": cyc, "months": months,
                            "price": round(full / n, 2), "desc": line_desc(pr, cyc, ph),
                            "label": f"{pl['name']} · {lbl} · {'1st year' if ph == 'first' else 'Loyalty'} — ₹{full / n:,.0f}"
                                     + (" (½)" if n > 1 else "")})
    return out


def with_gst(pr, amount, charge_gst=True):
    """(taxable, gst, total) for an amount from the price list."""
    rate = float(pr.get("gst_rate") or 0) if charge_gst else 0.0
    if pr.get("prices_include_gst") and rate:
        taxable = round(amount / (1 + rate / 100), 2)
        return taxable, round(amount - taxable, 2), round(amount, 2)
    gst = round(amount * rate / 100, 2)
    return round(amount, 2), gst, round(amount + gst, 2)


def row(pr, p, today=None):
    """Everything the billing page shows for one pump."""
    t = today or date.today()
    cyc = p.get("bill_cycle") or "yearly"
    label, months = CYCLES.get(cyc, CYCLES["yearly"])
    ph = phase_on(p, t)
    price = cycle_price(pr, p, ph)
    taxable, gst, total = with_gst(pr, price, p.get("bill_gst", True))
    left = (p["valid_until"] - t).days if p.get("valid_until") else None
    # next 12 months, month by month (first-year price switches to loyalty price after month 12)
    yr = 0.0
    if not p.get("bill_free") and p.get("status") == "active":
        for m in range(12):
            yr += cycle_price(pr, p, phase_on(p, add_months(t, m))) / months
    switch = add_months(p["bill_start"], 12) if p.get("bill_start") else None
    plan = plan_of(pr, p.get("bill_plan"))
    if p.get("bill_free"):
        state = "free"
    elif not plan and not float(p.get("bill_price") or 0) and not float(p.get("fee_monthly") or 0):
        state = "noplan"
    elif left is None:
        state = "nodate"
    elif left < 0:
        state = "expired"
    elif left <= 30:
        state = "due"
    else:
        state = "ok"
    return {"p": p, "plan": plan, "cycle": cyc, "cycle_label": label, "months": months, "phase": ph,
            "price": price, "taxable": taxable, "gst": gst, "total": total, "left": left, "state": state,
            "monthly": round(price / months, 2) if months else 0, "next12": round(yr, 2), "switch": switch,
            "period_from": max(p["valid_until"], t) if p.get("valid_until") else t,
            "period_to": add_months(max(p["valid_until"], t) if p.get("valid_until") else t, months)}


def board(cur, today=None):
    pr = pricing(cur)
    cur.execute("""SELECT p.*, o.name AS owner_acct, o.phone AS owner_acct_phone FROM fleet_pumps p
                   LEFT JOIN fleet_owners o ON o.id=p.owner_id ORDER BY p.name""")
    rows = [row(pr, dict(p), today) for p in cur.fetchall()]
    cur.execute("""SELECT i.id, i.number, i.bill_name, i.total, i.paid, i.due_date, i.inv_date, i.lines, i.owner_id
                   FROM fleet_invoices i WHERE status IN ('unpaid','part') ORDER BY inv_date""")
    unpaid = [dict(x) for x in cur.fetchall()]
    paying = [r for r in rows if r["state"] not in ("free",) and r["p"]["status"] == "active"]
    k = {
        "mrr": round(sum(r["monthly"] for r in paying), 2),
        "next12": round(sum(r["next12"] for r in paying), 2),
        "due30": round(sum(r["total"] for r in rows if r["state"] in ("due", "expired")), 2),
        "n_due": sum(1 for r in rows if r["state"] == "due"),
        "n_expired": sum(1 for r in rows if r["state"] == "expired"),
        "n_free": sum(1 for r in rows if r["state"] == "free"),
        "n_paying": len(paying),
        "unpaid": round(sum(float(i["total"]) - float(i["paid"]) for i in unpaid), 2),
    }
    return pr, rows, unpaid, k


def wa_number(n):
    d = "".join(ch for ch in (n or "") if ch.isdigit())
    return ("91" + d) if len(d) == 10 else d


def summary_text(rows, unpaid, k, pr, only_today=False):
    """WhatsApp message for the admin: who expires, who has expired, money to collect. Free pumps never appear."""
    days = set(int(x) for x in (pr.get("remind_days") or []))
    soon = [r for r in rows if r["state"] == "due" and (not only_today or r["left"] in days or r["left"] <= 3)]
    gone = [r for r in rows if r["state"] == "expired"]
    lines = ["⛽ *FleetPump — billing update*", f"{date.today():%d %b %Y}", ""]
    if gone:
        lines.append("🔴 *Expired*")
        lines += [f"• {r['p']['name']} — ended {-r['left']} day(s) ago — ₹{r['total']:,.0f} ({r['cycle_label']})" for r in gone]
        lines.append("")
    if soon:
        lines.append("🟠 *Expiring soon*")
        lines += [f"• {r['p']['name']} — {'today' if r['left'] == 0 else str(r['left']) + ' day(s)'} — ₹{r['total']:,.0f} ({r['cycle_label']}, "
                  f"{'1st year' if r['phase'] == 'first' else 'loyalty'})" for r in soon]
        lines.append("")
    if unpaid:
        lines.append("🧾 *Unpaid invoices*")
        lines += [f"• {i['number']} — {i['bill_name']} — ₹{float(i['total']) - float(i['paid']):,.0f}" for i in unpaid[:10]]
        lines.append("")
    lines += [f"To collect now: ₹{k['due30'] + k['unpaid']:,.0f}", f"Monthly revenue: ₹{k['mrr']:,.0f} · next 12 months: ₹{k['next12']:,.0f}",
              f"Paying pumps: {k['n_paying']} · free: {k['n_free']}"]
    if not (gone or soon or unpaid):
        lines.insert(3, "✅ Nothing expiring in the next 30 days and no unpaid invoices.")
    return "\n".join(lines), bool(gone or soon or unpaid)


def daily(cur):
    """Console cron: send the admin the billing update on WhatsApp (only when something needs action)."""
    from . import wa
    pr, rows, unpaid, k = board(cur)
    text, needed = summary_text(rows, unpaid, k, pr, only_today=True)
    to = wa_number(pr.get("admin_whatsapp"))
    sent = False
    if needed and to and wa.ready():
        try:
            sent = wa.send_text(to, text)
        except Exception:
            sent = False
    _put(cur, "fleet_billing_last", {"at": date.today().isoformat(), "sent": sent, "needed": needed,
                                     "configured": wa.ready()})
    return {"billing_alert": needed, "whatsapp_sent": sent}


def share_token(cur, iid):
    cur.execute("SELECT share_token FROM fleet_invoices WHERE id=%s", (iid,))
    t = cur.fetchone()["share_token"]
    if not t:
        t = secrets.token_urlsafe(18)
        cur.execute("UPDATE fleet_invoices SET share_token=%s WHERE id=%s", (t, iid))
    return t
