"""FleetPump billing: pricing (owner only), first-year vs loyalty price, free pumps, invoices with/without GST,
PDF, WhatsApp share, public PDF link, morning alert. Run:
DATABASE_URL=postgresql://postgres@/sfm_auth?host=/tmp&port=5433 python tests/test_fleet_billing.py"""
import os
import sys
import uuid
from datetime import date, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import psycopg2

DSN = os.environ["DATABASE_URL"]
if "supabase" in DSN:
    sys.exit("Refusing to run against a real database.")
c0 = psycopg2.connect(DSN); c0.autocommit = True
c0.cursor().execute("DROP SCHEMA IF EXISTS pump CASCADE")
c0.close()
os.environ.update(SETUP_CODE="letmein", FLEET_CONSOLE="1", CRON_SECRET="cron123")
os.environ.pop("LICENCE_KEY", None)
for k in ("WA_TOKEN", "WA_PHONE_ID", "TWILIO_ACCOUNT_SID"):
    os.environ.pop(k, None)

from sfm import create_app  # noqa

app = create_app()
FAILS = []


def check(cond, msg):
    print(("  ok  " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def sql(q, p=None):
    c = psycopg2.connect(DSN); c.autocommit = True; cur = c.cursor(); cur.execute(q, p)
    r = cur.fetchall() if cur.description else None
    c.close()
    return r


class U:
    def __init__(self):
        self.c = app.test_client()

    def post(self, url, data=None, follow=True):
        with self.c.session_transaction() as s:
            s["_csrf"] = "tok"
        d = dict(data or {}); d["_csrf"] = "tok"; d.setdefault("_ft", uuid.uuid4().hex)
        return self.c.post(url, data=d, follow_redirects=follow)

    def get(self, url, **kw):
        return self.c.get(url, **kw)


T = lambda r: r.get_data(as_text=True)
boss = U()
boss.post("/setup", {"setup_code": "letmein", "username": "boss", "password": "Pump@2026x", "password2": "Pump@2026x"})
boss.post("/login", {"username": "boss", "password": "Pump@2026x"})
today = date.today()
for name, until, start in (("Sai Fuel Mart", today + timedelta(days=5), today - timedelta(days=400)),
                           ("Ram Fuels", today + timedelta(days=5), today - timedelta(days=100)),
                           ("Shiv Petro", today - timedelta(days=3), today - timedelta(days=500)),
                           ("Ganga Fuels", today + timedelta(days=200), today - timedelta(days=30))):
    sql("""INSERT INTO pump.fleet_pumps (licence_key, name, owner_name, owner_phone, valid_until, bill_start, place)
           VALUES (%s,%s,'Owner','9876543210',%s,%s,'Cuttack')""", ("LK-" + uuid.uuid4().hex[:10].upper(), name, until, start))
# schema seeds Sai Fuel Mart as free only on first run (pump didn't exist then) → mark like the real upgrade does
sql("DELETE FROM pump.settings WHERE key='fleet_free_seeded'")
from sfm import db  # noqa
with app.app_context():
    sql(open(os.path.join(os.path.dirname(__file__), "..", "sfm", "schema.sql")).read().split("-- Sai Fuel Mart is BR LABS")[1].split("\n", 1)[1].split("EOF")[0])
check(sql("SELECT bill_free FROM pump.fleet_pumps WHERE name='Sai Fuel Mart'")[0][0] is True, "Sai Fuel Mart is a free pump")

print("pricing")
with app.app_context():
    from sfm import fleet_billing as _fb
    with db.tx() as cur:
        _d = _fb.pricing(cur)
check([p["name"] for p in _d["plans"]] == ["1 Outlet", "2 Outlets"] and _d["plans"][0]["first"]["yearly"] == 35699
      and _d["plans"][1]["loyalty"]["quarterly"] == 5499, "offer-letter prices are the default")
r = boss.get("/fleet/pricing")
check(r.status_code == 200 and "First 12 months" in T(r) and "Loyalty renewal" in T(r), "pricing page")
r = boss.post("/fleet/pricing", {"p_id": ["", ""], "p_name": ["Standard", ""], "p_desc": ["All modules", ""],
                                 "p_f_monthly": ["2000", ""], "p_f_quarterly": ["5500", ""], "p_f_yearly": ["20000", ""],
                                 "p_l_monthly": ["1500", ""], "p_l_quarterly": ["4000", ""], "p_l_yearly": ["15000", ""],
                                 "p_setup": ["5000", ""], "p_outlets": ["1", "1"], "p_delete": ["0", "0"], "gst_rate": "18", "admin_whatsapp": "7008246057",
                                 "remind_days": "30, 7, 3, 1, 0", "sac": "998314"})
check("Pricing saved" in T(r), "pricing saved")
import json  # noqa
pr = json.loads(sql("SELECT value FROM pump.settings WHERE key='fleet_pricing'")[0][0])
check(len(pr["plans"]) == 1 and pr["plans"][0]["first"]["yearly"] == 20000 and pr["admin_whatsapp"] == "917008246057", "stored right")

ids = {n: i for i, n in sql("SELECT id, name FROM pump.fleet_pumps")}
for n, cyc in (("Ram Fuels", "quarterly"), ("Shiv Petro", "yearly"), ("Ganga Fuels", "monthly")):
    p = sql("SELECT valid_until, bill_start FROM pump.fleet_pumps WHERE id=%s", (ids[n],))[0]
    boss.post(f"/fleet/billing/{ids[n]}", {"bill_plan": "standard", "bill_cycle": cyc, "bill_start": p[1].isoformat(),
                                           "valid_until": p[0].isoformat(), "bill_gst": "1"})
r = boss.get("/fleet/billing")
t = T(r)
check(r.status_code == 200 and "Billing" in t, "billing page")
check("Expires in 5 d" in t and "Expired 3 d ago" in t and "Free pump" in t, "expiring / expired / free shown")
from sfm import fleet_billing as fb  # noqa
with app.app_context():
    with db.tx() as cur:
        prx, rows, unpaid, k = fb.board(cur)
by = {r["p"]["name"]: r for r in rows}
check(by["Ram Fuels"]["phase"] == "first" and by["Ram Fuels"]["price"] == 5500, "Ram Fuels: first-year quarterly ₹5,500")
check(by["Shiv Petro"]["phase"] == "loyalty" and by["Shiv Petro"]["price"] == 15000, "Shiv Petro (> 12 months): loyalty yearly ₹15,000")
check(by["Ganga Fuels"]["price"] == 2000, "Ganga Fuels: first-year monthly ₹2,000")
check(by["Sai Fuel Mart"]["price"] == 0 and by["Sai Fuel Mart"]["next12"] == 0, "free pump: no money")
exp_mrr = 5500 / 3 + 15000 / 12 + 2000
check(abs(k["mrr"] - round(exp_mrr, 2)) < 0.02, f"monthly revenue {k['mrr']} (free pump not counted)")
# Ganga Fuels started 30 days ago: ~11 months first-year + ~1 month loyalty in the next 12
check(2000 * 10 + 1500 <= by["Ganga Fuels"]["next12"] <= 2000 * 11 + 1500, f"next 12 months switches to loyalty ({by['Ganga Fuels']['next12']})")
check(by["Ram Fuels"]["total"] == 6490, "with GST 18% = ₹6,490")

print("invoices")
r = boss.post(f"/fleet/billing/{ids['Ram Fuels']}/invoice", {"gst_mode": "cgst_sgst", "add_setup": "1"})
check("Invoice FP/" in T(r) and "6,490" not in "x", "invoice made from billing")
inv = sql("SELECT id, total, gst_amount, renew_months, gst_mode FROM pump.fleet_invoices ORDER BY id DESC LIMIT 1")[0]
check(float(inv[1]) == round((5500 + 5000) * 1.18, 2) and inv[3] == 3, f"total with setup + GST, renews 3 months ({inv[1]})")
r = boss.post(f"/fleet/billing/{ids['Shiv Petro']}/invoice", {"gst_mode": "none"})
inv2 = sql("SELECT id, total, gst_amount FROM pump.fleet_invoices ORDER BY id DESC LIMIT 1")[0]
check(float(inv2[1]) == 15000 and float(inv2[2]) == 0, "without GST: ₹15,000, no tax")
r = boss.post(f"/fleet/billing/{ids['Sai Fuel Mart']}/invoice", {"gst_mode": "none"})
check("free pump" in T(r), "free pump cannot be invoiced")
r = boss.get(f"/fleet/invoices/{inv[0]}/pdf")
check(r.status_code == 200 and r.data[:4] == b"%PDF" and len(r.data) > 1500, "PDF made")
r = boss.get(f"/fleet/invoices/{inv2[0]}/pdf?dl=1")
check("attachment" in r.headers.get("Content-Disposition", ""), "PDF download")
r = boss.post(f"/fleet/invoices/{inv[0]}/share", {"to": "customer"}, follow=False)
loc = r.headers.get("Location", "")
check(loc.startswith("https://wa.me/919876543210?text=") and "%2Finv%2F" in loc, "WhatsApp to customer with PDF link")
r = boss.post(f"/fleet/invoices/{inv[0]}/share", {"to": "me"}, follow=False)
check(r.headers.get("Location", "").startswith("https://wa.me/917008246057"), "send to my WhatsApp 7008246057")
tok = sql("SELECT share_token FROM pump.fleet_invoices WHERE id=%s", (inv[0],))[0][0]
anon = app.test_client()
r = anon.get(f"/inv/{tok}.pdf")
check(r.status_code == 200 and r.data[:4] == b"%PDF", "customer opens the PDF link without login")
check(anon.get("/inv/" + "x" * 24 + ".pdf").status_code == 404, "wrong link → 404")
check(anon.get("/fleet/billing").status_code in (302, 401, 403), "billing needs login")

r = boss.get(f"/fleet/invoices/new?pump={ids['Ram Fuels']}")
t = T(r)
check(r.status_code == 200 and "Loyalty" in t and "FleetPump Software Advanced" in t, "new invoice: plan & period choices from Pricing")
check("1 Outlet" not in sql("SELECT lines::text FROM pump.fleet_invoices ORDER BY id DESC LIMIT 1")[0][0], "plan name never printed on the invoice")
check("FleetPump Software Advanced — Loyalty Renewal — Yearly (12 months)" in sql("SELECT lines::text FROM pump.fleet_invoices WHERE id=%s", (inv2[0],))[0][0],
      "invoice line: product — Loyalty Renewal — Yearly")

print("generate a pump: free / plan")
r = boss.get("/fleet/new?kind=new")
r = boss.get("/fleet/new")
r = boss.post("/fleet/new", {"name": "Our Second Pump", "place": "Angul", "valid_until": (today + timedelta(days=365)).isoformat(),
                             "status": "active", "bill_free": "1", "bill_free_note": "Our own", "bill_cycle": "yearly", "existing": "1"})
row = sql("SELECT bill_free, bill_free_note FROM pump.fleet_pumps WHERE name='Our Second Pump'")
check(row and row[0][0] is True and row[0][1] == "Our own", "generate a pump as FREE")
r = boss.post("/fleet/new", {"name": "Paid New Pump", "valid_until": (today + timedelta(days=365)).isoformat(), "status": "active",
                             "bill_plan": "1-outlet", "bill_cycle": "quarterly", "bill_start": today.isoformat(), "bill_gst": "1", "existing": "1"})
row = sql("SELECT bill_free, bill_plan, bill_cycle, bill_gst FROM pump.fleet_pumps WHERE name='Paid New Pump'")
check(row and row[0] == (False, "1-outlet", "quarterly", True), f"generate a pump with plan + cycle {row}")

print("signature + PAID stamp")
import base64, io as _io
from PIL import Image, ImageDraw
im = Image.new("RGB", (500, 200), "white"); ImageDraw.Draw(im).line([(40, 150), (150, 60), (260, 140), (420, 50)], fill="black", width=8)
b = _io.BytesIO(); im.save(b, "PNG")
r = boss.post("/fleet/signature", {"sig_data": "data:image/png;base64," + base64.b64encode(b.getvalue()).decode()})
check("Signature saved" in T(r), "signature saved from the pad")
sig = json.loads(sql("SELECT value FROM pump.settings WHERE key='fleet_signature'")[0][0]) if sql("SELECT value FROM pump.settings WHERE key='fleet_signature'")[0][0].startswith('"') else sql("SELECT value FROM pump.settings WHERE key='fleet_signature'")[0][0]
check(sig.startswith("data:image/png;base64,"), "stored as a clean PNG")
r = boss.get(f"/fleet/invoices/{inv2[0]}")
check('class="inv-sigimg"' in T(r) and '<svg class="paidstamp"' not in T(r), "signature on the invoice, no PAID stamp while unpaid")
boss.post(f"/fleet/invoices/{inv2[0]}", {"act": "pay", "amount": "15000", "pay_date": today.isoformat(), "mode": "UPI"})
r = boss.get(f"/fleet/invoices/{inv2[0]}")
check('<svg class="paidstamp"' in T(r), "PAID stamp after full payment")
r = boss.get(f"/fleet/invoices/{inv2[0]}/pdf?dl=1")
check(r.data[:4] == b"%PDF" and "PAID Invoice" in r.headers.get("Content-Disposition", ""), "paid PDF named PAID Invoice …")
open("/tmp/paid_test.pdf", "wb").write(r.data)
r = boss.post("/fleet/signature", {"sig_data": "data:image/png;base64," + base64.b64encode(_io.BytesIO(b"x").getvalue()).decode()})
check("Could not read" in T(r), "bad picture refused")

print("free pump licence + alerts")
from sfm import fleet  # noqa
with app.app_context():
    with db.tx() as cur:
        key = sql("SELECT licence_key FROM pump.fleet_pumps WHERE name='Sai Fuel Mart'")[0][0]
        ans = fleet.answer(cur, {"key": key})
check(ans["valid_until"] is None, "free pump: licence never expires")
r = boss.post("/fleet/billing/whatsapp", {}, follow=False)
loc = r.headers.get("Location", "")
check(loc.startswith("https://wa.me/917008246057") and "Sai" not in loc and "Ram%20Fuels" in loc, "WhatsApp update (no keys → opens WhatsApp), free pump left out")
sent = []
with mock.patch.dict(os.environ, {"WA_TOKEN": "x", "WA_PHONE_ID": "y"}), mock.patch("sfm.wa.send_text", lambda to, txt: sent.append((to, txt)) or True):
    r = anon.get("/api/cron/daily", headers={"Authorization": "Bearer cron123"})
check(r.status_code == 200 and r.json.get("whatsapp_sent") is True, "morning cron sends billing update")
check(sent and sent[0][0] == "917008246057" and "Shiv Petro" in sent[0][1] and "Sai Fuel Mart" not in sent[0][1], "to 7008246057, free pump not in it")

print("only the owner edits pricing")
boss.post("/users/new", {"username": "adm", "full_name": "Admin", "role": "admin", "password": "Temp@4321x"})
adm = U(); adm.post("/login", {"username": "adm", "password": "Temp@4321x"})
r = adm.post("/fleet/pricing", {"p_name": ["Hack"], "p_id": [""], "p_desc": [""], "p_f_monthly": ["1"], "p_f_quarterly": [""], "p_f_yearly": [""],
                                "p_l_monthly": [""], "p_l_quarterly": [""], "p_l_yearly": [""], "p_setup": [""], "p_delete": ["0"], "gst_rate": "0"})
pr2 = json.loads(sql("SELECT value FROM pump.settings WHERE key='fleet_pricing'")[0][0])
check(pr2["plans"][0]["name"] == "Standard", "admin cannot change pricing")
print("\nALL OK" if not FAILS else f"\n{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
