"""Kafka Step 3 tests: payloads, publishing, consumer, idempotency.

No test here needs a real Kafka broker: the producer is mocked, and
the consumer loop is driven by a fake ``KafkaConsumer``. The one
critical behaviour -- replaying the same event twice must not create
duplicate processing or duplicate business records -- is covered by
``test_replay_is_idempotent``.
"""

from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import User
from django.db import transaction
from django.test import Client, override_settings

from core.kafka_consumer import run_consumer
from core.kafka_events import (
    EVENT_INVOICE_CREATED,
    EVENT_PAYMENT_CREATED,
    TOPIC_INVOICE_EVENTS,
    TOPIC_PAYMENT_EVENTS,
    build_invoice_event,
    build_payment_event,
    process_event,
    publish_invoice_created,
)
from core.models import AuditEvent, Customer, Invoice, Payment, ProcessedEvent


def make_customer(name="Acme"):
    return Customer.objects.create(name=name)


def make_invoice(customer=None, number="INV-900"):
    customer = customer or make_customer()
    return Invoice.objects.create(
        number=number,
        customer=customer,
        issued_on=date(2026, 12, 1),
        due_on=date(2026, 12, 31),
        amount=Decimal("5000.00"),
    )


def make_payment(customer=None, reference="PAY-900"):
    customer = customer or make_customer()
    return Payment.objects.create(
        customer=customer,
        reference=reference,
        paid_on=date(2026, 12, 1),
        amount=Decimal("1000.00"),
    )


# --- Payload creation -------------------------------------------------


@pytest.mark.django_db
def test_invoice_payload_structure():
    invoice = make_invoice()
    event = build_invoice_event(invoice, event_id="evt-inv-1")
    assert event["event_id"] == "evt-inv-1"
    assert event["event_type"] == EVENT_INVOICE_CREATED
    assert event["entity_type"] == "invoice"
    assert event["entity_id"] == invoice.pk
    assert event["timestamp"]
    assert event["data"] == {
        "invoice_id": invoice.pk,
        "number": "INV-900",
        "customer_id": invoice.customer_id,
        "amount": "5000.00",
        "issued_on": "2026-12-01",
        "due_on": "2026-12-31",
        "finalized": False,
    }


@pytest.mark.django_db
def test_payment_payload_structure():
    payment = make_payment()
    event = build_payment_event(payment, event_id="evt-pay-1")
    assert event["event_id"] == "evt-pay-1"
    assert event["event_type"] == EVENT_PAYMENT_CREATED
    assert event["entity_type"] == "payment"
    assert event["entity_id"] == payment.pk
    assert event["data"]["reference"] == "PAY-900"
    assert event["data"]["amount"] == "1000.00"


@pytest.mark.django_db
def test_event_ids_are_unique_by_default():
    invoice = make_invoice()
    first = build_invoice_event(invoice)
    second = build_invoice_event(invoice)
    assert first["event_id"] != second["event_id"]


# --- Publishing --------------------------------------------------------


@pytest.mark.django_db
def test_invoice_creation_publishes_once(django_capture_on_commit_callbacks):
    producer = MagicMock()
    with (
        override_settings(KAFKA_ENABLED=True),
        patch("core.kafka_events.get_producer", return_value=producer),
        django_capture_on_commit_callbacks(execute=True),
    ):
        invoice = make_invoice()
    producer.send.assert_called_once()
    kwargs = producer.send.call_args
    assert kwargs.args[0] == TOPIC_INVOICE_EVENTS
    assert kwargs.kwargs["key"] == str(invoice.pk)
    assert kwargs.kwargs["value"]["event_type"] == EVENT_INVOICE_CREATED
    assert kwargs.kwargs["value"]["entity_id"] == invoice.pk
    assert kwargs.kwargs["value"]["event_id"]


@pytest.mark.django_db
def test_payment_creation_publishes_once(django_capture_on_commit_callbacks):
    producer = MagicMock()
    with (
        override_settings(KAFKA_ENABLED=True),
        patch("core.kafka_events.get_producer", return_value=producer),
        django_capture_on_commit_callbacks(execute=True),
    ):
        payment = make_payment()
    producer.send.assert_called_once()
    kwargs = producer.send.call_args
    assert kwargs.args[0] == TOPIC_PAYMENT_EVENTS
    assert kwargs.kwargs["value"]["event_type"] == EVENT_PAYMENT_CREATED
    assert kwargs.kwargs["value"]["entity_id"] == payment.pk


