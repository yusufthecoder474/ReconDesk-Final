"""Rejected-record quarantine: fingerprinting and durable persistence.

A rejected source record is identified by a deterministic fingerprint
(SHA-256 over source + resource + external id + canonical payload +
rejection field + reason code), so re-ingesting the same bad record
updates one quarantine row instead of creating duplicates. The
fingerprint is a unique database constraint, so the deduplication is
enforced by the database, not by application memory.

No secrets are ever stored here: :func:`sanitize_payload` drops keys
that look like credentials or tokens before the payload is saved.
"""

import hashlib
import json

from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from .errors import MappingError
from .models import RejectedRecord

# Rejection reason taxonomy. ``MappingError.code`` is always one of
# these (or "mapping_error" when a caller does not supply a code).
REASON_CODES = {
    "missing_field": "A required field is missing or empty.",
    "invalid_date": "A date field is not a valid ISO date.",
    "invalid_datetime": "A datetime field is not a valid ISO datetime.",
    "invalid_amount": "An amount is not a positive number with at most two decimals.",
    "invalid_email": "A customer email is not a valid email address.",
    "missing_customer": "Neither a customer name nor an email was supplied.",
    "invalid_record": "The record is not a JSON object.",
    "mapping_error": "A mapping failure with no more specific code.",
}

# Payload keys dropped before storage. Matched case-insensitively as
# substrings, so "api_token" and "refreshToken" are both caught. The
# bare word "auth" is deliberately NOT in this list: it would also
# drop legitimate fields such as "author".
_SENSITIVE_SUBSTRINGS = (
    "token",
    "password",
    "passwd",
    "secret",
    "api_key",
    "apikey",
    "authorization",
    "credential",
)


def sanitize_payload(payload):
    """Return a JSON-safe copy of ``payload`` with secrets removed.

    Non-dict payloads are wrapped as ``{"value": str(payload)}`` so
    the quarantine always stores a JSON object. Keys whose lowercased
    name contains a sensitive substring are dropped.
    """
    if not isinstance(payload, dict):
        return {"value": str(payload)}
    return {
        key: value
        for key, value in payload.items()
        if not any(
            sensitive in str(key).lower()
            for sensitive in _SENSITIVE_SUBSTRINGS
        )
    }


def canonical_payload_json(payload):
    """Deterministic JSON for a payload: sorted keys, compact separators."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        cls=DjangoJSONEncoder,
    )


def compute_fingerprint(source_name, resource, external_id, payload, field, reason_code):
    """Deterministic deduplication key for one rejection.

    Built from the source identity, the resource, the external id
    ("" when the record has none — the canonical payload then carries
    the identity), the canonical payload, the rejection field and the
    reason code. The same bad record re-ingested therefore produces
    the same fingerprint; a different payload or a different reason
    produces a different one.
    """
    canonical = json.dumps(
        {
            "source": source_name,
            "resource": resource,
            "external_id": external_id or "",
            "payload": canonical_payload_json(sanitize_payload(payload)),
            "field": field,
            "reason_code": reason_code,
        },
        sort_keys=True,
        separators=(",", ":"),
        cls=DjangoJSONEncoder,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def quarantine_rejection(source_name, resource, raw, error, run):
    """Persist one mapping failure to the quarantine (atomic upsert).

    ``error`` is the :class:`MappingError` raised by mapping; ``raw``
    is the original rejected record; ``run`` is the current
    ``ConnectorSyncRun`` (or None when called outside a run).

    Returns ``(record, created)``. On a repeat of the same rejection
    the existing row is updated: ``last_seen`` is refreshed,
    ``occurrence_count`` is incremented atomically (``F()``), and
    ``sync_run`` moves to the latest run. The original ``first_seen``,
    ``payload`` and rejection reason are preserved. The unique
    fingerprint constraint plus the ``IntegrityError`` retry below
    make this safe if two writers race on the same fingerprint.

    Raises the underlying database error if the row cannot be
    written; callers must treat that as "not durably persisted".
    """
    if not isinstance(error, MappingError):
        raise TypeError("quarantine_rejection expects a MappingError")
    external_id = error.record_id or ""
    if not external_id and isinstance(raw, dict):
        external_id = str(raw.get("id") or "")
    fingerprint = compute_fingerprint(
        source_name,
        resource,
        external_id,
        raw,
        error.field,
        error.code,
    )
    now = timezone.now()
    payload = sanitize_payload(raw)
    # Fast path: the rejection was seen before. The F() increment and
    # the timestamp update happen in one UPDATE, so concurrent
    # increments cannot lose a count.
    updated = RejectedRecord.objects.filter(fingerprint=fingerprint).update(
        last_seen=now,
        occurrence_count=F("occurrence_count") + 1,
        sync_run=run,
    )
    if updated:
        return RejectedRecord.objects.get(fingerprint=fingerprint), False
    try:
        with transaction.atomic():
            record = RejectedRecord.objects.create(
                fingerprint=fingerprint,
                source_name=source_name,
                resource=resource,
                external_id=external_id,
                payload=payload,
                field=error.field,
                reason_code=error.code,
                reason=error.reason,
                sync_run=run,
                first_seen=now,
                last_seen=now,
                occurrence_count=1,
            )
        return record, True
    except IntegrityError:
        # Another writer created the row between our UPDATE and our
        # CREATE (same fingerprint). Increment that row instead.
        RejectedRecord.objects.filter(fingerprint=fingerprint).update(
            last_seen=now,
            occurrence_count=F("occurrence_count") + 1,
            sync_run=run,
        )
        return RejectedRecord.objects.get(fingerprint=fingerprint), False
