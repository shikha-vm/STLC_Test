"""Declarative composition root for independently configurable integrations."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, FrozenSet, Optional

from src.integrations.config import IntegrationSettings
from src.integrations.contracts import (
    EventAdapter,
    IntegrationAdapterNotImplemented,
    SourceControlAdapter,
    TestManagementAdapter,
    WorkTrackingAdapter,
)
from src.integrations.factories import AdapterFactoryContext
from src.integrations.models import Capability
from src.integrations.providers import PROVIDER_REGISTRATIONS
from src.integrations.tool_names import (
    CANONICAL_INTEGRATION_TOOL_NAMES,
    validate_canonical_tool_schemas,
)


DECLARED_PROVIDER_NAMES = frozenset(PROVIDER_REGISTRATIONS)


@dataclass(frozen=True)
class IntegrationBundle:
    settings: IntegrationSettings
    work_tracking: WorkTrackingAdapter
    source_control: SourceControlAdapter
    test_management: TestManagementAdapter

    @property
    def capabilities(self) -> FrozenSet[Capability]:
        return frozenset(
            {
                *self.work_tracking.capabilities,
                *self.source_control.capabilities,
                *self.test_management.capabilities,
            }
        )

    def make_tools(self, *, read_only: bool = False) -> Dict[str, Any]:
        from src.defect_approval import guard_tools
        groups = [
            self.work_tracking.make_tools(read_only=read_only),
            self.test_management.make_tools(read_only=read_only),
        ]
        merged: Dict[str, Any] = {}
        for group in groups:
            unknown = set(group) - CANONICAL_INTEGRATION_TOOL_NAMES
            if unknown:
                raise ValueError(
                    "Integration adapters registered non-canonical tools: "
                    + ", ".join(sorted(unknown))
                )
            duplicates = set(merged) & set(group)
            if duplicates:
                raise ValueError(
                    "Integration adapters registered duplicate canonical tools: "
                    + ", ".join(sorted(duplicates))
                )
            validate_canonical_tool_schemas(group)
            merged.update(group)
        return guard_tools(merged, work_tracking=self.work_tracking)

    def prompt_context(self) -> str:
        from src.defect_approval import approval_required
        context = self.work_tracking.prompt_context()
        if approval_required():
            context += (
                "\nDefect creation approval is enabled. Before logging Bug/Defect work items, "
                "present the proposed defects together with evidence and ask a configured reviewer "
                "for natural-language batch approval unless the comments already clearly approve them. "
                "One approval can cover the whole batch; do not ask separately for each defect. "
                "The creation tools review current comments using structured LLM output. "
                "Test cases, plans, suites and ordinary tasks do not need this defect approval. "
                "Pending defect approval does not prevent test execution, evidence or result publication.\n"
            )
        return context


def _factory_for(provider: str, capability: str):
    registration = PROVIDER_REGISTRATIONS.get(provider)
    if registration is None:
        raise IntegrationAdapterNotImplemented(
            f"Configured {capability} provider '{provider}' is unregistered"
        )
    factory = getattr(registration, capability)
    if factory is None:
        raise IntegrationAdapterNotImplemented(
            f"Configured {capability} provider '{provider}' is a declared NotImplemented stub"
        )
    return factory


def validate_integration_settings(
    settings: IntegrationSettings,
    *,
    include_event: bool = False,
) -> None:
    """Fail before request acknowledgement or provider credential access."""
    _factory_for(settings.work_tracking_provider, "work_tracking")
    _factory_for(settings.source_control_provider, "source_control")
    _factory_for(settings.test_management_provider, "test_management")
    if include_event:
        _factory_for(settings.event_provider, "event")


def build_integration_bundle(
    base_path: Path,
    *,
    project_override: Optional[str] = None,
    settings: Optional[IntegrationSettings] = None,
) -> IntegrationBundle:
    selected = settings or IntegrationSettings.from_env()
    validate_integration_settings(selected)
    context = AdapterFactoryContext(
        base_path=Path(base_path).expanduser().resolve(),
        project_override=project_override,
        work_tracking_provider=selected.work_tracking_provider,
    )
    work_factory = _factory_for(selected.work_tracking_provider, "work_tracking")
    source_factory = _factory_for(selected.source_control_provider, "source_control")
    test_factory = _factory_for(selected.test_management_provider, "test_management")
    return IntegrationBundle(
        settings=selected,
        work_tracking=work_factory(context, selected.work_tracking_connection),
        source_control=source_factory(context, selected.source_control_connection),
        test_management=test_factory(context, selected.test_management_connection),
    )


def build_event_adapter(settings: IntegrationSettings, config: Any) -> EventAdapter:
    factory = _factory_for(settings.event_provider, "event")
    return factory(settings.event_connection, config)
