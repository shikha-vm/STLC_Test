"""Environment-backed integration selection.

Secrets and Azure DevOps connection details remain in the existing ``ADO_*``
variables. These settings choose which adapter owns each independent capability.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


AZURE_DEVOPS = "azure_devops"


def _provider(name: str, default: str = AZURE_DEVOPS) -> str:
    value = (os.getenv(name) or default).strip().lower().replace("-", "_")
    if not value:
        raise ValueError(f"{name} cannot be empty")
    return value


def _connection(name: str, default: str) -> str:
    value = (os.getenv(name) or default).strip()
    if not value:
        raise ValueError(f"{name} cannot be empty")
    return value


@dataclass(frozen=True)
class IntegrationSettings:
    work_tracking_provider: str = AZURE_DEVOPS
    source_control_provider: str = AZURE_DEVOPS
    test_management_provider: str = AZURE_DEVOPS
    event_provider: str = AZURE_DEVOPS
    work_tracking_connection: str = "azure-devops-work"
    source_control_connection: str = "azure-devops-source"
    test_management_connection: str = "azure-devops-test"
    event_connection: str = "azure-devops-events"

    @classmethod
    def from_env(cls) -> "IntegrationSettings":
        work_tracking_provider = _provider("STLC_WORK_TRACKING_PROVIDER")
        source_control_provider = _provider("STLC_SOURCE_CONTROL_PROVIDER")
        test_management_provider = _provider("STLC_TEST_MANAGEMENT_PROVIDER")
        event_provider = _provider("STLC_EVENT_PROVIDER")
        return cls(
            work_tracking_provider=work_tracking_provider,
            source_control_provider=source_control_provider,
            test_management_provider=test_management_provider,
            event_provider=event_provider,
            work_tracking_connection=_connection(
                "STLC_WORK_TRACKING_CONNECTION",
                f"{work_tracking_provider.replace('_', '-')}-work",
            ),
            source_control_connection=_connection(
                "STLC_SOURCE_CONTROL_CONNECTION",
                f"{source_control_provider.replace('_', '-')}-source",
            ),
            test_management_connection=_connection(
                "STLC_TEST_MANAGEMENT_CONNECTION",
                f"{test_management_provider.replace('_', '-')}-test",
            ),
            event_connection=_connection(
                "STLC_EVENT_CONNECTION",
                f"{event_provider.replace('_', '-')}-events",
            ),
        )

    def configured_providers(self) -> dict[str, str]:
        return {
            "work_tracking": self.work_tracking_provider,
            "source_control": self.source_control_provider,
            "test_management": self.test_management_provider,
            "event": self.event_provider,
        }
