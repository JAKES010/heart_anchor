"""
Identity and role-based access control for HeartAnchor.

`User` extends `AbstractUser` (so Django's auth machinery, admin integration
and password hashing all keep working) and adds a single `role` column that
drives authorisation across the platform. A user holds exactly one role;
capability checks go through the `is_donor` / `is_recipient` / `is_volunteer`
/ `is_admin_role` properties rather than string comparisons scattered around
the codebase.
"""

from __future__ import annotations

from django.contrib.auth.models import AbstractUser, UserManager as DjangoUserManager
from django.core.validators import RegexValidator
from django.db import models
from django.utils.translation import gettext_lazy as _


class Role(models.TextChoices):
    """The four platform roles. Stored as a short uppercase string."""

    DONOR = "DONOR", _("Donor")
    RECIPIENT = "RECIPIENT", _("Recipient")
    VOLUNTEER = "VOLUNTEER", _("Volunteer")
    ADMIN = "ADMIN", _("Administrator")


class AlertChannel(models.TextChoices):
    """
    How a user wants to be alerted.

    Defined here rather than in `notifications` so the accounts migration does
    not depend on a second app; `notifications` is free to reuse it.
    """

    SMS = "SMS", _("SMS")
    WHATSAPP = "WHATSAPP", _("WhatsApp")


phone_validator = RegexValidator(
    regex=r"^\+?[0-9\s\-()]{7,20}$",
    message=_("Enter a valid phone number (7-20 digits, optional leading +)."),
)


class UserManager(DjangoUserManager):
    """
    Keeps `createsuperuser` consistent with the role model: anyone created as
    a superuser is an ADMIN, and an ADMIN may never be created without staff
    access.
    """

    def create_superuser(self, username, email=None, password=None, **extra_fields):
        extra_fields.setdefault("role", Role.ADMIN)
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_verified", True)

        if extra_fields.get("is_staff") is not True:
            raise ValueError(_("Superuser must have is_staff=True."))
        if extra_fields.get("is_superuser") is not True:
            raise ValueError(_("Superuser must have is_superuser=True."))
        if extra_fields.get("role") != Role.ADMIN:
            raise ValueError(_("Superuser must have role=Role.ADMIN."))

        return super().create_superuser(username, email, password, **extra_fields)


class User(AbstractUser):
    """Platform account. One row per person, one role per row."""

    # Overridden to be unique: email is the account-recovery channel, so two
    # accounts must never share one.
    email = models.EmailField(_("email address"), unique=True)

    role = models.CharField(
        _("role"),
        max_length=16,
        choices=Role.choices,
        default=Role.RECIPIENT,
        db_index=True,
        help_text=_("Determines which parts of the platform this account may use."),
    )

    phone_number = models.CharField(
        _("phone number"),
        max_length=20,
        blank=True,
        validators=[phone_validator],
    )

    # Set once the account has proven control of its email address. Sensitive
    # actions (posting a request, receiving payouts) should require this.
    is_verified = models.BooleanField(
        _("verified"),
        default=False,
        help_text=_("Whether the account has completed email/identity verification."),
    )

    # Only meaningful for donors acting on behalf of an organisation.
    organization_name = models.CharField(_("organisation"), max_length=150, blank=True)

    # -- Alert preferences and location ------------------------------------
    # Where this volunteer is, used to match them to nearby requests. All
    # optional: a volunteer without coordinates falls back to city/country
    # matching, and one with nothing set is simply not alerted.
    city = models.CharField(_("city"), max_length=120, blank=True, db_index=True)
    country = models.CharField(_("country"), max_length=2, blank=True)  # ISO 3166-1 alpha-2
    latitude = models.DecimalField(
        _("latitude"), max_digits=9, decimal_places=6, null=True, blank=True
    )
    longitude = models.DecimalField(
        _("longitude"), max_digits=9, decimal_places=6, null=True, blank=True
    )

    # Consent gate for outbound SMS/WhatsApp. Defaults to True so existing
    # volunteers keep receiving alerts, but a production rollout handling real
    # people's phone numbers should flip this to False and require an explicit
    # opt-in - unsolicited SMS is regulated (TCPA in the US, GDPR/PECR in the
    # EU) and the penalties fall on the operator, not on this code.
    alerts_opt_in = models.BooleanField(
        _("alert opt-in"),
        default=True,
        help_text=_("Whether this account consents to SMS/WhatsApp alerts."),
    )
    alert_channel = models.CharField(
        _("preferred alert channel"),
        max_length=16,
        choices=AlertChannel.choices,
        default=AlertChannel.WHATSAPP,
        help_text=_("Deliver alerts over WhatsApp where possible, or plain SMS."),
    )

    updated_at = models.DateTimeField(_("updated at"), auto_now=True)

    objects = UserManager()

    class Meta:
        verbose_name = _("user")
        verbose_name_plural = _("users")
        ordering = ["-date_joined"]
        indexes = [
            models.Index(fields=["role", "is_active"]),
            models.Index(fields=["latitude", "longitude"]),
        ]
        constraints = [
            # Guards against rows written by raw SQL or a bad data migration:
            # the DB rejects any role outside the four the app understands.
            models.CheckConstraint(
                condition=models.Q(role__in=Role.values),
                name="accounts_user_role_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(latitude__isnull=True)
                | models.Q(latitude__gte=-90, latitude__lte=90),
                name="accounts_user_latitude_range",
            ),
            models.CheckConstraint(
                condition=models.Q(longitude__isnull=True)
                | models.Q(longitude__gte=-180, longitude__lte=180),
                name="accounts_user_longitude_range",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_full_name() or self.username} ({self.get_role_display()})"

    # -- Role predicates ---------------------------------------------------
    # Named `is_admin_role`, not `is_admin`: Django has no `is_admin`, but the
    # name sits too close to `is_superuser` (which grants every permission) to
    # be safe as a plain role check.

    @property
    def is_donor(self) -> bool:
        return self.role == Role.DONOR

    @property
    def is_recipient(self) -> bool:
        return self.role == Role.RECIPIENT

    @property
    def is_volunteer(self) -> bool:
        return self.role == Role.VOLUNTEER

    @property
    def is_admin_role(self) -> bool:
        return self.role == Role.ADMIN

    def get_full_name(self) -> str:
        return super().get_full_name().strip()

    def save(self, *args, **kwargs):
        # An ADMIN must be able to reach the admin site; keep the flag honest
        # instead of trusting every caller to pass is_staff.
        if self.role == Role.ADMIN:
            self.is_staff = True
        self.email = self.email.lower().strip() if self.email else self.email
        super().save(*args, **kwargs)
