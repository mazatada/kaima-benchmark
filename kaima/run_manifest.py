"""Persist observed run evidence. No runtime, retrieval, grading or success decisions."""

from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import json
import re
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .codex_adapter import CodexRunResult, CodexRuntimeIdentity
from .context_models import ContextBundle, ContextCandidate
from .evaluation import ValidationResult
from .ingest import AccessDenied, IDENTIFIER, SECRET, IngestError, InvalidInput, SecretRejected, StorageError
from .storage import ArtifactStore, MAX_BYTES, read_source
from .workspace_artifacts import CollectedArtifact, WorkspaceChange, WorkspaceCollectionResult, WorkspaceEntry


class RunIntegrityError(IngestError):
    pass


class RunIdempotencyConflict(IngestError):
    pass


@dataclass(frozen=True)
class RunReceipt:
    run_id: UUID
    attempt_id: UUID
    manifest_artifact_id: UUID
    event_id: UUID
    scope_id: str
    sequence: int
    manifest_digest: str
    manifest_byte_length: int
    recorded_at: datetime


GAPS = (
    "submitted stdin bytes are not model-confirmed final input",
    "observed model may be unavailable",
    "internal model reasoning is not observable",
    "OpenViking score is provider-local",
    ".git internals are outside workspace evidence",
    "trusted validator is not a general OS/network sandbox",
    "raw runtime diagnostics are not persisted",
    "raw validator diagnostics are not persisted",
    "exact BEFORE workspace file bytes are not persisted by Task 7",
)


def _require(condition, reason):
    if not condition:
        raise RunIntegrityError(reason)


def _digest(body):
    return hashlib.sha256(body).hexdigest()


def _uuid(value):
    return UUID(str(value))


def _json_default(value):
    if isinstance(value, UUID):
        return str(value)
    raise TypeError("Unsupported evidence value")


