"""Money and stock maths for the accounts & stock books (purchases, vendors, warehouse, hand loans,
loyalty, bowser, tanker sales, bank) and how each of them touches the Daily Closing cash drawer.
Everything is worked out from stored rows; nothing keeps a running total."""
from collections import OrderedDict
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from .util import ZERO, money

VENDOR_KINDS = ["Oil company", "Lube distributor", "Supplier", "Service", "Other"]
VENDOR_PAY_MODES = OrderedDict([
    ("Counter cash", "Paid in cash from the pump counter (comes off today’s Daily Closing cash)"),
    ("Owner cash", "Paid by the owner, not from the counter"),
    ("Bank transfer", "NEFT / RTGS / IMPS from the bank"),
    ("Cheque", "Cheque"),
    ("UPI", "UPI from the bank account"),
])
OUT_MODES = OrderedDict([          # bowser / tanker sale / store sale: how the customer pays
    ("Credit", "Added to the party's credit account"),
    ("Counter cash", "Cash put into the pump counter (adds to today’s Daily Closing cash)"),
    ("Bank / UPI", "Straight to the bank"),
])
LOAN_MODES = ("Counter cash", "Owner cash", "Bank")
LOAN_KIND = OrderedDict([
    ("given", ("Given", "We lent money", -1)),          # money out
    ("returned", ("Returned to us", "They paid back", +1)),
    ("taken", ("Taken", "We borrowed money", +1)),
    ("repaid", ("Repaid by us", "We paid back", -1)),
])
STORE_KIND = {"opening": "Opening", "purchase": "Arrived", "issue": "Issued / used", "sale": "Sold",
              "transfer": "Transfer", "count": "Count difference", "return": "Returned"}
PURCHASE_LINE_TYPES = OrderedDict([
    ("fuel", "Fuel (tanker load)"), ("lube", "Lube product"), ("store", "Store / warehouse item"),
    ("expense", "Service / expense"),
])


def q2(v):
    return Decimal(v).quantize(Decimal("0.01"), ROUND_HALF_UP)


# ------------------------------------------------------------------ the counter: what each book adds or takes away
def counter_lines(cur, d):
    """Every new-book movement dated `d` that went into or out of the pump counter.
    Returns [{label, amount (+ in / − out), link, group}]; Daily Closing adds them to the cash expected."""
    out = []
    cur.execute("""SELECT t.*, v.name FROM vendor_txns t JOIN vendors v ON v.id=t.vendor_id
                   WHERE t.business_date=%s AND t.counter AND NOT t.voided AND t.kind='payment' ORDER BY t.id""", (d,))
    for r in cur.fetchall():
        out.append({"group": "Vendor payments", "label": f"Paid to {r['name']}" + (f" ({r['reference']})" if r["reference"] else ""),
                    "amount": -Decimal(r["debit"]), "link": f"/vendors/{r['vendor_id']}"})
    cur.execute("""SELECT t.*, l.name FROM hand_loan_txns t JOIN hand_loans l ON l.id=t.loan_id
                   WHERE t.business_date=%s AND t.counter AND NOT t.voided ORDER BY t.id""", (d,))
    for r in cur.fetchall():
        label, _, sign = LOAN_KIND[r["kind"]]
        out.append({"group": "Hand loans", "label": f"{label} – {r['name']}", "amount": sign * Decimal(r["amount"]),
                    "link": f"/hand-loans/{r['loan_id']}"})
    cur.execute("""SELECT m.*, b.name FROM bowser_moves m JOIN bowsers b ON b.id=m.bowser_id
                   WHERE m.business_date=%s AND NOT m.voided AND (m.kind='fill' OR m.counter) ORDER BY m.id""", (d,))
    for r in cur.fetchall():
        if r["kind"] == "fill":
            out.append({"group": "Bowser", "label": f"{r['name']} filled {r['litres']} L from the nozzle (not a counter sale)",
                        "amount": -Decimal(r["amount"]), "link": "/bowser"})
        else:
            out.append({"group": "Bowser", "label": f"{r['name']} cash sale – {r['customer'] or 'customer'} {abs(Decimal(r['litres']))} L",
                        "amount": Decimal(r["amount"]), "link": "/bowser"})
    cur.execute("""SELECT t.*, m.name FROM loyalty_txns t JOIN loyalty_members m ON m.id=t.member_id
                   WHERE t.business_date=%s AND t.counter AND NOT t.voided AND t.kind='redeem' ORDER BY t.id""", (d,))
    for r in cur.fetchall():
        out.append({"group": "Loyalty", "label": f"Points redeemed – {r['name']}", "amount": -Decimal(r["value"]),
                    "link": "/loyalty"})
    cur.execute("""SELECT * FROM tanker_sales WHERE business_date=%s AND counter AND NOT voided ORDER BY id""", (d,))
    for r in cur.fetchall():
        out.append({"group": "Tanker sale", "label": f"Tanker sale {r['bill_no']} – {r['customer']} (cash)",
                    "amount": Decimal(r["amount"]), "link": "/tanker-sales"})
    cur.execute("""SELECT m.*, i.name FROM store_moves m JOIN store_items i ON i.id=m.item_id
                   WHERE m.business_date=%s AND m.counter AND NOT m.voided AND m.kind='sale' ORDER BY m.id""", (d,))
    for r in cur.fetchall():
        out.append({"group": "Store sale", "label": f"{r['name']} × {abs(Decimal(r['qty']))} (cash)",
                    "amount": Decimal(r["amount"]), "link": "/warehouse"})
    return out


