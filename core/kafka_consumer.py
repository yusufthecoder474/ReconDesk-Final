"""Standalone Kafka consumer loop (Step 3).

Runs as its own process via ``python manage.py consume_kafka_events``;
it never runs inside the Django web process. It subscribes to the
invoice/payment topics, hands each message to
``core.kafka_events.process_event`` (which deduplicates on
``event_id``), and commits the offset only after that call returns,
so a crash before processing re-delivers the message instead of
losing it. Malformed messages (bad JSON, wrong shape) are logged and
committed, never retried forever. The consumer never posts financial
allocations and never calls the matching service.
"""

import json
import logging

from django.conf import settings
from kafka import KafkaConsumer

from .kafka_events import (
    TOPIC_INVOICE_EVENTS,
    TOPIC_PAYMENT_EVENTS,
    process_event,
)

logger = logging.getLogger(__name__)

DEFAULT_TOPICS = (TOPIC_INVOICE_EVENTS, TOPIC_PAYMENT_EVENTS)


def run_consumer(
    *,
    bootstrap_servers=None,
    topics=None,
    group_id=None,
    max_messages=None,
):
    """Poll until stopped (Ctrl-C) or ``max_messages`` is reached.

    ``max_messages`` exists for manual verification runs, e.g.
    ``--max-messages 1`` processes one event and exits; production runs
    pass nothing and poll forever. Returns the number of messages read.
    """
    consumer = KafkaConsumer(
        *(topics or DEFAULT_TOPICS),
        bootstrap_servers=bootstrap_servers
        or getattr(settings, "KAFKA_BOOTSTRAP_SERVERS", "localhost:9092"),
        group_id=group_id
        or getattr(settings, "KAFKA_CONSUMER_GROUP_ID", "recondesk-consumer"),
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        key_deserializer=lambda k: k.decode("utf-8") if k else None,
    )
    logger.info(
        "Kafka consumer started: topics=%s group=%s",
        topics or DEFAULT_TOPICS,
        group_id,
    )
    count = 0
    try:
        for message in consumer:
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
                except Exception:
                    # Never let one bad event kill the consumer loop;
                    # the offset is still committed below so it cannot
                    # poison the partition. The failure is logged.
                    logger.exception(
                        "Kafka event processing failed on topic %s",
                        message.topic,
                    )
                    outcome = "error"
            logger.info(
                "Kafka %s: %s -> %s", message.topic, message.key, outcome
            )
            consumer.commit()
            count += 1
            if max_messages is not None and count >= max_messages:
                break
    finally:
        consumer.close()
    return count
