"""Small helpers shared by the accounts & stock book pages."""
from datetime import timedelta

from flask import redirect, request

from ..util import parse_date, today


def go_back(default):
    back = request.form.get("_back") or request.args.get("_back")
    if back and back.startswith("/") and not back.startswith("//"):
        return redirect(back)
    return redirect(default)


def period(default_days=30):
    """?start=&end= (or ?preset=month|last_month|fy) → (start, end)."""
    t = today()
    p = request.args.get("preset") or ""
    if p == "month":
        return t.replace(day=1), t
    if p == "last_month":
        e = t.replace(day=1) - timedelta(days=1)
        return e.replace(day=1), e
    if p == "fy":
        y = t.year if t.month >= 4 else t.year - 1
        return t.replace(year=y, month=4, day=1), t
    end = parse_date(request.args.get("end") or t.isoformat(), "End date")
    start = parse_date(request.args.get("start") or (end - timedelta(days=default_days)).isoformat(), "Start date")
    if start > end:
        start, end = end, start
    return start, end


def int_arg(name, src=None):
    try:
        return int((src or request.form).get(name) or 0)
    except (TypeError, ValueError):
        return 0
