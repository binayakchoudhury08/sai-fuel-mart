"""FleetPump console — the launch wizard (Gmail → keys → GitHub → Vercel → live), owner logins,
unlock codes for owners who want to change their keys, and the owner's own page (/my)."""
import json
import os
import re
import secrets
import time
from datetime import timedelta

from flask import abort, flash, g, jsonify, redirect, render_template, request, session, url_for

from .. import db, launch
from ..fleet import ENV_GROUPS, is_master
from ..secretbox import open_, seal
from ..security import audit, claim_form_token, current_user, hash_pw, login_required
from ..util import UserError
from .fleet import _ensure_kit, _kit, _master_only, _pump, bp

UNLOCK_MINUTES = 30


# ------------------------------------------------------------------ which keys exist
def pasted_names():
    """Settings a human pastes (the rest are generated or come from the pump's record)."""
    out = []
    for g_ in ENV_GROUPS:
        for name, need, src, help_, where in g_["items"]:
            if src is None or name == "GITHUB_TOKEN":
                out.append((g_["title"], name, need, help_, where))
    out.append(("Deploy (FleetPump only — not sent to the pump)", "VERCEL_TOKEN", "optional",
                "The pump's own Vercel token. Leave empty to use BR LABS' Vercel.", "vercel.com → Account Settings → Tokens → Create."))
    out.append(("Deploy (FleetPump only — not sent to the pump)", "VERCEL_TEAM_ID", "optional",
                "Only if that token belongs to a Vercel team.", "Vercel → Team Settings → General → Team ID."))
    return out


PASTED = lambda: [n for _, n, _, _, _ in pasted_names()]


def keys_of(p):
    return open_(p["keys_enc"], {}) or {}


def pump_env(p, kit, keys, master):
    """Every Vercel setting of a pump: generated + its record + what was pasted."""
    env = {"SECRET_KEY": kit.get("secret"), "SETUP_CODE": kit.get("setup"), "LICENCE_KEY": p["licence_key"],
           "LICENCE_SERVER": master, "CRON_SECRET": kit.get("cron"), "WA_VERIFY_TOKEN": kit.get("verify"),
           "TANK_SYNC_SECRET": kit.get("tank"), "WA_OWNERS": p["wa_owners"] or None,
           "GITHUB_REPO": p["github_repo"] or launch.main_repo(),
           # a pump on its OWN GitHub/Vercel never gets BR LABS' token (the owner can read their own Vercel)
           "GITHUB_TOKEN": keys.get("GITHUB_TOKEN") or (None if own_repo(p) else os.environ.get("GITHUB_TOKEN")) or None}
    if (p["github_repo"] or launch.main_repo()) == launch.main_repo():    # shared robot: per-pump key
        slug = launch.slug(p["name"])
        env.update(FLEET_PUMP=slug, TALLY_ROBOT_KEY=launch.robot_key(slug) or None)
    for k, v in keys.items():
        if k not in launch.DEPLOY_ONLY and v:
            env[k] = v
    return {k: v for k, v in env.items() if v}


def _log_change(cur, pid, who, names, reason):
    cur.execute("INSERT INTO fleet_key_changes (pump_id, by_user, who, reason, names) VALUES (%s,%s,%s,%s,%s)",
                (pid, current_user()["username"], who, reason[:300], ", ".join(names)[:500]))


def _set_launch(cur, pid, **kw):
    cur.execute("UPDATE fleet_pumps SET launch = launch || %s::jsonb WHERE id=%s", (json.dumps(kw), pid))


# ------------------------------------------------------------------ new pump: Gmail + owner login
def gmail_ideas(name):
    s = launch.slug(name)
    return [f"{s}@gmail.com", f"{s}1@gmail.com", f"{s}.pump@gmail.com", f"{s}{time.strftime('%y')}@gmail.com"]


def _password(name):
    word = (re.sub(r"[^A-Za-z]", "", name or "") or "Pump")[:6].capitalize()
    return f"{word}@{secrets.randbelow(9000) + 1000}{secrets.choice('abcdefghjkmnpqrstuvwxyz')}{secrets.choice('ABCDEFGHJKMNPQRSTUVWXYZ')}"


def prepare_new(cur, pid, name):
    """Right after Generate: a Gmail suggestion with a password. The owner's login is made later, on the owner page,
    once every pump of that owner has its Vercel link (fleet_biz.owner_login)."""
    gpw = _password(name)
    cur.execute("UPDATE fleet_pumps SET gmail=%s, gmail_pw_enc=%s WHERE id=%s", (gmail_ideas(name)[0], seal(gpw), pid))


