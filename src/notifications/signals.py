"""
Signal wiring: an urgent request alerts nearby volunteers.

The shape here is deliberate and worth reading before changing.

**Only on creation.** `post_save` fires for every save, including an admin
tweaking a typo or a status transition. Alerting on all of them would message
volunteers repeatedly about the same request, so the handler returns unless
`created` is true.

**Only for urgent requests that are still open.** Guarded by
`ALERT_ON_URGENCIES` (HIGH and CRITICAL by default) and `status == OPEN`.

**Only after the transaction commits.** `post_save` runs *inside* the
transaction that wrote the row. Enqueueing there means a rollback - a bad
constraint, a downstream failure, an operator cancelling - still sends SMS
about a request that does not exist. `transaction.on_commit` defers the
enqueue until the data is durable.

**The query happens inline, the network does not.** Finding volunteers needs
the database, so it runs in the request. Handing messages to Twilio is network
I/O with retries, so it runs in a Celery worker.
"""

from __future__ import annotations

import logging
from functools import partial

from django.conf import settings
from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from accounts.models import AlertChannel
from aid.models import RequestForHelp, RequestStatus, Urgency
from notifications.matching import find_nearby_volunteers
from notifications.models import DeliveryStatus, NotificationDelivery
from notifications.tasks import send_alert

logger = logging.getLogger(__name__)


def _alerting_urgencies() -> list[str]:
    # Read at call time, not import time, so tests and settings overrides work.
    return list(
        getattr(settings, "ALERT_ON_URGENCIES", [Urgency.HIGH, Urgency.CRITICAL])
    )


def _channel_for(volunteer) -> str:
    channel = volunteer.alert_channel
    if channel not in AlertChannel.values:
        # A value written by raw SQL or an old fixture; default rather than
        # silently sending nothing.
        logger.warning(
            "Volunteer %s has unknown alert channel %r; falling back to WhatsApp.",
            volunteer.pk,
            channel,
        )
        return AlertChannel.WHATSAPP
    return channel


def enqueue_alerts(delivery_ids: list[int]) -> None:
    """Hand each delivery to Celery. Runs after commit."""
    for delivery_id in delivery_ids:
        try:
            send_alert.delay(delivery_id)
        except Exception:  # noqa: BLE001 - broker outage must not 500 the user
            # The row stays QUEUED, so a sweep can pick it up once the broker
            # is reachable again. Losing the alert silently would not be.
            logger.exception(
                "Could not enqueue alert %s; it remains QUEUED and needs a sweep.",
                delivery_id,
            )


@receiver(
    post_save,
    sender=RequestForHelp,
    dispatch_uid="notifications.alert_nearby_volunteers",
)
def alert_nearby_volunteers(sender, instance, created, raw=False, **kwargs) -> None:
    if raw:
        # Fixture loading: the referenced rows may not exist yet.
        return
    if not created:
        return
    if instance.urgency not in _alerting_urgencies():
        return
    if instance.status != RequestStatus.OPEN:
        return

    volunteers = find_nearby_volunteers(instance)
    if not volunteers:
        logger.warning(
            "No nearby opted-in volunteers for %s request %s.", instance.urgency, instance.pk
        )
        return

    delivery_ids: list[int] = []
    for volunteer in volunteers:
        delivery, was_created = NotificationDelivery.objects.get_or_create(
            request=instance,
            volunteer=volunteer,
            channel=_channel_for(volunteer),
            defaults={"status": DeliveryStatus.QUEUED},
        )
        if was_created:
            delivery_ids.append(delivery.pk)

    if not delivery_ids:
        return

    logger.info(
        "Queueing %s alert(s) for %s request %s.", len(delivery_ids), instance.urgency, instance.pk
    )
    transaction.on_commit(partial(enqueue_alerts, delivery_ids))
