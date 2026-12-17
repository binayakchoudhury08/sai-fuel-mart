"""Loyalty programme: customers collect points on every fill (per litre) and spend them as a discount at the
counter. A redemption paid out of counter cash comes off that day's Daily Closing cash."""
from decimal import Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from .. import db
from ..books import loyalty_rules, member_points, q2
from ..notify import send, sms_ready
from ..security import assert_writable, audit, can, claim_form_token, current_user, login_required
from ..services import rates_for, settings_map
from ..util import ZERO, UserError, clean, inr, parse_date, to_dec, today
from ._common import go_back, int_arg

bp = Blueprint("loyalty", __name__)


def _user():
    return current_user()["username"]


def _find(cur, q):
    q = (q or "").strip()
    if not q:
        return None
    digits = "".join(ch for ch in q if ch.isdigit())
    cur.execute("""SELECT * FROM loyalty_members WHERE card_no=%s OR (mobile<>'' AND mobile=%s)
                   OR REPLACE(vehicle_no,' ','')=UPPER(REPLACE(%s,' ','')) ORDER BY id LIMIT 1""",
                (q.upper(), digits[-10:] if len(digits) >= 10 else "-", q))
    return cur.fetchone()


@bp.route("/loyalty")
@login_required("loyalty")
def index():
    q = request.args.get("q") or ""
    with db.tx() as cur:
        st = settings_map(cur)
        found = _find(cur, q) if q else None
        cur.execute("""SELECT m.*, COALESCE(SUM(t.points) FILTER (WHERE NOT t.voided),0) AS points,
                              COALESCE(SUM(t.litres) FILTER (WHERE NOT t.voided AND t.kind='earn'),0) AS litres,
                              MAX(t.business_date) FILTER (WHERE NOT t.voided) AS last_on
                       FROM loyalty_members m LEFT JOIN loyalty_txns t ON t.member_id=m.id
                       GROUP BY m.id ORDER BY points DESC, m.name""")
        members = cur.fetchall()
        cur.execute("""SELECT t.*, m.name, m.card_no FROM loyalty_txns t JOIN loyalty_members m ON m.id=t.member_id
                       ORDER BY t.id DESC LIMIT 40""")
        recent = cur.fetchall()
        cur.execute("""SELECT COALESCE(SUM(points) FILTER (WHERE kind='earn' AND business_date >= date_trunc('month', CURRENT_DATE)),0) AS earned,
                              COALESCE(SUM(value) FILTER (WHERE kind='redeem' AND business_date >= date_trunc('month', CURRENT_DATE)),0) AS given
                       FROM loyalty_txns WHERE NOT voided""")
        month = cur.fetchone()
        fp = member_points(cur, found["id"]) if found else None
        rates = rates_for(cur, today())
    rules = loyalty_rules(st)
    outstanding = sum((Decimal(m["points"]) for m in members), ZERO)
    return render_template("books/loyalty.html", members=members, recent=recent, rules=rules, q=q, found=found, fp=fp,
                           month=month, outstanding=outstanding, liability=q2(outstanding * rules["value"]), rates=rates,
                           sms=sms_ready())


@bp.route("/loyalty/member", methods=["POST"])
@login_required("loyalty")
def save_member():
    name = clean(request.form.get("name"), 80)
    if not name:
        raise UserError("Write the customer's name.")
    mobile = "".join(ch for ch in request.form.get("mobile", "") if ch.isdigit())[-10:]
    if mobile and len(mobile) != 10:
        raise UserError("Mobile number should have 10 digits.")
    mid = int_arg("id")
    vehicle = clean(request.form.get("vehicle_no"), 20).upper().replace(" ", "")
    with db.tx() as cur:
        claim_form_token(cur)
        if mobile:
            cur.execute("SELECT name FROM loyalty_members WHERE mobile=%s AND id<>%s", (mobile, mid))
            r = cur.fetchone()
            if r:
                raise UserError(f"{mobile} is already the card of {r['name']}.")
        if mid:
            cur.execute("""UPDATE loyalty_members SET name=%s, mobile=%s, vehicle_no=%s, active=%s WHERE id=%s RETURNING *""",
                        (name, mobile, vehicle, request.form.get("active", "1") == "1", mid))
            m = cur.fetchone()
            if not m:
                abort(404)
        else:
            cur.execute("INSERT INTO counters(name, value) VALUES ('loyalty_card', 1001) ON CONFLICT (name) DO UPDATE "
                        "SET value = counters.value + 1 RETURNING value")
            card = f"LC{cur.fetchone()['value']}"
            cur.execute("""INSERT INTO loyalty_members (card_no, name, mobile, vehicle_no) VALUES (%s,%s,%s,%s) RETURNING *""",
                        (card, name, mobile, vehicle))
            m = cur.fetchone()
        audit(cur, "update" if mid else "create", "loyalty_member", m["id"], f"Loyalty member {m['card_no']} {name}", after=m)
    flash(f"Card {m['card_no']} – {name} saved.", "success")
    return redirect(url_for("loyalty.index", q=m["card_no"]))


