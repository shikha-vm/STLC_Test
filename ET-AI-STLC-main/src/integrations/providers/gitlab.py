"""GitLab implementations of the integration capability contracts."""

from __future__ import annotations

import base64
import html
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Mapping, Optional
from urllib.parse import unquote, urlparse

from src.integrations.contracts import AgentStatus
from src.integrations.factories import AdapterFactoryContext, ProviderRegistration
from src.integrations.models import (
    Capability,
    ExternalId,
    ExternalReference,
    RepositoryReference,
    WorkItemContext,
)
from src.integrations.tool_names import WORK_TOOL_NAMES
from src.integrations.stubs import NotImplementedTestManagementAdapter
from src.security import actor_identifiers, repository_allowed, require_repository_access
from src.tools.gitlab import GitLabClient

logger = logging.getLogger(__name__)

PROVIDER = "gitlab"

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_REPOSITORY_HINT_RE = re.compile(
    r"\b(?:repository|repo|project)\b\s*(?:is|=|:|named|at|in)?\s*"
    r"(?:\"(?P<double>[^\"\r\n]+)\"|'(?P<single>[^'\r\n]+)'|"
    r"`(?P<backtick>[^`\r\n]+)`|"
    r"(?P<bare>[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*))",
    re.IGNORECASE,
)
_BRANCH_HINT_RE = re.compile(
    r"\bbranch\s*(?:is|=|:|named)?\s*[`\"']?"
    r"(?P<branch>(?!(?:for|of|in|from|to)\b)[A-Za-z0-9][A-Za-z0-9._/-]*)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _GitLabRepoLocator:
    project_id_or_path: str
    branch: Optional[str]
    provenance: str
    evidence: Optional[str] = None


def _gitlab_repo_url_locator(raw_url: str, *, gitlab_host: str) -> Optional[_GitLabRepoLocator]:
    cleaned_url = (raw_url or "").strip().rstrip(")]>.,;\"'")
    if not cleaned_url:
        return None
    try:
        parsed = urlparse(cleaned_url)
    except Exception:
        return None

    if (parsed.hostname or "").lower() != gitlab_host.lower():
        return None
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return None
    path = parsed.path.strip("/")
    if not path:
        return None

    branch: Optional[str] = None
    if "/-/" in path:
        project_part, _, rest = path.partition("/-/")
        if rest.startswith("tree/"):
            branch = rest[len("tree/"):].strip("/") or None
        elif rest.startswith("commits/"):
            branch = rest[len("commits/"):].strip("/") or None
        else:
            # Issue and agent-created merge-request links are not checkout inputs.
            return None
    else:
        project_part = path.removesuffix(".git")

    if not project_part:
        return None

    return _GitLabRepoLocator(
        project_id_or_path=unquote(project_part),
        branch=unquote(branch) if branch else None,
        provenance="url_reference",
        evidence=cleaned_url,
    )


def _natural_language_locators(text: str, default_project: Optional[str] = None) -> List[_GitLabRepoLocator]:
    locators: List[_GitLabRepoLocator] = []
    for line in (text or "").splitlines():
        repo_match = _REPOSITORY_HINT_RE.search(line)
        if not repo_match:
            continue
        repo = (
            repo_match.group("double")
            or repo_match.group("single")
            or repo_match.group("backtick")
            or repo_match.group("bare")
            or ""
        ).strip()
        if not repo:
            continue

        branch_match = _BRANCH_HINT_RE.search(line)
        branch = branch_match.group("branch").strip() if branch_match else None
        locators.append(
            _GitLabRepoLocator(
                project_id_or_path=repo,
                branch=branch,
                provenance="natural_language_hint",
                evidence=line.strip(),
            )
        )
    return locators


class GitLabWorkTrackingAdapter:
    provider = PROVIDER
    capabilities: FrozenSet[Capability] = frozenset(
        {
            Capability.WORK_ITEMS_READ,
            Capability.WORK_ITEMS_WRITE,
            Capability.WORK_COMMENTS,
            Capability.WORK_ATTACHMENTS,
        }
    )

    def __init__(self, client: Optional[GitLabClient] = None, *, connection_id: str) -> None:
        self.client = client if client is not None else GitLabClient()
        self.connection_id = connection_id

    def make_tools(self, *, read_only: bool = False) -> Dict[str, Any]:
        tools = self.client.make_tools(read_only=read_only)
        return {name: value for name, value in tools.items() if name in WORK_TOOL_NAMES}

    def get_work_item_context(self, work_item_id: str) -> WorkItemContext:
        issue = self.client.issue_get(work_item_id, include_notes=True)
        iid = str(issue.get("iid") or work_item_id)
        project = issue.get("project_id_or_path") or self.client.default_project

        field_texts = tuple([issue.get("description") or ""]) if issue.get("description") else ()
        notes = issue.get("notes") or []
        comment_texts = tuple(
            [note.get("body") or "" for note in notes if not note.get("system") and note.get("body")]
        )

        relation_urls: List[str] = []
        if issue.get("web_url"):
            relation_urls.append(issue["web_url"])
        for text in [*field_texts, *comment_texts]:
            for url in _URL_RE.findall(text):
                if url not in relation_urls:
                    relation_urls.append(url)

        return WorkItemContext(
            reference=ExternalReference(
                provider=self.provider,
                connection_id=self.connection_id,
                kind="work_item",
                external_id=str(work_item_id),
                namespace=project,
                url=issue.get("web_url"),
            ),
            title=str(issue.get("title") or "").strip() or None,
            text=field_texts,
            comments=comment_texts,
            relation_urls=tuple(relation_urls),
            metadata={
                "project": project,
                "state": issue.get("state"),
                "labels": issue.get("labels", []),
                "comment_records": [
                    {"id": str(note["id"]), "text": note.get("body") or "",
                     "author_ids": actor_identifiers({
                         "id": (note.get("author") or {}).get("id"),
                         "login": (note.get("author") or {}).get("username"),
                         "emailAddress": (note.get("author") or {}).get("email"),
                     }),
                     "created_at": note.get("created_at")}
                    for note in notes if not note.get("system") and note.get("id") is not None
                ],
            },
        )

    def extract_work_item_images(
        self,
        work_item_id: str,
        output_path: str,
        *,
        overwrite: bool,
    ) -> Dict[str, Any]:
        return self.client.extract_issue_images(
            work_item_id,
            output_path=output_path,
            overwrite=overwrite,
        )

    def set_agent_status(self, work_item_id: str, status: AgentStatus) -> None:
        """Record the agent's progress status using standardized GitLab issue labels."""
        status_slug = status.lower()
        active_label = f"agent:{status_slug}"
        other_labels = {"agent:queued", "agent:running", "agent:succeeded", "agent:failed"} - {active_label}
        self.client.issue_update(
            work_item_id,
            add_labels=[active_label],
            remove_labels=list(other_labels),
        )

    def activate_if_new(self, work_item_id: str) -> None:
        pass

    def attach_file(self, work_item_id: str, file_path: Path, *, comment: str) -> None:
        project, _ = self.client.parse_issue_reference(work_item_id)
        upload = self.client.upload_file(file_path, project_override=project)
        url = upload.get("full_url") or upload.get("url") or upload.get("blob_url")
        if not url:
            raise ValueError("GitLab upload did not return an attachment URL")
        body = f"{comment}\n\n### Attachments\n- [{file_path.name}]({url})"
        self.client.issue_note_create(work_item_id, body=body)

    def prompt_context(self) -> str:
        raw = os.getenv("GITLAB_AGENT_IDENTITY_USERNAMES", "").strip()
        names = [part.strip() for part in raw.split(",") if part.strip()]
        if not names:
            names = [
                u.strip().lstrip("@")
                for u in os.getenv("GITLAB_AGENT_USERNAMES", "").split(",")
                if u.strip()
            ]
        if not names:
            primary = os.getenv("GITLAB_AGENT_USERNAME", "").strip().lstrip("@")
            if primary:
                names = [primary]
        display = names[0] if len(names) == 1 else (", ".join(names) if names else "GitLab QA Bot")
        return (
            "Work-tracking comment format: GitLab-flavored Markdown.\n"
            "Configured work-tracking identity:\n"
            f"- Provider: GitLab\n- Display name(s): {display}\n"
            "- Do not mention this automation identity in notes/comments; self-tags add noise and can retrigger routing.\n"
            "- Treat other @mentions as intended stakeholders or reviewers.\n"
            "- Do NOT post image markdown tags (such as `![...](...)` or `<img>`) with placeholder, broken, or relative paths in comments.\n"
            "- Upload evidence with artifact_upload and link the returned URL with work_attachment_add; never invent an attachment location.\n"
            "- If test-management tools are disabled, model plans, suites and cases as labeled issues using work_create and work_link. "
            "Reuse IDs on retries; use stlc:test-plan, stlc:test-suite and stlc:test-case labels, with complete steps and assertions in Markdown. "
            "Record outcomes and evidence as notes/attachments on those case issues. Use stlc:design and stlc:ready labels "
            "for case lifecycle; only Passed cases may become stlc:ready. Update labels with work_tags_add, preserving other labels. "
            "This is issue-backed tracking, not native test runs; Design and Ready are not native issue states.\n"
            "- Task/sub-task requests use task-labeled issues linked to the parent; the REST API does not create native child tasks.\n"
            "- Create and link defects with defect_create_child; a failed link is returned explicitly for repair."
        )


class GitLabSourceControlAdapter:
    provider = PROVIDER
    capabilities: FrozenSet[Capability] = frozenset(
        {
            Capability.SOURCE_REPOSITORIES,
            Capability.SOURCE_CHANGE_REQUESTS,
            Capability.SOURCE_DRAFT_CHANGE_REQUESTS,
        }
    )

    def __init__(self, client: Optional[GitLabClient] = None, *, connection_id: str) -> None:
        self.client = client if client is not None else GitLabClient()
        self.connection_id = connection_id

    def discover_repositories(self, work_item: WorkItemContext) -> List[RepositoryReference]:
        locators: List[_GitLabRepoLocator] = []

        gitlab_host = (urlparse(self.client.base_url).hostname or "gitlab.com").lower()
        for text in [*work_item.text, *work_item.comments, *work_item.relation_urls]:
            decoded = html.unescape(text)
            for raw_url in _URL_RE.findall(decoded):
                try:
                    locator = _gitlab_repo_url_locator(raw_url, gitlab_host=gitlab_host)
                    if locator:
                        locators.append(locator)
                except Exception:
                    logger.debug("Failed parsing potential GitLab repo candidate URL %s", raw_url, exc_info=True)
            try:
                locators.extend(_natural_language_locators(decoded))
            except Exception:
                logger.debug("Failed parsing natural language repo locators in text", exc_info=True)

        default_proj = (
            work_item.reference.namespace if work_item.reference.provider == PROVIDER else None
        ) or self.client.default_project
        if default_proj and not locators:
            locators.append(
                _GitLabRepoLocator(
                    project_id_or_path=default_proj,
                    branch=None,
                    provenance="work_item_namespace",
                    evidence=f"default_project={default_proj}",
                )
            )

        repositories: List[RepositoryReference] = []
        seen: set[tuple[str, str]] = set()
        for locator in locators:
            namespace, _, name = str(locator.project_id_or_path).rpartition("/")
            configured_numeric_id = (
                str(locator.project_id_or_path).isdecimal()
                and str(locator.project_id_or_path) == str(self.client.default_project)
            )
            if not configured_numeric_id and not repository_allowed(PROVIDER, namespace, name):
                continue
            try:
                project_data = self.client.get_project(locator.project_id_or_path)
            except Exception:
                logger.info("Ignoring unresolved GitLab repository candidate %s", locator.project_id_or_path)
                continue

            default_branch = str(project_data.get("default_branch") or "main")
            branch = locator.branch or default_branch
            project_path = str(project_data.get("path_with_namespace") or locator.project_id_or_path)
            namespace, _, name = project_path.rpartition("/")
            if not repository_allowed(PROVIDER, namespace, name):
                continue
            clone_url = str(project_data.get("http_url_to_repo") or f"{self.client.base_url}/{project_data['path_with_namespace']}.git")
            parsed_clone = urlparse(clone_url)
            if (parsed_clone.scheme != "https" or parsed_clone.netloc != urlparse(self.client.base_url).netloc
                    or parsed_clone.username or parsed_clone.password):
                continue
            expected_path = f"{urlparse(self.client.base_url).path.rstrip('/')}/{project_path}"
            if parsed_clone.path.removesuffix(".git") != expected_path:
                continue
            repo_id = str(project_data["id"])

            key = (repo_id, branch)
            if key in seen:
                continue
            seen.add(key)

            repositories.append(
                RepositoryReference(
                    provider=self.provider,
                    connection_id=self.connection_id,
                    repository_id=repo_id,
                    name=name,
                    project=namespace,
                    branch=branch,
                    default_branch=default_branch,
                    clone_url=clone_url,
                    provenance=locator.provenance,
                    evidence=locator.evidence,
                    metadata={"web_url": project_data.get("web_url"), "project_path": project_path},
                )
            )
        return repositories

    def git_auth_environment(self) -> Mapping[str, str]:
        token = (self.client.token or "").strip()
        auth = base64.b64encode(f"oauth2:{token}".encode("utf-8")).decode("ascii")
        return {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": f"http.{self.client.base_url}/.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {auth}",
            "GIT_CONFIG_KEY_1": f"http.{self.client.base_url}/.extraHeader",
            "GIT_CONFIG_VALUE_1": f"PRIVATE-TOKEN: {token}",
            "GIT_TERMINAL_PROMPT": "0",
        }

    def find_active_change_request(
        self,
        repository: RepositoryReference,
        *,
        source_branch: str,
        target_branch: str,
    ) -> Dict[str, Any] | None:
        require_repository_access(PROVIDER, repository.project, repository.name)
        return self.client.mr_find_active(
            repository.repository_id,
            source_branch=source_branch,
            target_branch=target_branch,
        )

    def set_change_request_draft(
        self,
        repository: RepositoryReference,
        *,
        change_request_id: ExternalId,
        is_draft: bool,
    ) -> Dict[str, Any]:
        require_repository_access(PROVIDER, repository.project, repository.name)
        return self.client.mr_set_draft(
            repository.repository_id,
            mr_iid=int(change_request_id),
            is_draft=is_draft,
        )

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
        require_repository_access(PROVIDER, repository.project, repository.name)
        desc = description
        if work_item.provider == PROVIDER and work_item.external_id:
            prefix = f"{work_item.namespace}#" if work_item.namespace else "#"
            reference = work_item.external_id if "#" in work_item.external_id else f"{prefix}{work_item.external_id}"
            desc = f"Related to {reference}\n\n{description}"
        return self.client.mr_create(
            repository.repository_id,
            source_branch=source_branch,
            target_branch=target_branch,
            title=title,
            description=desc,
            is_draft=is_draft,
        )


class GitLabTestManagementAdapter(NotImplementedTestManagementAdapter):
    """Explicit stub; select an implemented test provider or the disabled profile."""

    def __init__(
        self, client: Optional[GitLabClient] = None, *, connection_id: str = "gitlab-test"
    ) -> None:
        super().__init__(provider=PROVIDER, connection_id=connection_id)


def _client_for_context(context: AdapterFactoryContext) -> GitLabClient:
    state = context.provider_state.setdefault(PROVIDER, {})
    client = state.get("client")
    if client is not None:
        return client

    anchor = Path(context.base_path).expanduser().resolve()
    token = os.getenv("GITLAB_TOKEN", "").strip()
    base_url = os.getenv("GITLAB_URL", "").strip() or None
    project = context.project_override or os.getenv("GITLAB_PROJECT", "").strip() or None

    client = GitLabClient(
        base_url=base_url,
        token=token,
        default_project=project,
        path_resolve_anchor=anchor,
    )
    state["client"] = client
    return client


def build_work_tracking_adapter(
    context: AdapterFactoryContext,
    connection_id: str,
) -> GitLabWorkTrackingAdapter:
    client = _client_for_context(context)
    if not client.default_project:
        raise ValueError("GITLAB_PROJECT is required for GitLab work tracking")
    return GitLabWorkTrackingAdapter(client, connection_id=connection_id)


def build_source_control_adapter(
    context: AdapterFactoryContext,
    connection_id: str,
) -> GitLabSourceControlAdapter:
    client = _client_for_context(context)
    return GitLabSourceControlAdapter(client, connection_id=connection_id)


def build_event_adapter(connection_id: str, config: Any):
    from src.webhooks.gitlab_webhook import GitLabEventAdapter

    adapter = GitLabEventAdapter(config)
    if adapter.connection_id != connection_id:
        raise ValueError("GitLab event configuration connection does not match its provider registration")
    return adapter


REGISTRATION = ProviderRegistration(
    provider=PROVIDER,
    work_tracking=build_work_tracking_adapter,
    source_control=build_source_control_adapter,
    test_management=None,
    event=build_event_adapter,
)

__all__ = [
    "GitLabClient",
    "GitLabWorkTrackingAdapter",
    "GitLabSourceControlAdapter",
    "GitLabTestManagementAdapter",
    "REGISTRATION",
]
