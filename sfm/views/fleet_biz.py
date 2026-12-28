"""FleetPump business hub: owner accounts (one pump, or several pumps under one owner), owner logins made only when
every pump is live, licence renewal codes, invoices (with or without GST), management and updates."""
import calendar
import json
import os
import re
import secrets
import time
from datetime import date, timedelta

import requests
from flask import abort, flash, redirect, render_template, request, url_for

from .. import db, launch
from ..fleet import _get, _put
from ..secretbox import open_, seal
from ..security import audit, check_pw, claim_form_token, current_user, hash_pw, login_required
from ..util import UserError
from .fleet import _master_only, _pump, _repo, bp


# ------------------------------------------------------------------ helpers
def _clean(v, n=200):
    return re.sub(r"\s+", " ", (v or "").strip())[:n]


def _owner(cur, oid):
    cur.execute("SELECT * FROM fleet_owners WHERE id=%s", (oid,))
    o = cur.fetchone()
    if not o:
        abort(404)
    return o


def _owner_pumps(cur, oid):
    cur.execute("SELECT * FROM fleet_pumps WHERE owner_id=%s ORDER BY id", (oid,))
    return cur.fetchall()


def add_months(d, months):
    y, m = divmod(d.month - 1 + months, 12)
    return date(d.year + y, m + 1, min(d.day, calendar.monthrange(d.year + y, m + 1)[1]))


def extend_licence(cur, p, months):
    start = max(p["valid_until"] or date.today(), date.today())
    new = add_months(start, months)
    cur.execute("UPDATE fleet_pumps SET valid_until=%s, status='active' WHERE id=%s", (new, p["id"]))
    return new


def _password(name):
    word = (re.sub(r"[^A-Za-z]", "", name or "") or "Pump")[:6].capitalize()
    return f"{word}@{secrets.randbelow(9000) + 1000}{secrets.choice('abcdefghjkmnpqrstuvwxyz')}{secrets.choice('ABCDEFGHJKMNPQRSTUVWXYZ')}"


def _free_username(cur, base, keep=""):
    user, n = base, 1
    while True:
        cur.execute("SELECT 1 FROM users WHERE username=%s AND username<>%s", (user, keep))
        if not cur.fetchone():
            return user
        n += 1
        user = f"{base}{n}"


