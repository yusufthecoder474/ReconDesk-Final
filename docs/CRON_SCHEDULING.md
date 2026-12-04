# Cron Scheduling — Connector Sync Run-Book

This run-book covers running the ReconDesk connector sync
(`manage.py sync_connector`) unattended from cron. It is an
operational guide for a **tested cron-ready command**; it is not
itself a production scheduler installation. No cron job is installed
by this document, and no scheduled run has been executed in
production.

Related: `docs/CONNECTORS.md` (connector design), `docs/DATA_QUALITY.md`
(quarantine and reconciliation), and the `sync_connector` command
docstring (exit-code contract).

## Exit-code contract

The command never needs interactive input and never reports a
failed sync as successful.

| Exit code | Meaning |
|---|---|
| `0` | Success. The sync completed, the run status is `succeeded`, and per-run reconciliation passed. Also `0` for a safe skip: another sync already holds the database lease, this invocation wrote nothing, and the work is being handled by the other instance. (The staff API returns HTTP 200 for the same case.) |
| `1` | Failure. The sync run failed (including a quarantine persistence failure or a reconciliation failure), the connector or its configuration is invalid, or an unexpected exception occurred. The failure is printed to stderr and the run record holds the error and the counters. |

A non-zero exit from cron is the signal that a human should look
at the log and the run record (§8–§9). A `0` with a "skipped"
summary is normal when two invocations overlap (§10).

## 1. Required environment variables

The command reads its configuration from the process environment
(`connectors/config.py::ConnectorConfig.from_env`). Secrets come
from environment variables only; nothing prints, logs or returns a
secret value. Copy `.env.example` to `.env` and fill it in — `.env`
is git-ignored and must never be committed.

| Variable | Required | Notes |
|---|---|---|
| `MOCK_CONNECTOR_BASE_URL` | Yes | Base URL of the external API. Locally this is the mock server (default `http://127.0.0.1:5001`). |
| `MOCK_CONNECTOR_AUTH_TYPE` | No (default `bearer`) | `bearer`, `basic` or `api_key`. |
| `MOCK_CONNECTOR_API_TOKEN` | Yes for `bearer` / `api_key` | Bearer token / API key. Never commit a real token. |
| `MOCK_CONNECTOR_USERNAME` | Yes for `basic` | Only used when `AUTH_TYPE=basic`. |
| `MOCK_CONNECTOR_PASSWORD` | Yes for `basic` | Only used when `AUTH_TYPE=basic`. |
| `MOCK_CONNECTOR_PAGE_SIZE` | No (default `100`) | Records per page. Must be ≥ 1. |
| `MOCK_CONNECTOR_MAX_RETRIES` | No (default `3`) | Retries for 429/5xx (4 attempts total). Must be ≥ 0. |
| `MOCK_CONNECTOR_TIMEOUT` | No (default `10`) | HTTP timeout in seconds. |
| `SECRET_KEY` | Yes (Django) | Django secret key. |
| `DEBUG` | No (default `0`) | Keep `0` for unattended runs. |
| `ALLOWED_HOSTS` | Yes (Django) | e.g. `localhost,127.0.0.1`. |
| `MYSQL_DATABASE` | Yes (MySQL) | e.g. `recondesk`. |
| `MYSQL_USER` | Yes (MySQL) | e.g. `recondesk`. |
| `MYSQL_PASSWORD` | Yes (MySQL) | Database password. |
| `MYSQL_HOST` | Yes (MySQL) | e.g. `127.0.0.1` or `db` (Docker). |
| `MYSQL_PORT` | No (default `3306`) | MySQL port. |

If `MOCK_CONNECTOR_BASE_URL` is empty, or a `bearer`/`api_key`
auth type has no token, the command fails fast with exit code 1
and a `ConnectorAuthError` (the run is recorded as `failed`).

**Do not put passwords, API keys or tokens directly into the
crontab.** Put them in `<REPO_DIR>/.env` (see §6) and let the cron
entry load that file.

