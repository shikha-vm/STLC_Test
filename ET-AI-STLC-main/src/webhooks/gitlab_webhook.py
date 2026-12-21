"""GitLab webhook verification, normalization, and managed-runtime dispatch."""

from __future__ import annotations

import hmac
import hashlib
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
from src.security import EventAuthorizationError, actor_identifiers
from src.runtime import RuntimeCapacityError
from src.integrations.contracts import IntegrationAdapterNotImplemented
from src.integrations.models import EventTrigger, ExternalReference, IntegrationEvent
from src.webhooks.prompts import build_agent_prompt, event_request_data
from src.webhooks.agent_runner import schedule_agent_prompt

PROVIDER = "gitlab"
ASSIGNMENT_EVENT = EventTrigger.WORK_ITEM_ASSIGNED.value
COMMENT_MENTION_EVENT = EventTrigger.COMMENT_MENTIONED.value
DEFAULT_PATH = "/webhooks/gitlab"
DEFAULT_MAX_PAYLOAD_BYTES = 1024 * 1024
SECRET_HEADER = "X-Gitlab-Token"
EVENT_HEADER = "X-Gitlab-Event"
DELIVERY_HEADER = "X-Gitlab-Event-UUID"
logger = logging.getLogger(__name__)


def _csv_lower(value: str) -> frozenset[str]:
    return frozenset(
        part.strip().lower().lstrip("@") for part in value.split(",") if part.strip()
    )


def _mention_handle(value: str | None) -> str | None:
    handle = (value or "").strip().lstrip("@")
    return f"@{handle}" if handle else None


@dataclass(frozen=True)
class AgentIdentity:
    usernames: frozenset[str] = frozenset()
    display_names: frozenset[str] = frozenset()
    ids: frozenset[str] = frozenset()

    def is_configured(self) -> bool:
        return bool(self.usernames or self.display_names or self.ids)


def agent_identity_from_env(mention_handle: str | None = None) -> AgentIdentity:
    usernames_raw = (
        os.getenv("GITLAB_AGENT_IDENTITY_USERNAMES")
        or os.getenv("GITLAB_AGENT_USERNAMES")
        or os.getenv("GITLAB_AGENT_LOGINS")
        or os.getenv("GITLAB_AGENT_LOGIN")
        or ""
    ).strip()
    usernames = _csv_lower(usernames_raw)
    if not usernames and mention_handle:
        usernames = frozenset({mention_handle.lstrip("@").lower()})

    display_raw = (
        os.getenv("GITLAB_AGENT_IDENTITY_DISPLAY_NAMES")
        or os.getenv("GITLAB_AGENT_DISPLAY_NAMES")
        or ""
    ).strip()
    display_names = frozenset(
        p.strip().lower() for p in display_raw.split(",") if p.strip()
    )

    ids_raw = (
        os.getenv("GITLAB_AGENT_IDENTITY_IDS")
        or os.getenv("GITLAB_AGENT_IDS")
        or ""
    ).strip()
    ids = frozenset(p.strip().lower() for p in ids_raw.split(",") if p.strip())

    return AgentIdentity(
        usernames=usernames,
        display_names=display_names,
        ids=ids,
    )


@dataclass(frozen=True)
class WebhookConfig:
    shared_secret: str | None = None
    mention_handle: str | None = None
    agent_identity: AgentIdentity = field(default_factory=AgentIdentity)
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES
    connection_id: str = "gitlab-events"
    settings: IntegrationSettings = field(
        default_factory=lambda: IntegrationSettings(
            work_tracking_provider=PROVIDER,
            work_tracking_connection="gitlab-work",
            source_control_provider=PROVIDER,
            source_control_connection="gitlab-source",
            test_management_provider="none",
            test_management_connection="none-test",
            event_provider=PROVIDER,
            event_connection="gitlab-events",
        )
    )

    @property
    def agent_logins(self) -> frozenset[str]:
        return self.agent_identity.usernames

    @classmethod
    def from_env(cls) -> WebhookConfig:
        settings = IntegrationSettings.from_env()
        from src.integrations.registry import validate_integration_settings

        validate_integration_settings(settings, include_event=True)
        if settings.event_provider != PROVIDER:
            raise IntegrationAdapterNotImplemented(
                f"The GitLab webhook entrypoint requires STLC_EVENT_PROVIDER={PROVIDER}"
            )
        raw_size = (
            os.getenv("GITLAB_WEBHOOK_MAX_PAYLOAD_BYTES")
            or str(DEFAULT_MAX_PAYLOAD_BYTES)
        ).strip()
        try:
            max_payload_bytes = int(raw_size)
        except ValueError as exc:
            raise ValueError(
                "GITLAB_WEBHOOK_MAX_PAYLOAD_BYTES must be an integer"
            ) from exc
        if max_payload_bytes <= 0:
            raise ValueError("GITLAB_WEBHOOK_MAX_PAYLOAD_BYTES must be > 0")

        handle = _mention_handle(os.getenv("GITLAB_WEBHOOK_MENTION_HANDLE"))
        secret = (
            os.getenv("GITLAB_WEBHOOK_SHARED_SECRET")
            or os.getenv("GITLAB_WEBHOOK_SECRET")
            or ""
        ).strip() or None
        if not secret:
            raise ValueError("GITLAB_WEBHOOK_SHARED_SECRET is required")
        identity = agent_identity_from_env(handle)

        return cls(
            shared_secret=secret,
            mention_handle=handle,
            agent_identity=identity,
            max_payload_bytes=max_payload_bytes,
            connection_id=settings.event_connection,
            settings=settings,
        )


