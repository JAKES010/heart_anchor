"""
Stripe Checkout tests.

The signature tests are real rather than stubbed: payloads are signed here with
the same HMAC Stripe uses and pushed through the actual `construct_event`, so
the thing under test is the verification itself. Only the outbound session call
is faked, because that is the one that would otherwise hit the network.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import stripe
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts.models import Role
from aid.models import Donation, DonationStatus, PaymentProvider
from aid.payments import (
    PaymentConfigurationError,
    PaymentError,
    PaymentSignatureError,
    StripeCheckout,
    to_minor_units,
)

User = get_user_model()

WEBHOOK_SECRET = "whsec_test_secret"
SESSION_ID = "cs_test_123"
SESSION_URL = "https://checkout.stripe.com/c/pay/cs_test_123"
PAYMENT_INTENT = "pi_test_123"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeSessions:
    """Stands in for `client.v1.checkout.sessions`."""

    def __init__(self, session=None, raises: Exception | None = None):
        self.calls: list[dict] = []
        self._session = session or SimpleNamespace(id=SESSION_ID, url=SESSION_URL)
        self._raises = raises

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self._raises is not None:
            raise self._raises
        return self._session


class FakeClient:
    def __init__(self, sessions: FakeSessions | None = None):
        self.sessions = sessions or FakeSessions()
        self.v1 = SimpleNamespace(checkout=SimpleNamespace(sessions=self.sessions))


def fake_checkout(client: FakeClient) -> StripeCheckout:
    """A real wrapper around a fake transport, so parameter building is real."""
    return StripeCheckout(
        api_key="sk_test_key", webhook_secret=WEBHOOK_SECRET, client=client
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def sign(payload: bytes, secret: str = WEBHOOK_SECRET, timestamp: int | None = None) -> str:
    """Build the `Stripe-Signature` header Stripe itself would send."""
    t = int(time.time()) if timestamp is None else timestamp
    signed = f"{t}.{payload.decode('utf-8')}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={t},v1={digest}"


def make_user(username, role, **overrides):
    fields = {"email": f"{username}@example.com", "role": role, "is_verified": True}
    fields.update(overrides)
    return User.objects.create_user(username, **fields)


def session_event(
    donation,
    *,
    amount_total=None,
    currency=None,
    payment_status="paid",
    reference=None,
    payment_intent=PAYMENT_INTENT,
    event_id="evt_test_1",
    event_type="checkout.session.completed",
) -> dict:
    """A payload shaped like a real Checkout webhook."""
    key = str(donation.idempotency_key)
    return {
        "id": event_id,
        "object": "event",
        "type": event_type,
        "created": int(time.time()),
        "data": {
            "object": {
                "id": SESSION_ID,
                "object": "checkout.session",
                "client_reference_id": key if reference is None else reference,
                "metadata": {"donation_key": key, "donation_id": str(donation.pk)},
                "payment_status": payment_status,
                "payment_intent": payment_intent,
                "amount_total": int(donation.amount * 100)
                if amount_total is None
                else amount_total,
                "currency": (donation.currency.lower() if currency is None else currency),
            }
        },
    }


# ---------------------------------------------------------------------------
# Amounts
# ---------------------------------------------------------------------------


class ToMinorUnitsTests(TestCase):
    def test_two_decimal_currencies_multiply_by_a_hundred(self):
        cases = [("25.00", "USD", 2500), ("0.50", "GBP", 50), ("1234.56", "EUR", 123456)]
        for amount, currency, expected in cases:
            with self.subTest(currency=currency, amount=amount):
                self.assertEqual(to_minor_units(Decimal(amount), currency), expected)

    def test_the_currency_code_is_case_insensitive(self):
        self.assertEqual(to_minor_units(Decimal("25.00"), "usd"), 2500)

    def test_a_zero_decimal_currency_is_refused_rather_than_scaled(self):
        # Scaling JPY by 100 would charge a hundred times the intended gift.
        with self.assertRaises(PaymentError):
            to_minor_units(Decimal("1000"), "JPY")

    def test_a_three_decimal_currency_is_refused(self):
        with self.assertRaises(PaymentError):
            to_minor_units(Decimal("10.00"), "KWD")

    def test_sub_cent_input_rounds_half_up(self):
        self.assertEqual(to_minor_units(Decimal("10.005"), "USD"), 1001)
        self.assertEqual(to_minor_units(Decimal("10.004"), "USD"), 1000)


# ---------------------------------------------------------------------------
# Wrapper configuration
# ---------------------------------------------------------------------------


@override_settings(STRIPE_SECRET_KEY=None, PAYMENT_WEBHOOK_SECRET=None)
class StripeCheckoutConfigurationTests(TestCase):
    def test_missing_credentials_raise_on_use_not_on_import(self):
        checkout = StripeCheckout()
        with self.assertRaises(PaymentConfigurationError) as ctx:
            checkout.create_checkout_session(
                SimpleNamespace(
                    idempotency_key="k", pk=1, amount=Decimal("1.00"),
                    currency="USD", request_id=None,
                ),
                success_url="https://e.com/s",
                cancel_url="https://e.com/c",
            )
        self.assertIn("STRIPE_SECRET_KEY", str(ctx.exception))

    def test_an_unset_webhook_secret_refuses_to_verify_anything(self):
        checkout = StripeCheckout(api_key="sk_test_x")
        with self.assertRaises(PaymentConfigurationError):
            checkout.construct_event(b"{}", "t=1,v1=abc")

    def test_repr_leaks_neither_the_key_nor_the_secret(self):
        checkout = StripeCheckout(api_key="sk_live_supersecret", webhook_secret="whsec_supersecret")
        rendered = repr(checkout)
        self.assertNotIn("supersecret", rendered)
        self.assertNotIn("sk_live", rendered)


class StripeCheckoutVerificationTests(TestCase):
    """`construct_event`'s own contract, without going through the view."""

    def test_a_valid_signature_returns_the_event(self):
        checkout = StripeCheckout(webhook_secret=WEBHOOK_SECRET)
        body = json.dumps({"id": "evt_1", "type": "ping"}).encode("utf-8")

        event = checkout.construct_event(body, sign(body))

        self.assertEqual(event["type"], "ping")

    def test_a_bad_signature_raises_our_own_error_type(self):
        # Callers should be able to catch PaymentError without importing
        # stripe, so the SDK's exception must not escape this module.
        checkout = StripeCheckout(webhook_secret=WEBHOOK_SECRET)
        body = b'{"id":"evt_1"}'

        with self.assertRaises(PaymentSignatureError):
            checkout.construct_event(body, sign(body, secret="whsec_wrong"))

    def test_a_donation_defaults_to_stripe(self):
        donor = make_user("defaults", Role.DONOR)
        donation = Donation.objects.create(donor=donor, amount=Decimal("5.00"))

        self.assertEqual(donation.provider, PaymentProvider.STRIPE)


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------


