"""Sync bookkeeping is read-only in admin; syncs run via the
management command or the staff API, never by editing rows here."""

from django.contrib import admin

from .models import ConnectorSyncRun, ConnectorSyncState, RejectedRecord


@admin.register(ConnectorSyncState)
class ConnectorSyncStateAdmin(admin.ModelAdmin):
    list_display = ("connector_name", "last_synced_at", "last_external_id")
    readonly_fields = ("connector_name", "last_synced_at", "last_external_id")


@admin.register(ConnectorSyncRun)
class ConnectorSyncRunAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "connector_name",
        "status",
        "started_at",
        "records_fetched",
        "records_created",
        "records_updated",
        "mapping_errors",
        "quarantine_failures",
        "reconciliation_status",
    )
    readonly_fields = (
        "connector_name",
        "status",
        "active_key",
        "started_at",
        "finished_at",
        "records_fetched",
        "records_accepted",
        "records_created",
        "records_updated",
        "records_skipped",
        "mapping_errors",
        "quarantine_failures",
        "reconciliation_status",
        "error",
        "details",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RejectedRecord)
class RejectedRecordAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "source_name",
        "resource",
        "external_id",
        "field",
        "reason_code",
        "occurrence_count",
        "first_seen",
        "last_seen",
    )
    list_filter = ("source_name", "resource", "reason_code")
    search_fields = ("external_id", "reason_code", "fingerprint")
    readonly_fields = (
        "source_name",
        "resource",
        "external_id",
        "payload",
        "field",
        "reason_code",
        "reason",
        "sync_run",
        "first_seen",
        "last_seen",
        "occurrence_count",
        "fingerprint",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
