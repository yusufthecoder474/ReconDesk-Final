"""Kafka event publishing and consumer-side processing (Step 3).

Publishing
----------
Invoice/Payment creation is published by ``core/signals.py`` (a
``post_save`` handler that schedules the publish with
``transaction.on_commit``), so an event is only sent after the database
transaction that created the record has committed. A rolled-back
transaction publishes nothing. Publishing is best-effort and never
breaks invoice/payment creation: if Kafka is disabled or the broker is
unreachable, the failure is logged and the request still succeeds.
Publishing flushes synchronously with a 2-second timeout
(``producer.flush(timeout=2)``), so a down broker adds up to 2 s to
the invoice/payment request that created the record. This is
deliberate: the flush is what makes the publish durable before the
request returns (``acks="all"`` + flush = the broker accepted the
record). Fire-and-forget (no flush) would remove the latency but
could silently drop events when the web process exits before the
background send completes, so the flush stays.
There is no outbox table in this step; an event lost to a broker outage
is not retried (see README, "Known limitations").

Consumer processing
-------------------
``process_event`` is the single entry point used by the standalone
consumer (``core/kafka_consumer.py``). It validates the payload,
claims the ``event_id`` in ``ProcessedEvent`` inside the same
transaction as its side effects, and records a read-only ``AuditEvent``
so a received event is visible in the app. It never posts a financial
allocation and never calls the matching service: allocation still
requires a staff decision through ``core/services.py``.

Only ``invoice.created`` and ``payment.created`` are handled. The
``reconciliation-events`` and ``allocation-events`` topics exist in the
broker for later steps; nothing publishes to or consumes from them yet.
"""

import json
import logging
import uuid

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

TOPIC_INVOICE_EVENTS = "invoice-events"
TOPIC_PAYMENT_EVENTS = "payment-events"
# Reserved for later steps; created in the broker, not yet used.
TOPIC_RECONCILIATION_EVENTS = "reconciliation-events"
TOPIC_ALLOCATION_EVENTS = "allocation-events"

EVENT_INVOICE_CREATED = "invoice.created"
EVENT_PAYMENT_CREATED = "payment.created"

# event_type -> (topic, model label, audit action)
_KNOWN_EVENTS = {
    EVENT_INVOICE_CREATED: (
        TOPIC_INVOICE_EVENTS,
        "invoice",
        "INVOICE_EVENT_RECEIVED",
    ),
    EVENT_PAYMENT_CREATED: (
        TOPIC_PAYMENT_EVENTS,
        "payment",
        "PAYMENT_EVENT_RECEIVED",
    ),
}

_producer = None


def kafka_enabled():
    return bool(getattr(settings, "KAFKA_ENABLED", False))


def bootstrap_servers():
    return getattr(settings, "KAFKA_BOOTSTRAP_SERVERS", "localhost:9092")


def build_invoice_event(invoice, *, event_id=None):
    """Structured JSON payload for a newly created invoice."""
    return {
        "event_id": str(event_id or uuid.uuid4()),
        "event_type": EVENT_INVOICE_CREATED,
        "entity_type": "invoice",
        "entity_id": invoice.pk,
        "timestamp": timezone.now().isoformat(),
        "data": {
            "invoice_id": invoice.pk,
            "number": invoice.number,
            "customer_id": invoice.customer_id,
            "amount": str(invoice.amount),
            "issued_on": invoice.issued_on.isoformat() if invoice.issued_on else None,
            "due_on": invoice.due_on.isoformat() if invoice.due_on else None,
            "finalized": bool(invoice.finalized),
        },
    }


def build_payment_event(payment, *, event_id=None):
    """Structured JSON payload for a newly created payment."""
    return {
        "event_id": str(event_id or uuid.uuid4()),
        "event_type": EVENT_PAYMENT_CREATED,
        "entity_type": "payment",
        "entity_id": payment.pk,
        "timestamp": timezone.now().isoformat(),
        "data": {
            "payment_id": payment.pk,
            "customer_id": payment.customer_id,
            "reference": payment.reference,
            "invoice_hint": payment.invoice_hint,
            "amount": str(payment.amount),
            "paid_on": payment.paid_on.isoformat() if payment.paid_on else None,
        },
    }


def get_producer():
    """Lazily build (and cache) the shared KafkaProducer.

    Importing kafka-python here, rather than at module import, keeps the
    Django app bootable when the library is absent (e.g. a checkout that
    has not installed the new dependency yet); publishing then fails in
    ``publish_event`` and is logged instead of crashing the request.
    """
    global _producer
    if _producer is None:
        from kafka import KafkaProducer

        _producer = KafkaProducer(
            bootstrap_servers=bootstrap_servers(),
            value_serializer=lambda v: json.dumps(v).encode("utf-8"),
            key_serializer=lambda k: str(k).encode("utf-8"),
            acks="all",
            retries=3,
        )
    return _producer


