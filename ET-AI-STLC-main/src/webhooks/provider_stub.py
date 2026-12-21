"""Shared configuration and failure behavior for declared webhook skeletons."""

from __future__ import annotations

from dataclasses import dataclass
from typing import NoReturn

from src.integrations.config import IntegrationSettings
from src.integrations.contracts import IntegrationAdapterNotImplemented


@dataclass(frozen=True)
class StubWebhookConfig:
    connection_id: str
    settings: IntegrationSettings


def config_for_provider(provider: str) -> StubWebhookConfig:
    settings = IntegrationSettings.from_env()
    if settings.event_provider != provider:
        raise ValueError(
            f"Webhook entrypoint '{provider}' cannot start while "
            f"STLC_EVENT_PROVIDER={settings.event_provider!r}"
        )
    return StubWebhookConfig(connection_id=settings.event_connection, settings=settings)


def raise_webhook_not_implemented(provider: str, operation: str) -> NoReturn:
    raise IntegrationAdapterNotImplemented(
        f"event adapter '{provider}' webhook operation '{operation}' is NotImplemented"
    )
