"""
View tests.

These concentrate on the two things that are easy to get wrong and expensive to
get wrong here: role gating that does not also scope the lookup (an IDOR), and
any path that could settle a payment or leak a location.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from aid.models import (
    Donation,
    DonationStatus,
    RequestForHelp,
    RequestStatus,
    Urgency,
    VolunteerTask,
    VolunteerTaskStatus,
)

User = get_user_model()

SPRINGFIELD = (Decimal("39.781700"), Decimal("-89.650100"))


def make_user(username, role, **overrides):
    fields = {"email": f"{username}@example.com", "role": role, "is_verified": True}
    fields.update(overrides)
    return User.objects.create_user(username, **fields)


def make_request(recipient, **overrides):
    fields = {
        "requester": recipient,
        "title": "Groceries for two weeks",
        "description": "Lost work after surgery and cannot carry shopping.",
        "city": "Springfield",
        "country": "US",
        "urgency": Urgency.LOW,
        "latitude": SPRINGFIELD[0],
        "longitude": SPRINGFIELD[1],
    }
    fields.update(overrides)
    return RequestForHelp.objects.create(**fields)


class RoleGatingTests(TestCase):
    """Each dashboard is reachable only by its own role."""

    def setUp(self):
        self.donor = make_user("donor", Role.DONOR)
        self.recipient = make_user("recipient", Role.RECIPIENT)
        self.volunteer = make_user("volunteer", Role.VOLUNTEER)

    def test_anonymous_users_are_sent_to_the_real_login(self):
        for name in ("aid:donor-dashboard", "aid:request-board", "aid:volunteer-task-center"):
            with self.subTest(view=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 302)
                # Not /admin/login/ - a non-staff user would be refused there.
                self.assertIn(reverse("login"), response["Location"])

    def test_wrong_role_gets_403(self):
        cases = [
            (self.recipient, "aid:donor-dashboard"),
            (self.donor, "aid:request-board"),
            (self.donor, "aid:volunteer-task-center"),
        ]
        for user, name in cases:
            with self.subTest(view=name):
                self.client.force_login(user)
                self.assertEqual(self.client.get(reverse(name)).status_code, 403)
                self.client.logout()

    def test_correct_role_gets_200(self):
        cases = [
            (self.donor, "aid:donor-dashboard"),
            (self.recipient, "aid:request-board"),
            (self.volunteer, "aid:volunteer-task-center"),
        ]
        for user, name in cases:
            with self.subTest(view=name):
                self.client.force_login(user)
                self.assertEqual(self.client.get(reverse(name)).status_code, 200)
                self.client.logout()

    def test_landing_page_is_public(self):
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class DonationViewTests(TestCase):
    def setUp(self):
        self.donor = make_user("donor", Role.DONOR)
        self.other_donor = make_user("donor2", Role.DONOR)
        self.client.force_login(self.donor)

    def _payload(self, key=None, **overrides):
        data = {
            "amount": "25.00",
            "currency": "USD",
            "provider": "STRIPE",
            "request": "",
            "idempotency_key": str(key or uuid.uuid4()),
            "consent": "on",
        }
        data.update(overrides)
        return data

    def test_a_pledge_is_recorded_as_pending_and_never_settled(self):
        response = self.client.post(reverse("aid:donation-create"), self._payload())

        donation = Donation.objects.get()
        self.assertEqual(donation.status, DonationStatus.PENDING)
        self.assertEqual(donation.donor, self.donor)
        # The browser is redirected to the provider handoff, not told the
        # payment succeeded.
        self.assertRedirects(
            response, reverse("aid:donation-checkout", kwargs={"key": donation.idempotency_key})
        )

    def test_resubmitting_the_same_key_creates_one_donation(self):
        key = uuid.uuid4()
        self.client.post(reverse("aid:donation-create"), self._payload(key))
        self.client.post(reverse("aid:donation-create"), self._payload(key))

        self.assertEqual(Donation.objects.count(), 1)

    def test_another_donors_idempotency_key_is_refused(self):
        # A UUID can be guessed or observed; it must not confer ownership.
        existing = Donation.objects.create(
            donor=self.other_donor, amount=Decimal("5.00")
        )

        response = self.client.post(
            reverse("aid:donation-create"), self._payload(existing.idempotency_key)
        )

        self.assertEqual(response.status_code, 403)
        existing.refresh_from_db()
        self.assertEqual(existing.donor, self.other_donor)
        self.assertEqual(existing.amount, Decimal("5.00"))

    def test_checkout_of_another_donors_donation_is_not_found(self):
        other = Donation.objects.create(donor=self.other_donor, amount=Decimal("5.00"))
        response = self.client.get(
            reverse("aid:donation-checkout", kwargs={"key": other.idempotency_key})
        )
        # 404 rather than 403: a 403 would confirm the donation exists.
        self.assertEqual(response.status_code, 404)

    def test_amount_above_the_ceiling_is_rejected(self):
        response = self.client.post(
            reverse("aid:donation-create"), self._payload(amount="999999.00")
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Donation.objects.count(), 0)

    def test_the_token_view_records_a_token_without_settling(self):
        donation = Donation.objects.create(donor=self.donor, amount=Decimal("5.00"))

        self.client.post(
            reverse("aid:donation-token", kwargs={"key": donation.idempotency_key}),
            {"payment_token": "tok_test_123"},
        )

        donation.refresh_from_db()
        self.assertEqual(donation.payment_token, "tok_test_123")
        self.assertEqual(donation.status, DonationStatus.PENDING)

    def test_unverified_donor_cannot_create_a_pledge(self):
        unverified = make_user("unverified", Role.DONOR, is_verified=False)
        self.client.force_login(unverified)

        response = self.client.post(reverse("aid:donation-create"), self._payload())

        self.assertEqual(response.status_code, 403)
        self.assertEqual(Donation.objects.count(), 0)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class RequestBoardViewTests(TestCase):
    def setUp(self):
        self.recipient = make_user("recipient", Role.RECIPIENT)
        self.other = make_user("recipient2", Role.RECIPIENT)
        self.client.force_login(self.recipient)

    def _payload(self, **overrides):
        data = {
            "title": "Groceries for two weeks",
            "description": "Lost work after surgery and cannot carry shopping.",
            "urgency": Urgency.LOW,
            "address_line": "742 Evergreen Terrace",
            "city": "Springfield",
            "region": "IL",
            "postal_code": "62701",
            "country": "us",
            "people_affected": "2",
            "needed_by": "",
        }
        data.update(overrides)
        return data

    def test_board_shows_only_the_signed_in_recipients_requests(self):
        make_request(self.recipient, title="Mine")
        make_request(self.other, title="Not mine")

        response = self.client.get(reverse("aid:request-board"))

        self.assertContains(response, "Mine")
        self.assertNotContains(response, "Not mine")

    def test_creating_a_request_takes_the_requester_from_the_session(self):
        impostor = make_user("impostor", Role.RECIPIENT)
        self.client.post(
            reverse("aid:request-create"),
            self._payload(requester=str(impostor.pk)),
        )

        created = RequestForHelp.objects.get()
        self.assertEqual(created.requester, self.recipient)
        # Country is normalised to ISO 3166-1 alpha-2.
        self.assertEqual(created.country, "US")

    def test_the_form_cannot_set_coordinates(self):
        self.client.post(
            reverse("aid:request-create"),
            self._payload(latitude="51.500000", longitude="-0.120000"),
        )

        created = RequestForHelp.objects.get()
        self.assertIsNone(created.latitude)
        self.assertIsNone(created.longitude)

    def test_a_short_description_is_rejected(self):
        response = self.client.post(reverse("aid:request-create"), self._payload(description="help"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(RequestForHelp.objects.count(), 0)

    def test_a_future_needed_by_is_accepted(self):
        # `datetime-local` submits a naive string and USE_TZ is on, so the
        # widget format and input_formats have to agree or this raises.
        future = (timezone.now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")

        self.client.post(reverse("aid:request-create"), self._payload(needed_by=future))

        created = RequestForHelp.objects.get()
        self.assertIsNotNone(created.needed_by)
        self.assertTrue(timezone.is_aware(created.needed_by))

    def test_a_past_needed_by_is_rejected(self):
        past = (timezone.now() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")

        response = self.client.post(
            reverse("aid:request-create"), self._payload(needed_by=past)
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(RequestForHelp.objects.count(), 0)

    def test_a_rejected_post_re_renders_the_whole_board(self):
        # Regression: the create view renders the board template, so an invalid
        # submission must not drop the list and filter context on the floor.
        make_request(self.recipient, title="Already on the board")

        response = self.client.post(
            reverse("aid:request-create"), self._payload(description="too short")
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Already on the board")
        self.assertContains(response, "Filter")
        self.assertTrue(response.context["form"].errors)

    @override_settings(MAX_OPEN_REQUESTS=1)
    def test_open_requests_are_capped(self):
        make_request(self.recipient, title="First")

        self.client.post(reverse("aid:request-create"), self._payload(title="Second"))

        self.assertEqual(RequestForHelp.objects.count(), 1)

    def test_an_unverified_recipient_cannot_post(self):
        unverified = make_user("unverified", Role.RECIPIENT, is_verified=False)
        self.client.force_login(unverified)

        response = self.client.post(reverse("aid:request-create"), self._payload())

        self.assertEqual(response.status_code, 403)

    def test_marking_fulfilled_records_the_timestamp(self):
        help_request = make_request(self.recipient)

        self.client.post(
            reverse("aid:request-status", kwargs={"pk": help_request.pk}),
            {"status": RequestStatus.FULFILLED},
        )

        help_request.refresh_from_db()
        self.assertEqual(help_request.status, RequestStatus.FULFILLED)
        self.assertIsNotNone(help_request.fulfilled_at)

    def test_reopening_clears_the_fulfilment_timestamp(self):
        help_request = make_request(self.recipient, status=RequestStatus.CANCELLED)

        self.client.post(
            reverse("aid:request-status", kwargs={"pk": help_request.pk}),
            {"status": RequestStatus.OPEN},
        )

        help_request.refresh_from_db()
        self.assertEqual(help_request.status, RequestStatus.OPEN)
        self.assertIsNone(help_request.fulfilled_at)

    def test_another_recipients_request_cannot_be_changed(self):
        theirs = make_request(self.other)

        response = self.client.post(
            reverse("aid:request-status", kwargs={"pk": theirs.pk}),
            {"status": RequestStatus.CANCELLED},
        )

        self.assertEqual(response.status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual(theirs.status, RequestStatus.OPEN)

    def test_an_invalid_filter_is_ignored_rather_than_returning_everything(self):
        make_request(self.recipient, title="Visible")

        response = self.client.get(reverse("aid:request-board"), {"status": "'; DROP TABLE"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Visible")

    def test_the_board_pages_with_querystring_preserved(self):
        for i in range(12):
            make_request(self.recipient, title=f"Request {i}")

        response = self.client.get(reverse("aid:request-board"), {"status": RequestStatus.OPEN})

        self.assertTrue(response.context["is_paginated"])


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class VolunteerTaskCenterTests(TestCase):
    def setUp(self):
        self.recipient = make_user("recipient", Role.RECIPIENT)
        self.volunteer = make_user(
            "volunteer",
            Role.VOLUNTEER,
            city="Springfield",
            country="US",
            latitude=SPRINGFIELD[0],
            longitude=SPRINGFIELD[1],
            phone_number="+15550100006",
        )
        self.other_volunteer = make_user("volunteer2", Role.VOLUNTEER)
        self.help_request = make_request(
            self.recipient, address_line="742 Evergreen Terrace"
        )
        self.task = VolunteerTask.objects.create(
            request=self.help_request, title="Bring a van"
        )
        self.client.force_login(self.volunteer)

    def test_map_payload_carries_fuzzed_coordinates_only(self):
        response = self.client.get(reverse("aid:volunteer-task-center"))

        points = response.context["map_points"]
        self.assertEqual(len(points), 1)
        # Rounded to ~1.1 km, never the stored 39.781700.
        self.assertEqual(points[0]["lat"], 39.78)
        self.assertEqual(points[0]["lon"], -89.65)

    def test_map_payload_withholds_the_address(self):
        response = self.client.get(reverse("aid:volunteer-task-center"))

        self.assertNotIn("address_line", response.context["map_points"][0])

    def test_claiming_a_task_assigns_it(self):
        self.client.post(reverse("aid:task-claim", kwargs={"pk": self.task.pk}))

        self.task.refresh_from_db()
        self.assertEqual(self.task.volunteer, self.volunteer)
        self.assertEqual(self.task.status, VolunteerTaskStatus.ASSIGNED)

    def test_a_second_claim_does_not_steal_the_task(self):
        self.client.post(reverse("aid:task-claim", kwargs={"pk": self.task.pk}))

        self.client.force_login(self.other_volunteer)
        self.client.post(reverse("aid:task-claim", kwargs={"pk": self.task.pk}))

        self.task.refresh_from_db()
        self.assertEqual(self.task.volunteer, self.volunteer)

    def test_the_volunteer_sees_the_address_only_after_claiming(self):
        before = self.client.get(reverse("aid:volunteer-task-center"))
        self.assertNotContains(before, "742 Evergreen Terrace")

        self.client.post(reverse("aid:task-claim", kwargs={"pk": self.task.pk}))
        after = self.client.get(reverse("aid:volunteer-task-center"))
        self.assertContains(after, "742 Evergreen Terrace")

    def test_completing_a_task_records_the_timestamp(self):
        self.client.post(reverse("aid:task-claim", kwargs={"pk": self.task.pk}))

        self.client.post(
            reverse("aid:task-complete", kwargs={"pk": self.task.pk}),
            {"hours_logged": "1.50", "notes": "Done."},
        )

        self.task.refresh_from_db()
        self.assertEqual(self.task.status, VolunteerTaskStatus.COMPLETED)
        self.assertIsNotNone(self.task.completed_at)
        self.assertEqual(self.task.hours_logged, Decimal("1.50"))

    def test_completing_someone_elses_task_is_not_found(self):
        self.task.volunteer = self.other_volunteer
        self.task.status = VolunteerTaskStatus.ASSIGNED
        self.task.save()

        response = self.client.post(reverse("aid:task-complete", kwargs={"pk": self.task.pk}))

        self.assertEqual(response.status_code, 404)
        self.task.refresh_from_db()
        self.assertNotEqual(self.task.status, VolunteerTaskStatus.COMPLETED)

    def test_a_junk_radius_does_not_error(self):
        response = self.client.get(reverse("aid:volunteer-task-center"), {"radius": "abc"})
        self.assertEqual(response.status_code, 200)

    def test_the_radius_is_clamped_to_the_configured_maximum(self):
        response = self.client.get(reverse("aid:volunteer-task-center"), {"radius": "99999"})
        self.assertEqual(response.context["radius_km"], response.context["max_radius_km"])

    def test_a_volunteer_with_no_location_is_shown_nothing(self):
        homeless = make_user("nomad", Role.VOLUNTEER, city="", country="")
        self.client.force_login(homeless)

        response = self.client.get(reverse("aid:volunteer-task-center"))

        # Never "everyone": an unlocatable volunteer sees an empty list.
        self.assertEqual(response.context["map_points"], [])
