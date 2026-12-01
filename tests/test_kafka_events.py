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