def make_owner_login(cur, pid, name, reset=False):
    base = launch.slug(name)[:20]
    cur.execute("SELECT owner_username FROM fleet_pumps WHERE id=%s", (pid,))
    user = cur.fetchone()["owner_username"]
    if not user:
        user, n = base, 1
        while True:
            cur.execute("SELECT 1 FROM users WHERE username=%s", (user,))
            if not cur.fetchone():
                break
            n += 1
            user = f"{base}{n}"
    pw = _password(name)
    h = hash_pw(pw)
    cur.execute("SELECT id FROM users WHERE username=%s", (user,))
    r = cur.fetchone()
    if r:
        cur.execute("""UPDATE users SET password_hash=%s, active=TRUE, fleet_pump_id=%s, failed_attempts=0,
                       locked_until=NULL, must_change_pw=FALSE WHERE id=%s""", (h, pid, r["id"]))
    else:
        cur.execute("""INSERT INTO users (username, full_name, password_hash, role, fleet_pump_id)
                       VALUES (%s,%s,%s,'operator',%s)""", (user, f"{name} (owner)", h, pid))
    cur.execute("UPDATE fleet_pumps SET owner_username=%s, owner_pw_hash=%s, owner_pw_enc=%s WHERE id=%s",
                (user, h, seal(pw), pid))
    return user, pw


@bp.route("/fleet/<int:pid>/gmail", methods=["POST"])
@login_required("owner")
def gmail_save(pid):
    _master_only()
    with db.tx() as cur:
        claim_form_token(cur)
        p = _pump(cur, pid)
        addr = (request.form.get("gmail") or "").strip().lower()
        if addr and not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", addr):
            raise UserError("Write the full Gmail address, e.g. ramfuels@gmail.com.")
        pw = (request.form.get("gmail_pw") or "").strip() or open_(p["gmail_pw_enc"], "")
        if request.form.get("new_pw") == "1":
            pw = _password(p["name"])
        cur.execute("UPDATE fleet_pumps SET gmail=%s, gmail_pw_enc=%s, gmail_done=%s WHERE id=%s",
                    (addr or p["gmail"], seal(pw), request.form.get("done") == "1", pid))
        audit(cur, "update", "fleet_pump", pid, f"Fleet: Gmail for “{p['name']}” saved")
    flash("Gmail saved.", "success")
    return redirect(url_for("fleet.pump", pid=pid) + "#gmail")


@bp.route("/fleet/<int:pid>/keys", methods=["POST"])
@login_required("owner")
def keys_save(pid):
    _master_only()
    with db.tx() as cur:
        claim_form_token(cur)
        p = _pump(cur, pid)
        keys = keys_of(p)
        changed = []
        for n in PASTED():
            if f"k_{n}" in request.form:
                v = (request.form.get(f"k_{n}") or "").strip()
                if v != (keys.get(n) or ""):
                    changed.append(n)
                    if v:
                        keys[n] = v
                    else:
                        keys.pop(n, None)
        cur.execute("UPDATE fleet_pumps SET keys_enc=%s WHERE id=%s", (seal(keys), pid))
        if changed:
            _log_change(cur, pid, "admin", changed, request.form.get("reason") or "set by admin")
            audit(cur, "update", "fleet_pump", pid, f"Fleet: keys of “{p['name']}” changed — {', '.join(changed)}")
        p = _pump(cur, pid)
        synced = _sync_vercel(cur, p, keys) if changed and p["vercel_project"] else None
    flash(f"Keys saved ({len(changed)} changed)." + (f" {synced}" if synced else ""), "success")
    return redirect(url_for("fleet.pump", pid=pid) + "#keys")


def _sync_vercel(cur, p, keys, redeploy=True):
    """Push the pump's settings to its Vercel project and redeploy. Returns a short note (never raises)."""
    try:
        kit = _ensure_kit(cur, p)
        launch.set_env(p["vercel_project"], pump_env(p, kit, keys, request.host_url.rstrip("/")), keys)
        if redeploy:
            L = p["launch"] or {}
            launch.deploy(p["vercel_project"], launch.slug(p["name"]), p["github_repo"] or launch.main_repo(),
                          L.get("mode", "git"), keys, sha=L.get("pinned"))
        return "Sent to its Vercel and redeploying."
    except UserError as e:
        return f"Saved, but Vercel was not updated: {e}"
    except Exception as e:
        return f"Saved, but Vercel was not updated: {str(e)[:120]}"


