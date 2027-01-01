"""Tally Cloud through the GitHub Actions agent (owner, WhatsApp).
tally import 1/11 to 3/11 → website starts the agent on GitHub → asks for the secure PIN → agent logs in, uploads the
XML to D:\\My_Applications\\SFM_TALLY_IMPORT\\<MON YYYY>, opens TallyPrime, asks which company, imports, sends a
screenshot after every step. tally ledger svt this month → ledger PDF.
The PIN is never stored: it waits in the database only until the agent reads it (then deleted; expires in 10 min)."""
import json
import hashlib
import calendar
import os
import re
from datetime import date

import requests

from .util import UserError, today


def _wa():
    from . import wa
    return wa


def start_github(job_id):
    """workflow_dispatch on the owner's repository (GITHUB_TOKEN with Actions: write, GITHUB_REPO = owner/name)."""
    tok, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPO")
    if not tok or not repo:
        raise UserError("GitHub is not connected yet: add GITHUB_TOKEN and GITHUB_REPO in Vercel (see TALLY_AGENT_GUIDE.md).")
    inputs = {"job_id": str(job_id)}
    pump = (os.environ.get("FLEET_PUMP") or "").strip()
    if pump and os.environ.get("TALLY_ROBOT_KEY"):
        # FleetPump: the one shared robot serves every pump — tell it which pump and where it lives
        site = (os.environ.get("SITE_URL") or "").strip().rstrip("/")
        if not site:
            from flask import has_request_context, request
            site = request.host_url.rstrip("/") if has_request_context() else ""
        if site.startswith("http://"):
            site = "https://" + site[7:]
        inputs.update(site=site, pump=pump)
    r = requests.post(f"https://api.github.com/repos/{repo}/actions/workflows/tally-agent.yml/dispatches", timeout=15,
                      headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"},
                      json={"ref": os.environ.get("GITHUB_REF", "main"), "inputs": inputs})
    if r.status_code in (401, 403):
        raise UserError("GitHub did not accept the token (it was deleted or has expired), so the Tally robot "
                        "could not start.\nFix: GitHub → Settings → Developer settings → Tokens (classic) → Generate new "
                        "token → scopes *repo* + *workflow*, no expiry → copy it → Vercel → this site → Settings → "
                        "Environment Variables → GITHUB_TOKEN = the new token → Deployments → Redeploy. Then send the "
                        "command again.")
    if r.status_code == 404:
        raise UserError(f"GitHub cannot find the Tally robot in “{repo}”. Check GITHUB_REPO in Vercel "
                        "(owner/repo) and that the token can see that repository.")
    if r.status_code >= 300:
        raise UserError(f"GitHub did not start the job ({r.status_code}): {r.text[:160]}")


PERIOD_RX = r"((?:till|until)\s+.+|this month|last month|month|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*(?:\s+\d{4})?|\d{1,2}[./-]\d{1,2}.*)$"


def _ledgers(cur):
    """Every ledger name Tally has (LEDGER MASTER of the current workbook)."""
    try:
        from .tally_book import Adder
        from .tally_site import current, masters
        data, _ = current(cur)
        return masters(Adder(data))[0] if data else []
    except Exception:
        return []


def resolve_ledger(cur, said, led=None):
    """A name as the owner types it (“vns”, “vns logistic”, “SVT”, a website party name) → the Tally ledger.
    Returns (ledger or None, candidates). Works for every transporter, not only a fixed few."""
    from .tally_site import name_map, norm
    said = (said or "").strip()
    k = norm(said)
    if not k:
        return None, []
    led = _ledgers(cur) if led is None else led
    parties = name_map(cur).get("party", {})
    for site, tally in parties.items():                    # a website party already linked to its Tally ledger
        if norm(site) == k:
            return tally, [tally]
    if any(norm(x) == k for x in led):
        return next(x for x in led if norm(x) == k), []
    words = re.findall(r"[a-z0-9]+", said.lower())

    def hits_in(names):
        a = [x for x in names if norm(x).startswith(k)]
        if a:
            return a
        a = [x for x in names if all(any(w2.startswith(w) for w2 in re.findall(r"[a-z0-9]+", x.lower())) for w in words)]
        return a or [x for x in names if k in norm(x)]
    hits = hits_in(led)
    if not hits:                                           # a website party name → its linked Tally ledger
        for site in hits_in(list(parties)):
            hits.append(parties[site])
    if not hits:                                           # website credit party not linked yet: best Tally guess
        cur.execute("SELECT name FROM parties")
        from .tally_site import suggest
        for r in cur.fetchall():
            if norm(r["name"]).startswith(k) or all(w in r["name"].lower() for w in words):
                g = parties.get(r["name"]) or suggest(r["name"], led)
                if g:
                    hits.append(g)
    hits = list(dict.fromkeys(hits))
    return (hits[0] if len(hits) == 1 else None), hits


