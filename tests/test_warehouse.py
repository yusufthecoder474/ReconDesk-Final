"""Tests for the Item 2 data warehouse.

Deterministic fixture (all dates in Jan/Feb 2026, reference date for
aging is 2026-03-01):

Customers: C1 Acme, C2 Beta.
Invoices:
  INV-1 (C1, issued 2026-01-05, 1000.00) — paid by PAY-1 (600) + PAY-2 (400): fully reconciled.
  INV-2 (C1, issued 2026-01-10, 500.00)  — no payments: unreconciled.
  INV-3 (C2, issued 2026-01-15, 300.00)  — paid by PAY-3 (300): fully reconciled.
  INV-4 (C2, issued 2026-02-01, 800.00)  — paid by PAY-5 (500): partially allocated.
Payments:
  PAY-1 (C1, paid 2026-01-20, 1000.00) — 600 allocated, 400 unallocated.
  PAY-2 (C1, paid 2026-01-25, 400.00)  — fully allocated.
  PAY-3 (C2, paid 2026-01-28, 300.00)  — fully allocated.
  PAY-4 (C2, paid 2026-02-01, 50.00)   — no allocations: fully unmatched.
  PAY-5 (C2, paid 2026-02-10, 700.00)  — 500 allocated, 200 unallocated.
Allocations: (INV-1, PAY-1, 600), (INV-1, PAY-2, 400),
             (INV-3, PAY-3, 300), (INV-4, PAY-5, 500).

Expected fact rows (grain = one per allocation + one per unallocated
invoice + one per unallocated payment): 6 rows.

Source ids are taken from the seeded objects (not hardcoded), because
the auto-increment sequence is not reset between tests on MySQL.
"""

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from django.core.management import call_command
from django.db import connection

from core.models import Customer, Invoice, Payment, PaymentAllocation
from warehouse.models import DimCustomer, DimDate, FactInvoicePayment

AS_OF = date(2026, 3, 1)
AS_OF_DAY = AS_OF.toordinal()
SQL_DIR = Path(__file__).resolve().parent.parent / "sql"


def _seed():
    c1 = Customer.objects.create(name="Acme", email="acme@example.com")
    c2 = Customer.objects.create(name="Beta", email="beta@example.com")
    inv1 = Invoice.objects.create(
        number="INV-1", customer=c1, issued_on=date(2026, 1, 5),
        due_on=date(2026, 2, 5), amount=Decimal("1000.00"),
    )
    inv2 = Invoice.objects.create(
        number="INV-2", customer=c1, issued_on=date(2026, 1, 10),
        due_on=date(2026, 2, 10), amount=Decimal("500.00"),
    )
    inv3 = Invoice.objects.create(
        number="INV-3", customer=c2, issued_on=date(2026, 1, 15),
        due_on=date(2026, 2, 15), amount=Decimal("300.00"),
    )
    inv4 = Invoice.objects.create(
        number="INV-4", customer=c2, issued_on=date(2026, 2, 1),
        due_on=date(2026, 3, 1), amount=Decimal("800.00"),
    )
    pay1 = Payment.objects.create(
        customer=c1, reference="PAY-1", paid_on=date(2026, 1, 20),
        amount=Decimal("1000.00"),
    )
    pay2 = Payment.objects.create(
        customer=c1, reference="PAY-2", paid_on=date(2026, 1, 25),
        amount=Decimal("400.00"),
    )
    pay3 = Payment.objects.create(
        customer=c2, reference="PAY-3", paid_on=date(2026, 1, 28),
        amount=Decimal("300.00"),
    )
    pay4 = Payment.objects.create(
        customer=c2, reference="PAY-4", paid_on=date(2026, 2, 1),
        amount=Decimal("50.00"),
    )
    pay5 = Payment.objects.create(
        customer=c2, reference="PAY-5", paid_on=date(2026, 2, 10),
        amount=Decimal("700.00"),
    )
    PaymentAllocation.objects.create(invoice=inv1, payment=pay1, amount=Decimal("600.00"))
    PaymentAllocation.objects.create(invoice=inv1, payment=pay2, amount=Decimal("400.00"))
    PaymentAllocation.objects.create(invoice=inv3, payment=pay3, amount=Decimal("300.00"))
    PaymentAllocation.objects.create(invoice=inv4, payment=pay5, amount=Decimal("500.00"))
    return {"c1": c1, "c2": c2, "inv1": inv1, "inv2": inv2,
            "inv3": inv3, "inv4": inv4, "pay1": pay1, "pay2": pay2,
            "pay3": pay3, "pay4": pay4, "pay5": pay5}