## 2. Python virtual environment setup

The command runs inside the project's virtual environment, which
must have the project dependencies installed.

```sh
cd <REPO_DIR>
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

`<REPO_DIR>` is the repository working directory (the directory
containing `manage.py`). Replace it with the real path on the
machine that runs cron. The crontab example in §6 uses
`<REPO_DIR>/.venv/bin/python` explicitly so cron does not depend
on the user's `PATH` or an activated shell.

Verify the environment before scheduling:

```sh
<REPO_DIR>/.venv/bin/python manage.py check
<REPO_DIR>/.venv/bin/python manage.py makemigrations --check --dry-run
```

Both must exit 0.

## 3. Repository working directory

The cron entry must run from the repository root, because
`manage.py` and `.env` live there and Django resolves settings
relative to it. The example in §6 does an explicit `cd
<REPO_DIR>` first. Do not run the command from another directory.

## 4. Database availability requirements

- **MySQL 8.4** (production) must be running and reachable at
  `MYSQL_HOST:MYSQL_PORT` before the cron entry fires. If the
  database is down, the command fails with exit code 1 and the run
  is recorded as `failed` (or no run is recorded if the database
  cannot be reached at all — in that case the traceback in the log
  is the only record).
- **Migrations must be applied.** Run `python manage.py migrate
  --noinput` after every deployment, before the next scheduled
  sync. The sync creates `ConnectorSyncRun` rows and updates
  `ConnectorSyncState`; both tables must exist.
- **SQLite** (`USE_SQLITE=1`) is for local development and tests
  only. Do not schedule production syncs against SQLite: it does
  not support the concurrent-write behaviour the lease relies on.
- The mock API server (or the real external API) must be reachable
  at `MOCK_CONNECTOR_BASE_URL`. If it is down, the HTTP client
  retries 429/5xx with backoff and then fails with exit code 1.

## 5. How to test the management command manually

Run it exactly as cron will, from the repository root, with the
same environment file. Start the mock server first for a local
test:

```sh
cd <REPO_DIR>
# Terminal 1: mock API on port 5001.
python -m connectors.mock_server
# Terminal 2: the sync itself.
set -a; . ./.env; set +a
.venv/bin/python manage.py sync_connector mock --full
```

Expected output (paths and counts will differ):

```
Starting sync: connector=mock full=True use_bulk=True
Sync #1 succeeded: connector=mock duration=0.42s fetched=200 accepted=200 rejected=0 created=200 updated=0 skipped=0 quarantine_failures=0 reconciliation=passed
```

Then run it again without `--full` (incremental). The second run
should fetch 0 records and exit 0:

```sh
.venv/bin/python manage.py sync_connector mock
```

Check the exit code explicitly:

```sh
.venv/bin/python manage.py sync_connector mock; echo "exit=$?"
```

`exit=0` means success (or a safe skip). `exit=1` means failure;
read the log and the run record (§8).

To test the already-running path manually, hold the lease in one
shell and run the command in another — this needs the Django
shell:

```sh
.venv/bin/python manage.py shell -c "
from connectors.sync_service import acquire_run
acquire_run('mock')
print('lease held — run the command in another shell now')
"
```

While that lease is held, `sync_connector` prints `Sync #N
skipped: another mock sync is already running.` and exits 0. (The
shell process exits when the `-c` command finishes, so the lease
row stays `running` in the database until it is cleared — see §9
for how to clear a stale lease. Do not do this on a production
database except to verify the skip behaviour.)

## 6. How to install a cron entry

Edit the crontab of the user that owns the repository and the
virtual environment:

```sh
crontab -e
```

Add an entry. Replace `<REPO_DIR>` with the real repository path
(e.g. `/home/<user>/ReconDesk-Final`). The example below runs an
incremental sync every hour at minute 5. **This is an example
interval, not a production decision** — choose the interval from
how fresh the data needs to be, and how long a sync takes (a sync
that takes longer than the interval will simply skip the next
invocation; see §10).

```cron
# ReconDesk connector sync (incremental). See docs/CRON_SCHEDULING.md.
# Secrets live in <REPO_DIR>/.env — never in this crontab.
TZ=UTC
5 * * * * cd <REPO_DIR> && set -a; . <REPO_DIR>/.env; set +a; <REPO_DIR>/.venv/bin/python manage.py sync_connector mock >> <REPO_DIR>/logs/sync.log 2>&1
```

How to read the entry:

- `TZ=UTC` pins the schedule to UTC, matching Django's
  `TIME_ZONE = "UTC"` (see §Timezone below). Change it to
  `TZ=Asia/Calcutta` if the schedule should follow IST instead.
- `cd <REPO_DIR>` puts the command in the repository root (§3).
- `set -a; . <REPO_DIR>/.env; set +a` loads the environment file
  (including secrets) into the shell. `set -a` exports every
  variable the file defines.
- `<REPO_DIR>/.venv/bin/python manage.py sync_connector mock`
  is the actual command, with the real arguments: the positional
  connector name `mock`, no `--full` (incremental), bulk upserts
  (the default), and the auth/base URL from the environment.
- `>> <REPO_DIR>/logs/sync.log 2>&1` appends stdout and stderr
  to the log file (§7). Create the directory first:
  `mkdir -p <REPO_DIR>/logs`.

A full sync uses the same entry with `--full` added (see §11).
Do not schedule a full sync on the same cadence as the
incremental one — run it manually or as a separate, rarer entry.

Verify the entry was installed:

```sh
crontab -l | grep sync_connector
```

## 7. How to redirect stdout and stderr to log files

The example in §6 appends both streams to one file:

```cron
>> <REPO_DIR>/logs/sync.log 2>&1
```

- `>>` appends (never truncates). `2>&1` sends stderr to the
  same file, so failure messages and tracebacks land in the log
  alongside the summaries.
- Rotate the log so it does not grow without bound. With
  `logrotate`, add `/etc/logrotate.d/recondesk`:

  ```
  <REPO_DIR>/logs/sync.log {
      daily
      rotate 14
      compress
      missingok
      notifempty
  }
  ```

- If the log file is missing or unwritable, cron mails the output
  to the crontab owner instead (if mail is configured). Check that
  the `logs/` directory exists and is writable by the cron user
  before installing the entry.

Each run writes two lines to the log: a `Starting sync:` line and
a one-line summary (or an error). A successful run looks like:

```
Starting sync: connector=mock full=False use_bulk=True
Sync #42 succeeded: connector=mock duration=0.38s fetched=12 accepted=12 rejected=0 created=3 updated=9 skipped=0 quarantine_failures=0 reconciliation=passed
```

A failed run looks like:

```
Starting sync: connector=mock full=False use_bulk=True
Sync #43 failed: connector=mock duration=0.51s fetched=12 accepted=10 rejected=2 created=10 updated=0 skipped=0 quarantine_failures=2 reconciliation=passed
Error: Quarantine persistence failed for 2 rejected record(s); watermark not advanced. First failure: ...
CommandError: Sync #43 failed: Quarantine persistence failed for 2 rejected record(s); watermark not advanced. First failure: ...
```

An unexpected exception also logs a full traceback (via the
`logging` module) before the `CommandError` line.

## 8. How to inspect failed and successful sync runs

Two sources, and they should agree:

**a) The log file** — the summary line for each run (§7). Grep
for failures:

```sh
grep -E "failed|CommandError" <REPO_DIR>/logs/sync.log
```

**b) The database audit record** — `ConnectorSyncRun` holds one
row per run, and the Django admin lists them (read-only for
`RejectedRecord`). From the Django shell:

```sh
cd <REPO_DIR>
set -a; . ./.env; set +a
.venv/bin/python manage.py shell -c "
from connectors.models import ConnectorSyncRun
for r in ConnectorSyncRun.objects.order_by('-started_at')[:10]:
    print(r.pk, r.connector_name, r.status, r.started_at,
          'fetched=', r.records_fetched, 'accepted=', r.records_accepted,
          'rejected=', r.mapping_errors, 'created=', r.records_created,
          'updated=', r.records_updated, 'skipped=', r.records_skipped,
          'quarantine_failures=', r.quarantine_failures,
          'reconciliation=', r.reconciliation_status, 'error=', r.error)
