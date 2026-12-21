"""GitHub Issues, repository, pull-request, and event adapters."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from src.integrations.contracts import AgentStatus, IntegrationAdapterNotImplemented
from src.integrations.factories import AdapterFactoryContext, ProviderRegistration
from src.integrations.models import (
    Capability,
    ExternalId,
    ExternalReference,
    RepositoryReference,
    WorkItemContext,
)
from src.integrations.tool_names import TEST_TOOL_NAMES, WORK_TOOL_NAMES
from src.security import repository_allowed, require_repository_access
from src.tools.github import (
    GitHubAuthentication,
    GitHubClient,
    GitHubError,
    normalize_repository,
)

PROVIDER = "github"
_URL_RE = re.compile(r"https://[^\s<>\"'`]+", re.IGNORECASE)
_REPOSITORY_HINT_RE = re.compile(
    r"\b(?:repository|repo)\s*(?::|=|is)?\s*[`'\"]?(?P<repo>[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)[`'\"]?",
    re.IGNORECASE,
)
_BRANCH_HINT_RE = re.compile(
    r"\bbranch\s*(?::|=|is)?\s*[`'\"]?(?P<branch>[A-Za-z0-9._/-]+)",
    re.IGNORECASE,
)


class GitHubWorkTrackingAdapter:
    provider = PROVIDER
    capabilities: frozenset[Capability] = frozenset(
        {
            Capability.WORK_ITEMS_READ,
            Capability.WORK_ITEMS_WRITE,
            Capability.WORK_COMMENTS,
            Capability.WORK_ITERATIONS,
        }
    )

    def __init__(self, client: GitHubClient, *, connection_id: str) -> None:
        self.client = client
        self.connection_id = connection_id

    def make_tools(self, *, read_only: bool = False) -> dict[str, Any]:
        tools = self.client.make_tools(read_only=read_only)
        return {name: value for name, value in tools.items() if name in WORK_TOOL_NAMES}

    def get_work_item_context(self, work_item_id: str) -> WorkItemContext:
        issue = self.client.get_issue(
            work_item_id, include_comments=True, comments_top=100
        )
        body = str(issue.get("body") or "")
        comments = tuple(
            str(comment.get("text") or "") for comment in issue["comments"]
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
                external_id=str(issue["id"]),
                namespace=self.client.repository,
                url=str(issue.get("url") or "") or None,
            ),
            title=str(issue.get("title") or "") or None,
            text=(body,),
            comments=comments,
            relation_urls=urls,
            metadata={"repository": self.client.repository, "comment_records": issue["comments"]},
        )

    def extract_work_item_images(
        self,
        work_item_id: str,
        output_path: str,
        *,
        overwrite: bool,
    ) -> dict[str, Any]:
        return self.client.download_attachments(
            work_item_id,
            output_path,
            overwrite=overwrite,
            images_only=True,
        )

    def set_agent_status(self, work_item_id: str, status: AgentStatus) -> None:
        self.client.set_agent_status(work_item_id, status)

    def activate_if_new(self, work_item_id: str) -> None:
        # GitHub Issues has no separate New/Active state; a new issue is already open.
        return

    def attach_file(self, work_item_id: str, file_path: Path, *, comment: str) -> None:
        raise IntegrationAdapterNotImplemented(
            "GitHub Issues has no API for uploading arbitrary issue attachments"
        )

    def prompt_context(self) -> str:
        login = (os.getenv("GITHUB_AGENT_LOGIN") or "").strip().lstrip("@")
        format_guidance = "Work-tracking comment format: GitHub-flavored Markdown."
        if not login:
            return format_guidance
        return (
            f"{format_guidance}\nConfigured work-tracking identity:\n"
            f"- Provider: GitHub\n- Login: {login}\n"
            "- Do not mention this automation identity in comments; self-mentions can retrigger routing."
        )


class GitHubSourceControlAdapter:
    provider = PROVIDER
    capabilities: frozenset[Capability] = frozenset(
        {
            Capability.SOURCE_REPOSITORIES,
            Capability.SOURCE_CHANGE_REQUESTS,
            Capability.SOURCE_DRAFT_CHANGE_REQUESTS,
        }
    )

    def __init__(
        self,
        client: GitHubClient,
        *,
        connection_id: str,
        client_factory: Callable[[str], GitHubClient],
    ) -> None:
        self.client = client
        self.connection_id = connection_id
        self._client_factory = client_factory

    def _locator_from_url(
        self, value: str, provenance: str
    ) -> tuple[str, str | None, str, str] | None:
        cleaned = value.rstrip(".,;:!?)]}")
        parsed = urlparse(cleaned)
        configured_host = (urlparse(self.client.server_url).hostname or "").lower()
        if (parsed.hostname or "").lower() != configured_host:
            return None
        parts = [unquote(part) for part in parsed.path.split("/") if part]
        if len(parts) < 2 or (
            len(parts) >= 3 and parts[2].lower() in {"pull", "pulls"}
        ):
            return None
        repository = f"{parts[0]}/{parts[1].removesuffix('.git')}"
        branch = None
        if len(parts) >= 4 and parts[2].lower() == "tree":
            branch = "/".join(parts[3:])
        query = parse_qs(parsed.query)
        branch = next(
            (
                str(item).removeprefix("refs/heads/")
                for key in ("branch", "ref")
                for item in query.get(key, [])
                if item
            ),
            branch,
        )
        try:
            return normalize_repository(repository), branch, provenance, cleaned
        except ValueError:
            return None

    def discover_repositories(
        self, work_item: WorkItemContext
    ) -> list[RepositoryReference]:
        candidates: list[tuple[str, str | None, str, str]] = []
        if work_item.reference.provider == PROVIDER and work_item.reference.namespace:
            try:
                repository = normalize_repository(work_item.reference.namespace)
                candidates.append(
                    (
                        repository,
                        None,
                        "structured_relation",
                        work_item.reference.url or repository,
                    )
                )
            except ValueError:
                pass

        for provenance, values in (
            ("structured_relation", work_item.relation_urls),
            ("work_item_url", work_item.text),
            ("comment_url", work_item.comments),
        ):
            for value in values:
                urls = (
                    [value]
                    if value.startswith("https://")
                    else [m.group(0) for m in _URL_RE.finditer(value)]
                )
                for url in urls:
                    locator = self._locator_from_url(url, provenance)
                    if locator:
                        candidates.append(locator)

        default_owner = self.client.owner
        for text in (*work_item.text, *work_item.comments):
            for match in _REPOSITORY_HINT_RE.finditer(text):
                raw_repository = match.group("repo")
                repository = (
                    raw_repository
                    if "/" in raw_repository
                    else f"{default_owner}/{raw_repository}"
                )
                nearby = text[match.end() : match.end() + 180]
                branch_match = _BRANCH_HINT_RE.search(nearby)
                try:
                    candidates.append(
                        (
                            normalize_repository(repository),
                            branch_match.group("branch").rstrip(".,;:!?)]}")
                            if branch_match
                            else None,
                            "natural_language_hint",
                            text[
                                max(0, match.start() - 40) : match.end() + 180
                            ].strip()[:500],
                        )
                    )
                except ValueError:
                    continue

        repositories: list[RepositoryReference] = []
        seen: set[tuple[str, str]] = set()
        for full_name, branch, provenance, evidence in candidates:
            owner, name = full_name.split("/", 1)
            if not repository_allowed(PROVIDER, owner, name, default_scope=f"{PROVIDER}:{self.client.repository}"):
                continue
            try:
                client = self._client_factory(full_name)
                metadata = client.repository_metadata()
            except (GitHubError, ValueError):
                metadata = None
            if metadata is None:
                continue
            default_branch = str(metadata.get("default_branch") or "")
            selected_branch = branch or default_branch
            if not selected_branch:
                continue
            key = (str(metadata.get("id") or full_name), selected_branch)
            if key in seen:
                continue
            seen.add(key)
            repositories.append(
                RepositoryReference(
                    provider=self.provider,
                    connection_id=self.connection_id,
                    repository_id=str(metadata.get("id") or full_name),
                    name=str(metadata.get("name") or full_name.split("/", 1)[1]),
                    project=str(
                        (metadata.get("owner") or {}).get("login")
                        or full_name.split("/", 1)[0]
                    ),
                    branch=selected_branch,
                    default_branch=default_branch or selected_branch,
                    clone_url=str(
                        metadata.get("clone_url")
                        or f"{client.server_url}/{full_name}.git"
                    ),
                    provenance=provenance,
                    evidence=evidence,
                    metadata={"full_name": str(metadata.get("full_name") or full_name)},
                )
            )
        return repositories

    def git_auth_environment(self) -> Mapping[str, str]:
        return self.client.git_auth_environment()

    @staticmethod
    def _normalize_change_request(result: dict[str, Any]) -> dict[str, Any]:
        return {
            "change_request_id": result.get("number"),
            "title": result.get("title"),
            "status": result.get("state"),
            "is_draft": bool(result.get("draft", False)),
            "source_branch": (result.get("head") or {}).get("ref"),
            "target_branch": (result.get("base") or {}).get("ref"),
            "web_url": result.get("html_url"),
        }

    def _full_name(self, repository: RepositoryReference) -> str:
        full_name = str(
            repository.metadata.get("full_name")
            or f"{repository.project}/{repository.name}"
        )
        owner, name = normalize_repository(full_name).split("/", 1)
        require_repository_access(PROVIDER, owner, name, default_scope=f"{PROVIDER}:{self.client.repository}")
        return full_name

    def find_active_change_request(
        self,
        repository: RepositoryReference,
        *,
        source_branch: str,
        target_branch: str,
    ) -> dict[str, Any] | None:
        result = self._client_factory(
            self._full_name(repository)
        ).find_active_pull_request(source_branch, target_branch)
        return self._normalize_change_request(result) if result else None

    def set_change_request_draft(
        self,
        repository: RepositoryReference,
        *,
        change_request_id: ExternalId,
        is_draft: bool,
    ) -> dict[str, Any]:
        result = self._client_factory(
            self._full_name(repository)
        ).set_pull_request_draft(change_request_id, is_draft)
        return self._normalize_change_request(result)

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
    ) -> dict[str, Any]:
        full_name = self._full_name(repository)
        reference = work_item.url or (
            f"Work item: {work_item.provider}:{work_item.namespace or '-'}:{work_item.external_id}"
        )
        if (
            work_item.provider == PROVIDER
            and (work_item.namespace or "").lower() == full_name.lower()
        ):
            reference = f"Closes #{work_item.external_id}"
        if reference and reference not in description:
            description = f"{description.rstrip()}\n\n{reference}"
        result = self._client_factory(full_name).create_pull_request(
            source_branch=source_branch,
            target_branch=target_branch,
            title=title,
            description=description,
            is_draft=is_draft,
        )
        return self._normalize_change_request(result)


class GitHubTestManagementAdapter:
    provider = PROVIDER
    capabilities: frozenset[Capability] = frozenset(
        {
            Capability.TEST_PLANS,
            Capability.TEST_CASES,
            Capability.TEST_RUNS,
        }
    )

    def __init__(self, client: GitHubClient, *, connection_id: str) -> None:
        self.client = client
        self.connection_id = connection_id

    def make_tools(self, *, read_only: bool = False) -> dict[str, Any]:
        if read_only:
            return {}
        tools = self.client.make_tools(read_only=False)
        return {name: value for name, value in tools.items() if name in TEST_TOOL_NAMES}


def _clients_for_context(
    context: AdapterFactoryContext,
) -> tuple[GitHubClient, Callable[[str], GitHubClient]]:
    state = context.provider_state.setdefault(PROVIDER, {})
    existing = state.get("client")
    existing_factory = state.get("client_factory")
    if existing is not None and existing_factory is not None:
        return existing, existing_factory

    configured = (os.getenv("GITHUB_REPOSITORY") or "").strip()
    project_override = (
        (context.project_override or "").strip()
        if context.work_tracking_provider in {None, PROVIDER}
        else ""
    )
    repository = project_override if "/" in project_override else configured
    if not repository:
        raise ValueError(
            "GitHub integrations require GITHUB_REPOSITORY=owner/repo when the work item namespace is not a GitHub repository"
        )
    repository = normalize_repository(repository)
    authentication = GitHubAuthentication.from_env()
    api_url = (
        (os.getenv("GITHUB_API_URL") or authentication.api_url).strip().rstrip("/")
    )
    server_url = (
        (os.getenv("GITHUB_SERVER_URL") or "https://github.com").strip().rstrip("/")
    )
    graphql_url = (os.getenv("GITHUB_GRAPHQL_URL") or "").strip() or None

    def client_factory(full_name: str) -> GitHubClient:
        return GitHubClient(
            normalize_repository(full_name),
            authentication=authentication,
            api_url=api_url,
            server_url=server_url,
            graphql_url=graphql_url,
            api_version=(os.getenv("GITHUB_API_VERSION") or "2026-03-10").strip(),
            path_resolve_anchor=context.base_path,
        )

    client = client_factory(repository)
    state["client"] = client
    state["client_factory"] = client_factory
    return client, client_factory


def build_work_tracking_adapter(
    context: AdapterFactoryContext,
    connection_id: str,
) -> GitHubWorkTrackingAdapter:
    client, _ = _clients_for_context(context)
    return GitHubWorkTrackingAdapter(client, connection_id=connection_id)


def build_source_control_adapter(
    context: AdapterFactoryContext,
    connection_id: str,
) -> GitHubSourceControlAdapter:
    client, client_factory = _clients_for_context(context)
    return GitHubSourceControlAdapter(
        client,
        connection_id=connection_id,
        client_factory=client_factory,
    )


def build_test_management_adapter(
    context: AdapterFactoryContext,
    connection_id: str,
) -> GitHubTestManagementAdapter:
    client, _ = _clients_for_context(context)
    return GitHubTestManagementAdapter(client, connection_id=connection_id)


def build_event_adapter(connection_id: str, config: Any):
    from src.webhooks.github_webhook import GitHubEventAdapter

    adapter = GitHubEventAdapter(config)
    if adapter.connection_id != connection_id:
        raise ValueError(
            "GitHub event configuration connection does not match its provider registration"
        )
    return adapter


REGISTRATION = ProviderRegistration(
    provider=PROVIDER,
    work_tracking=build_work_tracking_adapter,
    source_control=build_source_control_adapter,
    test_management=build_test_management_adapter,
    event=build_event_adapter,
)


__all__ = [
    "REGISTRATION",
    "GitHubSourceControlAdapter",
    "GitHubTestManagementAdapter",
    "GitHubWorkTrackingAdapter",
]
