"""Sync invoices/payments from an external connector into ReconDesk.

Usage (mock server running on port 5001)::

    python -m connectors.mock_server &   # or: MOCK_SERVER_PORT=5001 ...
    python manage.py sync_connector mock --full

Subsequent runs without ``--full`` are incremental: only records
changed since the stored cursor are fetched. A second simultaneous
run exits with "already running" and writes nothing.

Cron-ready exit-code contract
-----------------------------
The command is safe to run unattended from cron (see
``docs/CRON_SCHEDULING.md``). It never needs interactive input and
never reports a failed sync as successful:

- ``0`` — success. The sync completed, the run status is
  ``succeeded``, and per-run reconciliation passed. Also ``0`` for
  the already-running case: another sync holds the database lease,
  this invocation wrote nothing, and the work is being handled by
  the other instance (a safe skip, not an error — the staff API
  returns HTTP 200 for the same case).
- ``1`` — failure. The sync run failed (including a quarantine
  persistence failure or a reconciliation failure), the connector
  or its configuration is invalid, or an unexpected exception
  occurred. The failure is printed to stderr and the run record
  (``ConnectorSyncRun``) holds the error and the counters.

No secret (token, password, API key) and no source payload is ever
printed or logged; summaries carry counts and statuses only.
"""

import logging
import time

from django.core.management.base import BaseCommand, CommandError

from connectors.config import ConnectorConfig
from connectors.errors import ConnectorError
from connectors.mock_connector import MockConnector
from connectors.models import ConnectorSyncRun
from connectors.sync_service import clear_stale_lease

logger = logging.getLogger(__name__)

CONNECTORS = {"mock": MockConnector}

# Exit codes. Django maps a raised CommandError to exit code 1; a
# normal return is exit code 0.
EXIT_SUCCESS = 0
EXIT_FAILURE = 1


class Command(BaseCommand):
    help = "Sync invoices and payments from an external connector."

    def add_arguments(self, parser):
        parser.add_argument(
            "connector", nargs="?", default="mock", choices=list(CONNECTORS)
        )
        parser.add_argument(
            "--full", action="store_true", help="Ignore the stored cursor"
        )
        parser.add_argument(
            "--no-bulk",
            action="store_true",
            help="Use per-row saves instead of bulk upserts",
        )
        parser.add_argument(
            "--base-url", default=None, help="Override the connector base URL"
        )
        parser.add_argument(
            "--auth-type",
            default=None,
            choices=["bearer", "basic", "api_key"],
            help="Override the auth scheme",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Clear a stale live-run lease before syncing",
        )

    def _summary(self, run, duration_s):
        """One-line run summary: counts and statuses only, no payloads."""
        return (
            f"Sync #{run.pk} {run.status}: connector={run.connector_name} "
            f"duration={duration_s:.2f}s fetched={run.records_fetched} "
            f"accepted={run.records_accepted} "
            f"rejected={run.mapping_errors} "
            f"created={run.records_created} updated={run.records_updated} "
            f"skipped={run.records_skipped} "
            f"quarantine_failures={run.quarantine_failures} "
            f"reconciliation={run.reconciliation_status}"
        )

    def handle(self, *args, **options):
        started = time.monotonic()
        try:
            config = ConnectorConfig.from_env()
        except ValueError as exc:
            # A non-numeric PAGE_SIZE / MAX_RETRIES / TIMEOUT env var.
            raise CommandError(
                f"Invalid connector configuration: {exc}"
            ) from exc
        if options["base_url"]:
            config.base_url = options["base_url"].rstrip("/")
        if options["auth_type"]:
            config.auth_type = options["auth_type"]
        if options["force"]:
            cleared = clear_stale_lease(config.name, force=True)
            self.stdout.write(f"Cleared {cleared} stale lease(s).")
        connector = CONNECTORS[options["connector"]](config=config)
        self.stdout.write(
            f"Starting sync: connector={config.name} "
            f"full={bool(options['full'])} "
            f"use_bulk={not options['no_bulk']}"
        )
        try:
            run = connector.sync(
                full=options["full"], use_bulk=not options["no_bulk"]
            )
        except ConnectorError as exc:
            # run_sync already marked the run FAILED and recorded the
            # error; report it and exit non-zero.
            raise CommandError(f"Sync failed: {exc}") from exc
        except Exception:
            # Unexpected: never report success. Log the traceback for
            # diagnosis, then fail with a clear message.
            logger.exception("Unexpected error during sync")
            raise CommandError(
                "Sync failed with an unexpected error; "
                "see the log for the traceback."
            )
        duration_s = time.monotonic() - started
        summary = self._summary(run, duration_s)
        if run.status == ConnectorSyncRun.STATUS_ALREADY_RUNNING:
            # Safe skip: another sync holds the lease and is doing
            # the work. Not an error; exit 0.
            message = (
                f"Sync #{run.pk} skipped: another {config.name} "
                "sync is already running."
            )
            self.stdout.write(self.style.WARNING(message))
            return
        if run.status == ConnectorSyncRun.STATUS_FAILED:
            self.stderr.write(self.style.ERROR(summary))
            self.stderr.write(f"Error: {run.error}")
            raise CommandError(f"Sync #{run.pk} failed: {run.error}")
        if (
            run.reconciliation_status
            == ConnectorSyncRun.RECONCILIATION_FAILED
        ):
            # Belt and braces: run_sync marks a reconciliation failure
            # as a failed run, so this should not be reachable. If it
            # ever is, do not report success.
            self.stderr.write(self.style.ERROR(summary))
            raise CommandError(
                f"Sync #{run.pk} reconciliation failed: "
                f"{run.details.get('reconciliation', {}).get('discrepancies')}"
            )
        self.stdout.write(self.style.SUCCESS(summary))
