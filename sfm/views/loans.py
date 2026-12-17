"""Hand loan register: money lent to or borrowed from people outside the books (friends, other pumps,
staff relatives). Counter-cash movements go into Daily Closing."""
from decimal import Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from .. import db
from ..books import LOAN_KIND, LOAN_MODES, loan_balances
from ..security import assert_writable, audit, can, claim_form_token, current_user, login_required
from ..util import ZERO, UserError, clean, inr, parse_date, to_dec, today
from ._common import go_back, int_arg

bp = Blueprint("loans", __name__)


def _user():
    return current_user()["username"]


@bp.route("/hand-loans")
@login_required("hand_loans")
def index():
    with db.tx() as cur:
        rows = loan_balances(cur)
        cur.execute("""SELECT t.*, l.name FROM hand_loan_txns t JOIN hand_loans l ON l.id=t.loan_id
                       ORDER BY t.business_date DESC, t.id DESC LIMIT 60""")
        recent = cur.fetchall()
    owed_to_us = sum((Decimal(r["balance"]) for r in rows if Decimal(r["balance"]) > 0), ZERO)
    we_owe = sum((-Decimal(r["balance"]) for r in rows if Decimal(r["balance"]) < 0), ZERO)
    late = [r for r in rows if r["due_on"] and r["due_on"] < today() and Decimal(r["balance"]) != 0]
    return render_template("books/loans.html", rows=rows, recent=recent, owed_to_us=owed_to_us, we_owe=we_owe, late=late,
                           KIND=LOAN_KIND, MODES=LOAN_MODES)


@bp.route("/hand-loans/<int:lid>")
@login_required("hand_loans")
def person(lid):
    with db.tx() as cur:
        cur.execute("SELECT * FROM hand_loans WHERE id=%s", (lid,))
        p = cur.fetchone()
        if not p:
            abort(404)
        cur.execute("SELECT * FROM hand_loan_txns WHERE loan_id=%s ORDER BY business_date, id", (lid,))
        txns = [dict(r) for r in cur.fetchall()]
    bal = ZERO
    for t in txns:
        if not t["voided"]:
            bal += Decimal(t["amount"]) * (1 if t["kind"] in ("given", "repaid") else -1)
        t["running"] = bal
    return render_template("books/loan.html", p=p, txns=txns, bal=bal, KIND=LOAN_KIND, MODES=LOAN_MODES)


@bp.route("/hand-loans/entry", methods=["POST"])
@login_required("hand_loans")
def entry():
    kind = request.form.get("kind")
    if kind not in LOAN_KIND:
        raise UserError("Choose given, returned, taken or repaid.")
    d = parse_date(request.form.get("business_date") or today().isoformat())
    if d > today():
        raise UserError("You cannot enter a future date.")
    amt = to_dec(request.form.get("amount"), "Amount", allow_blank=False)
    if amt <= 0:
        raise UserError("Amount must be more than zero.")
    mode = request.form.get("pay_mode") if request.form.get("pay_mode") in LOAN_MODES else "Counter cash"
    due = parse_date(request.form.get("due_date"), "Return by") if request.form.get("due_date") else None
    lid = int_arg("loan_id")
    name = clean(request.form.get("name"), 80)
    with db.tx() as cur:
        claim_form_token(cur)
        if lid:
            cur.execute("SELECT * FROM hand_loans WHERE id=%s FOR UPDATE", (lid,))
            p = cur.fetchone()
            if not p:
                raise UserError("Choose the person.")
        else:
            if not name:
                raise UserError("Write the person's name.")
            cur.execute("SELECT * FROM hand_loans WHERE LOWER(TRIM(name))=LOWER(TRIM(%s))", (name,))
            p = cur.fetchone()
            if not p:
                mobile = "".join(ch for ch in request.form.get("mobile", "") if ch.isdigit())[-10:]
                cur.execute("INSERT INTO hand_loans (name, mobile, note) VALUES (%s,%s,%s) RETURNING *",
                            (name, mobile, clean(request.form.get("note"), 200)))
                p = cur.fetchone()
        counter = mode == "Counter cash"
        if counter:
            assert_writable(cur, d)
            cur.execute("INSERT INTO days (business_date) VALUES (%s) ON CONFLICT DO NOTHING", (d,))
        cur.execute("""INSERT INTO hand_loan_txns (loan_id, business_date, kind, amount, pay_mode, counter, due_date, remarks,
                                                   created_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                    (p["id"], d, kind, amt, mode, counter, due, clean(request.form.get("remarks"), 200), _user()))
        t = cur.fetchone()
        audit(cur, "create", "hand_loan", t["id"], f"Hand loan {LOAN_KIND[kind][0]} {inr(amt)} – {p['name']} ({mode})",
              after=t, business_date=d)
    flash(f"{LOAN_KIND[kind][0]} {inr(amt)} – {p['name']}." + (" Counted in Daily Closing cash." if counter else ""), "success")
    return go_back(url_for("loans.person", lid=p["id"]))


@bp.route("/hand-loans/txn/<int:tid>/void", methods=["POST"])
@login_required("hand_loans")
def void(tid):
    if not can("cancel_entries"):
        abort(403)
    reason = clean(request.form.get("reason"), 200)
    if not reason:
        raise UserError("Write why it is cancelled.")
    with db.tx() as cur:
        cur.execute("SELECT * FROM hand_loan_txns WHERE id=%s FOR UPDATE", (tid,))
        t = cur.fetchone()
        if not t or t["voided"]:
            abort(404)
        if t["counter"]:
            assert_writable(cur, t["business_date"])
        cur.execute("UPDATE hand_loan_txns SET voided=TRUE, void_reason=%s, voided_by=%s, voided_at=NOW() WHERE id=%s",
                    (reason, _user(), tid))
        audit(cur, "void", "hand_loan", tid, f"Cancelled hand loan entry {inr(t['amount'])}: {reason}", before=t,
              business_date=t["business_date"])
    flash("Entry cancelled.", "success")
    return redirect(url_for("loans.person", lid=t["loan_id"]))
