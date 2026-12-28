"""Fleet: one codebase, many petrol pumps.

MASTER  = the site with no LICENCE_KEY (Sai Fuel Mart). It keeps the list of client pumps (pump.fleet_pumps),
          their licence, their name/branding and which features each one has, and tells GitHub which client
          repositories get every code update.
CLIENT  = a pump's own deployment (its own Vercel + Supabase) with LICENCE_KEY + LICENCE_SERVER set. It checks in with
          the master every few hours: gets its status (active / suspended / expiry), its pump name and features.
          If the master can't be reached it keeps working on the last answer for a grace period.
"""
import json
import os
import secrets
import time
from datetime import date, timedelta

GRACE_DAYS = 10            # client keeps working this long without reaching the master
EXPIRY_GRACE = 3           # days after "valid until" before the pump locks
CHECK_EVERY = 6 * 3600     # seconds between check-ins

# feature key → (label, endpoint prefixes it guards). Everything not listed is always on.
FEATURES = {
    "tally": ("Tally Excel, XML and the Tally robot", ("tally.",)),
    "bill_messages": ("Bill Messages (photo → totals message)", ("messages.",)),
    "ai_scan": ("AI page reading (credit slip pages, Daily Closing photo)",
                ("transport.scan", "day.closing_scan")),
    "whatsapp": ("WhatsApp assistant", ("api_wa.",)),
    "insights": ("Business Insights", ("reports.insights",)),
    "digital": ("Digital Collection report", ("reports.digital",)),
    "salary": ("Salary sheet", ("staff.salary",)),
    "proofs": ("Photo proofs (dip / nozzle)", ("proofs.",)),
    "purchases": ("Purchase bill book & vendors", ("purchases.",)),
    "warehouse": ("Warehouse (store items)", ("store.",)),
    "bowser": ("Bowser", ("bowser.",)),
    "tanker_sales": ("Tanker sales & e-way bills", ("tanker.",)),
    "bank": ("Bank statements & POS settlement", ("bank.",)),
    "hand_loans": ("Hand loans", ("loans.",)),
    "loyalty": ("Loyalty programme", ("loyalty.",)),
    "notify": ("SMS & e-mail", ("notify.",)),
}
# a new client pump starts with these switched off (they need extra setup: own Tally workbook, own keys …)
CLIENT_OFF_BY_DEFAULT = ("tally", "whatsapp")

PROFILE_KEYS = ("station_name", "brand_tagline", "station_place", "station_address", "station_phone", "station_gstin")


def is_master():
    return not os.environ.get("LICENCE_KEY")


def is_console():
    """FleetPump console: the site that only manages pumps (FLEET_CONSOLE=1) — no pump of its own."""
    return (os.environ.get("FLEET_CONSOLE") or "").strip().lower() in ("1", "true", "yes", "on")


CONSOLE_OK = ("fleet.", "api_fleet.", "auth.", "static", "service_worker", "health", "manifest", "main.cron_daily")


def server():
    return (os.environ.get("LICENCE_SERVER") or "").rstrip("/")


def version():
    from . import VERSION
    sha = (os.environ.get("VERCEL_GIT_COMMIT_SHA") or "")[:7]
    return f"{VERSION}{' · ' + sha if sha else ''}"


def new_key():
    return "PMP-" + "-".join(secrets.token_hex(3).upper() for _ in range(4))


# ------------------------------------------------------------------ settings helpers
def _get(cur, key, default=None):
    cur.execute("SELECT value FROM settings WHERE key=%s", (key,))
    r = cur.fetchone()
    if not r:
        return default
    try:
        return json.loads(r["value"])
    except Exception:
        return r["value"]


def _put(cur, key, value):
    cur.execute("""INSERT INTO settings (key, value) VALUES (%s,%s)
                   ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value""",
                (key, value if isinstance(value, str) else json.dumps(value)))


