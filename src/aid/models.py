"""
Core mutual-aid domain: help requests, donations and volunteer tasks.

Money handling note: `Donation` stores a *tokenised* reference to a payment
instrument plus the provider's own charge identifier. No card number, CVV or
bank credential is ever persisted here - that is the payment provider's
responsibility, and keeping it that way keeps this database out of PCI scope.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.models import Role


class Urgency(models.TextChoices):
    """How quickly a request needs attention."""

    LOW = "LOW", _("Low")
    MEDIUM = "MEDIUM", _("Medium")
    HIGH = "HIGH", _("High")
    CRITICAL = "CRITICAL", _("Critical")


class RequestStatus(models.TextChoices):
    OPEN = "OPEN", _("Open")
    IN_PROGRESS = "IN_PROGRESS", _("In progress")
    FULFILLED = "FULFILLED", _("Fulfilled")
    CANCELLED = "CANCELLED", _("Cancelled")
    EXPIRED = "EXPIRED", _("Expired")


class RequestForHelp(models.Model):
    """A person's request for assistance, and where it physically is."""

    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,  # never orphan a request by deleting an account
        related_name="requests_for_help",
        limit_choices_to={"role": Role.RECIPIENT},
    )

    title = models.CharField(_("title"), max_length=200)
    description = models.TextField(
        _("description"),
        help_text=_("What is needed, and any context that helps a donor or volunteer."),
    )

    status = models.CharField(
        _("status"),
        max_length=16,
        choices=RequestStatus.choices,
        default=RequestStatus.OPEN,
        db_index=True,
    )
    urgency = models.CharField(
        _("urgency"),
        max_length=16,
        choices=Urgency.choices,
        default=Urgency.MEDIUM,
        db_index=True,
    )

    # -- Location ---------------------------------------------------------
    address_line = models.CharField(_("address"), max_length=255, blank=True)
    city = models.CharField(_("city"), max_length=120, db_index=True)
    region = models.CharField(_("region / state"), max_length=120, blank=True)
    postal_code = models.CharField(_("postal code"), max_length=20, blank=True)
    country = models.CharField(_("country"), max_length=2, default="US")  # ISO 3166-1 alpha-2

    # Precise coordinates are needed for matching nearby volunteers. Exposing
    # them publicly is a privacy risk: round or fuzz before display, and prefer
    # showing `city` in list views.
    latitude = models.DecimalField(
        _("latitude"), max_digits=9, decimal_places=6, null=True, blank=True
    )
    longitude = models.DecimalField(
        _("longitude"), max_digits=9, decimal_places=6, null=True, blank=True
    )

    # -- Lifecycle --------------------------------------------------------
    people_affected = models.PositiveIntegerField(_("people affected"), default=1)
    needed_by = models.DateTimeField(_("needed by"), null=True, blank=True)
    fulfilled_at = models.DateTimeField(_("fulfilled at"), null=True, blank=True)

    created_at = models.DateTimeField(_("created at"), auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(_("updated at"), auto_now=True)

    class Meta:
        verbose_name = _("request for help")
        verbose_name_plural = _("requests for help")
        # Most urgent and newest first. Urgency is a string column, so ordering
        # on it alphabetically would be meaningless - newest-first is honest.
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "urgency"]),
            models.Index(fields=["status", "created_at"]),
            models.Index(fields=["latitude", "longitude"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(latitude__isnull=True) | Q(latitude__gte=-90, latitude__lte=90),
                name="aid_request_latitude_range",
            ),
            models.CheckConstraint(
                condition=Q(longitude__isnull=True)
                | Q(longitude__gte=-180, longitude__lte=180),
                name="aid_request_longitude_range",
            ),
            models.CheckConstraint(
                condition=Q(people_affected__gte=1),
                name="aid_request_people_affected_positive",
            ),
            # Mirrors clean(): a request cannot be fulfilled without saying when.
            models.CheckConstraint(
                condition=~Q(status=RequestStatus.FULFILLED, fulfilled_at__isnull=True),
                name="aid_request_fulfilled_requires_timestamp",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.title} [{self.get_status_display()}]"

    @property
    def is_open(self) -> bool:
        return self.status in {RequestStatus.OPEN, RequestStatus.IN_PROGRESS}

    @property
    def is_overdue(self) -> bool:
        return bool(
            self.needed_by
            and self.is_open
            and self.needed_by < timezone.now()
        )

    def clean(self) -> None:
        super().clean()
        if self.status == RequestStatus.FULFILLED and self.fulfilled_at is None:
            raise ValidationError(
                {"fulfilled_at": _("A fulfilled request must record when it was fulfilled.")}
            )
        if (
            self.fulfilled_at is not None
            and self.status != RequestStatus.FULFILLED
        ):
            raise ValidationError(
                {"status": _("Only a fulfilled request may have a fulfilment time.")}
            )


class PaymentProvider(models.TextChoices):
    STRIPE = "STRIPE", _("Stripe")
    PAYPAL = "PAYPAL", _("PayPal")
    OTHER = "OTHER", _("Other")


class DonationStatus(models.TextChoices):
    PENDING = "PENDING", _("Pending")
    SUCCEEDED = "SUCCEEDED", _("Succeeded")
    FAILED = "FAILED", _("Failed")
    REFUNDED = "REFUNDED", _("Refunded")
    CANCELLED = "CANCELLED", _("Cancelled")


class Donation(models.Model):
    """
    A gift of money, in whatever state the payment provider last told us.

    The provider is the source of truth for `status`: rows are created PENDING
    and only move to SUCCEEDED when a webhook confirms the charge. Never mark
    a donation successful from a browser redirect alone.
    """

    donor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,  # keep the financial record if the account goes
        null=True,
        blank=True,
        related_name="donations",
        limit_choices_to={"role": Role.DONOR},
    )
    # Null means an undesignated gift to the general fund.
    request = models.ForeignKey(
        RequestForHelp,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="donations",
    )

    amount = models.DecimalField(
        _("amount"),
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    currency = models.CharField(_("currency"), max_length=3, default="USD")  # ISO 4217

    status = models.CharField(
        _("status"),
        max_length=16,
        choices=DonationStatus.choices,
        default=DonationStatus.PENDING,
        db_index=True,
    )
    provider = models.CharField(
        _("payment provider"),
        max_length=16,
        choices=PaymentProvider.choices,
        default=PaymentProvider.STRIPE,
    )

    # -- Payment references ----------------------------------------------
    # A provider-issued token representing the payment instrument. This is a
    # reference, not a credential: it is useless without the provider secret,
    # which lives outside this database.
    payment_token = models.CharField(
        _("payment token"),
        max_length=255,
        blank=True,
        db_index=True,
        help_text=_("Provider-issued token for the payment instrument. Never a card number."),
    )
    # The provider's identifier for the resulting charge/transaction, used to
    # reconcile webhooks. Unique so a replayed webhook cannot double-apply.
    provider_reference = models.CharField(
        _("provider reference"),
        max_length=255,
        unique=True,
        null=True,
        blank=True,
    )
    # Generated by us before talking to the provider, so a retried request
    # cannot create two charges for one intended gift.
    idempotency_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)

    created_at = models.DateTimeField(_("created at"), auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(_("updated at"), auto_now=True)
    completed_at = models.DateTimeField(_("completed at"), null=True, blank=True)

    class Meta:
        verbose_name = _("donation")
        verbose_name_plural = _("donations")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "created_at"]),
            models.Index(fields=["donor", "status"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=0),
                name="aid_donation_amount_positive",
            ),
            models.CheckConstraint(
                condition=Q(status=DonationStatus.SUCCEEDED) | Q(completed_at__isnull=True),
                name="aid_donation_completed_only_when_succeeded",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.amount} {self.currency} ({self.get_status_display()})"

    @property
    def is_settled(self) -> bool:
        return self.status == DonationStatus.SUCCEEDED


