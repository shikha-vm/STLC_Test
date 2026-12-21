"""Jira integration capability adapters."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

from src.integrations.contracts import (
    AgentStatus,
    IntegrationAdapterNotImplemented,
)
from src.integrations.factories import AdapterFactoryContext, ProviderRegistration
from src.integrations.models import (
    Capability,
    EventTrigger,
    ExternalId,
    ExternalReference,
    IntegrationEvent,
    RepositoryReference,
    WorkItemContext,
)
from src.integrations.tool_names import TEST_TOOL_NAMES, WORK_TOOL_NAMES
from src.security import actor_identifiers
from src.tools.jira import JiraClient

logger = logging.getLogger(__name__)

PROVIDER = "jira"
_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_REPOSITORY_PART_RE = re.compile(r"[A-Za-z0-9_.-]+\Z")


class JiraWorkTrackingAdapter:
    provider = PROVIDER
    capabilities: FrozenSet[Capability] = frozenset(
        {
            Capability.WORK_ITEMS_READ,
            Capability.WORK_ITEMS_WRITE,
            Capability.WORK_COMMENTS,
            Capability.WORK_ATTACHMENTS,
            Capability.WORK_ITERATIONS,
        }
    )

    def __init__(self, client: JiraClient, *, connection_id: str) -> None:
        self.client = client
        self.connection_id = connection_id

    def make_tools(self, *, read_only: bool = False) -> Dict[str, Any]:
        tools = self.client.make_tools(read_only=read_only)
        return {name: value for name, value in tools.items() if name in WORK_TOOL_NAMES}

    def get_work_item_context(self, work_item_id: str) -> WorkItemContext:
        issue = self.client.get_issue(
            work_item_id,
            include_comments=True,
            comments_top=100,
            max_field_chars=None,
            max_comment_chars=None,
        )
        body = str(issue.get("body") or "")
        comments = tuple(
            str(comment.get("text") or "") for comment in (issue.get("comments") or [])
        )
        urls = tuple(
            dict.fromkeys(
                match.group(0).rstrip(".,;:!?)]}")
                for text in (body, *comments)
                for match in _URL_RE.finditer(text)
            )
        )
        return WorkItemContext(
            reference=ExternalReference(
                provider=self.provider,
                connection_id=self.connection_id,
                kind="work_item",
                external_id=str(issue.get("key") or issue.get("id") or work_item_id),
                namespace=str(issue.get("key", "")).split("-")[0] if "-" in str(issue.get("key", "")) else None,
                url=str(issue.get("url") or "") or None,
            ),
            title=str(issue.get("title") or "") or None,
            text=(body,),
            comments=comments,
            relation_urls=urls,
            metadata={
                "key": issue.get("key"),
                "state": issue.get("state"),
                "type": issue.get("type"),
                "tags": issue.get("tags"),
                "comment_records": issue.get("comments") or [],
            },
        )

    def extract_work_item_images(
        self,
        work_item_id: str,
        output_path: str,
        *,
        overwrite: bool,
    ) -> Dict[str, Any]:
        return self.client.extract_images(work_item_id, output_path)

    def set_agent_status(self, work_item_id: str, status: AgentStatus) -> None:
        status_field = (os.getenv("JIRA_AGENT_STATUS_FIELD") or "labels").strip()
        self.client.workitem_set_agent_status(
            work_item_id,
            status,
            field_ref_name=status_field,
        )

    def activate_if_new(self, work_item_id: str) -> None:
        issue = self.client.get_issue(work_item_id, include_comments=False)
        current_state = str(issue.get("state") or "").lower()
        if current_state in {"to do", "new", "open", "backlog"}:
            try:
                self.client.transition_issue(work_item_id, "In Progress")
            except Exception:
                logger.warning("Could not auto-transition Jira issue %s to In Progress", work_item_id)

    def attach_file(self, work_item_id: str, file_path: Path, *, comment: str) -> None:
        self.client.add_attachment(work_item_id, str(file_path))
        if comment:
            self.client.add_comment(work_item_id, comment)

    def prompt_context(self) -> str:
        unique_name = (os.getenv("JIRA_AGENT_UNIQUE_NAME") or os.getenv("JIRA_USER_EMAIL") or "").strip()
        display_name = (os.getenv("JIRA_AGENT_DISPLAY_NAME") or "").strip()
        lines = [
            "Work-tracking comment format: Markdown with ordinary newlines; do not use HTML tags.",
            "Configured work-tracking identity:",
            "- Provider: Jira",
        ]
        if unique_name:
            lines.append(f"- Email/Username: {unique_name}")
        if display_name:
            lines.append(f"- Display Name: {display_name}")
        lines.append("- Do not @-mention this automation identity in comments; self-mentions can retrigger webhook routing.")
        return "\n".join(lines)


class JiraSourceControlAdapter:
    provider = PROVIDER
    capabilities: FrozenSet[Capability] = frozenset(
        {
            Capability.SOURCE_REPOSITORIES,
        }
    )

    def __init__(
        self,
        client: JiraClient,
        *,
        connection_id: str,
        allowed_repositories: Optional[List[str]] = None,
    ) -> None:
        self.client = client
        self.connection_id = connection_id
        configured = (
            allowed_repositories
            if allowed_repositories is not None
            else (os.getenv("JIRA_SOURCE_REPOSITORIES") or "").split(",")
        )
        self.allowed_repositories = frozenset(
            value.strip().lower() for value in configured if value.strip()
        )
        if not self.allowed_repositories:
            raise ValueError(
                "Jira source discovery requires JIRA_SOURCE_REPOSITORIES; "
                "select a Git host source adapter for authenticated discovery and publication"
            )

    def discover_repositories(
        self, work_item: WorkItemContext
    ) -> List[RepositoryReference]:
        candidates: List[RepositoryReference] = []
        for provenance, values in (
            ("structured_relation", work_item.relation_urls),
            ("work_item_url", work_item.text),
            ("comment_url", work_item.comments),
        ):
            for value in values:
                for match in _URL_RE.finditer(value):
                    url = match.group(0).rstrip(".,;:!?)]}")
                    candidate = self._repository_from_url(url, provenance, value)
                    if candidate is not None:
                        candidates.append(candidate)

        seen = set()
        unique: List[RepositoryReference] = []
        for c in candidates:
            key = (c.provider, c.repository_id.lower(), c.branch.lower())
            if key not in seen:
                seen.add(key)
                unique.append(c)
        return unique

    def _repository_from_url(
        self, url: str, provenance: str, evidence: str
    ) -> Optional[RepositoryReference]:
        """Only accept explicit repository links with a branch; Jira cannot verify Git remotes."""
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.username or parsed.password:
            return None
        host = (parsed.hostname or "").lower()
        parts = [unquote(part) for part in parsed.path.split("/") if part]
        query = parse_qs(parsed.query)
        branch = next((v for key in ("branch", "ref") for v in query.get(key, []) if v), None)
        provider = ""
        owner = repo = ""
        if host == "github.com" and len(parts) >= 2:
            provider, owner, repo = "github", parts[0], parts[1].removesuffix(".git")
            if len(parts) >= 3:
                if parts[2] != "tree" or len(parts) < 4:
                    return None
                branch = branch or "/".join(parts[3:])
        elif host == "gitlab.com" and len(parts) >= 2:
            provider = "gitlab"
            path = parts.index("-") if "-" in parts else len(parts)
            if path < 2 or (path < len(parts) and (parts[path + 1 : path + 2] != ["tree"] or len(parts) < path + 3)):
                return None
            owner, repo = "/".join(parts[: path - 1]), parts[path - 1].removesuffix(".git")
            if path < len(parts):
                branch = branch or "/".join(parts[path + 2 :])
        elif host == "bitbucket.org" and len(parts) >= 2:
            provider, owner, repo = "bitbucket", parts[0], parts[1].removesuffix(".git")
            if len(parts) >= 3:
                if parts[2] != "src" or len(parts) < 4:
                    return None
                branch = branch or parts[3]
        elif host == "dev.azure.com" and len(parts) >= 4 and parts[2] == "_git":
            provider, owner, repo = "azure_devops", f"{parts[0]}/{parts[1]}", parts[3]
            if len(parts) != 4:
                return None
            version = next(iter(query.get("version", [])), "")
            if version.startswith("GB"):
                branch = branch or version[2:]
        if not provider or not branch or not all(
            _REPOSITORY_PART_RE.fullmatch(part) for part in (*owner.split("/"), repo)
        ) or not re.fullmatch(r"[A-Za-z0-9._/-]+", branch):
            return None
        if f"{provider}:{owner}/{repo}".lower() not in self.allowed_repositories:
            return None
        clone_url = f"https://{host}/" + (
            f"{parts[0]}/{parts[1]}/_git/{repo}"
            if provider == "azure_devops"
            else f"{owner}/{repo}.git"
        )
        return RepositoryReference(
            provider=provider,
            connection_id=self.connection_id,
            repository_id=f"{owner}/{repo}",
            name=repo,
            project=owner,
            branch=branch,
            default_branch="",
            clone_url=clone_url,
            provenance=provenance,
            evidence=evidence[:300],
        )

    def git_auth_environment(self) -> Mapping[str, str]:
        return {}

    def find_active_change_request(
        self,
        repository: RepositoryReference,
        *,
        source_branch: str,
        target_branch: str,
    ) -> Optional[Dict[str, Any]]:
        return None

    def set_change_request_draft(
        self,
        repository: RepositoryReference,
        *,
        change_request_id: ExternalId,
        is_draft: bool,
    ) -> Dict[str, Any]:
        raise IntegrationAdapterNotImplemented("Jira does not directly host Git pull requests")

    def create_change_request(
        self,
        repository: RepositoryReference,
        *,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
        work_item: ExternalReference,
        is_draft: bool,
    ) -> Dict[str, Any]:
        raise IntegrationAdapterNotImplemented("Jira does not directly host Git pull requests")


class JiraTestManagementAdapter:
    provider = PROVIDER
    capabilities: FrozenSet[Capability] = frozenset(
        {
            Capability.TEST_PLANS,
            Capability.TEST_CASES,
            Capability.TEST_RUNS,
            Capability.TEST_EVIDENCE,
        }
    )

    def __init__(self, client: JiraClient, *, connection_id: str) -> None:
        self.client = client
        self.connection_id = connection_id

    def make_tools(self, *, read_only: bool = False) -> Dict[str, Any]:
        tools = self.client.make_tools(read_only=read_only)
        return {name: value for name, value in tools.items() if name in TEST_TOOL_NAMES}


class JiraEventAdapter:
    provider = PROVIDER

    def __init__(self, *, connection_id: str = "jira-events", config: Any = None) -> None:
        self.connection_id = connection_id
        self.config = config

    def normalize(self, payload: Dict[str, Any]) -> IntegrationEvent:
        from src.webhooks.jira_webhook import (
            ASSIGNMENT_EVENT,
            COMMENT_MENTION_EVENT,
            WebhookConfig,
            classify_jira_event,
            jira_delivery_id,
        )

        event_name = str(payload.get("webhookEvent") or payload.get("event") or "")
        issue = payload.get("issue") or {}
        issue_key = str(issue.get("key") or "")
        if not issue_key:
            match = re.search(
                r"/issue/([A-Za-z][A-Za-z0-9_]*-\d+)(?:[/?#]|$)",
                str(issue.get("self") or ""),
            )
            if match:
                issue_key = match.group(1).upper()
        issue_id = str(issue.get("id") or "")
        fields = issue.get("fields") or {}
        project = fields.get("project") or {}
        project_key = str(project.get("key") or project.get("name") or "")

        config = self.config if isinstance(self.config, WebhookConfig) else WebhookConfig.from_env()
        captured = classify_jira_event(payload, config)
        triggers = set()
        if captured[ASSIGNMENT_EVENT]:
            triggers.add(EventTrigger.WORK_ITEM_ASSIGNED)
        if captured[COMMENT_MENTION_EVENT]:
            triggers.add(EventTrigger.COMMENT_MENTIONED)

        comment_obj = payload.get("comment") or {}
        from src.tools.jira import adf_to_text

        comment_body = adf_to_text(comment_obj.get("body"))

        subject = None
        if issue_key or issue_id:
            subject = ExternalReference(
                provider=config.settings.work_tracking_provider,
                connection_id=config.settings.work_tracking_connection,
                kind="work_item",
                external_id=issue_key or issue_id,
                namespace=project_key or None,
                url=str(issue.get("self") or "") or None,
            )

        return IntegrationEvent(
            provider=self.provider,
            connection_id=self.connection_id,
            event_type=event_name,
            subject=subject,
            project=project_key or None,
            triggers=frozenset(triggers),
            delivery_id=jira_delivery_id(payload),
            comment=comment_body or None,
            raw_metadata={"webhookEvent": event_name},
            actor_ids=actor_identifiers(payload.get("user") or comment_obj.get("updateAuthor") or comment_obj.get("author")),
        )


def _client_for_context(context: AdapterFactoryContext) -> JiraClient:
    state = context.provider_state.setdefault(PROVIDER, {})
    existing = state.get("client")
    if existing is not None:
        return existing

    base_url = (os.getenv("JIRA_BASE_URL") or os.getenv("JIRA_SITE_URL") or "").strip()
    email = (os.getenv("JIRA_USER_EMAIL") or os.getenv("JIRA_EMAIL") or "").strip()
    token = (os.getenv("JIRA_API_TOKEN") or os.getenv("JIRA_TOKEN") or "").strip()

    if not base_url:
        raise ValueError("Jira integration requires JIRA_BASE_URL or JIRA_SITE_URL")
    if not email:
        raise ValueError("Jira integration requires JIRA_USER_EMAIL or JIRA_EMAIL")
    if not token:
        raise ValueError("Jira integration requires JIRA_API_TOKEN or JIRA_TOKEN")

    client = JiraClient(
        base_url=base_url,
        email=email,
        api_token=token,
        path_resolve_anchor=context.base_path,
    )
    state["client"] = client
    return client


def build_work_tracking_adapter(
    context: AdapterFactoryContext,
    connection_id: str,
) -> JiraWorkTrackingAdapter:
    client = _client_for_context(context)
    return JiraWorkTrackingAdapter(client, connection_id=connection_id)


def build_source_control_adapter(
    context: AdapterFactoryContext,
    connection_id: str,
) -> JiraSourceControlAdapter:
    client = _client_for_context(context)
    return JiraSourceControlAdapter(client, connection_id=connection_id)


def build_test_management_adapter(
    context: AdapterFactoryContext,
    connection_id: str,
) -> JiraTestManagementAdapter:
    client = _client_for_context(context)
    return JiraTestManagementAdapter(client, connection_id=connection_id)


def build_event_adapter(connection_id: str, config: Any) -> JiraEventAdapter:
    return JiraEventAdapter(connection_id=connection_id, config=config)


REGISTRATION = ProviderRegistration(
    provider=PROVIDER,
    work_tracking=build_work_tracking_adapter,
    source_control=build_source_control_adapter,
    test_management=build_test_management_adapter,
    event=build_event_adapter,
)

__all__ = [
    "REGISTRATION",
    "JiraEventAdapter",
    "JiraSourceControlAdapter",
    "JiraTestManagementAdapter",
    "JiraWorkTrackingAdapter",
]