def _split_names(names, cur=None):
    """“svt osl” → two ledgers; “vns logistic” → ONE ledger (it is one name in Tally)."""
    parts = [p.strip() for p in re.split(r"\s*(?:,|&|\band\b|\+)\s*", names) if p.strip()]
    if len(parts) == 1 and " " in parts[0]:
        if cur is not None:
            led = _ledgers(cur)
            one, hits = resolve_ledger(cur, parts[0], led)
            if one or hits:
                return parts                               # the whole phrase is a ledger name
            words = parts[0].split()
            if all(resolve_ledger(cur, w, led)[1] for w in words):
                return words
            return parts
        parts = parts[0].split()
    return parts


def handle(cur, phone, low, text):
    """One statement for several Tally jobs, one login and one PIN (owner, 07 Nov):
    "tally import 4/11 to 5/11 and ledger svt osl november 2026" → the import starts the robot; each ledger is queued
    behind it in the same Tally session. "tally ledger svt osl november" → several ledger PDFs in one session."""
    low = re.sub(r"[\s.!?,;:]+$", "", low)
    try:
        recover_orphans(cur)
    except Exception:
        pass
    m = re.match(r"^tally\s+import\s+(.+?)\s+(?:and|\+|,|with|&)\s+(?:the\s+)?ledgers?\s+(?:of\s+)?(.+?)\s+" + PERIOD_RX, low)
    ml = None if m else re.match(r"^tally\s+ledgers?\s+(.+?)\s+" + PERIOD_RX, low)
    names = _split_names((m or ml).group(2) if m else ml.group(1), cur) if (m or ml) else []
    if m or (ml and len(names) > 1):
        period = (m or ml).group(3) if m else ml.group(2)
        replies = []
        if m:
            replies.append(_handle_one(cur, phone, f"tally import {m.group(1)}", text))
        for nm in names:
            replies.append(_handle_one(cur, phone, f"tally ledger {nm} {period}", text))
        return "\n\n".join(r for r in replies if r)
    return _handle_one(cur, phone, low, text)


