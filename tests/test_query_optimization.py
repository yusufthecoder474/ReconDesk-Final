"""Tests for the Item 1 query-optimization indexes.

Migration 0005 adds four indexes (see docs/QUERY_OPTIMIZATION.md):
- Customer.email and Customer.name (the batched sync customer lookups
  were full table scans; EXPLAIN now shows an index range scan).
- Invoice.amount and Payment.amount (the dashboard SUMs were full table
  scans; EXPLAIN now shows a covering index scan).

PaymentAllocation.amount deliberately has NO index: an amount index was
tried, EXPLAIN changed to a covering scan, but mean latency did not move
(14.4 ms before, 14.3 ms after), so it was removed. The test below pins
that decision — if someone re-adds it, this test fails and the
justification in docs/QUERY_OPTIMIZATION.md must be revisited.

The index-existence tests run on any database (they use Django's
introspection). The EXPLAIN tests are MySQL-only: EXPLAIN output format
and the optimizer's choices are MySQL-specific, and SQLite's query
planner is not equivalent evidence.
"""

import pytest
from django.conf import settings
from django.db import connection

from core.models import Customer, Invoice, Payment, PaymentAllocation


def _index_columns(model):
    """{index_name: [columns]} for the model's indexes (all backends)."""
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, model._meta.db_table)
    return {
        name: info["columns"]
        for name, info in constraints.items()
        if info.get("index") and not info.get("unique")
    }


def _has_index_on(model, column):
    return any(column in cols for cols in _index_columns(model).values())


@pytest.mark.django_db
def test_customer_email_and_name_are_indexed():
    assert _has_index_on(Customer, "email"), "Customer.email needs an index (Q4)"
    assert _has_index_on(Customer, "name"), "Customer.name needs an index (Q5)"


@pytest.mark.django_db
def test_invoice_and_payment_amount_are_indexed():
    assert _has_index_on(Invoice, "amount"), "Invoice.amount needs an index (Q1)"
    assert _has_index_on(Payment, "amount"), "Payment.amount needs an index (Q2)"


@pytest.mark.django_db
def test_allocation_amount_is_deliberately_not_indexed():
    # See docs/QUERY_OPTIMIZATION.md ("Queries that did not benefit").
    # An amount index on PaymentAllocation changed the plan but not the
    # measured latency, so it was removed. Do not re-add it without
    # re-measuring and updating the doc.
    assert not _has_index_on(PaymentAllocation, "amount"), (
        "PaymentAllocation.amount must stay unindexed: the index was "
        "measured and did not improve the allocation SUM"
    )


@pytest.mark.django_db
def test_migration_0005_is_applied():
    from django.db.migrations.recorder import MigrationRecorder

    applied = MigrationRecorder.Migration.objects.filter(
        app="core", name="0005_query_optimization_indexes"
    ).exists()
    assert applied, "core migration 0005 (query optimization indexes) is not applied"


def _explain(sql, params=()):
    with connection.cursor() as cur:
        cur.execute(f"EXPLAIN {sql}", params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def _seed_for_explain():
    customers = [
        Customer(name=f"Customer {i:05d}", email=f"customer{i:05d}@example.com")
        for i in range(1000)
    ]
    Customer.objects.bulk_create(customers)
    customer_ids = list(
        Customer.objects.values_list("id", flat=True).order_by("id")
    )
    invoices = [
        Invoice(
            number=f"INV-{i:05d}",
            customer_id=customer_ids[i % len(customer_ids)],
            issued_on="2025-01-01",
            due_on="2025-02-01",
            amount=100 + i,
            source="mock",
            external_id=f"ext-inv-{i:05d}",
        )
        for i in range(2000)
    ]
    Invoice.objects.bulk_create(invoices)
    payments = [
        Payment(
            customer_id=customer_ids[i % len(customer_ids)],
            reference=f"PAY-{i:05d}",
            paid_on="2025-01-15",
            amount=100 + i,
            source="mock",
            external_id=f"ext-pay-{i:05d}",
        )
        for i in range(2000)
    ]
    Payment.objects.bulk_create(payments)


@pytest.mark.mysql
@pytest.mark.django_db
def test_customer_email_lookup_uses_index_on_mysql():
    if settings.DATABASES["default"]["ENGINE"] != "django.db.backends.mysql":
        pytest.skip("EXPLAIN evidence is MySQL-specific")
    _seed_for_explain()
    emails = [f"customer{i:05d}@example.com" for i in range(5)]
    placeholders = ", ".join(["%s"] * len(emails))
    rows = _explain(
        f"SELECT `id`, `name`, `email` FROM `core_customer` "
        f"WHERE `email` IN ({placeholders})",
        emails,
    )
    assert rows, "EXPLAIN returned no rows"
    assert rows[0]["type"] != "ALL", (
        f"customer email lookup is a full table scan: {rows[0]}"
    )
    assert "email" in (rows[0].get("key") or ""), (
        f"customer email lookup did not use the email index: {rows[0]}"
    )


@pytest.mark.mysql
@pytest.mark.django_db
def test_customer_name_lookup_uses_index_on_mysql():
    if settings.DATABASES["default"]["ENGINE"] != "django.db.backends.mysql":
        pytest.skip("EXPLAIN evidence is MySQL-specific")
    _seed_for_explain()
    names = [f"Customer {i:05d}" for i in range(5)]
    placeholders = ", ".join(["%s"] * len(names))
    rows = _explain(
        f"SELECT `id`, `name`, `email` FROM `core_customer` "
        f"WHERE `name` IN ({placeholders})",
        names,
    )
    assert rows, "EXPLAIN returned no rows"
    assert rows[0]["type"] != "ALL", (
        f"customer name lookup is a full table scan: {rows[0]}"
    )
    assert "name" in (rows[0].get("key") or ""), (
        f"customer name lookup did not use the name index: {rows[0]}"
    )


@pytest.mark.mysql
@pytest.mark.django_db
def test_invoice_sum_uses_covering_index_on_mysql():
    if settings.DATABASES["default"]["ENGINE"] != "django.db.backends.mysql":
        pytest.skip("EXPLAIN evidence is MySQL-specific")
    _seed_for_explain()
    rows = _explain("SELECT SUM(`amount`) AS `v` FROM `core_invoice`")
    assert rows, "EXPLAIN returned no rows"
    assert rows[0]["type"] == "index", (
        f"invoice SUM is not an index scan: {rows[0]}"
    )
    assert "Using index" in (rows[0].get("Extra") or ""), (
        f"invoice SUM is not a covering index scan: {rows[0]}"
    )


@pytest.mark.mysql
@pytest.mark.django_db
def test_payment_sum_uses_covering_index_on_mysql():
    if settings.DATABASES["default"]["ENGINE"] != "django.db.backends.mysql":
        pytest.skip("EXPLAIN evidence is MySQL-specific")
    _seed_for_explain()
    rows = _explain("SELECT SUM(`amount`) AS `v` FROM `core_payment`")
    assert rows, "EXPLAIN returned no rows"
    assert rows[0]["type"] == "index", (
        f"payment SUM is not an index scan: {rows[0]}"
    )
    assert "Using index" in (rows[0].get("Extra") or ""), (
        f"payment SUM is not a covering index scan: {rows[0]}"
    )
