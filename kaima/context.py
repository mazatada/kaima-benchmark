"""Scoped discovery followed by Kaima authority, correction closure and exact bytes."""

from dataclasses import replace
import hashlib
import json
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from .context_models import ContextBundle, ContextCandidate, Supersedes
from .ingest import AccessDenied, IDENTIFIER, InvalidInput, StorageError
from .source_ref import valid_source_ref
from .storage import ArtifactStore


class ContextError(Exception):
    pass


class ContextProjectionError(ContextError):
    pass


class ContextProviderError(ContextError):
    pass


class ProviderScopeViolation(ContextProviderError):
    pass


class ContextIntegrityError(ContextError):
    pass


class ContextRelationshipError(ContextError):
    pass


class ContextBudgetExceeded(ContextError):
    pass


def _inside(uri, root):
    return uri == root or uri.startswith(root + "/")


def _check_uri(uri, target):
    # Canonical paths only: no escaped traversal, URL suffixes or empty segments.
    if (not _inside(uri, target) or any(c in uri for c in "%?#\\")
            or any(ord(c) < 33 or ord(c) == 127 for c in uri)
            or any(part in {"", ".", ".."} for part in uri[len("viking://"):].split("/"))):
        raise ProviderScopeViolation("Provider URI violates the requested scope/generation")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _manifest(text):
    """Return record refs and edges, rejecting unsupported or ambiguous controls."""
    try:
        value = json.loads(text, object_pairs_hook=_unique_object)
        if not isinstance(value, dict) or set(value) != {"records", "relationships"}:
            raise ValueError()
        if not isinstance(value["records"], list) or not isinstance(value["relationships"], list):
            raise ValueError()
        records, files = {}, set()
        for record in value["records"]:
            if not isinstance(record, dict) or set(record) != {"id", "file"}:
                raise ValueError()
            key, ref = record["id"], record["file"]
            if (not isinstance(key, str) or not key or key in records
                    or not valid_source_ref(ref) or ref in files):
                raise ValueError()
            records[key] = ref
            files.add(ref)
        edges = set()
        for edge in value["relationships"]:
            if (not isinstance(edge, dict) or set(edge) != {"type", "from", "to"}
                    or edge["type"] != "supersedes"
                    or edge["from"] not in records or edge["to"] not in records
                    or edge["from"] == edge["to"]):
                raise ValueError()
            edges.add((edge["from"], edge["to"]))
        # Iterative topological validation avoids recursion on untrusted JSON graphs.
        remaining = set(records)
        while remaining:
            roots = remaining - {old for new, old in edges if new in remaining}
            if not roots:
                raise ValueError()
            remaining -= roots
        return records, sorted(edges)
    except (ValueError, TypeError, RecursionError):
        raise ContextRelationshipError("Invalid or unsupported relationship manifest") from None


