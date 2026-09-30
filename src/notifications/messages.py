"""
Rendering alert bodies.

The two channels get deliberately different amounts of detail.

SMS is plaintext, is stored by carriers, and is readable by anyone holding the
handset. A request's street address and free-text description therefore never
go into an SMS: the recipient gets an urgency, a city and a prompt to open the
app. WhatsApp carries the description, because it is encrypted in transit and
lands in an application the recipient already trusts with personal messages -
but the address is still withheld, because a volunteer does not need it until
they have accepted the task.
"""

from __future__ import annotations

from accounts.models import AlertChannel
from aid.models import RequestForHelp

# Two GSM-7 segments. Past this the message splits and each part is billed.
SMS_MAX_CHARS = 320
WHATSAPP_MAX_DESCRIPTION = 280

_OPT_OUT = "Reply STOP to opt out."


def render_alert_body(request: RequestForHelp, channel: str) -> str:
    if channel == AlertChannel.SMS:
        return _sms_body(request)
    return _whatsapp_body(request)


def _where(request: RequestForHelp) -> str:
    return request.city or request.country or "your area"


def _urgency(request: RequestForHelp) -> str:
    return request.get_urgency_display().upper()


def _sms_body(request: RequestForHelp) -> str:
    # Assembled entirely from our own strings and a coarse location, so
    # truncation is safe here in a way it would not be for free text.
    body = (
        f"HeartAnchor {_urgency(request)}: help needed in {_where(request)}. "
        f"Open the app to respond. {_OPT_OUT}"
    )
    return body[:SMS_MAX_CHARS]


def _whatsapp_body(request: RequestForHelp) -> str:
    lines = [
        f"*{_urgency(request)} request near you*",
        request.title,
        f"Location: {_where(request)}",
    ]
    if request.people_affected > 1:
        lines.append(f"People affected: {request.people_affected}")

    description = (request.description or "").strip()
    if description:
        if len(description) > WHATSAPP_MAX_DESCRIPTION:
            description = description[:WHATSAPP_MAX_DESCRIPTION].rstrip() + "..."
        lines.extend(["", description])

    lines.extend(["", f"Open HeartAnchor to accept this task. {_OPT_OUT}"])
    return "\n".join(lines)
