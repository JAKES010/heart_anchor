"""
Transport layer for outbound alerts, built on the official `twilio.rest` SDK.

`TwilioNotifier` is the only place in the project that talks to Twilio. It
reads three settings - `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` and
`TWILIO_NUMBER` - and validates them on first send rather than at import time,
so the project boots and tests run without messaging credentials present.

Two rules this module exists to enforce:

* The auth token is a bearer credential for the entire Twilio account. It is
  never logged, never returned, and never put in an exception message.
* Phone numbers are personal data. Error messages and log lines carry a
  redacted form (`+1555*****06`) so that a shared log aggregator does not
  become a contact list.
"""

from __future__ import annotations

import logging
import re

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from twilio.base.exceptions import TwilioRestException
from twilio.http.http_client import TwilioHttpClient
from twilio.rest import Client

logger = logging.getLogger(__name__)

# E.164: "+", a country code that never starts with 0, and 6-14 further
# digits. The standard caps the whole thing at 15 digits.
_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
_WHATSAPP_PREFIX = "whatsapp:"


class NotificationError(Exception):
    """A message could not be handed to Twilio."""


class NotificationConfigurationError(ImproperlyConfigured, NotificationError):
    """Twilio credentials are missing or malformed."""


def redact(number: str | None) -> str:
    """Render a phone number safely for logs and exception text."""
    digits = re.sub(r"\D", "", number or "")
    if len(digits) < 5:
        return "***"
    return f"+{digits[:4]}{'*' * max(len(digits) - 6, 0)}{digits[-2:]}"


def normalize_e164(raw: str | None) -> str:
    """
    Coerce a user-supplied number into E.164, or refuse it.

    Accepts the shapes people actually type - `+1 (555) 010-0006`,
    `+1-555-010-0006`, `whatsapp:+15550100006` - and rejects anything that
    could not be dialled. Deliberately strict: a malformed number silently
    accepted here becomes a Twilio API error later, or worse, a message to
    somebody else's phone.
    """
    if not raw or not raw.strip():
        raise NotificationError("No destination phone number was supplied.")

    cleaned = raw.strip()
    if cleaned.lower().startswith(_WHATSAPP_PREFIX):
        cleaned = cleaned[len(_WHATSAPP_PREFIX) :]

    cleaned = re.sub(r"[\s\-().]", "", cleaned)
    # 00 is the international access prefix in much of the world; E.164 uses +.
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]

    if not _E164_RE.match(cleaned):
        raise NotificationError(
            f"{redact(cleaned)} is not a valid E.164 number "
            f"(expected a leading '+' and country code, e.g. +15550100006)."
        )
    return cleaned


class TwilioNotifier:
    """
    Sends SMS and WhatsApp messages through Twilio.

    Instantiate directly, or via `from_settings()`. Pass `client=` to inject a
    stub in tests and keep the network out of the test suite entirely.
    """

    def __init__(
        self,
        *,
        account_sid: str | None = None,
        auth_token: str | None = None,
        from_number: str | None = None,
        whatsapp_number: str | None = None,
        client: Client | None = None,
        timeout: float | None = None,
    ) -> None:
        self._account_sid = account_sid if account_sid is not None else getattr(settings, "TWILIO_ACCOUNT_SID", None)
        self._auth_token = auth_token if auth_token is not None else getattr(settings, "TWILIO_AUTH_TOKEN", None)
        self._from_number = from_number if from_number is not None else getattr(settings, "TWILIO_NUMBER", None)
        if whatsapp_number is not None:
            self._whatsapp_number = whatsapp_number
        else:
            self._whatsapp_number = getattr(settings, "TWILIO_WHATSAPP_NUMBER", None) or self._from_number
        self._timeout = timeout if timeout is not None else getattr(settings, "TWILIO_TIMEOUT_SECONDS", 15)
        self._client = client

    @classmethod
    def from_settings(cls) -> TwilioNotifier:
        return cls()

    @property
    def client(self) -> Client:
        """Build the Twilio client lazily, so import never needs credentials."""
        if self._client is None:
            self._validate_configuration()
            self._client = Client(
                self._account_sid,
                self._auth_token,
                http_client=TwilioHttpClient(timeout=self._timeout),
            )
        return self._client

    def _validate_configuration(self) -> None:
        missing = [
            name
            for name, value in (
                ("TWILIO_ACCOUNT_SID", self._account_sid),
                ("TWILIO_AUTH_TOKEN", self._auth_token),
                ("TWILIO_NUMBER", self._from_number),
            )
            if not value
        ]
        if missing:
            raise NotificationConfigurationError(
                "Twilio is not configured; missing: " + ", ".join(missing) + ". "
                "Set these in the environment (see .env.example)."
            )

    # -- Public API --------------------------------------------------------

    def send_urgent_sms(self, to_number: str, message: str) -> str:
        """
        Send a plain SMS. Returns the Twilio message SID.

        SMS is plaintext and is retained by carriers, so callers should keep
        the body free of addresses, names and anything else identifying.
        """
        return self._send(to_number, message, whatsapp=False)

    def send_whatsapp_alert(self, to_number: str, message: str) -> str:
        """
        Send a WhatsApp message. Returns the Twilio message SID.

        WhatsApp requires a sender provisioned for the channel; a plain SMS
        number will be rejected by Twilio. In the Twilio sandbox, the recipient
        must first opt in by messaging the sandbox number.
        """
        return self._send(to_number, message, whatsapp=True)

    # -- Internals ---------------------------------------------------------

    def _send(self, to_number: str, message: str, *, whatsapp: bool) -> str:
        to = normalize_e164(to_number)

        body = (message or "").strip()
        if not body:
            raise NotificationError("Refusing to send an empty message.")

        # Validate the whole credential set up front. Without this the sender
        # check below fires first and reports only the one missing name, which
        # turns a misconfigured deploy into a game of whack-a-mole.
        self._validate_configuration()

        if whatsapp:
            if not self._whatsapp_number:
                raise NotificationConfigurationError(
                    "TWILIO_WHATSAPP_NUMBER (or TWILIO_NUMBER) must be set to send WhatsApp messages."
                )
            to = f"{_WHATSAPP_PREFIX}{to}"
            sender = f"{_WHATSAPP_PREFIX}{normalize_e164(self._whatsapp_number)}"
        else:
            if not self._from_number:
                raise NotificationConfigurationError(
                    "TWILIO_NUMBER must be set to send SMS."
                )
            sender = normalize_e164(self._from_number)

        try:
            sent = self.client.messages.create(to=to, from_=sender, body=body)
        except TwilioRestException as exc:
            # Twilio's own message text can include the destination number, so
            # build our own rather than forwarding `exc` verbatim.
            raise NotificationError(
                f"Twilio rejected the message to {redact(to)} (code {exc.code}, "
                f"status {exc.status})."
            ) from exc

        logger.info(
            "Sent %s alert %s to %s",
            "WhatsApp" if whatsapp else "SMS",
            sent.sid,
            redact(to),
        )
        return sent.sid

    def __repr__(self) -> str:
        # Note the absence of the auth token.
        return f"<TwilioNotifier account={self._account_sid!r} from={redact(self._from_number)!r}>"
