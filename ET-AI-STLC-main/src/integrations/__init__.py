"""Integration contracts and provider registry for the STLC runtime."""

from typing import TYPE_CHECKING

from src.integrations.config import IntegrationSettings
from src.integrations.contracts import (
    EventAdapter,
    IntegrationAdapterNotImplemented,
    SourceControlAdapter,
    TestManagementAdapter,
    WorkTrackingAdapter,
)
from src.integrations.models import (
    Capability,
    EventTrigger,
    ExternalReference,
    IntegrationEvent,
    RepositoryReference,
    WorkItemContext,
)
from src.integrations.tool_names import CANONICAL_INTEGRATION_TOOL_NAMES

if TYPE_CHECKING:
    from src.integrations.registry import IntegrationBundle, build_integration_bundle


def __getattr__(name: str):
    # Low-level provider clients import canonical models. Loading all provider factories while
    # that client is still importing would recurse back into the partially initialized client.
    if name in {"IntegrationBundle", "build_integration_bundle"}:
        from src.integrations import registry

        return getattr(registry, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "Capability",
    "CANONICAL_INTEGRATION_TOOL_NAMES",
    "EventAdapter",
    "EventTrigger",
    "ExternalReference",
    "IntegrationAdapterNotImplemented",
    "IntegrationBundle",
    "IntegrationEvent",
    "IntegrationSettings",
    "RepositoryReference",
    "SourceControlAdapter",
    "TestManagementAdapter",
    "WorkTrackingAdapter",
    "WorkItemContext",
    "build_integration_bundle",
]
