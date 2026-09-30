from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase, override_settings
from twilio.base.exceptions import TwilioRestException

from accounts.models import AlertChannel, Role
from aid.models import RequestForHelp, Urgency
from notifications.matching import find_nearby_volunteers, haversine_km
from notifications.models import DeliveryStatus, NotificationDelivery
from notifications.services import (
    NotificationConfigurationError,
    NotificationError,
    TwilioNotifier,
    normalize_e164,
    redact,
)
from notifications.tasks import send_alert

User = get_user_model()

SPRINGFIELD = (Decimal("39.781700"), Decimal("-89.650100"))
PEORIA = (Decimal("40.693600"), Decimal("-89.589000"))  # ~102 km from Springfield


class FakeMessages:
    def __init__(self, sid: str = "SM_test_sid", raises: Exception | None = None):
        self.calls: list[dict] = []
        self._sid = sid
        self._raises = raises

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self._raises is not None:
            raise self._raises
        return SimpleNamespace(sid=self._sid)


class FakeClient:
    def __init__(self, **kwargs):
        self.messages = FakeMessages(**kwargs)


def make_volunteer(username: str, **overrides):
    fields = {
        "email": f"{username}@example.com",
        "role": Role.VOLUNTEER,
        "is_verified": True,
        "alerts_opt_in": True,
        "phone_number": "+15550100006",
        "city": "Springfield",
        "country": "US",
        "latitude": SPRINGFIELD[0],
        "longitude": SPRINGFIELD[1],
    }
    fields.update(overrides)
    return User.objects.create_user(username, **fields)


def make_request(recipient, **overrides):
    fields = {
        "requester": recipient,
        "title": "Groceries for two weeks",
        "description": "Lost work after surgery.",
        "city": "Springfield",
        "country": "US",
        "urgency": Urgency.CRITICAL,
        "latitude": SPRINGFIELD[0],
        "longitude": SPRINGFIELD[1],
    }
    fields.update(overrides)
    return RequestForHelp.objects.create(**fields)


class NormalizeE164Tests(TestCase):
    def test_accepts_the_shapes_people_type(self):
        for raw in (
            "+15550100006",
            "+1 (555) 010-0006",
            "+1-555-010-0006",
            " +1 555 010 0006 ",
            "whatsapp:+15550100006",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_e164(raw), "+15550100006")

    def test_expands_the_00_international_prefix(self):
        self.assertEqual(normalize_e164("00447911123456"), "+447911123456")

    def test_rejects_numbers_that_could_not_be_dialled(self):
        for raw in ("", "   ", "5550100006", "+0123456789", "not-a-number", "+1"):
            with self.subTest(raw=raw):
                with self.assertRaises(NotificationError):
                    normalize_e164(raw)

    def test_error_message_does_not_leak_the_full_number(self):
        # 16 digits - one past the E.164 maximum, so it is genuinely invalid.
        # (A 15-digit number is legal and would be accepted.)
        with self.assertRaises(NotificationError) as ctx:
            normalize_e164("+1555010000699912")
        self.assertNotIn("555010000699912", str(ctx.exception))


class RedactTests(TestCase):
    def test_keeps_only_the_country_code_and_last_two_digits(self):
        self.assertEqual(redact("+15550100006"), "+1555*****06")

    def test_short_values_are_fully_hidden(self):
        self.assertEqual(redact("123"), "***")
        self.assertEqual(redact(None), "***")