def _handle_one(cur, phone, low, text):
    """WhatsApp: start a job, or answer the job that is waiting (PIN / company)."""
    from .wa import _when
    if low.strip() == "tally status":
        cur.execute("SELECT id, state, waiting, params, log FROM tally_jobs WHERE phone=%s ORDER BY id DESC LIMIT 1", (phone,))
        latest = cur.fetchone()
        if not latest:
            return "No Tally job found."
        lines = [f"Tally job #{latest['id']}: {latest['state']}"]
        if latest['params'].get('name'):
            lines.append(latest['params']['name'])
        if latest.get('log'):
            lines.append(latest['log'][-1].get('message', ''))
        if latest.get('waiting'):
            lines.append("Waiting for: " + latest['waiting'])
        if latest['state'] in ('submitting', 'review_required'):
            lines.append("Check Day Book before retrying; the import may have been partial.")
        return "\n".join(lines)
    if low in ("stop", "stop tally", "tally stop", "cancel"):
        cur.execute("""SELECT * FROM tally_jobs WHERE phone=%s AND
                       (state NOT IN ('done','failed','review_required') OR params ? 'session_seen')
                       ORDER BY (state NOT IN ('done','failed','review_required')) DESC, id DESC LIMIT 1 FOR UPDATE""", (phone,))
        active = cur.fetchone()
        if not active:
            return None if low == "cancel" else "No active Tally job to stop."
        jid = active["id"]
        uncertain = active["state"] == "submitting"
        state = "review_required" if uncertain else active["state"] if active["state"] in ("done","failed","review_required") else "failed"
        cur.execute("""UPDATE tally_jobs SET state=%s, waiting=NULL, answer=NULL, answered_at=NULL,
                       params=(params - 'session_seen') || '{"stopped":true}'::jsonb,
                       log=log || '[{"step":"stop","message":"Stopped by owner"}]'::jsonb WHERE id=%s""", (state,jid))
        return f"Stopped Tally job #{jid}." + (" Submission had started. Check Day Book before retrying." if uncertain else "")
    cur.execute("""SELECT * FROM tally_jobs WHERE phone=%s AND state NOT IN ('done','failed','review_required') AND waiting IS NOT NULL
                   AND created_at > NOW() - interval '6 hours' ORDER BY id DESC LIMIT 1""", (phone,))
    job = cur.fetchone()
    if job and job["waiting"] == "command":          # a live session: every reply is the next step (numbers too)
        return live_answer(cur, job, re.sub(r"\s+", " ", text.strip().lower()), text)
    if job and job["waiting"] == "import":
        if text.strip().upper() != "IMPORT":
            return "Review the import screenshot, then reply *IMPORT* or *STOP*."
        cur.execute("UPDATE tally_jobs SET answer='IMPORT', answered_at=NOW(), waiting=NULL WHERE id=%s", (job["id"],))
        return "Approval received — checking the form again before submission."
    if job and job["waiting"] == "pin" and re.fullmatch(r"\d{4,8}", text.strip()):
        cur.execute("UPDATE tally_jobs SET answer=%s, answered_at=NOW(), waiting=NULL WHERE id=%s", (text.strip(), job["id"]))
        return "🔐 PIN received — logging in to Tally Cloud…"
    if re.fullmatch(r"\d{4,8}", text.strip()) and not (job and job["waiting"] == "pin"):
        return ("🔐 No Tally job is waiting for a PIN right now — nothing was sent. "
                "Send the Tally command first, e.g. *tally ledger svt osl nov 2026*, then the PIN.")
    if job and job["waiting"] == "company" and not low.startswith(("tally", "menu", "hi")):
        cur.execute("UPDATE tally_jobs SET answer=%s, answered_at=NOW(), waiting=NULL WHERE id=%s", (text.strip()[:120], job["id"]))
        return f"🏢 Opening *{text.strip()}*…"
    low = re.sub(r"\s+pdf$", "", low.strip())
    mc = re.fullmatch(r"tally\s+(?:check|day\s*book)\s+(.+)", low)
    again = bool(re.match(r"^tally\s+import\s+again\b", low))
    low = re.sub(r"^tally\s+import\s+again\b", "tally import", low)
    if re.match(r"^(tally\s+(live|open|start|session)|open\s+tally|start\s+tally)$", low):
        cur.execute("INSERT INTO tally_jobs (phone, kind, params, waiting) VALUES (%s,'live','{}','pin') RETURNING id", (phone,))
        jid = cur.fetchone()["id"]
        try:
            start_github(jid)
        except UserError as e:
            cur.execute("UPDATE tally_jobs SET state='failed', waiting=NULL WHERE id=%s", (jid,))
            return f"❌ {e}"
        return (f"🖥 Tally live session #{jid}: I will open Tally, then send a screenshot and ask what to do — step by step.\n"
                "🔐 Send your *secure PIN* now (it is never stored).")
    m = re.match(r"^tally\s+import\s+(.+?)(?:\s+(?:to|-)\s+(.+))?$", low)
    ml = re.match(r"^tally\s+ledger\s+(.+?)\s+((?:till|until)\s+.+|this month|last month|month|\d{1,2}(?:st|nd|rd|th)?\s+[a-z]{3,9}(?:\s+\d{2,4})?|[a-z]+(?:\s+\d{4})?|\d{1,2}[./-]\d{1,2}.*)$", low)
    if not (m or ml or mc):
        return None
    # Serialize job creation across owners: one shared Tally desktop, no queued PIN expiry.
    cur.execute("SELECT pg_advisory_xact_lock(734109)")
    cur.execute("SELECT id FROM tally_jobs WHERE state NOT IN ('done','failed','review_required') AND created_at > NOW() - interval '45 minutes' ORDER BY id DESC LIMIT 1")
    active = cur.fetchone()
    queue_after = active["id"] if active else None   # queued: runs in the same Tally session after the active job
    if mc:
        w = _when(mc.group(1))
        if not w or w[0] != "day":
            return "Write a specific date: *tally check 2/11/2026*"
        # Report jobs use the existing read-only ledger job category; no schema change.
        params = {"report": "daybook", "from": w[1].isoformat(), "to": w[1].isoformat()}
        kind, what = "ledger", f"check Day Book for {w[1]:%d/%m/%Y} (read only)"
    elif m:
        w1, w2 = _when(m.group(1)), (_when(m.group(2)) if m.group(2) else None)
        a = w1[1] if w1 else None
        b = (w2[1] if w2 else a)
        if not a:
            return "Which date? e.g. *tally import 2/11*"
        if b < a:
            return "End date must be on or after the start date."
        from .tally_convert import convert
        from .tally_site import current
        data, _ = current(cur)
        res = convert(data, a, b) if data else {"ok": False, "errors": ["no workbook in the website"]}
        if not res["ok"]:
            return "❌ Not starting — the XML is blocked:\n" + "\n".join("• " + e for e in res["errors"][:8])
        cur.execute("""SELECT id, params FROM tally_jobs WHERE kind='import' AND (state IN ('done','submitting','review_required') OR log @> '[{"step":"submitting"}]'::jsonb)
                       AND (params->>'from')::date <= %s AND (params->>'to')::date >= %s ORDER BY id DESC LIMIT 1""", (b, a))
        before = cur.fetchone()
        if before and not again:
            return (f"⚠️ {before['params']['from']} – {before['params']['to']} was imported or may have been partially imported (job #{before['id']}). "
                    "Check Day Book first. Importing again can duplicate vouchers in Tally.\nIf you really want it: *tally import again "
                    f"{a:%d/%m} to {b:%d/%m}*")
        params = {"from": a.isoformat(), "to": b.isoformat(), "name": res["name"], "vouchers": res["vouchers"],
                  "xml": res["xml"], "sha256": hashlib.sha256(res["xml"].encode("utf8")).hexdigest()}
        kind, what = "import", f"import {res['vouchers']} vouchers ({a:%d/%m} – {b:%d/%m})"
    else:
        w = _when(ml.group(2))
        if not w:
            return "Write: *tally ledger svt this month*"
        cutoff = ml.group(2).startswith(("till ", "until "))
        if cutoff and w[0] != "day":
            return "Give an end date, e.g. *OSL ledger till 30th Oct 2026*."
        first = w[1].replace(day=1)
        last = w[1] if cutoff else first.replace(day=calendar.monthrange(first.year, first.month)[1])
        said = ml.group(1).strip()
        ledger, hits = resolve_ledger(cur, said)
        if not ledger and len(hits) > 1:
            return "Which ledger? " + ", ".join(hits[:10]) + f"\nSend e.g. *{hits[0]} ledger {ml.group(2)}*"
        if not ledger:
            return f"No Tally ledger matches “{said}”. Write the name as in Tally (or its first word)."
        params = {"ledger": ledger, "from": first.isoformat(), "to": last.isoformat()}
        kind, what = "ledger", f"ledger {ledger} {first:%d/%m} – {last:%d/%m} as PDF"
    # The same request already waiting or running (e.g. an earlier try still waiting for its PIN) is not added again.
    cur.execute("""SELECT id FROM tally_jobs WHERE kind=%s AND state NOT IN ('done','failed','review_required')
                   AND created_at > NOW() - interval '45 minutes' AND params->>'from'=%s AND params->>'to'=%s
                   AND COALESCE(params->>'ledger','')=%s AND COALESCE(params->>'report','')=%s ORDER BY id DESC LIMIT 1""",
                (kind, params.get("from"), params.get("to"), params.get("ledger") or "", params.get("report") or ""))
    same = cur.fetchone()
    if same:
        return f"↪️ {what[:1].upper() + what[1:]} — already requested as Tally job #{same['id']} (not added twice)."
    cur.execute("INSERT INTO tally_jobs (phone, kind, params, waiting) VALUES (%s,%s,%s,'pin') RETURNING id", (phone, kind, json.dumps(params)))
    jid = cur.fetchone()["id"]
    if kind == "import":
        # A unique filename avoids accepting an old file-manager row as a new upload.
        params["name"] = params["name"].removesuffix(".xml") + f"_job{jid}.xml"
        cur.execute("UPDATE tally_jobs SET params=%s::jsonb WHERE id=%s", (json.dumps(params), jid))
    if queue_after:
        cur.execute("UPDATE tally_jobs SET waiting=NULL, params=params || %s::jsonb WHERE id=%s",
                    (json.dumps({"session_parent": queue_after}), jid))
        return (f"⏳ Tally job #{jid}: {what}.\nQueued — it runs in the same Tally session right after job #{queue_after} "
                "(no new login). If that session ends first, I will ask for your PIN.")
    if kind == "ledger":
        cur.execute("SELECT id FROM tally_jobs WHERE phone=%s AND params->>'session_seen' IS NOT NULL AND (params->>'session_seen')::timestamptz > NOW() - interval '15 seconds' ORDER BY id DESC LIMIT 1 FOR UPDATE", (phone,))
        warm = cur.fetchone()
        if warm:
            cur.execute("UPDATE tally_jobs SET waiting=NULL, params=params || %s::jsonb WHERE id=%s", (json.dumps({"session_parent": warm["id"]}), jid))
            start_github(jid)  # queued fallback; exits without replay if warm worker claims it
            return f"Tally job #{jid}: {what}. Using your open Tally session — no new PIN needed."
    try:
        start_github(jid)
    except UserError as e:
        cur.execute("UPDATE tally_jobs SET state='failed', waiting=NULL WHERE id=%s", (jid,))
        return f"❌ {e}"
    return f"🤖 Tally job #{jid}: {what}.\nStarting the robot (about 1 minute)…\n🔐 Send your *secure PIN* now (it is never stored)."