@pytest.mark.django_db
def test_updating_an_invoice_publishes_nothing(django_capture_on_commit_callbacks):
    invoice = make_invoice()
    producer = MagicMock()
    with (
        override_settings(KAFKA_ENABLED=True),
        patch("core.kafka_events.get_producer", return_value=producer),
        django_capture_on_commit_callbacks(execute=True),
    ):
        invoice.due_on = date(2027, 1, 31)
        invoice.save()
    producer.send.assert_not_called()


@pytest.mark.django_db
def test_rolled_back_create_publishes_nothing():
    producer = MagicMock()
    with (
        override_settings(KAFKA_ENABLED=True),
        patch("core.kafka_events.get_producer", return_value=producer),
    ):
        with transaction.atomic():
            make_invoice()
            transaction.set_rollback(True)
    producer.send.assert_not_called()
    assert Invoice.objects.count() == 0


@pytest.mark.django_db
def test_kafka_disabled_publishes_nothing(django_capture_on_commit_callbacks):
    producer = MagicMock()
    with (
        override_settings(KAFKA_ENABLED=False),
        patch("core.kafka_events.get_producer", return_value=producer),
        django_capture_on_commit_callbacks(execute=True),
    ):
        make_invoice()
        make_payment()
    producer.send.assert_not_called()


@pytest.mark.django_db
def test_broker_failure_does_not_break_invoice_creation():
    invoice = Invoice(
        number="INV-901",
        customer=make_customer(),
        issued_on=date(2026, 12, 1),
        due_on=date(2026, 12, 31),
        amount=Decimal("10.00"),
    )
    with (
        override_settings(KAFKA_ENABLED=True),
        patch(
            "core.kafka_events.get_producer", side_effect=Exception("broker down")
        ),
    ):
        assert publish_invoice_created(invoice) is False
        saved = Invoice.objects.create(
            number="INV-902",
            customer=invoice.customer,
            issued_on=date(2026, 12, 1),
            due_on=date(2026, 12, 31),
            amount=Decimal("10.00"),
        )
    assert saved.pk is not None


@pytest.mark.django_db
def test_api_invoice_create_still_works_with_kafka_disabled():
    user = User.objects.create_user("staff", password="x", is_staff=True)
    client = Client()
    client.force_login(user)
    customer = make_customer()
    response = client.post(
        "/api/invoices/",
        {
            "number": "INV-903",
            "customer": customer.pk,
            "issued_on": "2026-12-01",
            "due_on": "2026-12-31",
            "amount": "25.00",
        },
        content_type="application/json",
    )
    assert response.status_code == 201
    assert Invoice.objects.filter(number="INV-903").exists()


# --- Consumer processing ------------------------------------------------


@pytest.mark.django_db
def test_publish_then_consume_round_trip(django_capture_on_commit_callbacks):
    """The exact dict the publisher sends is one the consumer accepts."""
    producer = MagicMock()
    with (
        override_settings(KAFKA_ENABLED=True),
        patch("core.kafka_events.get_producer", return_value=producer),
        django_capture_on_commit_callbacks(execute=True),
    ):
        invoice = make_invoice()
    sent_event = producer.send.call_args.kwargs["value"]
    assert process_event(sent_event) == "processed"
    assert process_event(sent_event) == "duplicate"
    assert AuditEvent.objects.filter(action="INVOICE_EVENT_RECEIVED").count() == 1


@pytest.mark.django_db
def test_consumer_processes_invoice_event_once():
    invoice = make_invoice()
    event = build_invoice_event(invoice, event_id="evt-cons-1")
    assert process_event(event) == "processed"
    assert ProcessedEvent.objects.filter(event_id="evt-cons-1").count() == 1
    assert AuditEvent.objects.filter(
        action="INVOICE_EVENT_RECEIVED",
        details__event_id="evt-cons-1",
    ).count() == 1


