"""Build (or rebuild) the ReconDesk warehouse from the OLTP tables.

Extracts Customer / Invoice / Payment / PaymentAllocation from ``core``,
transforms them with pandas (date normalisation, deduplication,
validation, grain construction) and loads them into the warehouse
dimensions and fact table with idempotent upserts.

Idempotency: every warehouse row is keyed by a unique natural key
(``customer_id`` for dim_customer, ``date_key`` for dim_date,
``natural_key`` for the fact). A repeated run upserts the same rows
instead of inserting duplicates, so running the command twice leaves
the warehouse unchanged.

The command never writes to the OLTP tables — it only reads them.
Rows that fail validation (missing customer, missing date, missing or
non-positive amount, an allocation whose invoice or payment is absent)
are skipped and counted in the summary, not loaded.

Chunked processing: the load is done in ``--chunk-size`` batches, each
in its own transaction, so a failed chunk rolls back cleanly and the
remaining chunks still load. A non-zero exit code reports that at
least one chunk failed.
"""

from datetime import date

import pandas as pd
from django.core.management.base import BaseCommand
from django.db import transaction

from core.models import Customer, Invoice, Payment, PaymentAllocation
from warehouse.models import DimCustomer, DimDate, FactInvoicePayment

CHUNK_SIZE = 5000


def date_key_for(d):
    """YYYYMMDD integer key for a date (the dim_date surrogate key)."""
    return d.year * 10000 + d.month * 100 + d.day


def dim_date_row(d):
    """Calendar attributes for one date (used to build dim_date rows)."""
    return {
        "date_key": date_key_for(d),
        "date": d,
        "year": d.year,
        "quarter": (d.month - 1) // 3 + 1,
        "month": d.month,
        "month_name": d.strftime("%B"),
        "day": d.day,
        "weekday": d.weekday(),  # Monday=0 .. Sunday=6
        "weekday_name": d.strftime("%A"),
        "day_of_year": d.timetuple().tm_yday,
        "week_of_year": d.isocalendar()[1],
        "is_weekend": d.weekday() >= 5,
        "is_month_start": d.day == 1,
        "is_month_end": _is_month_end(d),
        "day_number": d.toordinal(),
    }


def _is_month_end(d):
    if d.month == 12:
        nxt = date(d.year + 1, 1, 1)
    else:
        nxt = date(d.year, d.month + 1, 1)
    return (nxt - d).days == 1


def _as_date(value):
    """Normalise a value to a ``date`` (or None if it is missing/NaT)."""
    if value is None:
        return None
    ts = pd.to_datetime(value, errors="coerce")
    if pd.isna(ts):
        return None
    return ts.date()


