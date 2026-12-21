"""
Azure DevOps event adapter: verify, classify, normalize, and dispatch Service Hook events.

Detects (agent-specific; requires configuration):

  1) Work item **assigned to this agent** — ``System.AssignedTo`` new value must match
     ``ADO_AGENT_IDENTITY_*`` (unique name / display name / id), not merely any assignment change.

  2) **This agent mentioned in a comment** — comment text must contain
     ``ADO_WEBHOOK_MENTION_HANDLE`` (e.g. ``@MyBot``). Generic ``@user`` mentions never <event-trigger>
     unless that handle is configured and matched.

When a rule matches, builds a provider-neutral prompt and runs the configured supervisor
through the shared FastAPI service.
"""

from __future__ import annotations

import json
import hmac
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Optional, Tuple

from fastapi import APIRouter, Header, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from src.integrations.config import AZURE_DEVOPS, IntegrationSettings
from src.integrations.contracts import IntegrationAdapterNotImplemented
from src.integrations.models import EventTrigger, ExternalReference, IntegrationEvent
from src.webhooks.agent_runner import schedule_agent_prompt
from src.security import actor_identifiers, EventAuthorizationError
from src.runtime import RuntimeCapacityError

ASSIGNMENT_EVENT = EventTrigger.WORK_ITEM_ASSIGNED.value
COMMENT_MENTION_EVENT = EventTrigger.COMMENT_MENTIONED.value
DEFAULT_PATH = "/webhooks/azure-devops"
DEFAULT_MAX_PAYLOAD_BYTES = 1024 * 1024  # 1MB
SECRET_HEADER = "X-ADO-Webhook-Secret"
MENTION_TOKEN_RE = re.compile(r"@<\s*([^>]+?)\s*>")
logger = logging.getLogger(__name__)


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
    """
    Load agent identity for assignment matching.

    Primary env vars (comma-separated lists allowed):

    - ``ADO_AGENT_IDENTITY_UNIQUE_NAMES``: UPN / email, e.g. ``bot@dev.azure.com``
    - ``ADO_AGENT_IDENTITY_DISPLAY_NAMES``: display name as in ADO
    - ``ADO_AGENT_IDENTITY_IDS``: identity GUID / id strings from the payload
    """
    unique = os.getenv("ADO_AGENT_IDENTITY_UNIQUE_NAMES", "").strip()
    display = os.getenv("ADO_AGENT_IDENTITY_DISPLAY_NAMES", "").strip()
    ids_raw = os.getenv("ADO_AGENT_IDENTITY_IDS", "").strip()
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


def _comment_history_text(resource: Dict[str, Any]) -> str:
    direct = resource.get("comment") or resource.get("text") or resource.get("message")
    if isinstance(direct, str) and direct.strip():
        return direct

    history = ((resource.get("revision") or {}).get("fields") or {}).get("System.History") or resource.get("fields", {}).get("System.History")
    if isinstance(history, dict):
        new_value = history.get("newValue")
        if isinstance(new_value, str):
            return new_value
    if isinstance(history, str):
        return history
    return ""


def _append_comment_text(out: list[str], value: Any) -> None:
    if isinstance(value, dict):
        for key in ("text", "markdown", "html"):
            candidate = value.get(key)
            if isinstance(candidate, str):
                text = candidate.strip()
                if text and text not in out:
                    out.append(text)
        return
    if isinstance(value, str):
        text = value.strip()
        if text and text not in out:
            out.append(text)


def _comment_text_candidates(payload: Dict[str, Any]) -> list[str]:
    out: list[str] = []
    resource = payload.get("resource") or {}
    if isinstance(resource, dict):
        _append_comment_text(out, resource.get("comment"))
        _append_comment_text(out, resource.get("text"))
        _append_comment_text(out, resource.get("message"))
        _append_comment_text(out, _comment_history_text(resource))
    _append_comment_text(out, payload.get("detailedMessage"))
    _append_comment_text(out, payload.get("message"))
    return out