def event_type(payload: dict[str, Any]) -> str:
    return str(
        payload.get("_gitlab_event")
        or payload.get("event_type")
        or payload.get("object_kind")
        or ""
    )


def project_name(payload: dict[str, Any]) -> str | None:
    project = payload.get("project") or {}
    if isinstance(project, dict):
        value = str(
            project.get("path_with_namespace")
            or (str(project.get("id")) if project.get("id") else "")
        ).strip()
        return value or None
    return None


def issue_payload(payload: dict[str, Any]) -> dict[str, Any]:
    object_kind = payload.get("object_kind")
    if object_kind in ("issue", "work_item"):
        attrs = payload.get("object_attributes") or {}
        return attrs if isinstance(attrs, dict) else {}
    if object_kind == "note":
        issue = payload.get("issue") or payload.get("work_item") or {}
        return issue if isinstance(issue, dict) else {}
    return {}


def comment_text(payload: dict[str, Any]) -> str:
    attrs = payload.get("object_attributes") or {}
    if isinstance(attrs, dict):
        return str(attrs.get("note") or "")
    return ""


def is_event_by_agent(payload: dict[str, Any], identity: AgentIdentity | frozenset[str]) -> bool:
    ident = identity if isinstance(identity, AgentIdentity) else AgentIdentity(usernames=identity)
    if not ident.is_configured():
        return False

    user_id_top = str(payload.get("user_id") or "").strip()
    if user_id_top and user_id_top in ident.ids:
        return True

    user = payload.get("user") or {}
    if isinstance(user, dict):
        username = str(user.get("username") or "").strip().lower().lstrip("@")
        name = str(user.get("name") or "").strip().lower()
        user_id = str(user.get("id") or "").strip()
        if username and username in ident.usernames:
            return True
        if name and name in ident.display_names:
            return True
        if user_id and user_id in ident.ids:
            return True

    attrs = payload.get("object_attributes") or {}
    if isinstance(attrs, dict):
        author_id = str(attrs.get("author_id") or "").strip()
        if author_id and author_id in ident.ids:
            return True
    return False


def _assignee_matches_identity(assignee: Any, identity: AgentIdentity) -> bool:
    if not assignee or not identity.is_configured():
        return False
    if isinstance(assignee, (int, str)):
        val = str(assignee).strip().lower().lstrip("@")
        return val in identity.ids or val in identity.usernames

    if isinstance(assignee, dict):
        username = str(assignee.get("username") or "").strip().lower().lstrip("@")
        name = str(assignee.get("name") or "").strip().lower()
        assignee_id = str(assignee.get("id") or "").strip()

        if username and username in identity.usernames:
            return True
        if name and name in identity.display_names:
            return True
        if assignee_id and assignee_id in identity.ids:
            return True
    return False


