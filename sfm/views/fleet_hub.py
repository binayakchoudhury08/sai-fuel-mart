"""FleetPump console dashboard: health of every pump, what needs attention, revenue, rollout (which pumps run the
newest code), live pings, bulk actions and the activity feed."""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import requests
from flask import flash, jsonify, redirect, request, url_for

from .. import db
from ..fleet import _get, _put
from ..security import audit, claim_form_token, login_required
from ..util import UserError
from .fleet import _master_only, _pump, _repo, bp

ONLINE_H, IDLE_H = 7, 48          # a pump checks in every 6 h


def health(p, now=None):
    now = now or datetime.now(timezone.utc)
    if not p["last_seen"]:
        return "new" if not p["last_url"] else "never"
    h = (now - p["last_seen"]).total_seconds() / 3600
    return "online" if h <= ONLINE_H else "idle" if h <= IDLE_H else "offline"


def latest_sha(cur):
    """Newest commit on main of the FleetPump repository (asked GitHub at most every 10 minutes)."""
    c = _get(cur, "fleet_latest_sha", {}) or {}
    if time.time() - float(c.get("at") or 0) < 600:
        return c.get("sha", ""), c.get("msg", ""), c.get("when", "")
    sha = msg = when = ""
    tok = os.environ.get("GITHUB_TOKEN")
    try:
        r = requests.get(f"https://api.github.com/repos/{_repo()}/commits/main", timeout=4,
                         headers={"Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {tok}"} if tok else {})})
        if r.ok:
            j = r.json()
            sha = j.get("sha", "")[:7]
            msg = (j.get("commit", {}).get("message") or "").split("\n")[0][:120]
            when = (j.get("commit", {}).get("committer") or {}).get("date", "")
    except Exception:
        pass
    _put(cur, "fleet_latest_sha", {"at": time.time(), "sha": sha or c.get("sha", ""), "msg": msg or c.get("msg", ""),
                                   "when": when or c.get("when", "")})
    return sha or c.get("sha", ""), msg or c.get("msg", ""), when or c.get("when", "")


def _sha_of(version):
    return (version or "").split("·")[-1].strip() if "·" in (version or "") else ""


def overview(cur, pumps):
    today = date.today()
    now = datetime.now(timezone.utc)
    sha, msg, when = latest_sha(cur)
    rows, attention = [], []
    mrr = 0.0
    from ..fleet_billing import pricing as _pricing
    _pr = _pricing(cur)
    for p in pumps:
        hl = health(p, now)
        left = (p["valid_until"] - today).days if p["valid_until"] else None
        mine = _sha_of(p["last_version"])
        upd = ("held" if not p["auto_update"] else "latest" if sha and mine == sha
               else "behind" if sha and mine else "unknown")
        st = p["last_stats"] or {}
        ping = p.get("last_ping") or {}
        r = {"id": p["id"], "health": hl, "left": left, "update": upd, "sha": mine, "stats": st, "ping": ping,
             "launched": bool(p["last_url"]), "expiry_pct": None}
        if left is not None:
            r["expiry_pct"] = max(0, min(100, round(left / 365 * 100)))
        rows.append(r)
        if p["status"] == "active" and not p.get("bill_free"):
            from ..fleet_billing import row as _brow
            mrr += _brow(_pr, dict(p), today)["monthly"]
        name = p["name"]
        if p["status"] != "active":
            attention.append((p["id"], "stop", f"{name} is suspended", "Open"))
        elif p.get("bill_free"):
            pass                                  # free pump (e.g. our own): never chase it for money
        elif left is not None and left < 0:
            attention.append((p["id"], "stop", f"{name}: licence ended {-left} days ago", "Renew"))
        elif left is not None and left <= 30:
            attention.append((p["id"], "warn", f"{name}: licence ends in {left} days", "Renew"))
        if p["status"] == "active" and hl == "offline":
            attention.append((p["id"], "warn", f"{name} has not checked in for {int((now - p['last_seen']).total_seconds() // 86400)} days", "Ping"))
        if not p["last_url"] and not p["existing"]:
            attention.append((p["id"], "info", f"{name} is not launched yet", "Launch"))
        if st.get("last_day"):
            try:
                gap = (today - date.fromisoformat(st["last_day"])).days
                if gap >= 3 and p["status"] == "active":
                    attention.append((p["id"], "info", f"{name}: no Daily Closing for {gap} days", "Open"))
            except ValueError:
                pass
    by = {r["id"]: r for r in rows}
    cur.execute("""SELECT at, username, action, entity_id, summary FROM audit_log
                   WHERE entity = 'fleet_pump' ORDER BY id DESC LIMIT 8""")
    feed = cur.fetchall()
    renewals = sorted(((p, by[p["id"]]["left"]) for p in pumps
                       if by[p["id"]]["left"] is not None and 0 <= by[p["id"]]["left"] <= 60 and not p.get("bill_free")), key=lambda x: x[1])
    counts = {k: sum(1 for r in rows if r["health"] == k) for k in ("online", "idle", "offline", "never", "new")}
    return {"rows": by, "attention": attention, "mrr": mrr, "arr": mrr * 12, "sha": sha, "sha_msg": msg,
            "sha_when": when, "feed": feed, "renewals": renewals, "counts": counts,
            "latest": sum(1 for r in rows if r["update"] == "latest"),
            "behind": sum(1 for r in rows if r["update"] == "behind"),
            "litres_7d": sum(float((r["stats"] or {}).get("litres_7d") or 0) for r in rows),
            "sales_7d": sum(float((r["stats"] or {}).get("sales_7d") or 0) for r in rows)}


