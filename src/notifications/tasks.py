"""Celery tasks that perform the actual sends."""

from __future__ import annotations

import logging

from celery import shared_task
from django.utils import timezone

from accounts.models import AlertChannel
from notifications.messages import render_alert_body
from notifications.models import DeliveryStatus, NotificationDelivery
from notifications.services import NotificationError, TwilioNotifier

logger = logging.getLogger(__name__)


@shared_task(
    bind=True,
    name="notifications.send_alert",
    max_retries=5,
    # Acknowledge only after the send completes, so a worker that dies mid-call
    # has its message redelivered rather than silently dropped.
    acks_late=True,
    autoretry_for=(NotificationError,),
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
)
def send_alert(self, delivery_id: int) -> str:
    """
    Deliver one queued alert.

    Safe to run more than once: a delivery that already reached SENT or SKIPPED
    is left alone, while FAILED ones are retried - which is what makes
    redelivery and `autoretry_for` work without double-messaging anyone.
    """
    delivery = (
        NotificationDelivery.objects.select_related("request", "volunteer")
        .filter(pk=delivery_id)
        .first()
    )
    if delivery is None:
        logger.warning("Notification delivery %s no longer exists; dropping.", delivery_id)
        return "missing"

    if delivery.status in {DeliveryStatus.SENT, DeliveryStatus.SKIPPED}:
        return "already-handled"

    volunteer = delivery.volunteer
    if volunteer is None or not volunteer.phone_number:
        _finish(
            delivery,
            DeliveryStatus.SKIPPED,
            error="Volunteer has no phone number on file.",
        )
        return "skipped"

    body = render_alert_body(delivery.request, delivery.channel)
    attempts = self.request.retries + 1

    try:
        notifier = TwilioNotifier.from_settings()
        if delivery.channel == AlertChannel.WHATSAPP:
            sid = notifier.send_whatsapp_alert(volunteer.phone_number, body)
        else:
            sid = notifier.send_urgent_sms(volunteer.phone_number, body)
    except NotificationError as exc:
        _finish(delivery, DeliveryStatus.FAILED, error=str(exc), attempts=attempts)
        logger.warning(
            "Alert %s failed (attempt %s/%s): %s",
            delivery_id,
            attempts,
            self.max_retries + 1,
            exc,
        )
        raise  # autoretry_for picks this up and reschedules with backoff

    _finish(delivery, DeliveryStatus.SENT, provider_sid=sid, attempts=attempts)
    return sid


def _finish(
    delivery: NotificationDelivery,
    status: str,
    *,
    provider_sid: str = "",
    error: str = "",
    attempts: int | None = None,
) -> None:
    delivery.status = status
    if provider_sid:
        delivery.provider_sid = provider_sid
    if error:
        delivery.error = error[:2000]
    if attempts is not None:
        delivery.attempts = attempts
    if status == DeliveryStatus.SENT:
        delivery.sent_at = timezone.now()
    delivery.save(
        update_fields=[
            "status",
            "provider_sid",
            "error",
            "attempts",
            "sent_at",
            "updated_at",
        ]
    )