def detect_assigned_to_agent_event(
    payload: dict[str, Any],
    agent: AgentIdentity | frozenset[str],
) -> bool:
    identity = agent if isinstance(agent, AgentIdentity) else AgentIdentity(usernames=agent)
    if not identity.is_configured():
        return False

    object_kind = payload.get("object_kind")
    if object_kind not in ("issue", "work_item"):
        return False

    attrs = payload.get("object_attributes") or {}
    action = str(attrs.get("action") or "").strip().lower()
    changes = payload.get("changes") or {}

    assignee_keys = [k for k in ("assignees", "assignee_id", "assignee_ids") if k in changes]
    if assignee_keys:
        current_assignees: list[Any] = []
        previous_assignees: list[Any] = []

        for key in assignee_keys:
            c = changes.get(key)
            if isinstance(c, dict):
                curr = c.get("current")
                prev = c.get("previous")
                if isinstance(curr, list):
                    current_assignees.extend(curr)
                elif curr is not None:
                    current_assignees.append(curr)

                if isinstance(prev, list):
                    previous_assignees.extend(prev)
                elif prev is not None:
                    previous_assignees.append(prev)

        payload_assignees = payload.get("assignees") or []
        all_current: list[Any] = list(current_assignees) + list(payload_assignees)
        if attrs.get("assignee_id"):
            all_current.append(attrs["assignee_id"])

        now_assigned = False
        discovered_agent_ids: set[str] = set(identity.ids)
        for a in all_current:
            if _assignee_matches_identity(a, identity):
                now_assigned = True
                if isinstance(a, dict) and a.get("id"):
                    discovered_agent_ids.add(str(a["id"]).strip())

        previously_assigned = False
        for p in previous_assignees:
            if _assignee_matches_identity(p, identity):
                previously_assigned = True
                break
            if isinstance(p, (int, str)) and str(p).strip() in discovered_agent_ids:
                previously_assigned = True
                break
            if isinstance(p, dict) and str(p.get("id") or "").strip() in discovered_agent_ids:
                previously_assigned = True
                break

        return now_assigned and not previously_assigned

    if changes:
        return False

    if action in ("open", ""):
        assignees: list[Any] = payload.get("assignees") or []
        if not assignees and attrs.get("assignee_id"):
            assignees = [attrs["assignee_id"]]
        return any(_assignee_matches_identity(a, identity) for a in assignees)

    return False


def detect_comment_mention_event(
    payload: dict[str, Any],
    mention_handle: str | None,
    identity: AgentIdentity | frozenset[str] | None = None,
) -> bool:
    object_kind = payload.get("object_kind")
    if object_kind != "note":
        return False

    attrs = payload.get("object_attributes") or {}
    action = str(attrs.get("action") or "").strip().lower()
    if action and action != "create":
        return False

    ident = (
        identity
        if isinstance(identity, AgentIdentity)
        else (AgentIdentity(usernames=identity) if identity else None)
    )

    if ident and is_event_by_agent(payload, ident):
        return False

    noteable_type = (attrs.get("noteable_type") or "").strip().lower()
    if noteable_type not in ("issue", "workitem", "work_item"):
        return False

    body = comment_text(payload)
    if not body:
        return False

    if mention_handle:
        handle = re.escape(mention_handle)
        if re.search(rf"(?<![A-Za-z0-9_-]){handle}(?![A-Za-z0-9_-])", body, re.IGNORECASE):
            return True

    if ident and ident.usernames:
        for u in ident.usernames:
            handle = re.escape(f"@{u}")
            if re.search(rf"(?<![A-Za-z0-9_-]){handle}(?![A-Za-z0-9_-])", body, re.IGNORECASE):
                return True

    return False


class EventClassification(dict):
    @property
    def matched(self) -> bool:
        return bool(self.get("matched"))

    @property
    def assigned_to_agent(self) -> bool:
        return bool(self.get(ASSIGNMENT_EVENT))

    @property
    def mentioned_in_comment(self) -> bool:
        return bool(self.get(COMMENT_MENTION_EVENT))


def classify_event(payload: dict[str, Any], config: WebhookConfig) -> EventClassification:
    if is_event_by_agent(payload, config.agent_identity):
        return EventClassification({
            ASSIGNMENT_EVENT: False,
            COMMENT_MENTION_EVENT: False,
            "matched": False,
        })
    assignment = detect_assigned_to_agent_event(payload, config.agent_identity)
    mention = detect_comment_mention_event(
        payload,
        mention_handle=config.mention_handle,
        identity=config.agent_identity,
    )
    return EventClassification({
        ASSIGNMENT_EVENT: assignment,
        COMMENT_MENTION_EVENT: mention,
        "matched": assignment or mention,
    })




class GitLabIntegrationEvent(IntegrationEvent):
    """IntegrationEvent with singular .trigger property for convenience."""

    @property
    def trigger(self) -> EventTrigger | None:
        return next(iter(self.triggers), None) if self.triggers else None


