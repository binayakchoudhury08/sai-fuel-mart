"""Move a whole day to another date — Daily Closing and the Tally workbook together. Against an empty local Postgres:
DATABASE_URL=postgresql://postgres@/sfm?host=/tmp&port=5433 [SFM_BOOK=/path/SFM_Daily_Readings.xlsx] python tests/test_day_move.py
The Tally Excel part runs only when SFM_BOOK (the owner's workbook, with rows up to 1 Nov 2026) is there."""
import io
import os
import sys
import uuid
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import psycopg2

DSN = os.environ["DATABASE_URL"]
if "supabase" in DSN or "render" in DSN:
    sys.exit("Refusing to run tests against a real database. Use an empty local test database.")
c0 = psycopg2.connect(DSN); c0.autocommit = True
c0.cursor().execute("DROP SCHEMA IF EXISTS pump CASCADE")
c0.close()
os.environ["SETUP_CODE"] = "letmein"

from sfm import create_app, db  # noqa
from sfm.services import compute_day, party_balance  # noqa

app = create_app()
FAILS = []
P, R, W = date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2)     # previous day, right date, wrong date
BOOK = os.environ.get("SFM_BOOK", "/home/claude/conv/SFM Converter Studio/SFM_Daily_Readings.xlsx")


def check(ok, msg):
    print(("  ok  " if ok else "  FAIL ") + msg)
    if not ok:
        FAILS.append(msg)


def sql(q, p=None):
    c = psycopg2.connect(DSN); cur = c.cursor(); cur.execute(q, p)
    r = cur.fetchall() if cur.description else None
    c.commit(); c.close()
    return r


o = app.test_client()


def post(url, data=None, **kw):
    with o.session_transaction() as s:
        s["_csrf"] = "t"
    return o.post(url, data={"_csrf": "t", "_ft": uuid.uuid4().hex, **(data or {})}, follow_redirects=True, **kw)


def text(r):
    return r.get_data(as_text=True)


post("/setup", {"setup_code": "letmein", "username": "boss", "full_name": "Owner", "password": "Pump@2026x", "password2": "Pump@2026x"})
post("/settings/rates", {"effective_from": "2026-10-01", "rate_MS": "100.00", "rate_HSD": "90.00", "rate_CNG": "80"})
post("/settings/tank", {"name": "MS tank", "fuel_code": "MS", "capacity_l": "15000"})
post("/settings/tank", {"name": "HSD tank", "fuel_code": "HSD", "capacity_l": "20000"})
tanks = dict(sql("SELECT fuel_code, id FROM pump.tanks"))
post("/settings/nozzle", {"name": "MS-1", "machine_no": "1", "fuel_code": "MS", "tank_id": tanks["MS"], "sort": 1})
post("/settings/nozzle", {"name": "HSD-1", "machine_no": "1", "fuel_code": "HSD", "tank_id": tanks["HSD"], "sort": 2})
noz = dict(sql("SELECT name, id FROM pump.nozzles"))
post("/parties/new", {"name": "SVT Logistics", "opening_balance": "0", "opening_date": "2026-10-01", "credit_limit": "0"})
pid = sql("SELECT id FROM pump.parties WHERE name='SVT Logistics'")[0][0]
post("/parties/new", {"name": "BT Transport", "opening_balance": "0", "opening_date": "2026-10-01", "credit_limit": "0"})
bt = sql("SELECT id FROM pump.parties WHERE name='BT Transport'")[0][0]
post("/lube/product", {"name": "Servo 4T 1L", "unit": "pcs", "sale_rate": "350", "opening_stock": "10", "reorder_level": "3"})
lp = sql("SELECT id FROM pump.lube_products")[0][0]
mode = sql("SELECT id FROM pump.collection_modes WHERE name='PhonePe'")[0][0]

print("31 Oct (the day before) and 2 Nov (entered on the wrong date)")
post(f"/day/{P}/readings", {f"opening_{noz['MS-1']}": "1000", f"closing_{noz['MS-1']}": "1500",
                            f"opening_{noz['HSD-1']}": "2000", f"closing_{noz['HSD-1']}": "2800"})