@bp.route("/loyalty/earn", methods=["POST"])
@login_required("loyalty")
def earn():
    mid = int_arg("member_id")
    d = parse_date(request.form.get("business_date") or today().isoformat())
    if d > today():
        raise UserError("You cannot enter a future date.")
    litres = to_dec(request.form.get("litres"), "Litres")
    amount = to_dec(request.form.get("bill_amount"), "Bill amount")
    code = request.form.get("fuel_code") or "HSD"
    with db.tx() as cur:
        claim_form_token(cur)
        cur.execute("SELECT * FROM loyalty_members WHERE id=%s AND active FOR UPDATE", (mid,))
        m = cur.fetchone()
        if not m:
            raise UserError("Find the customer's card first.")
        rates = rates_for(cur, d)
        if litres <= 0 and amount > 0 and rates.get(code):
            litres = q2(amount / rates[code])
        if litres <= 0:
            raise UserError("Write the litres filled (or the bill amount).")
        if litres > 2000:
            raise UserError("That many litres looks like a typing mistake.")
        rules = loyalty_rules(settings_map(cur))
        pts = q2(litres * rules["per_litre"])
        cur.execute("""INSERT INTO loyalty_txns (member_id, business_date, kind, fuel_code, litres, bill_amount, points,
                                                 remarks, created_by) VALUES (%s,%s,'earn',%s,%s,%s,%s,%s,%s) RETURNING *""",
                    (mid, d, code, litres, amount, pts, clean(request.form.get("remarks"), 120), _user()))
        t = cur.fetchone()
        total = member_points(cur, mid)
        audit(cur, "create", "loyalty", t["id"], f"{m['card_no']} earned {pts} points for {litres} L", after=t, business_date=d)
        if request.form.get("sms") and m["mobile"] and sms_ready():
            st = settings_map(cur)
            send(cur, "sms", m["mobile"], f"{m['name']}, you earned {pts} points at {st.get('station_name', '')}. "
                 f"Balance {total} points.", event="loyalty", user=_user())
    flash(f"{m['name']} earned {pts} points. Balance {total} points.", "success")
    return redirect(url_for("loyalty.index", q=m["card_no"]))


@bp.route("/loyalty/redeem", methods=["POST"])
@login_required("loyalty")
def redeem():
    mid = int_arg("member_id")
    d = parse_date(request.form.get("business_date") or today().isoformat())
    pts = to_dec(request.form.get("points"), "Points", allow_blank=False)
    if pts <= 0:
        raise UserError("Points must be more than zero.")
    with db.tx() as cur:
        claim_form_token(cur)
        cur.execute("SELECT * FROM loyalty_members WHERE id=%s AND active FOR UPDATE", (mid,))
        m = cur.fetchone()
        if not m:
            raise UserError("Find the customer's card first.")
        rules = loyalty_rules(settings_map(cur))
        have = member_points(cur, mid)
        if pts > have:
            raise UserError(f"{m['name']} has only {have} points.")
        if pts < rules["min_redeem"]:
            raise UserError(f"At least {rules['min_redeem']} points are needed to redeem.")
        value = q2(pts * rules["value"])
        counter = request.form.get("from_counter", "1") == "1"
        if counter:
            assert_writable(cur, d)
            cur.execute("INSERT INTO days (business_date) VALUES (%s) ON CONFLICT DO NOTHING", (d,))
        cur.execute("""INSERT INTO loyalty_txns (member_id, business_date, kind, points, value, counter, remarks, created_by)
                       VALUES (%s,%s,'redeem',%s,%s,%s,%s,%s) RETURNING *""",
                    (mid, d, -pts, value, counter, clean(request.form.get("remarks"), 120), _user()))
        t = cur.fetchone()
        audit(cur, "create", "loyalty", t["id"], f"{m['card_no']} redeemed {pts} points = {inr(value)}", after=t,
              business_date=d)
    flash(f"{m['name']} redeemed {pts} points: give {inr(value)} off."
          + (" It comes off today's Daily Closing cash." if counter else ""), "success")
    return redirect(url_for("loyalty.index", q=m["card_no"]))


@bp.route("/loyalty/rules", methods=["POST"])
@login_required("setup")
def rules():
    vals = {"loyalty_points_per_litre": to_dec(request.form.get("per_litre"), "Points per litre"),
            "loyalty_point_value": to_dec(request.form.get("value"), "Value of a point"),
            "loyalty_min_redeem": to_dec(request.form.get("min_redeem"), "Minimum points")}
    if vals["loyalty_point_value"] > 10:
        raise UserError("A point worth more than ₹10 looks wrong.")
    with db.tx() as cur:
        for k, v in vals.items():
            cur.execute("INSERT INTO settings (key, value) VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
                        (k, str(v)))
        audit(cur, "update", "settings", "loyalty", "Loyalty rules: " + ", ".join(f"{k}={v}" for k, v in vals.items()))
    flash("Loyalty rules saved.", "success")
    return redirect(url_for("loyalty.index"))


@bp.route("/loyalty/txn/<int:tid>/void", methods=["POST"])
@login_required("loyalty")
def void(tid):
    if not can("cancel_entries"):
        abort(403)
    reason = clean(request.form.get("reason"), 200)
    if not reason:
        raise UserError("Write why it is cancelled.")
    with db.tx() as cur:
        cur.execute("SELECT t.*, m.card_no FROM loyalty_txns t JOIN loyalty_members m ON m.id=t.member_id WHERE t.id=%s",
                    (tid,))
        t = cur.fetchone()
        if not t or t["voided"]:
            abort(404)
        if t["counter"]:
            assert_writable(cur, t["business_date"])
        cur.execute("UPDATE loyalty_txns SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW() WHERE id=%s",
                    (reason, _user(), tid))
        audit(cur, "void", "loyalty", tid, f"Cancelled loyalty entry {t['points']} points: {reason}", before=t,
              business_date=t["business_date"])
    flash("Entry cancelled.", "success")
    return go_back(url_for("loyalty.index", q=t["card_no"]))
