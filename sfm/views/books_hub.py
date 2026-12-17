"""Accounts & Stock: one page that shows every book at a glance and leads into each."""
from decimal import Decimal

from flask import Blueprint, render_template

from .. import db
from ..books import bills_due, counter_lines, loan_balances, store_stock, vendor_balances
from ..security import login_required
from ..services import party_balances
from ..util import ZERO, today

bp = Blueprint("books", __name__)


@bp.route("/books")
@login_required("purchases|warehouse|hand_loans|loyalty|bowser|tanker_sales|bank|reports|payments")
def index():
    t = today()
    with db.tx() as cur:
        v = vendor_balances(cur)
        due = bills_due(cur)
        parties = party_balances(cur)
        items = store_stock(cur)
        loans = loan_balances(cur)
        cur.execute("""SELECT COALESCE(SUM(total),0) AS s, COUNT(*) AS n FROM purchase_bills
                       WHERE NOT voided AND business_date >= date_trunc('month', CURRENT_DATE)""")
        pmonth = cur.fetchone()
        cur.execute("""SELECT COALESCE(SUM(credit),0) AS s FROM party_txns WHERE kind='payment' AND NOT voided
                       AND business_date >= date_trunc('month', CURRENT_DATE)""")
        received = cur.fetchone()["s"]
        cur.execute("""SELECT COALESCE(SUM(litres),0) AS l, COALESCE(SUM(amount),0) AS a FROM tanker_sales
                       WHERE NOT voided AND business_date >= date_trunc('month', CURRENT_DATE)""")
        tanker = cur.fetchone()
        cur.execute("""SELECT COALESCE(SUM(-litres),0) AS l FROM bowser_moves WHERE kind='delivery' AND NOT voided
                       AND business_date >= date_trunc('month', CURRENT_DATE)""")
        bowser = cur.fetchone()["l"]
        cur.execute("SELECT COUNT(*) AS n FROM bank_lines WHERE match_kind IS NULL")
        bank_open = cur.fetchone()["n"]
        cur.execute("SELECT COUNT(*) AS n, (SELECT COALESCE(SUM(points),0) FROM loyalty_txns WHERE NOT voided) AS p FROM loyalty_members WHERE active")
        loy = cur.fetchone()
        cur.execute("SELECT COUNT(*) AS n FROM eway_bills WHERE status='draft'")
        ewb = cur.fetchone()["n"]
        today_lines = counter_lines(cur, t)
    k = {"owe_vendors": sum((Decimal(x["due"]) for x in v if Decimal(x["due"]) > 0), ZERO),
         "vendor_overdue": sum((b["due"] for b in due if b["due_date"] and b["due_date"] < t), ZERO),
         "to_receive": sum((Decimal(p["balance"]) for p in parties if Decimal(p["balance"]) > 0), ZERO),
         "received": Decimal(received), "purchases": Decimal(pmonth["s"]), "bills": pmonth["n"],
         "stock_value": sum((i["value"] for i in items if i["active"]), ZERO), "low": sum(1 for i in items if i["low"]),
         "loans_out": sum((Decimal(r["balance"]) for r in loans if Decimal(r["balance"]) > 0), ZERO),
         "loans_in": sum((-Decimal(r["balance"]) for r in loans if Decimal(r["balance"]) < 0), ZERO),
         "tanker_l": Decimal(tanker["l"]), "tanker_a": Decimal(tanker["a"]), "bowser_l": Decimal(bowser),
         "bank_open": bank_open, "members": loy["n"], "points": Decimal(loy["p"]), "ewb": ewb,
         "today_net": sum((x["amount"] for x in today_lines), ZERO), "today_n": len(today_lines)}
    return render_template("books/hub.html", k=k, today_lines=today_lines)