post(f"/day/{W}/readings", {f"closing_{noz['MS-1']}": "1900", f"testing_{noz['MS-1']}": "5", f"closing_{noz['HSD-1']}": "3500"})
check(sql("SELECT COUNT(*) FROM pump.nozzle_readings WHERE business_date=%s", (W,))[0][0] == 2, "2 Nov readings saved")
# as on the live site: the slips were entered on the right date (1 Nov), the closing on the wrong one (2 Nov)
sql("""INSERT INTO pump.party_txns (party_id, business_date, kind, fuel_code, qty, rate, debit, sl_no) VALUES (%s,%s,'fuel','HSD',100,90,9000,1);
       INSERT INTO pump.party_txns (party_id, business_date, kind, fuel_code, qty, rate, debit, sl_no) VALUES (%s,%s,'fuel','HSD',20,90,1800,1);
       INSERT INTO pump.day_credit (business_date, party_id, amount) VALUES (%s,%s,1800);
       INSERT INTO pump.tank_dips (business_date, tank_id, volume_l) VALUES (%s,%s,5000), (%s,%s,4800), (%s,%s,9000);
       INSERT INTO pump.days (business_date, notes) VALUES ('2026-11-01', 'slips entered');
       INSERT INTO pump.party_txns (party_id, business_date, kind, credit, pay_mode, receipt_no) VALUES (%s,%s,'payment',5000,'Cash','R-M1');
       INSERT INTO pump.day_credit (business_date, party_id, amount) VALUES (%s,%s,9000);
       INSERT INTO pump.expenses (business_date, category, description, amount) VALUES (%s,'Staff welfare','Tea',300);
       INSERT INTO pump.lube_moves (product_id, business_date, kind, qty, rate, amount, pay_mode) VALUES (%s,%s,'sale',-2,350,700,'Cash');
       INSERT INTO pump.day_collections (business_date, mode_id, amount) VALUES (%s,%s,20000);
       UPDATE pump.days SET counted_cash=50000, notes='typed on 2 Nov by mistake' WHERE business_date=%s""",
    (pid, R, bt, W, W, bt, R, tanks["MS"], W, tanks["MS"], W, tanks["HSD"], pid, W, W, pid, W, lp, W, W, mode, W))
with app.app_context(), db.tx() as cur:
    before = compute_day(cur, W); bal = party_balance(cur, pid)
check(not before["recon_ok"], "2 Nov: SVT credit total 9000 but its slip is on 1 Nov (same as the live site)")
sql("UPDATE pump.days SET status='locked', locked_by='boss', locked_at=NOW() WHERE business_date=%s", (W,))
rows_w = sql("SELECT (SELECT COUNT(*) FROM pump.party_txns WHERE business_date IN (%s,%s)), (SELECT COUNT(*) FROM pump.lube_moves WHERE business_date=%s)", (W, R, W))[0]

print("Refused — nothing moves")
r = post(f"/day/{W}/move", {"to": P.isoformat(), "closing": "1"})
check("already has its own Daily Closing" in text(r) and "meter readings" in text(r), "31 Oct already has a closing → refused")
r = post(f"/day/{W}/move", {"to": "2026-10-30", "closing": "1"})
check("between" in text(r), "31 Oct lies between 2 Nov and 30 Oct → refused")
r = post(f"/day/{W}/move", {"to": "2099-01-01", "closing": "1"})
check("future" in text(r), "future date → refused")
r = post(f"/day/{W}/move", {"to": R.isoformat()})
check("Tick" in text(r), "neither Daily Closing nor Tally Excel ticked → refused")
check(sql("SELECT COUNT(*) FROM pump.nozzle_readings WHERE business_date=%s", (W,))[0][0] == 2
      and sql("SELECT status FROM pump.days WHERE business_date=%s", (W,))[0][0] == "locked", "2 Nov untouched, still locked")

have_book = os.path.exists(BOOK)
if have_book:
    import openpyxl
    from sfm.tally_book import rows_for, SALES, LUBE, PAYMENT, RECEIPT, METER
    SH = list(SALES.values()) + [LUBE, PAYMENT, RECEIPT, METER]

    def book():
        return openpyxl.load_workbook(io.BytesIO(bytes(sql("SELECT data FROM pump.tally_books ORDER BY id DESC LIMIT 1")[0][0])), data_only=True)

    def per_day(wb, d):
        return {sh: len(rows_for(wb[sh], d)) for sh in SH}

    with open(BOOK, "rb") as f:
        post("/tally/upload", {"book": (f, "SFM_Daily_Readings.xlsx")}, content_type="multipart/form-data")
    orig = per_day(book(), R)
    print("Tally Excel: the workbook's 1 Nov moved to 2 Nov first (the same mistake as in Daily Closing)")
    r = post(f"/day/{R}/move", {"to": W.isoformat(), "tally": "1", "next": "tally"})
    check(per_day(book(), W) == orig and not any(per_day(book(), R).values()), f"workbook 1 Nov → 2 Nov ({sum(orig.values())} rows)")
    sql("UPDATE pump.tally_books SET data = (SELECT data FROM pump.tally_books ORDER BY id LIMIT 1) WHERE id = (SELECT MAX(id) FROM pump.tally_books)")
    n_versions = sql("SELECT COUNT(*) FROM pump.tally_books")[0][0]
    print("One part refused → the other does not move either")
    r = post(f"/day/{W}/move", {"to": R.isoformat(), "closing": "1", "tally": "1"})
    check("Tally Excel already has" in text(r), "workbook still has 1 Nov rows → refused")
    check(sql("SELECT COUNT(*) FROM pump.nozzle_readings WHERE business_date=%s", (W,))[0][0] == 2
          and sql("SELECT COUNT(*) FROM pump.tally_books")[0][0] == n_versions, "Daily Closing not moved, no workbook version saved")
    post(f"/day/{R}/move", {"to": W.isoformat(), "tally": "1"})