@pytest.mark.django_db
def test_replay_is_idempotent():
    """Critical test: the same event twice = one processing, no duplicates."""
    invoice = make_invoice()
    payment = make_payment(customer=invoice.customer)
    invoice_event = build_invoice_event(invoice, event_id="evt-replay-1")
    payment_event = build_payment_event(payment, event_id="evt-replay-2")
    assert process_event(invoice_event) == "processed"
    assert process_event(payment_event) == "processed"
    assert process_event(invoice_event) == "duplicate"
    assert process_event(payment_event) == "duplicate"
    assert ProcessedEvent.objects.count() == 2
    assert AuditEvent.objects.filter(action__endswith="EVENT_RECEIVED").count() == 2
    # No duplicate business records: replay created no invoice/payment.
    assert Invoice.objects.count() == 1
    assert Payment.objects.count() == 1


@pytest.mark.django_db
def test_consumer_never_posts_allocations():
    invoice = make_invoice()
    payment = make_payment(customer=invoice.customer)
    process_event(build_invoice_event(invoice, event_id="evt-noalloc-1"))
    process_event(build_payment_event(payment, event_id="evt-noalloc-2"))
    from core.models import PaymentAllocation

    assert PaymentAllocation.objects.count() == 0


@pytest.mark.django_db
def test_malformed_events_are_rejected_without_crashing():
    invoice = make_invoice()
    good = build_invoice_event(invoice, event_id="evt-bad-1")
    assert process_event("not-a-dict") == "invalid"
    assert process_event({}) == "invalid"
    assert process_event({"event_type": EVENT_INVOICE_CREATED}) == "invalid"
    assert process_event({**good, "event_id": None}) == "invalid"
    assert process_event({**good, "entity_id": "not-an-int"}) == "invalid"
    assert (
        process_event({**good, "event_type": "invoice.deleted"}) == "ignored"
    )
    assert ProcessedEvent.objects.count() == 0
    assert AuditEvent.objects.count() == 0


@pytest.mark.django_db
def test_event_for_missing_entity_is_recorded_not_looped():
    event = {
        "event_id": "evt-ghost-1",
        "event_type": EVENT_INVOICE_CREATED,
        "entity_type": "invoice",
        "entity_id": 999999,
        "timestamp": "2026-12-01T00:00:00+00:00",
        "data": {"invoice_id": 999999},
    }
    assert process_event(event) == "entity_missing"
    assert ProcessedEvent.objects.filter(event_id="evt-ghost-1").count() == 1
    assert AuditEvent.objects.count() == 0
    assert process_event(event) == "duplicate"


# --- Consumer loop ------------------------------------------------------


class FakeMessage:
    def __init__(self, topic, key, value):
        self.topic = topic
        self.key = key
        self.value = value


class FakeConsumer:
    def __init__(self, messages):
        self._messages = messages
        self.commits = 0
        self.closed = False

    def __iter__(self):
        return iter(self._messages)

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


@pytest.mark.django_db
def test_consumer_loop_handles_good_bad_and_duplicate_messages():
    import json

    invoice = make_invoice()
    event = build_invoice_event(invoice, event_id="evt-loop-1")
    good = FakeMessage(
        TOPIC_INVOICE_EVENTS, str(invoice.pk), json.dumps(event).encode()
    )
    duplicate = FakeMessage(
        TOPIC_INVOICE_EVENTS, str(invoice.pk), json.dumps(event).encode()
    )
    malformed = FakeMessage(TOPIC_INVOICE_EVENTS, "?", b"{not json")
    fake = FakeConsumer([good, malformed, duplicate])
    with patch("core.kafka_consumer.KafkaConsumer", return_value=fake):
        count = run_consumer(max_messages=3)
    assert count == 3
    assert fake.commits == 3
    assert fake.closed is True
    assert ProcessedEvent.objects.count() == 1
    assert AuditEvent.objects.filter(action="INVOICE_EVENT_RECEIVED").count() == 1


# --- Concurrent delivery (Step 4, Priority 1) -------------------------


@pytest.mark.django_db
def test_concurrent_duplicate_integrity_error_is_a_duplicate():
    """A lost race on event_id is a duplicate, not a crash.

    The winner's ProcessedEvent row already exists, so when the
    loser's claim raises IntegrityError the re-read finds the row
    and process_event returns "duplicate" with no extra side effect.
    """
    from django.db import IntegrityError

    invoice = make_invoice()
    event = build_invoice_event(invoice, event_id="evt-race-1")
    ProcessedEvent.objects.create(
        event_id="evt-race-1",
        topic=TOPIC_INVOICE_EVENTS,
        event_type=EVENT_INVOICE_CREATED,
        entity_id=invoice.pk,
    )
    with patch.object(
        ProcessedEvent.objects,
        "get_or_create",
        side_effect=IntegrityError("Duplicate entry 'evt-race-1' for key 'event_id'"),
    ):
        assert process_event(event) == "duplicate"
    assert ProcessedEvent.objects.filter(event_id="evt-race-1").count() == 1
    assert AuditEvent.objects.count() == 0


