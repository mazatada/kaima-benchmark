"""Authorize and verify SoR artifacts, then record a disposable projection generation."""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import tempfile
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .ingest import AccessDenied, IDENTIFIER, IngestError, InvalidInput, StorageError
from .storage import ArtifactStore


class ProjectionConflict(IngestError):
    pass


class ProjectionFailed(IngestError):
    def __init__(self, projection_id):
        self.projection_id = projection_id
        super().__init__(f"Projection {projection_id} is incomplete; inspect projection metadata")


@dataclass(frozen=True)
class ProjectionReceipt:
    projection_id: UUID
    scope_id: str
    generation: int
    status: str
    recipe_digest: str


class ProjectionApplication:
    def __init__(self, *, dsn, data_root, adapter):
        self._dsn = dsn
        self._store = ArtifactStore(data_root)
        self._adapter = adapter

    def project(self, *, principal, scope, artifact_ids, generation):
        for value in (principal, scope):
            if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
                raise InvalidInput("Invalid principal or scope")
        if type(generation) is not int or not 1 <= generation <= 2**63 - 1:
            raise InvalidInput("Generation must be a positive bigint")
        try:
            ids = sorted({UUID(str(value)) for value in artifact_ids})
        except (ValueError, TypeError, AttributeError):
            raise InvalidInput("Expected Kaima artifact UUIDs") from None
        if not ids or len(ids) > 32:
            raise InvalidInput("Specify 1..32 artifacts for one generation")

        try:
            # Hold authorization and source metadata locks through provider work.
            # A separate metadata connection commits progress for retry after a crash.
            with psycopg.connect(self._dsn, row_factory=dict_row, connect_timeout=5) as guard:
                grant = guard.execute(
                    "SELECT 1 FROM permissions WHERE principal_id=%s AND scope_id=%s "
                    "AND action='artifact.project' FOR SHARE", (principal, scope),
                ).fetchone()
                if grant is None:
                    raise AccessDenied("artifact.project is not granted for this principal and scope")
                locked = guard.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS locked",
                    (f"kaima:openviking:{scope}:{generation}",),
                ).fetchone()["locked"]
                if not locked:
                    raise ProjectionConflict("This scope and generation is already being projected")
                sources = guard.execute(
                    "SELECT artifact_id, digest, byte_length, media_type, lifecycle_state "
                    "FROM artifacts WHERE scope_id=%s AND artifact_id=ANY(%s) "
                    "ORDER BY artifact_id FOR SHARE", (scope, ids),
                ).fetchall()
                if len(sources) != len(ids) or any(
                    source["lifecycle_state"] != "registered" or source["media_type"] not in
                    {"text/plain", "application/json"} for source in sources
                ):
                    raise InvalidInput("Sources must be registered text/JSON artifacts in this scope")

                with tempfile.TemporaryDirectory(prefix="kaima-projection-") as temporary:
                    # Validate every source before any provider access. Never use fixture paths.
                    for source in sources:
                        try:
                            body = self._store.read_verified(scope, source["digest"], source["byte_length"])
                            body.decode("utf-8")
                        except (OSError, ValueError):
                            raise StorageError("Projection source failed CAS/UTF-8 verification") from None
                        path = Path(temporary) / f"{source['artifact_id']}.txt"
                        with path.open("xb") as stream:
                            os.fchmod(stream.fileno(), 0o600)
                            stream.write(body)
                        source["path"] = path
                    receipt = self._project_verified(scope, generation, sources)
            return receipt
        except psycopg.Error:
            raise StorageError("Projection database operation failed; no completion receipt") from None
        except OSError:
            raise StorageError("Projection temporary storage failed") from None

    def _project_verified(self, scope, generation, sources):
        with psycopg.connect(self._dsn, row_factory=dict_row, autocommit=True, connect_timeout=5) as db:
            projection = db.execute(
                "SELECT * FROM projections WHERE scope_id=%s AND provider='openviking' AND generation=%s",
                (scope, generation),
            ).fetchone()
            observed_version = self._adapter.server_version()
            provider_version = projection["provider_version"] if projection else observed_version
            if (projection and provider_version != "unknown" and observed_version != "unknown"
                    and provider_version != observed_version):
                raise ProjectionConflict("Provider version changed; use a new generation")
            recipe = self._adapter.recipe(provider_version)
            encoded = json.dumps(recipe, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            recipe_digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            if projection:
                existing = db.execute(
                    "SELECT artifact_id, source_digest FROM projection_sources WHERE projection_id=%s",
                    (projection["projection_id"],),
                ).fetchall()
                if (projection["recipe_digest"] != recipe_digest or
                        {(row["artifact_id"], row["source_digest"]) for row in existing} !=
                        {(row["artifact_id"], row["digest"]) for row in sources}):
                    raise ProjectionConflict("Generation is bound to a different recipe or source set")
                projection_id = projection["projection_id"]
            else:
                projection_id = uuid4()
                with db.transaction():
                    db.execute(
                        "INSERT INTO projections (projection_id, scope_id, provider, provider_version, "
                        "sdk_version, generation, recipe, recipe_digest, status) "
                        "VALUES (%s, %s, 'openviking', %s, %s, %s, %s, %s, 'submitted')",
                        (projection_id, scope, provider_version, self._adapter.sdk_version,
                         generation, Jsonb(recipe), recipe_digest),
                    )
                    for source in sources:
                        uri = f"viking://resources/kaima/{scope}/g{generation}/{source['artifact_id']}"
                        db.execute(
                            "INSERT INTO projection_sources (projection_id, scope_id, artifact_id, "
                            "source_digest, provider_uri, status) VALUES (%s,%s,%s,%s,%s,'submitted')",
                            (projection_id, scope, source["artifact_id"], source["digest"], uri),
                        )

            active_artifact = None
            try:
                db.execute("UPDATE projections SET status='processing' WHERE projection_id=%s", (projection_id,))
                for source in sources:
                    active_artifact = source["artifact_id"]
                    mapping = db.execute(
                        "SELECT * FROM projection_sources WHERE projection_id=%s AND artifact_id=%s",
                        (projection_id, active_artifact),
                    ).fetchone()
                    uri, task_id = mapping["provider_uri"], mapping["provider_task_id"]
                    if mapping["status"] == "completed":
                        self._adapter.confirm(uri)
                        continue
                    if task_id and self._adapter.task(task_id).get("status") in {"failed", "cancelled"}:
                        task_id = None
                    if task_id is None:
                        task_id = self._adapter.submit(source["path"], uri)
                        db.execute(
                            "UPDATE projection_sources SET provider_task_id=%s, status='submitted' "
                            "WHERE projection_id=%s AND artifact_id=%s",
                            (task_id, projection_id, active_artifact),
                        )

                    def on_status(status):
                        db.execute(
                            "UPDATE projection_sources SET status=%s WHERE projection_id=%s AND artifact_id=%s",
                            (status, projection_id, active_artifact),
                        )

                    self._adapter.wait(task_id, uri, on_status)
                    on_status("completed")
                db.execute("UPDATE projections SET status='completed' WHERE projection_id=%s", (projection_id,))
            except psycopg.Error:
                raise
            except Exception:
                # Do not retain provider error strings: they can contain source or config.
                with db.transaction():
                    db.execute("UPDATE projections SET status='failed' WHERE projection_id=%s", (projection_id,))
                    if active_artifact is not None:
                        db.execute(
                            "UPDATE projection_sources SET status='failed' WHERE projection_id=%s AND artifact_id=%s",
                            (projection_id, active_artifact),
                        )
                raise ProjectionFailed(projection_id) from None
            return ProjectionReceipt(projection_id, scope, generation, "completed", recipe_digest)
