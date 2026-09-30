from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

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


def make_user(username, role):
    return User.objects.create_user(username, email=f"{username}@example.com", role=role)


class RequestForHelpTests(TestCase):
    def setUp(self):
        self.recipient = make_user("recipient", Role.RECIPIENT)
        self.request_ = RequestForHelp.objects.create(
            requester=self.recipient,
            title="Groceries for two weeks",
            description="Lost work after surgery.",
            city="Springfield",
            urgency=Urgency.CRITICAL,
        )

    def test_defaults(self):
        self.assertEqual(self.request_.status, RequestStatus.OPEN)
        self.assertEqual(self.request_.people_affected, 1)
        self.assertTrue(self.request_.is_open)
        self.assertFalse(self.request_.is_overdue)

    def test_database_rejects_out_of_range_latitude(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            RequestForHelp.objects.create(
                requester=self.recipient,
                title="Bad coords",
                description="x",
                city="Nowhere",
                latitude=Decimal("120.000000"),
            )

    def test_fulfilled_requires_timestamp(self):
        self.request_.status = RequestStatus.FULFILLED
        with self.assertRaises(ValidationError):
            self.request_.full_clean()

    def test_status_cannot_regress_to_open_with_a_fulfilment_time(self):
        from django.utils import timezone

        self.request_.fulfilled_at = timezone.now()
        with self.assertRaises(ValidationError):
            self.request_.full_clean()


class DonationTests(TestCase):
    def setUp(self):
        self.donor = make_user("donor", Role.DONOR)

    def test_idempotency_key_is_generated_and_unique(self):
        a = Donation.objects.create(donor=self.donor, amount=Decimal("10.00"))
        b = Donation.objects.create(donor=self.donor, amount=Decimal("10.00"))
        self.assertIsNotNone(a.idempotency_key)
        self.assertNotEqual(a.idempotency_key, b.idempotency_key)

    def test_provider_reference_cannot_be_reused(self):
        Donation.objects.create(
            donor=self.donor, amount=Decimal("5.00"), provider_reference="ch_1"
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            Donation.objects.create(
                donor=self.donor, amount=Decimal("5.00"), provider_reference="ch_1"
            )

    def test_database_rejects_zero_amount(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Donation.objects.create(donor=self.donor, amount=Decimal("0.00"))

    def test_completed_at_only_allowed_when_succeeded(self):
        from django.utils import timezone

        with self.assertRaises(IntegrityError), transaction.atomic():
            Donation.objects.create(
                donor=self.donor,
                amount=Decimal("5.00"),
                status=DonationStatus.PENDING,
                completed_at=timezone.now(),
            )

    def test_donor_is_optional_for_anonymous_gifts(self):
        donation = Donation.objects.create(amount=Decimal("25.00"))
        self.assertIsNone(donation.donor)
        self.assertFalse(donation.is_settled)


class VolunteerTaskTests(TestCase):
    def setUp(self):
        self.recipient = make_user("recipient2", Role.RECIPIENT)
        self.volunteer = make_user("volunteer2", Role.VOLUNTEER)
        self.request_ = RequestForHelp.objects.create(
            requester=self.recipient,
            title="Move furniture",
            description="Second-floor walk-up.",
            city="Springfield",
        )

    def test_new_task_is_unclaimed(self):
        task = VolunteerTask.objects.create(request=self.request_, title="Bring a van")
        self.assertTrue(task.is_unclaimed)
        self.assertIsNone(task.volunteer)

    def test_assigned_task_requires_a_volunteer(self):
        task = VolunteerTask(
            request=self.request_,
            title="Bring a van",
            status=VolunteerTaskStatus.ASSIGNED,
        )
        with self.assertRaises(ValidationError):
            task.full_clean()

    def test_database_rejects_negative_hours(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            VolunteerTask.objects.create(
                request=self.request_,
                title="Bad hours",
                volunteer=self.volunteer,
                hours_logged=Decimal("-1.00"),
            )

    def test_completed_requires_timestamp(self):
        task = VolunteerTask(
            request=self.request_,
            title="Done but undated",
            volunteer=self.volunteer,
            status=VolunteerTaskStatus.COMPLETED,
        )
        with self.assertRaises(ValidationError):
            task.full_clean()

    def test_deleting_a_request_cascades_to_its_tasks(self):
        VolunteerTask.objects.create(request=self.request_, title="Bring a van")
        self.request_.delete()
        self.assertEqual(VolunteerTask.objects.count(), 0)