@pytest.mark.django_db
def test_unrelated_integrity_error_is_not_swallowed_as_duplicate():
    """An IntegrityError with no matching ProcessedEvent row propagates.

    Only an error proven to be this event's unique event_id
    constraint may become "duplicate". Anything else is a genuine
    database error and must reach the caller (the consumer treats
    it as transient and does not commit the offset).
    """
    import pytest
    from django.db import IntegrityError

    invoice = make_invoice()
    event = build_invoice_event(invoice, event_id="evt-race-2")
    with patch.object(
        ProcessedEvent.objects,
        "get_or_create",
        side_effect=IntegrityError("Column 'topic' cannot be null"),
    ):
        with pytest.raises(IntegrityError):
            process_event(event)
    assert ProcessedEvent.objects.count() == 0
    assert AuditEvent.objects.count() == 0


@pytest.mark.mysql
@pytest.mark.django_db(transaction=True)
def test_simultaneous_delivery_processes_event_once():
    """Six threads delivering the same event at once: one processing.

    This is the real race, not a sequential replay: every worker
    starts together behind a barrier, so their ProcessedEvent
    claims overlap. Exactly one worker processes the event; the
    rest get "duplicate". Runs against MySQL/InnoDB only — SQLite
    locking is not equivalent (see tests/test_mysql_integrity.py).
    """
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from django.conf import settings
    from django.db import close_old_connections

    if settings.DATABASES["default"]["ENGINE"] != "django.db.backends.mysql":
        pytest.skip("Requires MySQL/InnoDB; SQLite locking is not equivalent")

    invoice = make_invoice()
    event = build_invoice_event(invoice, event_id="evt-sim-1")
    barrier = threading.Barrier(6)

    def attempt():
        close_old_connections()
        try:
            barrier.wait(timeout=30)
            return process_event(dict(event))
        except Exception as exc:  # noqa: BLE001 - returned for assertion
            return exc
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(lambda _n: attempt(), range(6)))

    assert outcomes.count("processed") == 1, outcomes
    assert outcomes.count("duplicate") == 5, outcomes
    assert not [o for o in outcomes if isinstance(o, Exception)]
    assert ProcessedEvent.objects.filter(event_id="evt-sim-1").count() == 1
    assert (
        AuditEvent.objects.filter(
            action="INVOICE_EVENT_RECEIVED",
            details__event_id="evt-sim-1",
        ).count()
        == 1
    )


# --- Consumer error handling (Step 4, Priority 2) ---------------------


@pytest.mark.django_db
def test_consumer_retries_transient_error_then_commits():
    """A transient DB failure is retried, not committed or skipped."""
    import json

    from django.db import OperationalError

    invoice = make_invoice()
    event = build_invoice_event(invoice, event_id="evt-retry-1")
    good = FakeMessage(
        TOPIC_INVOICE_EVENTS, str(invoice.pk), json.dumps(event).encode()
    )
    fake = FakeConsumer([good])
    with (
        patch("core.kafka_consumer.KafkaConsumer", return_value=fake),
        patch(
            "core.kafka_consumer.process_event",
            side_effect=[OperationalError("db down"), "processed"],
        ) as mock_process,
    ):
        count = run_consumer(max_messages=1, backoff_base=0)
    assert count == 1
    assert mock_process.call_count == 2
    assert fake.commits == 1
    assert fake.closed is True


