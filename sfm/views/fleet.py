"""Fleet — sell this software to other petrol pumps (master site only) + the licence check-in API."""
import json
import os
import re
import secrets
from datetime import date, timedelta

from flask import Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, url_for

from .. import db
from ..fleet import CLIENT_OFF_BY_DEFAULT, FEATURES, _get, _put, answer, is_master, new_key, version
from ..security import audit, claim_form_token, current_user, login_required
from ..util import UserError

bp = Blueprint("fleet", __name__)
api = Blueprint("api_fleet", __name__)

FIELDS = ("name", "tagline", "place", "address", "phone", "gstin", "owner_name", "owner_phone", "github_repo",
          "message", "notes", "wa_owners")


def _master_only():
    if not is_master():
        abort(404)


def _repo():
    return os.environ.get("GITHUB_REPO") or "brlabs-creation/fleetPumpMain"


def _sync_token(cur):
    if os.environ.get("FLEET_SYNC_TOKEN"):
        return os.environ["FLEET_SYNC_TOKEN"].strip()
    t = _get(cur, "fleet_sync_token")
    if not t:
        t = secrets.token_urlsafe(24)
        _put(cur, "fleet_sync_token", t)
    return t


def _form_pump(form):
    out = {k: re.sub(r"\s+", " ", (form.get(k) or "").strip())[:200] for k in FIELDS}
    out["notes"] = (form.get("notes") or "").strip()[:2000]
    out["wa_owners"] = re.sub(r"\s+", "", form.get("wa_owners") or "")[:300]
    site = (form.get("site") or "").strip().rstrip("/")
    if site and not site.startswith("http"):
        site = "https://" + site
    out["site"] = site[:200]
    out["github_repo"] = re.sub(r"^https?://github\.com/|\.git$|/$", "", out["github_repo"])
    if out["github_repo"] and not re.fullmatch(r"[\w.-]+/[\w.-]+", out["github_repo"]):
        raise UserError("GitHub repository must look like owner/repo, e.g. ramfuels/pump-software.")
    if not out["name"]:
        raise UserError("Write the pump's name.")
    out["gstin"] = out["gstin"].upper()[:15]
    try:
        out["valid_until"] = date.fromisoformat(form.get("valid_until")) if form.get("valid_until") else None
    except ValueError:
        raise UserError("Valid until must be a date.")
    out["status"] = "suspended" if form.get("status") == "suspended" else "active"
    out["auto_update"] = form.get("auto_update") == "1"
    # billing (prices come from Pricing)
    from .. import fleet_billing as fb
    out["bill_free"] = form.get("bill_free") == "1"
    out["bill_free_note"] = (form.get("bill_free_note") or "").strip()[:120]
    out["bill_plan"] = (form.get("bill_plan") or "").strip()[:40]
    out["bill_cycle"] = form.get("bill_cycle") if form.get("bill_cycle") in fb.CYCLES else "yearly"
    try:
        out["bill_start"] = date.fromisoformat(form["bill_start"]) if form.get("bill_start") else None
        out["bill_price"] = max(0, round(float((form.get("bill_price") or "0").replace(",", "").replace("₹", "")), 2))
    except ValueError:
        raise UserError("Billing start must be a date and the special price a number.")
    out["bill_gst"] = form.get("bill_gst") == "1"
    out["existing"] = form.get("existing") == "1"
    out["features"] = {k: form.get(f"f_{k}") == "1" for k in FEATURES}
    return out


@bp.route("/fleet")
@login_required("owner")
def index():
    _master_only()
    with db.tx() as cur:
        cur.execute("SELECT * FROM fleet_pumps ORDER BY name")
        pumps = cur.fetchall()
        mine = _get(cur, "fleet_self_features", {}) or {}
        token = _sync_token(cur)
        from .fleet_hub import overview
        ov = overview(cur, pumps)
    return render_template("fleet/index.html", pumps=pumps, FEATURES=FEATURES, mine=mine, version=version(),
                           token=token, repo=_repo(), today=date.today(), master_url=request.host_url.rstrip("/"), ov=ov)