# ------------------------------------------------------------------ live ping
def _ping_url(url):
    t0 = time.time()
    try:
        r = requests.get(url.rstrip("/") + "/healthz", timeout=6)
        ms = int((time.time() - t0) * 1000)
        j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        return {"ok": r.status_code == 200 and bool(j.get("ok")), "ms": ms, "code": r.status_code,
                "version": j.get("version", ""), "error": (j.get("error") or "")[:160], "at": time.time()}
    except Exception as e:
        return {"ok": False, "ms": int((time.time() - t0) * 1000), "code": 0, "error": str(e)[:120], "at": time.time()}


@bp.route("/fleet/ping", methods=["POST"])
@login_required("owner")
def ping():
    """Ask every pump's /healthz now (in parallel) → online, response time, database OK."""
    _master_only()
    ids = [int(x) for x in (request.get_json(silent=True) or {}).get("ids", []) if str(x).isdigit()]
    with db.tx() as cur:
        cur.execute("SELECT id, last_url FROM fleet_pumps WHERE last_url <> ''" + (" AND id = ANY(%s)" if ids else ""),
                    (ids,) if ids else None)
        targets = cur.fetchall()
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = dict(zip([t["id"] for t in targets], ex.map(lambda t: _ping_url(t["last_url"]), targets)))
    with db.tx() as cur:
        for pid, r in res.items():
            cur.execute("UPDATE fleet_pumps SET last_ping=%s WHERE id=%s", (json.dumps(r), pid))
    return jsonify(ok=True, results={str(k): v for k, v in res.items()})


# ------------------------------------------------------------------ bulk actions
BULK = {"extend": "Extend licence by 1 year", "suspend": "Suspend", "activate": "Activate",
        "hold": "Hold updates", "resume": "Get every update"}


@bp.route("/fleet/bulk", methods=["POST"])
@login_required("owner")
def bulk():
    _master_only()
    action = request.form.get("action", "")
    ids = [int(x) for x in request.form.getlist("ids") if x.isdigit()]
    if action not in BULK or not ids:
        raise UserError("Tick at least one pump and choose what to do.")
    notes = []
    with db.tx() as cur:
        claim_form_token(cur)
        from .fleet_ops import apply_hold
        for pid in ids:
            p = _pump(cur, pid)
            if action == "extend":
                base = max(p["valid_until"] or date.today(), date.today())
                try:
                    new = base.replace(year=base.year + 1)
                except ValueError:
                    new = base + timedelta(days=365)
                cur.execute("UPDATE fleet_pumps SET valid_until=%s, status='active' WHERE id=%s", (new, pid))
            elif action in ("suspend", "activate"):
                cur.execute("UPDATE fleet_pumps SET status=%s WHERE id=%s",
                            ("suspended" if action == "suspend" else "active", pid))
            else:
                hold = action == "hold"
                cur.execute("UPDATE fleet_pumps SET auto_update=%s WHERE id=%s", (not hold, pid))
                n = apply_hold(cur, p, hold) if bool(p["auto_update"]) == hold else ""
                if n:
                    notes.append(f"{p['name']}: {n}")
            audit(cur, "update", "fleet_pump", pid, f"Fleet: “{p['name']}” — {BULK[action].lower()} (bulk)")
    flash(f"{BULK[action]}: done for {len(ids)} pump(s). " + " ".join(notes), "success")
    return redirect(url_for("fleet.index"))
