"""Explicitly disabled test management, composed through the provider catalog."""
from dataclasses import dataclass
from typing import Any

from src.integrations.factories import AdapterFactoryContext, ProviderRegistration
from src.integrations.models import Capability


@dataclass(frozen=True)
class NoOpTestManagementAdapter:
    connection_id: str
    provider: str = "none"
    capabilities: frozenset[Capability] = frozenset()

    def make_tools(self, *, read_only: bool = False) -> dict[str, Any]:
        return {}


def build_test_management_adapter(context: AdapterFactoryContext, connection_id: str):
    return NoOpTestManagementAdapter(connection_id=connection_id)


REGISTRATIONS = tuple(
    ProviderRegistration(provider=name, test_management=build_test_management_adapter)
    for name in ("none", "disabled", "null", "false", "off")
)
