"""Warehouse (star-schema) models for ReconDesk analytics.

This app is a separate analytical store. It is built from the OLTP
tables in ``core`` by the ``build_warehouse`` ETL command and is never
written back to. The OLTP tables (Customer, Invoice, Payment,
PaymentAllocation) and their business logic are untouched.

Fact-table grain (see docs/DATABASE_DESIGN.md for the full discussion)
-----------------------------------------------------------------------
``fact_invoice_payment`` has one row per allocation (one invoice-payment
pair), plus one row per invoice with no allocation and one row per
payment with no allocation. ``event_type`` names the row kind:

- ``ALLOCATION``    — one allocation; invoice, payment and allocation
  amounts are all populated.
- ``INVOICE_ONLY``  — an invoice with no allocation yet; payment fields
  are NULL and ``allocation_amount`` is 0.
- ``PAYMENT_ONLY``  — a payment with no allocation yet; invoice fields
  are NULL and ``allocation_amount`` is 0.

Measure additivity
------------------
Only ``allocation_amount`` is fully additive: SUM over any slice is the
total allocated amount. ``invoice_amount`` and ``payment_amount`` are
NOT additive across rows — an invoice paid by two payments appears on
two rows, each carrying the full invoice amount, so a naive SUM would
double-count it. Analytical queries must deduplicate invoices and
payments (one row per source id) before summing those measures; see
``sql/`` for the pattern.

The source identifiers (``invoice_id``, ``payment_id``,
``allocation_id``) are plain integer fields, not foreign keys into
``core``. The warehouse must not couple its schema to the OLTP tables
(a warehouse row survives even if the OLTP row is later archived), and
the ids are the traceability link back to the source record.
"""

from decimal import Decimal

from django.db import models


class DimCustomer(models.Model):
    """One row per source customer. Surrogate key ``id``; ``customer_id``
    is the source ``core.Customer`` primary key (unique, the idempotency
    key for the ETL upsert)."""

    customer_id = models.IntegerField(unique=True, db_index=True)
    name = models.CharField(max_length=160)
    email = models.EmailField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "warehouse_dim_customer"

    def __str__(self):
        return f"{self.name} (source {self.customer_id})"


class DimDate(models.Model):
    """One row per calendar date. Surrogate key ``date_key`` is the
    integer YYYYMMDD (the standard date-dimension key); ``date`` is the
    actual calendar date.

    ``day_number`` is ``date.toordinal()`` (days since 0001-01-01), so
    a date difference is a plain integer subtraction. That keeps the
    analytical SQL portable: MySQL and SQLite have different date
    functions, but both can subtract two integers.
    """

    date_key = models.IntegerField(primary_key=True)
    date = models.DateField(unique=True)
    year = models.IntegerField(db_index=True)
    quarter = models.IntegerField()
    month = models.IntegerField(db_index=True)
    month_name = models.CharField(max_length=20)
    day = models.IntegerField()
    weekday = models.IntegerField()  # Monday=0 .. Sunday=6
    weekday_name = models.CharField(max_length=20)
    day_of_year = models.IntegerField()
    week_of_year = models.IntegerField()  # ISO week number
    is_weekend = models.BooleanField()
    is_month_start = models.BooleanField()
    is_month_end = models.BooleanField()
    day_number = models.IntegerField(db_index=True)

    class Meta:
        db_table = "warehouse_dim_date"

    def __str__(self):
        return str(self.date)


class FactInvoicePayment(models.Model):
    """One row per allocation, per unallocated invoice, or per
    unallocated payment (see the module docstring for the grain).

    ``natural_key`` is the idempotency key for the ETL upsert:
    - allocation:    ``alloc:{invoice_id}:{payment_id}``
    - invoice only:  ``inv:{invoice_id}``
    - payment only:  ``pay:{payment_id}``
    """

    EVENT_ALLOCATION = "ALLOCATION"
    EVENT_INVOICE_ONLY = "INVOICE_ONLY"
    EVENT_PAYMENT_ONLY = "PAYMENT_ONLY"
    EVENT_CHOICES = [
        (EVENT_ALLOCATION, "Allocation"),
        (EVENT_INVOICE_ONLY, "Invoice with no allocation"),
        (EVENT_PAYMENT_ONLY, "Payment with no allocation"),
    ]

    natural_key = models.CharField(max_length=80, unique=True, db_index=True)
    event_type = models.CharField(
        max_length=20, choices=EVENT_CHOICES, db_index=True
    )
    # Source identifiers (plain integers for traceability; not FKs
    # into core — see the module docstring).
    invoice_id = models.IntegerField(null=True, blank=True, db_index=True)
    payment_id = models.IntegerField(null=True, blank=True, db_index=True)
    allocation_id = models.IntegerField(null=True, blank=True)
    # Dimension keys. db_column gives the star-schema column names.
    customer = models.ForeignKey(
        DimCustomer,
        on_delete=models.PROTECT,
        related_name="facts",
        db_column="customer_key",
    )
    invoice_date = models.ForeignKey(
        DimDate,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="invoice_facts",
        db_column="invoice_date_key",
    )
    payment_date = models.ForeignKey(
        DimDate,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="payment_facts",
        db_column="payment_date_key",
    )
    allocation_date = models.ForeignKey(
        DimDate,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="allocation_facts",
        db_column="allocation_date_key",
    )
    invoice_number = models.CharField(max_length=50, null=True, blank=True)
    payment_reference = models.CharField(max_length=80, null=True, blank=True)
    # Measures. invoice_amount / payment_amount are NOT additive across
    # rows (see the module docstring); allocation_amount IS additive.
    invoice_amount = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    payment_amount = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    allocation_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal("0.00")
    )
    # Snapshot of the source invoice's finalized flag at load time.
    invoice_finalized = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "warehouse_fact_invoice_payment"
        indexes = [
            # Reconciliation-rate query: invoices by event type.
            models.Index(
                fields=["event_type", "invoice_id"],
                name="fact_event_invoice_idx",
            ),
            # Unmatched-payment aging: payments by event type.
            models.Index(
                fields=["event_type", "payment_id"],
                name="fact_event_payment_idx",
            ),
            # Covering indexes for the analytical queries (Item 2
            # benchmark, docs/WAREHOUSE_BENCHMARK.md). Each covers the
            # GROUP BY key plus the measures the query reads, so the
            # query is an index-only scan and the grouping can stream
            # in index order instead of using a temporary table:
            # - Q2 customer lifetime value groups by
            #   (customer_key, invoice_id) and sums invoice_amount.
            # - Q4 reconciliation rate groups by invoice_id and reads
            #   allocation_amount + invoice_amount.
            # - Q5 unmatched payment aging groups by payment_id and
            #   reads allocation_amount, payment_amount, payment_date.
            # - Q1 monthly revenue reads invoice_date_key, invoice_id
            #   and invoice_amount for its per-invoice dedup.
            models.Index(
                fields=["customer", "invoice_id", "invoice_amount"],
                name="fact_customer_invoice_idx",
            ),
            models.Index(
                fields=["invoice_id", "allocation_amount", "invoice_amount"],
                name="fact_invoice_alloc_idx",
            ),
            models.Index(
                fields=[
                    "payment_id",
                    "allocation_amount",
                    "payment_amount",
                    "payment_date",
                ],
                name="fact_payment_alloc_idx",
            ),
            models.Index(
                fields=["invoice_date", "invoice_id", "invoice_amount"],
                name="fact_invoice_date_idx",
            ),
        ]

    def __str__(self):
        return f"{self.event_type}:{self.natural_key}"