# ------------------------------------------------------------------ features
_memo = {"t": 0.0, "f": None, "s": None}


def _load(force=False):
    """Features + licence state, cached for 60 s per process."""
    if not force and _memo["f"] is not None and time.time() - _memo["t"] < 60:
        return _memo["f"], _memo["s"]
    from . import db
    with db.tx() as cur:
        if is_master():
            f = _get(cur, "fleet_self_features", {}) or {}
            s = None
        else:
            s = _get(cur, "licence_state", {}) or {}
            f = s.get("features") or {}
    _memo.update(t=time.time(), f=f, s=s)
    return f, s


def feature_on(name):
    """True unless this pump has the feature switched off (unknown names are always on)."""
    if name not in FEATURES and not name.startswith("x_"):
        return True
    try:
        f, _ = _load()
    except Exception:
        return True
    return bool(f.get(name, True))


def feature_for_endpoint(endpoint):
    for k, (_, prefixes) in FEATURES.items():
        if endpoint and endpoint.startswith(prefixes):
            return k
    return None


# ------------------------------------------------------------------ client: check in with the master
def check_in(force=False):
    """Client only. Asks the master for this pump's licence, profile and features (at most every 6 h)."""
    if is_master() or not server():
        return None
    if not force and time.time() - _memo.get("tried", 0.0) < 300:      # this process asked a moment ago
        return None
    _memo["tried"] = time.time()
    import requests
    from . import db
    with db.tx() as cur:
        s = _get(cur, "licence_state", {}) or {}
        if not force and time.time() - float(s.get("checked_at") or 0) < CHECK_EVERY:
            return s
        s["checked_at"] = time.time()                    # even a failed try waits for the next round
        _put(cur, "licence_state", s)
        stats = {}
        cur.execute("SAVEPOINT fleet_stats")
        try:
            cur.execute("SELECT COUNT(*) AS n FROM users WHERE active")
            stats["users"] = cur.fetchone()["n"]
            cur.execute("SELECT MAX(business_date) AS d FROM days")
            d = cur.fetchone()["d"]
            stats["last_day"] = d.isoformat() if d else None
            cur.execute("""SELECT COALESCE(SUM(closing - opening - testing), 0) AS l,
                                  COALESCE(SUM((closing - opening - testing) * rate), 0) AS r
                           FROM nozzle_readings WHERE business_date > CURRENT_DATE - 7""")
            x = cur.fetchone()
            stats["litres_7d"], stats["sales_7d"] = round(float(x["l"]), 1), round(float(x["r"]))
            cur.execute("SELECT COUNT(*) AS n FROM days WHERE business_date > CURRENT_DATE - 30 AND status <> 'open'")
            stats["closed_30d"] = cur.fetchone()["n"]
        except Exception:
            cur.execute("ROLLBACK TO SAVEPOINT fleet_stats")
    try:
        from flask import has_request_context, request
        url = request.host_url.rstrip("/") if has_request_context() else ""
    except Exception:
        url = ""
    try:
        r = requests.post(server() + "/api/fleet/checkin", timeout=5,
                          json={"key": os.environ.get("LICENCE_KEY"), "version": version(), "url": url, "stats": stats})
        ans = r.json() if r.ok else {"error": f"HTTP {r.status_code}"}
    except Exception as e:
        ans = {"error": str(e)[:120]}
    with db.tx() as cur:
        s = _get(cur, "licence_state", {}) or {}
        s["checked_at"] = time.time()
        if ans.get("status"):
            s.update(status=ans["status"], valid_until=ans.get("valid_until"), features=ans.get("features") or {},
                     message=ans.get("message") or "", ok_at=time.time(), profile=ans.get("profile") or {}, error="")
            for k, v in (ans.get("profile") or {}).items():   # the pump's own name, place, address … from the master
                if k in PROFILE_KEYS and v:
                    _put(cur, k, v)
            bo = ans.get("bootstrap_owner")
            if bo:                                           # first start: the owner's login made by FleetPump
                cur.execute("SELECT COUNT(*) AS n FROM users")
                if cur.fetchone()["n"] == 0 and bo.get("username") and str(bo.get("password_hash", "")).startswith("pbkdf2:"):
                    cur.execute("INSERT INTO users (username, full_name, password_hash, role) VALUES (%s,%s,%s,'owner')",
                                (bo["username"], (bo.get("full_name") or "")[:100], bo["password_hash"]))
        else:
            s["error"] = ans.get("error") or "no answer"
        _put(cur, "licence_state", s)
    _memo["f"] = None
    return s


