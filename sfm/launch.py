"""FleetPump launch automation: Vercel project (with every setting) → deploy → live.

ONE repository for every pump: each pump is its own Vercel project linked to the main FleetPump repository
(GITHUB_REPO of the console, e.g. brlabs-creation/fleetPumpMain) with its own settings and database. One push to
main updates every pump; a pump with "updates held" is pinned to its current commit (Vercel ignored-build step).
Old pumps that have their own repository still work (fleet-sync copies the code to them).

Uses a Vercel token: the pump's own VERCEL_TOKEN if one was pasted in its keys, otherwise the console's VERCEL_TOKEN
(+ VERCEL_TEAM_ID for a team).
"""
import hashlib
import hmac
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


def main_repo():
    return (os.environ.get("GITHUB_REPO") or "brlabs-creation/fleetPumpMain").strip()


def robot_key(pump):
    """Per-pump key for the shared Tally robot: HMAC(FLEET_SYNC_TOKEN, pump). The robot (GitHub secret
    FLEET_API_TOKEN = same value) works it out itself, so no pump secret ever shows in the public run page."""
    master = (os.environ.get("FLEET_SYNC_TOKEN") or "").strip()
    return hmac.new(master.encode(), f"tally:{pump}".encode(), hashlib.sha256).hexdigest() if master else ""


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


def send_code(target):
    """Start fleet-sync for one pump: `target` = its own repository (old pumps) or its Vercel project id."""
    r = gh("POST", f"/repos/{main_repo()}/actions/workflows/fleet-sync.yml/dispatches",
           json={"ref": os.environ.get("GITHUB_REF", "main"), "inputs": {"repo": target}})
    if r.status_code >= 300:
        raise UserError(f"GitHub did not start the copy ({r.status_code}): {r.text[:160]}")


def me():
    r = gh("GET", "/user")
    return r.json().get("login", "") if r.status_code == 200 else ""


def repo_access(repo):
    """The pump's repository lives in the pump's OWN GitHub (made with its Gmail); FleetPump's token user must be a
    collaborator with Write. Accepts a waiting invitation by itself. → (ok, message)"""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo or ""):
        return False, "Write the pump's repository as owner/name, e.g. ramfuels/ramfuels-pump."
    for _ in range(2):
        r = gh("GET", f"/repos/{repo}")
        if r.status_code == 200 and (r.json().get("permissions") or {}).get("push"):
            return True, f"{repo} — FleetPump can send updates to it."
        inv = gh("GET", "/user/repository_invitations")
        mine = [i for i in (inv.json() if inv.status_code == 200 else [])
                if (i.get("repository") or {}).get("full_name", "").lower() == repo.lower()]
        if not mine:
            break
        for i in mine:
            gh("PATCH", f"/user/repository_invitations/{i['id']}")   # accept the collaborator invitation
    who = me() or "the FleetPump GitHub account"
    return False, (f"FleetPump cannot write to {repo} yet. In the pump's GitHub: open {repo} → Settings → "
                   f"Collaborators → Add people → {who} → Write. Then press Run again (FleetPump accepts it itself).")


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


def deploy(project_id, name, repo, mode, keys, sha=None):
    if mode == "cli":
        send_code(project_id if repo == main_repo() else repo)   # fleet-sync deploys this pump with the Vercel CLI
        return "started by GitHub Actions"
    owner, rname = repo.split("/")
    src = {"type": "github", "org": owner, "repo": rname, "ref": "main"}
    if sha:
        src["sha"] = sha                                      # a held pump is rebuilt on its pinned version
    r = vc("POST", "/v13/deployments", keys, json={"name": name, "project": project_id, "target": "production",
                                                    "gitSource": src})
    if r.status_code >= 300:
        raise UserError(f"Vercel did not start the deploy ({r.status_code}): {r.text[:200]}")
    return r.json().get("id", "")


def current_sha(project_id, keys):
    """Commit the pump runs now (its latest ready production deploy)."""
    r = vc("GET", "/v6/deployments", keys, params={"projectId": project_id, "target": "production", "state": "READY", "limit": 1})
    dep = (r.json().get("deployments") or [{}])[0] if r.status_code == 200 else {}
    return (dep.get("meta") or {}).get("githubCommitSha", "")


def set_hold(project_id, keys, sha):
    """sha → keep the pump on that commit (Vercel skips every other commit); None → follow main again."""
    cmd = f'test "$VERCEL_GIT_COMMIT_SHA" != "{sha}"' if sha else None
    r = vc("PATCH", f"/v9/projects/{project_id}", keys, json={"commandForIgnoringBuildStep": cmd})
    if r.status_code >= 300:
        raise UserError(f"Vercel did not take the update setting ({r.status_code}): {r.text[:160]}")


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