def _canonical(value):
    return json.dumps(value, default=_json_default, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _valid_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _path(value):
    _require(isinstance(value, str) and bool(value) and not value.startswith("/")
             and "\\" not in value and "\0" not in value
             and not any(part in {"", ".", ".."} for part in value.split("/"))
             and value != ".git" and not value.startswith(".git/"), "Invalid evidence path")
    value.encode("utf-8")
    return value


def _mode(value):
    return type(value) is int and 0 <= value <= 0o7777


def _nonnegative(value):
    return type(value) is int and value >= 0


def _entry(entry, path):
    if entry is None:
        return None
    _require(isinstance(entry, WorkspaceEntry) and entry.relative_path == path, "Workspace entry mismatch")
    _require(entry.kind in {"file", "directory", "symlink"}, "Invalid workspace entry kind")
    if entry.kind == "file":
        _require(_valid_digest(entry.sha256) and _nonnegative(entry.byte_length) and _mode(entry.mode)
                 and entry.link_target is None, "Invalid file metadata")
    elif entry.kind == "directory":
        _require(_mode(entry.mode) and entry.sha256 is None and entry.byte_length is None
                 and entry.link_target is None, "Invalid directory metadata")
    else:
        _require(isinstance(entry.link_target, str) and entry.sha256 is None
                 and entry.byte_length is None and entry.mode is None, "Invalid symlink metadata")
    return asdict(entry)


def _projection(conn, scope, bundle):
    _require(bundle.scope_id == scope and type(bundle.generation) is int and bundle.generation > 0,
             "Context scope or generation mismatch")
    projection = conn.execute(
        "SELECT projection_id,scope_id,provider,provider_version,sdk_version,generation,recipe,recipe_digest,status "
        "FROM projections WHERE projection_id=%s AND scope_id=%s FOR SHARE", (_uuid(bundle.projection_id), scope),
    ).fetchone()
    _require(projection is not None and projection["scope_id"] == scope
             and projection["generation"] == bundle.generation and projection["status"] == "completed",
             "Projection is missing, mismatched or incomplete")
    recipe = json.dumps(projection["recipe"], sort_keys=True, separators=(",", ":"),
                        ensure_ascii=True, allow_nan=False).encode("utf-8")
    _require(_digest(recipe) == projection["recipe_digest"], "Projection recipe digest mismatch")
    sources = conn.execute(
        "SELECT ps.artifact_id,ps.scope_id,ps.source_digest,ps.provider_uri,ps.status,a.digest,a.source_ref "
        "FROM projection_sources ps JOIN artifacts a ON a.artifact_id=ps.artifact_id "
        "WHERE ps.projection_id=%s ORDER BY ps.artifact_id FOR SHARE OF ps,a", (projection["projection_id"],),
    ).fetchall()
    _require(bool(sources) and all(s["scope_id"] == scope and s["status"] == "completed"
                                  and s["source_digest"] == s["digest"] for s in sources), "Projection sources mismatch")
    by_id = {s["artifact_id"]: s for s in sources}
    manifest = by_id.get(_uuid(bundle.manifest_artifact_id))
    _require(manifest is not None and manifest["digest"] == bundle.manifest_digest, "Relationship manifest mismatch")
    for candidate in (*bundle.selected, *bundle.rejected):
        _require(isinstance(candidate, ContextCandidate), "Invalid context candidate")
        if candidate.artifact_id is not None:
            source = by_id.get(_uuid(candidate.artifact_id))
            _require(source is not None and (candidate.digest, candidate.source_ref, candidate.provider_uri)
                     == (source["digest"], source["source_ref"], source["provider_uri"]), "Candidate source mismatch")
        else:
            _require(candidate.digest is None and candidate.source_ref is None and candidate.provider_uri is None,
                     "Unmapped candidate has source identity")
        for relation in candidate.relations:
            _require(_uuid(relation.current) in by_id and _uuid(relation.previous) in by_id, "Relation source mismatch")
    projection["sources"] = [{key: s[key] for key in ("artifact_id", "source_digest", "provider_uri", "status")}
                              for s in sources]
    return projection


def _runtime(runtime, task, full):
    _require(runtime.state in {"completed", "runtime_failed", "timeout", "cancelled", "protocol_error", "launch_error"},
             "Invalid runtime state")
    _require(runtime.task_sha256 == _digest(task), "Task digest mismatch")
    n = runtime.submitted_context_byte_length
    _require(_nonnegative(n) and n <= len(full), "Submitted context length mismatch")
    submitted = full[:n]
    _require(_digest(submitted) == runtime.submitted_context_sha256, "Submitted context digest mismatch")
    _require(type(runtime.stdin_write_completed) is bool
             and (not runtime.stdin_write_completed or n == len(full)), "Completed stdin is partial")
    _require(_nonnegative(runtime.duration_ms) and (runtime.exit_code is None or type(runtime.exit_code) is int),
             "Invalid runtime result metadata")
    identity = runtime.runtime_identity
    if identity is not None:
        _require(isinstance(identity, CodexRuntimeIdentity) and _valid_digest(identity.executable_sha256),
                 "Invalid runtime identity")
    if runtime.state == "completed":
        _require(identity is not None and runtime.terminal_event == "turn.completed" and runtime.exit_code == 0
                 and runtime.stdin_write_completed, "Completed runtime contract mismatch")
    _require(isinstance(runtime.stdout_jsonl, bytes) and isinstance(runtime.stderr_text, str)
             and (runtime.final_agent_message is None or isinstance(runtime.final_agent_message, str)),
             "Invalid runtime diagnostics type")
    value = {key: getattr(runtime, key) for key in (
        "state", "exit_code", "task_sha256", "requested_model", "observed_model", "thread_id", "terminal_event",
        "duration_ms", "failure_reason", "submitted_context_sha256", "submitted_context_byte_length",
    )}
    value.update(surface="codex exec", interface_contract="public-cli-jsonl-v1",
                 runtime_identity=asdict(identity) if identity else None,
                 diagnostics={"stdout_jsonl_present": bool(runtime.stdout_jsonl), "stdout_jsonl_byte_length": len(runtime.stdout_jsonl),
                              "stderr_present": bool(runtime.stderr_text), "stderr_byte_length": len(runtime.stderr_text.encode("utf-8")),
                              "final_message_present": runtime.final_agent_message is not None, "raw_diagnostics_persisted": False})
    return value, submitted


def _workspace(workspace, add):
    if workspace is None:
        return {"state": "not_available"}, {}
    _require(workspace.state in {"collected", "policy_violation"}
             and _valid_digest(workspace.before_snapshot_digest) and _valid_digest(workspace.after_snapshot_digest),
             "Invalid workspace state or digest")
    changes, by_path = [], {}
    for change in sorted(workspace.changes, key=lambda c: c.relative_path):
        _require(isinstance(change, WorkspaceChange), "Invalid workspace change")
        path = _path(change.relative_path)
        _require(path not in by_path and type(change.allowed) is bool, "Duplicate or invalid workspace change")
        before, after = _entry(change.before, path), _entry(change.after, path)
        _require(before is not None or after is not None, "Empty workspace change")
        expected = ("added" if before is None else "deleted" if after is None
                    else "type_changed" if before["kind"] != after["kind"] else "modified")
        _require(change.change_type == expected, "Workspace change type mismatch")
        changes.append(dict(relative_path=path, change_type=change.change_type, allowed=change.allowed, before=before, after=after))
        by_path[path] = change
    violations = sorted(_path(p) for p in workspace.violation_paths)
    _require(len(set(violations)) == len(violations) and set(violations).issubset(by_path)
             and bool(violations) == (workspace.state == "policy_violation"), "Workspace violations mismatch")
    outputs, refs = {}, []
    for item in sorted(workspace.collected_artifacts, key=lambda a: a.relative_path):
        _require(isinstance(item, CollectedArtifact), "Invalid collected artifact")
        path = _path(item.relative_path)
        _require(path not in outputs and isinstance(item.content, bytes) and _nonnegative(item.byte_length)
                 and item.byte_length == len(item.content) and item.sha256 == _digest(item.content) and _mode(item.mode),
                 "Output artifact integrity mismatch")
        change = by_path.get(path)
        _require(change is not None and change.allowed and change.after is not None and change.after.kind == "file"
                 and (change.after.sha256, change.after.byte_length, change.after.mode) == (item.sha256, item.byte_length, item.mode),
                 "Output does not match after evidence")
        outputs[path] = item
        refs.append(dict(relative_path=path, sha256=item.sha256, byte_length=item.byte_length, mode=item.mode,
                         artifact=add(item.content, "application/octet-stream")))
    return dict(state=workspace.state, before_snapshot_digest=workspace.before_snapshot_digest,
                after_snapshot_digest=workspace.after_snapshot_digest, changes=changes, violation_paths=violations,
                outputs=refs), outputs


def _validation(validation, workspace, outputs, trusted, add):
    if validation is None:
        _require(not trusted, "Evaluator files without validation")
        return {"state": "not_available"}
    _require(validation.state in {"passed", "failed", "infra_error", "timeout"}
             and validation.input_collection_state == workspace.state, "Validation state mismatch")
    _require(_nonnegative(validation.duration_ms) and (validation.exit_code is None or type(validation.exit_code) is int),
             "Invalid validator metadata")
    _require(validation.state != "passed" or validation.exit_code == 0, "Passed validator exit mismatch")
    candidates, seen = [], set()
    for item in sorted(validation.candidate_evidence, key=lambda e: e.relative_path):
        path = _path(item.relative_path)
        output = outputs.get(path)
        _require(path not in seen and output is not None and _nonnegative(item.byte_length) and _mode(item.mode)
                 and (item.sha256, item.byte_length, item.mode)
                 == (output.sha256, output.byte_length, output.mode), "Validator candidate mismatch")
        seen.add(path)
        candidates.append(asdict(item))
    names = [e.relative_path for e in validation.evaluator_evidence]
    _require(len(set(names)) == len(names) and set(names) == set(trusted), "Trusted evaluator set mismatch")
    evaluators = []
    for item in sorted(validation.evaluator_evidence, key=lambda e: e.relative_path):
        name = _path(item.relative_path)
        try:
            body = read_source(trusted[name])
        except (OSError, ValueError, TypeError):
            raise RunIntegrityError("Evaluator source cannot be safely read") from None
        _require(_nonnegative(item.byte_length) and len(body) == item.byte_length and _digest(body) == item.sha256,
                 "Evaluator digest or length mismatch")
        media = "application/json" if name.endswith(".json") else "text/plain" if name.endswith(".py") else "application/octet-stream"
        evaluators.append(dict(relative_path=name, sha256=item.sha256, byte_length=item.byte_length, artifact=add(body, media)))
    _require(isinstance(validation.stdout, bytes) and isinstance(validation.stderr, bytes), "Invalid validator diagnostics type")
    return dict(validator_id=validation.validator_id, state=validation.state, exit_code=validation.exit_code,
                duration_ms=validation.duration_ms, failure_reason=validation.failure_reason,
                input_collection_state=validation.input_collection_state, candidate_evidence=candidates, evaluator_evidence=evaluators,
                diagnostics=dict(stdout_present=bool(validation.stdout), stdout_byte_length=len(validation.stdout),
                                 stderr_present=bool(validation.stderr), stderr_byte_length=len(validation.stderr), raw_diagnostics_persisted=False))


def _facts(run_id, attempt_id, scope, task, bundle, runtime, workspace, validation, trusted, projection):
    pending = []

    def add(body, media):
        _require(isinstance(body, bytes) and len(body) <= MAX_BYTES, "Evidence artifact exceeds 8 MiB")
        ref = dict(digest=_digest(body), byte_length=len(body), media_type=media)
        pending.append((ref, body))
        return ref

    full = bundle.rendered_text.encode("utf-8")
    _require(_digest(full) == bundle.bundle_digest and _nonnegative(bundle.budget_used) and bundle.budget_used == len(full)
             and _nonnegative(bundle.budget_limit) and len(full) <= bundle.budget_limit and bundle.budget_kind == "utf8_bytes",
             "Context digest or budget mismatch")
    runtime_meta, submitted = _runtime(runtime, task.encode("utf-8"), full)
    value = dict(manifest_version=1, run_id=run_id, attempt_id=attempt_id, scope_id=scope,
                 task=add(task.encode("utf-8"), "text/plain"),
                 retrieval=dict(query=add(bundle.query.encode("utf-8"), "text/plain"),
                                selected=[asdict(c) for c in bundle.selected], rejected=[asdict(c) for c in bundle.rejected],
                                score_semantics="provider-local ranking signal"), projection=projection,
                 context=dict(relationship_manifest_artifact_id=bundle.manifest_artifact_id,
                              relationship_manifest_digest=bundle.manifest_digest, bundle_digest=bundle.bundle_digest,
                              budget_kind=bundle.budget_kind, budget_limit=bundle.budget_limit, budget_used=bundle.budget_used,
                              full_context=add(full, "text/plain"), submitted_context=add(submitted, "text/plain"),
                              stdin_write_completed=runtime.stdin_write_completed, full_context_submitted=len(submitted) == len(full)),
                 runtime=runtime_meta, observability_gaps=GAPS,
                 recording_policy=dict(classification="internal", runtime_raw_diagnostics_persisted=False,
                                       validator_raw_diagnostics_persisted=False))
    value["workspace"], outputs = _workspace(workspace, add)
    value["validation"] = _validation(validation, workspace, outputs, trusted, add)
    return value, pending


def _scan(body):
    _require(len(body) <= MAX_BYTES, "Evidence artifact exceeds 8 MiB")
    if SECRET.search(body):
        raise SecretRejected("Recognized secret pattern; run was not recorded")


class RunRecorder:
    def __init__(self, *, dsn, data_root):
        self._dsn, self._store = dsn, ArtifactStore(data_root)

    def record(self, *, principal, scope, run_id, attempt_id, task, context_bundle, runtime_result,
               workspace_result=None, validation_result=None, trusted_evaluator_files=None):
        if any(not isinstance(v, str) or not IDENTIFIER.fullmatch(v) for v in (principal, scope)):
            raise InvalidInput("Invalid principal or scope")
        try:
            run_id, attempt_id = _uuid(run_id), _uuid(attempt_id)
        except (ValueError, TypeError, AttributeError):
            raise InvalidInput("Expected run and attempt UUIDs") from None
        if (not isinstance(task, str) or not isinstance(context_bundle, ContextBundle)
                or not isinstance(runtime_result, CodexRunResult)
                or (workspace_result is not None and not isinstance(workspace_result, WorkspaceCollectionResult))
                or (validation_result is not None and (not isinstance(validation_result, ValidationResult) or workspace_result is None))
                or (trusted_evaluator_files is not None and not isinstance(trusted_evaluator_files, dict))):
            raise InvalidInput("Expected observed Task 5-8 results and explicit evaluator mapping")
        try:
            with psycopg.connect(self._dsn, row_factory=dict_row, connect_timeout=5) as conn:
                grant = conn.execute("SELECT 1 FROM permissions WHERE principal_id=%s AND scope_id=%s "
                                     "AND action='run.record' FOR SHARE", (principal, scope)).fetchone()
                if grant is None:
                    raise AccessDenied("run.record is not granted for this principal and scope")
                head = conn.execute("SELECT head_sequence FROM scopes WHERE scope_id=%s FOR UPDATE", (scope,)).fetchone()
                projection = _projection(conn, scope, context_bundle)
                facts, pending = _facts(run_id, attempt_id, scope, task, context_bundle, runtime_result,
                                        workspace_result, validation_result, trusted_evaluator_files or {}, projection)
                # Validate every durable candidate, including metadata, before idempotency or any CAS access.
                request = _canonical(facts)
                for _, body in pending:
                    _scan(body)
                _scan(request)
                request_digest = _digest(request)  # No generated Artifact/Event UUIDs are present yet.
                previous = conn.execute("SELECT request_digest,artifact_id FROM idempotency_receipts "
                    "WHERE principal_id=%s AND scope_id=%s AND operation='run.record' AND idempotency_key=%s",
                    (principal, scope, str(attempt_id))).fetchone()
                if previous is not None:
                    if previous["request_digest"] != request_digest:
                        raise RunIdempotencyConflict("Attempt ID is already bound to different evidence")
                    receipt = self._receipt(conn, scope, previous["artifact_id"])
                    _require((receipt.run_id, receipt.attempt_id) == (run_id, attempt_id), "Recorded run identity mismatch")
                    try:
                        self._store.verify(scope, receipt.manifest_digest, receipt.manifest_byte_length)
                        for ref, _ in pending:
                            self._store.verify(scope, ref["digest"], ref["byte_length"])
                    except (OSError, ValueError):
                        raise StorageError("Recorded run evidence failed CAS verification") from None
                else:
                    for ref, _ in pending:
                        ref["artifact_id"] = str(uuid4())
                    body = _canonical(facts)
                    _scan(body)  # Final Manifest, including allocated references; still before ALL CAS writes.
                    manifest_ref = dict(artifact_id=str(uuid4()), digest=_digest(body), byte_length=len(body), media_type="application/json")
                    all_artifacts = pending + [(manifest_ref, body)]
                    locators = []
                    for ref, content in all_artifacts:
                        try:
                            locators.append(self._store.put(scope, content, ref["digest"]))
                        except (OSError, ValueError):
                            raise StorageError("Run evidence CAS publication failed") from None
                    sequence = head["head_sequence"]
                    for (ref, _), locator in zip(all_artifacts, locators):
                        sequence += 1
                        event_id = uuid4()
                        final = ref is manifest_ref
                        payload = (dict(run_id=str(run_id), attempt_id=str(attempt_id), manifest_artifact_id=ref["artifact_id"],
                                        manifest_digest=ref["digest"], manifest_byte_length=ref["byte_length"]) if final else
                                   {key: ref[key] for key in ("artifact_id", "digest", "byte_length")})
                        conn.execute("INSERT INTO events (event_id,scope_id,sequence,envelope_version,type,schema_version,actor_id,payload) "
                                     "VALUES (%s,%s,%s,1,%s,1,%s,%s)",
                                     (event_id, scope, sequence, "run.recorded" if final else "artifact.registered", principal, Jsonb(payload)))
                        conn.execute("INSERT INTO artifacts (artifact_id,scope_id,digest,byte_length,media_type,classification,storage_locator,created_by_event,source_ref) "
                                     "VALUES (%s,%s,%s,%s,%s,'internal',%s,%s,NULL)",
                                     (ref["artifact_id"], scope, ref["digest"], ref["byte_length"], ref["media_type"], locator, event_id))
                    conn.execute("INSERT INTO idempotency_receipts (principal_id,scope_id,operation,idempotency_key,request_digest,artifact_id,event_id) "
                                 "VALUES (%s,%s,'run.record',%s,%s,%s,%s)",
                                 (principal, scope, str(attempt_id), request_digest, manifest_ref["artifact_id"], event_id))
                    conn.execute("UPDATE scopes SET head_sequence=%s WHERE scope_id=%s", (sequence, scope))
                    receipt = self._receipt(conn, scope, manifest_ref["artifact_id"])
            return receipt  # The connection context has committed successfully.
        except psycopg.Error:
            raise StorageError("Run database operation failed; no successful receipt") from None
        except (ValueError, TypeError, AttributeError, KeyError, OverflowError, RecursionError):
            raise RunIntegrityError("Invalid or noncanonical run evidence") from None

    @staticmethod
    def _receipt(conn, scope, artifact_id):
        row = conn.execute("SELECT a.artifact_id,a.digest,a.byte_length,e.event_id,e.scope_id,e.sequence,e.recorded_at,e.payload,e.type "
                           "FROM artifacts a JOIN events e ON e.event_id=a.created_by_event AND e.scope_id=a.scope_id "
                           "WHERE a.artifact_id=%s AND a.scope_id=%s", (artifact_id, scope)).fetchone()
        _require(row is not None and row["type"] == "run.recorded", "Recorded Manifest event missing")
        payload = row["payload"]
        _require((payload["manifest_artifact_id"], payload["manifest_digest"], payload["manifest_byte_length"])
                 == (str(row["artifact_id"]), row["digest"], row["byte_length"]), "Recorded Manifest event mismatch")
        return RunReceipt(_uuid(payload["run_id"]), _uuid(payload["attempt_id"]), row["artifact_id"], row["event_id"],
                          scope, row["sequence"], row["digest"], row["byte_length"], row["recorded_at"])