class VolunteerTaskStatus(models.TextChoices):
    OPEN = "OPEN", _("Open")
    ASSIGNED = "ASSIGNED", _("Assigned")
    IN_PROGRESS = "IN_PROGRESS", _("In progress")
    COMPLETED = "COMPLETED", _("Completed")
    CANCELLED = "CANCELLED", _("Cancelled")


class VolunteerTask(models.Model):
    """A concrete piece of work a volunteer can pick up against a request."""

    request = models.ForeignKey(
        RequestForHelp,
        on_delete=models.CASCADE,
        related_name="volunteer_tasks",
    )
    # Null means the task is posted but not yet claimed.
    volunteer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="volunteer_tasks",
        limit_choices_to={"role": Role.VOLUNTEER},
    )

    title = models.CharField(_("title"), max_length=200)
    description = models.TextField(_("description"), blank=True)

    status = models.CharField(
        _("status"),
        max_length=16,
        choices=VolunteerTaskStatus.choices,
        default=VolunteerTaskStatus.OPEN,
        db_index=True,
    )

    scheduled_for = models.DateTimeField(_("scheduled for"), null=True, blank=True)
    completed_at = models.DateTimeField(_("completed at"), null=True, blank=True)
    hours_logged = models.DecimalField(
        _("hours logged"),
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0"))],
    )
    notes = models.TextField(_("notes"), blank=True)

    created_at = models.DateTimeField(_("created at"), auto_now_add=True)
    updated_at = models.DateTimeField(_("updated at"), auto_now=True)

    class Meta:
        verbose_name = _("volunteer task")
        verbose_name_plural = _("volunteer tasks")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "scheduled_for"]),
            models.Index(fields=["volunteer", "status"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(hours_logged__isnull=True) | Q(hours_logged__gte=0),
                name="aid_task_hours_non_negative",
            ),
            # A task cannot be finished without saying when it finished.
            models.CheckConstraint(
                condition=~Q(
                    status=VolunteerTaskStatus.COMPLETED, completed_at__isnull=True
                ),
                name="aid_task_completed_requires_timestamp",
            ),
        ]

    def __str__(self) -> str:
        who = self.volunteer.username if self.volunteer else "unassigned"
        return f"{self.title} -> {who} [{self.get_status_display()}]"

    @property
    def is_unclaimed(self) -> bool:
        return self.volunteer_id is None and self.status == VolunteerTaskStatus.OPEN

    def clean(self) -> None:
        super().clean()
        if self.status == VolunteerTaskStatus.ASSIGNED and self.volunteer_id is None:
            raise ValidationError(
                {"volunteer": _("An assigned task must have a volunteer.")}
            )
        if self.status == VolunteerTaskStatus.COMPLETED and self.completed_at is None:
            raise ValidationError(
                {"completed_at": _("A completed task must record when it completed.")}
            )