# ------------------------------------------------------------------ the agent's private doors (CRON_SECRET)
def claim_job(jid):
    """Only one workflow execution may operate a job, including GitHub reruns."""
    from . import db
    with db.tx() as cur:
        cur.execute("UPDATE tally_jobs SET state='running', waiting=CASE WHEN answer IS NOT NULL AND waiting IS NULL THEN NULL ELSE 'pin' END WHERE id=%s AND state='starting' RETURNING id, phone, params, waiting", (jid,))
        claimed = cur.fetchone()
    if claimed and claimed['params'].get('session_parent') and claimed['waiting'] == 'pin':
        _wa().send_text(claimed['phone'], "The previous Tally session ended. Send your secure PIN to reconnect for this queued report.")
    return bool(claimed)


def retry_login_job(jid):
    """Explicit operator dispatch only: clone a failed pre-login job, never a submitted import."""
    from . import db
    with db.tx() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(734109)")
        cur.execute("SELECT * FROM tally_jobs WHERE id=%s FOR UPDATE", (jid,))
        old = cur.fetchone()
        if not old or old["state"] != "failed":
            return None
        # Legacy PIN expiry had no log. Every successful login writes a log before Connect.
        if any(e.get("step") != "answer_expired" or e.get("field") != "pin" for e in (old.get("log") or [])):
            return None
        cur.execute("SELECT id FROM tally_jobs WHERE (state NOT IN ('done','failed','review_required') AND created_at > NOW() - interval '45 minutes') OR params->>'retry_source'=%s LIMIT 1", (str(jid),))
        if cur.fetchone():
            return None
        params = {k: v for k, v in old["params"].items() if k not in ("session_parent", "session_seen")}
        params["retry_source"] = jid
        cur.execute("INSERT INTO tally_jobs (phone,kind,params,waiting) VALUES (%s,%s,%s,'pin') RETURNING id", (old["phone"], old["kind"], json.dumps(params)))
        new_id = cur.fetchone()["id"]
        if old["kind"] == "import":
            params["name"] = re.sub(r"(?:_job\d+)?\.xml$", f"_job{new_id}.xml", params["name"])
            cur.execute("UPDATE tally_jobs SET params=%s::jsonb WHERE id=%s", (json.dumps(params), new_id))
    _wa().send_text(old["phone"], f"Retrying pre-login job #{jid} as #{new_id}. Send a fresh secure PIN now. The previous PIN is not reused; import still requires your IMPORT reply after the form screenshot.")
    return {"id": new_id, "kind": old["kind"], "params": params, "state": "starting"}


