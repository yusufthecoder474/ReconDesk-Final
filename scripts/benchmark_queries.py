"""Benchmark the hot ReconDesk queries on MySQL with EXPLAIN evidence.

Seeds an isolated MySQL database with deterministic data (fixed random
seed) and, for each query the app actually runs, captures EXPLAIN and
EXPLAIN ANALYZE output and measures latency over 30 runs after 5
warm-up runs. Used to decide — with evidence, not assumption — which
queries need an index.

Dataset (fixed seed, default 42):
- 10,000 customers
- 100,000 invoices (source="mock", external_id set, so the sync
  upsert lookups hit real rows)
- 100,000 payments (same)
- 50,000 payment allocations (one per invoice/payment pair 0..49999)

The database is isolated: it defaults to ``recondesk_bench`` and is
created fresh on ``--seed``. It never touches the application
database (``recondesk``) or any test database.

Usage::

    # 1. Create + seed the benchmark database (MySQL must be running)
    MYSQL_DATABASE=recondesk_bench python scripts/benchmark_queries.py --seed

    # 2. Capture EXPLAIN plans and benchmark the current schema
    MYSQL_DATABASE=recondesk_bench python scripts/benchmark_queries.py \\
        --benchmark --output scripts/benchmark_queries_before.json

    # 3. Apply the index migration, then re-run step 2 with a new
    #    --output file (same data, same database, same machine).
    #    Compare the two JSON files for before/after.

Environment (same names as config/settings.py):
    MYSQL_DATABASE (default recondesk_bench), MYSQL_USER, MYSQL_PASSWORD,
    MYSQL_HOST (default 127.0.0.1), MYSQL_PORT (default 3306).
"""

import argparse
import json
import os
import random
import statistics
import sys
import time
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.db import connection  # noqa: E402
from django.db.models import Sum  # noqa: E402

from core.models import Customer, Invoice, Payment, PaymentAllocation  # noqa: E402

DEFAULT_SEED = 42
N_CUSTOMERS = 10_000
N_INVOICES = 100_000
N_PAYMENTS = 100_000
N_ALLOCATIONS = 50_000
BATCH = 500  # sync batch size used for the batched lookups
WARMUP = 5
RUNS = 30


# ---------------------------------------------------------------------------
# Seeding (deterministic, fixed seed)
# ---------------------------------------------------------------------------

def _seed():
    rng = random.Random(DEFAULT_SEED)
    base = date(2025, 1, 1)

    customers = [
        Customer(
            name=f"Customer {i:06d}",
            email=f"customer{i:06d}@example.com",
        )
        for i in range(N_CUSTOMERS)
    ]
    Customer.objects.bulk_create(customers, batch_size=5000)
    customer_ids = list(
        Customer.objects.values_list("id", flat=True).order_by("id")
    )

    def _money():
        return Decimal(rng.randint(1000, 1_000_000)) / Decimal("100")

    invoices = []
    for i in range(N_INVOICES):
        issued = base + timedelta(days=rng.randint(0, 364))
        invoices.append(
            Invoice(
                number=f"INV-{i:06d}",
                customer_id=rng.choice(customer_ids),
                issued_on=issued,
                due_on=issued + timedelta(days=rng.randint(7, 60)),
                amount=_money(),
                finalized=rng.random() < 0.05,
                source="mock",
                external_id=f"ext-inv-{i:06d}",
            )
        )
    Invoice.objects.bulk_create(invoices, batch_size=5000)

    payments = []
    for i in range(N_PAYMENTS):
        paid = base + timedelta(days=rng.randint(0, 364))
        payments.append(
            Payment(
                customer_id=rng.choice(customer_ids),
                reference=f"PAY-{i:06d}",
                invoice_hint=f"INV-{rng.randint(0, N_INVOICES - 1):06d}"
                if rng.random() < 0.5
                else "",
                paid_on=paid,
                amount=_money(),
                source="mock",
                external_id=f"ext-pay-{i:06d}",
            )
        )
    Payment.objects.bulk_create(payments, batch_size=5000)

    invoice_rows = list(
        Invoice.objects.values("id", "amount").order_by("id")[:N_ALLOCATIONS]
    )
    payment_rows = list(
        Payment.objects.values("id", "amount").order_by("id")[:N_ALLOCATIONS]
    )
    allocations = []
    for inv, pay in zip(invoice_rows, payment_rows):
        amt = min(inv["amount"], pay["amount"]) / Decimal("2")
        if amt <= 0:
            amt = Decimal("0.01")
        allocations.append(
            PaymentAllocation(
                invoice_id=inv["id"],
                payment_id=pay["id"],
                amount=amt.quantize(Decimal("0.01")),
            )
        )
    PaymentAllocation.objects.bulk_create(allocations, batch_size=5000)


