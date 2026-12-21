"""GitHub webhook verification, normalization, and managed-runtime dispatch."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from src.integrations.config import IntegrationSettings
from src.integrations.contracts import IntegrationAdapterNotImplemented
from src.integrations.models import EventTrigger, ExternalReference, IntegrationEvent
from src.webhooks.agent_runner import schedule_agent_prompt
from src.security import actor_identifiers, EventAuthorizationError
from src.runtime import RuntimeCapacityError

PROVIDER = "github"
ASSIGNMENT_EVENT = EventTrigger.WORK_ITEM_ASSIGNED.value
COMMENT_MENTION_EVENT = EventTrigger.COMMENT_MENTIONED.value
DEFAULT_PATH = "/webhooks/github"
DEFAULT_MAX_PAYLOAD_BYTES = 1024 * 1024
SIGNATURE_HEADER = "X-Hub-Signature-256"
EVENT_HEADER = "X-GitHub-Event"
DELIVERY_HEADER = "X-GitHub-Delivery"
logger = logging.getLogger(__name__)


def _csv_lower(value: str) -> frozenset[str]:
    return frozenset(
        part.strip().lower().lstrip("@") for part in value.split(",") if part.strip()
    )


def _mention_handle(value: str | None) -> str | None:
    handle = (value or "").strip().lstrip("@")
    return f"@{handle}" if handle else None


@dataclass(frozen=True)
class WebhookConfig:
    shared_secret: str | None = None
    mention_handle: str | None = None
    agent_logins: frozenset[str] = frozenset()
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES
    connection_id: str = "github-events"
    settings: IntegrationSettings = field(default_factory=IntegrationSettings)

    @classmethod
    def from_env(cls) -> WebhookConfig:
        settings = IntegrationSettings.from_env()
        from src.integrations.registry import validate_integration_settings

        validate_integration_settings(settings, include_event=True)
        if settings.event_provider != PROVIDER:
            raise IntegrationAdapterNotImplemented(
                "The GitHub webhook entrypoint requires STLC_EVENT_PROVIDER=github"
            )
        raw_size = (
            os.getenv("GITHUB_WEBHOOK_MAX_PAYLOAD_BYTES")
            or str(DEFAULT_MAX_PAYLOAD_BYTES)
        ).strip()
        try:
            max_payload_bytes = int(raw_size)
        except ValueError as exc:
            raise ValueError(
                "GITHUB_WEBHOOK_MAX_PAYLOAD_BYTES must be an integer"
            ) from exc
        if max_payload_bytes <= 0:
            raise ValueError("GITHUB_WEBHOOK_MAX_PAYLOAD_BYTES must be > 0")
        handle = _mention_handle(os.getenv("GITHUB_WEBHOOK_MENTION_HANDLE"))
        logins = _csv_lower(
            os.getenv("GITHUB_AGENT_LOGINS")
            or os.getenv("GITHUB_AGENT_LOGIN")
            or (handle or "")
        )
        return cls(
            shared_secret=(os.getenv("GITHUB_WEBHOOK_SECRET") or "").strip() or None,
            mention_handle=handle,
            agent_logins=logins,
            max_payload_bytes=max_payload_bytes,
            connection_id=settings.event_connection,
            settings=settings,
        )


def event_type(payload: dict[str, Any]) -> str:
    return str(payload.get("_github_event") or "")


def repository_name(payload: dict[str, Any]) -> str | None:
    value = str((payload.get("repository") or {}).get("full_name") or "").strip()
    return value or None


def issue_payload(payload: dict[str, Any]) -> dict[str, Any]:
    issue = payload.get("issue") or {}
    return issue if isinstance(issue, dict) else {}


def comment_text(payload: dict[str, Any]) -> str:
    comment = payload.get("comment") or {}
    return str(comment.get("body") or "") if isinstance(comment, dict) else ""


def is_event_by_agent(payload: dict[str, Any], agent_logins: frozenset[str]) -> bool:
    sender = payload.get("sender") or {}
    login = str(sender.get("login") or "").strip().lower()
    return bool(login and login in agent_logins)


def detect_assigned_to_agent_event(
    payload: dict[str, Any], agent_logins: frozenset[str]
) -> bool:
    if (
        event_type(payload) != "issues"
        or payload.get("action") != "assigned"
        or not agent_logins
    ):
        return False
    issue = issue_payload(payload)
    if issue.get("pull_request"):
        return False
    login = str((payload.get("assignee") or {}).get("login") or "").strip().lower()
    return bool(login and login in agent_logins)


def detect_comment_mention_event(
    payload: dict[str, Any], mention_handle: str | None
) -> bool:
    if (
        event_type(payload) != "issue_comment"
        or payload.get("action") not in {"created", "edited"}
        or not mention_handle
        or issue_payload(payload).get("pull_request")
    ):
        return False
    handle = re.escape(mention_handle)
    return bool(
        re.search(
            rf"(?<![A-Za-z0-9_-]){handle}(?![A-Za-z0-9_-])",
            comment_text(payload),
            re.IGNORECASE,
        )
    )


def classify_event(payload: dict[str, Any], config: WebhookConfig) -> dict[str, Any]:
    if is_event_by_agent(payload, config.agent_logins):
        return {
            ASSIGNMENT_EVENT: False,
            COMMENT_MENTION_EVENT: False,
            "matched": False,
        }
    assignment = detect_assigned_to_agent_event(payload, config.agent_logins)
    mention = detect_comment_mention_event(payload, config.mention_handle)
    return {
        ASSIGNMENT_EVENT: assignment,
        COMMENT_MENTION_EVENT: mention,
        "matched": assignment or mention,
    }


class GitHubEventAdapter:
    """Normalize GitHub webhook payloads without leaking their schema into the workflow core."""

    provider = PROVIDER

    def __init__(self, config: WebhookConfig) -> None:
        self.config = config
        self.connection_id = config.connection_id

    def normalize(self, payload: dict[str, Any]) -> IntegrationEvent:
        capture = classify_event(payload, self.config)
        issue = issue_payload(payload)
        repository = repository_name(payload)
        issue_id = issue.get("number") if issue else None
        subject = (
            ExternalReference(
                provider=self.config.settings.work_tracking_provider,
                connection_id=self.config.settings.work_tracking_connection,
                kind="work_item",
                external_id=str(issue_id),
                namespace=repository,
                url=str(issue.get("html_url") or "") or None,
            )
            if issue_id is not None
            else None
        )
        return IntegrationEvent(
            provider=self.provider,
            connection_id=self.connection_id,
            event_type=event_type(payload),
            subject=subject,
            project=repository,
            triggers=frozenset(
                trigger
                for trigger, matched in (
                    (EventTrigger.WORK_ITEM_ASSIGNED, capture[ASSIGNMENT_EVENT]),
                    (EventTrigger.COMMENT_MENTIONED, capture[COMMENT_MENTION_EVENT]),
                )
                if matched
            ),
            delivery_id=str(payload.get("_github_delivery") or "") or None,
            comment=comment_text(payload) or None,
            raw_metadata={
                "installation_id": (payload.get("installation") or {}).get("id"),
                "action": payload.get("action"),
            },
            actor_ids=actor_identifiers(payload.get("sender")),
        )


def verify_webhook_signature(
    *, payload: bytes, signature_header: str | None, secret: str
) -> bool:
    clean_secret = (secret or "").strip()
    clean_header = (signature_header or "").strip()
    if not clean_secret or not clean_header.startswith("sha256="):
        return False
    received = clean_header.removeprefix("sha256=").strip().lower()
    if len(received) != 64:
        return False
    expected = hmac.new(
        clean_secret.encode("utf-8"), payload, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, received)


def process_webhook_request(
    raw: bytes,
    *,
    signature_header: str | None,
    event_header: str | None,
    delivery_header: str | None,
    config: WebhookConfig,
) -> tuple[HTTPStatus, dict[str, Any], str | None]:
    if not config.shared_secret:
        return (
            HTTPStatus.SERVICE_UNAVAILABLE,
            {"status": "webhook_secret_missing"},
            None,
        )
    if not raw:
        return HTTPStatus.BAD_REQUEST, {"status": "empty_body"}, None
    if len(raw) > config.max_payload_bytes:
        return (
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            {"status": "payload_too_large"},
            None,
        )
    if not verify_webhook_signature(
        payload=raw,
        signature_header=signature_header,
        secret=config.shared_secret,
    ):
        return HTTPStatus.UNAUTHORIZED, {"status": "unauthorized"}, None
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return HTTPStatus.BAD_REQUEST, {"status": "invalid_json"}, None
    if not isinstance(value, dict):
        return HTTPStatus.BAD_REQUEST, {"status": "invalid_payload"}, None
    payload = {
        **value,
        "_github_event": event_header or "",
        "_github_delivery": delivery_header or "",
    }
    try:
        summary, prompt = build_webhook_summary(payload, config)
    except EventAuthorizationError:
        return HTTPStatus.FORBIDDEN, {"status": "trigger_not_authorized"}, None
    return HTTPStatus.OK, summary, prompt


def normalize_event(
    payload: dict[str, Any], config: WebhookConfig | None = None
) -> IntegrationEvent:
    from src.integrations.registry import build_event_adapter

    selected = config or WebhookConfig.from_env()
    return build_event_adapter(selected.settings, selected).normalize(payload)


def build_webhook_summary(
    payload: dict[str, Any], config: WebhookConfig
) -> tuple[dict[str, Any], str | None]:
    from src.webhooks.prompts import build_agent_prompt, event_request_data

    event = normalize_event(payload, config)
    captured = {
        ASSIGNMENT_EVENT: EventTrigger.WORK_ITEM_ASSIGNED in event.triggers,
        COMMENT_MENTION_EVENT: EventTrigger.COMMENT_MENTIONED in event.triggers,
    }
    summary: dict[str, Any] = {
        "status": "ok",
        "provider": event.provider,
        "connection_id": event.connection_id,
        "event_type": event.event_type,
        "work_item_id": event.subject.external_id if event.subject else None,
        "project_name": event.project,
        "captured": captured,
        "matched": event.matched,
        "agent_identity_configured": bool(config.agent_logins),
        "mention_handle_configured": bool(config.mention_handle),
        "agent_dispatched": event.matched,
    }
    if event.subject:
        summary["work_item_reference"] = {
            "provider": event.subject.provider,
            "connection_id": event.subject.connection_id,
            "kind": event.subject.kind,
            "external_id": event.subject.external_id,
            "namespace": event.subject.namespace,
            "url": event.subject.url,
        }
    prompt = build_agent_prompt(event) if event.matched else None
    if prompt:
        summary["_request_data"] = event_request_data(event)
        summary["agent_prompt_chars"] = len(prompt)
    return summary, prompt


def work_item_reference_from_summary(
    summary: dict[str, Any],
) -> ExternalReference | None:
    value = summary.get("work_item_reference")
    return ExternalReference(**value) if isinstance(value, dict) else None


def get_webhook_config() -> WebhookConfig:
    return WebhookConfig.from_env()


router = APIRouter()


@router.get(DEFAULT_PATH)
async def github_webhook_health() -> dict[str, Any]:
    return {
        "status": "healthy",
        "path": DEFAULT_PATH,
        "captures": [ASSIGNMENT_EVENT, COMMENT_MENTION_EVENT],
    }


@router.post(DEFAULT_PATH)
async def github_webhook_ingress(request: Request) -> dict[str, Any]:
    config = get_webhook_config()
    raw = await request.body()
    status, summary, agent_prompt = process_webhook_request(
        raw,
        signature_header=request.headers.get(SIGNATURE_HEADER),
        event_header=request.headers.get(EVENT_HEADER),
        delivery_header=request.headers.get(DELIVERY_HEADER),
        config=config,
    )
    if status != HTTPStatus.OK:
        raise HTTPException(status_code=status.value, detail=summary)
    request_data = summary.pop("_request_data", None)
    if agent_prompt:
        try:
            summary["run_ref"] = await run_in_threadpool(
                schedule_agent_prompt,
                agent_prompt,
                work_item=work_item_reference_from_summary(summary),
                event_type=summary.get("event_type"),
                capture=summary.get("captured"),
                delivery_id=request.headers.get(DELIVERY_HEADER) or None,
                request_data=request_data,
            )
        except RuntimeCapacityError:
            raise HTTPException(status_code=429, detail={"status": "capacity_exhausted"}, headers={"Retry-After": "5"}) from None
        except Exception:
            logger.exception("STLC runtime submission failed")
            raise HTTPException(
                status_code=503, detail={"status": "submission_failed"}
            ) from None
    return summary


def main() -> None:
    from src.api import main as run_api

    run_api()


if __name__ == "__main__":
    main()


__all__ = [
    "GitHubEventAdapter",
    "WebhookConfig",
    "build_webhook_summary",
    "classify_event",
    "detect_assigned_to_agent_event",
    "detect_comment_mention_event",
    "get_webhook_config",
    "is_event_by_agent",
    "main",
    "normalize_event",
    "process_webhook_request",
    "router",
    "verify_webhook_signature",
]