def _build():
    objs = _seed()
    assert call_command("build_warehouse") == 0
    return objs


def _norm(value):
    """Normalise a SQL result value: SQLite returns floats for SUM/AVG
    where MySQL returns DECIMAL. Convert floats to Decimal via str so
    exact-value assertions work on both engines."""
    if isinstance(value, float):
        return Decimal(str(value))
    return value


def _run_sql(filename):
    """Execute one of the sql/ query files and return normalised rows."""
    sql = (SQL_DIR / filename).read_text()
    # Q5 ages against a reference date; substitute the fixture's.
    sql = re.sub(
        r"SELECT\s+\d+\s+AS\s+as_of_day",
        f"SELECT {AS_OF_DAY} AS as_of_day",
        sql,
    )
    with connection.cursor() as cur:
        cur.execute(sql)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, (_norm(v) for v in row))) for row in cur.fetchall()]


# ---------------------------------------------------------------------------
# Dimensions
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_dim_customer_created():
    objs = _build()
    assert DimCustomer.objects.count() == 2
    acme = DimCustomer.objects.get(customer_id=objs["c1"].id)
    assert acme.name == "Acme"
    assert acme.email == "acme@example.com"
    beta = DimCustomer.objects.get(customer_id=objs["c2"].id)
    assert beta.name == "Beta"


@pytest.mark.django_db
def test_dim_date_created_with_calendar_attributes():
    _build()
    d = DimDate.objects.get(date=date(2026, 1, 5))
    assert d.date_key == 20260105
    assert d.year == 2026
    assert d.quarter == 1
    assert d.month == 1
    assert d.month_name == "January"
    assert d.day == 5
    assert d.weekday == 0  # 2026-01-05 is a Monday
    assert d.weekday_name == "Monday"
    assert d.day_of_year == 5
    assert d.is_weekend is False
    assert d.is_month_start is False
    assert d.day_number == date(2026, 1, 5).toordinal()
    # A Sunday is a weekend.
    sun = DimDate.objects.get(date=date(2026, 2, 1))
    assert sun.weekday_name == "Sunday"
    assert sun.is_weekend is True
    assert sun.is_month_start is True


# ---------------------------------------------------------------------------
# Fact grain
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_fact_grain_six_rows():
    o = _build()
    assert FactInvoicePayment.objects.count() == 6
    keys = sorted(
        FactInvoicePayment.objects.values_list("natural_key", flat=True)
    )
    assert keys == sorted([
        f"alloc:{o['inv1'].id}:{o['pay1'].id}",
        f"alloc:{o['inv1'].id}:{o['pay2'].id}",
        f"alloc:{o['inv3'].id}:{o['pay3'].id}",
        f"alloc:{o['inv4'].id}:{o['pay5'].id}",
        f"inv:{o['inv2'].id}",
        f"pay:{o['pay4'].id}",
    ])


@pytest.mark.django_db
def test_fact_relationships():
    o = _build()
    row = FactInvoicePayment.objects.get(
        natural_key=f"alloc:{o['inv1'].id}:{o['pay1'].id}"
    )
    assert row.event_type == "ALLOCATION"
    assert row.invoice_id == o["inv1"].id
    assert row.payment_id == o["pay1"].id
    assert row.allocation_id is not None
    assert row.customer.customer_id == o["c1"].id  # Acme
    assert row.invoice_date.date == date(2026, 1, 5)
    assert row.payment_date.date == date(2026, 1, 20)
    assert row.allocation_date is not None
    assert row.invoice_number == "INV-1"
    assert row.payment_reference == "PAY-1"
    assert row.invoice_amount == Decimal("1000.00")
    assert row.payment_amount == Decimal("1000.00")
    assert row.allocation_amount == Decimal("600.00")


