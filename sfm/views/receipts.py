"""Credit transport receipts: a page of its own to receive money from transporters, see who is overdue,
and charge interest on credit sales (free days + yearly rate per party). A receipt is an ordinary
party payment, so it shows in Daily Closing → Payments received and in the party's statement."""
from datetime import timedelta
from decimal import Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from .. import db
from ..books import interest_due, last_interest_date, overdue_items
from ..notify import payment_text, send, whatsapp_link, status as notify_status
from ..security import assert_writable, audit, claim_form_token, current_user, login_required
from ..services import PAY_MODES, party_balances, settings_map
from ..util import ZERO, UserError, inr, parse_date, to_dec, today
from ._common import go_back, int_arg, period

bp = Blueprint("receipts", __name__)


def _overview(cur, upto):
    rows = [dict(r) for r in party_balances(cur)]
    out = []
    for r in rows:
        if not r["active"] and Decimal(r["balance"]) == 0:
            continue
        items = overdue_items(cur, r["id"], r["free_days"] or 0, upto) if Decimal(r["balance"]) > 0 else []
        r["overdue"] = sum((i["amount"] for i in items if i["days_over"] > 0), ZERO)
        r["oldest_days"] = max((i["days_over"] for i in items), default=0)
        last = last_interest_date(cur, r["id"])
        r["interest_since"] = last
        r["interest_now"] = interest_due(cur, r, upto, since=last)[0] if Decimal(r["interest_rate"] or 0) > 0 else ZERO
        out.append(r)
    return out


@bp.route("/receipts")
@login_required("payments")
def index():
    start, end = period(7)
    sel = int_arg("party", request.args)
    show = request.args.get("show") or "due"
    with db.tx() as cur:
        parties = _overview(cur, today())
        cur.execute("""SELECT t.*, p.name AS party_name, p.mobile FROM party_txns t JOIN parties p ON p.id=t.party_id
                       WHERE t.kind='payment' AND t.business_date BETWEEN %s AND %s
                       ORDER BY t.business_date DESC, t.id DESC""", (start, end))
        recs = cur.fetchall()
        st = settings_map(cur)
    live = [r for r in recs if not r["voided"]]
    by_mode = {}
    for r in live:
        by_mode[r["pay_mode"]] = by_mode.get(r["pay_mode"], ZERO) + Decimal(r["credit"])
    links = {r["id"]: whatsapp_link(r["mobile"], payment_text(st, {"name": r["party_name"]}, r)) for r in live}
    if show == "due":
        listed = [p for p in parties if Decimal(p["balance"]) > 0]
    elif show == "overdue":
        listed = [p for p in parties if p["overdue"] > 0]
    else:
        listed = parties
    listed.sort(key=lambda p: (-p["overdue"], -Decimal(p["balance"])))
    return render_template("books/receipts.html", parties=parties, listed=listed, recs=recs, by_mode=by_mode,
                           start=start, end=end, sel=sel, show=show, PAY_MODES=PAY_MODES, links=links,
                           total_due=sum((Decimal(p["balance"]) for p in parties if Decimal(p["balance"]) > 0), ZERO),
                           total_over=sum((p["overdue"] for p in parties), ZERO),
                           total_int=sum((p["interest_now"] for p in parties), ZERO),
                           received=sum((Decimal(r["credit"]) for r in live), ZERO), ns=notify_status())


@bp.route("/receipts/party/<int:pid>")
@login_required("payments")
def party(pid):
    upto = parse_date(request.args.get("upto") or today().isoformat())
    with db.tx() as cur:
        cur.execute("SELECT * FROM parties WHERE id=%s", (pid,))
        p = cur.fetchone()
        if not p:
            abort(404)
        last = last_interest_date(cur, pid)
        total, items = interest_due(cur, p, upto, since=last)
        over = overdue_items(cur, pid, p["free_days"] or 0, upto)
        cur.execute("""SELECT * FROM party_txns WHERE party_id=%s AND kind='interest' ORDER BY business_date DESC, id DESC
                       LIMIT 24""", (pid,))
        history = cur.fetchall()
        cur.execute("SELECT COALESCE(SUM(debit-credit),0) AS b FROM party_lines WHERE party_id=%s AND NOT voided", (pid,))
        bal = Decimal(cur.fetchone()["b"])
    return render_template("books/receipts_party.html", p=p, total=total, items=items, over=over, last=last,
                           history=history, upto=upto, bal=bal, PAY_MODES=PAY_MODES)