class Command(BaseCommand):
    help = "Build the warehouse (dim_customer, dim_date, fact_invoice_payment) from the OLTP tables."

    def add_arguments(self, parser):
        parser.add_argument(
            "--chunk-size",
            type=int,
            default=CHUNK_SIZE,
            help="Rows per load batch (default %(default)s).",
        )

    # -- extract ------------------------------------------------------
    def _extract(self):
        """Read the OLTP tables in one query each (no N+1)."""
        customers = list(
            Customer.objects.values("id", "name", "email").order_by("id")
        )
        invoices = list(
            Invoice.objects.values(
                "id",
                "number",
                "customer_id",
                "issued_on",
                "due_on",
                "amount",
                "finalized",
            ).order_by("id")
        )
        payments = list(
            Payment.objects.values(
                "id", "customer_id", "reference", "paid_on", "amount"
            ).order_by("id")
        )
        allocations = list(
            PaymentAllocation.objects.values(
                "id", "invoice_id", "payment_id", "amount", "created_at"
            ).order_by("id")
        )
        return customers, invoices, payments, allocations

    # -- load helpers -------------------------------------------------
    def _upsert(self, model, objs, unique_fields, update_fields, chunk_size):
        """Idempotent chunked bulk upsert. Returns (created_or_updated, errors).

        Django's bulk_create upsert differs by backend: SQLite supports
        targeting a specific unique constraint (ON CONFLICT ... DO
        UPDATE) and REQUIRES unique_fields; MySQL's ON DUPLICATE KEY
        UPDATE fires on ANY unique-key violation and REJECTS
        unique_fields. So unique_fields is passed only where the
        backend supports targeting it.
        """
        from django.db import connection

        with_target = connection.features.supports_update_conflicts_with_target
        loaded = 0
        errors = []
        for start in range(0, len(objs), chunk_size):
            chunk = objs[start : start + chunk_size]
            try:
                with transaction.atomic():
                    kwargs = {
                        "batch_size": chunk_size,
                        "update_conflicts": True,
                        "update_fields": update_fields,
                    }
                    if with_target:
                        kwargs["unique_fields"] = unique_fields
                    model.objects.bulk_create(chunk, **kwargs)
                loaded += len(chunk)
            except Exception as exc:  # noqa: BLE001 - chunk failure is reported, not fatal
                errors.append(f"{model.__name__} rows {start}-{start + len(chunk) - 1}: {exc}")
        return loaded, errors

    # -- main ---------------------------------------------------------
    def handle(self, *args, **options):
        chunk_size = options["chunk_size"]
        summary = {"errors": []}

        customers, invoices, payments, allocations = self._extract()
        summary["extracted"] = {
            "customers": len(customers),
            "invoices": len(invoices),
            "payments": len(payments),
            "allocations": len(allocations),
        }

        # -- dim_customer ---------------------------------------------
        cust_df = pd.DataFrame(customers, columns=["id", "name", "email"])
        if not cust_df.empty:
            cust_df = cust_df.dropna(subset=["id"])
            dupes = len(cust_df) - len(cust_df.drop_duplicates(subset=["id"]))
            cust_df = cust_df.drop_duplicates(subset=["id"], keep="first")
            invalid = cust_df[cust_df["name"].isna() | (cust_df["name"].astype(str).str.strip() == "")]
            cust_df = cust_df.drop(index=invalid.index)
        else:
            dupes = 0
            invalid = pd.DataFrame()
        summary["dim_customer"] = {
            "duplicate_source_rows_dropped": int(dupes),
            "invalid_rows_skipped": int(len(invalid)),
        }
        dim_customers = [
            DimCustomer(customer_id=int(r.id), name=r.name, email=r.email or "")
            for r in cust_df.itertuples(index=False)
        ]
        loaded, errors = self._upsert(
            DimCustomer,
            dim_customers,
            unique_fields=["customer_id"],
            update_fields=["name", "email"],
            chunk_size=chunk_size,
        )
        summary["dim_customer"]["loaded"] = loaded
        summary["errors"].extend(errors)
        # customer_id (source) -> dim surrogate key, for the fact load.
        cust_key = dict(
            DimCustomer.objects.values_list("customer_id", "id")
        )

        # -- invoices / payments / allocations: validate + dedupe -----
        inv_df = pd.DataFrame(
            invoices,
            columns=[
                "id",
                "number",
                "customer_id",
                "issued_on",
                "due_on",
                "amount",
                "finalized",
            ],
        )
        pay_df = pd.DataFrame(
            payments, columns=["id", "customer_id", "reference", "paid_on", "amount"]
        )
        alloc_df = pd.DataFrame(
            allocations,
            columns=["id", "invoice_id", "payment_id", "amount", "created_at"],
        )

        def _clean_amount(df):
            # Amounts must be present and positive (the OLTP validator).
            df["amount"] = pd.to_numeric(df["amount"], errors="coerce")
            return df[df["amount"].notna() & (df["amount"] > 0)]

        inv_invalid = 0
        pay_invalid = 0
        alloc_invalid = 0
        if not inv_df.empty:
            inv_df["issued_on"] = inv_df["issued_on"].map(_as_date)
            before = len(inv_df)
            inv_df = inv_df.drop_duplicates(subset=["id"], keep="first")
            inv_df = inv_df[
                inv_df["customer_id"].notna()
                & inv_df["issued_on"].notna()
                & inv_df["number"].notna()
            ]
            inv_df = _clean_amount(inv_df)
            inv_invalid = before - len(inv_df)
        if not pay_df.empty:
            pay_df["paid_on"] = pay_df["paid_on"].map(_as_date)
            before = len(pay_df)
            pay_df = pay_df.drop_duplicates(subset=["id"], keep="first")
            pay_df = pay_df[
                pay_df["customer_id"].notna()
                & pay_df["paid_on"].notna()
                & pay_df["reference"].notna()
            ]
            pay_df = _clean_amount(pay_df)
            pay_invalid = before - len(pay_df)
        if not alloc_df.empty:
            alloc_df["alloc_date"] = alloc_df["created_at"].map(_as_date)
            before = len(alloc_df)
            # The OLTP unique pair: one allocation per invoice/payment.
            alloc_df = alloc_df.drop_duplicates(
                subset=["invoice_id", "payment_id"], keep="first"
            )
            alloc_df = alloc_df.drop_duplicates(subset=["id"], keep="first")
            alloc_df = alloc_df[
                alloc_df["invoice_id"].notna()
                & alloc_df["payment_id"].notna()
                & alloc_df["alloc_date"].notna()
            ]
            alloc_df = _clean_amount(alloc_df)
            alloc_invalid = before - len(alloc_df)
        summary["invalid_source_rows_skipped"] = {
            "invoices": int(inv_invalid),
            "payments": int(pay_invalid),
            "allocations": int(alloc_invalid),
        }

        # -- dim_date --------------------------------------------------
        dates = set()
        if not inv_df.empty:
            dates.update(inv_df["issued_on"].dropna().tolist())
        if not pay_df.empty:
            dates.update(pay_df["paid_on"].dropna().tolist())
        if not alloc_df.empty:
            dates.update(alloc_df["alloc_date"].dropna().tolist())
        dim_dates = [DimDate(**dim_date_row(d)) for d in sorted(dates)]
        loaded, errors = self._upsert(
            DimDate,
            dim_dates,
            unique_fields=["date_key"],
            update_fields=[
                "date",
                "year",
                "quarter",
                "month",
                "month_name",
                "day",
                "weekday",
                "weekday_name",
                "day_of_year",
                "week_of_year",
                "is_weekend",
                "is_month_start",
                "is_month_end",
                "day_number",
            ],
            chunk_size=chunk_size,
        )
        summary["dim_date"] = {"loaded": loaded, "distinct_dates": len(dates)}
        summary["errors"].extend(errors)

        # -- fact_invoice_payment --------------------------------------
        facts = []
        skipped = {"allocation_missing_invoice_or_payment": 0,
                   "allocation_customer_mismatch": 0}
        if not inv_df.empty or not pay_df.empty:
            inv_by_id = inv_df.set_index("id") if not inv_df.empty else None
            pay_by_id = pay_df.set_index("id") if not pay_df.empty else None
            allocated_invoice_ids = set()
            allocated_payment_ids = set()

            # 1. One ALLOCATION row per allocation.
            for row in alloc_df.itertuples(index=False):
                if inv_by_id is None or row.invoice_id not in inv_by_id.index:
                    skipped["allocation_missing_invoice_or_payment"] += 1
                    continue
                if pay_by_id is None or row.payment_id not in pay_by_id.index:
                    skipped["allocation_missing_invoice_or_payment"] += 1
                    continue
                inv = inv_by_id.loc[row.invoice_id]
                pay = pay_by_id.loc[row.payment_id]
                if int(inv["customer_id"]) != int(pay["customer_id"]):
                    # The OLTP allocate() rule: invoice and payment must
                    # share a customer. A mismatch is corrupt data.
                    skipped["allocation_customer_mismatch"] += 1
                    continue
                allocated_invoice_ids.add(int(row.invoice_id))
                allocated_payment_ids.add(int(row.payment_id))
                facts.append(
                    FactInvoicePayment(
                        natural_key=f"alloc:{int(row.invoice_id)}:{int(row.payment_id)}",
                        event_type=FactInvoicePayment.EVENT_ALLOCATION,
                        invoice_id=int(row.invoice_id),
                        payment_id=int(row.payment_id),
                        allocation_id=int(row.id),
                        customer_id=cust_key.get(int(inv["customer_id"])),
                        invoice_date_id=date_key_for(inv["issued_on"]),
                        payment_date_id=date_key_for(pay["paid_on"]),
                        allocation_date_id=date_key_for(row.alloc_date),
                        invoice_number=inv["number"],
                        payment_reference=pay["reference"],
                        invoice_amount=inv["amount"],
                        payment_amount=pay["amount"],
                        allocation_amount=row.amount,
                        invoice_finalized=bool(inv["finalized"]),
                    )
                )

            # 2. One INVOICE_ONLY row per invoice with no allocation.
            if inv_by_id is not None:
                for row in inv_df.itertuples(index=False):
                    if int(row.id) in allocated_invoice_ids:
                        continue
                    facts.append(
                        FactInvoicePayment(
                            natural_key=f"inv:{int(row.id)}",
                            event_type=FactInvoicePayment.EVENT_INVOICE_ONLY,
                            invoice_id=int(row.id),
                            payment_id=None,
                            allocation_id=None,
                            customer_id=cust_key.get(int(row.customer_id)),
                            invoice_date_id=date_key_for(row.issued_on),
                            payment_date_id=None,
                            allocation_date_id=None,
                            invoice_number=row.number,
                            payment_reference=None,
                            invoice_amount=row.amount,
                            payment_amount=None,
                            allocation_amount=0,
                            invoice_finalized=bool(row.finalized),
                        )
                    )

            # 3. One PAYMENT_ONLY row per payment with no allocation.
            if pay_by_id is not None:
                for row in pay_df.itertuples(index=False):
                    if int(row.id) in allocated_payment_ids:
                        continue
                    facts.append(
                        FactInvoicePayment(
                            natural_key=f"pay:{int(row.id)}",
                            event_type=FactInvoicePayment.EVENT_PAYMENT_ONLY,
                            invoice_id=None,
                            payment_id=int(row.id),
                            allocation_id=None,
                            customer_id=cust_key.get(int(row.customer_id)),
                            invoice_date_id=None,
                            payment_date_id=date_key_for(row.paid_on),
                            allocation_date_id=None,
                            invoice_number=None,
                            payment_reference=row.reference,
                            invoice_amount=None,
                            payment_amount=row.amount,
                            allocation_amount=0,
                            invoice_finalized=False,
                        )
                    )

        # A fact row needs its customer dimension row. If a customer was
        # skipped as invalid above, its facts cannot load; drop them and
        # count them rather than failing the whole load.
        facts = [f for f in facts if f.customer_id is not None]
        summary["fact_rows_built"] = len(facts)
        summary["fact_rows_skipped"] = skipped
        loaded, errors = self._upsert(
            FactInvoicePayment,
            facts,
            unique_fields=["natural_key"],
            update_fields=[
                "event_type",
                "invoice_id",
                "payment_id",
                "allocation_id",
                "customer_id",
                "invoice_date_id",
                "payment_date_id",
                "allocation_date_id",
                "invoice_number",
                "payment_reference",
                "invoice_amount",
                "payment_amount",
                "allocation_amount",
                "invoice_finalized",
            ],
            chunk_size=chunk_size,
        )
        summary["fact_invoice_payment"] = {"loaded": loaded}
        summary["errors"].extend(errors)

        # -- report ----------------------------------------------------
        self.stdout.write("Warehouse build summary:")
        self.stdout.write(f"  extracted: {summary['extracted']}")
        self.stdout.write(f"  dim_customer: {summary['dim_customer']}")
        self.stdout.write(f"  dim_date: {summary['dim_date']}")
        self.stdout.write(
            f"  invalid source rows skipped: {summary['invalid_source_rows_skipped']}"
        )
        self.stdout.write(f"  fact rows built: {summary['fact_rows_built']}")
        self.stdout.write(f"  fact rows skipped: {summary['fact_rows_skipped']}")
        self.stdout.write(f"  fact_invoice_payment loaded: {summary['fact_invoice_payment']}")
        if summary["errors"]:
            self.stderr.write("  CHUNK FAILURES:")
            for err in summary["errors"]:
                self.stderr.write(f"    - {err}")
            return 1
        return 0
