"""Move a whole day to another date (owner, 11 Dec): a day's closing entered on the wrong date — e.g. 9 Dec's
books saved as 10 Dec — is moved to the right date in Daily Closing and in the Tally workbook, and the wrong date is
left empty. Nothing is copied: the same rows get the new date, so ids, slips, receipts and the audit trail stay."""

# Tables whose rows belong to a day. The target date must have none of the BLOCKING ones.
BLOCKING = {
    "nozzle_readings": "meter readings", "day_collections": "digital collections", "expenses": "expenses",
    "party_txns": "party entries (credit slips / payments)", "lube_moves": "lube entries",
    "staff_payments": "staff payments", "day_credit": "credit totals", "tank_dips": "tank dips",
    "fuel_receipts": "tanker receipts",
}
FOLLOW = {"proofs": "proofs", "closing_scans": "closing scans", "scan_batches": "bill scans"}


def counts(cur, d):
    out = {}
    for t, label in {**BLOCKING, **FOLLOW}.items():
        cur.execute(f"SELECT COUNT(*) AS n FROM {t} WHERE business_date=%s", (d,))
        n = cur.fetchone()["n"]
        if n:
            out[label] = n
    return out


def move_closing(cur, src, dst):
    """Every Daily Closing row of src → dst (inside the caller's transaction). → {what: rows moved}.
    Refused when dst already has a day, or when meter readings lie between the two dates (each reading's opening
    is the previous day's closing, so a day can only move next to its neighbours)."""
    from .util import UserError
    if src == dst:
        raise UserError("Pick a different date to move to.")
    for d in sorted((src, dst)):                         # same order every time: two moves never deadlock
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"day:{d.isoformat()}",))
    cur.execute("SELECT * FROM days WHERE business_date=%s FOR UPDATE", (dst,))
    target = cur.fetchone()
    there = {label: n for label, n in counts(cur, dst).items() if label in BLOCKING.values()}
    if target and (target["status"] != "open" or target["counted_cash"] is not None or target["is_legacy"]
                   or (target["notes"] or "").strip()):
        there["day (cash count / status)"] = 1
    if there:
        raise UserError(f"Daily Closing of {dst:%d/%m/%Y} is not empty ("
                        + ", ".join(f"{n} {k}" for k, n in there.items()) + "). Nothing moved.")
    cur.execute("""SELECT MIN(business_date) AS a, MAX(business_date) AS b FROM nozzle_readings
                   WHERE business_date > %s AND business_date < %s""", (min(src, dst), max(src, dst)))
    gap = cur.fetchone()
    if gap["a"]:
        raise UserError(f"Meter readings exist on {gap['a']:%d/%m/%Y}" + (f"–{gap['b']:%d/%m/%Y}" if gap["b"] != gap["a"] else "")
                        + f", between {src:%d/%m/%Y} and {dst:%d/%m/%Y}. A day can only move next to its neighbours. Nothing moved.")
    cur.execute("SELECT * FROM days WHERE business_date=%s FOR UPDATE", (src,))
    day = cur.fetchone()
    moved = counts(cur, src)
    if not day and not moved:
        raise UserError(f"Daily Closing has nothing on {src:%d/%m/%Y}.")
    if target:
        cur.execute("DELETE FROM days WHERE business_date=%s", (dst,))      # an empty, open day row
    if day:
        # the locked-day guard checks both dates: open the day while its rows move, then give it its status back
        cur.execute("UPDATE days SET status='open', business_date=%s, updated_at=NOW() WHERE business_date=%s", (dst, src))
    for t in list(BLOCKING) + list(FOLLOW):
        cur.execute(f"UPDATE {t} SET business_date=%s WHERE business_date=%s", (dst, src))
    if day and day["status"] != "open":
        cur.execute("UPDATE days SET status=%s WHERE business_date=%s", (day["status"], dst))
    return moved