def _mention_token_ids(text: str) -> set[str]:
    return {
        match.group(1).strip().lower()
        for match in MENTION_TOKEN_RE.finditer(text or "")
        if match.group(1).strip()
    }


def _changed_fields(resource: Dict[str, Any]) -> set[str]:
    fields = resource.get("fields")
    if not isinstance(fields, dict):
        return set()
    return {str(k).strip().lower() for k in fields.keys() if str(k).strip()}


def _get_field_case_insensitive(fields: Dict[str, Any], logical_name: str) -> Any:
    want = logical_name.strip().lower()
    for key, val in fields.items():
        if str(key).strip().lower() == want:
            return val
    return None


def _field_new_value(field_entry: Any) -> Any:
    if isinstance(field_entry, dict) and "newValue" in field_entry:
        return field_entry.get("newValue")
    return field_entry


def _assignee_identity_strings(value: Any) -> set[str]:
    """Strings derived from an AssignedTo payload for identity matching."""
    out: set[str] = set()
    if value is None:
        return out
    if isinstance(value, str):
        s = value.strip().lower()
        if s:
            out.add(s)
        return out
    if isinstance(value, dict):
        for key in ("uniqueName", "unique_name", "mail", "displayName", "display_name"):
            v = value.get(key)
            if isinstance(v, str) and v.strip():
                out.add(v.strip().lower())
        vid = value.get("id")
        if vid is not None and str(vid).strip():
            out.add(str(vid).strip().lower())
    return out


def assignee_matches_agent(new_assignee: Any, identity: AgentIdentity) -> bool:
    if not identity.is_configured():
        return False
    candidates = _assignee_identity_strings(new_assignee)
    logger.debug("Matching Azure assignee candidate count=%d", len(candidates))
    if not candidates:
        return False
    if identity.ids & candidates:
        return True
    if identity.unique_names & candidates:
        return True
    if identity.display_names & candidates:
        return True
    # Substring match on unique names (e.g. full UPN embedded in a formatted string)
    for u in identity.unique_names:
        if any(u and u in c for c in candidates):
            return True
    return False


def detect_assigned_to_agent_event(payload: Dict[str, Any], identity: AgentIdentity) -> bool:
    """
    True when the work item was updated so that **Assigned To** is now this agent (per ``identity``).
    """
    logger.debug("Classifying Azure assignment event type=%s", payload.get("eventType"))
    if not identity.is_configured():
        return False
    if payload.get("eventType") != "workitem.updated":
        logger.debug("Skipping non-assignment event type=%s", payload.get("eventType"))
        return False
    resource = payload.get("resource") or {}
    if "system.assignedto" not in _changed_fields(resource):
        logger.debug("Skipping work-item update without an assignment change")
        return False
    fields = resource.get("fields")
    if not isinstance(fields, dict):
        logger.debug("Skipping assignment event with missing fields object")
        return False
    raw = _get_field_case_insensitive(fields, "System.AssignedTo")
    new_val = _field_new_value(raw)
    return assignee_matches_agent(new_val, identity)


def detect_comment_mention_event(
    payload: Dict[str, Any],
    mention_handle: Optional[str],
    identity: Optional[AgentIdentity] = None,
) -> bool:
    """
    True when a ``workitem.commented`` event mentions this agent.

    Matches either:
    - a literal configured mention handle (for payloads that preserve ``@handle`` text), or
    - an Azure DevOps identity token like ``@<GUID>`` that matches ``AgentIdentity.ids``.
    """
    logger.debug("Classifying Azure comment event type=%s", payload.get("eventType"))
    identity_ids = identity.ids if identity else frozenset()
    if not mention_handle and not identity_ids:
        return False

    event_type = payload.get("eventType")
    if event_type != "workitem.commented":
        logger.debug("Skipping non-comment event type=%s", event_type)
        return False

    for comment in _comment_text_candidates(payload):
        lowered = comment.lower()
        if mention_handle and mention_handle.lower() in lowered:
            return True
        if identity_ids and _mention_token_ids(comment) & set(identity_ids):
            return True
    return False