class ContextApplication:
    def __init__(self, *, dsn, data_root, adapter):
        self._dsn = dsn
        self._store = ArtifactStore(data_root)
        self._adapter = adapter

    def retrieve(self, *, principal, scope, generation, query, manifest_artifact_id,
                 max_context_bytes) -> ContextBundle:
        if any(not isinstance(v, str) or not IDENTIFIER.fullmatch(v) for v in (principal, scope)):
            raise InvalidInput("Invalid principal or scope identifier")
        if type(generation) is not int or not 1 <= generation <= 2**63 - 1:
            raise InvalidInput("Expected a positive generation")
        if not isinstance(query, str) or not query.strip():
            raise InvalidInput("Expected a nonempty query")
        if type(max_context_bytes) is not int or max_context_bytes < 0:
            raise InvalidInput("Expected an explicit nonnegative UTF-8 byte budget")
        try:
            manifest_id = UUID(str(manifest_artifact_id))
            query.encode("utf-8")
        except (ValueError, UnicodeError):
            raise InvalidInput("Invalid manifest ID or UTF-8 query") from None
        target = f"viking://resources/kaima/{scope}/g{generation}"
        try:
            with psycopg.connect(self._dsn, row_factory=dict_row, connect_timeout=5) as conn:
                grant = conn.execute(
                    "SELECT 1 FROM permissions WHERE principal_id=%s AND scope_id=%s "
                    "AND action='context.retrieve' FOR SHARE", (principal, scope),
                ).fetchone()
                if grant is None:
                    raise AccessDenied("context.retrieve is not granted for this principal and scope")
                projection = conn.execute(
                    "SELECT projection_id FROM projections WHERE scope_id=%s AND generation=%s "
                    "AND provider='openviking' AND status='completed' FOR SHARE", (scope, generation),
                ).fetchone()
                if projection is None:
                    raise ContextProjectionError("A completed projection is required")
                try:
                    hits = self._adapter.find_scoped(query=query, target_uri=target)
                except Exception:
                    raise ContextProviderError("Scoped provider retrieval failed") from None
                for hit in hits:
                    _check_uri(hit.uri, target)
                # READ COMMITTED statement after find: current lifecycle, locked through return.
                sources = conn.execute(
                    "SELECT a.*, ps.provider_uri, ps.source_digest, ps.status AS source_status "
                    "FROM projection_sources ps JOIN artifacts a ON a.artifact_id=ps.artifact_id "
                    "WHERE ps.projection_id=%s FOR SHARE OF a, ps",
                    (projection["projection_id"],),
                ).fetchall()
                for source in sources:
                    _check_uri(source["provider_uri"], target)
                    if (source["scope_id"] != scope or source["digest"] != source["source_digest"]
                            or source["source_status"] != "completed"):
                        raise ContextIntegrityError("Projection source metadata mismatch")
                return self._assemble(scope, generation, query, projection["projection_id"],
                                      manifest_id, sources, hits, max_context_bytes)
        except psycopg.Error:
            raise StorageError("Context database operation failed") from None

    def _text(self, source, *, relationship=False):
        error = ContextRelationshipError if relationship else ContextIntegrityError
        if source["lifecycle_state"] != "registered":
            raise error("Context artifact is not registered")
        try:
            return self._store.read_verified(
                source["scope_id"], source["digest"], source["byte_length"],
            ).decode("utf-8")
        except (OSError, ValueError):
            raise error("Context CAS is missing, corrupt or not UTF-8") from None

    def _assemble(self, scope, generation, query, projection_id, manifest_id, sources, hits, limit):
        by_id = {s["artifact_id"]: s for s in sources}
        manifest = by_id.get(manifest_id)
        if manifest is None:
            raise ContextRelationshipError("Manifest is not a source of this scope/generation")
        records, named_edges = _manifest(self._text(manifest, relationship=True))
        by_ref = {s["source_ref"]: s for s in sources if s["source_ref"] is not None}
        resolved = {}
        for key, ref in records.items():
            source = by_ref.get(ref)
            if source is None or source["artifact_id"] == manifest_id:
                raise ContextRelationshipError("Manifest record is not a content source of this generation")
            self._text(source, relationship=True)
            resolved[key] = source["artifact_id"]
        edges = tuple(sorted(
            (Supersedes(resolved[new], resolved[old]) for new, old in named_edges),
            key=lambda e: (str(e.current), str(e.previous)),
        ))
        newer, older = {}, {}
        for edge in edges:
            newer.setdefault(edge.previous, set()).add(edge.current)
            older.setdefault(edge.current, set()).add(edge.previous)

        def current_replacements(artifact_id):
            pending, terminals = [artifact_id], set()
            seen = set()
            while pending:
                item = pending.pop()
                if item in seen:
                    continue
                seen.add(item)
                if item in newer:
                    pending.extend(newer[item])
                else:
                    terminals.add(item)
            return sorted(terminals, key=str)

        def provenance(artifact_id):
            pending, reached = [artifact_id], set()
            while pending:
                item = pending.pop()
                if item not in reached:
                    reached.add(item)
                    pending.extend(older.get(item, ()))
            return tuple(e for e in edges if e.current in reached)

        def candidate(source, hit, closure=False):
            return ContextCandidate(
                source["artifact_id"] if source else None,
                source["source_ref"] if source else None,
                source["digest"] if source else None,
                source["provider_uri"] if source else None,
                None if closure else hit.uri, hit.rank, None if closure else hit.score,
                None if closure else hit.level,
                "supersedes_closure" if closure else "provider_retrieved",
                provenance(source["artifact_id"]) if source else (),
            )

        eligible, rejected = [], []
        for hit in hits:
            matches = [s for s in sources if _inside(hit.uri, s["provider_uri"])]
            if len(matches) != 1:
                rejected.append(replace(candidate(None, hit), rejection_reason="unmapped"))
                continue
            source = matches[0]
            item = candidate(source, hit)
            artifact_id = item.artifact_id
            if artifact_id == manifest_id:
                rejected.append(replace(item, rejection_reason="relationship_control"))
            elif artifact_id in newer:
                rejected.append(replace(item, rejection_reason="superseded"))
                eligible.extend(candidate(by_id[current], hit, closure=True)
                                for current in current_replacements(artifact_id))
            elif source["lifecycle_state"] != "registered":
                rejected.append(replace(item, rejection_reason="withdrawn"))
            else:
                eligible.append(item)

        # Corrections are settled before content dedup. Prefer the actual mandatory
        # correction as representative, even if an ordinary duplicate ranked higher.
        groups = {}
        for item in eligible:
            text = self._text(by_id[item.artifact_id], relationship=item.artifact_id in resolved.values())
            groups.setdefault((item.digest, text), []).append(item)
        unique = []
        for (_, text), items in groups.items():
            mandatory = [c for c in items if c.selection_reason == "supersedes_closure"]
            chosen = min(mandatory or items, key=lambda c: (c.provider_rank, str(c.artifact_id)))
            skipped_chosen = False
            for item in items:
                if item is chosen and not skipped_chosen:
                    skipped_chosen = True
                else:
                    rejected.append(replace(item, rejection_reason="duplicate"))
            block = _render(chosen, text, manifest)
            unique.append((chosen, block, len(block.encode("utf-8")), bool(mandatory)))
        unique.sort(key=lambda row: (row[0].provider_rank, str(row[0].artifact_id)))
        # Reserve mandatory corrections first, then admit ordinary whole blocks by rank.
        reserved = sum(size for _, _, size, mandatory in unique if mandatory)
        if reserved > limit:
            raise ContextBudgetExceeded("Mandatory current corrections exceed the UTF-8 byte budget")
        remaining = limit - reserved
        selected, blocks = [], []
        for item, block, size, mandatory in unique:
            if mandatory or size <= remaining:
                selected.append(item)
                blocks.append(block)
                if not mandatory:
                    remaining -= size
            else:
                rejected.append(replace(item, rejection_reason="budget"))
        rendered = "".join(blocks)
        encoded = rendered.encode("utf-8")
        rejected.sort(key=lambda c: (c.provider_rank, str(c.artifact_id),
                                     c.selection_reason, c.rejection_reason, c.provider_hit_uri or ""))
        return ContextBundle(
            scope, projection_id, generation, query, manifest_id, manifest["digest"],
            tuple(selected), tuple(rejected), "utf8_bytes", limit, len(encoded), rendered,
            hashlib.sha256(encoded).hexdigest(),
        )


def _render(candidate, text, manifest):
    relations = "\n".join(f"supersedes: {e.current} -> {e.previous}" for e in candidate.relations)
    return (
        f"[KAIMA CONTEXT]\nartifact_id: {candidate.artifact_id}\n"
        f"source_ref: {candidate.source_ref or '(none)'}\ndigest: {candidate.digest}\n"
        f"reason: {candidate.selection_reason}\n"
        f"manifest: {manifest['artifact_id']} sha256:{manifest['digest']}\n"
        + (relations + "\n" if relations else "")
        + f"content_bytes: {len(text.encode('utf-8'))}\n\n" + text + "\n[/KAIMA CONTEXT]\n"
    )