@pytest.mark.django_db
def test_consumer_does_not_commit_transient_error_after_max_retries():
    """Past the retry budget the consumer exits without committing.

    The message stays uncommitted, so it is redelivered on the next
    start instead of being silently skipped.
    """
    import json

    import pytest
    from django.db import OperationalError

    from core.kafka_consumer import TransientConsumerError

    invoice = make_invoice()
    event = build_invoice_event(invoice, event_id="evt-retry-2")
    good = FakeMessage(
        TOPIC_INVOICE_EVENTS, str(invoice.pk), json.dumps(event).encode()
    )
    fake = FakeConsumer([good])
    with (
        patch("core.kafka_consumer.KafkaConsumer", return_value=fake),
        patch(
            "core.kafka_consumer.process_event",
            side_effect=OperationalError("db down"),
        ) as mock_process,
    ):
        with pytest.raises(TransientConsumerError):
            run_consumer(max_messages=1, max_retries=2, backoff_base=0)
    assert mock_process.call_count == 3  # 1 attempt + 2 retries
    assert fake.commits == 0
    assert fake.closed is True
    assert ProcessedEvent.objects.count() == 0


@pytest.mark.django_db
def test_consumer_does_not_commit_unrelated_integrity_error():
    """An unrelated IntegrityError is transient: never committed.

    The error reaches the consumer through the real process_event
    (get_or_create raises, no row exists, so it propagates). The
    consumer retries it like any transient database error and,
    past the retry budget, exits without committing — the message
    is redelivered on the next start, not silently discarded.
    """
    import json

    import pytest
    from django.db import IntegrityError

    from core.kafka_consumer import TransientConsumerError

    invoice = make_invoice()
    event = build_invoice_event(invoice, event_id="evt-integrity-1")
    good = FakeMessage(
        TOPIC_INVOICE_EVENTS, str(invoice.pk), json.dumps(event).encode()
    )
    fake = FakeConsumer([good])
    with (
        patch("core.kafka_consumer.KafkaConsumer", return_value=fake),
        patch.object(
            ProcessedEvent.objects,
            "get_or_create",
            side_effect=IntegrityError("Column 'topic' cannot be null"),
        ) as mock_claim,
    ):
        with pytest.raises(TransientConsumerError):
            run_consumer(max_messages=1, max_retries=2, backoff_base=0)
    assert mock_claim.call_count == 3  # 1 attempt + 2 retries
    assert fake.commits == 0
    assert fake.closed is True
    assert ProcessedEvent.objects.count() == 0
    assert AuditEvent.objects.count() == 0


@pytest.mark.django_db
def test_consumer_commits_poison_message_and_continues():
    """A non-transient processing failure is committed, not retried.

    The poison message can never succeed, so holding the offset
    would stall the partition forever. The next message is still
    processed normally.
    """
    import json

    from core.kafka_events import process_event as real_process_event

    invoice = make_invoice()
    event1 = build_invoice_event(invoice, event_id="evt-poison-1")
    event2 = build_invoice_event(invoice, event_id="evt-poison-2")
    bad = FakeMessage(
        TOPIC_INVOICE_EVENTS, str(invoice.pk), json.dumps(event1).encode()
    )
    good = FakeMessage(
        TOPIC_INVOICE_EVENTS, str(invoice.pk), json.dumps(event2).encode()
    )
    fake = FakeConsumer([bad, good])

    def _process(event, topic=None):
        if event["event_id"] == "evt-poison-1":
            raise ValueError("boom")
        return real_process_event(event, topic=topic)

    with (
        patch("core.kafka_consumer.KafkaConsumer", return_value=fake),
        patch("core.kafka_consumer.process_event", side_effect=_process),
    ):
        count = run_consumer(max_messages=2, backoff_base=0)
    assert count == 2
    assert fake.commits == 2
    assert fake.closed is True
    assert ProcessedEvent.objects.filter(event_id="evt-poison-2").count() == 1
    assert ProcessedEvent.objects.filter(event_id="evt-poison-1").count() == 0


@pytest.mark.django_db
def test_consumer_retries_when_commit_fails():
    """A failed offset commit is retried; the event is not processed twice.

    The first attempt records the event but the commit raises, so the
    retry re-runs process_event (which returns "duplicate") and
    commits then. Exactly one ProcessedEvent and one AuditEvent exist.
    """
    import json

    from kafka.errors import KafkaError

    invoice = make_invoice()
    event = build_invoice_event(invoice, event_id="evt-commit-1")
    good = FakeMessage(
        TOPIC_INVOICE_EVENTS, str(invoice.pk), json.dumps(event).encode()
    )

    class FlakyCommitConsumer(FakeConsumer):
        def __init__(self, messages):
            super().__init__(messages)
            self.commit_attempts = 0

        def commit(self):
            self.commit_attempts += 1
            if self.commit_attempts == 1:
                raise KafkaError("commit failed")
            super().commit()

    fake = FlakyCommitConsumer([good])
    with patch("core.kafka_consumer.KafkaConsumer", return_value=fake):
        count = run_consumer(max_messages=1, backoff_base=0)
    assert count == 1
    assert fake.commit_attempts == 2
    assert fake.commits == 1
    assert fake.closed is True
    assert ProcessedEvent.objects.filter(event_id="evt-commit-1").count() == 1
    assert (
        AuditEvent.objects.filter(
            action="INVOICE_EVENT_RECEIVED",
            details__event_id="evt-commit-1",
        ).count()
        == 1
    )