def _event_author_matches_agent(payload: Dict[str, Any], identity: AgentIdentity) -> bool:
    resource = payload.get("resource")
    if not isinstance(resource, dict):
        return False

    fields = resource.get("fields")
    fields = fields if isinstance(fields, dict) else {}
    revision = resource.get("revision")
    revision_fields = revision.get("fields") if isinstance(revision, dict) else {}
    revision_fields = revision_fields if isinstance(revision_fields, dict) else {}

    if payload.get("eventType") == "workitem.commented":
        comment = resource.get("comment")
        comment_author = (
            (comment.get("createdBy") or comment.get("author"))
            if isinstance(comment, dict)
            else None
        )
        author_values = [
            comment_author,
            resource.get("createdBy"),
            resource.get("revisedBy"),
            resource.get("changedBy"),
            _field_new_value(_get_field_case_insensitive(fields, "System.ChangedBy")),
            _field_new_value(_get_field_case_insensitive(revision_fields, "System.ChangedBy")),
        ]
    else:
        author_values = [
            resource.get("revisedBy"),
            resource.get("changedBy"),
            _field_new_value(_get_field_case_insensitive(fields, "System.ChangedBy")),
            _field_new_value(_get_field_case_insensitive(revision_fields, "System.ChangedBy")),
        ]

    author_ids: set[str] = set()
    author_names: set[str] = set()
    for value in author_values:
        candidate_ids: set[str] = set()
        candidate_names: set[str] = set()
        if isinstance(value, dict):
            author_id = value.get("id")
            if author_id is not None and str(author_id).strip():
                candidate_ids.add(str(author_id).strip().lower())
            for key in ("uniqueName", "unique_name", "mail"):
                name = value.get(key)
                if isinstance(name, str) and name.strip():
                    candidate_names.add(name.strip().lower())
        elif isinstance(value, str) and value.strip():
            candidate_names.add(value.strip().lower())
        if candidate_ids or candidate_names:
            author_ids = candidate_ids
            author_names = candidate_names
            break

    return bool(identity.ids & author_ids or identity.unique_names & author_names)


def classify_event(payload: Dict[str, Any], config: "WebhookConfig") -> Dict[str, Any]:
    if config.agent_identity.is_configured() and _event_author_matches_agent(payload, config.agent_identity):
        logger.info("Dropping self-authored event")
        return {ASSIGNMENT_EVENT: False, COMMENT_MENTION_EVENT: False, "matched": False}
    assignment = detect_assigned_to_agent_event(payload, config.agent_identity)
    mention = detect_comment_mention_event(
        payload,
        mention_handle=config.mention_handle,
        identity=config.agent_identity,
    )
    logger.debug("Azure event classification assignment=%s mention=%s", assignment, mention)
    return {
        ASSIGNMENT_EVENT: assignment,
        COMMENT_MENTION_EVENT: mention,
        "matched": assignment or mention,
    }


