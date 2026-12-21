"""Fine-grained integration protocols used by the STLC workflow."""

from __future__ import annotations

from pathlib import Path
from typing import (
    Any,
    Dict,
    FrozenSet,
    List,
    Literal,
    Mapping,
    Protocol,
    runtime_checkable,
)

from src.integrations.models import (
    Capability,
    ExternalId,
    ExternalReference,
    IntegrationEvent,
    RepositoryReference,
    WorkItemContext,
)


AgentStatus = Literal["Queued", "Running", "Succeeded", "Failed"]


@runtime_checkable
class WorkTrackingAdapter(Protocol):
    provider: str
    connection_id: str
    capabilities: FrozenSet[Capability]

    def make_tools(self, *, read_only: bool = False) -> Dict[str, Any]: ...

    def get_work_item_context(self, work_item_id: str) -> WorkItemContext: ...

    def extract_work_item_images(
        self,
        work_item_id: str,
        output_path: str,
        *,
        overwrite: bool,
    ) -> Dict[str, Any]: ...

    def set_agent_status(self, work_item_id: str, status: AgentStatus) -> None: ...

    def activate_if_new(self, work_item_id: str) -> None: ...

    def attach_file(self, work_item_id: str, file_path: Path, *, comment: str) -> None: ...

    def prompt_context(self) -> str: ...


@runtime_checkable
class SourceControlAdapter(Protocol):
    provider: str
    connection_id: str
    capabilities: FrozenSet[Capability]

    def discover_repositories(self, work_item: WorkItemContext) -> List[RepositoryReference]: ...

    def git_auth_environment(self) -> Mapping[str, str]: ...

    def find_active_change_request(
        self,
        repository: RepositoryReference,
        *,
        source_branch: str,
        target_branch: str,
    ) -> Dict[str, Any] | None: ...

    def set_change_request_draft(
        self,
        repository: RepositoryReference,
        *,
        change_request_id: ExternalId,
        is_draft: bool,
    ) -> Dict[str, Any]: ...

    def create_change_request(
        self,
        repository: RepositoryReference,
        *,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
        work_item: ExternalReference,
        is_draft: bool,
    ) -> Dict[str, Any]: ...


@runtime_checkable
class TestManagementAdapter(Protocol):
    provider: str
    connection_id: str
    capabilities: FrozenSet[Capability]

    def make_tools(self, *, read_only: bool = False) -> Dict[str, Any]: ...


@runtime_checkable
class EventAdapter(Protocol):
    provider: str
    connection_id: str

    def normalize(self, payload: Dict[str, Any]) -> IntegrationEvent: ...


class IntegrationAdapterNotImplemented(NotImplementedError):
    """Raised when configuration selects a declared but unfinished provider adapter."""