def make_owner(cur, kind, name, phone="", email="", area="", address="", gstin="", planned=1, notes=""):
    cur.execute("""INSERT INTO fleet_owners (kind, name, phone, email, area, address, gstin, planned, notes)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                (kind, name, phone, email, area, address, gstin.upper()[:15], max(1, int(planned or 1)), notes))
    return cur.fetchone()["id"]


def attach_new_pump(cur, pid, form):
    """Called by Generate: the pump joins the owner chosen (several-pump owner) or gets its own single owner."""
    oid = form.get("owner_id")
    if oid and str(oid).isdigit():
        o = _owner(cur, int(oid))
        cur.execute("UPDATE fleet_pumps SET owner_id=%s WHERE id=%s", (o["id"], pid))
        return o["id"]
    p = _pump(cur, pid)
    oid = make_owner(cur, "single", p["owner_name"] or p["name"], p["owner_phone"], "", p["place"], p["address"], p["gstin"])
    cur.execute("UPDATE fleet_pumps SET owner_id=%s WHERE id=%s", (oid, pid))
    return oid


def readiness(pumps, o):
    """The owner's login is made only when every pump has its Vercel link (the site address) filled in."""
    missing = [p["name"] for p in pumps if not p["last_url"]]
    if not pumps:
        return False, "Add the first pump."
    if missing:
        return False, "Paste the Vercel link of: " + ", ".join(missing)
    if o["kind"] == "multi" and len(pumps) < o["planned"]:
        return True, f"{len(pumps)} of {o['planned']} planned pumps added — you can make the login now and add the rest later."
    return True, ""


def owner_login(cur, oid, reset=False):
    """Single owner → username from the pump name; several pumps → from the owner's name. The same login opens
    FleetPump (all their pumps) and, the first time, each pump system (bootstrap)."""
    o = _owner(cur, oid)
    pumps = _owner_pumps(cur, oid)
    ok, why = readiness(pumps, o)
    if not ok:
        raise UserError("Not yet: " + why)
    base = launch.slug(pumps[0]["name"] if o["kind"] == "single" else o["name"])[:20]
    user = o["username"] or _free_username(cur, base)
    pw = _password(pumps[0]["name"] if o["kind"] == "single" else o["name"])
    h = hash_pw(pw)
    cur.execute("SELECT id FROM users WHERE username=%s", (user,))
    r = cur.fetchone()
    full = o["name"] + (" (owner)" if o["kind"] == "single" else " (owner, several pumps)")
    if r:
        cur.execute("""UPDATE users SET password_hash=%s, active=TRUE, fleet_owner_id=%s, fleet_pump_id=NULL, full_name=%s,
                       failed_attempts=0, locked_until=NULL, must_change_pw=FALSE WHERE id=%s""", (h, oid, full, r["id"]))
    else:
        cur.execute("""INSERT INTO users (username, full_name, password_hash, role, fleet_owner_id)
                       VALUES (%s,%s,%s,'operator',%s)""", (user, full, h, oid))
    cur.execute("UPDATE fleet_owners SET username=%s, pw_hash=%s, pw_enc=%s, login_at=NOW() WHERE id=%s",
                (user, h, seal(pw), oid))
    cur.execute("""UPDATE fleet_pumps SET owner_username=%s, owner_pw_hash=%s, owner_pw_enc=%s WHERE owner_id=%s""",
                (user, h, seal(pw), oid))
    return user, pw


def make_renewal_code(cur, p, months, invoice_id=None):
    code = "RNW-" + "-".join(secrets.token_hex(2).upper() for _ in range(3))
    cur.execute("""INSERT INTO fleet_renewals (pump_id, months, code_hash, code_hint, invoice_id, created_by)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                (p["id"], months, hash_pw(code), seal(code), invoice_id, current_user()["username"]))
    return code


def _renewals(cur, pump_ids):
    if not pump_ids:
        return []
    cur.execute("""SELECT r.*, p.name AS pump FROM fleet_renewals r JOIN fleet_pumps p ON p.id=r.pump_id
                   WHERE r.pump_id = ANY(%s) ORDER BY r.id DESC LIMIT 40""", (list(pump_ids),))
    rows = cur.fetchall()
    for r in rows:
        r["code"] = open_(r["code_hint"], "") if not r["used_at"] else ""
    return rows


# ------------------------------------------------------------------ owners: management
@bp.route("/fleet/owners")
@login_required("owner")
def owners():
    _master_only()
    with db.tx() as cur:
        cur.execute("""SELECT o.*, COUNT(p.id) AS pumps, MIN(p.valid_until) AS first_end,
                              COUNT(p.id) FILTER (WHERE p.last_url <> '') AS live,
                              COALESCE((SELECT SUM(total - paid) FROM fleet_invoices i
                                        WHERE i.owner_id=o.id AND i.status IN ('unpaid','part')), 0) AS due
                       FROM fleet_owners o LEFT JOIN fleet_pumps p ON p.owner_id=o.id
                       GROUP BY o.id ORDER BY o.kind DESC, o.name""")
        rows = cur.fetchall()
        cur.execute("SELECT * FROM fleet_pumps ORDER BY owner_id NULLS FIRST, id")
        pumps = cur.fetchall()
    by = {}
    for p in pumps:
        by.setdefault(p["owner_id"], []).append(p)
    multi = [o for o in rows if o["kind"] == "multi"]
    single = [o for o in rows if o["kind"] == "single"]
    return render_template("fleet/owners.html", multi=multi, single=single, by=by, loose=by.get(None, []),
                           today=date.today(), due=sum(float(o["due"]) for o in rows))


@bp.route("/fleet/owners/new", methods=["GET", "POST"])
@login_required("owner")
def owner_new():
    _master_only()
    if request.method == "GET":
        return render_template("fleet/owner_new.html")
    f = request.form
    name = _clean(f.get("name"), 120)
    if not name:
        raise UserError("Write the owner's name.")
    with db.tx() as cur:
        claim_form_token(cur)
        oid = make_owner(cur, "multi", name, _clean(f.get("phone"), 20), _clean(f.get("email"), 120),
                         _clean(f.get("area"), 200), _clean(f.get("address"), 300), _clean(f.get("gstin"), 15),
                         int(f.get("planned") or 2), _clean(f.get("notes"), 500))
        audit(cur, "create", "fleet_owner", oid, f"Fleet: owner account “{name}” (several pumps)")
    flash(f"Owner “{name}” made. Now the details of pump 1.", "success")
    return redirect(url_for("fleet.new", owner=oid))


@bp.route("/fleet/owners/<int:oid>", methods=["GET", "POST"])
@login_required("owner")
def owner(oid):
    _master_only()
    with db.tx() as cur:
        o = _owner(cur, oid)
        if request.method == "POST":
            claim_form_token(cur)
            f = request.form
            cur.execute("""UPDATE fleet_owners SET name=%s, phone=%s, email=%s, area=%s, address=%s, gstin=%s,
                           planned=%s, notes=%s, kind=%s WHERE id=%s""",
                        (_clean(f.get("name"), 120) or o["name"], _clean(f.get("phone"), 20), _clean(f.get("email"), 120),
                         _clean(f.get("area"), 200), _clean(f.get("address"), 300), _clean(f.get("gstin"), 15).upper(),
                         max(1, int(f.get("planned") or 1)), _clean(f.get("notes"), 500),
                         "multi" if f.get("kind") == "multi" else "single", oid))
            audit(cur, "update", "fleet_owner", oid, f"Fleet: owner “{o['name']}” saved")
            flash("Saved.", "success")
            return redirect(url_for("fleet.owner", oid=oid))
        pumps = _owner_pumps(cur, oid)
        ok, why = readiness(pumps, o)
        cur.execute("SELECT * FROM fleet_invoices WHERE owner_id=%s ORDER BY id DESC", (oid,))
        invoices = cur.fetchall()
        ren = _renewals(cur, [p["id"] for p in pumps])
    return render_template("fleet/owner.html", o=o, pumps=pumps, ready=ok, why=why, invoices=invoices, renewals=ren,
                           pw=open_(o["pw_enc"], ""), master_url=request.host_url.rstrip("/"), today=date.today())


@bp.route("/fleet/owners/<int:oid>/login", methods=["POST"])
@login_required("owner")
def owner_make_login(oid):
    _master_only()
    with db.tx() as cur:
        claim_form_token(cur)
        user, pw = owner_login(cur, oid)
        audit(cur, "update", "fleet_owner", oid, f"Fleet: owner login {user} made")
    flash(f"Owner login ready — username {user}, password {pw}. Send it from this page.", "success")
    return redirect(url_for("fleet.owner", oid=oid) + "#login")


@bp.route("/fleet/pump/<int:pid>/make-owner", methods=["POST"])
@login_required("owner")
def pump_make_owner(pid):
    """An older pump (e.g. Sai Fuel Mart) without an owner account → its own single owner, or join an owner."""
    _master_only()
    with db.tx() as cur:
        claim_form_token(cur)
        p = _pump(cur, pid)
        join = request.form.get("owner_id")
        if join and join.isdigit():
            o = _owner(cur, int(join))
            cur.execute("UPDATE fleet_pumps SET owner_id=%s WHERE id=%s", (o["id"], pid))
            if o["kind"] == "single":
                cur.execute("UPDATE fleet_owners SET kind='multi', planned=GREATEST(planned, 2) WHERE id=%s", (o["id"],))
            oid = o["id"]
        else:
            oid = attach_new_pump(cur, pid, {})
        audit(cur, "update", "fleet_pump", pid, f"Fleet: “{p['name']}” linked to owner account #{oid}")
    return redirect(url_for("fleet.owner", oid=oid))


# ------------------------------------------------------------------ licence renewal codes
@bp.route("/fleet/<int:pid>/renewal-code", methods=["POST"])
@login_required("owner")
def renewal_code(pid):
    _master_only()
    months = max(1, min(60, int(request.form.get("months") or 12)))
    with db.tx() as cur:
        claim_form_token(cur)
        p = _pump(cur, pid)
        code = make_renewal_code(cur, p, months)
        audit(cur, "create", "fleet_pump", pid, f"Fleet: renewal code ({months} months) made for “{p['name']}”")
    flash(f"Renewal code for {p['name']} ({months} months): {code} — with licence key {p['licence_key']}. "
          "The owner pastes both in FleetPump → My pumps → Renew.", "success")
    back = request.form.get("back") or url_for("fleet.pump", pid=pid)
    return redirect(back if back.startswith("/") else url_for("fleet.pump", pid=pid))


def owner_renew(cur, owner_id, pump_ids, licence_key, code):
    """The owner pastes the licence key + renewal code → that pump's licence extends. One use per code."""
    key = re.sub(r"\s+", "", licence_key or "").upper()
    code = re.sub(r"\s+", "", code or "").upper()
    cur.execute("SELECT * FROM fleet_pumps WHERE licence_key=%s", (key,))
    p = cur.fetchone()
    if not p or (p["id"] not in pump_ids):
        raise UserError("That licence key is not one of your pumps. Copy it exactly from the licence kit.")
    cur.execute("SELECT * FROM fleet_renewals WHERE pump_id=%s AND used_at IS NULL ORDER BY id DESC LIMIT 20", (p["id"],))
    hit = next((r for r in cur.fetchall() if check_pw(r["code_hash"], code)), None)
    if not hit:
        audit(cur, "denied", "fleet_pump", p["id"], f"Fleet: wrong renewal code for “{p['name']}”")
        raise UserError("That renewal code is not right for this pump, or it was already used.")
    new = extend_licence(cur, p, hit["months"])
    cur.execute("UPDATE fleet_renewals SET used_at=NOW(), used_by=%s, new_until=%s WHERE id=%s",
                (current_user()["username"], new, hit["id"]))
    audit(cur, "update", "fleet_pump", p["id"], f"Fleet: “{p['name']}” renewed by the owner ({hit['months']} months) → {new:%d %b %Y}")
    return p, new


# ------------------------------------------------------------------ invoices
def _seller(cur):
    s = _get(cur, "fleet_seller", {}) or {}
    s.setdefault("name", "BR LABS")
    return s


def _fy(d):
    y = d.year if d.month >= 4 else d.year - 1
    return f"{y % 100:02d}-{(y + 1) % 100:02d}"


def _next_number(cur, d):
    prefix = f"FP/{_fy(d)}/"
    cur.execute("SELECT number FROM fleet_invoices WHERE number LIKE %s", (prefix + "%",))
    n = max([int(r["number"].rsplit("/", 1)[-1]) for r in cur.fetchall() if r["number"].rsplit("/", 1)[-1].isdigit()] or [0])
    return f"{prefix}{n + 1:04d}"


def _money(v):
    try:
        return round(float(str(v or "0").replace(",", "").replace("₹", "").strip() or 0), 2)
    except ValueError:
        raise UserError(f"“{v}” is not an amount.")


def compute(lines, gst_mode, gst_rate):
    sub = disc = 0.0
    out = []
    for ln in lines:
        qty = _money(ln.get("qty") or 1)
        rate = _money(ln.get("rate"))
        d = _money(ln.get("discount"))
        amt = round(qty * rate, 2)
        if d > amt:
            raise UserError(f"Discount on “{ln.get('desc')}” is more than its amount.")
        sub += amt
        disc += d
        out.append({"desc": ln.get("desc", "")[:200], "pump_id": ln.get("pump_id"), "qty": qty, "rate": rate,
                    "discount": d, "amount": round(amt - d, 2), "hsn": (ln.get("hsn") or "")[:12]})
    taxable = round(sub - disc, 2)
    rate = _money(gst_rate) if gst_mode in ("cgst_sgst", "igst") else 0.0
    gst = round(taxable * rate / 100, 2)
    return out, round(sub, 2), round(disc, 2), taxable, rate, gst, round(taxable + gst, 2)


def words(n):
    """Indian-style amount in words: 47,200.50 → Forty Seven Thousand Two Hundred Rupees and Fifty Paise Only."""
    ones = ("Zero One Two Three Four Five Six Seven Eight Nine Ten Eleven Twelve Thirteen Fourteen Fifteen Sixteen "
            "Seventeen Eighteen Nineteen").split()
    tens = "_ _ Twenty Thirty Forty Fifty Sixty Seventy Eighty Ninety".split()

    def two(x):
        return ones[x] if x < 20 else tens[x // 10] + ("" if x % 10 == 0 else " " + ones[x % 10])

    def three(x):
        h, r = divmod(x, 100)
        return ((ones[h] + " Hundred" + (" " if r else "")) if h else "") + (two(r) if r else "")

    rupees, paise = int(n), round((n - int(n)) * 100)
    parts, x = [], rupees
    for size, name in ((10 ** 7, "Crore"), (10 ** 5, "Lakh"), (1000, "Thousand")):
        if x >= size:
            q, x = divmod(x, size)
            parts.append((three(q) if q < 1000 else words(q).replace(" Rupees Only", "")) + " " + name)
    if x or not parts:
        parts.append(three(x) if x else ("Zero" if not parts else ""))
    s = " ".join(p for p in parts if p).strip() + " Rupees"
    return s + (f" and {two(paise)} Paise" if paise else "") + " Only"


@bp.route("/fleet/invoices", methods=["GET", "POST"])
@login_required("owner")
def invoices():
    _master_only()
    with db.tx() as cur:
        if request.method == "POST":                      # our own (seller) details
            claim_form_token(cur)
            s = {k: _clean(request.form.get(k), 300) for k in
                 ("name", "address", "phone", "email", "gstin", "state", "upi", "bank", "terms")}
            s["gstin"] = s["gstin"].upper()
            _put(cur, "fleet_seller", s)
            flash("Your billing details are saved.", "success")
            return redirect(url_for("fleet.invoices"))
        cur.execute("""SELECT i.*, o.name AS owner FROM fleet_invoices i LEFT JOIN fleet_owners o ON o.id=i.owner_id
                       ORDER BY i.inv_date DESC, i.id DESC""")
        rows = cur.fetchall()
        seller = _seller(cur)
    live = [r for r in rows if r["status"] != "cancelled"]
    from .fleet_money import signature as _sig
    with db.tx() as cur:
        sig = _sig(cur)
    return render_template("fleet/invoices.html", rows=rows, seller=seller, sig=sig,
                           billed=sum(float(r["total"]) for r in live), got=sum(float(r["paid"]) for r in live),
                           due=sum(float(r["total"] - r["paid"]) for r in live))


@bp.route("/fleet/invoices/new", methods=["GET", "POST"])
@login_required("owner")
def invoice_new():
    _master_only()
    with db.tx() as cur:
        if request.method == "POST":
            claim_form_token(cur)
            f = request.form
            descs, pumps_, qtys, rates, discs, hsns = (f.getlist(k) for k in
                                                       ("l_desc", "l_pump", "l_qty", "l_rate", "l_disc", "l_hsn"))
            lines = [{"desc": _clean(d, 200), "pump_id": int(pp) if pp.isdigit() else None, "qty": q, "rate": r,
                      "discount": dd, "hsn": h} for d, pp, q, r, dd, h in zip(descs, pumps_, qtys, rates, discs, hsns)
                     if _clean(d) and _money(r) > 0]
            if not lines:
                raise UserError("Add at least one line with a price.")
            mode = f.get("gst_mode") if f.get("gst_mode") in ("cgst_sgst", "igst") else "none"
            out, sub, disc, taxable, rate, gst, total = compute(lines, mode, f.get("gst_rate") or 18)
            name = _clean(f.get("bill_name"), 160)
            if not name:
                raise UserError("Write who the bill is for.")
            try:
                d = date.fromisoformat(f.get("inv_date")) if f.get("inv_date") else date.today()
                due = date.fromisoformat(f.get("due_date")) if f.get("due_date") else None
            except ValueError:
                raise UserError("Dates must be real dates.")
            oid = int(f["owner_id"]) if (f.get("owner_id") or "").isdigit() else None
            number = _next_number(cur, d)
            cur.execute("""INSERT INTO fleet_invoices (number, inv_date, due_date, owner_id, bill_to, bill_name, bill_address,
                           bill_phone, bill_gstin, gst_mode, gst_rate, lines, subtotal, discount, taxable, gst_amount, total,
                           renew_months, notes, created_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                           RETURNING id""",
                        (number, d, due, oid, "pump" if f.get("bill_to") == "pump" else "owner", name,
                         _clean(f.get("bill_address"), 300), _clean(f.get("bill_phone"), 20), _clean(f.get("bill_gstin"), 15).upper(),
                         mode, rate, json.dumps(out), sub, disc, taxable, gst, total,
                         max(0, int(f.get("renew_months") or 12)), _clean(f.get("notes"), 600), current_user()["username"]))
            iid = cur.fetchone()["id"]
            audit(cur, "create", "fleet_invoice", iid, f"Fleet: invoice {number} — {name} — ₹{total:,.2f}")
            flash(f"Invoice {number} made.", "success")
            return redirect(url_for("fleet.invoice", iid=iid))
        cur.execute("SELECT * FROM fleet_owners ORDER BY name")
        owners_ = cur.fetchall()
        cur.execute("SELECT id, name, place, address, phone, gstin, owner_name, owner_phone, owner_id, valid_until, licence_key FROM fleet_pumps ORDER BY name")
        pumps = cur.fetchall()
        seller = _seller(cur)
    from .. import fleet_billing as _fb
    with db.tx() as cur:
        _pr = _fb.pricing(cur)
        cur.execute("SELECT * FROM fleet_pumps")
        _rows = {p["id"]: _fb.row(_pr, dict(p)) for p in cur.fetchall()}
    price_opts = _fb.price_options(_pr)
    bill = {pid: {"key": (f"{r['plan']['id']}|{r['phase']}|{r['cycle']}" if r["plan"] else ""), "free": r["state"] == "free",
                  "special": float(r["p"].get("bill_price") or 0), "cycle": r["cycle"], "phase": r["phase"], "months": r["months"],
                  "from": r["period_from"].strftime("%d %b %Y"), "to": r["period_to"].strftime("%d %b %Y"),
                  "special_desc": _fb.line_desc(_pr, r["cycle"], r["phase"])} for pid, r in _rows.items()}
    data = {"prices": {o["key"]: o for o in price_opts}, "bill": bill, "gst_incl": bool(_pr.get("prices_include_gst")),
            "sac": _pr.get("sac") or "998314", "owners": {o["id"]: {"name": o["name"], "address": o["address"] or o["area"], "phone": o["phone"],
                                 "gstin": o["gstin"], "kind": o["kind"]} for o in owners_},
            "pumps": {p["id"]: {"name": p["name"], "address": p["address"] or p["place"], "phone": p["phone"] or p["owner_phone"],
                                "gstin": p["gstin"], "owner_id": p["owner_id"], "owner": p["owner_name"],
                                "until": p["valid_until"].isoformat() if p["valid_until"] else ""} for p in pumps}}
    return render_template("fleet/invoice_form.html", owners=owners_, pumps=pumps, data=data, seller=seller, price_opts=price_opts,
                           pre_owner=request.args.get("owner", type=int), pre_pump=request.args.get("pump", type=int),
                           today=date.today())


@bp.route("/fleet/invoices/<int:iid>", methods=["GET", "POST"])
@login_required("owner")
def invoice(iid):
    _master_only()
    with db.tx() as cur:
        cur.execute("SELECT * FROM fleet_invoices WHERE id=%s", (iid,))
        inv = cur.fetchone()
        if not inv:
            abort(404)
        codes = []
        if request.method == "POST":
            claim_form_token(cur)
            act = request.form.get("act")
            if act == "pay":
                amt = _money(request.form.get("amount"))
                if amt <= 0:
                    raise UserError("Write the amount received.")
                pays = list(inv["payments"] or []) + [{
                    "amount": amt, "date": request.form.get("pay_date") or date.today().isoformat(),
                    "mode": _clean(request.form.get("mode"), 30) or "UPI", "ref": _clean(request.form.get("ref"), 80),
                    "by": current_user()["username"]}]
                paid = round(sum(float(x["amount"]) for x in pays), 2)
                status = "paid" if paid >= float(inv["total"]) - 0.5 else "part"
                cur.execute("UPDATE fleet_invoices SET payments=%s, paid=%s, status=%s WHERE id=%s",
                            (json.dumps(pays), paid, status, iid))
                audit(cur, "update", "fleet_invoice", iid, f"Fleet: invoice {inv['number']} — received ₹{amt:,.2f} ({status})")
                flash(f"₹{amt:,.2f} recorded — {'fully paid' if status == 'paid' else 'part paid'}.", "success")
            elif act in ("codes", "renew"):
                months = max(1, int(request.form.get("months") or inv["renew_months"] or 12))
                ids = [int(x) for x in request.form.getlist("pump") if x.isdigit()]
                if not ids:
                    raise UserError("Tick the pumps to renew.")
                for pid in ids:
                    p = _pump(cur, pid)
                    if act == "codes":
                        codes.append((p, make_renewal_code(cur, p, months, iid)))
                    else:
                        new = extend_licence(cur, p, months)
                        codes.append((p, f"renewed until {new:%d %b %Y}"))
                        audit(cur, "update", "fleet_pump", pid, f"Fleet: “{p['name']}” renewed {months} months from invoice {inv['number']}")
                cur.execute("UPDATE fleet_invoices SET renewed=TRUE WHERE id=%s", (iid,))
            elif act == "cancel":
                cur.execute("UPDATE fleet_invoices SET status='cancelled' WHERE id=%s", (iid,))
                audit(cur, "update", "fleet_invoice", iid, f"Fleet: invoice {inv['number']} cancelled")
            elif act == "reopen":
                cur.execute("UPDATE fleet_invoices SET status=%s WHERE id=%s",
                            ("paid" if inv["paid"] >= inv["total"] else "part" if inv["paid"] else "unpaid", iid))
            if not codes:
                return redirect(url_for("fleet.invoice", iid=iid))
            cur.execute("SELECT * FROM fleet_invoices WHERE id=%s", (iid,))
            inv = cur.fetchone()
        seller = _seller(cur)
        ids = [ln.get("pump_id") for ln in inv["lines"] if ln.get("pump_id")]
        if not ids and inv["owner_id"]:
            ids = [p["id"] for p in _owner_pumps(cur, inv["owner_id"])]
        cur.execute("SELECT * FROM fleet_pumps WHERE id = ANY(%s) ORDER BY name", (ids or [0],))
        pumps = cur.fetchall()
        ren = _renewals(cur, [p["id"] for p in pumps])
    half = round(float(inv["gst_amount"]) / 2, 2)
    inv = dict(inv)
    for k in ("subtotal", "discount", "taxable", "gst_amount", "total", "paid", "gst_rate"):
        inv[k] = float(inv[k] or 0)
    from .fleet_money import signature as _sig
    with db.tx() as cur:
        sig = _sig(cur)
    paid_on = ""
    if inv["status"] == "paid" and inv.get("payments"):
        try:
            paid_on = date.fromisoformat(inv["payments"][-1].get("date", "")).strftime("%d %b %Y")
        except ValueError:
            pass
    return render_template("fleet/invoice.html", inv=inv, seller=seller, pumps=pumps, codes=codes, renewals=ren, sig=sig, paid_on=paid_on,
                           in_words=words(float(inv["total"])), half=half, master_url=request.host_url.rstrip("/"),
                           due=round(float(inv["total"]) - float(inv["paid"]), 2))


# ------------------------------------------------------------------ updates
def commits(cur, force=False):
    c = _get(cur, "fleet_commits", {}) or {}
    if not force and time.time() - float(c.get("at") or 0) < 300 and c.get("list"):
        return c["list"], c.get("error", "")
    tok = os.environ.get("GITHUB_TOKEN")
    out, err = c.get("list") or [], ""
    try:
        r = requests.get(f"https://api.github.com/repos/{_repo()}/commits", params={"sha": "main", "per_page": 40},
                         timeout=6, headers={"Accept": "application/vnd.github+json",
                                             **({"Authorization": f"Bearer {tok}"} if tok else {})})
        if r.ok:
            out = [{"sha": x["sha"][:7], "msg": (x["commit"]["message"] or "").split("\n")[0][:160],
                    "body": "\n".join((x["commit"]["message"] or "").split("\n")[1:]).strip()[:900],
                    "when": (x["commit"].get("committer") or {}).get("date", "")} for x in r.json()]
        else:
            err = f"GitHub answered {r.status_code}"
    except Exception as e:
        err = str(e)[:120]
    _put(cur, "fleet_commits", {"at": time.time(), "list": out, "error": err})
    return out, err


def pump_sha(p):
    v = p["last_version"] or ""
    ping = p.get("last_ping") or {}
    if ping.get("version") and ping.get("at") and (not p["last_seen"] or ping["at"] > p["last_seen"].timestamp()):
        v = ping["version"]
    return v.split("·")[-1].strip() if "·" in v else ""


@bp.route("/fleet/updates", methods=["GET", "POST"])
@login_required("owner")
def updates():
    _master_only()
    with db.tx() as cur:
        if request.method == "POST":
            claim_form_token(cur)
            ids = [int(x) for x in request.form.getlist("ids") if x.isdigit()]
            if request.form.get("act") == "refresh":
                commits(cur, force=True)
                return redirect(url_for("fleet.updates"))
            if not ids:
                raise UserError("Tick the pumps to update.")
            done, notes = [], []
            for pid in ids:
                p = _pump(cur, pid)
                repo = p["github_repo"] or ""
                try:
                    if repo and repo != _repo():
                        launch.send_code(repo)                       # copies the newest code into the pump's repository
                    elif p["vercel_project"]:
                        from .fleet_ops import keys_of
                        L = p["launch"] or {}
                        if L.get("pinned"):
                            notes.append(f"{p['name']}: held — switch “Get every update” on first")
                            continue
                        launch.deploy(p["vercel_project"], launch.slug(p["name"]), _repo(), L.get("mode", "git"), keys_of(p))
                    else:
                        notes.append(f"{p['name']}: no repository / Vercel project yet")
                        continue
                    done.append(p["name"])
                    audit(cur, "update", "fleet_pump", pid, f"Fleet: update sent to “{p['name']}”")
                except UserError as e:
                    notes.append(f"{p['name']}: {e}")
                except Exception as e:
                    notes.append(f"{p['name']}: {str(e)[:100]}")
            if done:
                flash("Update started for " + ", ".join(done) + " — live in 2–3 minutes. " + " · ".join(notes),
                      "success")
            else:
                flash("Nothing started. " + " · ".join(notes), "error")
            return redirect(url_for("fleet.updates"))
        lst, err = commits(cur)
        cur.execute("SELECT * FROM fleet_pumps ORDER BY name")
        pumps = cur.fetchall()
    pos = {c["sha"]: i for i, c in enumerate(lst)}
    rows = []
    for p in pumps:
        sha = pump_sha(p)
        behind = pos.get(sha)
        rows.append({"p": p, "sha": sha, "behind": behind,
                     "missing": lst[:behind] if behind else []})
    return render_template("fleet/updates.html", commits=lst, err=err, rows=rows, repo=_repo(), pos=pos)


# ------------------------------------------------------------------ the owner's FleetPump page
def _my_pump_ids(cur):
    u = current_user() or {}
    if u.get("fleet_owner_id"):
        cur.execute("SELECT id FROM fleet_pumps WHERE owner_id=%s", (u["fleet_owner_id"],))
        return [r["id"] for r in cur.fetchall()]
    return [u["fleet_pump_id"]] if u.get("fleet_pump_id") else []


def my_owner_page(oid):
    from .fleet import _ensure_kit
    with db.tx() as cur:
        o = _owner(cur, oid)
        pumps = _owner_pumps(cur, oid)
        kits = {}
        for p in pumps:
            k = _ensure_kit(cur, p)
            kits[p["id"]] = {"gmail": p["gmail"], "gmail_pw": open_(p["gmail_pw_enc"], ""),
                             "secrets": [("SECRET_KEY", k.get("secret")), ("SETUP_CODE", k.get("setup")),
                                         ("CRON_SECRET", k.get("cron")), ("WHATSAPP_VERIFY_TOKEN", k.get("verify")),
                                         ("TANK_SYNC_TOKEN", k.get("tank"))]}
        cur.execute("""SELECT number, inv_date, total, paid, status FROM fleet_invoices
                       WHERE owner_id=%s AND status <> 'cancelled' ORDER BY id DESC LIMIT 12""", (oid,))
        invs = cur.fetchall()
    return render_template("fleet/my_owner.html", o=o, pumps=pumps, kits=kits, invoices=invs, today=date.today(),
                           master_url=request.host_url.rstrip("/"))


@bp.route("/my/renew", methods=["POST"])
@login_required("operator")
def my_renew():
    with db.tx() as cur:
        claim_form_token(cur)
        u = current_user() or {}
        p, new = owner_renew(cur, u.get("fleet_owner_id"), _my_pump_ids(cur),
                             request.form.get("licence_key"), request.form.get("code"))
    flash(f"✅ {p['name']} renewed — valid until {new:%d %b %Y}. Your pump system picks it up within minutes "
          "(or press Settings → Licence → Check now there).", "success")
    return redirect(url_for("fleet.my"))