def _reset_producer():
    """Test helper: drop the cached producer so the next publish rebuilds it."""
    global _producer
    _producer = None


def publish_event(topic, event):
    """Send one event. Returns True if it was handed to the producer.

    Never raises: Kafka disabled, a missing library, or a broker error
    only logs a warning, so publishing can never break the web request
    that created the record.
    """
    if not kafka_enabled():
        return False
    try:
        producer = get_producer()
        producer.send(topic, key=str(event.get("entity_id")), value=event)
        producer.flush(timeout=2)
    except Exception:
        logger.warning(
            "Kafka publish failed for %s event %s",
            event.get("event_type"),
            event.get("event_id"),
            exc_info=True,
        )
        return False
    return True


def publish_invoice_created(invoice):
    return publish_event(TOPIC_INVOICE_EVENTS, build_invoice_event(invoice))


def publish_payment_created(payment):
    return publish_event(TOPIC_PAYMENT_EVENTS, build_payment_event(payment))


def process_event(event, *, topic=None):
    """Handle one consumed event idempotently.

    Returns one of ``"processed"``, ``"duplicate"``, ``"invalid"``,
    ``"ignored"`` or ``"entity_missing"``. Only ``"processed"`` creates
    an ``AuditEvent``. A replayed ``event_id`` returns ``"duplicate"``
    and creates nothing. Malformed payloads (not a dict, missing
    ``event_id``/``event_type``/``entity_id``) return ``"invalid"`` and
    are not recorded, so they cannot poison the deduplication table.
    An unknown ``event_type`` returns ``"ignored"``. A well-formed event
    whose entity no longer exists returns ``"entity_missing"`` and *is*
    recorded as processed, so replaying it does not loop forever.
    A concurrent duplicate — two consumers claiming the same
    ``event_id`` at once — also returns ``"duplicate"``: an
    ``IntegrityError`` is only treated as a duplicate after re-reading
    proves the row exists; any other database error propagates. A
    propagated ``IntegrityError`` is treated by the consumer as
    transient (never committed, retried): the re-read cannot prove
    which constraint failed, so the error is not proven permanent.
    """
    from .models import AuditEvent, Invoice, Payment, ProcessedEvent

    if not isinstance(event, dict):
        logger.warning("Kafka event ignored: payload is not a JSON object")
        return "invalid"
    event_id = event.get("event_id")
    event_type = event.get("event_type")
    entity_id = event.get("entity_id")
    if not isinstance(event_id, str) or not event_id:
        logger.warning("Kafka event ignored: missing event_id: %r", event)
        return "invalid"
    if event_type not in _KNOWN_EVENTS:
        logger.warning("Kafka event ignored: unknown event_type %r", event_type)
        return "ignored"
    try:
        entity_id = int(entity_id)
    except (TypeError, ValueError):
        logger.warning("Kafka event ignored: bad entity_id %r", entity_id)
        return "invalid"

    topic_name, _label, audit_action = _KNOWN_EVENTS[event_type]
    topic_name = topic or topic_name
    model = Invoice if event_type == EVENT_INVOICE_CREATED else Payment
    try:
        with transaction.atomic():
            _, created = ProcessedEvent.objects.get_or_create(
                event_id=event_id,
                defaults={
                    "topic": topic_name,
                    "event_type": event_type,
                    "entity_id": entity_id,
                },
            )
            if not created:
                return "duplicate"
            if not model.objects.filter(pk=entity_id).exists():
                logger.warning(
                    "Kafka event %s references missing %s %s",
                    event_id,
                    _label,
                    entity_id,
                )
                return "entity_missing"
            AuditEvent.objects.create(
                actor=None,
                action=audit_action,
                details={
                    "event_id": event_id,
                    "topic": topic_name,
                    "entity_id": entity_id,
                },
            )
    except IntegrityError:
        # Two consumers can claim the same event_id at the same time.
        # The loser's INSERT fails on the unique event_id constraint,
        # but Django's get_or_create retries its SELECT inside the
        # same transaction, which under MySQL REPEATABLE READ cannot
        # see the winner's row yet, so the IntegrityError escapes
        # instead of returning ("duplicate"). Confirm this error
        # really was this event's unique constraint by re-reading in
        # a fresh transaction (the failed one has rolled back, so the
        # winner's committed row is visible now): if the row is
        # there, this delivery is a duplicate. If it is not, the
        # error came from somewhere else and must propagate — it is
        # never silently treated as a duplicate.
        if ProcessedEvent.objects.filter(event_id=event_id).exists():
            logger.info(
                "Kafka event %s already processed (concurrent duplicate)",
                event_id,
            )
            return "duplicate"
        raise
    return "processed"