class GitLabEventAdapter:
    """Normalize GitLab webhook payloads without leaking their schema into the workflow core."""

    provider = PROVIDER

    def __init__(self, config: WebhookConfig | None = None, *, connection_id: str | None = None) -> None:
        if config is None:
            config = WebhookConfig.from_env()
        self.config = config
        self.connection_id = connection_id or config.connection_id

    def normalize(self, payload: dict[str, Any]) -> GitLabIntegrationEvent:
        capture = classify_event(payload, self.config)
        issue = issue_payload(payload)
        project = project_name(payload)
        issue_iid = str(issue.get("iid") or issue.get("id") or "").strip() or None
        subject = (
            ExternalReference(
                provider=self.config.settings.work_tracking_provider,
                connection_id=self.config.settings.work_tracking_connection,
                kind="work_item",
                external_id=f"{project}#{issue_iid}" if project else issue_iid,
                namespace=project,
                url=str(issue.get("url") or "") or None,
            )
            if issue_iid is not None
            else None
        )
        delivery_id = str(
            payload.get("_gitlab_delivery")
            or payload.get("event_id")
            or ""
        ).strip() or hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return GitLabIntegrationEvent(
            provider=self.provider,
            connection_id=self.connection_id,
            event_type=event_type(payload),
            subject=subject,
            project=project,
            triggers=frozenset(
                trigger
                for trigger, matched in (
                    (EventTrigger.WORK_ITEM_ASSIGNED, capture[ASSIGNMENT_EVENT]),
                    (EventTrigger.COMMENT_MENTIONED, capture[COMMENT_MENTION_EVENT]),
                )
                if matched
            ),
            actor_ids=actor_identifiers({
                "id": (payload.get("user") or {}).get("id") or payload.get("user_id"),
                "login": (payload.get("user") or {}).get("username"),
                "emailAddress": (payload.get("user") or {}).get("email"),
            }),
            delivery_id=delivery_id,
            comment=comment_text(payload) or None,
            raw_metadata={
                "object_kind": payload.get("object_kind"),
                "event_type": payload.get("event_type"),
            },
        )


def verify_webhook_token(
    token_header: str | None = None,
    secret: str | None = None,
    *,
    header: str | None = None,
) -> bool:
    target_header = token_header if token_header is not None else header
    clean_secret = (secret or "").strip()
    clean_header = (target_header or "").strip()
    if not clean_secret:
        return False
    if not clean_header:
        return False
    return hmac.compare_digest(clean_secret, clean_header)


def process_webhook_request(
    raw: bytes,
    *,
    secret_header: str | None = None,
    token_header: str | None = None,
    event_header: str | None = None,
    delivery_header: str | None = None,
    config: WebhookConfig,
) -> tuple[HTTPStatus, dict[str, Any], str | None]:
    if not config.shared_secret:
        return (
            HTTPStatus.SERVICE_UNAVAILABLE,
            {"status": "webhook_secret_missing"},
            None,
        )
    token = secret_header if secret_header is not None else token_header
    if not verify_webhook_token(
        token_header=token,
        secret=config.shared_secret,
    ):
        return HTTPStatus.UNAUTHORIZED, {"status": "unauthorized"}, None
    if not raw:
        return HTTPStatus.BAD_REQUEST, {"status": "empty_body"}, None
    if len(raw) > config.max_payload_bytes:
        return (
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            {"status": "payload_too_large"},
            None,
        )
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return HTTPStatus.BAD_REQUEST, {"status": "invalid_json"}, None
    if not isinstance(value, dict):
        return HTTPStatus.BAD_REQUEST, {"status": "invalid_payload"}, None
    payload = {
        **value,
        "_gitlab_event": event_header or "",
        "_gitlab_delivery": delivery_header or "",
    }
    try:
        summary, prompt = build_webhook_summary(payload, config)
    except EventAuthorizationError:
        return HTTPStatus.FORBIDDEN, {"status": "trigger_not_authorized"}, None
    return HTTPStatus.OK, summary, prompt


def normalize_event(
    payload: dict[str, Any], config: WebhookConfig | None = None
) -> GitLabIntegrationEvent:
    selected = config or WebhookConfig.from_env()
    if selected.settings.event_provider == PROVIDER:
        return GitLabEventAdapter(selected).normalize(payload)
    from src.integrations.registry import build_event_adapter

    return build_event_adapter(selected.settings, selected).normalize(payload)


def build_webhook_summary(
    payload: dict[str, Any], config: WebhookConfig
) -> tuple[dict[str, Any], str | None]:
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
        "delivery_id": event.delivery_id,
        "work_item_id": event.subject.external_id if event.subject else None,
        "project_name": event.project,
        "captured": captured,
        "matched": event.matched,
        "agent_identity_configured": config.agent_identity.is_configured(),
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
        summary["agent_prompt_chars"] = len(prompt)
        summary["_request_data"] = event_request_data(event)
    logger.info(
        "Processed GitLab webhook: kind=%s, action=%s, id=%s, matched=%s, agent_dispatched=%s, triggers=%s",
        payload.get("object_kind"),
        (payload.get("object_attributes") or {}).get("action"),
        summary.get("work_item_id"),
        summary.get("matched"),
        summary.get("agent_dispatched"),
        [t.value for t in event.triggers],
    )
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
@router.get(f"{DEFAULT_PATH}/")
async def gitlab_webhook_health() -> dict[str, Any]:
    return {
        "status": "ok",
        "provider": PROVIDER,
        "path": DEFAULT_PATH,
        "captures": [ASSIGNMENT_EVENT, COMMENT_MENTION_EVENT],
    }