@pytest.mark.django_db
def test_consumer_reconnects_after_broker_disconnect():
    """A dropped broker connection recreates the consumer; nothing is lost.

    The first consumer yields one message, then the connection drops
    mid-poll. The consumer is closed, a fresh one is created, and
    polling resumes — both messages are processed exactly once.
    """
    import json

    from kafka.errors import KafkaError

    invoice = make_invoice()
    event1 = build_invoice_event(invoice, event_id="evt-reconn-1")
    event2 = build_invoice_event(invoice, event_id="evt-reconn-2")
    msg1 = FakeMessage(
        TOPIC_INVOICE_EVENTS, str(invoice.pk), json.dumps(event1).encode()
    )
    msg2 = FakeMessage(
        TOPIC_INVOICE_EVENTS, str(invoice.pk), json.dumps(event2).encode()
    )

    class FlakyConsumer:
        """Yields one message, then drops the broker connection."""

        def __init__(self, messages):
            self._messages = messages
            self.commits = 0
            self.closed = False

        def __iter__(self):
            yield self._messages[0]
            raise KafkaError("broker down")

        def commit(self):
            self.commits += 1

        def close(self):
            self.closed = True

    first = FlakyConsumer([msg1])
    second = FakeConsumer([msg2])
    with patch("core.kafka_consumer.KafkaConsumer", side_effect=[first, second]):
        count = run_consumer(max_messages=2, backoff_base=0)
    assert count == 2
    assert first.commits == 1 and first.closed is True
    assert second.commits == 1 and second.closed is True
    assert (
        ProcessedEvent.objects.filter(
            event_id__in=["evt-reconn-1", "evt-reconn-2"]
        ).count()
        == 2
    )


@pytest.mark.django_db
def test_consumer_reconnects_when_commit_fails_with_broken_connection():
    """A commit that fails because the broker is gone reconnects.

    The first consumer records the event but its commit raises
    KafkaConnectionError (the broker connection is lost). The
    consumer is closed and a fresh one is created; the uncommitted
    message is redelivered, process_event returns "duplicate", and
    the new consumer commits it. Exactly one ProcessedEvent and
    one AuditEvent exist — no duplicate side effects.
    """
    import json

    from kafka.errors import KafkaConnectionError

    invoice = make_invoice()
    event = build_invoice_event(invoice, event_id="evt-reconn-commit-1")
    msg = FakeMessage(
        TOPIC_INVOICE_EVENTS, str(invoice.pk), json.dumps(event).encode()
    )

    class BrokenCommitConsumer(FakeConsumer):
        """Records the event, then loses the broker at commit."""

        def __init__(self, messages):
            super().__init__(messages)
            self.commit_attempts = 0

        def commit(self):
            self.commit_attempts += 1
            raise KafkaConnectionError("broker connection lost")

    first = BrokenCommitConsumer([msg])
    second = FakeConsumer([msg])
    with patch(
        "core.kafka_consumer.KafkaConsumer",
        side_effect=[first, second],
    ) as mock_ctor:
        count = run_consumer(max_messages=1, backoff_base=0)
    assert count == 1
    assert mock_ctor.call_count == 2  # a fresh consumer was created
    assert first.commit_attempts == 1
    assert first.closed is True
    assert second.commits == 1
    assert second.closed is True
    assert ProcessedEvent.objects.filter(event_id="evt-reconn-commit-1").count() == 1
    assert (
        AuditEvent.objects.filter(
            action="INVOICE_EVENT_RECEIVED",
            details__event_id="evt-reconn-commit-1",
        ).count()
        == 1
    )