@override_settings(PAYMENT_WEBHOOK_SECRET=WEBHOOK_SECRET)
class StripeWebhookTests(TestCase):
    def setUp(self):
        self.donor = make_user("donor", Role.DONOR)
        self.donation = Donation.objects.create(
            donor=self.donor, amount=Decimal("25.00"), currency="USD"
        )

    def _post(self, payload: dict, *, secret=WEBHOOK_SECRET, header=None, timestamp=None):
        body = json.dumps(payload).encode("utf-8")
        return self.client.post(
            reverse("aid:stripe-webhook"),
            data=body,
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE=(
                header if header is not None else sign(body, secret, timestamp)
            ),
        )

    def _reload(self):
        self.donation.refresh_from_db()
        return self.donation

    # -- Happy path -------------------------------------------------------

    def test_a_valid_signature_settles_the_donation(self):
        response = self._post(session_event(self.donation))

        self.assertEqual(response.status_code, 200)
        donation = self._reload()
        self.assertEqual(donation.status, DonationStatus.SUCCEEDED)
        self.assertIsNotNone(donation.completed_at)
        self.assertEqual(donation.provider_reference, PAYMENT_INTENT)

    def test_an_async_success_also_settles(self):
        response = self._post(
            session_event(self.donation, event_type="checkout.session.async_payment_succeeded")
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._reload().status, DonationStatus.SUCCEEDED)

    def test_the_webhook_does_not_need_a_login(self):
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(self._post(session_event(self.donation)).status_code, 200)

    def test_the_webhook_is_csrf_exempt(self):
        # A CSRF-enforcing client would 403 a protected view. This is the
        # endpoint's real authentication story: the HMAC, not a token.
        strict = Client(enforce_csrf_checks=True)
        body = json.dumps(session_event(self.donation)).encode("utf-8")

        response = strict.post(
            reverse("aid:stripe-webhook"),
            data=body,
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE=sign(body),
        )

        self.assertEqual(response.status_code, 200)

    # -- Signature rejection ----------------------------------------------

    def test_a_tampered_body_is_rejected(self):
        body = json.dumps(session_event(self.donation)).encode("utf-8")
        header = sign(body)

        tampered = json.dumps(
            session_event(self.donation, amount_total=999999)
        ).encode("utf-8")
        response = self.client.post(
            reverse("aid:stripe-webhook"),
            data=tampered,
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE=header,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._reload().status, DonationStatus.PENDING)

    def test_a_signature_from_the_wrong_secret_is_rejected(self):
        response = self._post(session_event(self.donation), secret="whsec_wrong")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._reload().status, DonationStatus.PENDING)

    def test_a_missing_signature_header_is_rejected(self):
        response = self._post(session_event(self.donation), header="")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._reload().status, DonationStatus.PENDING)

    def test_a_garbage_signature_header_is_rejected(self):
        response = self._post(session_event(self.donation), header="not-a-header")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._reload().status, DonationStatus.PENDING)

    def test_a_stale_timestamp_is_rejected_as_a_replay(self):
        # Signed correctly, but an hour old - outside Stripe's 300s tolerance.
        response = self._post(
            session_event(self.donation), timestamp=int(time.time()) - 3600
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._reload().status, DonationStatus.PENDING)

    @override_settings(PAYMENT_WEBHOOK_SECRET="")
    def test_an_unset_secret_fails_closed(self):
        response = self._post(session_event(self.donation))

        self.assertEqual(response.status_code, 503)
        self.assertEqual(self._reload().status, DonationStatus.PENDING)

    # -- Payload handling -------------------------------------------------

    def test_a_get_is_not_allowed(self):
        self.assertEqual(self.client.get(reverse("aid:stripe-webhook")).status_code, 405)

    def test_an_amount_that_disagrees_with_our_row_is_refused(self):
        response = self._post(session_event(self.donation, amount_total=100))

        # Acknowledged (a retry would never fix a mismatch) but not applied.
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._reload().status, DonationStatus.PENDING)

    def test_a_currency_that_disagrees_with_our_row_is_refused(self):
        response = self._post(session_event(self.donation, currency="eur"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._reload().status, DonationStatus.PENDING)

    def test_an_unpaid_session_does_not_settle(self):
        response = self._post(session_event(self.donation, payment_status="unpaid"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._reload().status, DonationStatus.PENDING)

    def test_a_replay_leaves_one_settlement(self):
        event = session_event(self.donation)

        self._post(event)
        first = self._reload().completed_at
        response = self._post(event)

        self.assertEqual(response.status_code, 200)
        donation = self._reload()
        self.assertEqual(donation.status, DonationStatus.SUCCEEDED)
        self.assertEqual(donation.completed_at, first)

    def test_an_unknown_donation_reference_is_acknowledged(self):
        response = self._post(session_event(self.donation, reference=str(uuid.uuid4())))

        # 200, not 4xx: this will never become known, so a retry is pointless.
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._reload().status, DonationStatus.PENDING)

    def test_a_non_settlement_event_is_ignored(self):
        response = self._post(
            session_event(self.donation, event_type="checkout.session.expired")
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._reload().status, DonationStatus.PENDING)


# ---------------------------------------------------------------------------
# Session creation
# ---------------------------------------------------------------------------


@override_settings(
    STRIPE_SECRET_KEY="sk_test_key", PAYMENT_WEBHOOK_SECRET=WEBHOOK_SECRET
)
class StripeCheckoutSessionViewTests(TestCase):
    def setUp(self):
        self.donor = make_user("donor", Role.DONOR)
        self.other_donor = make_user("donor2", Role.DONOR)
        self.donation = Donation.objects.create(
            donor=self.donor, amount=Decimal("25.00"), currency="USD"
        )
        self.client.force_login(self.donor)

    def _url(self, donation=None):
        return reverse(
            "aid:donation-stripe-session",
            kwargs={"key": (donation or self.donation).idempotency_key},
        )

    def _post(self, donation=None, client=None):
        with patch(
            "aid.views.StripeCheckout.from_settings",
            return_value=fake_checkout(client or FakeClient()),
        ):
            return self.client.post(self._url(donation))

    def test_a_donor_is_redirected_to_the_provider(self):
        response = self._post()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], SESSION_URL)

    def test_the_session_id_is_recorded_and_status_is_untouched(self):
        self._post()

        self.donation.refresh_from_db()
        self.assertEqual(self.donation.payment_token, SESSION_ID)
        # Opening a session is not a payment.
        self.assertEqual(self.donation.status, DonationStatus.PENDING)

    def test_the_session_carries_our_reference_and_an_idempotency_key(self):
        client = FakeClient()
        self._post(client=client)

        call = client.sessions.calls[0]
        self.assertEqual(call["client_reference_id"], str(self.donation.idempotency_key))
        self.assertEqual(call["metadata"]["donation_key"], str(self.donation.idempotency_key))
        self.assertEqual(
            call["idempotency_key"], f"checkout-{self.donation.idempotency_key}"
        )
        self.assertEqual(call["mode"], "payment")
        self.assertEqual(call["line_items"][0]["price_data"]["unit_amount"], 2500)
        self.assertEqual(call["line_items"][0]["price_data"]["currency"], "usd")

    def test_another_donors_key_is_not_found(self):
        theirs = Donation.objects.create(
            donor=self.other_donor, amount=Decimal("5.00")
        )

        self.assertEqual(self._post(theirs).status_code, 404)

    def test_a_settled_donation_cannot_open_a_second_session(self):
        self.donation.status = DonationStatus.SUCCEEDED
        self.donation.save(update_fields=["status"])
        client = FakeClient()

        self._post(client=client)

        self.assertEqual(client.sessions.calls, [])

    def test_an_amount_outside_the_configured_bounds_is_refused(self):
        donation = Donation.objects.create(
            donor=self.donor, amount=Decimal("0.01"), currency="USD"
        )
        client = FakeClient()

        self._post(donation, client=client)

        self.assertEqual(client.sessions.calls, [])
        donation.refresh_from_db()
        self.assertEqual(donation.status, DonationStatus.PENDING)

    def test_a_currency_outside_the_allowlist_is_refused(self):
        donation = Donation.objects.create(
            donor=self.donor, amount=Decimal("25.00"), currency="XYZ"
        )
        client = FakeClient()

        self._post(donation, client=client)

        self.assertEqual(client.sessions.calls, [])

    def test_a_provider_failure_does_not_500(self):
        failing = FakeClient(FakeSessions(raises=stripe.APIConnectionError("down")))

        response = self._post(client=failing)

        self.assertEqual(response.status_code, 302)
        self.donation.refresh_from_db()
        self.assertEqual(self.donation.status, DonationStatus.PENDING)

    def test_an_unverified_donor_cannot_open_a_session(self):
        unverified = make_user("unverified", Role.DONOR, is_verified=False)
        self.client.force_login(unverified)
        client = FakeClient()

        response = self._post(client=client)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(client.sessions.calls, [])

    def test_a_get_is_not_allowed(self):
        self.assertEqual(self.client.get(self._url()).status_code, 405)