def _extract_work_item_id(payload: Dict[str, Any]) -> Optional[int]:
    resource = payload.get("resource") or {}
    candidates = [
        resource.get("workItemId"),
        (resource.get("workItem") or {}).get("id"),
        (resource.get("revision") or {}).get("id"),
        (resource.get("revision") or {}).get("workItemId"),
        ((resource.get("_links") or {}).get("parent") or {}).get("href"),
        resource.get("url"),
        resource.get("id"),
    ]
    for value in candidates:
        if isinstance(value, str):
            match = re.search(r"/workitems?/(\d+)", value, flags=re.IGNORECASE)
            if match:
                return int(match.group(1))
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _extract_project_name(payload: Dict[str, Any]) -> Optional[str]:
    resource = payload.get("resource") or {}
    revision = resource.get("revision") or {}
    resource_project = resource.get("project") or {}
    containers = payload.get("resourceContainers") or {}
    container_project = containers.get("project") or {}
    candidates = [
        ((revision.get("fields") or {}).get("System.TeamProject") if isinstance(revision, dict) else None),
        resource_project.get("name") if isinstance(resource_project, dict) else None,
        resource_project.get("id") if isinstance(resource_project, dict) else None,
        container_project.get("name") if isinstance(container_project, dict) else None,
        container_project.get("id") if isinstance(container_project, dict) else None,
    ]
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def build_webhook_summary(
    payload: Dict[str, Any],
    config: "WebhookConfig",
) -> Tuple[Dict[str, Any], Optional[str]]:
    """
    Classify payload and build the HTTP response body. Returns ``(summary, agent_prompt)``.
    If the event matches and agent invocation is enabled, ``agent_prompt`` is non-None; callers
    submit it through ``schedule_agent_prompt`` before acknowledging acceptance.
    """
    from src.integrations.registry import build_event_adapter
    from src.webhooks.prompts import build_agent_prompt, event_request_data

    event = build_event_adapter(config.settings, config).normalize(payload)
    capture = {
        ASSIGNMENT_EVENT: EventTrigger.WORK_ITEM_ASSIGNED in event.triggers,
        COMMENT_MENTION_EVENT: EventTrigger.COMMENT_MENTIONED in event.triggers,
    }
    wi = int(event.subject.external_id) if event.subject is not None else None
    summary: Dict[str, Any] = {
        "status": "ok",
        "provider": event.provider,
        "connection_id": event.connection_id,
        "event_type": event.event_type,
        "work_item_id": wi,
        "project_name": event.project,
        "captured": {
            ASSIGNMENT_EVENT: capture[ASSIGNMENT_EVENT],
            COMMENT_MENTION_EVENT: capture[COMMENT_MENTION_EVENT],
        },
        "matched": event.matched,
        "agent_identity_configured": config.agent_identity.is_configured(),
        "mention_handle_configured": bool(config.mention_handle),
    }
    if event.subject is not None:
        summary["work_item_reference"] = {
            "provider": event.subject.provider,
            "connection_id": event.subject.connection_id,
            "kind": event.subject.kind,
            "external_id": event.subject.external_id,
            "namespace": event.subject.namespace,
            "url": event.subject.url,
        }
    dispatched = event.matched
    summary["agent_dispatched"] = dispatched
    prompt: Optional[str] = None
    if dispatched:
        prompt = build_agent_prompt(event)
        summary["_request_data"] = event_request_data(event)
        summary["agent_prompt_chars"] = len(prompt)
    logger.info(
        "Azure webhook classified event_type=%s work_item_id=%s matched=%s",
        event.event_type,
        wi,
        event.matched,
    )
    return summary, prompt


def work_item_reference_from_summary(summary: Dict[str, Any]) -> Optional[ExternalReference]:
    value = summary.get("work_item_reference")
    return ExternalReference(**value) if isinstance(value, dict) else None


@dataclass(frozen=True)
class WebhookConfig:
    shared_secret: Optional[str] = None
    mention_handle: Optional[str] = None
    agent_identity: AgentIdentity = field(default_factory=AgentIdentity)
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES
    connection_id: str = "azure-devops-events"
    settings: IntegrationSettings = field(default_factory=IntegrationSettings)

    @classmethod
    def from_env(cls) -> "WebhookConfig":
        integration_settings = IntegrationSettings.from_env()
        from src.integrations.registry import validate_integration_settings

        validate_integration_settings(integration_settings, include_event=True)
        if integration_settings.event_provider != AZURE_DEVOPS:
            raise IntegrationAdapterNotImplemented(
                "The Azure DevOps webhook entrypoint requires STLC_EVENT_PROVIDER=azure_devops"
            )
        shared_secret = os.getenv("ADO_WEBHOOK_SHARED_SECRET", "").strip() or None
        if not shared_secret:
            raise ValueError("ADO_WEBHOOK_SHARED_SECRET is required")
        mention_handle = _normalize_mention_handle(os.getenv("ADO_WEBHOOK_MENTION_HANDLE"))
        max_payload_raw = os.getenv("ADO_WEBHOOK_MAX_PAYLOAD_BYTES", str(DEFAULT_MAX_PAYLOAD_BYTES)).strip()

        try:
            max_payload_bytes = int(max_payload_raw)
        except ValueError as exc:
            raise ValueError("ADO_WEBHOOK_MAX_PAYLOAD_BYTES must be an integer") from exc
        if max_payload_bytes <= 0:
            raise ValueError("ADO_WEBHOOK_MAX_PAYLOAD_BYTES must be > 0")

        return cls(
            shared_secret=shared_secret,
            mention_handle=mention_handle,
            agent_identity=agent_identity_from_env(),
            max_payload_bytes=max_payload_bytes,
            connection_id=integration_settings.event_connection,
            settings=integration_settings,
        )


