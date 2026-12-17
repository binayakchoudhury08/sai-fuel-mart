"""SMS and e-mail (and WhatsApp click-to-send links). Keys live in the pump's Vercel settings, never in the
database: SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASSWORD / SMTP_FROM for e-mail, and SMS_PROVIDER with
SMS_API_KEY (Fast2SMS) or SMS_URL (any provider that takes a web link) for SMS. Every send is logged."""
import logging
import os
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import quote

import requests

log = logging.getLogger("sfm")


def email_ready():
    return bool(os.environ.get("SMTP_HOST") and os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASSWORD"))


def sms_ready():
    p = (os.environ.get("SMS_PROVIDER") or "").lower()
    return (p == "fast2sms" and bool(os.environ.get("SMS_API_KEY"))) or (p == "url" and bool(os.environ.get("SMS_URL")))


def status():
    return {"email": email_ready(), "sms": sms_ready(),
            "email_from": os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER") or "",
            "sms_provider": (os.environ.get("SMS_PROVIDER") or "").lower()}


def _digits(m):
    d = "".join(ch for ch in (m or "") if ch.isdigit())
    return d[-10:] if len(d) >= 10 else ""


def send_email(to, subject, body, attachments=None):
    """attachments: [(filename, bytes, mime)]"""
    if not email_ready():
        return False, "E-mail is not set up (SMTP settings missing)."
    msg = EmailMessage()
    msg["From"] = os.environ.get("SMTP_FROM") or os.environ["SMTP_USER"]
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    for name, data, mime in attachments or []:
        main, _, sub = (mime or "application/octet-stream").partition("/")
        msg.add_attachment(data, maintype=main, subtype=sub or "octet-stream", filename=name)
    port = int(os.environ.get("SMTP_PORT") or 587)
    try:
        if port == 465:
            with smtplib.SMTP_SSL(os.environ["SMTP_HOST"], port, timeout=20, context=ssl.create_default_context()) as s:
                s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
                s.send_message(msg)
        else:
            with smtplib.SMTP(os.environ["SMTP_HOST"], port, timeout=20) as s:
                s.starttls(context=ssl.create_default_context())
                s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
                s.send_message(msg)
        return True, ""
    except Exception as e:  # network / login problems are reported, never raised
        return False, f"{type(e).__name__}: {e}"[:300]


def send_sms(mobile, text):
    to = _digits(mobile)
    if not to:
        return False, "No valid 10-digit mobile number."
    if not sms_ready():
        return False, "SMS is not set up (SMS_PROVIDER and its key missing)."
    p = os.environ.get("SMS_PROVIDER", "").lower()
    try:
        if p == "fast2sms":
            r = requests.post("https://www.fast2sms.com/dev/bulkV2", timeout=20,
                              headers={"authorization": os.environ["SMS_API_KEY"]},
                              json={"route": os.environ.get("SMS_ROUTE") or "q", "message": text, "numbers": to,
                                    "flash": 0})
            ok = r.status_code < 300 and (r.json().get("return") is True)
            return ok, "" if ok else f"{r.status_code}: {r.text[:200]}"
        url = os.environ["SMS_URL"].replace("{to}", quote(to)).replace("{text}", quote(text)) \
                                   .replace("{key}", quote(os.environ.get("SMS_API_KEY", "")))
        r = requests.get(url, timeout=20)
        return r.status_code < 300, "" if r.status_code < 300 else f"{r.status_code}: {r.text[:200]}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"[:300]


def whatsapp_link(mobile, text):
    to = _digits(mobile)
    return f"https://wa.me/91{to}?text={quote(text)}" if to else None


def record(cur, channel, to, subject, body, event, ok, error, user=""):
    cur.execute("""INSERT INTO notify_log (channel, to_addr, subject, body, event, ok, error, by_user)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", (channel, to[:120], subject[:200], body[:2000], event, ok,
                                                       error[:300], user))


def send(cur, channel, to, text, subject="", event="manual", user="", attachments=None):
    if channel == "email":
        ok, err = send_email(to, subject or "Message", text, attachments)
    elif channel == "sms":
        ok, err = send_sms(to, text)
    else:
        return False, "Unknown channel."
    record(cur, channel, to, subject, text, event, ok, err, user)
    return ok, err


def payment_text(st, party, t):
    return (f"Dear {party['name']}, we received Rs {t['credit']} by {t['pay_mode']} on "
            f"{t['business_date']:%d-%m-%Y}. Receipt {t['receipt_no']}. Thank you - {st.get('station_name', '')}")


def auto_payment_receipt(cur, st, party, t, user=""):
    """After a payment is saved: SMS / e-mail the party if the owner switched that on. Never fails the save."""
    want = (st.get("notify_payment_receipt") or "").split(",")
    sent = []
    try:
        text = payment_text(st, party, t)
        if "sms" in want and party.get("mobile") and sms_ready():
            ok, _ = send(cur, "sms", party["mobile"], text, event="payment_receipt", user=user)
            if ok:
                sent.append("SMS")
        if "email" in want and party.get("email") and email_ready():
            ok, _ = send(cur, "email", party["email"], text, subject=f"Payment receipt {t['receipt_no']}",
                         event="payment_receipt", user=user)
            if ok:
                sent.append("e-mail")
    except Exception as e:
        log.warning("payment receipt notify failed: %s", e)
    return sent


def daily_alert_text(cur):
    """Owner's morning summary of the books: low stock, vendor bills due, overdue parties, unmatched bank lines."""
    from datetime import timedelta
    from .books import bills_due, store_stock
    from .util import today
    lines = []
    low = [i for i in store_stock(cur) if i["low"]]
    cur.execute("""SELECT p.name, COALESCE(SUM(m.qty) FILTER (WHERE NOT m.voided),0) AS s, p.reorder_level
                   FROM lube_products p LEFT JOIN lube_moves m ON m.product_id=p.id WHERE p.active
                   GROUP BY p.id HAVING COALESCE(SUM(m.qty) FILTER (WHERE NOT m.voided),0) <= p.reorder_level""")
    lube_low = cur.fetchall()
    if low or lube_low:
        lines.append("Low stock: " + ", ".join([f"{i['name']} {i['stock']}" for i in low] +
                                               [f"{r['name']} {r['s']}" for r in lube_low]))
    due = [b for b in bills_due(cur) if b["due_date"] and b["due_date"] <= today() + timedelta(days=2)]
    if due:
        lines.append("Vendor bills due: " + ", ".join(f"{b['vendor_name']} {b['bill_no']} Rs {b['due']}" for b in due[:8]))
    cur.execute("SELECT COUNT(*) AS n FROM bank_lines WHERE match_kind IS NULL AND txn_date >= %s",
                (today() - timedelta(days=30),))
    n = cur.fetchone()["n"]
    if n:
        lines.append(f"Bank: {n} statement line(s) not matched in the last 30 days.")
    return "\n".join(lines)


def daily_alert(cur, st):
    """Sends the summary to the owner's e-mail / mobile if set. Returns what was sent."""
    text = daily_alert_text(cur)
    if not text:
        return []
    out = []
    if st.get("notify_owner_email") and email_ready():
        ok, _ = send(cur, "email", st["notify_owner_email"], text, subject=f"{st.get('station_name', 'Pump')} – today's alerts",
                     event="daily_alert", user="automation")
        if ok:
            out.append("email")
    if st.get("notify_owner_mobile") and sms_ready():
        ok, _ = send(cur, "sms", st["notify_owner_mobile"], text[:600], event="daily_alert", user="automation")
        if ok:
            out.append("sms")
    return out