class TwilioNotifierTests(TestCase):
    def _notifier(self, **kwargs):
        client = kwargs.pop("client", None) or FakeClient()
        return (
            TwilioNotifier(
                account_sid="AC_test",
                auth_token="token_test",
                from_number="+15005550006",
                whatsapp_number="+15005550006",
                client=client,
            ),
            client,
        )

    def test_send_urgent_sms_passes_normalised_destination(self):
        notifier, client = self._notifier()
        sid = notifier.send_urgent_sms("+1 (555) 010-0006", "Help needed.")

        self.assertEqual(sid, "SM_test_sid")
        self.assertEqual(len(client.messages.calls), 1)
        call = client.messages.calls[0]
        self.assertEqual(call["to"], "+15550100006")
        self.assertEqual(call["from_"], "+15005550006")
        self.assertEqual(call["body"], "Help needed.")

    def test_send_whatsapp_alert_prefixes_both_ends(self):
        notifier, client = self._notifier()
        notifier.send_whatsapp_alert("+15550100006", "Help needed.")

        call = client.messages.calls[0]
        self.assertEqual(call["to"], "whatsapp:+15550100006")
        self.assertEqual(call["from_"], "whatsapp:+15005550006")

    def test_empty_message_is_refused(self):
        notifier, client = self._notifier()
        with self.assertRaises(NotificationError):
            notifier.send_urgent_sms("+15550100006", "   ")
        self.assertEqual(client.messages.calls, [])

    def test_twilio_error_becomes_a_notification_error(self):
        client = FakeClient(
            raises=TwilioRestException(400, "https://api.twilio.com/x", "bad", code=21211)
        )
        notifier, _ = self._notifier(client=client)

        with self.assertRaises(NotificationError) as ctx:
            notifier.send_urgent_sms("+15550100006", "Help needed.")
        self.assertIn("21211", str(ctx.exception))
        # The wrapped Twilio exception can carry the raw number; ours must not.
        self.assertNotIn("+15550100006", str(ctx.exception))

    @override_settings(TWILIO_ACCOUNT_SID=None, TWILIO_AUTH_TOKEN=None, TWILIO_NUMBER=None)
    def test_missing_credentials_raise_on_use_not_on_import(self):
        notifier = TwilioNotifier()
        with self.assertRaises(NotificationConfigurationError) as ctx:
            notifier.send_urgent_sms("+15550100006", "Help needed.")
        message = str(ctx.exception)
        for name in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_NUMBER"):
            self.assertIn(name, message)

    def test_repr_never_exposes_the_auth_token(self):
        notifier, _ = self._notifier()
        self.assertNotIn("token_test", repr(notifier))


class MatchingTests(TestCase):
    def test_haversine_matches_a_known_distance(self):
        # London to Paris is about 344 km.
        distance = haversine_km(51.5074, -0.1278, 48.8566, 2.3522)
        self.assertTrue(340 < distance < 348, distance)

    def test_zero_for_the_same_point(self):
        self.assertAlmostEqual(haversine_km(39.78, -89.65, 39.78, -89.65), 0.0, places=6)

    def test_volunteer_inside_the_radius_is_matched(self):
        volunteer = make_volunteer("near")
        recipient = User.objects.create_user("r1", email="r1@example.com", role=Role.RECIPIENT)
        request = make_request(recipient)

        self.assertEqual(find_nearby_volunteers(request), [volunteer])

    def test_volunteer_outside_the_radius_is_excluded(self):
        make_volunteer("far", latitude=PEORIA[0], longitude=PEORIA[1])
        recipient = User.objects.create_user("r2", email="r2@example.com", role=Role.RECIPIENT)
        request = make_request(recipient)

        self.assertEqual(find_nearby_volunteers(request, radius_km=25), [])

    def test_widening_the_radius_picks_up_the_distant_volunteer(self):
        volunteer = make_volunteer("far2", latitude=PEORIA[0], longitude=PEORIA[1])
        recipient = User.objects.create_user("r3", email="r3@example.com", role=Role.RECIPIENT)
        request = make_request(recipient)

        self.assertEqual(find_nearby_volunteers(request, radius_km=150), [volunteer])

    def test_opted_out_volunteer_is_never_matched(self):
        make_volunteer("optout", alerts_opt_in=False)
        recipient = User.objects.create_user("r4", email="r4@example.com", role=Role.RECIPIENT)
        self.assertEqual(find_nearby_volunteers(make_request(recipient)), [])

    def test_unverified_volunteer_is_never_matched(self):
        make_volunteer("unverified", is_verified=False)
        recipient = User.objects.create_user("r5", email="r5@example.com", role=Role.RECIPIENT)
        self.assertEqual(find_nearby_volunteers(make_request(recipient)), [])

    def test_volunteer_without_a_phone_number_is_never_matched(self):
        make_volunteer("nophone", phone_number="")
        recipient = User.objects.create_user("r6", email="r6@example.com", role=Role.RECIPIENT)
        self.assertEqual(find_nearby_volunteers(make_request(recipient)), [])

    def test_donors_are_never_matched(self):
        User.objects.create_user(
            "donor1",
            email="donor1@example.com",
            role=Role.DONOR,
            is_verified=True,
            phone_number="+15550100007",
            latitude=SPRINGFIELD[0],
            longitude=SPRINGFIELD[1],
        )
        recipient = User.objects.create_user("r7", email="r7@example.com", role=Role.RECIPIENT)
        self.assertEqual(find_nearby_volunteers(make_request(recipient)), [])

    def test_falls_back_to_city_when_the_request_has_no_coordinates(self):
        volunteer = make_volunteer("bycity")
        recipient = User.objects.create_user("r8", email="r8@example.com", role=Role.RECIPIENT)
        request = make_request(recipient, latitude=None, longitude=None, city="Springfield")

        self.assertEqual(find_nearby_volunteers(request), [volunteer])

    def test_falls_back_to_country_when_the_city_does_not_match(self):
        volunteer = make_volunteer("bycountry", city="Peoria")
        recipient = User.objects.create_user("r9", email="r9@example.com", role=Role.RECIPIENT)
        request = make_request(recipient, latitude=None, longitude=None, city="Springfield")

        self.assertEqual(find_nearby_volunteers(request), [volunteer])

    def test_matches_nobody_rather_than_everybody_when_nothing_is_known(self):
        make_volunteer("somewhere", city="Peoria", country="US")
        recipient = User.objects.create_user("r10", email="r10@example.com", role=Role.RECIPIENT)
        request = make_request(
            recipient, latitude=None, longitude=None, city="", country=""
        )

        self.assertEqual(find_nearby_volunteers(request), [])