def lock_reason():
    """Client only: why this pump is locked, or None."""
    if is_master():
        return None
    _, s = _load()
    s = s or {}
    if not s.get("ok_at"):
        return ("This pump has not been activated yet. Check LICENCE_KEY and LICENCE_SERVER in Vercel, "
                "and that the internet is working.") if s.get("error") else None
    if s.get("status") == "suspended":
        return s.get("message") or "This pump's software licence is suspended. Please contact your provider."
    if s.get("status") not in ("active", None):
        return "This pump's software licence is not active. Please contact your provider."
    until = s.get("valid_until")
    if until and date.fromisoformat(until) + timedelta(days=EXPIRY_GRACE) < date.today():
        return f"This pump's software licence ended on {date.fromisoformat(until):%d %b %Y}. Please renew with your provider."
    if time.time() - float(s.get("ok_at") or 0) > GRACE_DAYS * 86400:
        return (f"The software could not confirm its licence for {GRACE_DAYS} days. "
                "Check the internet connection, or contact your provider.")
    return None


def banner():
    """Client only: a gentle warning shown on every page before trouble starts."""
    if is_master():
        return None
    _, s = _load()
    s = s or {}
    until = s.get("valid_until")
    if until:
        left = (date.fromisoformat(until) - date.today()).days
        if left < 0:
            return f"Licence ended on {date.fromisoformat(until):%d %b %Y} — the software stops in {EXPIRY_GRACE + left} day(s). Please renew."
        if left <= 7:
            return f"Licence ends on {date.fromisoformat(until):%d %b %Y} ({left} day{'s' if left != 1 else ''} left). Please renew."
    if s.get("ok_at") and time.time() - float(s["ok_at"]) > 3 * 86400:
        return "The software could not reach the licence server for a few days — check the internet connection."
    return None


# ------------------------------------------------------------------ master: answer a check-in
def answer(cur, payload):
    key = (payload.get("key") or "").strip()
    cur.execute("SELECT * FROM fleet_pumps WHERE licence_key=%s", (key,))
    p = cur.fetchone()
    if not p:
        return {"status": "unknown", "message": "This licence key is not known."}
    cur.execute("""UPDATE fleet_pumps SET last_seen=NOW(), last_version=%s, last_url=COALESCE(NULLIF(%s,''), last_url),
                   last_stats=%s WHERE id=%s""",
                (str(payload.get("version") or "")[:40], str(payload.get("url") or "")[:200],
                 json.dumps(payload.get("stats") or {}), p["id"]))
    profile = {"station_name": p["name"], "brand_tagline": p["tagline"], "station_place": p["place"],
               "station_address": p["address"], "station_phone": p["phone"], "station_gstin": p["gstin"]}
    # a free pump (e.g. our own Sai Fuel Mart) never expires and never sees a renewal warning
    out = {"status": p["status"], "valid_until": p["valid_until"].isoformat() if (p["valid_until"] and not p.get("bill_free")) else None,
           "features": p["features"] or {}, "profile": {k: v for k, v in profile.items() if v},
           "message": p["message"] or ""}
    if (payload.get("stats") or {}).get("users") == 0 and p.get("owner_username") and p.get("owner_pw_hash"):
        # a brand-new pump with no logins yet: its owner gets the same login as on FleetPump
        out["bootstrap_owner"] = {"username": p["owner_username"], "password_hash": p["owner_pw_hash"],
                                  "full_name": p["owner_name"] or p["name"]}
    return out


