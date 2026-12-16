"""FleetPump launch automation: GitHub repository → code → Vercel project (with every setting) → deploy → live.

Uses the console's GITHUB_TOKEN (same owner as GITHUB_REPO) and a Vercel token: the pump's own VERCEL_TOKEN if one
was pasted in its keys, otherwise the console's VERCEL_TOKEN (+ VERCEL_TEAM_ID for a team).
"""
import os
import re

import requests

from .util import UserError

GH = "https://api.github.com"
VC = "https://api.vercel.com"

# keys the admin pastes for a pump (besides the generated ones). Deploy-only keys are not sent to the pump.
DEPLOY_ONLY = ("VERCEL_TOKEN", "VERCEL_TEAM_ID")


def slug(name, sep=""):
    s = re.sub(r"[^a-z0-9]+", sep, (name or "").lower()).strip(sep)
    return (s or "pump")[:40]


# ------------------------------------------------------------------ GitHub
def _gh_token():
    t = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if not t:
        raise UserError("GITHUB_TOKEN is not set in FleetPump's Vercel.")
    return t


def gh_owner():
    return (os.environ.get("GITHUB_REPO") or "brlabs-creation/fleetPumpMain").split("/")[0]


def gh(method, path, **kw):
    r = requests.request(method, GH + path, timeout=20, headers={
        "Authorization": f"Bearer {_gh_token()}", "Accept": "application/vnd.github+json"}, **kw)
    if r.status_code in (401, 403) and "rate limit" not in r.text.lower():
        raise UserError("GitHub refused the token (deleted, expired, or missing the repo/workflow scopes). "
                        "Make a new classic token and put it in FleetPump's GITHUB_TOKEN.")
    return r


def create_repo(name):
    owner = gh_owner()
    full = f"{owner}/{name}"
    if gh("GET", f"/repos/{full}").status_code == 200:
        return full, "already there"
    body = {"name": name, "private": True, "auto_init": False, "description": "Petrol pump software (FleetPump)"}
    r = gh("POST", f"/orgs/{owner}/repos", json=body)
    if r.status_code == 404:                                  # owner is a person, not an organization
        r = gh("POST", "/user/repos", json=body)
    if r.status_code >= 300:
        raise UserError(f"GitHub could not create {full} ({r.status_code}): {r.text[:160]}")
    return r.json().get("full_name") or full, "created"


def send_code(repo):
    main = os.environ.get("GITHUB_REPO") or "brlabs-creation/fleetPumpMain"
    r = gh("POST", f"/repos/{main}/actions/workflows/fleet-sync.yml/dispatches",
           json={"ref": os.environ.get("GITHUB_REF", "main"), "inputs": {"repo": repo}})
    if r.status_code >= 300:
        raise UserError(f"GitHub did not start the copy ({r.status_code}): {r.text[:160]}")


def code_arrived(repo):
    return gh("GET", f"/repos/{repo}/branches/main").status_code == 200


# ------------------------------------------------------------------ Vercel
def vercel_auth(keys):
    tok = (keys.get("VERCEL_TOKEN") or os.environ.get("VERCEL_TOKEN") or "").strip()
    team = (keys.get("VERCEL_TEAM_ID") or ("" if keys.get("VERCEL_TOKEN") else os.environ.get("VERCEL_TEAM_ID")) or "").strip()
    if not tok:
        raise UserError("No Vercel token: paste VERCEL_TOKEN in this pump's keys, or set VERCEL_TOKEN in FleetPump's Vercel.")
    return tok, team


def vc(method, path, keys, **kw):
    tok, team = vercel_auth(keys)
    params = kw.pop("params", {}) or {}
    if team:
        params["teamId"] = team
    r = requests.request(method, VC + path, params=params, timeout=30,
                         headers={"Authorization": f"Bearer {tok}"}, **kw)
    if r.status_code in (401, 403):
        raise UserError("Vercel refused the token (wrong, expired, or not in this team). Check VERCEL_TOKEN / VERCEL_TEAM_ID.")
    return r


def _env_list(env):
    return [{"key": k, "value": str(v), "type": "encrypted", "target": ["production", "preview"]}
            for k, v in env.items() if v not in (None, "")]


def create_project(name, repo, env, keys):
    """→ (project_id, account_id, mode) — mode 'git' (Vercel deploys every push) or 'cli' (GitHub Actions deploys)."""
    r = vc("GET", f"/v9/projects/{name}", keys)
    if r.status_code == 200:
        pj = r.json()
        set_env(pj["id"], env, keys)
        return pj["id"], pj.get("accountId", ""), "git" if pj.get("link") else "cli"
    owner, rname = repo.split("/")
    body = {"name": name, "framework": None, "environmentVariables": _env_list(env),
            "gitRepository": {"type": "github", "repo": repo}}
    r = vc("POST", "/v11/projects", keys, json=body)
    mode = "git"
    if r.status_code >= 300 and ("git" in r.text.lower() or "repository" in r.text.lower() or "integration" in r.text.lower()):
        body.pop("gitRepository")                           # this Vercel account cannot see the repo → deploy by CLI
        r = vc("POST", "/v11/projects", keys, json=body)
        mode = "cli"
    if r.status_code >= 300:
        raise UserError(f"Vercel could not create the project ({r.status_code}): {r.text[:200]}")
    pj = r.json()
    return pj["id"], pj.get("accountId", ""), mode


def set_env(project_id, env, keys):
    lst = _env_list(env)
    if not lst:
        return
    r = vc("POST", f"/v10/projects/{project_id}/env", keys, params={"upsert": "true"}, json=lst)
    if r.status_code >= 300:
        raise UserError(f"Vercel did not take the settings ({r.status_code}): {r.text[:200]}")


def deploy(project_id, name, repo, mode, keys):
    if mode == "cli":
        send_code(repo)                                       # the fleet-sync workflow copies AND deploys this pump
        return "started by GitHub Actions"
    owner, rname = repo.split("/")
    r = vc("POST", "/v13/deployments", keys, json={
        "name": name, "project": project_id, "target": "production",
        "gitSource": {"type": "github", "org": owner, "repo": rname, "ref": "main"}})
    if r.status_code >= 300:
        raise UserError(f"Vercel did not start the deploy ({r.status_code}): {r.text[:200]}")
    return r.json().get("id", "")


def deploy_state(project_id, keys):
    """→ (state, url): READY / BUILDING / ERROR … and the pump's *.vercel.app address."""
    r = vc("GET", "/v6/deployments", keys, params={"projectId": project_id, "target": "production", "limit": 1})
    dep = (r.json().get("deployments") or [{}])[0] if r.status_code == 200 else {}
    state = dep.get("state") or dep.get("readyState") or "none"
    url = ""
    d = vc("GET", f"/v9/projects/{project_id}/domains", keys)
    if d.status_code == 200:
        names = sorted((x["name"] for x in d.json().get("domains", []) if x.get("name")), key=lambda n: (not n.endswith(".vercel.app"), len(n)))
        url = f"https://{names[0]}" if names else ""
    return state, url


def is_live(url):
    try:
        return requests.get(url.rstrip("/") + "/healthz", timeout=10).status_code == 200
    except Exception:
        return False