# ------------------------------------------------------------------ vendors
def vendor_balances(cur, active_only=False):
    cur.execute("""
        SELECT v.*,
          COALESCE(SUM(t.credit - t.debit) FILTER (WHERE NOT t.voided), 0) AS due,
          COALESCE(SUM(t.credit) FILTER (WHERE NOT t.voided AND t.kind='bill'), 0) AS billed,
          COALESCE(SUM(t.debit) FILTER (WHERE NOT t.voided AND t.kind='payment'), 0) AS paid,
          MAX(t.business_date) FILTER (WHERE NOT t.voided AND t.kind='payment') AS last_paid,
          COUNT(t.id) FILTER (WHERE NOT t.voided AND t.kind='bill') AS bills
        FROM vendors v LEFT JOIN vendor_txns t ON t.vendor_id=v.id
        %s GROUP BY v.id ORDER BY v.active DESC, v.name""" % ("WHERE v.active" if active_only else ""))
    return cur.fetchall()


def vendor_balance(cur, vid, before=None):
    if before:
        cur.execute("""SELECT COALESCE(SUM(credit-debit),0) AS b FROM vendor_txns
                       WHERE vendor_id=%s AND NOT voided AND business_date < %s""", (vid, before))
    else:
        cur.execute("SELECT COALESCE(SUM(credit-debit),0) AS b FROM vendor_txns WHERE vendor_id=%s AND NOT voided", (vid,))
    return Decimal(cur.fetchone()["b"])


def vendor_statement(cur, vid, start, end):
    opening = vendor_balance(cur, vid, before=start)
    cur.execute("""SELECT t.*, b.bill_no FROM vendor_txns t LEFT JOIN purchase_bills b ON b.id=t.bill_id
                   WHERE t.vendor_id=%s AND t.business_date BETWEEN %s AND %s
                   ORDER BY t.business_date, CASE WHEN t.kind='opening' THEN 0 ELSE 1 END, t.id""", (vid, start, end))
    bal, rows, tot = opening, [], {"debit": ZERO, "credit": ZERO}
    for r in cur.fetchall():
        r = dict(r)
        if not r["voided"]:
            bal += Decimal(r["credit"]) - Decimal(r["debit"])
            tot["debit"] += Decimal(r["debit"])
            tot["credit"] += Decimal(r["credit"])
        r["running"] = bal
        rows.append(r)
    return {"opening": opening, "rows": rows, "closing": bal, "totals": tot}


def bills_due(cur, vid=None):
    """Unpaid bills, oldest first, with payments set against the oldest bill first (FIFO)."""
    params = []
    where = "WHERE NOT b.voided"
    if vid:
        where += " AND b.vendor_id=%s"
        params.append(vid)
    cur.execute(f"""SELECT b.*, v.name AS vendor_name FROM purchase_bills b JOIN vendors v ON v.id=b.vendor_id
                    {where} ORDER BY b.vendor_id, b.business_date, b.id""", params)
    bills = cur.fetchall()
    cur.execute(f"""SELECT vendor_id, COALESCE(SUM(debit),0) AS paid,
                           COALESCE(SUM(credit) FILTER (WHERE kind IN ('opening','adjustment')),0) AS extra
                    FROM vendor_txns WHERE NOT voided {"AND vendor_id=%s" if vid else ""} GROUP BY vendor_id""", params)
    pool = {r["vendor_id"]: Decimal(r["paid"]) - Decimal(r["extra"]) for r in cur.fetchall()}
    out = []
    for b in bills:
        left = pool.get(b["vendor_id"], ZERO)
        take = min(max(left, ZERO), Decimal(b["total"]))
        pool[b["vendor_id"]] = left - take
        due = Decimal(b["total"]) - take
        if due > 0:
            out.append(dict(b, paid_part=take, due=due))
    return out


# ------------------------------------------------------------------ warehouse
def store_stock(cur):
    cur.execute("""
        SELECT i.*, COALESCE(SUM(m.qty) FILTER (WHERE NOT m.voided), 0) AS stock
        FROM store_items i LEFT JOIN store_moves m ON m.item_id=i.id
        GROUP BY i.id ORDER BY i.active DESC, i.category, i.name""")
    items = [dict(r) for r in cur.fetchall()]
    cur.execute("""SELECT item_id, location_id, COALESCE(SUM(qty),0) AS q FROM store_moves WHERE NOT voided
                   GROUP BY item_id, location_id HAVING SUM(qty) <> 0""")
    at = {}
    for r in cur.fetchall():
        at.setdefault(r["item_id"], {})[r["location_id"]] = Decimal(r["q"])
    for i in items:
        i["at"] = at.get(i["id"], {})
        i["value"] = money(Decimal(i["stock"]) * Decimal(i["purchase_rate"]))
        i["low"] = i["active"] and Decimal(i["min_stock"]) > 0 and Decimal(i["stock"]) <= Decimal(i["min_stock"])
    return items


