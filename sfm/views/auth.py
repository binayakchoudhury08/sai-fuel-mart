import hashlib
import os
import secrets
from datetime import timedelta

from flask import Blueprint, flash, redirect, render_template, request, session, url_for

from .. import db
from ..security import (LOCK_MINUTES, MAX_FAILED, ROLE_LABEL, ROLES, audit, check_pw, claim_form_token,
                        current_user, hash_pw, login_attempt_lockout, login_required,
                        validate_new_password)
from ..util import UserError, clean, now_ist

bp = Blueprint("auth", __name__)


def _start_session(u, remember):
    session.clear()  # also drops the cached user copy
    session["uid"] = u["id"]
    session["pw"] = hashlib.sha256(u["password_hash"].encode()).hexdigest()[:16]
    session.permanent = bool(remember)


def _safe_next(nxt):
    if nxt and nxt.startswith("/") and not nxt.startswith("//"):
        return nxt
    return url_for("main.dashboard")


def _has_login_photo():
    try:
        r = db.one("SELECT value FROM settings WHERE key='login_photo_path'")
        return bool(r and r["value"])
    except Exception:
        return False


@bp.route("/login", methods=["GET", "POST"])
def login():
    has_users = db.one("SELECT COUNT(*) AS n FROM users")["n"] > 0
    if not has_users:
        return redirect(url_for("auth.setup"))
    if current_user():
        return redirect(url_for("main.dashboard"))
    error = None
    username = ""
    if request.method == "POST":
        username = clean(request.form.get("username"), 60).lower()
        pw = request.form.get("password") or ""
        with db.tx() as cur:
            cur.execute("SELECT * FROM users WHERE LOWER(username)=%s FOR UPDATE", (username,))
            u = cur.fetchone()
            if not u or not u["active"]:
                error = "Wrong username or password."
            else:
                mins = login_attempt_lockout(u)
                if mins:
                    error = f"Too many wrong attempts. Try again in {mins} minute(s)."
                elif check_pw(u["password_hash"], pw):
                    cur.execute("UPDATE users SET failed_attempts=0, locked_until=NULL, last_login_at=NOW() "
                                "WHERE id=%s", (u["id"],))
                    _start_session(u, request.form.get("remember"))
                    from flask import g
                    g.user = {"username": u["username"], "role": u["role"]}
                    audit(cur, "login", "user", u["id"], f"{u['username']} signed in")
                else:
                    fails = u["failed_attempts"] + 1
                    lock = now_ist() + timedelta(minutes=LOCK_MINUTES) if fails >= MAX_FAILED else None
                    cur.execute("UPDATE users SET failed_attempts=%s, locked_until=%s WHERE id=%s",
                                (0 if lock else fails, lock, u["id"]))
                    error = ("Too many wrong attempts. Account paused for "
                             f"{LOCK_MINUTES} minutes.") if lock else "Wrong username or password."
        if not error:
            return redirect(_safe_next(request.args.get("next")))
    return render_template("auth/login.html", error=error, username=username, login_photo=_has_login_photo(),
                           pending=_pending_count())


def _pending_count():
    try:
        return db.one("SELECT COUNT(*) AS n FROM access_requests WHERE status='pending'")["n"]
    except Exception:
        return 0


MAX_PENDING = 30


def _valid_username(username):
    if not username or len(username) < 3 or not username.replace(".", "").replace("-", "").replace("_", "").isalnum():
        raise UserError("Username: at least 3 letters or numbers (dot, dash and underscore are fine).")


