"""Benchmark the five warehouse analytical queries on MySQL with EXPLAIN evidence.

Seeds an isolated MySQL database with deterministic data (fixed random
seed), builds the warehouse with ``build_warehouse``, then for each of
the five analytical queries in ``sql/`` captures EXPLAIN and EXPLAIN
ANALYZE output and measures latency over 30 runs after 5 warm-up runs.
Used to decide — with evidence, not assumption — whether the warehouse
queries need an index.

Dataset (fixed seed, default 42):
- 10,000 customers
- 100,000 invoices (source="mock", external_id set)
- 100,000 payments (same)
- 50,000 payment allocations (one per invoice/payment pair 0..49999)

The warehouse built from this data has roughly 150,000 fact rows:
50,000 ALLOCATION rows, 50,000 INVOICE_ONLY rows (invoices 50000..99999
have no allocation) and 50,000 PAYMENT_ONLY rows (payments
50000..99999 have no allocation).

The database is isolated: it defaults to ``recondesk_bench_wh`` and is
created fresh on ``--seed``. It never touches the application
database (``recondesk``), the Item 1 benchmark database
(``recondesk_bench``) or any test database.

Usage::

    # 1. Create + seed the benchmark database and build the warehouse
    #    (MySQL must be running)
    MYSQL_DATABASE=recondesk_bench_wh python scripts/benchmark_warehouse.py --seed

    # 2. Capture EXPLAIN plans and benchmark the current schema
    MYSQL_DATABASE=recondesk_bench_wh python scripts/benchmark_warehouse.py \\
        --benchmark --output scripts/benchmark_warehouse.json

    # 3. Apply any index migration, then re-run step 2 with a new
    #    --output file (same data, same database, same machine).
    #    Compare the two JSON files for before/after.

Environment (same names as config/settings.py):
    MYSQL_DATABASE (default recondesk_bench_wh), MYSQL_USER, MYSQL_PASSWORD,
    MYSQL_HOST (default 127.0.0.1), MYSQL_PORT (default 3306).
"""

import argparse
import json
import os
import random
import re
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

from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402

from core.models import Customer, Invoice, Payment, PaymentAllocation  # noqa: E402
from warehouse.models import DimCustomer, DimDate, FactInvoicePayment  # noqa: E402

DEFAULT_SEED = 42
N_CUSTOMERS = 10_000
N_INVOICES = 100_000
N_PAYMENTS = 100_000
N_ALLOCATIONS = 50_000
WARMUP = 5
RUNS = 30
# Q5 ages unmatched payments against a fixed reference date after all
# seeded data (seeded dates are in 2025), so every unmatched payment
# has a positive age and the benchmark is deterministic.
AS_OF_DAY = date(2026, 1, 1).toordinal()
SQL_DIR = Path(__file__).resolve().parent.parent / "sql"
QUERIES = [
    ("monthly_revenue", "01_monthly_revenue.sql"),
    ("customer_lifetime_value", "02_customer_lifetime_value.sql"),
    ("average_payment_lag", "03_average_payment_lag.sql"),
    ("reconciliation_rate", "04_reconciliation_rate.sql"),
    ("unmatched_payment_aging", "05_unmatched_payment_aging.sql"),
]