def agent_wait(jid, field):
    """Consume answers only at their matching stage; never return an old PIN as a company."""
    from . import db
    with db.tx() as cur:
        cur.execute("SELECT * FROM tally_jobs WHERE id=%s FOR UPDATE", (jid,))
        j = cur.fetchone()
        if not j:
            return {"state": "missing"}
        if j["state"] in ("done", "failed", "review_required", "submitting"):
            return {"state": "cancelled"}
        expected = {"pin": "running", "company": "tally", "import": "awaiting_import", "command": "live"}
        if field not in expected or j["state"] != expected[field]:
            return {"state": "cancelled"}
        now = __import__("datetime").datetime.now(j["created_at"].tzinfo)
        stamp = j.get("answered_at") or j["created_at"]
        if (now - stamp).total_seconds() > 600 and (field == "pin" or j["answer"] is not None):
            message = f"Tally job #{jid}: {field} expired after 10 minutes. The robot stopped. Send tally status before retrying."
            cur.execute("UPDATE tally_jobs SET state='failed', waiting=NULL, answer=NULL, answered_at=NULL, log=log || %s::jsonb WHERE id=%s",
                        (json.dumps([{"step": "answer_expired", "message": message, "field": field}]), jid))
            _wa().notify(cur, j["phone"], message)
            return {"state": "expired"}
        if j["answer"] is not None and j["waiting"] is None:
            ans = j["answer"]
            cur.execute("UPDATE tally_jobs SET answer=NULL, answered_at=NULL WHERE id=%s", (jid,))
            return {"state": "ok", "answer": ans}
        if field == "command" and j["waiting"] != "command":
            cur.execute("UPDATE tally_jobs SET waiting='command', answer=NULL WHERE id=%s", (jid,))
        if field == "company" and j["waiting"] != "company":
            cur.execute("UPDATE tally_jobs SET waiting='company', answer=NULL WHERE id=%s", (jid,))
            _wa().notify(cur, j["phone"], f"🏢 Tally job #{jid}: which company should I open? (e.g. *SAI FUEL MART 26-27*)")
        return {"state": "waiting"}