# ------------------------------------------------------------------ updates: follow main, or hold on a version
def apply_hold(cur, p, hold):
    """One repository for every pump → 'updates held' pins the pump's Vercel to the commit it runs now;
    switching updates back on follows main again and deploys the newest code. Returns a short note."""
    if not p["vercel_project"] or (p["github_repo"] or launch.main_repo()) != launch.main_repo():
        return ""
    L = p["launch"] or {}
    if L.get("mode") == "cli":
        return ""                                         # CLI pumps: fleet-sync simply skips held pumps
    keys = keys_of(p)
    try:
        if hold and not L.get("pinned"):
            sha = launch.current_sha(p["vercel_project"], keys)
            if not sha:
                return "Could not read its current version from Vercel — updates are not held yet."
            launch.set_hold(p["vercel_project"], keys, sha)
            _set_launch(cur, p["id"], pinned=sha)
            return f"Held on version {sha[:7]}."
        if not hold and L.get("pinned"):
            launch.set_hold(p["vercel_project"], keys, None)
            cur.execute("UPDATE fleet_pumps SET launch = launch - 'pinned' WHERE id=%s", (p["id"],))
            launch.deploy(p["vercel_project"], launch.slug(p["name"]), launch.main_repo(), "git", keys)
            return "Updates back on — deploying the newest version now."
    except UserError as e:
        return f"Vercel was not changed: {e}"
    except Exception as e:
        return f"Vercel was not changed: {str(e)[:120]}"
    return ""


# ------------------------------------------------------------------ launch steps (called one by one by the page)
STEPS = ("repo", "code", "vercel", "deploy", "live")


def own_repo(p):
    """The pump has its own repository (in its own GitHub) — not the shared main one."""
    return bool(p["github_repo"]) and p["github_repo"] != launch.main_repo()


@bp.route("/fleet/<int:pid>/launch/<step>", methods=["POST"])
@login_required("owner")
def launch_step(pid, step):
    _master_only()
    if step not in STEPS:
        abort(404)
    master = request.host_url.rstrip("/")
    try:
        with db.tx() as cur:
            p = _pump(cur, pid)
            keys = keys_of(p)
            L = p["launch"] or {}
            name = launch.slug(p["name"])
            repo = p["github_repo"] or launch.main_repo()
            if step in ("repo", "code") and not own_repo(p):
                _set_launch(cur, pid, **{step: "done"})
                return jsonify(ok=True, done=True, msg="Not needed — runs from the main repository.")
            if step == "repo":
                ok, msg = launch.repo_access(repo)
                if ok:
                    _set_launch(cur, pid, repo="done")
                return jsonify(ok=ok, done=ok, msg=msg)
            if step == "code":
                if launch.code_arrived(repo):
                    _set_launch(cur, pid, code="done")
                    return jsonify(ok=True, done=True, msg=f"The system is in {repo}.")
                if not L.get("code_sent_at") or time.time() - float(L["code_sent_at"]) > 300:
                    launch.send_code(repo)
                    _set_launch(cur, pid, code_sent_at=time.time())
                return jsonify(ok=True, done=False, wait=15, msg="Copying the code into the pump's GitHub (about 1 minute)…")
            if own_repo(p) and step != "live" and L.get("code") != "done":
                return jsonify(ok=False, msg="Steps 1 and 2 first: the pump's GitHub repository and the code.")
            if step == "vercel":
                if own_repo(p) and not keys.get("VERCEL_TOKEN"):
                    return jsonify(ok=False, msg="Paste the pump's OWN VERCEL_TOKEN in Keys (from the pump's Vercel "
                                   "account → Account Settings → Tokens) so the project is made in its account.")
                if not keys.get("DATABASE_URL"):
                    return jsonify(ok=False, msg="Paste DATABASE_URL in Keys first (the pump's Supabase).")
                if not p["github_repo"]:
                    cur.execute("UPDATE fleet_pumps SET github_repo=%s WHERE id=%s", (repo, pid))
                    p = _pump(cur, pid)
                kit = _ensure_kit(cur, p)
                pj, acct, mode = launch.create_project(name, repo, pump_env(p, kit, keys, master), keys)
                cur.execute("UPDATE fleet_pumps SET vercel_project=%s WHERE id=%s", (pj, pid))
                _set_launch(cur, pid, vercel="done", mode=mode, account=acct)
                return jsonify(ok=True, done=True, msg=f"Vercel project “{name}” made from {repo} with every setting "
                               f"({'updates with every push' if mode == 'git' else 'deployed from GitHub Actions'}).")
            if not p["vercel_project"]:
                return jsonify(ok=False, msg="Make the Vercel project first.")
            if step == "deploy":
                if not L.get("deploy_at") or time.time() - float(L["deploy_at"]) > 600 or request.args.get("again"):
                    launch.deploy(p["vercel_project"], name, repo, L.get("mode", "git"), keys, sha=L.get("pinned"))
                    _set_launch(cur, pid, deploy_at=time.time())
                state, url = launch.deploy_state(p["vercel_project"], keys)
                if url:
                    cur.execute("UPDATE fleet_pumps SET last_url=%s WHERE id=%s", (url, pid))
                if state == "READY":
                    _set_launch(cur, pid, deploy="done")
                    return jsonify(ok=True, done=True, msg=f"Deployed: {url}", url=url)
                if state in ("ERROR", "CANCELED"):
                    return jsonify(ok=False, msg=f"Vercel build {state.lower()} — open the project in Vercel to see why, then press Retry.")
                return jsonify(ok=True, done=False, wait=15, msg=f"Building on Vercel… ({state.lower()})")
            if step == "live":
                state, url = launch.deploy_state(p["vercel_project"], keys)
                url = url or p["last_url"]
                if url and launch.is_live(url):
                    cur.execute("UPDATE fleet_pumps SET last_url=%s WHERE id=%s", (url, pid))
                    _set_launch(cur, pid, live="done")
                    audit(cur, "update", "fleet_pump", pid, f"Fleet: “{p['name']}” is live at {url}")
                    return jsonify(ok=True, done=True, msg=f"Live: {url}", url=url)
                return jsonify(ok=True, done=False, wait=10, msg="Waiting for the site to answer…")
    except UserError as e:
        return jsonify(ok=False, msg=str(e))
    except Exception as e:
        return jsonify(ok=False, msg=f"Something went wrong: {str(e)[:200]}")


