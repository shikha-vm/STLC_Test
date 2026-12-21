"""Typed NotImplemented adapter bases used by declared provider skeletons."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Mapping, NoReturn

from src.integrations.contracts import AgentStatus, IntegrationAdapterNotImplemented
from src.integrations.models import (
    Capability,
    ExternalId,
    ExternalReference,
    IntegrationEvent,
    RepositoryReference,
    WorkItemContext,
)


class _AdapterStub:
    capabilities: FrozenSet[Capability] = frozenset()

    def __init__(self, *, provider: str, connection_id: str, integration_kind: str) -> None:
        self.provider = provider
        self.connection_id = connection_id
        self.integration_kind = integration_kind

    def _raise(self, operation: str) -> NoReturn:
        raise IntegrationAdapterNotImplemented(
            f"{self.integration_kind} adapter '{self.provider}' operation "
            f"'{operation}' is NotImplemented"
        )


class NotImplementedWorkTrackingAdapter(_AdapterStub):
    def __init__(self, *, provider: str, connection_id: str) -> None:
        super().__init__(
            provider=provider,
            connection_id=connection_id,
            integration_kind="work_tracking",
        )

    def make_tools(self, *, read_only: bool = False) -> Dict[str, Any]:
        self._raise("make_tools")

    def get_work_item_context(self, work_item_id: str) -> WorkItemContext:
        self._raise("get_work_item_context")

    def extract_work_item_images(
        self,
        work_item_id: str,
        output_path: str,
        *,
        overwrite: bool,
    ) -> Dict[str, Any]:
        self._raise("extract_work_item_images")

    def set_agent_status(self, work_item_id: str, status: AgentStatus) -> None:
        self._raise("set_agent_status")

    def activate_if_new(self, work_item_id: str) -> None:
        self._raise("activate_if_new")

    def attach_file(self, work_item_id: str, file_path: Path, *, comment: str) -> None:
        self._raise("attach_file")

    def prompt_context(self) -> str:
        self._raise("prompt_context")


class NotImplementedSourceControlAdapter(_AdapterStub):
    def __init__(self, *, provider: str, connection_id: str) -> None:
        super().__init__(
            provider=provider,
            connection_id=connection_id,
            integration_kind="source_control",
        )

    def discover_repositories(self, work_item: WorkItemContext) -> List[RepositoryReference]:
        self._raise("discover_repositories")

    def git_auth_environment(self) -> Mapping[str, str]:
        self._raise("git_auth_environment")

    def find_active_change_request(
        self,
        repository: RepositoryReference,
        *,
        source_branch: str,
        target_branch: str,
    ) -> Dict[str, Any] | None:
        self._raise("find_active_change_request")

    def set_change_request_draft(
        self,
        repository: RepositoryReference,
        *,
        change_request_id: ExternalId,
        is_draft: bool,
    ) -> Dict[str, Any]:
        self._raise("set_change_request_draft")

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
    ) -> Dict[str, Any]:
        self._raise("create_change_request")


class NotImplementedTestManagementAdapter(_AdapterStub):
    def __init__(self, *, provider: str, connection_id: str) -> None:
        super().__init__(
            provider=provider,
            connection_id=connection_id,
            integration_kind="test_management",
        )

    def make_tools(self, *, read_only: bool = False) -> Dict[str, Any]:
        self._raise("make_tools")


class NotImplementedEventAdapter(_AdapterStub):
    def __init__(self, *, provider: str, connection_id: str) -> None:
        super().__init__(
            provider=provider,
            connection_id=connection_id,
            integration_kind="event",
        )

    def normalize(self, payload: Dict[str, Any]) -> IntegrationEvent:
        self._raise("normalize")
