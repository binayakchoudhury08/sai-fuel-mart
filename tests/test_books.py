"""End-to-end test of the accounts & stock books against a real Postgres. Run:
DATABASE_URL=postgresql://postgres@/sfm_books?host=/tmp&port=5433 python tests/test_books.py"""
import io
import json
import os
import re
import sys
import uuid
from datetime import timedelta
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import psycopg2

DSN = os.environ["DATABASE_URL"]
if "supabase" in DSN:
    sys.exit("Refusing to run against a real database.")
c0 = psycopg2.connect(DSN); c0.autocommit = True
c0.cursor().execute("DROP SCHEMA IF EXISTS pump CASCADE")
c0.close()
os.environ["SETUP_CODE"] = "letmein"
for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMS_PROVIDER", "SMS_API_KEY"):
    os.environ.pop(k, None)

from sfm import create_app  # noqa
from sfm.util import today  # noqa

app = create_app()
T = today()
Y = T - timedelta(days=1)
FAILS = []


def check(cond, msg):
    print(("  ok  " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def sql(q, p=None):
    c = psycopg2.connect(DSN)
    cur = c.cursor()
    cur.execute(q, p)
    r = cur.fetchall() if cur.description else None
    c.commit(); c.close()
    return r


def one(q, p=None):
    return sql(q, p)[0][0]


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

    def post(self, url, data=None, follow=True, **kw):
        d = dict(data or {})
        d["_csrf"] = self.token()
        d.setdefault("_ft", uuid.uuid4().hex)
        return self.c.post(url, data=d, follow_redirects=follow, **kw)


def flashes(r):
    return re.findall(r'class="flash (\w+)"[^>]*>([^<]+)<', r.get_data(as_text=True))


def has(r, text):
    return text in r.get_data(as_text=True)


def day(d):
    with app.app_context():
        from sfm import db
        from sfm.services import compute_day, range_summary
        with db.tx() as cur:
            return compute_day(cur, d), {r["date"]: r for r in range_summary(cur, d, d)}


o = U()
o.post("/setup", {"setup_code": "letmein", "username": "boss", "full_name": "Owner", "password": "Pump@2026x",
                  "password2": "Pump@2026x"})
o.post("/settings/rates", {"effective_from": (T - timedelta(days=90)).isoformat(), "rate_MS": "100.00", "rate_HSD": "90.00",
                           "rate_CNG": "80"})
o.post("/settings/tank", {"name": "HSD tank", "fuel_code": "HSD", "capacity_l": "20000"})
tank = one("SELECT id FROM pump.tanks")
o.post("/settings/nozzle", {"name": "HSD-1", "machine_no": "1", "fuel_code": "HSD", "tank_id": tank, "sort": 1})
nz = one("SELECT id FROM pump.nozzles")
o.post("/parties/new", {"name": "SVT Logistics", "mobile": "9876543210", "opening_balance": "10000",
                        "opening_date": (T - timedelta(days=60)).isoformat(), "credit_limit": "0", "email": "svt@example.com"})
pid = one("SELECT id FROM pump.parties")
check(one("SELECT email FROM pump.parties") == "svt@example.com", "party e-mail saved")
o.post("/lube/product", {"name": "Servo 1L", "unit": "pcs", "sale_rate": "350", "opening_stock": "5", "reorder_level": "2"})
lp = one("SELECT id FROM pump.lube_products")
D = f"/day/{Y.isoformat()}"
o.post(f"{D}/readings", {f"opening_{nz}": "1000", f"closing_{nz}": "2000"})      # 1000 L x 90 = 90,000
modes = dict(sql("SELECT name, id FROM pump.collection_modes"))
o.post(f"{D}/cash", {f"mode_{modes['PhonePe']}": "20000"})

print("Pages open")
for url in ["/books", "/purchases", "/purchases/new", "/vendors", "/receipts", "/warehouse", "/bowser", "/tanker-sales",
            "/tanker-sales/new", "/eway-bills", "/bank", "/hand-loans", "/loyalty", "/gst-vat", "/gst-vat/rates",
            "/custom-reports", "/notifications"]:
    r = o.get(url)
    check(r.status_code == 200, f"GET {url} → {r.status_code}")

print("Vendors & purchase bills")
r = o.post("/vendors/save", {"name": "HPCL Depot", "kind": "Oil company", "gstin": "19ABCDE1234F1Z5", "pay_days": "7",
                             "opening_due": "5000", "opening_date": (T - timedelta(days=20)).isoformat()})
vid = one("SELECT id FROM pump.vendors")
check(one("SELECT state_code FROM pump.vendors") == "19", "state code taken from GSTIN")
o.post("/vendors/save", {"name": "hpcl depot "})
check(one("SELECT COUNT(*) FROM pump.vendors") == 1, "duplicate vendor refused")
o.post("/warehouse/location", {"name": "Store room"})
o.post("/warehouse/location", {"name": "Forecourt rack"})
locs = dict(sql("SELECT name, id FROM pump.store_locations"))
o.post("/warehouse/item", {"name": "AdBlue 20L", "category": "AdBlue / DEF", "unit": "can", "gst_rate": "18",
                           "purchase_rate": "900", "sale_rate": "1200", "min_stock": "3", "opening": "2",
                           "location_id": locs["Store room"]})
item = one("SELECT id FROM pump.store_items")
o.post("/tanks/receipt", {"business_date": Y.isoformat(), "tank_id": tank, "invoice_no": "INV9", "invoice_qty_l": "4000",
                          "received_qty_l": "3990", "invoice_amount": "340000"})
rec = sql("SELECT id FROM pump.fuel_receipts")
rid = rec[0][0] if rec else ""
ab = sql("SELECT bill_no, total, fuel_receipt_id, lines->0->>'dest' FROM pump.purchase_bills")
check(ab and ab[0][0] == "INV9" and ab[0][1] == Decimal("340000.00") and ab[0][2] == rid and ab[0][3] == "tank",
      f"tanker receipt made the oil company's purchase bill by itself {ab}")
r = o.post("/purchases/new", {"vendor_id": vid, "bill_no": "X-1", "business_date": Y.isoformat(), "fuel_receipt_id": rid,
                              "l_type": ["fuel"], "l_ref": ["HSD"], "l_name": ["HSD"], "l_qty": ["4000"], "l_rate": ["85"],
                              "l_gst": ["0"], "l_dest": ["tank"], "l_hsn": [""], "l_unit": ["L"]})
check(has(r, "already has purchase bill INV9"), "the same tanker receipt can't be billed twice")
bill = {"vendor_id": vid, "bill_no": "B-101", "business_date": Y.isoformat(), "igst": "0", "location_id": locs["Store room"],
        "other": "-0.40", "paid_now": "1000", "pay_mode": "Counter cash", "l_dest": ["", "", "direct"],
        "l_type": ["lube", "store", "fuel"], "l_ref": [str(lp), str(item), "HSD"], "l_name": ["Servo 1L", "AdBlue 20L", "HSD"],
        "l_qty": ["10", "4", "4000"], "l_rate": ["250", "900", "85"], "l_gst": ["18", "18", "0"],
        "l_hsn": ["27101980", "31021000", ""], "l_unit": ["pcs", "can", "L"]}
r = o.post("/purchases/new", bill)
check(any("Bill B-101 saved" in m for _, m in flashes(r)), f"bill saved {flashes(r)}")
b = sql("SELECT id, taxable, tax, total FROM pump.purchase_bills WHERE bill_no='B-101'")[0]
# taxable 2500 + 3600 + 340000 = 346100 ; tax 450 + 648 = 1098 ; total = 347197.60
check(b[1] == Decimal("346100.00") and b[2] == Decimal("1098.00") and b[3] == Decimal("347197.60"), f"bill maths {b}")
check(one("SELECT SUM(qty) FROM pump.lube_moves WHERE product_id=%s AND NOT voided", (lp,)) == Decimal("15.00"),
      "lube stock 5 + 10 from the bill")
check(one("SELECT purchase_rate FROM pump.lube_products") == Decimal("250.00"), "lube purchase rate updated")
at = dict(sql("SELECT location_id, SUM(qty) FROM pump.lube_moves WHERE NOT voided GROUP BY 1"))
check(at.get(locs["Store room"]) == Decimal("10.00") and at.get(locs["Sales counter"]) == Decimal("5.00"),
      f"lube: 10 in the store room from the bill, 5 at the sales counter {at}")
check(one("SELECT SUM(qty) FROM pump.store_moves WHERE NOT voided") == Decimal("6.00"), "store stock 2 + 4 from the bill")
r = o.post("/purchases/new", bill)
check(has(r, "already in the book"), "same bill number twice refused")
bal = one("SELECT SUM(credit-debit) FROM pump.vendor_txns WHERE NOT voided")
check(bal == Decimal("5000") + Decimal("340000") + Decimal("347197.60") - 1000, f"vendor owes 691,197.60 (got {bal})")
r = o.post(f"/vendors/{vid}/pay", {"amount": "100000", "pay_mode": "Bank transfer", "business_date": T.isoformat()})
check(has(r, "UTR"), "bank payment needs a reference")
o.post(f"/vendors/{vid}/pay", {"amount": "100000", "pay_mode": "Bank transfer", "reference": "UTR55", "business_date": T.isoformat()})
o.post(f"/vendors/{vid}/pay", {"kind": "debit_note", "amount": "850", "remarks": "10 L short", "business_date": T.isoformat()})
r = o.get(f"/vendors/{vid}")
check(r.status_code == 200 and has(r, "5,90,347.60"), "vendor page shows balance 5,90,347.60")
for f in ("pdf", "xlsx"):
    r = o.get(f"/vendors/{vid}/statement.{f}")
    check(r.status_code == 200 and len(r.data) > 800, f"vendor statement {f}")
check(o.get("/purchases/register.xlsx").status_code == 200, "purchase register Excel")
check(o.get(f"/purchases/{b[0]}").status_code == 200, "bill page")

print("Daily Closing gets the counter cash")
t, rs = day(Y)
check(any("HPCL" in x["label"] and x["amount"] == -1000 for x in t["other_lines"]), "vendor counter payment in closing")
check(rs[Y]["expected_cash"] == t["expected_cash"], f"range summary = closing ({rs[Y]['expected_cash']} / {t['expected_cash']})")

print("Warehouse")
r = o.post("/warehouse/move", {"kind": "issue", "item_id": item, "location_id": locs["Store room"], "qty": "1", "issued_to": "DG set"})
r = o.post("/warehouse/move", {"kind": "issue", "item_id": item, "location_id": locs["Store room"], "qty": "99"})
check(has(r, "Only 5"), "cannot issue more than at that place")
o.post("/warehouse/move", {"kind": "transfer", "item_id": item, "location_id": locs["Store room"], "to_location_id": locs["Forecourt rack"], "qty": "2"})
o.post("/warehouse/move", {"kind": "sale", "item_id": item, "location_id": locs["Forecourt rack"], "qty": "1", "pay_mode": "Counter cash",
                           "business_date": Y.isoformat()})
o.post("/warehouse/move", {"kind": "count", "item_id": item, "location_id": locs["Store room"], "qty": "2"})
st = dict(sql("SELECT location_id, SUM(qty) FROM pump.store_moves WHERE NOT voided GROUP BY 1"))
check(st[locs["Store room"]] == Decimal("2.00") and st[locs["Forecourt rack"]] == Decimal("1.00"), f"stock per place {st}")
check(o.get("/warehouse/stock.xlsx").status_code == 200, "warehouse Excel")
r = o.post("/warehouse/move", {"kind": "transfer", "item": f"l:{lp}", "location_id": locs["Store room"],
                               "to_location_id": locs["Sales counter"], "qty": "4", "business_date": T.isoformat()})
at = dict(sql("SELECT location_id, SUM(qty) FROM pump.lube_moves WHERE NOT voided GROUP BY 1"))
check(at[locs["Store room"]] == 6 and at[locs["Sales counter"]] == 9, f"lube moved store room → sales counter {at}")
r = o.post("/warehouse/move", {"kind": "sale", "item": f"l:{lp}", "location_id": locs["Sales counter"], "qty": "2",
                               "pay_mode": "Counter cash", "business_date": T.isoformat()})
tt, _ = day(T)
check(tt["lube_cash"] == Decimal("700.00"), f"lube sold from the warehouse shows in Daily Closing lube cash ({tt['lube_cash']})")
r = o.post("/warehouse/move", {"kind": "sale", "item": f"l:{lp}", "location_id": locs["Sales counter"], "qty": "1",
                               "pay_mode": "Credit"})
check(has(r, "entered in Daily Closing"), "lube on credit is sent to Daily Closing")
r = o.post("/warehouse/move", {"kind": "count", "item": f"l:{lp}", "location_id": locs["Store room"], "qty": "5",
                               "business_date": T.isoformat()})
check(one("SELECT SUM(qty) FROM pump.lube_moves WHERE product_id=%s AND NOT voided", (lp,)) == Decimal("12.00"),
      "lube total = 15 − 2 sold − 1 counted short")
r = o.get("/warehouse")
check(has(r, "Servo 1L") and has(r, "Lube"), "warehouse lists lube with the store items")
r = o.get("/lube")
check(r.status_code == 200, "lube page still fine")

print("Hand loans")
o.post("/hand-loans/entry", {"name": "Ramesh", "kind": "given", "amount": "500", "pay_mode": "Counter cash", "business_date": Y.isoformat()})
lid = one("SELECT id FROM pump.hand_loans")
o.post("/hand-loans/entry", {"loan_id": lid, "kind": "returned", "amount": "200", "pay_mode": "Counter cash", "business_date": Y.isoformat()})
check(one("SELECT SUM(CASE WHEN kind IN ('given','repaid') THEN amount ELSE -amount END) FROM pump.hand_loan_txns") == 300,
      "Ramesh owes 300")
check(o.get(f"/hand-loans/{lid}").status_code == 200, "loan page")

print("Loyalty")
o.post("/loyalty/member", {"name": "Truck owner", "mobile": "9000000001", "vehicle_no": "wb 23 a 1"})
mid = one("SELECT id FROM pump.loyalty_members")
r = o.get("/loyalty?q=9000000001")
check(has(r, "Truck owner"), "find card by mobile")
o.post("/loyalty/earn", {"member_id": mid, "litres": "150", "fuel_code": "HSD"})
r = o.post("/loyalty/redeem", {"member_id": mid, "points": "50"})
check(has(r, "At least 100"), "minimum points to redeem")
o.post("/loyalty/redeem", {"member_id": mid, "points": "120", "from_counter": "1", "business_date": Y.isoformat()})
check(one("SELECT SUM(points) FROM pump.loyalty_txns WHERE NOT voided") == Decimal("30.00"), "30 points left")

print("Bowser")
o.post("/bowser/save", {"name": "Bowser 1", "vehicle_no": "WB11B4000", "fuel_code": "HSD", "capacity_l": "4000"})
bw = one("SELECT id FROM pump.bowsers")
o.post("/bowser/move", {"bowser_id": bw, "kind": "fill", "litres": "1000", "nozzle_id": nz, "business_date": Y.isoformat()})
o.post("/bowser/move", {"bowser_id": bw, "kind": "delivery", "litres": "300", "pay_mode": "Credit", "party_id": pid,
                        "site": "NH site", "business_date": Y.isoformat()})
o.post("/bowser/move", {"bowser_id": bw, "kind": "delivery", "meter_start": "100", "meter_end": "300", "pay_mode": "Counter cash",
                        "customer": "Contractor", "business_date": Y.isoformat()})
r = o.post("/bowser/move", {"bowser_id": bw, "kind": "delivery", "litres": "900", "pay_mode": "Counter cash", "customer": "X"})
check(has(r, "has only 500"), "cannot deliver more than in the bowser")
o.post("/bowser/move", {"bowser_id": bw, "kind": "dip", "litres": "495"})
check(one("SELECT litres - book_litres FROM pump.bowser_moves WHERE kind='dip'") == Decimal("-5.00"), "bowser dip loss 5 L")
check(one("SELECT debit FROM pump.party_txns WHERE kind='tanker_sale' AND remarks LIKE 'Bowser%%'") == Decimal("27000.00"),
      "bowser credit 300 L x 90 on the party, as a bulk sale with a bill")
check(one("SELECT COUNT(*) FROM pump.tanker_sales WHERE source='bowser'") == 2, "both bowser deliveries are bulk sales")
check(one("SELECT COUNT(*) FROM pump.bowser_moves WHERE kind='delivery' AND tanker_sale_id IS NOT NULL") == 2,
      "bowser stock goes down with each sale")

print("Receipts & interest")
r = o.get("/receipts")
check(has(r, "SVT Logistics"), "receipts lists the party")
o.post(f"/receipts/party/{pid}/terms", {"free_days": "30", "interest_rate": "18"})
r = o.get(f"/receipts/party/{pid}")
check(r.status_code == 200, "overdue page")
with app.app_context():
    from sfm import db
    from sfm.books import interest_due
    with db.tx() as cur:
        cur.execute("SELECT * FROM parties WHERE id=%s", (pid,))
        p = cur.fetchone()
        tot, items = interest_due(cur, p, T)
# opening 10,000 dated T-60, 30 free days → 30 days x 10000 x 18% / 365 = 147.95
check(tot == Decimal("147.95"), f"interest 147.95 (got {tot})")
o.post(f"/receipts/party/{pid}/interest", {"upto": T.isoformat()})
check(one("SELECT debit FROM pump.party_txns WHERE kind='interest'") == Decimal("147.95"), "interest posted")
r = o.post(f"/receipts/party/{pid}/interest", {"upto": T.isoformat()})
check(has(r, "already charged"), "never charged twice for the same day")
r = o.post("/parties/txn", {"party": pid, "kind": "payment", "amount": "5000", "pay_mode": "Cash", "business_date": Y.isoformat(),
                            "_back": "/receipts"})
check(any("Receipt" in m for _, m in flashes(r)), "receipt saved from the receipts page")
o.post("/parties/txn", {"party": pid, "kind": "payment", "amount": "8000", "pay_mode": "Bank transfer", "reference": "UTR777",
                        "business_date": Y.isoformat()})

print("Tanker sale & e-way bill")
ts = {"source": "depot", "purchase_bill_id": b[0], "party_id": pid, "litres": "6000", "rate": "88", "freight": "1500",
      "pay_mode": "Credit", "vehicle_no": "wb 25 c 9", "delivered_l": "3985", "distance_km": "40", "to_place": "Kharagpur"}
r = o.post("/tanker-sales/new", ts)
check(has(r, "Only 4000"), "can't sell more than the depot load on the bill")
ts["litres"] = "4000"
o.post("/tanker-sales/new", ts)
sid = one("SELECT id FROM pump.tanker_sales WHERE source='depot'")
check(one("SELECT amount FROM pump.tanker_sales WHERE id=%s", (sid,)) == Decimal("353500.00"), "tanker sale 4000 x 88 + 1500")
check(one("SELECT cost_rate FROM pump.tanker_sales WHERE id=%s", (sid,)) == Decimal("85.00"), "purchase rate taken from the bill")
check(one("SELECT debit FROM pump.party_txns WHERE kind='tanker_sale' AND challan_no LIKE 'TS/%%' AND remarks LIKE 'Tanker%%'")
      == Decimal("353500.00"), "tanker sale on party account")
check(one("SELECT bill_no FROM pump.tanker_sales WHERE id=%s", (sid,)).startswith("TS/"), "tanker bill number")
r = o.get(f"/purchases/{b[0]}")
check(has(r, "Sold straight to customers") and not has(r, "still to sell"), "bill shows its load sold, nothing left")
o.post(f"/eway-bills/from-sale/{sid}")
eid = one("SELECT id FROM pump.eway_bills")
r = o.post("/eway-bills/export", {"ids": [eid]})
check(has(r, "Fill in first"), "export refuses an incomplete draft")
o.post("/eway-bills/station", {"pincode": "721301", "state_code": "19", "place": "Kharagpur", "hsn_HSD": "27101944"})
o.post(f"/eway-bills/{eid}", {"doc_type": "INV", "doc_no": "TS/26-27/0001", "doc_date": T.isoformat(), "supply_type": "O",
                             "to_name": "SVT Logistics", "to_gstin": "URP", "to_address": "Road 1", "to_place": "Kharagpur",
                             "to_pincode": "721302", "to_state": "19", "item_name": "Diesel", "hsn": "27101944", "qty": "6000",
                             "unit": "LTR", "taxable": "529500", "gst_rate": "0", "igst": "0", "vehicle_no": "WB25C9",
                             "distance_km": "40", "transporter": "", "transporter_id": ""})
sql("UPDATE pump.settings SET value='19ABCDE9999F1Z5' WHERE key='station_gstin'")
sql("UPDATE pump.eway_bills SET doc_no=(SELECT bill_no FROM pump.tanker_sales WHERE id=%s)", (sid,))
r = o.post("/eway-bills/export", {"ids": [eid]})
try:
    j = json.loads(r.data)
    ok = j["billLists"][0]["toPincode"] == 721302 and j["billLists"][0]["itemList"][0]["hsnCode"] == 27101944
except Exception:
    ok = False
check(r.status_code == 200 and ok, "e-way bill JSON for the portal")
check(o.get(f"/tanker-sales/{sid}").status_code == 200 and o.get("/tanker-sales/register.xlsx").status_code == 200, "sale page + Excel")

print("Bank statement & POS settlement")
sql("UPDATE pump.collection_modes SET fee_pct=1 WHERE name='PhonePe'")   # this account's PhonePe keeps up to 1% charges
o.post("/bank/account", {"name": "SBI current", "acc_last4": "1234"})
acc = one("SELECT id FROM pump.bank_accounts")
csv_text = ("Statement of account\nTxn Date,Value Date,Description,Ref No./Cheque No.,Debit,Credit,Balance\n"
            f"{T:%d/%m/%Y},{T:%d/%m/%Y},NEFT PHONEPE PVT LTD SETTLEMENT,,,\"19,960.00\",100000\n"
            f"{T:%d/%m/%Y},{T:%d/%m/%Y},NEFT SVT LOGISTICS UTR777,UTR777,,8000.00,108000\n"
            f"{T:%d/%m/%Y},{T:%d/%m/%Y},RTGS HPCL UTR55,UTR55,100000.00,,8000\n"
            f"{T:%d/%m/%Y},{T:%d/%m/%Y},CASH DEPOSIT BY SELF,,,50000.00,58000\n"
            f"{T:%d/%m/%Y},{T:%d/%m/%Y},SMS CHARGES,,17.70,,57982.30\n"
            f"{T:%d/%m/%Y},{T:%d/%m/%Y},UPI/unknown person,,,333.00,58315.30\n")
r = o.post("/bank/upload", {"account_id": acc, "file": (io.BytesIO(csv_text.encode()), "stmt.csv")},
           content_type="multipart/form-data")
check(one("SELECT COUNT(*) FROM pump.bank_lines") == 6, "6 lines read")
kinds = dict(sql("SELECT narration, match_kind FROM pump.bank_lines"))
check(kinds["NEFT PHONEPE PVT LTD SETTLEMENT"] == "collection", f"PhonePe settlement matched {kinds}")
check(kinds["NEFT SVT LOGISTICS UTR777"] == "party_payment", "party bank payment matched")
check(kinds["RTGS HPCL UTR55"] == "vendor_payment", "vendor payment matched")
check(kinds["CASH DEPOSIT BY SELF"] == "cash_deposit" and kinds["SMS CHARGES"] == "charges", "cash deposit & charges")
check(kinds["UPI/unknown person"] is None, "unknown line left for a look")
r = o.post("/bank/upload", {"account_id": acc, "file": (io.BytesIO(csv_text.encode()), "stmt.csv")},
           content_type="multipart/form-data")
check(one("SELECT COUNT(*) FROM pump.bank_lines") == 6, "uploading again adds nothing")
r = o.get(f"/bank?account={acc}&start={Y.isoformat()}&end={T.isoformat()}")
check(has(r, "₹40.00"), "settlement shows ₹40 charges")
ln = one("SELECT id FROM pump.bank_lines WHERE match_kind IS NULL")
o.post(f"/bank/line/{ln}", {"kind": "other", "note": "Owner's friend"})
check(one("SELECT COUNT(*) FROM pump.bank_lines WHERE match_kind IS NULL") == 0, "everything matched")

print("Axis-style statement: digital receipts reconcile")
from openpyxl import Workbook  # noqa
sql("INSERT INTO pump.collection_modes (name, sort) VALUES ('Paytm', 9)")
modes = dict(sql("SELECT name, id FROM pump.collection_modes"))
sql("UPDATE pump.collection_modes SET match_words='PAYTM PAYMENTS' WHERE name='Paytm'")
o.post("/bank/modes", {f"days_{modes['PhonePe']}": "1", f"words_{modes['PhonePe']}": "PHONEPE", f"to_{modes['PhonePe']}": "bank",
                       f"fee_{modes['PhonePe']}": "0", f"days_{modes['HP Pay']}": "1", f"words_{modes['HP Pay']}": "",
                       f"to_{modes['HP Pay']}": "oil", f"fee_{modes['HP Pay']}": "0"})
check(one("SELECT settle_to FROM pump.collection_modes WHERE name='HP Pay'") == "oil", "HP Pay set to settle in the HPCL account")
D1, D2, D3, D4, D5, D6 = (T - timedelta(days=k) for k in (12, 11, 10, 9, 8, 7))
cols = {(D1, "PhonePe"): "50000.00",   # same day credit
        (D2, "PhonePe"): "61000.25",   # next day credit
        (D3, "PhonePe"): "90000.00",   # paid in two credits
        (D4, "Paytm"): "10000.00", (D5, "Paytm"): "15000.00",   # two days in one credit
        (D6, "PhonePe"): "70000.00",   # typed wrong (bank has 69,500)
        (D6, "HP Pay"): "8000.00"}
for (d, m), a in cols.items():
    sql("INSERT INTO pump.days (business_date) VALUES (%s) ON CONFLICT DO NOTHING", (d,))
    sql("INSERT INTO pump.day_collections (business_date, mode_id, amount) VALUES (%s,%s,%s) ON CONFLICT (business_date, mode_id) DO UPDATE SET amount=EXCLUDED.amount", (d, modes[m], a))
wb = Workbook(); ws = wb.active
ws.append(["Name :- SAI FUEL MART"]); ws.append([]); ws.append(["Statement of Account No - 9240 for the period"])
ws.append(["S.NO", "Transaction Date (dd/mm/yyyy)", "Value Date (dd/mm/yyyy)", "Particulars", "Amount(INR)", "Debit/Credit",
           "Balance(INR)", "Cheque Number", "Branch Name(SOL)"])
ws.append(["1", "", "", "OPENING BALANCE", "", "", "3,533.01", "", "ANGUL"])
def ln(n, d, txt, amt, dc):
    ws.append([str(n), d.strftime("%d/%m/%Y"), d.strftime("%d/%m/%Y"), txt, amt, dc, "1,00,000.00", "", "ANGUL [OR] (100)"])
ln(2, D1, "IFT/PB0333965980/PHONEPE/F09 M1zrh6hlp2v0Redemptio/", "50,000.00", "CR")
ln(3, D3, "IFT/PB0334419088/PHONEPE/F09 M1zrh6hlp2v0Redemptio/", "61,000.25", "CR")
ln(4, D4, "IFT/PB0334419111/PHONEPE/F09 M1zrh6hlp2v0Redemptio/", "60,000.00", "CR")
ln(5, D4, "IFT/PB0334419222/PHONEPE/F09 M1zrh6hlp2v0Redemptio/", "30,000.00", "CR")
ln(6, D6, "IFT/PB0334524365/PAYTM PAYMENTS SERVICES LIMITED/0/", "25,000.00", "CR")
ln(7, T - timedelta(days=6), "IFT/PB0334524999/PHONEPE/F09 M1zrh6hlp2v0Redemptio/", "69,500.00", "CR")
ln(8, D5, "INB/RTGS/UTIBR62026110219441483/SAI FUEL MART/ICICI BANK LIMITED//////", "3,84,000.00", "DR")
ws.append(["159", "", "", "TRANSACTION TOTAL DR/CR", "3,84,000.00/2,95,500.25", "", "", "", ""])
buf = io.BytesIO(); wb.save(buf); buf.seek(0)
o.post("/bank/account", {"name": "Axis current", "acc_last4": "2322"})
ax = one("SELECT id FROM pump.bank_accounts WHERE name='Axis current'")
r = o.post("/bank/upload", {"account_id": ax, "file": (buf, "Account_Statement_Report.XLSX")}, content_type="multipart/form-data")
check(one("SELECT COUNT(*) FROM pump.bank_lines WHERE account_id=%s", (ax,)) == 7, "7 Axis lines read")
check(one("SELECT debit FROM pump.bank_lines WHERE account_id=%s AND narration LIKE 'INB/RTGS%%'", (ax,)) == Decimal("384000.00"),
      "Axis DR line read as money out")
link = {(d, m): a for d, m, a in sql("SELECT business_date, mode_id, SUM(amount) FROM pump.bank_col_links GROUP BY 1, 2")}
check(link.get((D1, modes["PhonePe"])) == Decimal("50000.00"), "same-day PhonePe settled")
check(link.get((D2, modes["PhonePe"])) == Decimal("61000.25"), "next-day PhonePe settled")
check(link.get((D3, modes["PhonePe"])) == Decimal("90000.00"), "a day paid in two credits settled")
check(link.get((D4, modes["Paytm"])) == Decimal("10000.00") and link.get((D5, modes["Paytm"])) == Decimal("15000.00"),
      "two Paytm days paid in one credit settled")
check((D6, modes["PhonePe"]) not in link, "a day typed wrong is not tied by itself")
r = o.get(f"/bank?account={ax}&mode={modes['PhonePe']}&start={D1.isoformat()}&end={T.isoformat()}")
check(has(r, "Website vs Bank") and has(r, "Only in bank") and has(r, "Not in bank") and has(r, "✓ Matched"),
      "side by side: matched, only in bank, not in bank")
check(has(r, "to check") and has(r, "Tie them") and has(r, "₹500.00 less in the bank"),
      "one-glance result pairs the wrong day with its bank credit")
r = o.get(f"/bank?account={ax}&mode={modes['HP Pay']}&start={D1.isoformat()}&end={T.isoformat()}")
check(has(r, "adjusted in the HPCL account"), "HP Pay tab says it is in the HPCL account")
r = o.get(f"/bank?account={ax}&mode={modes['Paytm']}&start={D1.isoformat()}&end={T.isoformat()}")
check(has(r, "(of ₹25,000.00)"), "Paytm: one bank credit shared by two website days")
lid6 = one("SELECT id FROM pump.bank_lines WHERE credit=69500")
o.post(f"/bank/line/{lid6}", {"kind": "collection", "mode_id": modes["PhonePe"], "col_date": D6.isoformat()})
r = o.get(f"/bank?account={ax}&mode={modes['PhonePe']}&start={D1.isoformat()}&end={T.isoformat()}")
check(has(r, "Amount differs") and has(r, "₹500.00 less in the bank"), "tied by hand: ₹500 less in the bank shown")
o.post("/bank/rematch", {"account_id": ax, "start": D1.isoformat(), "end": T.isoformat(), "fresh": "1"})
check(one("SELECT COUNT(*) FROM pump.bank_lines WHERE account_id=%s AND match_kind='collection'", (ax,)) == 6,
      "redo automatic matches keeps hand marks and re-finds the rest")

print("Batches that cut across days: checked on running totals")
ou = modes["Other UPI"]
sql("UPDATE pump.collection_modes SET match_words='BHARATPE', settle_to='bank' WHERE id=%s", (ou,))
wb = Workbook(); ws = wb.active
ws.append(["S.NO", "Transaction Date (dd/mm/yyyy)", "Value Date (dd/mm/yyyy)", "Particulars", "Amount(INR)", "Debit/Credit", "Balance(INR)"])
base = T - timedelta(days=30)
for k in range(1, 21):
    dd = base + timedelta(days=k)
    credit = Decimal(10000 + k * 100)
    ws.append([str(k), dd.strftime("%d/%m/%Y"), "", f"IFT/PB{k}/BHARATPE SETTLEMENT/", f"{credit}", "CR", ""])
    # the website day = 40% of yesterday's batch + 60% of today's: same money, different cut-off
    prev = Decimal(10000 + (k - 1) * 100) if k > 1 else Decimal(0)
for k in range(0, 20):
    dd = base + timedelta(days=k)
    a = (Decimal(10000 + (k + 1) * 100) * Decimal("0.6") + Decimal(10000 + (k + 2) * 100) * Decimal("0.4")).quantize(Decimal("0.01"))
    sql("INSERT INTO pump.days (business_date) VALUES (%s) ON CONFLICT DO NOTHING", (dd,))
    sql("INSERT INTO pump.day_collections (business_date, mode_id, amount) VALUES (%s,%s,%s) ON CONFLICT (business_date, mode_id) DO UPDATE SET amount=EXCLUDED.amount", (dd, ou, a))
buf = io.BytesIO(); wb.save(buf); buf.seek(0)
o.post("/bank/account", {"name": "UPI account", "acc_last4": "5555"})
ua = one("SELECT id FROM pump.bank_accounts WHERE name='UPI account'")
o.post("/bank/upload", {"account_id": ua, "file": (buf, "upi.xlsx")}, content_type="multipart/form-data")
r = o.get(f"/bank?account={ua}&start={base.isoformat()}&end={T.isoformat()}")
txt = r.get_data(as_text=True)
check("Other UPI" in txt and "only the first / last day being split" in txt, "cut-across batches: OK on running totals")
d9 = base + timedelta(days=9)
sql("UPDATE pump.day_collections SET amount = amount + 25000 WHERE mode_id=%s AND business_date=%s", (ou, d9))
r = o.get(f"/bank?account={ua}&start={base.isoformat()}&end={T.isoformat()}")
check(has(r, "less than the website") and has(r, "₹25,"), "₹25,000 missing from the bank is found")

print("Reports")
r = o.get(f"/gst-vat?start={Y.isoformat()}&end={T.isoformat()}")
check(r.status_code == 200, "GST & VAT page")
check(o.get(f"/gst-vat.xlsx?start={Y.isoformat()}&end={T.isoformat()}").status_code == 200, "GST & VAT Excel")
o.post("/gst-vat/rates", {"vat_HSD": "17", f"gst_{lp}": "18", f"hsn_{lp}": "27101980"})
from sfm.views.custom import DATASETS  # noqa
for ds in DATASETS:
    for g in ("", "month"):
        r = o.get(f"/custom-reports?ds={ds}&start={(T - timedelta(days=90)).isoformat()}&end={T.isoformat()}&group={g}")
        check(r.status_code == 200, f"custom report {ds} {g or 'rows'}")
r = o.get(f"/custom-reports?ds=party&group=party&fmt=xlsx&start={Y.isoformat()}&end={T.isoformat()}")
check(r.status_code == 200 and r.data[:2] == b"PK", "custom report Excel")
r = o.get(f"/custom-reports?ds=sales&fmt=csv&start={Y.isoformat()}&end={T.isoformat()}")
check(b"HSD-1" in r.data, "custom report CSV")
o.post("/custom-reports/save", {"name": "Party month", "ds": "party", "cols": ["d", "party", "debit"], "group": "month", "days": "60"})
rid2 = one("SELECT id FROM pump.saved_reports")
r = o.get(f"/custom-reports/{rid2}", follow_redirects=True)
check(r.status_code == 200 and has(r, "Party entries"), "saved report opens")

print("Notifications")
r = o.post("/notifications/test", {"channel": "email", "to": "a@b.c"})
check(has(r, "not set up"), "e-mail test says it is not set up, without crashing")
check(one("SELECT COUNT(*) FROM pump.notify_log WHERE NOT ok") == 1, "failed send logged")

print("The whole day adds up")
t, rs = day(Y)
labels = [x["label"] for x in t["other_lines"]]
want = (-1000 + 1200 - 500 + 200 - Decimal("30.00") - 90000 + 18000)
# vendor −1000, store sale +1200, loan −500 +200, loyalty 120 pts x 0.25 = −30, bowser fill −90,000, bowser cash 200 L x 90 = +18,000
check(t["other_net"] == want, f"other counter lines net {want} (got {t['other_net']}; {labels})")
manual = (t["gross_sale"] - t["credit_total"] - t["digital_total"] + t["payments_drawer"] - t["exp_counter"] - t["staff_cash"]
          + t["other_net"])
check(t["expected_cash"] == manual, "expected cash includes the books")
check(rs[Y]["expected_cash"] == t["expected_cash"], "range summary matches Daily Closing")
r = o.get(D)
check(r.status_code == 200 and has(r, "Ramesh"), "Daily Closing page shows the book lines")
check(o.get(f"{D}/print").status_code == 200, "printable closing")
check(o.get("/books").status_code == 200, "hub")

print("Locked day")
o.post(f"{D}/credit", {f"credit_{pid}": "0"})
sql("UPDATE pump.days SET status='locked' WHERE business_date=%s", (Y,))
r = o.post(f"/vendors/{vid}/pay", {"amount": "10", "pay_mode": "Counter cash", "business_date": Y.isoformat()})
check(has(r, "locked"), "no counter payment on a locked day")
r = o.post(f"/vendors/{vid}/pay", {"amount": "10", "pay_mode": "Bank transfer", "reference": "X1", "business_date": Y.isoformat()})
check(any("saved" in m for _, m in flashes(r)), "a bank payment dated on a locked day is fine (not counter)")
try:
    sql("INSERT INTO pump.hand_loan_txns (loan_id, business_date, kind, amount, counter) VALUES (%s,%s,'given',1,TRUE)", (lid, Y))
    check(False, "database blocks counter rows on a locked day")
except psycopg2.Error as e:
    check("locked" in str(e), "database blocks counter rows on a locked day")
sql("UPDATE pump.days SET status='open' WHERE business_date=%s", (Y,))

print("Cancelling")
r = o.post(f"/purchases/{b[0]}/void", {"reason": "typed wrong"})
check(has(r, "Cancel those first"), "a bill whose load was sold can't be cancelled before the sale")
o.post(f"/tanker-sales/{sid}/void", {"reason": "wrong"})
r = o.post(f"/purchases/{b[0]}/void", {"reason": "typed wrong"})
check(has(r, "be taken back out"), "a bill whose stock was already used can't be cancelled blindly")
o.post("/warehouse/move", {"kind": "purchase", "item_id": item, "location_id": locs["Store room"], "qty": "5"})
o.post("/warehouse/move", {"kind": "purchase", "item": f"l:{lp}", "location_id": locs["Store room"], "qty": "5",
                           "business_date": T.isoformat()})
r = o.post(f"/purchases/{b[0]}/void", {"reason": "typed wrong"})
check(one("SELECT voided FROM pump.purchase_bills WHERE id=%s", (b[0],)), "bill cancelled")
check(one("SELECT SUM(qty) FROM pump.store_moves WHERE NOT voided") == 4, "its store stock went back out")
check(one("SELECT SUM(qty) FROM pump.lube_moves WHERE product_id=%s AND NOT voided", (lp,)) == Decimal("7.00"), "its lube stock went back out")
check(one("SELECT MIN(s) FROM (SELECT SUM(qty) AS s FROM pump.lube_moves WHERE NOT voided GROUP BY location_id) x") >= 0,
      "no place goes below zero")
bs = one("SELECT tanker_sale_id FROM pump.bowser_moves WHERE party_txn_id IS NOT NULL")
o.post(f"/tanker-sales/{bs}/void", {"reason": "x"})
check(one("SELECT voided FROM pump.party_txns WHERE kind='tanker_sale' AND remarks LIKE 'Bowser%%'")
      and one("SELECT voided FROM pump.bowser_moves WHERE tanker_sale_id=%s", (bs,)),
      "cancelling a bowser sale cancels its party entry and gives the litres back to the bowser")

print("Operator")
o.post("/users/new", {"username": "ravi", "full_name": "Ravi", "role": "operator", "password": "Ravi@12345"})
op = U()
op.post("/login", {"username": "ravi", "password": "Ravi@12345"})
op.post("/account/password", {"old_password": "Ravi@12345", "new_password": "Ravi#2026a", "new_password2": "Ravi#2026a"})
for url, code in [("/loyalty", 200), ("/bowser", 200), ("/receipts", 200), ("/books", 200), ("/purchases", 403), ("/bank", 403),
                  ("/notifications", 403), ("/hand-loans", 403)]:
    r = op.get(url)
    check(r.status_code == code, f"operator GET {url} → {r.status_code} (want {code})")

print("Upgrade on a database with locked days")
sql("UPDATE pump.days SET status='locked' WHERE business_date IN (SELECT business_date FROM pump.lube_moves)")
sql("ALTER TABLE pump.lube_moves DISABLE TRIGGER lube_moves_lockguard; UPDATE pump.lube_moves SET location_id=NULL; "
    "ALTER TABLE pump.lube_moves ENABLE TRIGGER lube_moves_lockguard; UPDATE pump.settings SET value='old' WHERE key='schema_version'")
from sfm import db as _db  # noqa
try:
    _db.ensure_schema()
    check(one("SELECT COUNT(*) FROM pump.lube_moves WHERE location_id IS NULL") == 0, "schema upgrade works with locked days")
except Exception as e:
    check(False, f"schema upgrade works with locked days ({e})")

print("\nFAILED:\n" + "\n".join(FAILS) if FAILS else "\nALL OK")
sys.exit(1 if FAILS else 0)