"
```

Or use the staff-only API (`GET /api/connector/sync-runs/` — see
`docs/CONNECTORS.md`).

What to check on a failed run:

- `status` — `failed`.
- `error` — the human-readable failure (e.g. quarantine failure,
  reconciliation discrepancy, auth error).
- `reconciliation_status` — `failed` means the run's own counters
  do not add up (`fetched != accepted + rejected`, or `accepted !=
  created + updated + skipped`); see `details["reconciliation"]
  ["discrepancies"]` for the exact numbers.
- `quarantine_failures` — how many rejected records could not be
  persisted. The corresponding `RejectedRecord` rows are missing;
  the next run retries them (see §9).
- `details["rejection_summary"]` — total rejections, by reason
  code and by resource.
- The `RejectedRecord` table (Django admin, read-only) holds every
  persisted rejection with its payload, field, reason code and
  occurrence count.

A run whose `status` is `succeeded` but whose
`reconciliation_status` is `failed` cannot happen through the
command (the sync service marks such a run `failed`), but if you
ever see one in the database, treat it as a failure and
investigate — the command's safety net exits 1 for it.

## 9. How to recover after a failed run

Most failures are self-healing: **just run the command again**
(or wait for the next cron invocation). The sync is incremental
and idempotent, so a re-run re-fetches from the stored watermark
and re-processes only what changed. Do not delete data to
"fix" a failed run.

By failure type:

- **Quarantine persistence failure** (`quarantine_failures > 0`):
  the watermark was **not** advanced, so the next run re-fetches
  from the previous cursor and retries the rejected records.
  First fix the underlying cause (usually the database being
  unreachable or a constraint error — check the log), then re-run.
  Good records from the failed run already landed and are
  upserted idempotently on retry.
- **Reconciliation failure** (`reconciliation_status=failed`):
  the watermark was **not** advanced. The run's counters do not
  add up, which means records were lost or double-counted in
  that run. Inspect `details["reconciliation"]["discrepancies"]`
  and the log, fix the cause, then re-run. Do not advance the
  watermark by hand.
- **Configuration / auth failure** (e.g. missing base URL or
  token): fix the environment (`.env` or the connector settings)
  and re-run. The failed run is recorded with the error.
- **External API down / 5xx**: the client retries 429/5xx with
  backoff (4 attempts). If it still fails, wait for the API and
  re-run; the watermark is unchanged.
- **Stale lease** (a run row stuck in `running` because the
  process was killed, e.g. the machine rebooted mid-sync): the
  next invocation will keep skipping with "already running".
  Clear it explicitly — never silently — with `--force`, then
  re-run:

  ```sh
  .venv/bin/python manage.py sync_connector mock --force
  ```

  `--force` clears a live-run lease for the connector (it reports
  `Cleared N stale lease(s).`). Use it only when you are sure no
  sync is actually running; it is an operator action, not part
  of the scheduled entry. Do **not** add `--force` to the crontab.

- **Already-running skip**: not a failure. No recovery needed;
  the other instance is doing the work (exit 0, see §10).

After recovery, confirm the next run succeeds (exit 0) and the
watermark advances (`ConnectorSyncState.last_synced_at` moves
forward). If a run keeps failing, stop the cron entry (§12) and
investigate before re-enabling it.

## 10. How to avoid overlapping executions

Overlapping syncs are prevented by the database lease, not by
cron:

- `ConnectorSyncRun` has a unique `active_key` on the connector
  name. `acquire_run` takes the lease in a single transaction;
  the winner runs, the loser gets an `already_running` run and
  writes nothing.
- The loser exits **0** (safe skip) and prints `Sync #N skipped:
  another <connector> sync is already running.` Cron treats this
  as success, so overlapping invocations do not generate failure
  alerts.
- Do not use `flock` or another external lock as well — the
  database lease is the single source of truth, and a second lock
  can deadlock with it or hide a stale lease.
- Keep the cron interval longer than a typical sync duration.
  If a sync regularly takes longer than the interval, the next
  invocation will skip (exit 0) and the sync effectively runs
  back-to-back; that is safe but wasteful — lengthen the interval
  instead.
- A lease is held only for the duration of one `run_sync` call.
  A successful run releases it; a failed run releases it too
  (the run row is marked `failed`). Only a killed process leaves
  a stale lease, which is cleared with `--force` (§9).

## 11. How to perform a full sync versus incremental sync

- **Incremental (default, what cron should run):** omit
  `--full`. Only records changed since the stored watermark
  (`ConnectorSyncState.last_synced_at` / `last_external_id`)
  are fetched. This is the normal scheduled operation.

  ```sh
  .venv/bin/python manage.py sync_connector mock
  ```

- **Full sync:** pass `--full`. The stored cursor is ignored and
  every record is re-fetched and upserted idempotently. Use it
  after a data fix, a mapping change, or when the watermark is
  suspected to be wrong. It is slower and re-processes everything,
  so run it manually or as a separate, rarer cron entry — not on
  the same cadence as the incremental one.

  ```sh
  .venv/bin/python manage.py sync_connector mock --full
  ```

- **Per-row mode:** `--no-bulk` uses per-row saves instead of bulk
  upserts. It is much slower and exists for debugging a bulk
  failure; do not schedule it.
- **Auth / URL overrides:** `--base-url` and `--auth-type` override
  the environment for one invocation. Prefer setting the
  environment (`.env`) and do not put overrides in the crontab.

## 12. How to disable or remove the cron entry

To pause scheduling without losing the entry, comment it out:

```sh
crontab -e
# 5 * * * * cd <REPO_DIR> && ...
```

To remove it entirely, delete the line from `crontab -e`, or
remove the whole crontab with `crontab -r` (this removes **all**
entries for that user — prefer editing).

After disabling, in-flight runs are unaffected (a running sync
finishes normally), and the next scheduled invocation simply does
not happen. The watermark and all run records stay in the
database, so re-enabling later resumes incremental sync from
where it left off.

## Timezone

- **Django** stores all run timestamps in UTC
  (`TIME_ZONE = "UTC"`, `USE_TZ = True`). `started_at`,
  `finished_at` and `ConnectorSyncState.last_synced_at` are UTC.
- **Cron** interprets the schedule in the system's local timezone,
  unless `TZ` is set in the crontab. The example in §6 sets
  `TZ=UTC` so the schedule matches Django. If the operator prefers
  IST, set `TZ=Asia/Calcutta` in the crontab instead — the stored
  timestamps stay UTC either way.
- Log lines do not carry a timezone; the log file's timestamps are
  the system's local time (whatever `date` reports on that
  machine). When correlating a log line with a run row, convert
  accordingly.

## What this run-book does not cover

- No production cron job has been installed by this document, and
  no scheduled run has been executed in production. Installing the
  entry in §6 is an operator action on a real machine.
- No scheduler dependency was added (no Airflow, Celery,
  APScheduler or Kubernetes CronJob). Scheduling is plain cron
  plus the existing database lease.
- No monitoring or alerting platform was added. Failure detection
  is the exit code (cron's own failure signal), the log file, and
  the `ConnectorSyncRun` audit record.