@pytest.mark.django_db
def test_fact_multiple_allocations_one_invoice_two_payments():
    o = _build()
    # INV-1 is paid by two payments: two allocation rows, each carrying
    # the full invoice amount (1000). The allocation amounts sum to
    # the invoice amount; the invoice amount itself must NOT be summed
    # across rows (that would double-count it to 2000).
    rows = FactInvoicePayment.objects.filter(
        invoice_id=o["inv1"].id
    ).order_by("payment_id")
    assert rows.count() == 2
    assert [r.allocation_amount for r in rows] == [
        Decimal("600.00"),
        Decimal("400.00"),
    ]
    assert sum(r.allocation_amount for r in rows) == Decimal("1000.00")
    assert all(r.invoice_amount == Decimal("1000.00") for r in rows)


@pytest.mark.django_db
def test_fact_partial_allocation():
    o = _build()
    # INV-4 (800) has a single 500 allocation: partially allocated,
    # 300 outstanding. It appears on exactly one fact row.
    rows = FactInvoicePayment.objects.filter(invoice_id=o["inv4"].id)
    assert rows.count() == 1
    row = rows.get()
    assert row.event_type == "ALLOCATION"
    assert row.allocation_amount == Decimal("500.00")
    assert row.invoice_amount == Decimal("800.00")


@pytest.mark.django_db
def test_fact_invoice_with_no_payments():
    o = _build()
    row = FactInvoicePayment.objects.get(natural_key=f"inv:{o['inv2'].id}")
    assert row.event_type == "INVOICE_ONLY"
    assert row.invoice_id == o["inv2"].id
    assert row.payment_id is None
    assert row.allocation_id is None
    assert row.invoice_amount == Decimal("500.00")
    assert row.payment_amount is None
    assert row.allocation_amount == Decimal("0.00")
    assert row.payment_date is None


@pytest.mark.django_db
def test_fact_unmatched_payment():
    o = _build()
    row = FactInvoicePayment.objects.get(natural_key=f"pay:{o['pay4'].id}")
    assert row.event_type == "PAYMENT_ONLY"
    assert row.payment_id == o["pay4"].id
    assert row.invoice_id is None
    assert row.allocation_id is None
    assert row.payment_amount == Decimal("50.00")
    assert row.invoice_amount is None
    assert row.allocation_amount == Decimal("0.00")
    assert row.invoice_date is None


# ---------------------------------------------------------------------------
# ETL idempotency, duplicates, invalid data
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_etl_idempotent_second_run_changes_nothing():
    _build()
    before = {
        "dim_customer": DimCustomer.objects.count(),
        "dim_date": DimDate.objects.count(),
        "fact": FactInvoicePayment.objects.count(),
    }
    assert call_command("build_warehouse") == 0
    after = {
        "dim_customer": DimCustomer.objects.count(),
        "dim_date": DimDate.objects.count(),
        "fact": FactInvoicePayment.objects.count(),
    }
    assert before == after
    assert before["dim_customer"] == 2
    assert before["fact"] == 6
    # No duplicate natural keys.
    keys = list(FactInvoicePayment.objects.values_list("natural_key", flat=True))
    assert len(keys) == len(set(keys))


@pytest.mark.django_db
def test_etl_upserts_changed_source_row():
    o = _build()
    # Change a non-finalized invoice amount; a re-run must update the
    # fact row in place (not insert a second one).
    inv2 = o["inv2"]
    inv2.amount = Decimal("750.00")
    inv2.save()
    assert call_command("build_warehouse") == 0
    rows = FactInvoicePayment.objects.filter(invoice_id=inv2.id)
    assert rows.count() == 1
    assert rows.get().invoice_amount == Decimal("750.00")


@pytest.mark.django_db
def test_etl_skips_invalid_amount():
    # bulk_create bypasses the model's positive_amount validator, so
    # a zero/negative amount can exist in the source. The ETL must
    # skip it (and its facts) rather than loading it.
    c1 = Customer.objects.create(name="Acme", email="acme@example.com")
    Invoice.objects.bulk_create([
        Invoice(
            number="INV-BAD", customer=c1, issued_on=date(2026, 1, 5),
            due_on=date(2026, 2, 5), amount=Decimal("0.00"),
        ),
        Invoice(
            number="INV-NEG", customer=c1, issued_on=date(2026, 1, 6),
            due_on=date(2026, 2, 6), amount=Decimal("-10.00"),
        ),
        Invoice(
            number="INV-OK", customer=c1, issued_on=date(2026, 1, 7),
            due_on=date(2026, 2, 7), amount=Decimal("100.00"),
        ),
    ])
    assert call_command("build_warehouse") == 0
    assert FactInvoicePayment.objects.count() == 1
    assert FactInvoicePayment.objects.get().invoice_number == "INV-OK"


