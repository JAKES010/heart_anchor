"""
The delivery ledger.

One row per (request, volunteer, channel) attempt. This table exists for three
reasons, all of which matter more than the bookkeeping:

1. **Idempotency.** `post_save` fires on every save, and Celery redelivers a
   task whenever a worker dies mid-flight. The unique constraint means a
   volunteer is messaged once per request per channel no matter how many times
   either of those happens.
2. **Audit.** "Did we alert anyone about this request, and what did Twilio say
   back?" is answerable after the fact, which matters when the platform is
   handling other people's emergencies.
3. **Dead letters.** Rows stuck in FAILED are exactly the set of alerts a human
   needs to follow up on.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from accounts.models import AlertChannel


class DeliveryStatus(models.TextChoices):
    QUEUED = "QUEUED", _("Queued")
    SENT = "SENT", _("Sent")
    FAILED = "FAILED", _("Failed")
    # Deliberately not sent - no number on file, or the volunteer withdrew.
    SKIPPED = "SKIPPED", _("Skipped")


class NotificationDelivery(models.Model):
    """A single outbound alert, and what became of it."""

    request = models.ForeignKey(
        "aid.RequestForHelp",
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    # Null once a volunteer closes their account; the audit trail survives.
    volunteer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="notifications",
    )

    channel = models.CharField(_("channel"), max_length=16, choices=AlertChannel.choices)
    status = models.CharField(
        _("status"),
        max_length=16,
        choices=DeliveryStatus.choices,
        default=DeliveryStatus.QUEUED,
        db_index=True,
    )

    # Twilio's message SID, for reconciling against the Twilio console.
    provider_sid = models.CharField(_("provider SID"), max_length=64, blank=True)
    # Failure reason, already redacted of anything sensitive by services.py.
    error = models.TextField(_("error"), blank=True)
    attempts = models.PositiveSmallIntegerField(_("attempts"), default=0)

    created_at = models.DateTimeField(_("created at"), auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(_("updated at"), auto_now=True)
    sent_at = models.DateTimeField(_("sent at"), null=True, blank=True)

    class Meta:
        verbose_name = _("notification delivery")
        verbose_name_plural = _("notification deliveries")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "created_at"]),
            models.Index(fields=["request", "status"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["request", "volunteer", "channel"],
                name="notifications_once_per_volunteer_and_channel",
            ),
        ]

    def __str__(self) -> str:
        who = self.volunteer.username if self.volunteer else "former volunteer"
        return f"{self.get_channel_display()} to {who} [{self.get_status_display()}]"