@bp.route("/fleet/<int:pid>/owner-reset", methods=["POST"])
@login_required("owner")
def owner_reset(pid):
    _master_only()
    with db.tx() as cur:
        claim_form_token(cur)
        p = _pump(cur, pid)
        user, pw = make_owner_login(cur, pid, p["name"], reset=True)
        audit(cur, "update", "fleet_pump", pid, f"Fleet: owner login of “{p['name']}” reset")
    flash(f"New FleetPump password for {user}: {pw} (it is also shown on this page).", "success")
    return redirect(url_for("fleet.pump", pid=pid) + "#owner")


@bp.route("/fleet/<int:pid>/unlock-code", methods=["POST"])
@login_required("owner")
def unlock_code(pid):
    _master_only()
    code = f"{secrets.randbelow(900000) + 100000}"
    with db.tx() as cur:
        claim_form_token(cur)
        p = _pump(cur, pid)
        cur.execute("""INSERT INTO fleet_unlocks (pump_id, code_hash, note, created_by, expires_at)
                       VALUES (%s,%s,%s,%s,NOW() + interval '24 hours')""",
                    (pid, hash_pw(code), (request.form.get("note") or "")[:200], current_user()["username"]))
        audit(cur, "create", "fleet_pump", pid, f"Fleet: unlock code made for “{p['name']}”")
    flash(f"Unlock code for {p['name']}: {code} — works once, for 24 hours. Share it with the owner.", "success")
    return redirect(url_for("fleet.pump", pid=pid) + "#owner")


# ------------------------------------------------------------------ the owner's own page
def _my_pump(cur):
    u = current_user() or {}
    if u.get("fleet_owner_id"):
        pid = request.values.get("pump", type=int)
        cur.execute("SELECT id FROM fleet_pumps WHERE owner_id=%s ORDER BY id", (u["fleet_owner_id"],))
        mine = [r["id"] for r in cur.fetchall()]
        if pid not in mine:
            abort(404)
        return _pump(cur, pid)
    pid = u.get("fleet_pump_id")
    if not pid:
        abort(404)
    return _pump(cur, pid)


def _my_url(p, anchor=""):
    u = current_user() or {}
    return url_for("fleet.my", pump=p["id"] if u.get("fleet_owner_id") else None) + anchor


