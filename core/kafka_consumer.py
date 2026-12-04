"""Standalone Kafka consumer loop (Step 3, hardened in Step 4).

Runs as its own process via ``python manage.py consume_kafka_events``;
it never runs inside the Django web process. It subscribes to the
invoice/payment topics, hands each message to
``core.kafka_events.process_event`` (which deduplicates on
``event_id``), and commits the offset only after that call returns,
so a crash before processing re-delivers the message instead of
losing it. The consumer never posts financial allocations and never
calls the matching service.

Commit rules (Step 4)
---------------------
- ``"processed"`` and ``"duplicate"`` outcomes: commit. A replayed
  event is a normal duplicate, not a failure.
- Malformed messages (bad JSON, wrong shape) and poison messages
  (``process_event`` raising a non-transient error): commit. They
  can never succeed on a retry, so holding the offset would stall
  the partition forever. Both are logged loudly.
- Transient failures — a database ``OperationalError`` /
  ``InterfaceError`` / ``InternalError`` / ``IntegrityError`` from
  ``process_event``, or a broker error from ``commit()`` on a live
  connection — are **never committed**. The same message is
  retried with exponential backoff (1s, 2s, 4s, 8s, 16s, capped at
  30s; ``--max-retries`` bounds it, default unlimited) and the
  consumer does not advance to a later offset while the failed
  message is uncommitted. Retrying is safe: ``process_event`` is
  idempotent, so a retry after a partially completed attempt
  returns ``"duplicate"``. An unrelated ``IntegrityError`` is
  transient, not poison: it is not proven permanent (see
  ``TRANSIENT_DB_ERRORS``), so committing it would silently
  discard an event that might still be processable.
- A failed offset commit is retried with the same consumer when
  the connection is live. But if the broker connection itself is
  broken (``NoBrokersAvailable`` / ``KafkaConnectionError`` /
  ``KafkaTimeoutError`` from ``commit()``, or a ``KafkaError``
  mid-poll), the consumer is closed and recreated with the same
  backoff, resuming from the last committed offset. Nothing is
  skipped: uncommitted messages are redelivered and deduplicated
  by ``process_event``.
"""

import json
import logging
import time

from django.db import IntegrityError, InterfaceError, InternalError, OperationalError
from kafka import KafkaConsumer
from kafka.errors import (
    KafkaConnectionError,
    KafkaError,
    KafkaTimeoutError,
    NoBrokersAvailable,
)

from .kafka_events import (
    TOPIC_INVOICE_EVENTS,
    TOPIC_PAYMENT_EVENTS,
    process_event,
)

logger = logging.getLogger(__name__)

DEFAULT_TOPICS = (TOPIC_INVOICE_EVENTS, TOPIC_PAYMENT_EVENTS)

# Database errors that mean "try again later", not "this message is bad":
# lost connection / server gone away (InterfaceError), deadlock or lock
# wait timeout (OperationalError on MySQL), and other server-side
# internal errors. A plain IntegrityError is transient too:
# process_event only re-raises it when the re-read cannot prove it was
# this event's unique event_id constraint, and the re-read cannot prove
# the opposite either — Django does not reliably name the failed
# constraint, and the re-read can miss the winner's row if the caller
# runs inside an outer REPEATABLE READ transaction. So an escaping
# IntegrityError is not proven permanent, and committing it would
# silently discard an event that might still be processable — a retry
# resolves a missed race to "duplicate". A genuinely deterministic
# violation fails again on retry, bounded by --max-retries, after
# which the consumer exits loudly with the message still uncommitted.
TRANSIENT_DB_ERRORS = (
    IntegrityError,
    InterfaceError,
    InternalError,
    OperationalError,
)

# Broker errors that mean the connection itself is broken, not just
# this one request: no broker reachable, the connection dropped, or a
# request timed out without a response. These are re-raised from
# _handle_message so the outer reconnect handler closes and recreates
# the consumer. Any other KafkaError from commit() is a single failed
# request on a live connection and is retried with the same consumer.
CONNECTION_ERRORS = (
    KafkaConnectionError,
    KafkaTimeoutError,
    NoBrokersAvailable,
)

# Longest single backoff sleep, in seconds.
_MAX_BACKOFF_SECONDS = 30.0


class TransientConsumerError(Exception):
    """A message could not be handled yet; retry it, do not commit it."""


def _backoff_seconds(backoff_base, attempt):
    """Exponential backoff for attempt N (1-based), capped at 30 s."""
    return min(backoff_base * (2 ** (attempt - 1)), _MAX_BACKOFF_SECONDS)


