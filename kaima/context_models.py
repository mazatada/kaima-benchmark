"""Immutable retrieval boundary and bundle values; no provider SDK dependency."""

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class ProviderHit:
    uri: str
    rank: int
    score: float | None
    level: int


@dataclass(frozen=True)
class Supersedes:
    current: UUID
    previous: UUID


@dataclass(frozen=True)
class ContextCandidate:
    artifact_id: UUID | None
    source_ref: str | None
    digest: str | None
    provider_uri: str | None
    provider_hit_uri: str | None
    provider_rank: int
    provider_score: float | None
    provider_level: int | None
    selection_reason: str
    relations: tuple[Supersedes, ...] = ()
    rejection_reason: str | None = None


@dataclass(frozen=True)
class ContextBundle:
    scope_id: str
    projection_id: UUID
    generation: int
    query: str
    manifest_artifact_id: UUID
    manifest_digest: str
    selected: tuple[ContextCandidate, ...]
    rejected: tuple[ContextCandidate, ...]
    budget_kind: str
    budget_limit: int
    budget_used: int
    rendered_text: str
    bundle_digest: str