def _unlocked(pid):
    return float(session.get(f"unlock_{pid}") or 0) > time.time()


@bp.route("/my")
@login_required("operator")
def my():
    if not is_master():
        abort(404)
    u = current_user() or {}
    if u.get("fleet_owner_id") and not request.args.get("pump"):
        from .fleet_biz import my_owner_page
        return my_owner_page(u["fleet_owner_id"])
    with db.tx() as cur:
        p = _my_pump(cur)
        kit = _ensure_kit(cur, p)
        open_keys = _unlocked(p["id"])
        k = _kit(p, request.host_url.rstrip("/"), kit)
        cur.execute("SELECT * FROM fleet_key_changes WHERE pump_id=%s ORDER BY id DESC LIMIT 20", (p["id"],))
        changes = cur.fetchall()
    return render_template("fleet/my.html", p=p, kit=k, open_keys=open_keys,
                           keys=keys_of(p) if open_keys else {}, names=pasted_names() if open_keys else [],
                           changes=changes, until=session.get(f"unlock_{p['id']}"))


@bp.route("/my/unlock", methods=["POST"])
@login_required("operator")
def my_unlock():
    reason = (request.form.get("reason") or "").strip()
    code = re.sub(r"\D", "", request.form.get("code") or "")
    if len(reason) < 4:
        raise UserError("Write why you want to change the keys.")
    with db.tx() as cur:
        claim_form_token(cur)
        p = _my_pump(cur)
        cur.execute("""SELECT * FROM fleet_unlocks WHERE pump_id=%s AND used_at IS NULL AND expires_at > NOW()
                       ORDER BY id DESC LIMIT 10""", (p["id"],))
        from ..security import check_pw
        hit = next((r for r in cur.fetchall() if check_pw(r["code_hash"], code)), None)
        if not hit:
            audit(cur, "denied", "fleet_pump", p["id"], f"Fleet: wrong unlock code by {current_user()['username']}")
            raise UserError("That unlock code is not right, already used, or older than 24 hours. Ask your provider for a new one.")
        cur.execute("UPDATE fleet_unlocks SET used_at=NOW(), used_by=%s, reason=%s WHERE id=%s",
                    (current_user()["username"], reason[:300], hit["id"]))
        audit(cur, "update", "fleet_pump", p["id"], f"Fleet: keys unlocked by the owner — {reason[:120]}")
    session[f"unlock_{p['id']}"] = time.time() + UNLOCK_MINUTES * 60
    session[f"unlock_reason_{p['id']}"] = reason[:300]
    flash(f"Keys unlocked for {UNLOCK_MINUTES} minutes.", "success")
    return redirect(_my_url(p, "#keys"))


@bp.route("/my/keys", methods=["POST"])
@login_required("operator")
def my_keys():
    with db.tx() as cur:
        claim_form_token(cur)
        p = _my_pump(cur)
        if not _unlocked(p["id"]):
            raise UserError("The keys are locked. Enter an unlock code from your provider first.")
        keys = keys_of(p)
        changed = []
        for n in PASTED():
            if n in launch.DEPLOY_ONLY or f"k_{n}" not in request.form:
                continue
            v = (request.form.get(f"k_{n}") or "").strip()
            if v != (keys.get(n) or ""):
                changed.append(n)
                if v:
                    keys[n] = v
                else:
                    keys.pop(n, None)
        cur.execute("UPDATE fleet_pumps SET keys_enc=%s WHERE id=%s", (seal(keys), p["id"]))
        note = ""
        if changed:
            _log_change(cur, p["id"], "owner", changed, session.get(f"unlock_reason_{p['id']}") or "")
            audit(cur, "update", "fleet_pump", p["id"], f"Fleet: owner changed keys — {', '.join(changed)}")
            p = _pump(cur, p["id"])
            note = _sync_vercel(cur, p, keys) if p["vercel_project"] else ""
    session.pop(f"unlock_{p['id']}", None)
    flash(f"Saved ({len(changed)} changed). The keys are locked again. {note}", "success")
    return redirect(_my_url(p, "#keys"))


@bp.route("/my/lock", methods=["POST"])
@login_required("operator")
def my_lock():
    with db.tx() as cur:
        claim_form_token(cur)
        p = _my_pump(cur)
    session.pop(f"unlock_{p['id']}", None)
    return redirect(_my_url(p))
