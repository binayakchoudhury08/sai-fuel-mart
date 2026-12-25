"""Sign-in / sign-up / password help, end to end. Run:
DATABASE_URL=postgresql://postgres@/sfm_auth?host=/tmp&port=5433 python tests/test_auth_signup.py"""
import os
import re
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import psycopg2

DSN = os.environ["DATABASE_URL"]
if "supabase" in DSN:
    sys.exit("Refusing to run against a real database.")
c0 = psycopg2.connect(DSN); c0.autocommit = True
c0.cursor().execute("DROP SCHEMA IF EXISTS pump CASCADE")
c0.close()
os.environ["SETUP_CODE"] = "letmein"
os.environ.pop("FLEET_CONSOLE", None)

from sfm import create_app  # noqa

app = create_app()
FAILS = []


def check(cond, msg):
    print(("  ok  " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def one(q, p=None):
    c = psycopg2.connect(DSN); cur = c.cursor(); cur.execute(q, p); r = cur.fetchone(); c.close()
    return r[0] if r else None


class U:
    def __init__(self):
        self.c = app.test_client()

    def token(self):
        with self.c.session_transaction() as s:
            if "_csrf" not in s:
                s["_csrf"] = "t" + uuid.uuid4().hex
            return s["_csrf"]

    def get(self, url, **kw):
        return self.c.get(url, **kw)

    def post(self, url, data=None, follow=True):
        d = dict(data or {}); d["_csrf"] = self.token(); d.setdefault("_ft", uuid.uuid4().hex)
        return self.c.post(url, data=d, follow_redirects=follow)


def text(r):
    return r.get_data(as_text=True)


print("setup + pages")
boss = U()
r = boss.post("/setup", {"setup_code": "letmein", "full_name": "Boss", "username": "boss", "password": "Pump@2026x", "password2": "Pump@2026x"})
check(r.status_code == 200, "owner created")
anon = U()
for url, word in (("/login", "Welcome back"), ("/signup", "Create your account"), ("/forgot", "Forgot your password?")):
    r = anon.get(url)
    check(r.status_code == 200 and word in text(r), f"{url} shows")
r = anon.get("/login")
check('href="/signup"' in text(r) and 'href="/forgot"' in text(r), "sign-in links to sign-up and password help")
r = anon.get("/signup")
check('href="/login"' in text(r), "sign-up links back to sign-in")

print("sign-up")
r = anon.post("/signup", {"full_name": "Ramesh", "phone": "98765", "username": "ramesh", "password": "Night@shift1", "password2": "Night@shift1"})
check("10-digit" in text(r), "short phone refused")
r = anon.post("/signup", {"full_name": "Ramesh", "phone": "9876543210", "username": "ramesh", "password": "Night@shift1", "password2": "other"})
check("do not match" in text(r), "passwords must match")
r = anon.post("/signup", {"full_name": "Ramesh", "phone": "9876543210", "username": "boss", "password": "Night@shift1", "password2": "Night@shift1"})
check("is taken" in text(r), "existing username refused")
r = anon.post("/signup", {"full_name": "Ramesh", "phone": "9876543210", "username": "ramesh", "password": "Night@shift1",
                          "password2": "Night@shift1", "role_wanted": "owner"})
check("Request sent" in text(r), "request sent")
check(one("SELECT role_wanted FROM pump.access_requests WHERE username='ramesh'") == "operator", "cannot ask for owner role")
check(one("SELECT COUNT(*) FROM pump.users WHERE username='ramesh'") == 0, "no account before approval")
r = anon.post("/login", {"username": "ramesh", "password": "Night@shift1"})
check("Wrong username or password" in text(r), "cannot sign in before approval")
r = anon.post("/signup", {"full_name": "Robot", "phone": "9876543210", "username": "robot1", "password": "Night@shift1",
                          "password2": "Night@shift1", "website": "spam.example"})
check(one("SELECT COUNT(*) FROM pump.access_requests WHERE username='robot1'") == 0, "hidden robot field: nothing stored")

print("owner approves")
boss.post("/login", {"username": "boss", "password": "Pump@2026x"})
r = boss.get("/users")
check("Ramesh" in text(r) and "Approve" in text(r), "request listed in Users")
r = boss.get("/alerts")
check("new account request" in text(r), "alert raised")
rid = one("SELECT id FROM pump.access_requests WHERE username='ramesh'")
r = boss.post(f"/users/requests/{rid}", {"action": "approve", "role": "manager"})
check("can sign in now" in text(r), "approved")
check(one("SELECT role FROM pump.users WHERE username='ramesh'") == "manager", "account made with the chosen role")
check(one("SELECT password_hash FROM pump.access_requests WHERE id=%s", (rid,)) == "", "stored password removed from request")
r = boss.post(f"/users/requests/{rid}", {"action": "approve", "role": "manager"})
check("already handled" in text(r), "cannot approve twice")
staff = U()
r = staff.post("/login", {"username": "ramesh", "password": "Night@shift1"})
check("Wrong username" not in text(r) and r.request.path != "/login", "approved person signs in with own password")

print("password help")
r = anon.post("/forgot", {"username": "ramesh", "phone": "9876543210"})
check("Request sent" in text(r), "request sent")
r = anon.post("/forgot", {"username": "nobody"})
check("Request sent" in text(r), "same answer for unknown username")
check(one("SELECT COUNT(*) FROM pump.access_requests WHERE username='nobody'") == 0, "unknown username not stored")
anon.post("/forgot", {"username": "ramesh"})
check(one("SELECT COUNT(*) FROM pump.access_requests WHERE kind='reset' AND status='pending'") == 1, "no duplicate reset request")
fid = one("SELECT id FROM pump.access_requests WHERE kind='reset'")
r = boss.post(f"/users/requests/{fid}", {"action": "reset", "password": "Temp@4321"})
check("Temporary password set" in text(r), "owner sets temporary password")
n = U()
r = n.post("/login", {"username": "ramesh", "password": "Temp@4321"})
check(r.request.path != "/login", "signs in with the temporary password")
check(one("SELECT must_change_pw FROM pump.users WHERE username='ramesh'") is True, "must change it")

print("reject + operators cannot approve")
anon.post("/signup", {"full_name": "Suresh", "phone": "9876500000", "username": "suresh", "password": "Night@shift1", "password2": "Night@shift1"})
sid = one("SELECT id FROM pump.access_requests WHERE username='suresh'")
op = U()
boss.post("/users/new", {"username": "opx", "full_name": "Op", "role": "operator", "password": "Temp@4321x"})
op.post("/login", {"username": "opx", "password": "Temp@4321x"})
r = op.post(f"/users/requests/{sid}", {"action": "approve", "role": "owner"})
check(one("SELECT COUNT(*) FROM pump.users WHERE username='suresh'") == 0, "operator cannot approve")
r = boss.post(f"/users/requests/{sid}", {"action": "reject"})
check(one("SELECT status FROM pump.access_requests WHERE id=%s", (sid,)) == "rejected", "rejected")

print("\nALL OK" if not FAILS else f"\n{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