def valid_import_evidence(params, evidence):
    if not isinstance(evidence, dict) or evidence.get("filename") != params.get("name"):
        return False
    counts = evidence.get("counts", {})
    if not isinstance(counts, dict) or any(type(counts.get(k)) is not int or counts[k] < 0
                                        for k in ("created", "altered", "errors", "ignored")):
        return False
    return (counts["errors"] == counts["ignored"] == 0
            and counts["created"] + counts["altered"] == params.get("vouchers")
            and params.get("vouchers", 0) > 0)


def agent_step(jid, step, message, png=None, done=False, failed=False, evidence=None):
    from . import db
    with db.tx() as cur:
        cur.execute("SELECT * FROM tally_jobs WHERE id=%s FOR UPDATE", (jid,))
        j = cur.fetchone()
        if not j or j["state"] in ("done", "failed", "review_required"):
            return False
        if done and j["kind"] == "import":
            if (step != "import_verified" or j["state"] != "submitting" or not png
                    or not valid_import_evidence(j["params"], evidence)):
                return False
        if step == "awaiting_import" and (not png or j["state"] not in ("company", "awaiting_import")):
            return False
        if step == "submitting" and (j["state"] != "awaiting_import" or j["waiting"] is not None or j["answer"] is not None):
            return False
        uncertain = j["state"] == "submitting" and failed
        state = "review_required" if uncertain else ("failed" if failed else ("done" if done else step))
        if step == "daybook_evidence" and j["state"] == "submitting":
            state = "submitting"
        if uncertain:
            message = "Import outcome UNCONFIRMED. Check Day Book before retrying. " + message
        # Mark waiting before delivering the screenshot so a quick reply is not lost.
        if step == "awaiting_import":
            cur.execute("UPDATE tally_jobs SET waiting='import', answer=NULL, answered_at=NULL WHERE id=%s", (jid,))
        cur.execute("UPDATE tally_jobs SET state=%s, log = log || %s::jsonb WHERE id=%s",
                    (state, json.dumps([{"step": step, "message": message[:900], "evidence": evidence}]), jid))
        if state == "failed":
            release_queued(cur, jid)                     # queued jobs behind a failed run start on their own
        if failed or done or state == "review_required":
            cur.execute("UPDATE tally_jobs SET waiting=NULL, answer=NULL WHERE id=%s", (jid,))
        phone = j["phone"]
    icon = "⚠️" if state == "review_required" else ("❌" if failed else ("✅" if done else "▶️"))
    if png:
        delivered = _wa().send_image(phone, png, f"{icon} #{jid} {message}"[:900], strict=True)
    else:
        delivered = _wa().send_text(phone, f"{icon} Tally job #{jid}: {message}")
    if not delivered:
        _wa().send_text(phone, f"⚠️ Job #{jid}: screenshot/status delivery failed. Send tally status for the saved status. "
                        + ("Result recorded; check Tally before retrying." if done or state == "submitting" else "Agent stopped; no further import actions will be taken."))
    return bool(delivered)


def agent_xml(jid):
    """Use the validated snapshot, not a different workbook edited during login."""
    from . import db
    with db.tx() as cur:
        cur.execute("SELECT * FROM tally_jobs WHERE id=%s", (jid,))
        j = cur.fetchone()
    if not j or j["kind"] != "import" or j["state"] in ("done", "failed", "review_required", "submitting"):
        return {"ok": False, "errors": ["Import job is missing or no longer active"]}
    p = j["params"]
    xml = p.get("xml")
    if not xml or hashlib.sha256(xml.encode("utf8")).hexdigest() != p.get("sha256"):
        return {"ok": False, "errors": ["Validated XML snapshot unavailable. Start a new job after checking Day Book."]}
    return {"ok": True, "xml": xml, "name": p["name"], "vouchers": p["vouchers"]}


