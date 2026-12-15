"""Alert delivery over Pushover and SMTP.

Both channels run in parallel when configured. Pushover is the dependable
one: it is a push to the app, so no carrier spam filter sits in the path.
Carrier email-to-SMS gateways are kept as a secondary route, but they fail
*silently* - the SMTP hop reports success while the carrier quietly drops
the text - which is why nothing here treats "SMTP accepted it" as proof of
delivery.
"""
import json
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

# Carrier SMS gateways. Append the 10-digit number: 2035551234@vtext.com
CARRIER_GATEWAYS = {
    "verizon":   "vtext.com",
    "att":       "txt.att.net",
    "tmobile":   "tmomail.net",
    "sprint":    "messaging.sprintpcs.com",
    "googlefi":  "msg.fi.google.com",
    "uscellular": "email.uscc.net",
    "mint":      "tmomail.net",
    "visible":   "vtext.com",
    "xfinity":   "vtext.com",
    "cricket":   "mms.cricketwireless.net",
    "boost":     "sms.myboostmobile.com",
    "metro":     "mymetropcs.com",
}


def sms_address(number, carrier):
    digits = "".join(c for c in str(number) if c.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    domain = CARRIER_GATEWAYS.get(str(carrier).lower().replace(" ", "").replace("-", ""))
    if not domain:
        raise ValueError(
            "Unknown carrier %r. Known: %s" % (carrier, ", ".join(sorted(CARRIER_GATEWAYS)))
        )
    if len(digits) != 10:
        raise ValueError("Expected a 10-digit US number, got %r" % number)
    return "%s@%s" % (digits, domain)


def build_recipients(cfg):
    """Resolve every destination. Returns (addresses, problems).

    Takes a list of phones, each with its own carrier:

        "phones": [
          {"name": "Aidan", "number": "2035551234", "carrier": "verizon"},
          {"name": "Ana",   "number": "2035555678", "carrier": "att"}
        ]

    A single "phone_number"/"carrier" pair still works. One malformed entry
    never blocks the rest - a typo in one person's carrier must not stop the
    alert reaching everybody else - so bad entries are reported separately
    and the good ones still go out.
    """
    to = []
    problems = []

    entries = list(cfg.get("phones") or [])
    if cfg.get("phone_number") and cfg.get("carrier"):
        entries.append({"number": cfg["phone_number"], "carrier": cfg["carrier"]})

    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            problems.append("phones[%d] is not an object" % i)
            continue
        label = e.get("name") or e.get("number") or ("phones[%d]" % i)
        if not e.get("number") or not e.get("carrier"):
            problems.append("%s: needs both 'number' and 'carrier'" % label)
            continue
        try:
            to.append(sms_address(e["number"], e["carrier"]))
        except ValueError as exc:
            problems.append("%s: %s" % (label, exc))

    for addr in cfg.get("also_email") or []:
        if isinstance(addr, str) and "@" in addr:
            to.append(addr)
        else:
            problems.append("also_email entry %r is not an address" % (addr,))

    seen = set()
    unique = []
    for a in to:
        if a.lower() not in seen:
            seen.add(a.lower())
            unique.append(a)
    return unique, problems


def send_pushover(cfg, title, body):
    """Push via Pushover. Returns (ok, detail).

    Preferred over carrier gateways because delivery is a push to the app,
    so no carrier spam filter sits in the path. Priority 1 ("high") bypasses
    the phone's quiet hours, which is the point for a recording that died
    overnight.
    """
    p = cfg.get("pushover") or {}
    if not p.get("enabled"):
        return None, None
    token = p.get("token", "").strip()
    users = [u.strip() for u in (p.get("user_keys") or []) if u and u.strip()]
    if not token or not users:
        return False, "pushover enabled but token/user_keys missing"

    priority = int(p.get("priority", 1))
    ok_any = False
    notes = []
    for user in users:
        fields = {
            "token": token,
            "user": user,
            "title": title,
            "message": body,
            "priority": priority,
        }
        # Emergency priority must say how hard to retry and when to give up,
        # or Pushover rejects the call outright.
        if priority >= 2:
            fields["retry"] = int(p.get("retry_seconds", 120))
            fields["expire"] = int(p.get("expire_seconds", 3600))
        if p.get("sound"):
            fields["sound"] = p["sound"]
        data = urllib.parse.urlencode(fields).encode("utf-8")
        req = urllib.request.Request("https://api.pushover.net/1/messages.json", data=data)
        tag = user[:6] + "..."
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            if payload.get("status") == 1:
                ok_any = True
                notes.append("pushover->%s ok" % tag)
            else:
                notes.append("pushover->%s rejected: %s"
                             % (tag, "; ".join(payload.get("errors", ["unknown"]))))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            notes.append("pushover->%s HTTP %s: %s" % (tag, exc.code, detail))
        except Exception as exc:
            notes.append("pushover->%s %s: %s" % (tag, type(exc).__name__, exc))
    return ok_any, "; ".join(notes)


def send_email(cfg, subject, body):
    """SMTP delivery, including carrier email-to-SMS. Returns (ok, detail)."""
    if not cfg.get("smtp_host"):
        return None, None
    to, bad = build_recipients(cfg)
    if not to:
        return False, "no usable recipients" + (" (%s)" % "; ".join(bad) if bad else "")
    note = ("; ignored: %s" % "; ".join(bad)) if bad else ""

    msg = EmailMessage()
    # Gateways drop most headers and deliver the body; keep the subject empty-ish
    # so the text isn't padded with 'Subj:' noise on the handset.
    msg["Subject"] = subject
    msg["From"] = cfg["smtp_from"]
    msg["To"] = ", ".join(to)
    msg.set_content(body)

    host = cfg["smtp_host"]
    port = int(cfg.get("smtp_port", 587))
    user = cfg.get("smtp_user") or cfg["smtp_from"]
    password = cfg["smtp_password"]

    try:
        ctx = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as s:
                s.login(user, password)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=30) as s:
                s.ehlo()
                s.starttls(context=ctx)
                s.ehlo()
                s.login(user, password)
                s.send_message(msg)
        return True, "email->%s%s" % (", ".join(to), note)
    except Exception as exc:
        return False, "email %s: %s%s" % (type(exc).__name__, exc, note)


def send(cfg, subject, body):
    """Deliver one alert over every configured channel.

    Channels are deliberately independent and run in parallel rather than as
    a fallback chain: a carrier gateway fails *silently* (the SMTP hop reports
    success while the carrier drops the text), so there is no failure to fall
    back from. Succeeding if any channel got through, while still reporting
    the ones that did not, is what keeps a quietly-dead route visible.
    """
    results = []
    statuses = []
    for fn in (send_pushover, send_email):
        ok, detail = fn(cfg, subject, body)
        if ok is None:
            continue            # channel not configured
        statuses.append(ok)
        results.append(detail)
    if not statuses:
        return False, "no delivery channel configured"
    return any(statuses), "; ".join(results)