def _create_consumer(*, bootstrap_servers, topics, group_id):
    """Build one KafkaConsumer. Separated for the reconnect loop."""
    from django.conf import settings

    return KafkaConsumer(
        *(topics or DEFAULT_TOPICS),
        bootstrap_servers=bootstrap_servers
        or getattr(settings, "KAFKA_BOOTSTRAP_SERVERS", "localhost:9092"),
        group_id=group_id
        or getattr(settings, "KAFKA_CONSUMER_GROUP_ID", "recondesk-consumer"),
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        key_deserializer=lambda k: k.decode("utf-8") if k else None,
    )


def _handle_message(consumer, message):
    """Handle one message and commit its offset.

    Returns the outcome string (``"processed"``, ``"duplicate"``,
    ``"invalid"``, ``"ignored"``, ``"entity_missing"`` or
    ``"error"`` for a poison message). Raises
    ``TransientConsumerError`` when the message must be retried
    without committing — a transient database error from
    ``process_event`` or a failed commit on a live connection.
    Raises the original ``KafkaError`` when the broker connection
    itself is broken, so the outer reconnect handler closes and
    recreates the consumer.
    """
    try:
        event = json.loads(message.value.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        logger.warning(
            "Kafka message ignored: not valid JSON on topic %s",
            message.topic,
        )
        outcome = "invalid"
    else:
        try:
            outcome = process_event(event, topic=message.topic)
        except TRANSIENT_DB_ERRORS as exc:
            raise TransientConsumerError(
                f"transient database error on topic {message.topic}"
            ) from exc
        except Exception:
            # A poison message: it fails the same way every time, so
            # retrying would stall the partition forever. Log it loudly
            # and commit it below, so the consumer moves on.
            logger.exception(
                "Kafka event processing failed on topic %s (poison "
                "message; committing to move on)",
                message.topic,
            )
            outcome = "error"
    try:
        consumer.commit()
    except CONNECTION_ERRORS:
        # The broker connection is broken, not just this one request.
        # Do not retry with this consumer: let the outer handler
        # close it and recreate a fresh one. The message stays
        # uncommitted and is redelivered to the new consumer, where
        # process_event returns "duplicate" (the event is already
        # recorded) — no double processing.
        raise
    except KafkaError as exc:
        # The connection is live but this commit request failed. The
        # event may already be recorded in the database, but the
        # offset is not. Retrying with the same consumer re-runs
        # process_event, which returns "duplicate" for the
        # already-recorded event — no double processing, and the
        # offset is committed on the retry.
        raise TransientConsumerError(
            f"offset commit failed on topic {message.topic}"
        ) from exc
    return outcome


def run_consumer(
    *,
    bootstrap_servers=None,
    topics=None,
    group_id=None,
    max_messages=None,
    max_retries=None,
    backoff_base=1.0,
):
    """Poll until stopped (Ctrl-C) or ``max_messages`` is reached.

    ``max_messages`` exists for manual verification runs, e.g.
    ``--max-messages 1`` processes one event and exits; production runs
    pass nothing and poll forever. ``max_retries`` bounds the retries
    of one transiently failing message (``None`` = retry forever);
    exceeding it raises ``TransientConsumerError`` and the consumer
    exits without committing, so the message is redelivered on the
    next start. Returns the number of messages read.
    """
    logger.info(
        "Kafka consumer started: topics=%s group=%s",
        topics or DEFAULT_TOPICS,
        group_id,
    )
    count = 0
    reconnects = 0
    while True:
        consumer = _create_consumer(
            bootstrap_servers=bootstrap_servers,
            topics=topics,
            group_id=group_id,
        )
        try:
            for message in consumer:
                # Retry this one message until it is committed (or the
                # retry budget runs out). Later offsets are never
                # processed while this message is uncommitted.
                retries = 0
                while True:
                    try:
                        outcome = _handle_message(consumer, message)
                        break
                    except TransientConsumerError:
                        retries += 1
                        if max_retries is not None and retries > max_retries:
                            raise
                        delay = _backoff_seconds(backoff_base, retries)
                        logger.warning(
                            "Kafka %s: transient failure on key %s; "
                            "retry %d in %.1fs (offset not committed)",
                            message.topic,
                            message.key,
                            retries,
                            delay,
                        )
                        time.sleep(delay)
                logger.info(
                    "Kafka %s: %s -> %s", message.topic, message.key, outcome
                )
                count += 1
                if max_messages is not None and count >= max_messages:
                    return count
        except KafkaError:
            # The broker connection dropped mid-poll. Close this
            # consumer and reconnect with backoff; the new consumer
            # resumes from the last committed offset.
            reconnects += 1
            delay = _backoff_seconds(backoff_base, reconnects)
            logger.warning(
                "Kafka broker error; reconnecting in %.1fs (attempt %d)",
                delay,
                reconnects,
            )
            time.sleep(delay)
            continue
        finally:
            consumer.close()
        return count