def _counts():
    return {
        "customers": Customer.objects.count(),
        "invoices": Invoice.objects.count(),
        "payments": Payment.objects.count(),
        "allocations": PaymentAllocation.objects.count(),
    }


# ---------------------------------------------------------------------------
# Queries under test (the actual ORM queries the app runs)
# ---------------------------------------------------------------------------

def _batch_emails():
    rng = random.Random(DEFAULT_SEED + 1)
    idx = rng.sample(range(N_CUSTOMERS), BATCH)
    return [f"customer{i:06d}@example.com" for i in idx]


def _batch_names():
    rng = random.Random(DEFAULT_SEED + 1)
    idx = rng.sample(range(N_CUSTOMERS), BATCH)
    return [f"Customer {i:06d}" for i in idx]


def _batch_invoice_ext_ids():
    rng = random.Random(DEFAULT_SEED + 2)
    idx = rng.sample(range(N_INVOICES), BATCH)
    return [f"ext-inv-{i:06d}" for i in idx]


def _batch_payment_ext_ids():
    rng = random.Random(DEFAULT_SEED + 2)
    idx = rng.sample(range(N_PAYMENTS), BATCH)
    return [f"ext-pay-{i:06d}" for i in idx]


def _batch_invoice_numbers():
    rng = random.Random(DEFAULT_SEED + 3)
    idx = rng.sample(range(N_INVOICES), BATCH)
    return [f"INV-{i:06d}" for i in idx]


