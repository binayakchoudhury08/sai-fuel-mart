"""Move a whole day to another date (owner, 11 Dec): a day's closing entered on the wrong date — e.g. 9 Dec's
books saved as 10 Dec — is moved to the right date in Daily Closing and in the Tally workbook, and the wrong date is
left empty. Nothing is copied: the same rows get the new date, so ids, slips, receipts and the audit trail stay.

The target date may already have entries made on the right date (credit slips, payments, tank dips…): the moved day
joins them. Only a second closing on the target (meter readings, digital collections, credit totals, cash count)
stops the move."""

# The closing itself: the target date must have none of these (one per nozzle / mode / party per day).
CLOSING = {"nozzle_readings": "meter readings", "day_collections": "digital collections", "day_credit": "credit totals"}
# Entries that simply join the target date's entries.
JOIN = {
    "expenses": "expenses", "party_txns": "party entries (credit slips / payments)", "lube_moves": "lube entries",
    "staff_payments": "staff payments", "fuel_receipts": "tanker receipts",
    "proofs": "proofs", "closing_scans": "closing scans", "scan_batches": "bill scans",
}


def counts(cur, d):
    out = {}
    for t, label in {**CLOSING, **JOIN, "tank_dips": "tank dips"}.items():
        cur.execute(f"SELECT COUNT(*) AS n FROM {t} WHERE business_date=%s", (d,))
        n = cur.fetchone()["n"]
        if n:
            out[label] = n
    return out


def move_closing(cur, src, dst):
    """Every Daily Closing row of src → dst (inside the caller's transaction). → {what: rows moved}.
    Refused when dst already has a closing, or when meter readings lie between the two dates (each reading's opening
    is the previous day's closing, so a day can only move next to its neighbours)."""
    from .util import UserError
    if src == dst:
        raise UserError("Pick a different date to move to.")
    for d in sorted((src, dst)):                         # same order every time: two moves never deadlock
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"day:{d.isoformat()}",))
    cur.execute("SELECT * FROM days WHERE business_date=%s FOR UPDATE", (dst,))
    target = cur.fetchone()
    there = {label: n for label, n in counts(cur, dst).items() if label in CLOSING.values()}
    if target and target["status"] == "locked":
        there["locked day"] = 1
    elif target and (target["counted_cash"] is not None or target["is_legacy"]):
        there["cash count"] = 1
    if there:
        raise UserError(f"{dst:%d/%m/%Y} already has its own Daily Closing ("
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
    status = day["status"] if day else "open"
    if day:
        # the locked-day guard checks both dates: open both while the rows move, then give the day its status back
        cur.execute("UPDATE days SET status='open' WHERE business_date=%s", (src,))
        if target:                                       # an open day on dst (slips only): it takes src's closing
            notes = "\n".join(x for x in ((target["notes"] or "").strip(), (day["notes"] or "").strip()) if x)
            cur.execute("""UPDATE days SET counted_cash=%s, denominations=%s, notes=%s, snapshot=%s, is_legacy=%s,
                                  legacy_totals=%s, submitted_by=%s, submitted_at=%s, locked_by=%s, locked_at=%s, updated_at=NOW()
                           WHERE business_date=%s""",
                        (day["counted_cash"], _json(day["denominations"]), notes, _json(day["snapshot"]), day["is_legacy"],
                         _json(day["legacy_totals"]), day["submitted_by"], day["submitted_at"], day["locked_by"],
                         day["locked_at"], dst))
            cur.execute("DELETE FROM days WHERE business_date=%s", (src,))
        else:
            cur.execute("UPDATE days SET business_date=%s, updated_at=NOW() WHERE business_date=%s", (dst, src))
    # slips are numbered per day: the moved ones continue after the target day's own
    cur.execute("SELECT COALESCE(MAX(sl_no), 0) AS n FROM party_txns WHERE business_date=%s", (dst,))
    cur.execute("UPDATE party_txns SET sl_no = sl_no + %s WHERE business_date=%s AND sl_no IS NOT NULL", (cur.fetchone()["n"], src))
    for t in list(CLOSING) + list(JOIN):
        cur.execute(f"UPDATE {t} SET business_date=%s WHERE business_date=%s", (dst, src))
    # one dip per tank per day: a tank already dipped on dst keeps that dip; src's dip of it stays where it is
    cur.execute("""UPDATE tank_dips s SET business_date=%s WHERE s.business_date=%s
                   AND NOT EXISTS (SELECT 1 FROM tank_dips t WHERE t.business_date=%s AND t.tank_id=s.tank_id)""", (dst, src, dst))
    cur.execute("SELECT COUNT(*) AS n FROM tank_dips WHERE business_date=%s", (src,))
    kept = cur.fetchone()["n"]
    if kept:
        moved["tank dips"] = moved.get("tank dips", 0) - kept
        if not moved["tank dips"]:
            del moved["tank dips"]
        moved[f"tank dips kept on {src:%d/%m} ({dst:%d/%m} has its own)"] = kept
    if status != "open":
        cur.execute("UPDATE days SET status=%s WHERE business_date=%s", (status, dst))
    return moved


def _json(v):
    import json
    return json.dumps(v) if v is not None else None