class SignalTests(TestCase):
    def setUp(self):
        self.recipient = User.objects.create_user(
            "recipient", email="recipient@example.com", role=Role.RECIPIENT
        )

    def test_urgent_request_creates_a_delivery_and_enqueues_it(self):
        make_volunteer("v1")
        with patch("notifications.signals.send_alert") as task:
            with self.captureOnCommitCallbacks(execute=True):
                request = make_request(self.recipient)

        delivery = NotificationDelivery.objects.get(request=request)
        self.assertEqual(delivery.status, DeliveryStatus.QUEUED)
        self.assertEqual(delivery.volunteer.username, "v1")
        self.assertEqual(delivery.channel, AlertChannel.WHATSAPP)
        task.delay.assert_called_once_with(delivery.pk)

    def test_low_urgency_does_not_alert(self):
        make_volunteer("v2")
        with patch("notifications.signals.send_alert") as task:
            with self.captureOnCommitCallbacks(execute=True):
                make_request(self.recipient, urgency=Urgency.LOW)

        self.assertEqual(NotificationDelivery.objects.count(), 0)
        task.delay.assert_not_called()

    @override_settings(ALERT_ON_URGENCIES=["CRITICAL"])
    def test_urgency_threshold_is_configurable(self):
        make_volunteer("v3")
        with patch("notifications.signals.send_alert"):
            with self.captureOnCommitCallbacks(execute=True):
                make_request(self.recipient, urgency=Urgency.HIGH)

        self.assertEqual(NotificationDelivery.objects.count(), 0)

    def test_updating_a_request_does_not_alert_again(self):
        make_volunteer("v4")
        with patch("notifications.signals.send_alert") as task:
            with self.captureOnCommitCallbacks(execute=True):
                request = make_request(self.recipient)

        task.reset_mock()
        request.title = "Groceries for three weeks"
        with self.captureOnCommitCallbacks(execute=True):
            request.save()

        task.delay.assert_not_called()
        self.assertEqual(NotificationDelivery.objects.count(), 1)

    def test_no_alerts_when_the_transaction_rolls_back(self):
        make_volunteer("v5")
        with patch("notifications.signals.send_alert") as task:
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    make_request(self.recipient)
                    raise RuntimeError("something failed after the insert")

        # Neither the delivery row nor the enqueue survived the rollback: no
        # SMS goes out about a request that does not exist.
        self.assertEqual(NotificationDelivery.objects.count(), 0)
        task.delay.assert_not_called()

    def test_request_with_no_nearby_volunteers_alerts_nobody(self):
        with patch("notifications.signals.send_alert") as task:
            with self.captureOnCommitCallbacks(execute=True):
                make_request(self.recipient)

        self.assertEqual(NotificationDelivery.objects.count(), 0)
        task.delay.assert_not_called()

    def test_sms_preference_is_honoured(self):
        make_volunteer("v6", alert_channel=AlertChannel.SMS)
        with patch("notifications.signals.send_alert"):
            with self.captureOnCommitCallbacks(execute=True):
                request = make_request(self.recipient)

        delivery = NotificationDelivery.objects.get(request=request)
        self.assertEqual(delivery.channel, AlertChannel.SMS)