@bp.route("/signup", methods=["GET", "POST"])
def signup():
    """Ask for an account. Nothing is created until the owner approves it in Users."""
    if current_user():
        return redirect(url_for("main.dashboard"))
    from .. import fleet
    console = fleet.is_console()
    f = request.form
    error = None
    if request.method == "POST":
        try:
            if f.get("website"):          # hidden field: only robots fill it
                return redirect(url_for("auth.signup_sent"))
            name = clean(f.get("full_name"), 80)
            phone = clean(f.get("phone"), 20)
            username = clean(f.get("username"), 40).lower()
            if not name:
                raise UserError("Write your name.")
            if len("".join(ch for ch in phone if ch.isdigit())) < 10:
                raise UserError("Write a 10-digit mobile number so the owner can call you.")
            pw = f.get("password") or ""
            if console:
                username, pw = "", ""        # FleetPump: a call-back request, never a console login
            else:
                _valid_username(username)
                validate_new_password(pw, username)
                if pw != f.get("password2"):
                    raise UserError("The two passwords do not match.")
            role = f.get("role_wanted") if f.get("role_wanted") in ("operator", "manager") else "operator"
            if console:
                role = "owner"
                if not clean(f.get("pump_name"), 120):
                    raise UserError("Write the name of your petrol pump.")
            with db.tx() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(77002)")
                cur.execute("SELECT COUNT(*) AS n FROM access_requests WHERE status='pending'")
                if cur.fetchone()["n"] >= MAX_PENDING:
                    raise UserError("Too many requests are waiting. Please call the owner.")
                cur.execute("SELECT 1 FROM users WHERE LOWER(username)=%s UNION ALL "
                            "SELECT 1 FROM access_requests WHERE kind='signup' AND status='pending' AND LOWER(username)=%s",
                            (username, username))
                if username and cur.fetchone():
                    raise UserError(f"Username '{username}' is taken. Choose another.")
                cur.execute("""INSERT INTO access_requests (kind, full_name, username, phone, email, role_wanted,
                               pump_name, city, note, password_hash) VALUES ('signup',%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                            (name, username, phone, clean(f.get("email"), 120), role, clean(f.get("pump_name"), 120),
                             clean(f.get("city"), 80), clean(f.get("note"), 300), hash_pw(pw) if pw else ""))
            return redirect(url_for("auth.signup_sent"))
        except UserError as e:
            error = str(e)
    return render_template("auth/signup.html", error=error, f=f, console=console, login_photo=_has_login_photo())


@bp.route("/signup/sent")
def signup_sent():
    return render_template("auth/sent.html", kind="signup", login_photo=_has_login_photo())


@bp.route("/forgot", methods=["GET", "POST"])
def forgot():
    """Password help: the request goes to the owner, who sets a temporary password."""
    if current_user():
        return redirect(url_for("main.dashboard"))
    f = request.form
    error = None
    if request.method == "POST":
        try:
            if f.get("website"):
                return redirect(url_for("auth.forgot_sent"))
            username = clean(f.get("username"), 40).lower()
            phone = clean(f.get("phone"), 20)
            if not username:
                raise UserError("Write your username.")
            with db.tx() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(77002)")
                cur.execute("SELECT COUNT(*) AS n FROM access_requests WHERE status='pending'")
                if cur.fetchone()["n"] >= MAX_PENDING:
                    raise UserError("Too many requests are waiting. Please call the owner.")
                cur.execute("SELECT id FROM users WHERE LOWER(username)=%s AND active", (username,))
                known = cur.fetchone()
                cur.execute("SELECT 1 FROM access_requests WHERE kind='reset' AND status='pending' AND LOWER(username)=%s",
                            (username,))
                if known and not cur.fetchone():
                    cur.execute("INSERT INTO access_requests (kind, username, phone, note) VALUES ('reset',%s,%s,%s)",
                                (username, phone, clean(f.get("note"), 300)))
            # same answer whether or not the username exists (nobody can probe for usernames)
            return redirect(url_for("auth.forgot_sent"))
        except UserError as e:
            error = str(e)
    return render_template("auth/forgot.html", error=error, f=f, login_photo=_has_login_photo())


@bp.route("/forgot/sent")
def forgot_sent():
    return render_template("auth/sent.html", kind="reset", login_photo=_has_login_photo())


@bp.route("/logout", methods=["POST", "GET"])
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    """First-run: create the owner account. Needs SETUP_CODE from Render's
    environment so a stranger who finds the URL first can't take over."""
    if db.one("SELECT COUNT(*) AS n FROM users")["n"] > 0:
        return redirect(url_for("auth.login"))
    code_required = os.environ.get("SETUP_CODE", "").strip()
    error = None
    if request.method == "POST":
        try:
            if not code_required:
                raise UserError("SETUP_CODE is not set on the server. Add it in Render → Environment, "
                                "then reload this page.")
            if not secrets.compare_digest(request.form.get("setup_code", "").strip(), code_required):
                raise UserError("Setup code is wrong.")
            username = clean(request.form.get("username"), 40).lower()
            if not username.isidentifier() and not username.replace(".", "").replace("-", "").isalnum():
                raise UserError("Username can use letters, numbers, dot and dash only.")
            pw = request.form.get("password") or ""
            validate_new_password(pw, username)
            if pw != request.form.get("password2"):
                raise UserError("The two passwords do not match.")
            with db.tx() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(77001)")
                cur.execute("SELECT COUNT(*) AS n FROM users")
                if cur.fetchone()["n"]:
                    return redirect(url_for("auth.login"))
                cur.execute("""INSERT INTO users (username, full_name, password_hash, role)
                               VALUES (%s,%s,%s,'owner') RETURNING *""",
                            (username, clean(request.form.get("full_name"), 80), hash_pw(pw)))
                u = cur.fetchone()
                from flask import g
                g.user = {"username": username, "role": "owner"}
                audit(cur, "create", "user", u["id"], f"Owner account '{username}' created at first setup")
            _start_session(u, True)
            flash("Owner account created. Next: set fuel rates and nozzles in Settings.", "success")
            return redirect(url_for("admin.settings"))
        except UserError as e:
            error = str(e)
    return render_template("auth/setup.html", error=error, code_required=bool(code_required))


@bp.route("/account/password", methods=["GET", "POST"])
@login_required()
def change_password():
    if request.method == "POST":
        old = request.form.get("old_password") or ""
        new = request.form.get("new_password") or ""
        with db.tx() as cur:
            cur.execute("SELECT * FROM users WHERE id=%s FOR UPDATE", (current_user()["id"],))
            u = cur.fetchone()
            if not check_pw(u["password_hash"], old):
                raise UserError("Current password is wrong.")
            validate_new_password(new, u["username"])
            if new != request.form.get("new_password2"):
                raise UserError("The two new passwords do not match.")
            h = hash_pw(new)
            cur.execute("UPDATE users SET password_hash=%s, must_change_pw=FALSE WHERE id=%s", (h, u["id"]))
            audit(cur, "update", "user", u["id"], "Changed own password")
            u = dict(u); u["password_hash"] = h
        _start_session(u, session.permanent)
        flash("Password changed.", "success")
        return redirect(url_for("main.dashboard"))
    return render_template("auth/password.html")


# ------------------------------------------------------------------ users (owner)
@bp.route("/users")
@login_required("users")
def users():
    rows = db.query("SELECT * FROM users ORDER BY active DESC, role, username")
    reqs = db.query("SELECT * FROM access_requests WHERE status='pending' ORDER BY created_at")
    from .. import fleet
    return render_template("auth/users.html", rows=rows, roles=ROLES, reqs=reqs, console=fleet.is_console())


@bp.route("/users/requests/<int:rid>", methods=["POST"])
@login_required("users")
def user_request(rid):
    action = request.form.get("action")
    me = current_user()
    with db.tx() as cur:
        cur.execute("SELECT * FROM access_requests WHERE id=%s AND status='pending' FOR UPDATE", (rid,))
        r = cur.fetchone()
        if not r:
            raise UserError("This request was already handled.")
        if action == "reject":
            cur.execute("UPDATE access_requests SET status='rejected', decided_by=%s, decided_at=NOW() WHERE id=%s",
                        (me["username"], rid))
            audit(cur, "update", "access_request", rid, f"Rejected {r['kind']} request from '{r['username']}'")
            flash("Request removed.", "success")
        elif action == "approve" and r["kind"] == "signup" and __import__("sfm.fleet", fromlist=["x"]).is_console():
            # FleetPump console: a sign-up is a pump owner asking for FleetPump. It never becomes a console login;
            # the admin makes an owner account from it (owner form comes pre-filled).
            cur.execute("UPDATE access_requests SET status='approved', password_hash='', decided_by=%s, decided_at=NOW() "
                        "WHERE id=%s", (me["username"], rid))
            audit(cur, "update", "access_request", rid, f"FleetPump request from '{r['full_name']}' taken up")
            from urllib.parse import urlencode
            q = urlencode({"name": r["full_name"], "phone": r["phone"], "email": r["email"],
                           "area": ", ".join(x for x in (r["pump_name"], r["city"]) if x), "notes": r["note"]})
            return redirect(url_for("fleet.owner_new") + "?" + q)
        elif action == "approve" and r["kind"] == "signup":
            role = request.form.get("role") or r["role_wanted"]
            if role not in ROLES:
                raise UserError("Choose a role.")
            if role in ("owner", "admin") and me["role"] != "owner":
                raise UserError("Only the owner can give the Owner or Admin role.")
            cur.execute("SELECT 1 FROM users WHERE LOWER(username)=%s", (r["username"].lower(),))
            if cur.fetchone():
                raise UserError(f"Username '{r['username']}' is already used. Reject this request and ask them to sign up again.")
            cur.execute("""INSERT INTO users (username, full_name, password_hash, role) VALUES (%s,%s,%s,%s) RETURNING id""",
                        (r["username"], r["full_name"], r["password_hash"], role))
            uid = cur.fetchone()["id"]
            cur.execute("UPDATE access_requests SET status='approved', password_hash='', decided_by=%s, decided_at=NOW() "
                        "WHERE id=%s", (me["username"], rid))
            audit(cur, "create", "user", uid, f"Approved sign-up of '{r['username']}' as {role}")
            flash(f"{r['full_name'] or r['username']} can sign in now as {ROLE_LABEL[role]}.", "success")
        elif action == "reset" and r["kind"] == "reset":
            pw = request.form.get("password") or ""
            validate_new_password(pw, r["username"])
            cur.execute("UPDATE users SET password_hash=%s, must_change_pw=TRUE, failed_attempts=0, locked_until=NULL "
                        "WHERE LOWER(username)=%s RETURNING id", (hash_pw(pw), r["username"].lower()))
            u = cur.fetchone()
            if not u:
                raise UserError("That user no longer exists.")
            cur.execute("UPDATE access_requests SET status='done', decided_by=%s, decided_at=NOW() WHERE id=%s",
                        (me["username"], rid))
            audit(cur, "update", "user", u["id"], f"Reset password for '{r['username']}' (password help request)")
            flash(f"Temporary password set for {r['username']}. Tell them on the phone; they must change it at sign-in.", "success")
        else:
            raise UserError("Unknown action.")
    return redirect(url_for("auth.users"))


@bp.route("/users/new", methods=["POST"])
@login_required("users")
def user_new():
    username = clean(request.form.get("username"), 40).lower()
    role = request.form.get("role")
    if not username or not username.replace(".", "").replace("-", "").replace("_", "").isalnum():
        raise UserError("Username can use letters, numbers, dot, dash and underscore only.")
    if role not in ROLES:
        raise UserError("Choose a role.")
    if role in ("owner", "admin") and current_user()["role"] != "owner":
        raise UserError("Only the owner can create Owner or Admin accounts.")
    pw = request.form.get("password") or ""
    validate_new_password(pw, username)
    with db.tx() as cur:
        claim_form_token(cur)
        cur.execute("SELECT 1 FROM users WHERE LOWER(username)=%s", (username,))
        if cur.fetchone():
            raise UserError(f"Username '{username}' is taken.")
        cur.execute("""INSERT INTO users (username, full_name, password_hash, role, must_change_pw)
                       VALUES (%s,%s,%s,%s,TRUE) RETURNING id""",
                    (username, clean(request.form.get("full_name"), 80), hash_pw(pw), role))
        uid = cur.fetchone()["id"]
        audit(cur, "create", "user", uid, f"Created {role} account '{username}'")
    flash(f"Account '{username}' created. They must change the password at first sign-in.", "success")
    return redirect(url_for("auth.users"))


@bp.route("/users/<int:uid>", methods=["POST"])
@login_required("users")
def user_update(uid):
    action = request.form.get("action")
    with db.tx() as cur:
        cur.execute("SELECT * FROM users WHERE id=%s FOR UPDATE", (uid,))
        u = cur.fetchone()
        if not u:
            raise UserError("User not found.")
        if u["role"] in ("owner", "admin") and current_user()["role"] != "owner" and u["id"] != current_user()["id"]:
            raise UserError("Only the owner can change Owner or Admin accounts.")
        if action == "reset":
            pw = request.form.get("password") or ""
            validate_new_password(pw, u["username"])
            cur.execute("UPDATE users SET password_hash=%s, must_change_pw=TRUE, failed_attempts=0, "
                        "locked_until=NULL WHERE id=%s", (hash_pw(pw), uid))
            audit(cur, "update", "user", uid, f"Reset password for '{u['username']}'")
            flash(f"Password reset for {u['username']}. Old sessions are signed out.", "success")
        elif action in ("disable", "enable"):
            if uid == current_user()["id"]:
                raise UserError("You cannot disable your own account.")
            if action == "disable" and u["role"] == "owner":
                cur.execute("SELECT COUNT(*) AS n FROM users WHERE role='owner' AND active AND id<>%s", (uid,))
                if cur.fetchone()["n"] == 0:
                    raise UserError("Keep at least one active owner.")
            cur.execute("UPDATE users SET active=%s WHERE id=%s", (action == "enable", uid))
            audit(cur, "update", "user", uid, f"{action.title()}d account '{u['username']}'")
            flash(f"{u['username']} {action}d.", "success")
        elif action == "role":
            new_role = request.form.get("role")
            if new_role not in ROLES:
                raise UserError("Choose a role.")
            if new_role in ("owner", "admin") and current_user()["role"] != "owner":
                raise UserError("Only the owner can give the Owner or Admin role.")
            if uid == current_user()["id"] and new_role != "owner":
                raise UserError("You cannot remove your own owner role.")
            cur.execute("UPDATE users SET role=%s WHERE id=%s", (new_role, uid))
            audit(cur, "update", "user", uid, f"Role of '{u['username']}' {u['role']} → {new_role}")
            cur.execute("INSERT INTO settings (key, value) VALUES ('users_changed_at', %s) ON CONFLICT (key) "
                        "DO UPDATE SET value=EXCLUDED.value", (str(__import__('time').time()),))
            flash("Role updated.", "success")
    return redirect(url_for("auth.users"))