def session_next(jid, closing=False):
    """Short-lived lease for the existing browser; never persist login credentials."""
    from . import db
    with db.tx() as cur:
        cur.execute("SELECT * FROM tally_jobs WHERE id=%s FOR UPDATE", (jid,))
        parent = cur.fetchone()
        if not parent or parent['params'].get('stopped') or parent['state'] not in ('done', 'failed', 'review_required'):
            return {"ok": False}
        if closing:
            cur.execute("UPDATE tally_jobs SET params=params - 'session_seen' WHERE id=%s", (jid,))
            # Recover a command queued just as the browser closed: require a fresh login.
            release_queued(cur, jid)
            queued = []
        else:
            cur.execute("UPDATE tally_jobs SET params=params || jsonb_build_object('session_seen', NOW()::text) WHERE id=%s", (jid,))
            cur.execute("SELECT * FROM tally_jobs WHERE phone=%s AND state='starting' AND params->>'session_parent'=%s ORDER BY id LIMIT 1 FOR UPDATE", (parent['phone'], str(jid)))
            job = cur.fetchone()
            if job:
                cur.execute("UPDATE tally_jobs SET state='running', waiting=NULL WHERE id=%s", (job['id'],))
                cur.execute("UPDATE tally_jobs SET params=params - 'session_seen' WHERE id=%s", (jid,))
            return {"ok": True, "job": job}
    return {"ok": True}


def release_queued(cur, parent_id):
    """Jobs queued behind a session that ended (closed or failed) start their own robot run and ask for the PIN."""
    cur.execute("""UPDATE tally_jobs SET waiting='pin' WHERE state='starting' AND params->>'session_parent'=%s
                   RETURNING id, phone""", (str(parent_id),))
    for q in cur.fetchall():
        try:
            start_github(q["id"])
            _wa().notify(cur, q["phone"], f"🔐 Tally job #{q['id']} (queued) is starting on its own — send your *secure PIN*.")
        except Exception as e:
            cur.execute("UPDATE tally_jobs SET state='failed', waiting=NULL WHERE id=%s", (q["id"],))
            _wa().notify(cur, q["phone"], f"❌ Queued Tally job #{q['id']} could not start: {e}")


def recover_orphans(cur):
    """Owner (15 Nov): queued jobs must never be stranded. Duplicates waiting in the queue are cancelled; a job queued
    behind one that has finished, with no robot picking it up (no session poll for 90 s), starts its own robot and
    asks for the PIN."""
    cur.execute("""SELECT id, kind, params FROM tally_jobs WHERE state='starting' AND created_at > NOW() - interval '6 hours'
                   ORDER BY id""")
    seen = {}
    for j in cur.fetchall():
        p = j["params"] or {}
        sig = (j["kind"], p.get("from"), p.get("to"), p.get("ledger") or "", p.get("report") or "")
        if sig in seen:
            cur.execute("""UPDATE tally_jobs SET state='failed', waiting=NULL,
                           log = log || %s::jsonb WHERE id=%s""",
                        (json.dumps([{"step": "duplicate", "message": f"Cancelled — same request as job #{seen[sig]}"}]), j["id"]))
        else:
            seen[sig] = j["id"]
    cur.execute("""SELECT DISTINCT p.id FROM tally_jobs q JOIN tally_jobs p ON p.id::text = q.params->>'session_parent'
                   WHERE q.state='starting' AND q.waiting IS NULL AND q.created_at < NOW() - interval '60 seconds'
                     AND p.state IN ('done','failed','review_required')
                     AND (p.params->>'session_seen' IS NULL OR (p.params->>'session_seen')::timestamptz < NOW() - interval '90 seconds')""")
    for r in cur.fetchall():
        release_queued(cur, r["id"])


# ------------------------------------------------------------------ live Tally session (owner, 20 Nov)
LIVE_GRAMMAR = (r"^(enter|esc|escape|tab|space|backspace|up|down|left|right|page ?up|page ?down|home|end|f\d{1,2}|"
                r"(alt|ctrl|shift)\+\S+|(up|down|left|right|tab|enter|esc|backspace)\s+\d{1,2}|type\s+.+|click\s+.+|"
                r"save|cancel|screenshot|show|stop)$")
LIVE_HELP = ("One step per message, a photo after each: a word on the screen (*create*, *ledger*, *day book*) is selected · "
             "*enter* · *esc* · *down 3* · *alt+c* · *ctrl+a* · *type 5000* (or just *5000*) · "
             "*save as <name>* (remember the steps) · *run <name>* · *stop*")


