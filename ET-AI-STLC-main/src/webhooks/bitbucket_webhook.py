"""Bitbucket webhook entrypoint skeleton."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from src.integrations.models import IntegrationEvent
from src.integrations.config import IntegrationSettings
from src.integrations.registry import build_event_adapter
from src.webhooks.provider_stub import config_for_provider, raise_webhook_not_implemented

PROVIDER = "bitbucket"


@dataclass(frozen=True)
class WebhookConfig:
    connection_id: str = "bitbucket-events"
    settings: IntegrationSettings = IntegrationSettings(event_provider=PROVIDER)

    @classmethod
    def from_env(cls) -> "WebhookConfig":
        selected = config_for_provider(PROVIDER)
        return cls(connection_id=selected.connection_id, settings=selected.settings)


def normalize_event(payload: Dict[str, Any], config: Optional[WebhookConfig] = None) -> IntegrationEvent:
    selected = config or WebhookConfig.from_env()
    return build_event_adapter(selected.settings, selected).normalize(payload)


def create_handler(config: WebhookConfig):
    raise_webhook_not_implemented(PROVIDER, "create_handler")


def run_webhook_server(config: Optional[WebhookConfig] = None) -> None:
    raise_webhook_not_implemented(PROVIDER, "run_webhook_server")


def main() -> None:
    run_webhook_server(WebhookConfig.from_env())
