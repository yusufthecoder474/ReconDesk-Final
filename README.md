
<div align="center">

# ReconDesk

### Know exactly which invoices have been paid.

**A small-business invoice and payment reconciliation application built with Django, Flask and SQL.**

Record invoices, track payments, review explainable matching suggestions, confirm allocations and monitor outstanding balances.

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Django](https://img.shields.io/badge/Django-5.2-092E20?logo=django&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-3.1-333333?logo=flask&logoColor=white)
![Database](https://img.shields.io/badge/Database-SQLite%20%7C%20MySQL-4479A1?logo=mysql&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-blue)
[![ReconDesk CI](https://github.com/yusufthecoder474/ReconDesk-Final/actions/workflows/ci.yml/badge.svg)](https://github.com/yusufthecoder474/ReconDesk-Final/actions/workflows/ci.yml)

**[Features](#features) · [Screenshots](#application-screenshots) · [Installation](#run-locally-without-docker) · [Testing](#testing-and-verified-results) · [Architecture](#system-architecture)**

</div>

> **Project scope:** Final-year software engineering project built with synthetic financial data. ReconDesk is intended for demonstration and learning, not production accounting or banking operations.

## The problem

Small businesses often manage invoices and received payments in separate spreadsheets.

Consider a customer who receives an invoice for ₹5,000 but pays ₹3,000 today and ₹2,000 later. Without reliable reconciliation, the business may struggle to identify whether the invoice is fully paid.

Other common problems include duplicate payment references, incorrect invoice numbers, partial payments, unmatched receipts and inaccurate outstanding balances.

ReconDesk provides a simple web application that helps finance staff investigate these issues and confirm payment allocations.

## Features

| Feature | Description |
|---|---|
| Customer management | Create and manage customer records |
| Invoice management | Record, search and filter invoices |
| Payment management | Record customer payments and references |
| Reconciliation | Suggest invoice-payment matches using Flask |
| Manual approval | Confirm or reject suggested allocations |
| Partial payments | Track outstanding invoice balances |
| Duplicate detection | Identify potentially repeated references |
| Financial dashboard | View invoice totals, receipts and allocations |
| CSV reporting | Export invoice-level reconciliation details |
| Audit events | Record important reconciliation decisions |
| REST APIs | Django REST Framework and Flask integration |
| Testing | Pytest, Django tests and financial validation |

## Application screenshots

These screenshots were captured from the application running locally on Windows 11.

### Finance dashboard

![ReconDesk finance dashboard](docs/screenshots/dashboard.png)

The dashboard displays invoice value, payment receipts, confirmed allocations, outstanding invoices and payments awaiting allocation.

### Invoice management

![ReconDesk invoice management](docs/screenshots/invoices.png)

Invoices can be recorded, searched and filtered. Outstanding balances update when payments are confirmed.

### Payment management

![ReconDesk payment management](docs/screenshots/payments.png)

Payment records include customer information, payment references, optional invoice hints and unallocated balances.

### Invoice-payment reconciliation

![ReconDesk reconciliation](docs/screenshots/reconciliation.png)

The reconciliation page displays suggested invoice-payment matches, explanation codes, amounts and manual confirmation actions.

In one local run, the application generated six review suggestions, including partial-payment and unmatched cases.

### Automated tests

![ReconDesk automated tests](docs/screenshots/tests.png)

Current test results are in the [Verified results](#verified-results) table below.

## Verified business workflow

The following workflow was demonstrated locally using synthetic records:

1. Create a ₹5,000 invoice.
2. Record a ₹1,000 payment.
3. Request matching through the Flask API.
4. Review the suggested invoice allocation.
5. Confirm the payment in Django.
6. Verify that the outstanding invoice balance decreases to ₹4,000.

A second test confirmed two payments against invoice `INV-001`:

| Payment | Amount | Remaining balance |
|---|---:|---:|
| Original invoice | ₹5,000 | ₹5,000 |
| PAY-001 | ₹3,000 | ₹2,000 |
| PAY-002 | ₹2,000 | ₹0 |

This demonstrates multiple payments against one invoice.

## Financial reporting results

The exported CSV contained:

| Invoice | Total | Allocated | Outstanding |
|---|---:|---:|---:|
| INV-001 | ₹5,000 | ₹5,000 | ₹0 |
| INV-002 | ₹3,500 | ₹0 | ₹3,500 |
| INV-003 | ₹800 | ₹0 | ₹800 |
| Mohammad | ₹5,000 | ₹1,000 | ₹4,000 |
| **Total** | **₹14,300** | **₹6,000** | **₹8,300** |

The totals reconcile:

**₹14,300 = ₹6,000 allocated + ₹8,300 outstanding**

These values come from one local synthetic demonstration. They are not production business results.


## Data warehouse (Item 2)

A separate star-schema warehouse (`warehouse` app) is built from the
OLTP tables by `python manage.py build_warehouse` (pandas transform,
idempotent upsert; never writes back to the OLTP tables):

- `dim_customer` — one row per source customer.
- `dim_date` — one row per calendar date (YYYYMMDD surrogate key).
- `fact_invoice_payment` — one row per allocation, plus one row per
  invoice with no allocation and one row per payment with no
  allocation. Only `allocation_amount` is fully additive;
  `invoice_amount` and `payment_amount` must be deduplicated before
  summing (see `docs/DATABASE_DESIGN.md` for the grain and the
  double-counting analysis).

Five analytical queries live in `sql/` (monthly revenue, customer
lifetime value, average payment lag, reconciliation rate, unmatched
payment aging), all using CTEs and window functions and compatible
with MySQL 8.4 and SQLite. Benchmark methodology, EXPLAIN evidence
and measured results are in `docs/WAREHOUSE_BENCHMARK.md`.

## Kafka Event Streaming Implementation

ReconDesk integrates Apache Kafka for event-driven communication between components. Kafka is containerized using Docker Compose and configured with multiple event topics for invoice processing, payments, reconciliation, and allocation workflows.

> **About the screenshots below (01–05).** They are a *manual Kafka broker smoke test* — topics created and a message produced and consumed by hand with the console tools, before the application was wired into Kafka. They prove a broker ran; they are **not** application-level verification. The hand-typed payload in images 03–04 (`{"event":"invoice_created","invoice_id":102,...}`) does not match the Step 3 event schema and would be rejected as `"invalid"` by the consumer. Live application-level verification is the Step 4 live run.

### Kafka Infrastructure

![Docker Services](docs/screenshots/01-docker-services.png)

### Kafka Topics

![Kafka Topics](docs/screenshots/02-kafka-topics.png)

### Event Production

![Kafka Topic Creation and Producer](docs/screenshots/03-kafka-topic-creation-and-producer.png)

### Event Consumption

![Kafka Consumer Receiving Event](docs/screenshots/04-kafka-consumer-received-event.png)

### Kafka and Docker Build

![Kafka and Docker Build Startup](docs/screenshots/05-kafka-and-docker-build-startup.png)

### Step 3 — Application-level integration (1 December 2026)

One correction first: the screenshots above came from a manual Kafka run, but the `docker-compose.yml` in this repository had no Kafka service at all, so the broker could not actually have run from this file. Step 3 adds the missing piece — a single-node Apache Kafka 4.1.1 broker in KRaft mode (no ZooKeeper), a one-shot `kafka-init` service that creates the four topics, and a standalone `consumer` service — and wires the application into it. No other service was changed.

**Event flow**

```text
Django web/API creates Invoice/Payment
  -> post_save signal (core/signals.py, created only)
  -> transaction.on_commit -> core/kafka_events.py
  -> KafkaProducer (acks=all) -> invoice-events / payment-events
  -> standalone consumer (python manage.py consume_kafka_events)
  -> core.kafka_events.process_event()
  -> ProcessedEvent row + AuditEvent (INVOICE_EVENT_RECEIVED /
     PAYMENT_EVENT_RECEIVED) in one DB transaction
```

**Topics**

| Topic | Producer | Consumer | Purpose |
|---|---|---|---|
| `invoice-events` | Django on invoice creation | `recondesk-consumer` | Invoice created notifications |
| `payment-events` | Django on payment creation | `recondesk-consumer` | Payment created notifications |
| `reconciliation-events` | — (reserved) | — | Created by `kafka-init`; nothing publishes/consumes yet |
| `allocation-events` | — (reserved) | — | Created by `kafka-init`; nothing publishes/consumes yet |

**Event payload** (JSON; amounts are strings to preserve exact decimals)

```json
{
  "event_id": "3f2c…-uuid",
  "event_type": "invoice.created",
  "entity_type": "invoice",
  "entity_id": 42,
  "timestamp": "2026-12-01T17:30:00+00:00",
  "data": {
    "invoice_id": 42,
    "number": "INV-001",
    "customer_id": 7,
    "amount": "5000.00",
    "issued_on": "2026-12-01",
    "due_on": "2026-12-31",
    "finalized": false
  }
}
```

Payment events use `event_type: "payment.created"` with `payment_id`, `reference`, `invoice_hint`, `paid_on` and `amount` in `data`. Every event carries a unique `event_id` (UUID v4).

**Transaction safety and failure behaviour.** Publishing is scheduled with `transaction.on_commit`, so an event is sent only after the creating transaction commits — a rolled-back create publishes nothing. Publishing is best-effort and never breaks invoice/payment creation: if Kafka is disabled (`KAFKA_ENABLED=0`, the default for local/CI runs without a broker) or the broker is unreachable, the failure is logged and the request still succeeds. Publishing flushes synchronously with a 2-second timeout (`producer.flush(timeout=2)` in `core/kafka_events.py`), so a down broker adds up to 2 s to the invoice/payment request that created the record. This is deliberate: the flush is what makes the publish durable before the request returns (`acks=all` + flush = the broker accepted the record). Fire-and-forget (no flush) would remove the latency but could silently drop events when the web process exits before the background send completes, so the flush stays. There is no outbox table in this step, so an event lost to a broker outage is not retried.

**Consumer architecture.** The consumer is a separate process (`core/management/commands/consume_kafka_events.py` → `core/kafka_consumer.py`), runnable independently of the web app, in group `recondesk-consumer` (default). It commits the offset only after `process_event` returns, so a crash before processing re-delivers the message. Malformed messages and poison messages (a non-transient processing failure) are logged and committed, never retried forever. Transient failures — a database `OperationalError`/`InterfaceError`/`InternalError`/`IntegrityError`, or a failed offset commit on a live connection — are **never committed**: the same message is retried with exponential backoff (up to 30 s between attempts; `--max-retries` bounds it, default unlimited) and the consumer does not advance to a later offset while it is uncommitted. An unrelated `IntegrityError` is transient, not poison: the re-read cannot prove which constraint failed, so the error is not proven permanent, and committing it would silently discard an event that might still be processable. If the broker connection itself is broken (a `KafkaConnectionError`/`KafkaTimeoutError`/`NoBrokersAvailable` from `commit()`, or a `KafkaError` mid-poll), the consumer is closed and recreated instead of retrying with the broken instance, resuming from the last committed offset; the redelivered message is deduplicated by `process_event`. It never posts a financial allocation and never calls the matching service — allocation still requires a staff decision through `core/services.py`. Only `invoice.created` and `payment.created` are handled.

**Idempotency.** `process_event` claims the `event_id` in the `ProcessedEvent` table (unique `event_id`, migration `core/migrations/0004_processedevent.py`) inside the same transaction as its `AuditEvent` side effect. A replayed event returns `"duplicate"` and creates nothing. Concurrent duplicates are handled too: if two consumers claim the same `event_id` at once, the loser's `INSERT` fails on the unique constraint; `process_event` confirms the error really was this event's constraint by re-reading the row before returning `"duplicate"` — any other database error propagates instead of being swallowed as a duplicate (Step 4). Malformed events (missing `event_id`/`event_type`/`entity_id`, non-object payload, unknown type) are rejected without a `ProcessedEvent` row; a well-formed event for a missing entity is recorded as processed so it cannot loop forever.

**Files added/changed in Step 3**

- Added: `core/kafka_events.py`, `core/signals.py`, `core/kafka_consumer.py`, `core/management/commands/consume_kafka_events.py`, `core/migrations/0004_processedevent.py`, `tests/test_kafka_events.py`
- Changed: `core/models.py` (`ProcessedEvent`), `core/apps.py` (signal wiring), `core/admin.py` (read-only `ProcessedEvent`), `config/settings.py` (`KAFKA_*`), `requirements.txt` + `requirements-windows.txt` (`kafka-python-ng>=2.2,<3`), `docker-compose.yml` (`kafka`, `kafka-init`, `consumer` services; `web` gets `KAFKA_*`), `.env.example` (`KAFKA_*`)

**Start the integrated system (Docker)**

```bash
docker compose up --build
# web: http://localhost:8000, broker: localhost:9092, consumer: logs via `docker compose logs -f consumer`
```

**Run locally without Docker** (Kafka disabled; app works with no broker)

```powershell
$env:USE_SQLITE="1"; $env:KAFKA_ENABLED="0"
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8081
```

With a local broker on `localhost:9092`, set `KAFKA_ENABLED=1` and run the consumer in its own shell: `python manage.py consume_kafka_events` (or `--max-messages 5` for a verification run that exits).

**Verify event publishing and consumption**

```bash
docker compose exec kafka /opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 --list
docker compose exec kafka /opt/kafka/bin/kafka-console-consumer.sh --bootstrap-server localhost:9092 --topic invoice-events --from-beginning --max-messages 1
docker compose logs -f consumer
# then in Django, inside the web container (a host shell would read a different database): docker compose exec web python manage.py shell -c "from core.models import ProcessedEvent, AuditEvent; print(ProcessedEvent.objects.count(), AuditEvent.objects.filter(action__endswith='EVENT_RECEIVED').count())"
```

**Step 3 tests.** `tests/test_kafka_events.py` (17 tests at Step 3, broker mocked): payload structure, invoice/payment publishing once, no publish on update or rollback, nothing published when disabled, broker failure does not break creation, API creation unaffected, consumer processing, the critical duplicate-replay test, no allocations from the consumer, malformed events, missing-entity events, the consumer loop (good + malformed + duplicate messages), and a publish→consume round trip. Full suite on 1 December 2026 in this VM (SQLite): **91 passed, 2 deselected**. Step 4 added 8 more tests to the same file (25 total); see "Step 4" below.

**Step 3 limitations (not verified here).** Connector bulk sync (`bulk_create`) bypasses `post_save`, so connector-synced records do not publish events in this step. No outbox, DLQ, Schema Registry, metrics, or auth changes were added, per the Step 3 scope. Live broker produce/consume was not run as part of Step 3 (the VM had no Docker daemon); it was run in Step 4, below.

### Step 4 — Live verification + consumer hardening (2 December 2026)

Fixes the issues found in the read-only audit of `0d9a0a1` (see `recondesk-audit-20261202.md` in the project history):

- **Concurrent duplicate delivery (was: event lost).** `process_event` now catches the `IntegrityError` from a lost race on the unique `event_id` constraint and confirms it by re-reading the row in a fresh transaction: if the row exists, the delivery is a `"duplicate"`; any other database error propagates instead of being swallowed as a duplicate (`core/kafka_events.py`).
- **Consumer error handling (was: every failure committed the offset).** Transient failures — a database `OperationalError`/`InterfaceError`/`InternalError`/`IntegrityError` from `process_event`, or a failed offset commit on a live connection — are **never committed**: the same message is retried with exponential backoff (up to 30 s between attempts; `--max-retries` bounds it, default unlimited) and the consumer does not advance to a later offset while it is uncommitted. An unrelated `IntegrityError` is transient, not poison: the re-read cannot prove which constraint failed, so the error is not proven permanent, and committing it would silently discard an event that might still be processable. Malformed and poison messages are still committed, so they cannot stall the partition. A failed commit is retried with the same consumer when the connection is live; if the broker connection itself is broken (`KafkaConnectionError`/`KafkaTimeoutError`/`NoBrokersAvailable` from `commit()`, or a `KafkaError` mid-poll), the consumer is closed and recreated, resuming from the last committed offset, and the redelivered message is deduplicated by `process_event` (`core/kafka_consumer.py`, `--max-retries` on the management command).
- **Dual Kafka listeners (was: host-side clients broken).** The broker now has two listeners: `PLAINTEXT://kafka:9092` for clients inside the Docker network and `PLAINTEXT_HOST://localhost:9092` for clients on the host (host port 9092 maps to container port 9093). A single advertised listener used to redirect host-side clients to `kafka:9092`, which does not resolve outside the network (`docker-compose.yml`).
- **Other audit findings.** The README verification shell command now runs inside the web container (`docker compose exec web ...`); the `consumer` service no longer runs `migrate` (`web` is the only migrator — the consumer retries transient database errors until the tables exist); the 2-second producer flush timeout is documented above; the screenshots at the top of this section are labelled as a manual broker smoke test, not application-level verification.

**Step 4 tests.** `tests/test_kafka_events.py` is now 27 tests (17 Step 3 + 10 Step 4): the concurrent-duplicate `IntegrityError` is a duplicate, an unrelated `IntegrityError` propagates, a 6-thread simultaneous delivery processes exactly once (MySQL only), the consumer retries a transient error then commits, a transient error past the retry budget exits without committing, an unrelated `IntegrityError` is transient and never committed, a poison message is committed and the loop continues, a failed commit is retried without double-processing, a commit that fails because the broker connection is lost recreates the consumer and the message is redelivered and processed once, and a dropped broker connection recreates the consumer with nothing lost. Full suite on 2 December 2026 in this VM: **SQLite 100 passed, 3 deselected** (the 3 are the MySQL-marked tests); **MySQL 8.4.13: 103 passed** (full suite, including the 6-thread simultaneous-delivery test); ruff clean; `docker compose config -q` exits 0.

**Step 4 live verification (this VM, real broker).** Docker networking is blocked in this VM (no bridge/host network, no iptables), so `docker compose up` could not run here. The live run used the same broker image (`apache/kafka:4.1.1`, extracted from the pulled image) with the same listener configuration as the compose file, the same MySQL 8.4.13 server the CI job uses, and the application code from this branch. Results, all against the real broker (`scripts/verify_kafka_live.py` + manual checks): all four topics exist and are listable from both the internal (`kafka:9092`) and host (`localhost:9092`) paths; creating an invoice publishes a valid `invoice.created` event and creating a payment publishes a valid `payment.created` event; the consumer processes both (`ProcessedEvent=2`, `AuditEvent=2`); re-delivering the same event twice through the broker creates no duplicates; stopping the broker does not break invoice creation (the invoice is created, its event is lost — best-effort, no outbox, as documented); after restarting the broker the consumer reconnects and processes a new invoice; a console producer and consumer on `localhost:9092` both work, and the application consumer records the host-produced event. **The `docker compose up` run on a machine with Docker Desktop is still the canonical check** — run the commands below there.

**Live verification on Windows (Docker Desktop) — the canonical run**

```powershell
docker compose up --build
# wait until kafka, kafka-init (completed), web, consumer, db, matcher are healthy
docker compose exec kafka /opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 --list
# expect: allocation-events, invoice-events, payment-events, reconciliation-events
```

Then, in the web UI (http://localhost:8000), create one invoice and one payment, and in another shell run the repeatable check (it creates its own `LIVE-` invoice/payment and asserts every step):

```powershell
docker compose exec web python scripts/verify_kafka_live.py
# expect: all checks PASS, exit code 0
```

Or check manually:

```powershell
docker compose exec kafka /opt/kafka/bin/kafka-console-consumer.sh --bootstrap-server localhost:9092 --topic invoice-events --from-beginning --max-messages 1
docker compose logs -f consumer
docker compose exec web python manage.py shell -c "from core.models import ProcessedEvent, AuditEvent; print(ProcessedEvent.objects.count(), AuditEvent.objects.filter(action__endswith='EVENT_RECEIVED').count())"
```

Broker-down and restart checks:

```powershell
docker compose stop kafka
# create an invoice in the UI — it must still succeed (its event is lost; no outbox yet)
docker compose start kafka
# create another invoice — the consumer must process it (check the counts above)
# host-side check: python manage.py consume_kafka_events --max-messages 1
#   from a host shell with KAFKA_BOOTSTRAP_SERVERS=localhost:9092 — it must connect and exit
```

**Step 4 remaining limitations.** The GitHub Actions runs for this branch have not been checked (GitHub is not connected in this VM); the "Verified results" table now shows the local verified runs (SQLite 100 passed on 4 December 2026, MySQL 8.4.13 103 passed on 2 December 2026) — refresh it with the CI numbers once the SQLite and MySQL 8.4 Actions jobs go green on the Step 4 commit. No outbox, DLQ, Schema Registry, or auth changes were added. Reconciliation/allocation publishing is still reserved for a later step.

## Technology stack

| Layer | Technology |
|---|---|
| Programming | Python 3.12 |
| Primary backend | Django 5.2 |
| REST API | Django REST Framework |
| Matching service | Flask 3.1 |
| Frontend | HTML, CSS, Bootstrap, Django templates |
| Local database | SQLite |
| MySQL target | MySQL 8.4 / InnoDB |
| Analytics | SQL, Pandas |
| Testing | Pytest, pytest-django |
| Development tools | Git, GitHub, PowerShell |
| CI configuration | GitHub Actions |

## System architecture

```mermaid
flowchart TD
    A[Finance Staff] --> B[Django Web Application]
    B --> C[Customer and Invoice Management]
    B --> D[Payment Management]
    B --> E[Django REST APIs]
    B --> F[(SQLite or MySQL)]
    B --> G[Flask Matching API]
    G --> H[Rule-Based Matching]
    H --> G
    G --> B
    B --> I[Human Review]
    I --> J[Confirmed Allocations]
    J --> F
    F --> K[Dashboard and CSV Reports]
```

Django manages users, financial records, approvals and reports.

Flask handles matching suggestions through a separate REST endpoint. It does not directly modify the financial database.

Financial allocations occur only after confirmation by an authorized user.

## Database design

The project includes these models:

- Customer
- Invoice
- Payment
- PaymentAllocation
- ReconciliationRun
- ReconciliationSuggestion
- AuditEvent

Relationships are managed using Django ORM models and database constraints.

## How matching works

```mermaid
flowchart TD
    A[Invoice and Payment Records] --> B[Run Matching]
    B --> C[Check References and Amounts]
    C --> D{Suitable Match?}
    D -->|Yes| E[Create Review Suggestion]
    D -->|No| F[Flag for Investigation]
    E --> G{Staff Decision}
    G -->|Confirm| H[Validate Remaining Balances]
    H --> I[Record Allocation and Audit Event]
    G -->|Reject| J[Record Rejection]
    I --> K[Update Financial Reports]
```

The matching process uses deterministic rules and explanation codes. It is not an AI or machine-learning system.

Ambiguous and unmatched payments require human investigation.

## SaaS connector layer

ReconDesk can pull invoices and payments from an external API into
its database, so reconciliation runs on extracted data. The
connector is a `connectors/` package built around an abstract
`BaseConnector` (authenticate, fetch page, extract, map, sync),
with Basic / Bearer / API-key auth from environment variables,
cursor pagination, 429 + `Retry-After` handling with exponential
backoff and jitter, an incremental sync cursor stored per
connector, idempotent upserts on a unique `(source, external_id)`,
and a database lease so two simultaneous syncs cannot corrupt
data. The concrete connector talks to a deterministic local mock
server (`connectors/mock_server.py`) — no real Stripe key or
account is needed, and the mock can be swapped for Stripe test
mode by changing the base URL, auth, and mapping. Full design,
auth (including how OAuth 2.0 would plug in), and measured
benchmarks: [docs/CONNECTORS.md](docs/CONNECTORS.md).

```bash
MOCK_API_TOKEN=mock-test-token python -m connectors.mock_server
# in another shell, with USE_SQLITE=1 and the MOCK_CONNECTOR_* vars set:
python manage.py sync_connector mock --full   # first run
python manage.py sync_connector mock          # later runs: incremental only
```

## Run locally without Docker

### Requirements

- Windows 11
- Python 3.12
- PowerShell
- Internet connection for installing dependencies

Docker and MySQL are not required for the initial SQLite setup.

### 1. Open PowerShell in the project directory

```powershell
Set-Location "D:\Downloads\ReconDesk-Final\ReconDesk-Final"
```

### 2. Install dependencies

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\scripts\setup_windows.ps1
```

### 3. Start Flask

Open a separate PowerShell window:

```powershell
Set-Location "D:\Downloads\ReconDesk-Final\ReconDesk-Final"
Set-ExecutionPolicy -Scope Process Bypass
.\scripts\start_flask.ps1
```

Flask should run at:

http://127.0.0.1:5000

### 4. Start Django

Open another PowerShell window:

```powershell
Set-Location "D:\Downloads\ReconDesk-Final\ReconDesk-Final"

$env:USE_SQLITE="1"
$env:DEBUG="1"
$env:MATCHER_URL="http://127.0.0.1:5000"
$env:MATCHER_SHARED_TOKEN="local-demo-token"

.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8081
```

The shared token must match the Flask service configuration.

### 5. Create an admin account

In another PowerShell window:

```powershell
Set-Location "D:\Downloads\ReconDesk-Final\ReconDesk-Final"
$env:USE_SQLITE="1"

.\.venv\Scripts\python.exe manage.py createsuperuser
```

### 6. Open ReconDesk

http://127.0.0.1:8081/accounts/login/

Sign in using the superuser account.

If you encounter unapplied model changes, generate and apply migrations before running the server.

For MySQL configuration, see `docs/MYSQL_SETUP.md`.

## Testing and verified results

Run the test suite:

```powershell
Set-Location "D:\Downloads\ReconDesk-Final\ReconDesk-Final"

$env:USE_SQLITE="1"
$env:MATCHER_URL="http://127.0.0.1:5000"
$env:MATCHER_SHARED_TOKEN="local-demo-token"

.\.venv\Scripts\python.exe -m pytest -q -rs
```

### Verified results

Current results, verified 2–4 December 2026 in this VM unless a row says otherwise. The GitHub Actions jobs for the current branch have not run yet (GitHub is not connected in this VM); the CI row below is the last green run, on an earlier commit.

| Check | Verified result |
|---|---|
| Pytest, SQLite | **142 passed, 7 deselected** (the 7 MySQL-only tests) — verified 4 December 2026 |
| Pytest, MySQL 8.4.13 | **149 passed** (full suite, including the 6-thread simultaneous-delivery test, the 16 warehouse tests and the 22 data-quality tests) — verified 4 December 2026 |
| Data-quality quarantine | `RejectedRecord` (SHA-256 fingerprint, atomic upsert, occurrence counts) + DQ counters + per-run reconciliation; 22 tests in `tests/test_data_quality.py` — verified 4 December 2026 on SQLite and MySQL 8.4.13; see `docs/DATA_QUALITY.md` |
| Warehouse ETL + analytical queries | 16 warehouse tests in `tests/test_warehouse.py` (dimensions, fact grain, multiple/partial allocations, unmatched payments, ETL idempotency, exact results for all five analytical queries) — verified 4 December 2026 on SQLite and MySQL 8.4.13 |
| Warehouse benchmark, MySQL 8.4.13 | 150,000 fact rows (10k customers / 100k invoices / 100k payments / 50k allocations): monthly revenue 755 ms mean, customer lifetime value 438 ms, average payment lag 616 ms, reconciliation rate 198 ms, unmatched payment aging 479 ms — after four covering indexes (migration `0002`); see `docs/WAREHOUSE_BENCHMARK.md` |
| Connector tests | 25 unit (mocked HTTP, incl. the bulk_create-no-PKs regression test) + 6 mock-server integration + 1 MySQL concurrency test |
| Kafka tests | 27 tests in `tests/test_kafka_events.py` (17 Step 3 + 10 Step 4); live broker checks re-run 2 December 2026 (verify script all-pass, broker-level duplicate, broker-down + restart recovery) |
| Full mock sync | 200 records created (100 invoices + 100 payments, 10 customers); incremental re-run fetched 0; `--full` re-run created 0, skipped 200 (idempotent) |
| Benchmark, 1,000 records | Per-row 1.348 s / 3,522 queries; bulk 0.114 s / 34 queries — **11.8× faster** (re-run 19 Nov 2026 after the MySQL bulk_create fix; pre-fix: 12.4×) |
| Benchmark, 10,000 records | Per-row 13.545 s / 35,085 queries; bulk 1.190 s / 205 queries — **11.4× faster** (pre-fix: 11.3×) |
| Windows 11 / Python 3.12 / SQLite | Django and Flask started without Docker; login, invoice creation, payment recording and reconciliation demonstrated (5 November 2026) |
| Financial reconciliation / CSV | Four synthetic invoices: ₹14,300 invoiced, ₹6,000 allocated, ₹8,300 outstanding |
| GitHub Actions pipeline | **Both jobs passed** on commit `755547df` — the last CI run; no CI run on the current branch yet |
| Live Stripe / GitHub API call | Not made; the mock server is the only provider exercised. OAuth 2.0 is documented only, not built. |
| Production deployment and security review | Not performed |

**[Inspect successful CI run #2](https://github.com/yusufthecoder474/ReconDesk-Final/actions/runs/42074401700)** · [CI workflow](.github/workflows/ci.yml)

The SQLite suite deliberately excludes the 3 MySQL-only tests because SQLite does not implement equivalent `SELECT FOR UPDATE` locking. Those tests passed in the local MySQL 8.4.13 run on 2 December 2026. Local results validate the tested scenarios, not production readiness or performance at scale.

Benchmark method and the full results table are in [docs/CONNECTORS.md](docs/CONNECTORS.md) and `scripts/benchmark_results.json`.

## Agile and SDLC

ReconDesk includes documentation for:

- Software requirements
- User stories
- Product backlog
- Sprint scopes
- Acceptance criteria
- Architecture
- Database design
- Test planning
- Requirements traceability
- Release preparation

The repository follows a practical software development life cycle:

**Requirements → Design → Implementation → Testing → Verification → Documentation**

The sprint documents describe planned work scopes and should not be interpreted as evidence of historical Scrum ceremonies.

## Research component

### Research question

How accurately can explainable rule-based reconciliation identify invoice-payment matches compared with exact-reference matching on synthetic data?

The project includes:

- A simple baseline matcher
- A rule-based matching approach
- Synthetic evaluation data
- Reproducible evaluation scripts
- Analysis of incorrect and ambiguous matches

The experiment is educational. Results do not establish a new reconciliation algorithm or real-world performance.

See `EVALUATION_RESULTS.md` and `docs/RESEARCH.md`.

## Project structure

```text
ReconDesk/
├── core/              # Django app; kafka_events.py (publish/process),
│                      # kafka_consumer.py, signals.py, consume_kafka_events cmd
├── config/
├── connectors/        # SaaS connector layer (see docs/CONNECTORS.md)
├── flask_matcher/
├── templates/
├── static/
├── tests/
├── scripts/           # includes benchmark_sync.py + benchmark_results.json
├── docs/
│   └── screenshots/
│       ├── dashboard.png
│       ├── invoices.png
│       ├── payments.png
│       ├── reconciliation.png
│       └── tests.png
├── data/
├── .github/
│   └── workflows/
├── manage.py
├── requirements-windows.txt
├── README.md
└── LICENSE
```

## Known limitations

- SQLite alone cannot establish MySQL transaction safety; an InnoDB-specific concurrency test passed in CI, but broader multi-user and production-load testing has not been performed.
- Matching rules may suggest incorrect records when references are misleading.
- Staff must review suggestions before confirming allocations.
- The application does not integrate with real bank accounts.
- It does not provide a complete general ledger or financial accounting platform.
- Synthetic evaluation results should not be treated as production metrics.
- Production deployment and independent security testing remain future work.

## License

Released under the MIT License. See `LICENSE`.

---

<div align="center">

**ReconDesk — Clearer invoice tracking, explainable payment matching and human-reviewed reconciliation.**

Built as a final-year software engineering project with Python, Django, Flask and SQL.

</div>