@router.post(DEFAULT_PATH)
@router.post(f"{DEFAULT_PATH}/")
async def gitlab_webhook_ingress(request: Request) -> dict[str, Any]:
    config = get_webhook_config()
    raw = await request.body()
    status, summary, agent_prompt = process_webhook_request(
        raw,
        secret_header=request.headers.get(SECRET_HEADER),
        event_header=request.headers.get(EVENT_HEADER),
        delivery_header=(
            request.headers.get(DELIVERY_HEADER)
            or request.headers.get("X-Gitlab-Event-Uuid")
            or request.headers.get("X-Gitlab-Delivery")
        ),
        config=config,
    )
    if status != HTTPStatus.OK:
        raise HTTPException(status_code=status.value, detail=summary)
    request_data = summary.pop("_request_data", None)
    if agent_prompt:
        runner_fn = schedule_agent_prompt
        if runner_fn is None:
            from src.webhooks.agent_runner import schedule_agent_prompt as runner_fn
        try:
            summary["run_ref"] = await run_in_threadpool(
                runner_fn,
                agent_prompt,
                work_item=work_item_reference_from_summary(summary),
                event_type=summary.get("event_type"),
                capture=summary.get("captured"),
                delivery_id=summary.get("delivery_id"),
                request_data=request_data,
            )
        except RuntimeCapacityError:
            raise HTTPException(status_code=429, detail={"status": "capacity_exhausted"}, headers={"Retry-After": "5"}) from None
        except Exception:
            logger.exception("STLC runtime submission failed")
            raise HTTPException(
                status_code=503, detail={"status": "submission_failed"}
            ) from None
    response_data = dict(summary)
    response_data["summary"] = summary
    if summary.get("agent_dispatched"):
        response_data["status"] = "accepted"
    return response_data


def create_handler(config: WebhookConfig):
    from http.server import BaseHTTPRequestHandler

    class GitLabWebhookHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status": "healthy"}')

        def do_POST(self) -> None:
            try:
                content_length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                self.send_error(400, "Invalid Content-Length")
                return
            if content_length < 0 or content_length > config.max_payload_bytes:
                self.send_error(413, "Payload exceeds configured limit")
                return
            raw = self.rfile.read(content_length)
            status, summary, prompt = process_webhook_request(
                raw,
                secret_header=self.headers.get(SECRET_HEADER),
                event_header=self.headers.get(EVENT_HEADER),
                delivery_header=self.headers.get(DELIVERY_HEADER),
                config=config,
            )
            request_data = summary.pop("_request_data", None)
            if prompt:
                runner_fn = schedule_agent_prompt
                if runner_fn is None:
                    from src.webhooks.agent_runner import schedule_agent_prompt as runner_fn
                try:
                    summary["run_ref"] = runner_fn(
                        prompt,
                        work_item=work_item_reference_from_summary(summary),
                        event_type=summary.get("event_type"),
                        capture=summary.get("captured"),
                        delivery_id=summary.get("delivery_id"),
                        request_data=request_data,
                    )
                except RuntimeCapacityError:
                    status = HTTPStatus.TOO_MANY_REQUESTS
                    summary["status"] = "capacity_exhausted"
                except Exception:
                    logger.exception("STLC runtime submission failed")
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"status": "submission_failed"}')
                    return
            self.send_response(status.value)
            if status == HTTPStatus.TOO_MANY_REQUESTS:
                self.send_header("Retry-After", "5")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(summary).encode("utf-8"))

    return GitLabWebhookHandler


def run_webhook_server(config: WebhookConfig | None = None) -> None:
    main()


def main() -> None:
    from src.api import main as run_api

    run_api()


if __name__ == "__main__":
    main()


__all__ = [
    "GitLabEventAdapter",
    "WebhookConfig",
    "AgentIdentity",
    "build_agent_prompt",
    "build_webhook_summary",
    "classify_event",
    "create_handler",
    "detect_assigned_to_agent_event",
    "detect_comment_mention_event",
    "get_webhook_config",
    "is_event_by_agent",
    "main",
    "normalize_event",
    "process_webhook_request",
    "router",
    "run_webhook_server",
    "verify_webhook_token",
    "work_item_reference_from_summary",
]