# ---------------------------------------------------------------------------
# Seeding (deterministic, fixed seed; same shape as benchmark_queries.py)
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

    # Allocations: pair invoices and payments that share a customer.
    # The OLTP allocate() rule requires the same customer, and the ETL
    # enforces it (a mismatched allocation is skipped as corrupt data),
    # so pairing invoice i with payment i by global order — as the
    # Item 1 benchmark did — would produce almost no valid allocations
    # (the two were assigned independent random customers). Instead,
    # group by customer, pair invoice k with payment k within each
    # customer, and take a deterministic sample of N_ALLOCATIONS pairs
    # spread across customers. Each invoice/payment appears in at most
    # one allocation here; the multi-allocation grain cases are covered
    # by the unit-test fixture, not by this latency benchmark.
    from collections import defaultdict

    inv_by_cust = defaultdict(list)
    for inv in Invoice.objects.values("id", "customer_id", "amount").order_by("id"):
        inv_by_cust[inv["customer_id"]].append(inv)
    pay_by_cust = defaultdict(list)
    for pay in Payment.objects.values("id", "customer_id", "amount").order_by("id"):
        pay_by_cust[pay["customer_id"]].append(pay)
    all_pairs = []
    for cust_id in sorted(inv_by_cust):
        invs = inv_by_cust[cust_id]
        pays = pay_by_cust.get(cust_id, [])
        for inv, pay in zip(invs, pays):
            all_pairs.append((inv, pay))
    if len(all_pairs) > N_ALLOCATIONS:
        all_pairs = rng.sample(all_pairs, N_ALLOCATIONS)
    allocations = []
    for inv, pay in all_pairs:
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
        "dim_customer": DimCustomer.objects.count(),
        "dim_date": DimDate.objects.count(),
        "fact_invoice_payment": FactInvoicePayment.objects.count(),
    }


# ---------------------------------------------------------------------------
# Queries under test (the five analytical SQL files in sql/)
# ---------------------------------------------------------------------------

def _load_sql(filename):
    sql = (SQL_DIR / filename).read_text()
    # Q5 ages against a reference date; substitute the fixed benchmark one.
    sql = re.sub(
        r"SELECT\s+\d+\s+AS\s+as_of_day",
        f"SELECT {AS_OF_DAY} AS as_of_day",
        sql,
    )
    return sql


def _explain(sql):
    """Return (explain_rows, explain_analyze_text) for a SELECT."""
    with connection.cursor() as cur:
        cur.execute(f"EXPLAIN {sql}")
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    analyze = None
    try:
        with connection.cursor() as cur:
            cur.execute(f"EXPLAIN ANALYZE {sql}")
            analyze = "\n".join(str(r[0]) for r in cur.fetchall())
    except Exception as exc:  # noqa: BLE001 - EXPLAIN ANALYZE is best-effort
        analyze = f"EXPLAIN ANALYZE unavailable: {exc}"
    return rows, analyze


def _run(sql):
    with connection.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


def _bench(sql, warmup=WARMUP, runs=RUNS):
    for _ in range(warmup):
        _run(sql)
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        _run(sql)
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
                        help="Drop all rows, re-seed deterministically, rebuild the warehouse")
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
    # the current models (including the warehouse tables).
    call_command("migrate", "--noinput", verbosity=0)

    report = {
        "mysql_version": _mysql_version(),
        "database": connection.settings_dict["NAME"],
        "seed": DEFAULT_SEED,
        "as_of_day": AS_OF_DAY,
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
        for model in (FactInvoicePayment, DimDate, DimCustomer):
            model.objects.all().delete()
        start = time.perf_counter()
        _seed()
        report["seed_seconds"] = round(time.perf_counter() - start, 2)
        start = time.perf_counter()
        rc = call_command("build_warehouse")
        report["warehouse_build_seconds"] = round(time.perf_counter() - start, 2)
        report["warehouse_build_exit"] = rc
        report["counts_after_seed"] = _counts()
        print(f"Seeded in {report['seed_seconds']}s; "
              f"warehouse built in {report['warehouse_build_seconds']}s "
              f"(exit {rc}): {report['counts_after_seed']}")

    if args.benchmark:
        results = {}
        for name, filename in QUERIES:
            sql = _load_sql(filename)
            explain_rows, analyze = _explain(sql)
            bench = _bench(sql, warmup=args.warmup, runs=args.runs)
            # Row count of the query result (for the report, not timed).
            result_rows = _run(sql)
            results[name] = {
                "file": filename,
                "sql": sql,
                "result_row_count": len(result_rows),
                "explain": explain_rows,
                "explain_analyze": analyze,
                "benchmark": bench,
            }
            print(
                f"{name:<26} mean {bench['mean_ms']:>8.3f} ms | "
                f"p95 {bench['p95_ms']:>8.3f} ms | "
                f"min {bench['min_ms']:>8.3f} | max {bench['max_ms']:>8.3f} | "
                f"rows {len(result_rows)}"
            )
        report["queries"] = results

    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2, default=str))
        print(f"Wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