class AzureDevOpsEventAdapter:
    """Normalize Azure DevOps payloads without leaking their schema into the workflow core."""

    provider = AZURE_DEVOPS

    def __init__(self, config: WebhookConfig) -> None:
        self.config = config
        self.connection_id = config.connection_id

    def normalize(self, payload: Dict[str, Any]) -> IntegrationEvent:
        capture = classify_event(payload, self.config)
        work_item_id = _extract_work_item_id(payload)
        project = _extract_project_name(payload)
        subject = (
            ExternalReference(
                provider=self.config.settings.work_tracking_provider,
                connection_id=self.config.settings.work_tracking_connection,
                kind="work_item",
                external_id=str(work_item_id),
                namespace=project,
            )
            if work_item_id is not None
            else None
        )
        comments = _comment_text_candidates(payload)
        resource = payload.get("resource") or {}
        revision = resource.get("revision") or {}
        changed_by = (revision.get("fields") or {}).get("System.ChangedBy")
        if not changed_by:
            changed_by = _field_new_value((resource.get("fields") or {}).get("System.ChangedBy"))
        actor = resource.get("revisedBy") or resource.get("changedBy") or changed_by
        return IntegrationEvent(
            provider=self.provider,
            connection_id=self.connection_id,
            event_type=str(payload.get("eventType") or ""),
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
            delivery_id=str(payload.get("id") or payload.get("subscriptionId") or "") or None,
            comment=comments[0] if comments else None,
            raw_metadata={"subscription_id": payload.get("subscriptionId")},
            actor_ids=actor_identifiers(actor),
        )


def get_webhook_config() -> WebhookConfig:
    return WebhookConfig.from_env()


router = APIRouter()


@router.get(DEFAULT_PATH)
async def azure_devops_webhook_health() -> dict[str, Any]:
    return {
        "status": "healthy",
        "path": DEFAULT_PATH,
        "captures": [ASSIGNMENT_EVENT, COMMENT_MENTION_EVENT],
    }


@router.post(DEFAULT_PATH)
async def azure_devops_webhook(
    request: Request,
    x_ado_webhook_secret: str | None = Header(default=None, alias=SECRET_HEADER),
) -> dict[str, Any]:
    config = get_webhook_config()
    if not config.shared_secret:
        raise HTTPException(status_code=503, detail={"status": "webhook_secret_missing"})
    if not hmac.compare_digest((x_ado_webhook_secret or "").strip().encode(), config.shared_secret.encode()):
        raise HTTPException(status_code=401, detail={"status": "unauthorized"})

    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=400, detail={"status": "empty_body"})
    if len(raw) > config.max_payload_bytes:
        raise HTTPException(status_code=413, detail={"status": "payload_too_large"})

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(
            status_code=400, detail={"status": "invalid_json"}
        ) from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail={"status": "invalid_payload"})

    try:
        summary, agent_prompt = build_webhook_summary(payload, config)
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
                delivery_id=str(payload["id"]) if payload.get("id") else None,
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