print("Move 2 Nov → 1 Nov" + (" (Daily Closing + Tally Excel)" if have_book else " (Daily Closing)"))
r = post(f"/day/{W}/move", {"to": R.isoformat(), "closing": "1", **({"tally": "1"} if have_book else {})})
check("Moved 02/11/2026 → 01/11/2026" in text(r), "moved: " + (text(r).split("Moved 02/11/2026", 1)[-1][:160].strip() if "Moved" in text(r) else ""))
left = sql("""SELECT (SELECT COUNT(*) FROM pump.nozzle_readings WHERE business_date=%(d)s) + (SELECT COUNT(*) FROM pump.party_txns WHERE business_date=%(d)s)
              + (SELECT COUNT(*) FROM pump.expenses WHERE business_date=%(d)s) + (SELECT COUNT(*) FROM pump.lube_moves WHERE business_date=%(d)s)
              + (SELECT COUNT(*) FROM pump.day_credit WHERE business_date=%(d)s) + (SELECT COUNT(*) FROM pump.day_collections WHERE business_date=%(d)s)
              + (SELECT COUNT(*) FROM pump.days WHERE business_date=%(d)s)""", {"d": W})[0][0]
check(left == 0, "2 Nov has no closing left (readings, slips, payments, credit, expenses, lube, collections, the day itself)")
with app.app_context(), db.tx() as cur:
    after = compute_day(cur, R)
    nb = party_balance(cur, pid)
    check(nb == bal - 9000, f"SVT Logistics: the 9000 counted twice (2 Nov closing + 1 Nov slip) is now once ({bal} → {nb})")
check(after["status"] == "locked" and after["counted_cash"] == before["counted_cash"] and after["day"]["notes"] == "slips entered\ntyped on 2 Nov by mistake",
      "1 Nov is locked with the same cash count and notes")
check((after["fuel_total"], after["gross_sale"], after["expected_cash"], after["difference"], after["credit_total"])
      == (before["fuel_total"], before["gross_sale"], before["expected_cash"], before["difference"], before["credit_total"]),
      f"1 Nov totals = what 2 Nov showed (sale ₹{after['gross_sale']}, expected cash ₹{after['expected_cash']})")
check(not any("does not match previous" in w for w in after["warnings"]), "1 Nov openings follow 31 Oct closings")
check(after["recon_ok"], "1 Nov: credit totals now match the slips (SVT 9000, BT 1800)")
check(sorted(sql("SELECT sl_no FROM pump.party_txns WHERE business_date=%s AND kind='fuel'", (R,))) == [(1,), (2,)],
      "moved BT slip numbered SL 2 after 1 Nov's own SL 1")
check(sql("SELECT tank_id FROM pump.tank_dips WHERE business_date=%s ORDER BY tank_id", (R,)) == sorted([(tanks["MS"],), (tanks["HSD"],)])
      and sql("SELECT tank_id, volume_l FROM pump.tank_dips WHERE business_date=%s", (W,)) == [(tanks["MS"], 4800)],
      "tank dips: HSD dip moved; MS was already dipped on 1 Nov, so 2 Nov's MS dip stays on 2 Nov")
check(sql("SELECT (SELECT COUNT(*) FROM pump.party_txns WHERE business_date=%s), (SELECT COUNT(*) FROM pump.lube_moves WHERE business_date=%s)", (R, R))[0] == rows_w,
      "same slip / payment / lube rows (ids kept)")
check(sql("SELECT COUNT(*) FROM pump.audit_log WHERE summary LIKE 'Day moved 02/11/2026 → 01/11/2026%%'")[0][0] == 1, "audit log: the move is recorded")
if have_book:
    check(per_day(book(), R) == orig and not any(per_day(book(), W).values()), "workbook: 1 Nov has its rows back, 2 Nov empty")
r = o.get(f"/day/{R}")
check("Move this whole day" in text(r), "owner sees ‘Move this whole day’ on Daily Closing")
if have_book:
    check("to another date" in text(o.get(f"/tally?d={R}")), "owner sees ‘Move … to another date’ on Tally Excel")

print()
print("FAILED:" if FAILS else "ALL DAY-MOVE CHECKS PASSED", len(FAILS) or "")
for f in FAILS:
    print(" -", f)
sys.exit(1 if FAILS else 0)
