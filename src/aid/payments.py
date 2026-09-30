"""
The only module in the project that talks to Stripe.

`StripeCheckout` reads two settings - `STRIPE_SECRET_KEY` and
`PAYMENT_WEBHOOK_SECRET` - and validates each on first use rather than at
import time, so the project boots and the test suite runs without payment
credentials present.

Three rules this module exists to enforce:

* The secret key is a bearer credential for the whole Stripe account. It is
  never logged, never returned, never put in an exception message, and never
  interpolated into `__repr__`.
* Signature verification is the *only* thing that makes an inbound webhook
  trustworthy. `construct_event` therefore treats a missing webhook secret as
  a hard failure rather than as "nothing to check".
* Amounts are integers in the currency's minor unit. Getting that wrong is a
  100x overcharge, so `to_minor_units` refuses currencies it cannot express
  exactly instead of guessing.

Where a field lands for a settled donation: `payment_token` holds the Checkout
Session id (`cs_...`) and `provider_reference` holds the PaymentIntent id
(`pi_...`). The latter is unique, which is what stops a replayed webhook from
double-applying a charge.
"""

from __future__ import annotations

import logging
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

import stripe

logger = logging.getLogger(__name__)

# ISO 4217 currencies whose minor unit is the currency itself. Stripe wants the
# whole amount as the integer for these, so the usual x100 would overcharge a
# JPY gift a hundredfold.
ZERO_DECIMAL_CURRENCIES = frozenset(
    {
        "BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA", "PYG",
        "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF",
    }
)

# Currencies with a 1/1000 minor unit. Stripe accepts them in minor units but
# requires a multiple of ten, which a two-decimal model field cannot express.
THREE_DECIMAL_CURRENCIES = frozenset({"BHD", "JOD", "KWD", "OMR", "TND"})


class PaymentError(Exception):
    """A payment could not be handed to, or read back from, the provider."""


class PaymentConfigurationError(ImproperlyConfigured, PaymentError):
    """Payment credentials are missing or malformed."""


class PaymentSignatureError(PaymentError):
    """A webhook payload did not carry a valid provider signature."""


def to_minor_units(amount: Decimal, currency: str) -> int:
    """
    Convert a stored amount to the integer Stripe expects.

    Only two-decimal currencies are supported. Anything else raises rather
    than being coerced, because silently multiplying a zero-decimal currency
    by 100 charges a hundred times the intended sum.
    """
    code = (currency or "").upper()

    if code in ZERO_DECIMAL_CURRENCIES:
        raise PaymentError(
            f"{code} has no minor unit, so it cannot be sent in the two-decimal "
            "form this project stores. Add explicit handling before enabling it."
        )
    if code in THREE_DECIMAL_CURRENCIES:
        raise PaymentError(
            f"{code} uses a 1/1000 minor unit, which a two-decimal amount "
            "cannot express exactly."
        )

    quantized = Decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int(quantized * 100)


def _product_name(donation) -> str:
    """The line-item label. Carries no personal data."""
    if donation.request_id:
        return f"Donation: {donation.request.title}"[:250]
    return "Donation to the general fund"


class StripeCheckout:
    """
    Creates Checkout Sessions and verifies webhook signatures.

    Instantiate directly, or via `from_settings()`. Pass `client=` to inject a
    stub in tests and keep the network out of the test suite entirely.

    Note that signature verification deliberately does *not* go through the
    injected client: it needs the webhook secret but not the API key, and it is
    the one operation that must never be faked into passing.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        webhook_secret: str | None = None,
        client=None,
        timeout: float | None = None,
    ) -> None:
        self._api_key = (
            api_key if api_key is not None else getattr(settings, "STRIPE_SECRET_KEY", None)
        )
        # Reuses the provider-agnostic setting that already existed rather than
        # inventing a second name for the same value.
        self._webhook_secret = (
            webhook_secret
            if webhook_secret is not None
            else getattr(settings, "PAYMENT_WEBHOOK_SECRET", None)
        )
        self._timeout = (
            timeout if timeout is not None else getattr(settings, "STRIPE_TIMEOUT_SECONDS", 15)
        )
        self._client = client

    @classmethod
    def from_settings(cls) -> StripeCheckout:
        return cls()

    @property
    def client(self):
        """Build the Stripe client lazily, so import never needs credentials."""
        if self._client is None:
            self._validate_configuration()
            self._client = stripe.StripeClient(
                api_key=self._api_key, timeout=self._timeout
            )
        return self._client

    def _validate_configuration(self) -> None:
        missing = [
            name
            for name, value in (("STRIPE_SECRET_KEY", self._api_key),)
            if not value
        ]
        if missing:
            raise PaymentConfigurationError(
                "Stripe is not configured; missing: "
                + ", ".join(missing)
                + ". Set these in the environment (see .env.example)."
            )

    def create_checkout_session(self, donation, *, success_url: str, cancel_url: str):
        """
        Open a hosted Checkout Session for a PENDING donation.

        The donation's `idempotency_key` travels as `client_reference_id` and in
        `metadata` so the webhook can find the row again, and doubles as the
        Stripe idempotency key so a double-click or a retry resolves to one
        session rather than two.
        """
        reference = str(donation.idempotency_key)

        params = {
            "mode": "payment",
            "line_items": [
                {
                    "quantity": 1,
                    "price_data": {
                        # Built inline from our own stored amount, so no Price
                        # object has to exist in the Stripe dashboard first.
                        "currency": donation.currency.lower(),
                        "unit_amount": to_minor_units(donation.amount, donation.currency),
                        "product_data": {"name": _product_name(donation)},
                    },
                }
            ],
            "success_url": success_url,
            "cancel_url": cancel_url,
            "client_reference_id": reference,
            "metadata": {
                "donation_key": reference,
                "donation_id": str(donation.pk),
            },
        }

        try:
            session = self.client.v1.checkout.sessions.create(
                **params, idempotency_key=f"checkout-{reference}"
            )
        except stripe.StripeError as exc:
            # Stripe's own message can echo request parameters back, so build
            # our own rather than forwarding `exc` verbatim.
            raise PaymentError(
                f"Stripe rejected the checkout session for donation {donation.pk} "
                f"({type(exc).__name__})."
            ) from exc

        logger.info("Opened Stripe session %s for donation %s.", session.id, donation.pk)
        return session

    def construct_event(self, payload: bytes, sig_header: str | None):
        """
        Verify a webhook payload and return the parsed event.

        Raises `PaymentSignatureError` when the signature does not verify, and
        `PaymentConfigurationError` when no webhook secret is configured - an
        unset secret must never be read as "nothing to check".
        """
        if not self._webhook_secret:
            raise PaymentConfigurationError(
                "PAYMENT_WEBHOOK_SECRET is not set, so no inbound webhook can be "
                "verified. Refusing to process the payload."
            )
        if not sig_header:
            raise PaymentSignatureError("The request carried no signature header.")

        try:
            return stripe.Webhook.construct_event(payload, sig_header, self._webhook_secret)
        except stripe.SignatureVerificationError as exc:
            raise PaymentSignatureError("The webhook signature did not verify.") from exc
        except ValueError as exc:
            # Malformed JSON, or a timestamp outside the tolerance window.
            raise PaymentSignatureError("The webhook payload was not usable.") from exc

    def __repr__(self) -> str:
        # Note the absence of the secret key and the webhook secret.
        return f"<StripeCheckout configured={bool(self._api_key)}>"