def stock_at(cur, item_id, location_id):
    cur.execute("SELECT COALESCE(SUM(qty),0) AS q FROM store_moves WHERE item_id=%s AND location_id=%s AND NOT voided",
                (item_id, location_id))
    return Decimal(cur.fetchone()["q"])


# ------------------------------------------------------------------ hand loans
def loan_balances(cur):
    cur.execute("""
        SELECT l.*,
          COALESCE(SUM(CASE WHEN t.kind IN ('given','repaid') THEN t.amount ELSE -t.amount END)
                   FILTER (WHERE NOT t.voided), 0) AS balance,
          MAX(t.business_date) FILTER (WHERE NOT t.voided) AS last_on,
          MIN(t.due_date) FILTER (WHERE NOT t.voided AND t.due_date IS NOT NULL AND t.kind IN ('given','taken')) AS due_on
        FROM hand_loans l LEFT JOIN hand_loan_txns t ON t.loan_id=l.id
        GROUP BY l.id ORDER BY l.active DESC, l.name""")
    return cur.fetchall()


# ------------------------------------------------------------------ loyalty
def loyalty_rules(st):
    def dec(k, dflt):
        try:
            return Decimal(str(st.get(k) or dflt))
        except Exception:
            return Decimal(dflt)
    return {"per_litre": dec("loyalty_points_per_litre", "1"), "value": dec("loyalty_point_value", "0.25"),
            "min_redeem": dec("loyalty_min_redeem", "100")}


def member_points(cur, mid):
    cur.execute("SELECT COALESCE(SUM(points),0) AS p FROM loyalty_txns WHERE member_id=%s AND NOT voided", (mid,))
    return Decimal(cur.fetchone()["p"])


# ------------------------------------------------------------------ bowser
def bowser_book(cur, bid, upto=None):
    """Litres the book says are in the bowser (fills − deliveries, reset by the last dip)."""
    cur.execute("""SELECT kind, litres FROM bowser_moves WHERE bowser_id=%s AND NOT voided
                   AND (%s::date IS NULL OR business_date <= %s) ORDER BY business_date, id""", (bid, upto, upto))
    bal = ZERO
    for r in cur.fetchall():
        bal = Decimal(r["litres"]) if r["kind"] == "dip" else bal + Decimal(r["litres"])
    return bal


# ------------------------------------------------------------------ interest on credit sales
def overdue_items(cur, party_id, free_days, upto):
    """Debits not yet covered by payments (oldest paid first), each with its days overdue as on `upto`.
    Interest entries themselves never earn interest."""
    cur.execute("""SELECT business_date, kind, debit, credit FROM party_lines
                   WHERE party_id=%s AND NOT voided AND business_date <= %s
                   ORDER BY business_date, CASE WHEN kind='opening' THEN 0 ELSE 1 END, id NULLS FIRST""",
                (party_id, upto))
    rows = cur.fetchall()
    pool = sum((Decimal(r["credit"]) for r in rows), ZERO)
    items = []
    for r in rows:
        amt = Decimal(r["debit"])
        if amt <= 0:
            continue
        take = min(pool, amt)
        pool -= take
        left = amt - take
        if left > 0 and r["kind"] != "interest":
            days = (upto - r["business_date"]).days - int(free_days)
            items.append({"date": r["business_date"], "amount": left, "days_over": max(0, days)})
    return items


def interest_due(cur, party, upto, since=None):
    """Interest for the overdue part of each bill. With `since`, only the days after `since` count
    (so posting every month never charges the same day twice)."""
    rate = Decimal(party["interest_rate"] or 0)
    if rate <= 0:
        return ZERO, []
    out, total = [], ZERO
    for it in overdue_items(cur, party["id"], party["free_days"] or 0, upto):
        if it["days_over"] <= 0:
            continue
        start_over = it["date"] + timedelta(days=int(party["free_days"] or 0))
        if since and since > start_over:
            start_over = since
        days = (upto - start_over).days
        if days <= 0:
            continue
        i = q2(it["amount"] * rate / Decimal(100) * Decimal(days) / Decimal(365))
        total += i
        out.append(dict(it, days=days, interest=i))
    return total, out


def last_interest_date(cur, party_id):
    cur.execute("""SELECT MAX(business_date) AS d FROM party_txns WHERE party_id=%s AND kind='interest' AND NOT voided""",
                (party_id,))
    return cur.fetchone()["d"]


# ------------------------------------------------------------------ bank
def norm(s):
    return " ".join((s or "").lower().replace("/", " ").replace("-", " ").split())