def _queries():
    """Return {name: (label, callable, sql)} for each query under test."""
    emails = _batch_emails()
    names = _batch_names()
    inv_ext = _batch_invoice_ext_ids()
    pay_ext = _batch_payment_ext_ids()
    numbers = _batch_invoice_numbers()
    # A payment that has an allocation (id of the first seeded payment).
    first_payment_id = (
        Payment.objects.values_list("id", flat=True).order_by("id").first()
    )
    first_invoice_id = (
        Invoice.objects.values_list("id", flat=True).order_by("id").first()
    )
    pay_ids = list(
        PaymentAllocation.objects.values_list("payment_id", flat=True)[:BATCH]
    )

    def _sql(qs):
        # (sql, params): sql_with_params keeps %s placeholders and the
        # params separate, so EXPLAIN executes with proper quoting.
        # str(qs.query) interpolates values unquoted and is not valid SQL.
        return qs.query.sql_with_params()

    queries = {}

    # --- Dashboard aggregates (core/api.py:74-76, core/views.py:27-29) ---
    qs = Invoice.objects.all()
    queries["invoice_sum"] = (
        "Dashboard: SUM(amount) over all invoices (core/api.py:74)",
        lambda: Invoice.objects.aggregate(v=Sum("amount")),
        "SELECT SUM(`core_invoice`.`amount`) AS `v` FROM `core_invoice`",
        (),
    )
    queries["payment_sum"] = (
        "Dashboard: SUM(amount) over all payments (core/api.py:75)",
        lambda: Payment.objects.aggregate(v=Sum("amount")),
        "SELECT SUM(`core_payment`.`amount`) AS `v` FROM `core_payment`",
        (),
    )
    queries["allocation_sum"] = (
        "Dashboard: SUM(amount) over all allocations (core/api.py:76)",
        lambda: PaymentAllocation.objects.aggregate(v=Sum("amount")),
        "SELECT SUM(`core_paymentallocation`.`amount`) AS `v` "
        "FROM `core_paymentallocation`",
        (),
    )

    # --- Customer resolution, batched (connectors/sync_service.py) ---
    qs = Customer.objects.filter(email__in=emails)
    queries["customer_by_email_batch"] = (
        "Sync: batched customer lookup by email, 500 in one query "
        "(connectors/sync_service.py:_fetch_customer_maps)",
        lambda: list(Customer.objects.filter(email__in=emails)),
        *_sql(qs),
    )
    qs = Customer.objects.filter(name__in=names)
    queries["customer_by_name_batch"] = (
        "Sync: batched customer lookup by name, 500 in one query "
        "(connectors/sync_service.py:_fetch_customer_maps)",
        lambda: list(Customer.objects.filter(name__in=names)),
        *_sql(qs),
    )

    # --- Invoice/payment upsert lookups (connectors/sync_service.py) ---
    qs = Invoice.objects.filter(source="mock", external_id__in=inv_ext)
    queries["invoice_upsert_lookup"] = (
        "Sync: batched invoice upsert lookup by (source, external_id), 500 "
        "(connectors/sync_service.py:persist_batch)",
        lambda: list(
            Invoice.objects.filter(source="mock", external_id__in=inv_ext)
        ),
        *_sql(qs),
    )
    qs = Payment.objects.filter(source="mock", external_id__in=pay_ext)
    queries["payment_upsert_lookup"] = (
        "Sync: batched payment upsert lookup by (source, external_id), 500 "
        "(connectors/sync_service.py:persist_batch)",
        lambda: list(
            Payment.objects.filter(source="mock", external_id__in=pay_ext)
        ),
        *_sql(qs),
    )
    qs = Invoice.objects.filter(number__in=numbers)
    queries["invoice_number_lookup"] = (
        "Sync: batched invoice lookup by number, 500 "
        "(connectors/sync_service.py:persist_batch)",
        lambda: list(Invoice.objects.filter(number__in=numbers)),
        *_sql(qs),
    )
    qs = PaymentAllocation.objects.filter(payment_id__in=pay_ids)
    queries["allocated_payment_lookup"] = (
        "Sync: allocated-payment check by payment_id, 500 "
        "(connectors/sync_service.py:persist_batch)",
        lambda: list(
            PaymentAllocation.objects.filter(payment_id__in=pay_ids).values_list(
                "payment_id", flat=True
            )
        ),
        *_sql(qs),
    )

    # --- Per-row allocation sums (core/services.py:30-35) ---
    qs = PaymentAllocation.objects.filter(invoice_id=first_invoice_id)
    queries["allocations_for_invoice"] = (
        "Allocate: allocations for one invoice, summed in Python "
        "(core/services.py:30)",
        lambda: list(
            PaymentAllocation.objects.filter(invoice_id=first_invoice_id)
        ),
        *_sql(qs),
    )
    qs = PaymentAllocation.objects.filter(payment_id=first_payment_id)
    queries["allocations_for_payment"] = (
        "Allocate: allocations for one payment, summed in Python "
        "(core/services.py:34)",
        lambda: list(
            PaymentAllocation.objects.filter(payment_id=first_payment_id)
        ),
        *_sql(qs),
    )

    return queries


# ---------------------------------------------------------------------------
# EXPLAIN + benchmark
# ---------------------------------------------------------------------------

def _explain(sql, params=()):
    """Return (explain_rows, explain_analyze_text) for a SELECT."""
    with connection.cursor() as cur:
        cur.execute(f"EXPLAIN {sql}", params)
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    analyze = None
    try:
        with connection.cursor() as cur:
            cur.execute(f"EXPLAIN ANALYZE {sql}", params)
            analyze = "\n".join(r[0] for r in cur.fetchall())
    except Exception as exc:  # noqa: BLE001 - EXPLAIN ANALYZE is best-effort
        analyze = f"EXPLAIN ANALYZE unavailable: {exc}"
    return rows, analyze