@bp.route("/fleet/self", methods=["POST"])
@login_required("owner")
def self_features():
    """Switch a feature off for THIS site only (Sai Fuel Mart) — e.g. something built only for client pumps."""
    _master_only()
    with db.tx() as cur:
        claim_form_token(cur)
        f = {k: request.form.get(f"f_{k}") == "1" for k in FEATURES}
        _put(cur, "fleet_self_features", f)
        audit(cur, "update", "settings", None, "Fleet: features of this site — " +
              ", ".join(f"{k} {'on' if v else 'off'}" for k, v in f.items()))
    from .. import fleet
    fleet._memo["f"] = None
    flash("Features of this site saved.", "success")
    return redirect(url_for("fleet.index"))


@bp.route("/fleet/new", methods=["GET", "POST"])
@login_required("owner")
def new():
    _master_only()
    if request.method == "GET":
        oid = request.args.get("owner", type=int)
        kind = request.args.get("kind")
        if not oid and kind not in ("single", "existing"):
            return render_template("fleet/start.html")              # first: one pump, or several pumps of one owner?
        o, n = None, 0
        if oid:
            with db.tx() as cur:
                cur.execute("SELECT * FROM fleet_owners WHERE id=%s", (oid,))
                o = cur.fetchone()
                cur.execute("SELECT COUNT(*) AS n FROM fleet_pumps WHERE owner_id=%s", (oid,))
                n = cur.fetchone()["n"]
            if not o:
                abort(404)
        return render_template("fleet/edit.html", p=None, FEATURES=FEATURES, OFF=CLIENT_OFF_BY_DEFAULT, **_bill_ctx(),
                               default_until=date.today() + timedelta(days=365), owner=o, pump_no=n + 1,
                               existing_kind=kind == "existing")
    p = _form_pump(request.form)
    with db.tx() as cur:
        claim_form_token(cur)
        key = new_key()
        cur.execute("""INSERT INTO fleet_pumps (licence_key, name, tagline, place, address, phone, gstin, owner_name,
                       owner_phone, github_repo, auto_update, status, valid_until, features, message, notes, secret_key, setup_code, existing, wa_owners, last_url)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (key, p["name"], p["tagline"], p["place"], p["address"], p["phone"], p["gstin"], p["owner_name"],
                     p["owner_phone"], p["github_repo"], p["auto_update"], p["status"], p["valid_until"],
                     json.dumps(p["features"]), p["message"], p["notes"], secrets.token_hex(32),
                     f"{secrets.randbelow(900000) + 100000}", p["existing"], p["wa_owners"], p["site"]))
        pid = cur.fetchone()["id"]
        cur.execute("UPDATE fleet_pumps SET bill_free=%s, bill_free_note=%s, bill_plan=%s, bill_cycle=%s, bill_start=%s, bill_price=%s, bill_gst=%s WHERE id=%s",
                    (p["bill_free"], p["bill_free_note"], p["bill_plan"], p["bill_cycle"], p["bill_start"], p["bill_price"], p["bill_gst"], pid))
        from .fleet_biz import attach_new_pump
        oid = attach_new_pump(cur, pid, request.form)
        if not p["existing"]:
            from .fleet_ops import prepare_new
            prepare_new(cur, pid, p["name"])
        audit(cur, "create", "fleet_pump", pid, f"Fleet: new pump “{p['name']}” (licence {key})")
    flash(f"“{p['name']}” generated. Next: its Gmail, then its keys, then Launch, then paste its Vercel link. "
          "The owner's login is made on the owner page once every pump has its link.", "success")
    return redirect(url_for("fleet.pump", pid=pid) + ("#kit" if p["existing"] else "#gmail"))


def _bill_ctx():
    from .. import fleet_billing as fb
    with db.tx() as cur:
        pr = fb.pricing(cur)
    return {"plans": pr["plans"], "cycles": fb.CYCLES, "today_iso": date.today().isoformat()}


def _pump(cur, pid):
    cur.execute("SELECT * FROM fleet_pumps WHERE id=%s", (pid,))
    p = cur.fetchone()
    if not p:
        abort(404)
    return p


@bp.route("/fleet/<int:pid>", methods=["GET", "POST"])
@login_required("owner")
def pump(pid):
    _master_only()
    with db.tx() as cur:
        p = _pump(cur, pid)
        if request.method == "POST":
            claim_form_token(cur)
            f = _form_pump(request.form)
            cur.execute("""UPDATE fleet_pumps SET name=%s, tagline=%s, place=%s, address=%s, phone=%s, gstin=%s,
                           owner_name=%s, owner_phone=%s, github_repo=%s, auto_update=%s, status=%s, valid_until=%s,
                           features=%s, message=%s, notes=%s, existing=%s, wa_owners=%s,
                           last_url=COALESCE(NULLIF(%s,''), last_url) WHERE id=%s""",
                        (f["name"], f["tagline"], f["place"], f["address"], f["phone"], f["gstin"], f["owner_name"],
                         f["owner_phone"], f["github_repo"], f["auto_update"], f["status"], f["valid_until"],
                         json.dumps(f["features"]), f["message"], f["notes"], f["existing"], f["wa_owners"], f["site"], pid))
            if "bill_cycle" in request.form:          # the Billing box was on the form
                cur.execute("UPDATE fleet_pumps SET bill_free=%s, bill_free_note=%s, bill_plan=%s, bill_cycle=%s, bill_start=%s, bill_price=%s, bill_gst=%s WHERE id=%s",
                            (f["bill_free"], f["bill_free_note"], f["bill_plan"], f["bill_cycle"], f["bill_start"], f["bill_price"], f["bill_gst"], pid))
            audit(cur, "update", "fleet_pump", pid,
                  f"Fleet: “{f['name']}” saved — {f['status']}, valid until {f['valid_until'] or '—'}, "
                  f"updates {'auto' if f['auto_update'] else 'held'}, off: "
                  + (", ".join(k for k, v in f["features"].items() if not v) or "none"))
            note = ""
            if bool(f["auto_update"]) != bool(p["auto_update"]):
                from .fleet_ops import apply_hold
                note = apply_hold(cur, _pump(cur, pid), not f["auto_update"])
            flash(f"“{f['name']}” saved. The pump picks it up at its next check-in (within 6 hours, or at once "
                  "when its owner opens Settings → Licence → Check now)." + (f" {note}" if note else ""), "success")
            return redirect(url_for("fleet.pump", pid=pid))
        token = _sync_token(cur)
        kit = _ensure_kit(cur, p)
        from .fleet_ops import gmail_ideas, keys_of, pasted_names
        from ..secretbox import open_
        cur.execute("SELECT * FROM fleet_key_changes WHERE pump_id=%s ORDER BY id DESC LIMIT 30", (pid,))
        changes = cur.fetchall()
        cur.execute("SELECT * FROM fleet_unlocks WHERE pump_id=%s ORDER BY id DESC LIMIT 10", (pid,))
        unlocks = cur.fetchall()
    with db.tx() as cur:
        cur.execute("SELECT * FROM fleet_owners WHERE id=%s", (p["owner_id"],))
        owner_ = cur.fetchone()
        cur.execute("SELECT id, name, kind FROM fleet_owners ORDER BY name")
        all_owners = cur.fetchall()
        from .fleet_biz import _renewals
        renewals = _renewals(cur, [p["id"]])
    return render_template("fleet/edit.html", p=p, FEATURES=FEATURES, OFF=CLIENT_OFF_BY_DEFAULT, owner=owner_, **_bill_ctx(),
                           all_owners=all_owners, renewals=renewals,
                           kit=_kit(p, request.host_url.rstrip("/"), kit), token=token, repo=_repo(), today=date.today(),
                           keys=keys_of(p), names=pasted_names(), gmail_ideas=gmail_ideas(p["name"]),
                           gmail_pw=open_(p["gmail_pw_enc"], ""), owner_pw=open_(p["owner_pw_enc"], ""),
                           changes=changes, unlocks=unlocks, L=p["launch"] or {},
                           vercel_ready=bool(os.environ.get("VERCEL_TOKEN")), master_url=request.host_url.rstrip("/"))


@bp.route("/fleet/<int:pid>/kit.txt")
@login_required("owner")
def kit_txt(pid):
    _master_only()
    with db.tx() as cur:
        p = _pump(cur, pid)
        k = _kit(p, request.host_url.rstrip("/"), _ensure_kit(cur, p))
    out = [f"SETUP KIT — {p['name']}", "=" * 60, ""]
    for i, s_ in enumerate(k["steps"], 1):
        out += [f"STEP {i}. {s_['title']}"] + [f"   • {l}" for l in s_["lines"]] + [""]
    out += ["VERCEL ENVIRONMENT VARIABLES", "=" * 60]
    for g in k["groups"]:
        out += ["", f"## {g['title']}" + ("" if g["needed"] else "  (only if you switch it on)")]
        for it in g["items"]:
            out += [f"{it['name']} = {it['value'] or '<fill in>'}" + ("   (optional)" if it["need"] == "optional" else ""),
                    f"      {it['help']} — {it['where']}"]
    if k["robot"]:
        out += ["", "GITHUB ACTIONS SECRETS (pump repository → Settings → Secrets and variables → Actions)", "=" * 60]
        out += [f"{r['name']} = {r['value'] or '<fill in>'}   — {r['help']}" for r in k["robot"]]
    out += ["", ".env BLOCK (paste into Vercel → Environment Variables)", "=" * 60, k["env_text"]]
    name = re.sub(r"[^A-Za-z0-9 _.-]", "", p["name"]).strip() or "pump"
    return Response("\n".join(out) + "\n", mimetype="text/plain",
                    headers={"Content-Disposition": f'attachment; filename="Setup kit {name}.txt"'})


@bp.route("/fleet/<int:pid>/vercel.env")
@login_required("owner")
def kit_env(pid):
    _master_only()
    with db.tx() as cur:
        p = _pump(cur, pid)
        k = _kit(p, request.host_url.rstrip("/"), _ensure_kit(cur, p))
    name = re.sub(r"[^A-Za-z0-9_.-]", "", p["name"].replace(" ", "-")) or "pump"
    return Response(k["env_text"] + "\n", mimetype="text/plain",
                    headers={"Content-Disposition": f'attachment; filename="{name}.env"'})


@bp.route("/fleet/schema.sql")
@login_required("owner")
def schema_sql():
    """The database tables a pump needs — for Supabase → SQL Editor (they are also created automatically)."""
    _master_only()
    path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "schema.sql")
    with open(path, encoding="utf-8") as f:
        sql = f.read()
    return Response(sql, mimetype="text/plain",
                    headers={"Content-Disposition": 'attachment; filename="pump-database.sql"'})


@bp.route("/fleet/<int:pid>/renew", methods=["POST"])
@login_required("owner")
def renew(pid):
    _master_only()
    months = int(request.form.get("months") or 12)
    with db.tx() as cur:
        claim_form_token(cur)
        p = _pump(cur, pid)
        start = max(p["valid_until"] or date.today(), date.today())
        y, m = divmod(start.month - 1 + months, 12)
        import calendar
        new_until = date(start.year + y, m + 1, min(start.day, calendar.monthrange(start.year + y, m + 1)[1]))
        cur.execute("UPDATE fleet_pumps SET valid_until=%s, status='active' WHERE id=%s", (new_until, pid))
        audit(cur, "update", "fleet_pump", pid, f"Fleet: “{p['name']}” renewed {months} months → {new_until:%d %b %Y}")
    flash(f"Renewed until {new_until:%d %b %Y}.", "success")
    return redirect(url_for("fleet.pump", pid=pid))


@bp.route("/fleet/<int:pid>/delete", methods=["POST"])
@login_required("owner")
def delete(pid):
    _master_only()
    with db.tx() as cur:
        claim_form_token(cur)
        p = _pump(cur, pid)
        cur.execute("DELETE FROM fleet_pumps WHERE id=%s", (pid,))
        audit(cur, "delete", "fleet_pump", pid, f"Fleet: “{p['name']}” removed (licence {p['licence_key']} stops working)")
    flash(f"“{p['name']}” removed — its licence key no longer works.", "success")
    return redirect(url_for("fleet.index"))


@bp.route("/fleet/push", methods=["POST"])
@login_required("owner")
def push_now():
    """Start the GitHub workflow that copies the current code to every client repository now."""
    _master_only()
    import requests
    tok = os.environ.get("GITHUB_TOKEN")
    with db.tx() as cur:
        claim_form_token(cur)
    if not tok:
        raise UserError("GITHUB_TOKEN is not set in Vercel (the same token the Tally robot uses).")
    r = requests.post(f"https://api.github.com/repos/{_repo()}/actions/workflows/fleet-sync.yml/dispatches", timeout=15,
                      headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"},
                      json={"ref": os.environ.get("GITHUB_REF", "main")})
    if r.status_code >= 300:
        raise UserError(f"GitHub refused to start the update ({r.status_code}): {r.text[:160]}")
    flash("Update started. Pumps running from the FleetPump repository already update by themselves on every push "
          "(except held ones); this also copies the code to pumps that still have their own repository.", "success")
    return redirect(url_for("fleet.index"))


def _gen(kind):
    return {"secret": secrets.token_hex(32), "setup": f"{secrets.randbelow(900000) + 100000}",
            "cron": secrets.token_urlsafe(24), "verify": secrets.token_urlsafe(12), "tank": secrets.token_urlsafe(16)}[kind]


def _ensure_kit(cur, p):
    """Every generated secret of a pump, made once and kept (so the kit never changes under the owner)."""
    kit = dict(p["kit"] or {})
    kit.setdefault("secret", p["secret_key"] or _gen("secret"))
    kit.setdefault("setup", p["setup_code"] or _gen("setup"))
    for k in ("cron", "verify", "tank"):
        kit.setdefault(k, _gen(k))
    if kit != (p["kit"] or {}):
        cur.execute("UPDATE fleet_pumps SET kit=%s WHERE id=%s", (json.dumps(kit), p["id"]))
    return kit


def _kit(p, master, kit=None):
    """The full setup kit: every Vercel setting grouped and explained, Supabase steps, GitHub steps."""
    from ..fleet import ENV_GROUPS, ROBOT_SECRETS, FEATURES as F
    from .. import launch as _launch
    kit = kit or {}
    feats = p["features"] or {}
    on = lambda f: feats.get(f, True)
    site = p["last_url"] or "https://<the pump's Vercel address>"

    def value(src):
        if not src:
            return None
        if src == "master":
            return master
        if src == "site":
            return site
        if src == "robot:pump":
            return _launch.slug(p["name"])
        if src == "robot:key":
            return _launch.robot_key(_launch.slug(p["name"])) or None
        if src == "robot:repo":
            return (p.get("github_repo") or "") or _repo()
        if src.startswith("gen:"):
            return kit.get(src[4:])
        if src.startswith("pump:"):
            return p.get(src[5:]) or None
        return None
    groups = []
    for g in ENV_GROUPS:
        if p.get("existing") and g["key"] != "core":
            needed = False
        else:
            needed = not g["feature"] or any(on(f) for f in g["feature"])
        items = []
        for name, need, src, help_, where in g["items"]:
            if p.get("existing") and name not in ("LICENCE_KEY", "LICENCE_SERVER"):
                continue
            items.append({"name": name, "need": need, "value": value(src), "help": help_, "where": where})
        if items:
            groups.append({"key": g["key"], "title": g["title"], "needed": needed, "items": items,
                           "feature": ", ".join(F[f][0].split(" (")[0] for f in (g["feature"] or ()) if f in F)})
    robot = [{"name": n, "value": value(src), "help": h} for n, src, h in ROBOT_SECRETS]
    me = _repo().split("/")[0]
    if p.get("existing"):
        steps = [
            {"key": "repo", "title": "Repository", "lines": [
                "Write its GitHub repository on this page (e.g. binayakchoudhury08/sai-fuel-mart) and keep “Get every update” ticked.",
                f"If the repository belongs to someone else, they add {me} as collaborator (Write)."]},
            {"key": "vercel", "title": "Add 2 settings to its Vercel", "lines": [
                "Vercel → the pump's project → Settings → Environment Variables → add LICENCE_KEY and LICENCE_SERVER (below).",
                "Deployments → ⋯ → Redeploy. Same database, same logins, same data."]},
            {"key": "check", "title": "Check", "lines": [
                "Pump's site → Settings → Licence → Check now → Active.", "This page shows it as online."]},
        ]
    else:
        steps = [
            {"key": "github", "title": "GitHub — the pump's own account and repository", "lines": [
                f"github.com → Sign up with the pump's Gmail → username e.g. {_launch.slug(p['name'])}.",
                f"New repository → name {_launch.slug(p['name'], '-')}-pump → Private → do NOT add a README → Create.",
                "Settings → Collaborators → Add people → the FleetPump GitHub account → Write (FleetPump accepts it itself).",
                "Write it on this page under “Pump's GitHub repository” (e.g. "
                f"{_launch.slug(p['name'])}/{_launch.slug(p['name'], '-')}-pump) → Save.",
                "Launch → steps 1–2 check access and copy the whole system into it."]},
            {"key": "vercelacc", "title": "Vercel — the pump's own account", "lines": [
                "vercel.com → Sign up → Continue with GitHub (the pump's GitHub) → Hobby or Pro.",
                "Account Settings → Tokens → Create (no expiry) → paste it in this pump's Keys as VERCEL_TOKEN.",
                "Launch → step 3 makes the project in the pump's Vercel with every setting, linked to its repository."]},
            {"key": "supabase", "title": "Supabase — the pump's database", "lines": [
                "supabase.com → New project → name it after the pump, region South Asia (Mumbai).",
                "Database password: letters and numbers only (no @ # / ? : %). Keep it.",
                "Connect → Transaction pooler → copy the URI (port 6543) → put the password in → that is DATABASE_URL.",
                "Tables: nothing to do — they are created by themselves the first time the site opens. "
                "(If you want to create them first: SQL Editor → New query → paste “Database SQL” below → Run.)",
                "Photos: Storage → New bucket → name proof-files → Private → Save.",
                "Project Settings → API: copy the Project URL (SUPABASE_URL) and the service_role key (SUPABASE_SERVICE_KEY)."]},
            {"key": "vercel", "title": "Vercel — put it online", "lines": [
                f"vercel.com → Add New → Project → Import {_repo()} again, with a NEW project name (e.g. the pump's name).",
                "Application Preset: Other · Root Directory: ./ (do not import “agent” or “app” separately).",
                "Environment Variables → paste the .env block below (Vercel accepts a whole .env at once), "
                "then fill the empty ones (DATABASE_URL, SUPABASE_URL, SUPABASE_SERVICE_KEY, API keys) → Deploy.",
                "After the first deploy: copy the site address and write it on this page if it is not shown yet."]},
            {"key": "login", "title": "First login", "lines": [
                "Open the site → it asks for the SETUP_CODE → create the owner's login.",
                f"It shows “{p['name']}” by itself. Settings → Licence shows every setting as ✓ or missing.",
                "Settings → Station info: nozzles, tanks, fuel rates, parties — then the first Daily Closing."]},
        ]
        if on("whatsapp"):
            steps += [
                {"key": "wa1", "title": "WhatsApp 1 — Meta business and app (the pump's own)", "lines": [
                    f"business.facebook.com → Create account → business name “{p['name']}” (the pump owner's Facebook login).",
                    "developers.facebook.com → My Apps → Create app → use case “Connect with customers through WhatsApp” → "
                    "app name e.g. “" + (p['name'] or 'Pump') + " Assistant” → choose that business → Create.",
                    "Left menu → WhatsApp → API Setup. Meta gives a free test number, or “Add phone number” for the pump's own "
                    "number (a number NOT already used in the WhatsApp app; verify it by SMS)."]},
                {"key": "wa2", "title": "WhatsApp 2 — copy the IDs", "lines": [
                    "API Setup → “Phone number ID” → WA_PHONE_ID.",
                    "API Setup → “WhatsApp Business Account ID” → WA_WABA_ID (optional).",
                    "With the test number: under “To”, add and verify each owner's / manager's phone (max 5).",
                    "App settings → Basic → App secret → Show → WA_APP_SECRET."]},
                {"key": "wa3", "title": "WhatsApp 3 — permanent token", "lines": [
                    "business.facebook.com → Settings → Users → System users → Add → name “assistant”, role Admin.",
                    "Assign assets → Apps → the app → Full control; WhatsApp accounts → the account → Full control.",
                    "Generate new token → choose the app → Expires: Never → tick whatsapp_business_messaging and "
                    "whatsapp_business_management → Generate → copy → WA_TOKEN (shown only once)."]},
                {"key": "wa4", "title": "WhatsApp 4 — settings in the pump's Vercel", "lines": [
                    "Add WA_TOKEN, WA_PHONE_ID, WA_APP_SECRET, WA_VERIFY_TOKEN (generated below) and WA_OWNERS "
                    "(e.g. 919876543210:owner — number with 91, colon, the website login) → Deployments → Redeploy.",
                    "Every number in WA_OWNERS must also be a login on the pump's website (Settings → Users)."]},
                {"key": "wa5", "title": "WhatsApp 5 — connect the webhook to the pump's site", "lines": [
                    "developers.facebook.com → the app → WhatsApp → Configuration → Webhook → Edit.",
                    f"Callback URL: {site}/api/wa/webhook",
                    f"Verify token: {kit.get('verify') or 'WA_VERIFY_TOKEN'} → Verify and save.",
                    "Webhook fields → Manage → subscribe to “messages”."]},
                {"key": "wa6", "title": "WhatsApp 6 — test and go live", "lines": [
                    f"Open {site}/api/wa/webhook in a browser → it lists every WhatsApp setting as ✓ or ✗.",
                    "From an owner's phone send “hi” to the assistant number → the menu comes back.",
                    f"Go live: App settings → Basic → Privacy policy URL {site}/privacy, User data deletion URL "
                    f"{site}/data-deletion, category Business → Save → switch App mode to Live.",
                    "Replies within 24 hours of the owner's last message are free; reminders it starts by itself wait "
                    "until the owner writes next."]},
            ]
        if on("tally"):
            steps.append({"key": "tally", "title": "Tally robot (optional)", "lines": [
                "Tally Excel page → upload the pump's own Tally workbook.",
                *(["Paste the pump's TALLY_EMAIL and TALLY_PASSWORD in its keys. Nothing to add in GitHub: the one robot in "
                   f"{_repo()} serves it (FLEET_PUMP + TALLY_ROBOT_KEY below)."]
                  if (p.get("github_repo") or _repo()) == _repo() else
                  ["Pump's repository → Settings → Secrets and variables → Actions → add the 4 robot secrets below."]),
                "Vercel: GITHUB_TOKEN and GITHUB_REPO (below) → Redeploy."]})
    env_text = "\n".join(f"{it['name']}={it['value'] or ''}" for g in groups if g["needed"] for it in g["items"]
                         if it["need"] != "optional" or it["value"])
    return {"steps": steps, "groups": groups, "robot": robot if (not p.get("existing") and on("tally") and (p.get("github_repo") or _repo()) != _repo()) else [],
            "env_text": env_text}


# ------------------------------------------------------------------ public API
@api.route("/api/fleet/checkin", methods=["POST"])
def checkin():
    if not is_master():
        abort(404)
    payload = request.get_json(silent=True) or {}
    with db.tx() as cur:
        return jsonify(answer(cur, payload))


@api.route("/api/fleet/targets")
def targets():
    """For the fleet-sync GitHub workflow: which repositories get the code (auto-update, licence active)."""
    if not is_master():
        abort(404)
    with db.tx() as cur:
        token = os.environ.get("FLEET_SYNC_TOKEN", "").strip() or _get(cur, "fleet_sync_token")
        if not token or not secrets.compare_digest(request.headers.get("X-Fleet-Token", ""), token):
            abort(403)
        only = (request.args.get("repo") or "").strip()
        main = _repo()
        if only:
            cur.execute("SELECT * FROM fleet_pumps WHERE (github_repo=%s AND github_repo<>%s) OR vercel_project=%s",
                        (only, main, only))
        else:
            cur.execute("""SELECT * FROM fleet_pumps WHERE github_repo <> '' AND auto_update AND status='active'
                           ORDER BY id""")
        lines = []
        for r in cur.fetchall():
            shared = r["github_repo"] == main
            if shared and not ((r["launch"] or {}).get("mode") == "cli" and r["vercel_project"]):
                continue                     # linked to the main repository: Vercel already deployed this push
            line = "-" if shared else r["github_repo"]
            if (r["launch"] or {}).get("mode") == "cli" and r["vercel_project"]:
                # this pump's Vercel cannot see GitHub: the workflow deploys it with the Vercel CLI
                import base64
                from ..secretbox import open_
                from .. import launch as _l
                try:
                    tok, team = _l.vercel_auth(open_(r["keys_enc"], {}) or {})
                    org = team or (r["launch"] or {}).get("account", "")
                    line += f" {r['vercel_project']} {org} {base64.b64encode(tok.encode()).decode()}"
                except Exception:
                    pass
            lines.append(line)
    return Response("\n".join(lines) + ("\n" if lines else ""), mimetype="text/plain")


# ------------------------------------------------------------------ client: Settings → Licence
@bp.route("/licence")
@login_required("owner")
def licence():
    from .. import fleet
    with db.tx() as cur:
        s = _get(cur, "licence_state", {}) or {}
    return render_template("fleet/licence.html", s=s, master=is_master(), version=version(),
                           server=fleet.server(), reason=fleet.lock_reason() if not is_master() else None,
                           FEATURES=FEATURES, setup=fleet.env_status())


@bp.route("/licence/check", methods=["POST"])
@login_required("owner")
def licence_check():
    from .. import fleet
    with db.tx() as cur:
        claim_form_token(cur)
    s = fleet.check_in(force=True) or {}
    if s.get("error"):
        flash(f"Could not reach the licence server: {s['error']}", "error")
    else:
        flash(f"Licence checked: {s.get('status')}.", "success")
    return redirect(url_for("fleet.licence"))