# ---------------------------------------------------------------------------
# The checkout page
# ---------------------------------------------------------------------------


@override_settings(PAYMENT_WEBHOOK_SECRET=WEBHOOK_SECRET)
class CheckoutPageTests(TestCase):
    def setUp(self):
        self.donor = make_user("donor", Role.DONOR)
        self.donation = Donation.objects.create(
            donor=self.donor, amount=Decimal("25.00")
        )
        self.client.force_login(self.donor)
        self.url = reverse(
            "aid:donation-checkout", kwargs={"key": self.donation.idempotency_key}
        )

    @override_settings(STRIPE_SECRET_KEY="sk_test_key")
    def test_the_pay_button_is_offered_when_stripe_is_configured(self):
        response = self.client.get(self.url)

        self.assertTrue(response.context["stripe_ready"])
        self.assertContains(
            response,
            reverse(
                "aid:donation-stripe-session",
                kwargs={"key": self.donation.idempotency_key},
            ),
        )

    @override_settings(STRIPE_SECRET_KEY=None)
    def test_the_pay_button_is_withheld_without_credentials(self):
        # The page must not offer an action that is guaranteed to fail, so an
        # unconfigured deploy falls back to the token seam instead.
        response = self.client.get(self.url)

        self.assertFalse(response.context["stripe_ready"])
        self.assertContains(response, "Provider payment element")

    @override_settings(STRIPE_SECRET_KEY="sk_test_key", PAYMENT_WEBHOOK_SECRET="")
    def test_a_missing_webhook_secret_also_withholds_the_button(self):
        # Half-configured is worse than unconfigured: a session could be opened
        # that no webhook is able to settle.
        response = self.client.get(self.url)

        self.assertFalse(response.context["stripe_ready"])