@bp.route("/receipts/party/<int:pid>/terms", methods=["POST"])
@login_required("parties_manage")
def terms(pid):
    rate = to_dec(request.form.get("interest_rate"), "Interest % a year")
    if rate > 60:
        raise UserError("Interest above 60% a year looks like a typing mistake.")
    try:
        days = max(0, min(365, int(request.form.get("free_days") or 0)))
    except ValueError:
        raise UserError("Free days must be a number.")
    with db.tx() as cur:
        cur.execute("SELECT * FROM parties WHERE id=%s FOR UPDATE", (pid,))
        old = cur.fetchone()
        if not old:
            abort(404)
        cur.execute("UPDATE parties SET interest_rate=%s, free_days=%s WHERE id=%s RETURNING *", (rate, days, pid))
        audit(cur, "update", "party", pid, f"Credit terms for {old['name']}: {days} free days, {rate}% a year interest",
              before=old, after=cur.fetchone())
    flash("Credit terms saved." + (" No interest is charged (rate 0)." if rate == 0 else ""), "success")
    return go_back(url_for("receipts.party", pid=pid))


def _post_interest(cur, p, upto):
    last = last_interest_date(cur, p["id"])
    total, items = interest_due(cur, p, upto, since=last)
    if total <= 0:
        return ZERO
    days = sum(i["days"] for i in items)
    cur.execute("INSERT INTO days (business_date) VALUES (%s) ON CONFLICT DO NOTHING", (upto,))
    cur.execute("""INSERT INTO party_txns (party_id, business_date, kind, debit, remarks, reference, created_by)
                   VALUES (%s,%s,'interest',%s,%s,%s,%s) RETURNING *""",
                (p["id"], upto, total,
                 f"Interest @ {p['interest_rate']}% p.a. on overdue bills, {(last + timedelta(days=1)) if last else 'start'}"
                 f" to {upto:%d-%m-%Y} ({len(items)} bill(s), {days} bill-days)",
                 f"INT-{upto:%Y%m%d}", current_user()["username"]))
    t = cur.fetchone()
    audit(cur, "create", "party_txn", t["id"], f"Interest {inr(total)} charged to {p['name']} up to {upto:%d %b %Y}",
          after=t, business_date=upto)
    return total


@bp.route("/receipts/party/<int:pid>/interest", methods=["POST"])
@login_required("adjustments")
def post_interest(pid):
    upto = parse_date(request.form.get("upto") or today().isoformat())
    with db.tx() as cur:
        claim_form_token(cur)
        assert_writable(cur, upto)
        cur.execute("SELECT * FROM parties WHERE id=%s FOR UPDATE", (pid,))
        p = cur.fetchone()
        if not p:
            abort(404)
        last = last_interest_date(cur, pid)
        if last and last >= upto:
            raise UserError(f"Interest is already charged up to {last:%d %b %Y}.")
        total = _post_interest(cur, p, upto)
    flash(f"Interest of {inr(total)} added to {p['name']}'s account." if total > 0 else "No interest is due.",
          "success" if total > 0 else "info")
    return go_back(url_for("receipts.party", pid=pid))


@bp.route("/receipts/interest-all", methods=["POST"])
@login_required("adjustments")
def post_interest_all():
    upto = parse_date(request.form.get("upto") or today().isoformat())
    n, total = 0, ZERO
    with db.tx() as cur:
        claim_form_token(cur)
        assert_writable(cur, upto)
        cur.execute("SELECT * FROM parties WHERE interest_rate > 0 ORDER BY name FOR UPDATE")
        for p in cur.fetchall():
            last = last_interest_date(cur, p["id"])
            if last and last >= upto:
                continue
            x = _post_interest(cur, p, upto)
            if x > 0:
                n += 1
                total += x
    flash(f"Interest charged to {n} part{'y' if n == 1 else 'ies'}: {inr(total)} up to {upto:%d %b %Y}."
          if n else "No interest is due for anybody.", "success" if n else "info")
    return redirect(url_for("receipts.index", show="overdue"))


@bp.route("/receipts/<int:tid>/send", methods=["POST"])
@login_required("payments")
def send_receipt(tid):
    ch = request.form.get("channel")
    with db.tx() as cur:
        cur.execute("""SELECT t.*, p.name, p.mobile, p.email FROM party_txns t JOIN parties p ON p.id=t.party_id
                       WHERE t.id=%s AND t.kind='payment'""", (tid,))
        t = cur.fetchone()
        if not t:
            abort(404)
        st = settings_map(cur)
        text = payment_text(st, {"name": t["name"]}, t)
        to = t["mobile"] if ch == "sms" else t["email"]
        if not to:
            raise UserError(f"{t['name']} has no {'mobile number' if ch == 'sms' else 'e-mail'} saved.")
        ok, err = send(cur, ch, to, text, subject=f"Payment receipt {t['receipt_no']}", event="payment_receipt",
                       user=current_user()["username"])
    flash(f"Receipt sent by {'SMS' if ch == 'sms' else 'e-mail'} to {to}." if ok else f"Not sent: {err}",
          "success" if ok else "error")
    return go_back(url_for("receipts.index"))
