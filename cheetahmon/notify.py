"""Alert delivery over Pushover and SMTP.

Both channels run in parallel when configured. Pushover is the dependable
one: it is a push to the app, so no carrier spam filter sits in the path.
Carrier email-to-SMS gateways are kept as a secondary route, but they fail
*silently* - the SMTP hop reports success while the carrier quietly drops
the text - which is why nothing here treats "SMTP accepted it" as proof of
delivery.
"""
import json
import os
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
import time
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


MAX_ATTACHMENT_BYTES = 2_500_000      # Pushover's documented limit


def _multipart(fields, filename, blob, content_type="image/png"):
    """Build a multipart/form-data body using only the standard library.

    Pushover accepts image attachments only as multipart, and pulling in an
    HTTP library for one request would undo the point of having no
    dependencies.
    """
    boundary = "----CheetahMon%d" % int(time.time() * 1000)
    parts = []
    for k, v in fields.items():
        parts.append(("--%s\r\n" % boundary).encode())
        parts.append(('Content-Disposition: form-data; name="%s"\r\n\r\n' % k).encode())
        parts.append(("%s\r\n" % v).encode())
    parts.append(("--%s\r\n" % boundary).encode())
    parts.append(('Content-Disposition: form-data; name="attachment"; filename="%s"\r\n'
                  % filename).encode())
    parts.append(("Content-Type: %s\r\n\r\n" % content_type).encode())
    parts.append(blob)
    parts.append(b"\r\n")
    parts.append(("--%s--\r\n" % boundary).encode())
    return b"".join(parts), "multipart/form-data; boundary=%s" % boundary


def send_pushover(cfg, title, body, attachment=None):
    """Push via Pushover, optionally with an image. Returns (ok, detail).

    Preferred over carrier gateways because delivery is a push to the app,
    so no carrier spam filter sits in the path. Priority 1 ("high") bypasses
    the phone's quiet hours, which is the point for a recording that died
    overnight.

    `attachment` is a path to a PNG. A camera alert that arrives with a
    picture of what the camera is seeing can be judged from the phone; one
    that arrives as a number cannot.
    """
    p = cfg.get("pushover") or {}
    if not p.get("enabled"):
        return None, None
    token = p.get("token", "").strip()
    users = [u.strip() for u in (p.get("user_keys") or []) if u and u.strip()]
    if not token or not users:
        return False, "pushover enabled but token/user_keys missing"

    priority = int(p.get("priority", 1))

    blob = None
    if attachment:
        try:
            size = os.path.getsize(attachment)
            if size > MAX_ATTACHMENT_BYTES:
                notes_prefix = "attachment %.1f MB over limit, sent without it; " % (size / 1e6)
            else:
                with open(attachment, "rb") as fh:
                    blob = fh.read()
                notes_prefix = ""
        except OSError as exc:
            blob = None
            notes_prefix = "attachment unreadable (%s); " % exc
    else:
        notes_prefix = ""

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
        if blob:
            data, ctype = _multipart(fields, os.path.basename(attachment), blob)
            req = urllib.request.Request("https://api.pushover.net/1/messages.json",
                                         data=data, headers={"Content-Type": ctype})
        else:
            data = urllib.parse.urlencode(fields).encode("utf-8")
            req = urllib.request.Request("https://api.pushover.net/1/messages.json",
                                         data=data)
        tag = user[:6] + "..."
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            if payload.get("status") == 1:
                ok_any = True
                notes.append("pushover->%s ok%s" % (tag, " +image" if blob else ""))
            else:
                notes.append("pushover->%s rejected: %s"
                             % (tag, "; ".join(payload.get("errors", ["unknown"]))))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            notes.append("pushover->%s HTTP %s: %s" % (tag, exc.code, detail))
        except Exception as exc:
            notes.append("pushover->%s %s: %s" % (tag, type(exc).__name__, exc))
    return ok_any, notes_prefix + "; ".join(notes)


def send_email(cfg, subject, body, attachment=None):
    """SMTP delivery, including carrier email-to-SMS. Returns (ok, detail).

    An image is attached when given. Pushover's email gateway forwards an
    attached image into the push, so alerts carry a picture even without the
    API token. Carrier SMS gateways simply drop it, which is harmless.
    """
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

    if attachment:
        try:
            if os.path.getsize(attachment) <= MAX_ATTACHMENT_BYTES:
                with open(attachment, "rb") as fh:
                    msg.add_attachment(fh.read(), maintype="image", subtype="png",
                                       filename=os.path.basename(attachment))
        except OSError:
            pass            # an alert without its picture still beats no alert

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


def send(cfg, subject, body, attachment=None):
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
        ok, detail = fn(cfg, subject, body, attachment)
        if ok is None:
            continue            # channel not configured
        statuses.append(ok)
        results.append(detail)
    if not statuses:
        return False, "no delivery channel configured"
    return any(statuses), "; ".join(results)