KEY_WORDS = {"esc": "esc", "escape": "esc", "back": "esc", "go back": "esc", "previous": "esc", "close": "esc",
             "enter": "enter", "return": "enter", "ok": "enter", "okay": "enter", "next": "enter", "open": "enter",
             "accept": "ctrl+a", "save": "ctrl+a", "tab": "tab", "space": "space", "backspace": "backspace",
             "delete": "backspace", "up": "up", "down": "down", "left": "left", "right": "right",
             "page up": "page up", "page down": "page down", "home": "home", "end": "end"}


def _key(words):
    """'esc' / 'press esc' / 'back' / 'alt c' / 'ctrl a' / 'down 3' / 'f2' → a key step, else None."""
    w = re.sub(r"^(?:press|hit|key|push|tap)\s+", "", words.strip().lower())
    w = re.sub(r"\s+(?:key|button)$", "", w)
    m = re.fullmatch(r"(alt|ctrl|control|shift)\s*[+ ]\s*(\S+)", w)
    if m:
        return ("ctrl" if m.group(1) == "control" else m.group(1)) + "+" + m.group(2)
    m = re.fullmatch(r"(up|down|left|right|tab|enter|esc|escape|backspace)\s*(?:x\s*)?(\d{1,2})(?:\s*times)?", w)
    if m:
        return f"{KEY_WORDS.get(m.group(1), m.group(1))} {m.group(2)}"
    if re.fullmatch(r"f\d{1,2}", w):
        return w
    return KEY_WORDS.get(w)


def live_translate(text):
    """Owner (21 Nov): one step at a time, exactly as written — no shortcuts, no guessing.
    Key words (esc / back / press esc / enter / ok / alt c / down 3 …) are keys; "type …" types; a number is typed;
    any other words are SELECTED on the screen (a click — never typed)."""
    raw = text.strip()
    low = re.sub(r"\s+", " ", raw.lower())
    if not low:
        return None
    if low in ("screenshot", "show", "photo", "stop"):
        return low
    k = _key(low)
    if k:
        return k
    if low.startswith("type "):
        return "type " + raw[5:].strip()
    if re.fullmatch(r"[\d.,/-]+", low):
        return "type " + raw                            # a plain number / date is typed
    if low.startswith("click "):
        return "pick " + raw[6:].strip()
    return "pick " + raw                                # select these words on the screen (click only)


def live_answer(cur, job, low, text):
    """The owner's reply while a live session waits for the next step."""
    hist = (job["params"] or {}).get("history", [])
    if low in ("stop", "done", "close", "close tally", "finish", "exit"):
        cmd = "stop"
    elif re.match(r"^save as\s+(.+)$", low):
        name = re.match(r"^save as\s+(.+)$", low).group(1).strip()
        mark = (job["params"] or {}).get("mark", 0)
        steps = hist[mark:]
        if not steps:
            return "Nothing to save yet — do the steps first, then *save as <name>*."
        cur.execute("""INSERT INTO settings (key, value) VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value""",
                    (f"tally_macro:{name}", json.dumps(steps)))
        cur.execute("UPDATE tally_jobs SET params = params || %s::jsonb WHERE id=%s", (json.dumps({"mark": len(hist)}), job["id"]))
        return f"💾 Saved *{name}* ({len(steps)} steps). Next time: *run {name}*."
    elif re.match(r"^run\s+(.+)$", low):
        name = re.match(r"^run\s+(.+)$", low).group(1).strip()
        cur.execute("SELECT value FROM settings WHERE key=%s", (f"tally_macro:{name}",))
        r = cur.fetchone()
        if not r:
            cur.execute("SELECT key FROM settings WHERE key LIKE 'tally_macro:%%' ORDER BY key")
            saved = [x["key"].split(":", 1)[1] for x in cur.fetchall()]
            return f"No saved steps called “{name}”. Saved: " + (", ".join(saved) or "none yet")
        cmd = "\n".join(json.loads(r["value"]))
    else:
        cmd = live_translate(text)
        if not cmd:
            return "🤔 I could not turn that into a Tally step. " + LIVE_HELP
    new_hist = hist + ([c for c in cmd.split("\n")] if cmd != "stop" else [])
    cur.execute("UPDATE tally_jobs SET answer=%s, answered_at=NOW(), waiting=NULL, params = params || %s::jsonb WHERE id=%s",
                (cmd, json.dumps({"history": new_hist}), job["id"]))
    return "⏹ Closing the session." if cmd == "stop" else ""   # the next photo says what was done
