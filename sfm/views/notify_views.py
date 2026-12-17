"""SMS & e-mail: what is set up, who gets what automatically, a test message, statements by e-mail, and the log."""
from datetime import timedelta

from flask import Blueprint, flash, redirect, render_template, request, url_for

from .. import db
from ..exports import party_bill_pdf
from ..notify import daily_alert_text, send, status
from ..security import audit, current_user, login_required
from ..services import party_balance, party_statement, settings_map
from ..util import UserError, clean, inr, parse_date, today
from ._common import int_arg

bp = Blueprint("notify", __name__)


@bp.route("/notifications")
@login_required("notify")
def index():
    with db.tx() as cur:
        st = settings_map(cur)
        cur.execute("SELECT * FROM notify_log ORDER BY id DESC LIMIT 80")
        log = cur.fetchall()
        cur.execute("SELECT id, name, mobile, email FROM parties WHERE active ORDER BY name")
        parties = cur.fetchall()
        preview = daily_alert_text(cur)
    return render_template("books/notify.html", s=status(), st=st, log=log, parties=parties, preview=preview,
                           want=(st.get("notify_payment_receipt") or "").split(","))


@bp.route("/notifications/settings", methods=["POST"])
@login_required("notify")
def settings():
    want = ",".join(c for c in ("sms", "email") if request.form.get(f"pr_{c}"))
    vals = {"notify_payment_receipt": want, "notify_owner_email": clean(request.form.get("owner_email"), 120),
            "notify_owner_mobile": "".join(ch for ch in request.form.get("owner_mobile", "") if ch.isdigit())[-10:]}
    with db.tx() as cur:
        for k, v in vals.items():
            cur.execute("INSERT INTO settings (key, value) VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
                        (k, v))
        audit(cur, "update", "settings", "notify", "Notification settings: " + ", ".join(f"{k}={v}" for k, v in vals.items()))
    flash("Saved.", "success")
    return redirect(url_for("notify.index"))


@bp.route("/notifications/test", methods=["POST"])
@login_required("notify")
def test():
    ch = request.form.get("channel")
    to = clean(request.form.get("to"), 120)
    if ch not in ("sms", "email") or not to:
        raise UserError("Choose SMS or e-mail and write where to send it.")
    with db.tx() as cur:
        st = settings_map(cur)
        ok, err = send(cur, ch, to, f"Test message from {st.get('station_name', 'your pump')}. It works.",
                       subject="Test message", event="test", user=current_user()["username"])
    flash(f"Sent to {to}." if ok else f"Not sent: {err}", "success" if ok else "error")
    return redirect(url_for("notify.index"))


@bp.route("/notifications/party", methods=["POST"])
@login_required("notify")
def party():
    """SMS the balance, or e-mail the statement PDF, to a party."""
    pid = int_arg("party_id")
    ch = request.form.get("channel")
    end = today()
    start = parse_date(request.form.get("start") or (end - timedelta(days=30)).isoformat())
    with db.tx() as cur:
        cur.execute("SELECT * FROM parties WHERE id=%s", (pid,))
        p = cur.fetchone()
        if not p:
            raise UserError("Choose the party.")
        st = settings_map(cur)
        bal = party_balance(cur, pid)
        u = current_user()["username"]
        if ch == "sms":
            if not p["mobile"]:
                raise UserError(f"{p['name']} has no mobile number.")
            ok, err = send(cur, "sms", p["mobile"], f"Dear {p['name']}, your balance with {st.get('station_name', '')} on "
                           f"{end:%d-%m-%Y} is Rs {bal}. Thank you.", event="balance", user=u)
            to = p["mobile"]
        else:
            if not p["email"]:
                raise UserError(f"{p['name']} has no e-mail saved (Party Accounts → edit).")
            stmt = party_statement(cur, pid, start, end, include_voided=False)
            pdf = party_bill_pdf(p, stmt, start, end, st).getvalue()
            ok, err = send(cur, "email", p["email"], f"Dear {p['name']},\n\nPlease find your statement from {start:%d-%m-%Y} "
                           f"to {end:%d-%m-%Y} attached. Balance: {inr(bal)}.\n\n{st.get('station_name', '')}",
                           subject=f"Statement {start:%d-%m-%Y} to {end:%d-%m-%Y}", event="statement", user=u,
                           attachments=[(f"Statement {p['name']}.pdf", pdf, "application/pdf")])
            to = p["email"]
    flash(f"Sent to {to}." if ok else f"Not sent: {err}", "success" if ok else "error")
    return redirect(url_for("notify.index"))
