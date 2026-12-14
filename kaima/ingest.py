"""Explicit ingest; the caller supplies an already authenticated principal."""

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import re
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .storage import ArtifactStore, read_source
from .source_ref import valid_source_ref


ACTION = "artifact.ingest"
IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]{0,62}")
MEDIA_TYPE = re.compile(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+")
SECRET = re.compile(
    rb"KAIMA_TEST_SECRET\s*[:=]\s*\S+|-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----"
)


class IngestError(Exception):
    """No successful receipt was issued. A failed commit may require a retry."""


class InvalidInput(IngestError):
    pass


class AccessDenied(IngestError):
    pass


class SecretRejected(IngestError):
    pass


class IdempotencyConflict(IngestError):
    pass


class StorageError(IngestError):
    pass


class SourceRefConflict(IngestError):
    pass


@dataclass(frozen=True)
class Receipt:
    artifact_id: UUID
    event_id: UUID
    scope_id: str
    sequence: int
    digest: str
    byte_length: int
    recorded_at: datetime


class Ingestor:
    def __init__(self, *, dsn: str, data_root):
        self._dsn = dsn
        self._store = ArtifactStore(data_root)

    def ingest(
        self, *, principal: str, scope: str, source_path,
        media_type: str, classification: str, idempotency_key: str,
        source_ref: str | None = None,
    ) -> Receipt:
        for value in (principal, scope):
            if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
                raise InvalidInput("Invalid principal or scope identifier")
        if source_ref is not None and not valid_source_ref(source_ref):
            raise InvalidInput("source_ref must be a logical ASCII filename of 1..255 characters")
        if classification != "internal":
            raise InvalidInput("Task 3 accepts only classification 'internal'")
        if (not isinstance(media_type, str) or len(media_type) > 127
                or not MEDIA_TYPE.fullmatch(media_type)):
            raise InvalidInput("Expected a lowercase type/subtype without parameters")
        if (not isinstance(idempotency_key, str)
                or not 1 <= len(idempotency_key) <= 128
                or any(ord(char) < 33 or ord(char) > 126 for char in idempotency_key)):
            raise InvalidInput("Idempotency key must be 1..128 visible ASCII characters")
        try:
            with psycopg.connect(self._dsn, row_factory=dict_row, connect_timeout=5) as conn:
                # Keep the grant locked until commit, including for idempotent retries.
                grant = conn.execute(
                    "SELECT 1 FROM permissions WHERE principal_id = %s AND scope_id = %s "
                    "AND action = %s FOR SHARE", (principal, scope, ACTION),
                ).fetchone()
                if grant is None:
                    raise AccessDenied("artifact.ingest is not granted for this principal and scope")
                # Do not inspect source state or bytes until the grant is locked.
                try:
                    body = read_source(source_path)
                except (OSError, ValueError, TypeError):
                    raise InvalidInput("Source must be an absolute, non-symlink regular file <= 8 MiB") from None
                if SECRET.search(body):
                    raise SecretRejected("Recognized secret pattern; artifact was not registered")
                digest = hashlib.sha256(body).hexdigest()
                request_digest = hashlib.sha256(json.dumps(
                    [digest, len(body), media_type, classification], separators=(",", ":"),
                ).encode("utf-8")).hexdigest()

                head = conn.execute(
                    "SELECT head_sequence FROM scopes WHERE scope_id = %s FOR UPDATE", (scope,),
                ).fetchone()
                previous = conn.execute(
                    "SELECT request_digest, artifact_id FROM idempotency_receipts "
                    "WHERE principal_id = %s AND scope_id = %s AND operation = %s "
                    "AND idempotency_key = %s", (principal, scope, ACTION, idempotency_key),
                ).fetchone()
                if previous is not None:
                    if previous["request_digest"] != request_digest:
                        raise IdempotencyConflict("Idempotency key is already bound to different input")
                    existing = conn.execute(
                        "SELECT source_ref FROM artifacts WHERE scope_id = %s AND artifact_id = %s",
                        (scope, previous["artifact_id"]),
                    ).fetchone()
                    if existing["source_ref"] != source_ref:
                        raise IdempotencyConflict("Idempotency key is already bound to a different source_ref")
                    receipt = self._receipt(conn, scope, previous["artifact_id"])
                    self._store.verify(scope, receipt.digest, receipt.byte_length)
                else:
                    if source_ref is not None and conn.execute(
                        "SELECT 1 FROM artifacts WHERE scope_id = %s AND source_ref = %s",
                        (scope, source_ref),
                    ).fetchone():
                        raise SourceRefConflict("source_ref is already registered in this scope")
                    locator = self._store.put(scope, body, digest)
                    artifact_id, event_id = uuid4(), uuid4()
                    sequence = head["head_sequence"] + 1
                    conn.execute(
                        "INSERT INTO events (event_id, scope_id, sequence, envelope_version, "
                        "type, schema_version, actor_id, payload) VALUES (%s, %s, %s, 1, "
                        "'artifact.registered', 1, %s, %s)",
                        (event_id, scope, sequence, principal, Jsonb({
                            "artifact_id": str(artifact_id), "digest": digest,
                            "byte_length": len(body),
                        })),
                    )
                    conn.execute(
                        "INSERT INTO artifacts (artifact_id, scope_id, digest, byte_length, "
                        "media_type, classification, storage_locator, created_by_event, source_ref) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (artifact_id, scope, digest, len(body), media_type,
                         classification, locator, event_id, source_ref),
                    )
                    conn.execute(
                        "INSERT INTO idempotency_receipts (principal_id, scope_id, operation, "
                        "idempotency_key, request_digest, artifact_id, event_id) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                        (principal, scope, ACTION, idempotency_key,
                         request_digest, artifact_id, event_id),
                    )
                    conn.execute(
                        "UPDATE scopes SET head_sequence = %s WHERE scope_id = %s", (sequence, scope),
                    )
                    receipt = self._receipt(conn, scope, artifact_id)
            # The connection context has committed successfully before this return.
            return receipt
        except psycopg.errors.UniqueViolation as error:
            if error.diag.constraint_name == "artifacts_scope_source_ref_unique":
                raise SourceRefConflict("source_ref is already registered in this scope") from None
            raise StorageError("Database operation failed; retry with the same request and key") from None
        except psycopg.Error:
            raise StorageError("Database operation failed; retry with the same request and key") from None
        except (OSError, ValueError):
            raise StorageError("Artifact storage or integrity check failed") from None

    @staticmethod
    def _receipt(conn, scope, artifact_id):
        row = conn.execute(
            "SELECT a.artifact_id, e.event_id, a.scope_id, e.sequence, a.digest, "
            "a.byte_length, e.recorded_at FROM artifacts a JOIN events e "
            "ON e.scope_id = a.scope_id AND e.event_id = a.created_by_event "
            "WHERE a.scope_id = %s AND a.artifact_id = %s", (scope, artifact_id),
        ).fetchone()
        return Receipt(**row)