def _bench(fn, warmup=WARMUP, runs=RUNS):
    for _ in range(warmup):
        fn()
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        times.append((time.perf_counter() - start) * 1000.0)  # ms
    times.sort()
    p95 = times[int(0.95 * len(times)) - 1] if times else 0.0
    return {
        "runs": len(times),
        "warmup_excluded": warmup,
        "mean_ms": round(statistics.mean(times), 3),
        "p95_ms": round(p95, 3),
        "min_ms": round(times[0], 3),
        "max_ms": round(times[-1], 3),
    }


def _mysql_version():
    with connection.cursor() as cur:
        cur.execute("SELECT VERSION()")
        return cur.fetchone()[0]


def _ensure_database():
    """Create the benchmark database if it does not exist yet."""
    db_name = connection.settings_dict["NAME"]
    host = connection.settings_dict.get("HOST") or "127.0.0.1"
    port = int(connection.settings_dict.get("PORT") or 3306)
    user = connection.settings_dict.get("USER", "recondesk")
    password = connection.settings_dict.get("PASSWORD", "")
    # Use the same driver Django's MySQL backend uses (mysqlclient).
    try:
        import MySQLdb

        conn = MySQLdb.connect(
            host=host, port=port, user=user, passwd=password
        )
    except ImportError:
        import pymysql

        conn = pymysql.connect(
            host=host, port=port, user=user, password=password
        )
    with conn.cursor() as cur:
        cur.execute(
            f"CREATE DATABASE IF NOT EXISTS `{db_name}` CHARACTER SET utf8mb4"
        )
    conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", action="store_true",
                        help="Drop all rows and re-seed deterministically")
    parser.add_argument("--benchmark", action="store_true",
                        help="Capture EXPLAIN and benchmark each query")
    parser.add_argument("--output", default=None,
                        help="Write the benchmark report as JSON")
    parser.add_argument("--warmup", type=int, default=WARMUP)
    parser.add_argument("--runs", type=int, default=RUNS)
    args = parser.parse_args()

    if not args.seed and not args.benchmark:
        parser.error("pass --seed and/or --benchmark")

    _ensure_database()
    # Apply migrations to the benchmark database so its schema matches
    # the current models (including any new index migration).
    from django.core.management import call_command

    call_command("migrate", "--noinput", verbosity=0)

    report = {
        "mysql_version": _mysql_version(),
        "database": connection.settings_dict["NAME"],
        "seed": DEFAULT_SEED,
        "dataset": {
            "customers": N_CUSTOMERS,
            "invoices": N_INVOICES,
            "payments": N_PAYMENTS,
            "allocations": N_ALLOCATIONS,
        },
    }

    if args.seed:
        for model in (PaymentAllocation, Payment, Invoice, Customer):
            model.objects.all().delete()
        start = time.perf_counter()
        _seed()
        report["seed_seconds"] = round(time.perf_counter() - start, 2)
        report["counts_after_seed"] = _counts()
        print(f"Seeded in {report['seed_seconds']}s: {report['counts_after_seed']}")

    if args.benchmark:
        queries = _queries()
        results = {}
        for name, (label, fn, sql, params) in queries.items():
            explain_rows, analyze = _explain(sql, params)
            bench = _bench(fn, warmup=args.warmup, runs=args.runs)
            results[name] = {
                "label": label,
                "sql": sql,
                "explain": explain_rows,
                "explain_analyze": analyze,
                "benchmark": bench,
            }
            print(
                f"{name:<26} mean {bench['mean_ms']:>8.3f} ms | "
                f"p95 {bench['p95_ms']:>8.3f} ms | "
                f"min {bench['min_ms']:>8.3f} | max {bench['max_ms']:>8.3f}"
            )
        report["queries"] = results

    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2, default=str))
        print(f"Wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