# ---------------------------------------------------------------------------
# Analytical queries: exact expected results
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_query_01_monthly_revenue():
    _build()
    rows = _run_sql("01_monthly_revenue.sql")
    assert len(rows) == 2
    jan, feb = rows
    assert jan["year"] == 2026 and jan["month"] == 1
    assert jan["month_name"] == "January"
    assert jan["revenue"] == Decimal("1800.00")
    assert jan["prev_month_revenue"] is None
    assert jan["mom_change"] is None
    assert jan["mom_change_pct"] is None
    assert feb["year"] == 2026 and feb["month"] == 2
    assert feb["month_name"] == "February"
    assert feb["revenue"] == Decimal("800.00")
    assert feb["prev_month_revenue"] == Decimal("1800.00")
    assert feb["mom_change"] == Decimal("-1000.00")
    assert feb["mom_change_pct"] == Decimal("-55.56")


@pytest.mark.django_db
def test_query_02_customer_lifetime_value():
    _build()
    rows = _run_sql("02_customer_lifetime_value.sql")
    assert len(rows) == 2
    acme, beta = rows
    assert acme["name"] == "Acme"
    assert acme["lifetime_value"] == Decimal("1500.00")
    assert acme["invoice_count"] == 2
    assert acme["ltv_rank"] == 1
    assert acme["cumulative_revenue"] == Decimal("1500.00")
    assert acme["share_pct"] == Decimal("57.69")
    assert beta["name"] == "Beta"
    assert beta["lifetime_value"] == Decimal("1100.00")
    assert beta["invoice_count"] == 2
    assert beta["ltv_rank"] == 2
    assert beta["cumulative_revenue"] == Decimal("2600.00")
    assert beta["share_pct"] == Decimal("42.31")


@pytest.mark.django_db
def test_query_03_average_payment_lag():
    _build()
    rows = _run_sql("03_average_payment_lag.sql")
    assert len(rows) == 2
    jan, feb = rows
    # Jan: lags 15, 20, 13 -> avg 16.00, min 13, max 20.
    assert jan["invoice_year"] == 2026 and jan["invoice_month"] == 1
    assert jan["allocations"] == 3
    assert jan["avg_lag_days"] == Decimal("16.00")
    assert jan["min_lag_days"] == 13
    assert jan["max_lag_days"] == 20
    assert jan["overall_avg_lag_days"] == Decimal("14.25")
    # Feb: lag 9 -> avg 9.00.
    assert feb["invoice_year"] == 2026 and feb["invoice_month"] == 2
    assert feb["allocations"] == 1
    assert feb["avg_lag_days"] == Decimal("9.00")
    assert feb["min_lag_days"] == 9
    assert feb["max_lag_days"] == 9
    assert feb["overall_avg_lag_days"] == Decimal("14.25")


@pytest.mark.django_db
def test_query_04_reconciliation_rate():
    _build()
    rows = _run_sql("04_reconciliation_rate.sql")
    assert len(rows) == 1
    r = rows[0]
    assert r["total_invoices"] == 4
    assert r["reconciled_invoices"] == 2  # INV-1, INV-3
    assert r["partially_allocated_invoices"] == 1  # INV-4
    assert r["unreconciled_invoices"] == 1  # INV-2
    assert r["reconciliation_rate_pct"] == Decimal("50.00")


@pytest.mark.django_db
def test_query_05_unmatched_payment_aging():
    _build()
    rows = _run_sql("05_unmatched_payment_aging.sql")
    # As of 2026-03-01: PAY-1 (400, 40d) in 31-60; PAY-4 (50, 28d) and
    # PAY-5 (200, 19d) in 0-30. PAY-2 and PAY-3 are fully allocated.
    assert len(rows) == 2
    young, mid = rows
    assert young["age_bucket"] == "0-30 days"
    assert young["payment_count"] == 2
    assert young["total_unallocated"] == Decimal("250.00")
    assert young["avg_unallocated"] == Decimal("125.00")
    assert young["avg_age_days"] == Decimal("23.5")
    assert mid["age_bucket"] == "31-60 days"
    assert mid["payment_count"] == 1
    assert mid["total_unallocated"] == Decimal("400.00")
    assert mid["avg_unallocated"] == Decimal("400.00")
    assert mid["avg_age_days"] == Decimal("40.0")