# ---------------------------------------------------------------------------
# The invariant
# ---------------------------------------------------------------------------

@override_settings(
    STRIPE_SECRET_KEY="sk_test_key", PAYMENT_WEBHOOK_SECRET=WEBHOOK_SECRET
)
class BrowserCannotSettleTests(TestCase):
    """Nothing reachable from a session may write SUCCEEDED."""

    def setUp(self):
        self.donor = make_user("donor", Role.DONOR)
        self.donation = Donation.objects.create(
            donor=self.donor, amount=Decimal("25.00"), currency="USD"
        )
        self.client.force_login(self.donor)

    def test_returning_from_the_provider_with_a_session_id_settles_nothing(self):
        # The success URL is attacker-controlled: anyone can type it, with any
        # session id. It must be inert.
        url = reverse(
            "aid:donation-checkout", kwargs={"key": self.donation.idempotency_key}
        )

        response = self.client.get(url, {"session_id": SESSION_ID})

        self.assertEqual(response.status_code, 200)
        self.donation.refresh_from_db()
        self.assertEqual(self.donation.status, DonationStatus.PENDING)
        self.assertIsNone(self.donation.completed_at)

    def test_the_token_view_never_settles(self):
        self.client.post(
            reverse(
                "aid:donation-token", kwargs={"key": self.donation.idempotency_key}
            ),
            {"payment_token": "tok_whatever"},
        )

        self.donation.refresh_from_db()
        self.assertEqual(self.donation.status, DonationStatus.PENDING)
