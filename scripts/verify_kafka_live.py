"""Live Kafka verification for Step 4 (NOT a unit test).

Runs against the real stack only — it creates one real invoice and one
real payment, checks the events reach the broker, waits for the
standalone consumer service to process them, and checks that a
duplicate delivery creates nothing new. Run it inside the web
container, where Django and the broker are both reachable::

    docker compose exec web python scripts/verify_kafka_live.py

It needs the stack up first (``docker compose up --build``) and the
consumer service running. It creates a customer, one invoice and one
payment in the live database (numbers prefixed ``LIVE-``); that data
stays afterwards. Exit code 0 means every check passed; 1 means at
least one failed (the failing check names the cause).

Checks
------
1. The broker is reachable and all four topics exist.
2. Creating an invoice publishes a valid ``invoice.created`` event.
3. Creating a payment publishes a valid ``payment.created`` event.
4. The consumer service processes both (``ProcessedEvent`` +
   ``AuditEvent`` rows appear).
5. Re-delivering the invoice event returns ``"duplicate"`` and
   creates no new rows.

The broker-down and restart checks cannot be scripted (they need
``docker compose stop/start kafka``) — they are manual steps in the
README's Step 4 live-verification list.
"""

import json
import os
import sys
import time
from datetime import date
from decimal import Decimal

# Make the repo root importable no matter where the script is run from
# (python puts the script's own directory, scripts/, on sys.path).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django
from django.conf import settings
from kafka import KafkaConsumer
from kafka.admin import KafkaAdminClient

from core.kafka_events import (
    TOPIC_ALLOCATION_EVENTS,
    TOPIC_INVOICE_EVENTS,
    TOPIC_PAYMENT_EVENTS,
    TOPIC_RECONCILIATION_EVENTS,
    process_event,
)

# core.models must be imported after django.setup(); the import lives
# in main() for that reason.
django.setup()

BOOTSTRAP = os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092")
TOPICS = (
    TOPIC_INVOICE_EVENTS,
    TOPIC_PAYMENT_EVENTS,
    TOPIC_RECONCILIATION_EVENTS,
    TOPIC_ALLOCATION_EVENTS,
)
TOPIC_TIMEOUT_SECONDS = 30
CONSUMER_TIMEOUT_SECONDS = 60

_results = []


def _check(name, ok, detail=""):
    _results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def _wait_for(condition, timeout, interval=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(interval)
    return condition()


def main():
    # Imported here, after django.setup() (see the note at the top).
    from core.models import (
        AuditEvent,
        Customer,
        Invoice,
        Payment,
        ProcessedEvent,
    )

    stamp = time.strftime("%Y%m%d-%H%M%S")
    if not settings.KAFKA_ENABLED:
        _check(
            "publishing enabled",
            False,
            "KAFKA_ENABLED is 0 in this container; the web service must "
            "have KAFKA_ENABLED=1 for the live run",
        )
        return 1

    # 1. Broker reachable, all four topics exist.
    try:
        admin = KafkaAdminClient(bootstrap_servers=BOOTSTRAP)
        existing = set(admin.list_topics())
        admin.close()
    except Exception as exc:  # noqa: BLE001 - report, don't crash
        _check("broker reachable + topics exist", False, f"{type(exc).__name__}: {exc}")
        return 1
    missing = [t for t in TOPICS if t not in existing]
    _check(
        "broker reachable + topics exist",
        not missing,
        f"missing: {missing}" if missing else f"topics: {sorted(existing & set(TOPICS))}",
    )
    if missing:
        return 1

    # 2-3. Create one invoice and one payment; the signals publish.
    customer = Customer.objects.create(name=f"Live Verify {stamp}")
    invoice = Invoice.objects.create(
        number=f"LIVE-INV-{stamp}",
        customer=customer,
        issued_on=date.today(),
        due_on=date.today(),
        amount=Decimal("100.00"),
    )
    payment = Payment.objects.create(
        customer=customer,
        reference=f"LIVE-PAY-{stamp}",
        paid_on=date.today(),
        amount=Decimal("100.00"),
    )
    print(f"created invoice {invoice.pk} ({invoice.number}) "
          f"and payment {payment.pk} ({payment.reference})")

    # Read the two events back off the topics with a fresh group.
    group_id = f"verify-live-{stamp}"
    wanted = {
        ("invoice.created", invoice.pk),
        ("payment.created", payment.pk),
    }
    found = {}
    try:
        consumer = KafkaConsumer(
            TOPIC_INVOICE_EVENTS,
            TOPIC_PAYMENT_EVENTS,
            bootstrap_servers=BOOTSTRAP,
            group_id=group_id,
            auto_offset_reset="earliest",
            enable_auto_commit=False,
            consumer_timeout_ms=TOPIC_TIMEOUT_SECONDS * 1000,
        )
        for message in consumer:
            try:
                event = json.loads(message.value.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            key = (event.get("event_type"), event.get("entity_id"))
            if key in wanted and key not in found:
                found[key] = event
            if len(found) == 2:
                break
        consumer.close()
    except Exception as exc:  # noqa: BLE001 - report, don't crash
        _check("events on the topics", False, f"{type(exc).__name__}: {exc}")
        return 1

    for event_type, entity_id in sorted(wanted):
        event = found.get((event_type, entity_id))
        ok = (
            isinstance(event, dict)
            and isinstance(event.get("event_id"), str)
            and bool(event["event_id"])
            and isinstance(event.get("timestamp"), str)
            and isinstance(event.get("data"), dict)
        )
        _check(
            f"{event_type} for entity {entity_id} on its topic",
            ok,
            "valid schema" if ok else "not found within "
            f"{TOPIC_TIMEOUT_SECONDS}s (is the consumer service up? "
            "is KAFKA_ENABLED=1 in web?)",
        )
    if len(found) != 2:
        return 1

    # 4. The standalone consumer service processes both events.
    event_ids = [found[k]["event_id"] for k in sorted(wanted)]

    def _processed():
        return (
            ProcessedEvent.objects.filter(event_id__in=event_ids).count() == 2
            and AuditEvent.objects.filter(
                details__event_id__in=event_ids
            ).count()
            == 2
        )

    ok = _wait_for(_processed, CONSUMER_TIMEOUT_SECONDS)
    _check(
        "consumer processed both events",
        ok,
        "ProcessedEvent=2, AuditEvent=2"
        if ok
        else f"after {CONSUMER_TIMEOUT_SECONDS}s: "
        f"ProcessedEvent="
        f"{ProcessedEvent.objects.filter(event_id__in=event_ids).count()}, "
        f"AuditEvent="
        f"{AuditEvent.objects.filter(details__event_id__in=event_ids).count()} "
        "(is the consumer service running? check "
        "`docker compose logs -f consumer`)",
    )
    if not ok:
        return 1

    # 5. Re-delivering the invoice event changes nothing.
    before_processed = ProcessedEvent.objects.count()
    before_audit = AuditEvent.objects.count()
    invoice_event = found[("invoice.created", invoice.pk)]
    outcome = process_event(dict(invoice_event), topic=TOPIC_INVOICE_EVENTS)
    ok = (
        outcome == "duplicate"
        and ProcessedEvent.objects.count() == before_processed
        and AuditEvent.objects.count() == before_audit
    )
    _check(
        "duplicate delivery creates nothing new",
        ok,
        f"process_event returned {outcome!r}"
        if ok
        else f"process_event returned {outcome!r}; counts changed",
    )
    if not ok:
        return 1

    print("All live checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
