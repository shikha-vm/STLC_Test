"""Provider-neutral value objects exchanged by integration adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, FrozenSet, Mapping, Optional, Tuple


ExternalId = str | int


class Capability(str, Enum):
    WORK_ITEMS_READ = "work.items.read"
    WORK_ITEMS_WRITE = "work.items.write"
    WORK_COMMENTS = "work.comments.write"
    WORK_ATTACHMENTS = "work.attachments"
    WORK_ITERATIONS = "work.iterations"
    SOURCE_REPOSITORIES = "source.repositories"
    SOURCE_CHANGE_REQUESTS = "source.change_requests"
    SOURCE_DRAFT_CHANGE_REQUESTS = "source.change_requests.draft"
    TEST_PLANS = "test.plans"
    TEST_CASES = "test.cases"
    TEST_RUNS = "test.runs"
    TEST_EVIDENCE = "test.evidence"


class EventTrigger(str, Enum):
    WORK_ITEM_ASSIGNED = "assigned_to_work_item"
    COMMENT_MENTIONED = "mentioned_in_comment"


@dataclass(frozen=True)
class ExternalReference:
    """Globally unambiguous reference to an object owned by an integration."""

    provider: str
    connection_id: str
    kind: str
    external_id: str
    namespace: Optional[str] = None
    url: Optional[str] = None


@dataclass(frozen=True)
class WorkItemContext:
    """Provider-neutral work-item material used by downstream integrations."""

    reference: ExternalReference
    title: Optional[str] = None
    text: Tuple[str, ...] = ()
    comments: Tuple[str, ...] = ()
    relation_urls: Tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RepositoryReference:
    """Resolved repository and base branch returned by a source-control adapter."""

    provider: str
    connection_id: str
    repository_id: str
    name: str
    project: str
    branch: str
    default_branch: str
    clone_url: str
    provenance: str = "structured_relation"
    evidence: Optional[str] = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IntegrationEvent:
    """Normalized webhook event consumed by the STLC workflow."""

    provider: str
    connection_id: str
    event_type: str
    subject: Optional[ExternalReference]
    project: Optional[str]
    triggers: FrozenSet[EventTrigger] = frozenset()
    delivery_id: Optional[str] = None
    comment: Optional[str] = None
    raw_metadata: Mapping[str, Any] = field(default_factory=dict)
    actor_ids: Tuple[str, ...] = ()

    @property
    def matched(self) -> bool:
        return bool(self.triggers)