# ------------------------------------------------------------------ every setting a pump's Vercel can have
# (name, needed, help, where to get it). needed: "yes" = the site does not start without it,
# "feature" = needed for that group's feature, "optional" = extra.
# value: "gen:<kind>" → generated for this pump, "pump:<field>" → from its Fleet record, "master" → this console's
# address, None → the pump owner fills it in.
ENV_GROUPS = [
    {"key": "core", "title": "Must have — database, login, licence", "feature": None, "items": [
        ("DATABASE_URL", "yes", None, "The pump's own database.",
         "Supabase → Connect → Transaction pooler → URI (port 6543). Put the database password in place of [YOUR-PASSWORD]."),
        ("SECRET_KEY", "yes", "gen:secret", "Keeps logins safe. Never share.", "Generated for this pump."),
        ("SETUP_CODE", "yes", "gen:setup", "Asked once, to create the owner's first login.", "Generated for this pump."),
        ("LICENCE_KEY", "yes", "pump:licence_key", "This pump's licence.", "From FleetPump."),
        ("LICENCE_SERVER", "yes", "master", "Where the pump checks its licence (FleetPump).", "This console's address."),
        ("CRON_SECRET", "yes", "gen:cron", "Morning summary, reminders and background work (Vercel Cron sends it).",
         "Generated for this pump."),
    ]},
    {"key": "photos", "title": "Photos & files — bill photos, proofs, Tally workbook copies", "feature": None, "items": [
        ("SUPABASE_URL", "feature", None, "The pump's Supabase project address.",
         "Supabase → Project Settings → API → Project URL (https://xxxx.supabase.co)."),
        ("SUPABASE_SERVICE_KEY", "feature", None, "Lets the site store photos. Never share.",
         "Supabase → Project Settings → API keys → service_role (secret)."),
        ("SUPABASE_BUCKET", "optional", None, "Storage bucket name (default proof-files).",
         "Supabase → Storage → New bucket → proof-files, Private. Leave this out if you used that name."),
    ]},
    {"key": "ai", "title": "AI reading — credit slip pages, Daily Closing photo, Bill Messages", "feature": ("ai_scan", "bill_messages"),
     "items": [
        ("ANTHROPIC_API_KEY", "feature", None, "Claude — the main reader.", "console.anthropic.com → API keys → Create key."),
        ("GEMINI_API_KEY", "feature", None, "Gemini — the second reader and voice notes.", "aistudio.google.com → Get API key."),
        ("GEMINI_API_KEY_MESSAGE", "optional", None, "A second Gemini key only for Bill Messages (more daily limit).", "aistudio.google.com."),
        ("CLAUDE_MODEL", "optional", None, "Use a different Claude model first (normally leave out).", "e.g. claude-sonnet-5-5"),
    ]},
    {"key": "whatsapp", "title": "WhatsApp assistant (Meta WhatsApp Cloud API)", "feature": ("whatsapp",), "items": [
        ("WA_TOKEN", "feature", None, "Permanent access token.",
         "Meta Business → System users → Generate token (whatsapp_business_messaging, whatsapp_business_management)."),
        ("WA_PHONE_ID", "feature", None, "The WhatsApp number's Phone number ID.", "Meta developers → WhatsApp → API Setup."),
        ("WA_APP_SECRET", "feature", None, "Checks that messages really come from Meta.", "Meta developers → App settings → Basic → App secret."),
        ("WA_VERIFY_TOKEN", "feature", "gen:verify", "Webhook check word.",
         "Generated. In Meta → WhatsApp → Configuration: Callback URL = <pump site>/api/wa/webhook, Verify token = this."),
        ("WA_OWNERS", "feature", "pump:wa_owners", "Who may use the assistant: number with 91, colon, website login.",
         "e.g. 919876543210:owner,919812345678:manager"),
        ("WA_WABA_ID", "optional", None, "WhatsApp Business Account ID (for message templates).", "Meta → WhatsApp → API Setup."),
    ]},
    {"key": "notify", "title": "SMS & e-mail (receipts, statements, morning alerts)", "feature": ("notify",), "items": [
        ("SMTP_HOST", "optional", None, "E-mail server.", "Gmail: smtp.gmail.com"),
        ("SMTP_PORT", "optional", None, "E-mail port (587 normally, 465 for SSL).", "587"),
        ("SMTP_USER", "optional", None, "E-mail login.", "The pump's Gmail address."),
        ("SMTP_PASSWORD", "optional", None, "E-mail password. Never share.", "Gmail → Google account → Security → App passwords."),
        ("SMTP_FROM", "optional", None, "Sender shown on e-mails.", "e.g. Sai Fuel Mart <pump@gmail.com>"),
        ("SMS_PROVIDER", "optional", None, "fast2sms, or url for any other SMS provider.", "fast2sms"),
        ("SMS_API_KEY", "optional", None, "SMS provider key. Never share.", "Fast2SMS → Dev API → API key."),
        ("SMS_URL", "optional", None, "Only with SMS_PROVIDER=url: the provider's send link with {to}, {text}, {key}.",
         "From the SMS provider."),
    ]},
    {"key": "tank", "title": "Tank gauge sync (ATG bookmarklet)", "feature": None, "items": [
        ("TANK_SYNC_SECRET", "optional", "gen:tank", "Lets the tank gauge page send readings.", "Generated for this pump."),
    ]},
    {"key": "tally", "title": "Tally robot (Tally Cloud via GitHub Actions)", "feature": ("tally",), "items": [
        ("GITHUB_TOKEN", "feature", None, "Starts the Tally robot. Pump with its own GitHub: a token from THAT account.",
         "Pump's GitHub → Settings → Developer settings → Tokens (classic), scopes repo + workflow, no expiry."),
        ("GITHUB_REPO", "feature", "robot:repo", "The FleetPump repository the robot lives in (shared by every pump).", "owner/repo"),
        ("FLEET_PUMP", "feature", "robot:pump", "This pump's short name for the shared robot.", "Made from the pump name."),
        ("TALLY_ROBOT_KEY", "feature", "robot:key", "This pump's own robot key (worked out from FLEET_SYNC_TOKEN).", "Generated."),
        ("TALLY_EMAIL", "feature", None, "Tally Cloud login email of this pump.", "The pump's Tally Cloud account."),
        ("TALLY_PASSWORD", "feature", None, "Tally Cloud login password of this pump.", "The pump's Tally Cloud account."),
    ]},
]
# GitHub Actions secrets the Tally robot needs in the PUMP's repository (not Vercel)
ROBOT_SECRETS = [
    ("SFM_SITE", "site", "The pump's website address."),
    ("SFM_SECRET", "gen:cron", "Same value as CRON_SECRET."),
    ("TALLY_EMAIL", None, "Tally Cloud login email."),
    ("TALLY_PASSWORD", None, "Tally Cloud login password."),
]


def env_status():
    """For a pump's own Settings → Licence page: which settings are present (never their values)."""
    out = []
    for g in ENV_GROUPS:
        rows = [(n, need, help_, bool((os.environ.get(n) or "").strip())) for n, need, _, help_, _ in g["items"]]
        if g["key"] == "photos" and os.environ.get("SUPABASE_BUCKET") is None:
            rows = [r if r[0] != "SUPABASE_BUCKET" else (r[0], r[1], r[2], None) for r in rows]
        on = all(f is None or feature_on(f) for f in ([None] if not g["feature"] else g["feature"][:1]))
        out.append({"title": g["title"], "rows": rows, "feature_on": on})
    return out