class SendAlertTaskTests(TestCase):
    def setUp(self):
        self.recipient = User.objects.create_user(
            "recipient2", email="recipient2@example.com", role=Role.RECIPIENT
        )
        self.volunteer = make_volunteer("taskvol")
        with patch("notifications.signals.send_alert"):
            with self.captureOnCommitCallbacks(execute=True):
                self.request = make_request(self.recipient)
        self.delivery = NotificationDelivery.objects.get(request=self.request)

    def _notifier(self):
        notifier = SimpleNamespace(
            send_whatsapp_alert=lambda *a, **k: "SM_whatsapp",
            send_urgent_sms=lambda *a, **k: "SM_sms",
        )
        return notifier

    def test_successful_send_marks_the_delivery_sent(self):
        with patch(
            "notifications.tasks.TwilioNotifier.from_settings", return_value=self._notifier()
        ):
            send_alert(self.delivery.pk)

        self.delivery.refresh_from_db()
        self.assertEqual(self.delivery.status, DeliveryStatus.SENT)
        self.assertEqual(self.delivery.provider_sid, "SM_whatsapp")
        self.assertIsNotNone(self.delivery.sent_at)
        self.assertEqual(self.delivery.attempts, 1)

    def test_a_redelivered_task_does_not_send_twice(self):
        with patch(
            "notifications.tasks.TwilioNotifier.from_settings", return_value=self._notifier()
        ):
            send_alert(self.delivery.pk)
        self.delivery.refresh_from_db()
        first_sid = self.delivery.provider_sid

        notifier = self._notifier()
        notifier.send_whatsapp_alert = lambda *a, **k: self.fail("sent twice")
        with patch("notifications.tasks.TwilioNotifier.from_settings", return_value=notifier):
            result = send_alert(self.delivery.pk)

        self.assertEqual(result, "already-handled")
        self.delivery.refresh_from_db()
        self.assertEqual(self.delivery.provider_sid, first_sid)

    def test_volunteer_without_a_number_is_skipped(self):
        self.volunteer.phone_number = ""
        self.volunteer.save(update_fields=["phone_number"])

        send_alert(self.delivery.pk)

        self.delivery.refresh_from_db()
        self.assertEqual(self.delivery.status, DeliveryStatus.SKIPPED)

    def test_failure_is_recorded_and_retried(self):
        notifier = SimpleNamespace(
            send_whatsapp_alert=lambda *a, **k: (_ for _ in ()).throw(
                NotificationError("Twilio rejected the message to +1555*****06 (code 21211)")
            )
        )
        with patch("notifications.tasks.TwilioNotifier.from_settings", return_value=notifier):
            with self.assertRaises((NotificationError, Retry)):
                send_alert(self.delivery.pk)

        self.delivery.refresh_from_db()
        self.assertEqual(self.delivery.status, DeliveryStatus.FAILED)
        self.assertEqual(self.delivery.attempts, 1)
        self.assertIn("21211", self.delivery.error)

    def test_missing_delivery_is_not_an_error(self):
        self.assertEqual(send_alert(999999), "missing")


class MessageBodyTests(TestCase):
    def setUp(self):
        self.recipient = User.objects.create_user(
            "recipient3", email="recipient3@example.com", role=Role.RECIPIENT
        )

    def test_sms_body_withholds_the_address_and_description(self):
        from notifications.messages import render_alert_body

        request = make_request(self.recipient, address_line="742 Evergreen Terrace")
        body = render_alert_body(request, AlertChannel.SMS)

        self.assertIn("CRITICAL", body)
        self.assertIn("Springfield", body)
        self.assertIn("STOP", body)
        self.assertNotIn("Evergreen", body)
        self.assertNotIn("surgery", body)

    def test_whatsapp_body_includes_the_description_but_not_the_address(self):
        from notifications.messages import render_alert_body

        request = make_request(self.recipient, address_line="742 Evergreen Terrace")
        body = render_alert_body(request, AlertChannel.WHATSAPP)

        self.assertIn("surgery", body)
        self.assertNotIn("Evergreen", body)
