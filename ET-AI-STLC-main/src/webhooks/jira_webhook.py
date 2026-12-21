from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, Dict, FrozenSet, Optional, Tuple

from fastapi import APIRouter, Header, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from src.tools.jira import adf_to_text
from src.integrations.config import IntegrationSettings
from src.integrations.models import EventTrigger, ExternalReference
from src.webhooks.agent_runner import schedule_agent_prompt
from src.security import EventAuthorizationError
from src.runtime import RuntimeCapacityError

ASSIGNMENT_EVENT = "assigned_to_work_item"
COMMENT_MENTION_EVENT = "mentioned_in_comment"
DEFAULT_PATH = "/webhooks/jira"
DEFAULT_MAX_PAYLOAD_BYTES = 1024 * 1024
SIGNATURE_HEADER = "X-Hub-Signature"
SECRET_HEADER = "X-Hub-Signature"
logger = logging.getLogger(__name__)


def jira_delivery_id(payload: Dict[str, Any]) -> str:
    """Fingerprint an event: timestamps and issue IDs are not delivery IDs.

    Include the full payload so distinct changelogs/comments remain distinct,
    even when their normalized prompts would otherwise be identical.
    """
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def verify_jira_webhook_signature(
    *, payload: bytes, signature_header: str | None, secret: str
) -> bool:
    clean_secret = (secret or "").strip()
    clean_header = (signature_header or "").strip()
    if not clean_secret or not clean_header:
        return False

    if clean_header.startswith("sha256="):
        received = clean_header.removeprefix("sha256=").strip().lower()
        if len(received) == 64:
            expected = hmac.new(
                clean_secret.encode("utf-8"), payload, hashlib.sha256
            ).hexdigest()
            if hmac.compare_digest(expected, received):
                return True
    elif len(clean_header) == 64 and all(c in "0123456789abcdefABCDEF" for c in clean_header):
        expected = hmac.new(
            clean_secret.encode("utf-8"), payload, hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected, clean_header.lower())

    return False


@dataclass(frozen=True)
class AgentIdentity:
    """
    Values normalized for comparison (unique/display: lowercased stripped strings; ids: stripped lower).
    """
    unique_names: FrozenSet[str] = frozenset()
    display_names: FrozenSet[str] = frozenset()
    ids: FrozenSet[str] = frozenset()

    def is_configured(self) -> bool:
        return bool(self.unique_names or self.display_names or self.ids)


def _parse_csv_lower_set(raw: Optional[str]) -> FrozenSet[str]:
    if not raw or not str(raw).strip():
        return frozenset()
    parts = [p.strip().lower() for p in str(raw).split(",") if p.strip()]
    return frozenset(parts)


def agent_identity_from_env() -> AgentIdentity:
    unique = os.getenv("JIRA_AGENT_IDENTITY_UNIQUE_NAMES", "").strip()
    if not unique:
        unique = os.getenv("JIRA_AGENT_UNIQUE_NAME", "").strip()
    display = os.getenv("JIRA_AGENT_IDENTITY_DISPLAY_NAMES", "").strip()
    if not display:
        display = os.getenv("JIRA_AGENT_DISPLAY_NAME", "").strip()
    ids_raw = os.getenv("JIRA_AGENT_IDENTITY_IDS", "").strip()
    return AgentIdentity(
        unique_names=_parse_csv_lower_set(unique),
        display_names=_parse_csv_lower_set(display),
        ids=_parse_csv_lower_set(ids_raw),
    )


