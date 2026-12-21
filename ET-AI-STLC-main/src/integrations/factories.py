"""Declarative provider registrations used by the integration composition root."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from src.integrations.contracts import (
    EventAdapter,
    SourceControlAdapter,
    TestManagementAdapter,
    WorkTrackingAdapter,
)


@dataclass
class AdapterFactoryContext:
    """Shared construction context and provider-private cache for one bundle."""

    base_path: Path
    project_override: Optional[str] = None
    work_tracking_provider: Optional[str] = None
    provider_state: Dict[str, Any] = field(default_factory=dict)


WorkTrackingFactory = Callable[[AdapterFactoryContext, str], WorkTrackingAdapter]
SourceControlFactory = Callable[[AdapterFactoryContext, str], SourceControlAdapter]
TestManagementFactory = Callable[[AdapterFactoryContext, str], TestManagementAdapter]
EventFactory = Callable[[str, Any], EventAdapter]


@dataclass(frozen=True)
class ProviderRegistration:
    """Factories implemented by one provider; ``None`` means an explicit stub."""

    provider: str
    work_tracking: Optional[WorkTrackingFactory] = None
    source_control: Optional[SourceControlFactory] = None
    test_management: Optional[TestManagementFactory] = None
    event: Optional[EventFactory] = None