def _normalize_mention_handle(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    handle = value.strip()
    if not handle:
        return None
    return handle if handle.startswith("@") else f"@{handle}"

def _extract_mentions_from_payload(payload: Dict[str, Any]) -> list[Dict[str, str]]:
    comment_obj = payload.get("comment")
    if not isinstance(comment_obj, dict):
        return []
    body = comment_obj.get("body")
    if not isinstance(body, dict):
        return []
    mentions: list[Dict[str, str]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, dict):
            if node.get("type") == "mention":
                attrs = node.get("attrs")
                if isinstance(attrs, dict):
                    mentions.append(attrs)
            content = node.get("content")
            if content:
                _walk(content)

    _walk(body)
    return mentions

def _extract_comment_text(payload: Dict[str, Any]) -> str:
    comment_obj = payload.get("comment")
    if not isinstance(comment_obj, dict):
        return ""
    body = comment_obj.get("body")
    if isinstance(body, str):
        return body.strip()
    if isinstance(body, dict):
        return adf_to_text(body).strip()
    return ""

def assignee_matches_agent(assignee: Any, identity: AgentIdentity) -> bool:
    if not identity.is_configured() or not assignee:
        return False
    
    candidates = set()
    if isinstance(assignee, str):
        candidates.add(assignee.strip().lower())
    elif isinstance(assignee, dict):
        for key in ("accountId", "emailAddress", "displayName", "name"):
            v = assignee.get(key)
            if isinstance(v, str) and v.strip():
                candidates.add(v.strip().lower())
                
    if not candidates:
        return False
        
    if identity.ids & candidates:
        return True
    if identity.unique_names & candidates:
        return True
    if identity.display_names & candidates:
        return True
    for u in identity.unique_names:
        if any(u and u in c for c in candidates):
            return True
    return False


def detect_assigned_to_agent_event(payload: Dict[str, Any], identity: AgentIdentity) -> bool:
    event_type = payload.get("webhookEvent")
    if event_type not in {"jira:issue_updated", "jira:issue_created"}:
        return False
        
    issue = payload.get("issue")
    if not isinstance(issue, dict):
        return False
        
    fields = issue.get("fields") or {}
    assignee = fields.get("assignee")
    
    changelog = payload.get("changelog", {})
    items = changelog.get("items", []) or []
    assignee_changed = False
    for item in items:
        if item.get("field") == "assignee":
            assignee_changed = True
            break
            
    if event_type == "jira:issue_created" or assignee_changed:
        return assignee_matches_agent(assignee, identity)
    return False


def detect_comment_mention_event(
    payload: Dict[str, Any],
    mention_handle: Optional[str],
    identity: Optional[AgentIdentity] = None,
) -> bool:
    event_type = payload.get("webhookEvent")
    if event_type not in {"comment_created", "comment_updated"}:
        return False

    raw_handle = mention_handle.strip().lstrip("@").lower() if mention_handle else None
    at_handle = f"@{raw_handle}" if raw_handle else None
    identity_ids = {i.lower() for i in identity.ids} if identity else set()
    identity_names = {u.lower() for u in (identity.unique_names | identity.display_names)} if identity else set()

    for m in _extract_mentions_from_payload(payload):
        m_id = str(m.get("id") or "").strip().lower()
        m_text = str(m.get("text") or "").strip().lower()
        m_text_clean = m_text.lstrip("@")
        if raw_handle and (m_text_clean == raw_handle or m_text == at_handle or m_id == raw_handle):
            return True
        if identity_ids and m_id in identity_ids:
            return True
        if identity_names and (m_text_clean in identity_names or m_text in identity_names):
            return True

    comment = _extract_comment_text(payload)
    if not comment:
        return False

    if mention_handle:
        handle = re.escape(mention_handle)
        if re.search(rf"(?<![A-Za-z0-9_-]){handle}(?![A-Za-z0-9_-])", comment, re.IGNORECASE):
            return True

    if identity and identity.ids:
        for ident_id in identity.ids:
            ident_escaped = re.escape(ident_id)
            if re.search(rf"(?<![A-Za-z0-9_-]){ident_escaped}(?![A-Za-z0-9_-])", comment, re.IGNORECASE):
                return True

    return False


def is_event_by_agent(payload: Dict[str, Any], identity: AgentIdentity) -> bool:
    if not identity.is_configured():
        return False
    actor = payload.get("user")
    if not actor:
        comment = payload.get("comment")
        if isinstance(comment, dict):
            actor = comment.get("author") or comment.get("updateAuthor")
    if not actor:
        return False
    return assignee_matches_agent(actor, identity)


def classify_jira_event(payload: Dict[str, Any], config: WebhookConfig) -> Dict[str, Any]:
    if is_event_by_agent(payload, config.agent_identity):
        return {
            ASSIGNMENT_EVENT: False,
            COMMENT_MENTION_EVENT: False,
            "matched": False,
        }
        
    assignment = detect_assigned_to_agent_event(payload, config.agent_identity)
    mention = detect_comment_mention_event(
        payload,
        mention_handle=config.mention_handle,
        identity=config.agent_identity,
    )
    return {
        ASSIGNMENT_EVENT: assignment,
        COMMENT_MENTION_EVENT: mention,
        "matched": assignment or mention,
    }


def _extract_project_name(payload: Dict[str, Any]) -> Optional[str]:
    issue = payload.get("issue") or {}
    fields = issue.get("fields") or {}
    project = fields.get("project") or {}
    return project.get("name") or project.get("key")


def build_jira_webhook_summary(
    payload: Dict[str, Any],
    config: WebhookConfig,
) -> Tuple[Dict[str, Any], Optional[str]]:
    from src.integrations.registry import build_event_adapter
    from src.webhooks.prompts import build_agent_prompt, event_request_data

    event = build_event_adapter(config.settings, config).normalize(payload)
    capture = {
        ASSIGNMENT_EVENT: EventTrigger.WORK_ITEM_ASSIGNED in event.triggers,
        COMMENT_MENTION_EVENT: EventTrigger.COMMENT_MENTIONED in event.triggers,
    }
    key = event.subject.external_id if event.subject else None
    summary: Dict[str, Any] = {
        "status": "ok",
        "event_type": event.event_type,
        "work_item_id": key,  
        "project_name": _extract_project_name(payload),
        "captured": {
            ASSIGNMENT_EVENT: capture[ASSIGNMENT_EVENT],
            COMMENT_MENTION_EVENT: capture[COMMENT_MENTION_EVENT],
        },
        "matched": event.matched,
        "agent_identity_configured": config.agent_identity.is_configured(),
        "mention_handle_configured": bool(config.mention_handle),
    }
    dispatched = event.matched
    summary["agent_dispatched"] = dispatched
    if event.subject:
        summary["work_item_reference"] = {
            "provider": event.subject.provider,
            "connection_id": event.subject.connection_id,
            "kind": event.subject.kind,
            "external_id": event.subject.external_id,
            "namespace": event.subject.namespace,
            "url": event.subject.url,
        }
    prompt: Optional[str] = None
    if dispatched:
        prompt = build_agent_prompt(event)
        summary["_request_data"] = event_request_data(event)
        summary["agent_prompt_chars"] = len(prompt)
    return summary, prompt


def work_item_reference_from_summary(
    summary: Dict[str, Any],
    connection_id: Optional[str] = None,
) -> Optional[ExternalReference]:
    value = summary.get("work_item_reference")
    if isinstance(value, dict):
        ref = ExternalReference(**value)
        if connection_id and ref.connection_id != connection_id:
            return ExternalReference(
                provider=ref.provider,
                connection_id=connection_id,
                kind=ref.kind,
                external_id=ref.external_id,
                namespace=ref.namespace,
                url=ref.url,
            )
        return ref
    key = summary.get("work_item_id")
    if not key:
        return None
    project = summary.get("project_name")
    return ExternalReference(
        provider="jira",
        connection_id=connection_id or "jira-work",
        kind="work_item",
        external_id=str(key),
        namespace=str(project) if project else None,
    )


@dataclass(frozen=True)
class WebhookConfig:
    shared_secret: Optional[str] = None
    mention_handle: Optional[str] = None
    agent_identity: AgentIdentity = field(default_factory=AgentIdentity)
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES
    connection_id: str = "jira-events"
    settings: IntegrationSettings = field(default_factory=IntegrationSettings)

    @classmethod
    def from_env(cls) -> WebhookConfig:
        integration_settings = IntegrationSettings.from_env()
        shared_secret = os.getenv("JIRA_WEBHOOK_SHARED_SECRET", "").strip() or None
        mention_handle = _normalize_mention_handle(os.getenv("JIRA_WEBHOOK_MENTION_HANDLE"))
        max_payload_raw = os.getenv("JIRA_WEBHOOK_MAX_PAYLOAD_BYTES", str(DEFAULT_MAX_PAYLOAD_BYTES)).strip()

        try:
            max_payload_bytes = int(max_payload_raw)
        except ValueError as exc:
            raise ValueError("JIRA_WEBHOOK_MAX_PAYLOAD_BYTES must be an integer") from exc
        if max_payload_bytes <= 0:
            raise ValueError("JIRA_WEBHOOK_MAX_PAYLOAD_BYTES must be > 0")

        return cls(
            shared_secret=shared_secret,
            mention_handle=mention_handle,
            agent_identity=agent_identity_from_env(),
            max_payload_bytes=max_payload_bytes,
            connection_id=integration_settings.event_connection,
            settings=integration_settings,
        )


def get_webhook_config() -> WebhookConfig:
    return WebhookConfig.from_env()


router = APIRouter()


@router.get(DEFAULT_PATH)
async def jira_webhook_health() -> dict[str, Any]:
    return {
        "status": "healthy",
        "path": DEFAULT_PATH,
        "captures": [ASSIGNMENT_EVENT, COMMENT_MENTION_EVENT],
    }


@router.post(DEFAULT_PATH)
async def jira_webhook_ingress(
    request: Request,
    x_hub_signature: str | None = Header(default=None, alias=SIGNATURE_HEADER),
) -> dict[str, Any]:
    config = get_webhook_config()
    raw = await request.body()
    if not config.shared_secret:
        raise HTTPException(
            status_code=503, detail={"status": "webhook_secret_missing"}
        )

    if not raw:
        raise HTTPException(status_code=400, detail={"status": "empty_body"})
    if len(raw) > config.max_payload_bytes:
        raise HTTPException(status_code=413, detail={"status": "payload_too_large"})

    sig = x_hub_signature
    if not verify_jira_webhook_signature(
        payload=raw, signature_header=sig, secret=config.shared_secret
    ):
        raise HTTPException(status_code=401, detail={"status": "unauthorized"})

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail={"status": "invalid_json"}) from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail={"status": "invalid_payload"})

    try:
        summary, agent_prompt = build_jira_webhook_summary(payload, config)
    except EventAuthorizationError:
        raise HTTPException(status_code=403, detail={"status": "trigger_not_authorized"}) from None

    request_data = summary.pop("_request_data", None)
    if agent_prompt:
        try:
            summary["run_ref"] = await run_in_threadpool(
                schedule_agent_prompt,
                agent_prompt,
                work_item=work_item_reference_from_summary(summary),
                event_type=summary.get("event_type"),
                capture=summary.get("captured"),
                delivery_id=jira_delivery_id(payload),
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
    "AgentIdentity",
    "SECRET_HEADER",
    "SIGNATURE_HEADER",
    "WebhookConfig",
    "agent_identity_from_env",
    "assignee_matches_agent",
    "build_jira_webhook_summary",
    "classify_jira_event",
    "detect_assigned_to_agent_event",
    "detect_comment_mention_event",
    "get_webhook_config",
    "is_event_by_agent",
    "main",
    "router",
    "verify_jira_webhook_signature",
    "work_item_reference_from_summary",
]
