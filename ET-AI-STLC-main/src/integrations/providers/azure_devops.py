"""Azure DevOps implementations of the integration capability contracts."""

from __future__ import annotations

import html
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

from src.integrations.contracts import AgentStatus
from src.integrations.factories import AdapterFactoryContext, ProviderRegistration
from src.integrations.models import (
    Capability,
    ExternalId,
    ExternalReference,
    RepositoryReference,
    WorkItemContext,
)
from src.integrations.tool_names import TEST_TOOL_NAMES, WORK_TOOL_NAMES
from src.tools.azure_devops import AzureDevOpsClient, DEFAULT_AGENT_STATUS_FIELD
from src.tools.azure_devops import _env_or_raise
from src.tools.azure_devops_auth import GitAuthEnvironment, authentication_from_env
from src.security import require_repository_access


logger = logging.getLogger(__name__)

PROVIDER = "azure_devops"

@dataclass(frozen=True)
class _BranchRelation:
    project_id: str
    repository_id: str
    branch: str


@dataclass(frozen=True)
class _RepositoryLocator:
    repository_id_or_name: str
    project: Optional[str]
    branch: Optional[str]
    provenance: str
    evidence: Optional[str] = None


_BRANCH_ARTIFACT_RE = re.compile(r"^vstfs:///Git/Ref/(?P<rest>.+)$", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_REPOSITORY_HINT_RE = re.compile(
    r"\b(?:repository|repo)\b\s*(?:is|=|:|named|at|in)?\s*"
    r"(?:\"(?P<double>[^\"\r\n]+)\"|'(?P<single>[^'\r\n]+)'|"
    r"`(?P<backtick>[^`\r\n]+)`|"
    r"(?P<bare>[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)?))",
    re.IGNORECASE,
)
_BRANCH_HINT_RE = re.compile(
    r"\bbranch\s*(?:is|=|:|named)?\s*[`\"']?"
    r"(?P<branch>(?!(?:for|of|in|from|to)\b)[A-Za-z0-9][A-Za-z0-9._/-]*)",
    re.IGNORECASE,
)


def parse_branch_artifact_url(url: str) -> Optional[_BranchRelation]:
    """Parse an Azure DevOps Branch artifact relation."""

    match = _BRANCH_ARTIFACT_RE.match((url or "").strip())
    if not match:
        return None
    parts = unquote(match.group("rest")).split("/")
    if len(parts) < 3:
        return None
    project_id, repository_id = parts[0], parts[1]
    branch_value = "/".join(parts[2:])
    if not branch_value.startswith("GB"):
        return None
    branch = branch_value[2:]
    if not repository_id or not branch:
        return None
    return _BranchRelation(project_id=project_id, repository_id=repository_id, branch=branch)


def resolve_branch_relations(relations: Iterable[Dict[str, Any]]) -> List[_BranchRelation]:
    """Return every unique Azure branch relation in provider order."""

    resolved: List[_BranchRelation] = []
    seen: set[tuple[str, str]] = set()
    for relation in relations or []:
        if (relation.get("rel") or "") != "ArtifactLink":
            continue
        attributes = relation.get("attributes") or {}
        name = str(attributes.get("name") or "").strip().lower()
        url = str(relation.get("url") or "")
        if name != "branch" and not url.lower().startswith("vstfs:///git/ref/"):
            continue
        parsed = parse_branch_artifact_url(url)
        key = (parsed.repository_id, parsed.branch) if parsed else None
        if parsed and key not in seen:
            seen.add(key)
            resolved.append(parsed)
    return resolved


def _iter_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        if value.strip():
            yield value
        return
    if isinstance(value, dict):
        for nested in value.values():
            yield from _iter_strings(nested)
        return
    if isinstance(value, list):
        for nested in value:
            yield from _iter_strings(nested)


def _branch_from_query(url: str) -> Optional[str]:
    query = parse_qs(urlparse(html.unescape(url)).query)
    for key in ("version", "branch", "ref"):
        for raw in query.get(key, []):
            value = unquote(str(raw)).strip()
            if value.startswith("GB"):
                value = value[2:]
            value = value.removeprefix("refs/heads/")
            if value:
                return value
    return None


def _azure_repo_url_locator(
    url: str,
    *,
    organization: str,
    configured_host: str,
) -> Optional[_RepositoryLocator]:
    cleaned = html.unescape(url).rstrip(".,;:!?)]}\"")
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    allowed_hosts = {configured_host.lower(), f"{organization.lower()}.visualstudio.com"}
    if host not in allowed_hosts:
        return None

    parts = [unquote(part) for part in parsed.path.split("/") if part]
    if host == "dev.azure.com":
        if len(parts) < 4 or parts[0].casefold() != organization.casefold():
            return None
        parts = parts[1:]
    try:
        git_index = next(i for i, part in enumerate(parts) if part.casefold() == "_git")
    except StopIteration:
        return None
    if git_index < 1 or len(parts) <= git_index + 1:
        return None
    project = parts[git_index - 1]
    repository = parts[git_index + 1]
    if not project or not repository:
        return None
    return _RepositoryLocator(
        repository_id_or_name=repository,
        project=project,
        branch=_branch_from_query(cleaned),
        provenance="work_item_url",
        evidence=cleaned,
    )


def _natural_language_locators(text: str, *, default_project: str) -> Iterable[_RepositoryLocator]:
    plain = re.sub(r"<[^>]+>", " ", html.unescape(text))
    for match in _REPOSITORY_HINT_RE.finditer(plain):
        name = next(
            value
            for value in (
                match.group("double"),
                match.group("single"),
                match.group("backtick"),
                match.group("bare"),
            )
            if value is not None
        ).strip()
        project = default_project
        repository = name
        if "/" in name:
            project, repository = name.split("/", 1)
        nearby = plain[match.end() : match.end() + 180]
        nearby = re.split(r"[\r\n]|(?<=[.!?])\s+", nearby, maxsplit=1)[0]
        next_repository = re.search(r"\b(?:repository|repo)\b", nearby, re.IGNORECASE)
        if next_repository:
            nearby = nearby[: next_repository.start()]
        branch_match = _BRANCH_HINT_RE.search(nearby)
        branch = branch_match.group("branch").rstrip(".,;:!?)]}") if branch_match else None
        yield _RepositoryLocator(
            repository_id_or_name=repository,
            project=project,
            branch=branch,
            provenance="natural_language_hint",
            evidence=plain[max(0, match.start() - 40) : match.end() + 180].strip()[:500],
        )


class AzureDevOpsWorkTrackingAdapter:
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

    def __init__(self, client: AzureDevOpsClient, *, connection_id: str) -> None:
        self.client = client
        self.connection_id = connection_id

    def make_tools(self, *, read_only: bool = False) -> Dict[str, Any]:
        tools = self.client.make_tools(read_only=read_only)
        return {key: value for key, value in tools.items() if key in WORK_TOOL_NAMES}

    def get_work_item_context(self, work_item_id: str) -> WorkItemContext:
        raw = self.client.get_work_item_raw(int(work_item_id), expand="Relations")
        fields = raw.get("fields") or {}
        field_texts = tuple(_iter_strings(fields))
        comment_texts: tuple[str, ...] = ()
        comment_records = []
        try:
            from src.security import actor_identifiers
            comments = self.client.get_work_item_comments(int(work_item_id), top=100)
            comment_texts = tuple(_iter_strings(comments))
            comment_records = [{"id": comment.get("id", comment.get("commentId")), "author_ids": actor_identifiers(comment.get("modifiedBy") or comment.get("createdBy")),
                                "created_date": comment.get("createdDate"), "modified_date": comment.get("modifiedDate"), "text": comment.get("text") or ""}
                               for comment in comments]
        except Exception:
            logger.warning(
                "Could not inspect work-item comments for repository references on %s",
                work_item_id,
                exc_info=True,
            )
        relation_urls = tuple(
            str(relation.get("url") or "").strip()
            for relation in raw.get("relations") or []
            if str(relation.get("url") or "").strip()
        )
        return WorkItemContext(
            reference=ExternalReference(
                provider=self.provider,
                connection_id=self.connection_id,
                kind="work_item",
                external_id=str(int(work_item_id)),
                namespace=self.client.project,
            ),
            title=str(fields.get("System.Title") or "").strip() or None,
            text=field_texts,
            comments=comment_texts,
            relation_urls=relation_urls,
            metadata={"project": self.client.project, "comment_records": comment_records},
        )

    def extract_work_item_images(
        self,
        work_item_id: str,
        output_path: str,
        *,
        overwrite: bool,
    ) -> Dict[str, Any]:
        return self.client.workitem_extract_images(
            work_item_id=int(work_item_id),
            output_path=output_path,
            overwrite=overwrite,
        )

    def set_agent_status(self, work_item_id: str, status: AgentStatus) -> None:
        field = (os.getenv("ADO_AGENT_STATUS_FIELD") or DEFAULT_AGENT_STATUS_FIELD).strip()
        self.client.workitem_set_agent_status(int(work_item_id), status, field_ref_name=field)

    def activate_if_new(self, work_item_id: str) -> None:
        work_item = self.client.get_work_item(int(work_item_id), include_comments=False)
        if str(work_item.get("state") or "").strip().lower() == "new":
            self.client.workitem_update_fields(int(work_item_id), state="Active")

    def attach_file(self, work_item_id: str, file_path: Path, *, comment: str) -> None:
        uploaded = self.client.attachment_upload(str(file_path))
        self.client.workitem_attach(
            id=int(work_item_id),
            attachment_url=str(uploaded["url"]),
            comment=comment,
        )

    def prompt_context(self) -> str:
        raw = os.getenv("ADO_AGENT_IDENTITY_DISPLAY_NAMES", "").strip()
        names = [part.strip() for part in raw.split(",") if part.strip()]
        lines = ["Work-tracking comment format: rich-text HTML, including inline images when used."]
        if names:
            label = names[0] if len(names) == 1 else ", ".join(names)
            lines.extend(
                [
                    "Configured work-tracking identity:",
                    "- Provider: Azure DevOps",
                    f"- Display name(s): {label}",
                    "- Do not mention this automation identity in comments; self-tags add noise and can retrigger routing.",
                    "- Treat other @mentions as intended recipients, not identities to impersonate.",
                ]
            )
        return "\n".join(lines)


class AzureDevOpsSourceControlAdapter:
    provider = PROVIDER
    capabilities: FrozenSet[Capability] = frozenset(
        {
            Capability.SOURCE_REPOSITORIES,
            Capability.SOURCE_CHANGE_REQUESTS,
            Capability.SOURCE_DRAFT_CHANGE_REQUESTS,
        }
    )

    def __init__(
        self,
        client: AzureDevOpsClient,
        *,
        connection_id: str,
        client_factory: Callable[[str], AzureDevOpsClient],
    ) -> None:
        self.client = client
        self.connection_id = connection_id
        self._client_factory = client_factory

    def _client_for_project(self, project: Optional[str]) -> AzureDevOpsClient:
        if not project or project == self.client.project:
            return self.client
        return self._client_factory(project)

    def _repository_metadata(
        self,
        repository_id_or_name: str,
        project: Optional[str],
    ) -> tuple[AzureDevOpsClient, Dict[str, str]]:
        client = self._client_for_project(project)
        data = client._request(
            "GET",
            f"/_apis/git/repositories/{quote(repository_id_or_name, safe='')}",
        )
        repository_project = data.get("project") or {}
        default_branch = str(data.get("defaultBranch") or "").removeprefix("refs/heads/")
        return client, {
            "repository_id": str(data.get("id") or repository_id_or_name),
            "name": str(data.get("name") or repository_id_or_name),
            "project": str(repository_project.get("name") or client.project),
            "default_branch": default_branch,
        }

    @staticmethod
    def _clone_url(client: AzureDevOpsClient, *, project: str, repository: str) -> str:
        scheme, _, rest = client.org_url.rstrip("/").partition("://")
        return f"{scheme}://{rest}/{quote(project, safe='')}/_git/{quote(repository, safe='')}"

    def _resolve_locator(self, locator: _RepositoryLocator) -> RepositoryReference:
        if locator.provenance == "structured_relation":
            try:
                # Preserve the existing Azure path: repository IDs normally resolve from the
                # configured project even when the artifact embeds an owning-project GUID.
                client, metadata = self._repository_metadata(
                    locator.repository_id_or_name,
                    None,
                )
            except Exception:
                client, metadata = self._repository_metadata(
                    locator.repository_id_or_name,
                    locator.project,
                )
        else:
            client, metadata = self._repository_metadata(
                locator.repository_id_or_name,
                locator.project,
            )
        branch = locator.branch or metadata["default_branch"]
        require_repository_access(PROVIDER, metadata["project"], metadata["name"], default_scope=f"{PROVIDER}:{self.client.project}/*")
        if not branch:
            raise ValueError(
                f"Azure DevOps repository {metadata['name']} has no resolvable branch"
            )
        return RepositoryReference(
            provider=self.provider,
            connection_id=self.connection_id,
            repository_id=metadata["repository_id"],
            name=metadata["name"],
            project=metadata["project"],
            branch=branch,
            default_branch=metadata["default_branch"] or branch,
            clone_url=self._clone_url(
                client,
                project=metadata["project"],
                repository=metadata["name"],
            ),
            provenance=locator.provenance,
            evidence=locator.evidence,
        )

    def discover_repositories(self, work_item: WorkItemContext) -> List[RepositoryReference]:
        locators: List[_RepositoryLocator] = [
            _RepositoryLocator(
                repository_id_or_name=item.repository_id,
                project=item.project_id,
                branch=item.branch,
                provenance="structured_relation",
                evidence=f"repository={item.repository_id}; branch={item.branch}",
            )
            for item in (
                parsed
                for parsed in (parse_branch_artifact_url(url) for url in work_item.relation_urls)
                if parsed is not None
            )
        ]

        field_texts = list(work_item.text)
        comment_texts = list(work_item.comments)

        configured_host = (urlparse(self.client.org_url).hostname or "dev.azure.com").lower()
        for provenance, texts in (("work_item_url", field_texts), ("comment_url", comment_texts)):
            for text in texts:
                decoded = html.unescape(text)
                for raw_url in _URL_RE.findall(decoded):
                    locator = _azure_repo_url_locator(
                        raw_url,
                        organization=self.client.organization,
                        configured_host=configured_host,
                    )
                    if locator:
                        locators.append(
                            _RepositoryLocator(
                                repository_id_or_name=locator.repository_id_or_name,
                                project=locator.project,
                                branch=locator.branch,
                                provenance=provenance,
                                evidence=locator.evidence,
                            )
                        )

        for text in [*field_texts, *comment_texts]:
            locators.extend(
                _natural_language_locators(text, default_project=self.client.project)
            )

        repositories: List[RepositoryReference] = []
        seen: set[tuple[str, str]] = set()
        for locator in locators:
            try:
                repository = self._resolve_locator(locator)
            except Exception:
                logger.info(
                    "Ignoring unresolved Azure repository candidate %s from %s",
                    locator.repository_id_or_name,
                    locator.provenance,
                )
                continue
            key = (repository.repository_id, repository.branch)
            if key in seen:
                continue
            seen.add(key)
            repositories.append(repository)
        return repositories

    def _check_repository(self, repository: RepositoryReference) -> None:
        require_repository_access(PROVIDER, repository.project, repository.name, default_scope=f"{PROVIDER}:{self.client.project}/*")

    def git_auth_environment(self) -> Mapping[str, str]:
        return GitAuthEnvironment({
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{self.client.org_url.rstrip('/')}/.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: {self.client.authorization_header()}",
            "GIT_TERMINAL_PROMPT": "0",
        }, self.client.authentication)

    def find_active_change_request(
        self,
        repository: RepositoryReference,
        *,
        source_branch: str,
        target_branch: str,
    ) -> Dict[str, Any] | None:
        self._check_repository(repository)
        result = self._client_for_project(repository.project).pullrequest_find_active(
            repository_id=repository.repository_id,
            source_branch=source_branch,
            target_branch=target_branch,
        )
        return self._normalize_change_request(result) if result else None

    @staticmethod
    def _normalize_change_request(result: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "change_request_id": result.get("pull_request_id"),
            "title": result.get("title"),
            "status": result.get("status"),
            "is_draft": bool(result.get("is_draft", False)),
            "source_branch": result.get("source_branch"),
            "target_branch": result.get("target_branch"),
            "web_url": result.get("web_url"),
        }

    def set_change_request_draft(
        self,
        repository: RepositoryReference,
        *,
        change_request_id: ExternalId,
        is_draft: bool,
    ) -> Dict[str, Any]:
        self._check_repository(repository)
        result = self._client_for_project(repository.project).pullrequest_set_draft(
            repository_id=repository.repository_id,
            pull_request_id=int(change_request_id),
            is_draft=is_draft,
        )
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
    ) -> Dict[str, Any]:
        self._check_repository(repository)
        linked_work_item_id = (
            int(work_item.external_id)
            if work_item.provider == PROVIDER
            else None
        )
        result = self._client_for_project(repository.project).pullrequest_create(
            repository_id=repository.repository_id,
            source_branch=source_branch,
            target_branch=target_branch,
            title=title,
            description=description,
            work_item_id=linked_work_item_id,
            is_draft=is_draft,
        )
        return self._normalize_change_request(result)


class AzureDevOpsTestManagementAdapter:
    provider = PROVIDER
    capabilities: FrozenSet[Capability] = frozenset(
        {
            Capability.TEST_PLANS,
            Capability.TEST_CASES,
            Capability.TEST_RUNS,
            Capability.TEST_EVIDENCE,
        }
    )

    def __init__(self, client: AzureDevOpsClient, *, connection_id: str) -> None:
        self.client = client
        self.connection_id = connection_id

    def make_tools(self, *, read_only: bool = False) -> Dict[str, Any]:
        if read_only:
            return {}
        tools = self.client.make_tools(read_only=False)
        return {key: value for key, value in tools.items() if key in TEST_TOOL_NAMES}


def _clients_for_context(
    context: AdapterFactoryContext,
) -> tuple[AzureDevOpsClient, Callable[[str], AzureDevOpsClient]]:
    """Build and cache Azure clients only when an Azure capability is selected."""
    state = context.provider_state.setdefault(PROVIDER, {})
    client = state.get("client")
    client_factory = state.get("client_factory")
    if client is not None and client_factory is not None:
        return client, client_factory

    anchor = Path(context.base_path).expanduser().resolve()
    org_url = _env_or_raise("ADO_ORG_URL")
    project = (
        context.project_override
        if context.project_override
        and context.work_tracking_provider in {None, PROVIDER}
        else _env_or_raise("ADO_PROJECT")
    )
    authentication = authentication_from_env()

    def make_client(project_name: str) -> AzureDevOpsClient:
        return AzureDevOpsClient(
            org_url=org_url,
            project=project_name,
            authentication=authentication,
            path_resolve_anchor=anchor,
        )

    client = make_client(project)
    state["client"] = client
    state["client_factory"] = make_client
    return client, make_client


def build_work_tracking_adapter(
    context: AdapterFactoryContext,
    connection_id: str,
) -> AzureDevOpsWorkTrackingAdapter:
    client, _ = _clients_for_context(context)
    return AzureDevOpsWorkTrackingAdapter(client, connection_id=connection_id)


def build_source_control_adapter(
    context: AdapterFactoryContext,
    connection_id: str,
) -> AzureDevOpsSourceControlAdapter:
    client, client_factory = _clients_for_context(context)
    return AzureDevOpsSourceControlAdapter(
        client,
        connection_id=connection_id,
        client_factory=client_factory,
    )


def build_test_management_adapter(
    context: AdapterFactoryContext,
    connection_id: str,
) -> AzureDevOpsTestManagementAdapter:
    client, _ = _clients_for_context(context)
    return AzureDevOpsTestManagementAdapter(client, connection_id=connection_id)


def build_event_adapter(connection_id: str, config: Any):
    from src.webhooks.azure_devops_webhook import AzureDevOpsEventAdapter

    adapter = AzureDevOpsEventAdapter(config)
    if adapter.connection_id != connection_id:
        raise ValueError(
            "Azure DevOps event configuration connection does not match its provider registration"
        )
    return adapter


REGISTRATION = ProviderRegistration(
    provider=PROVIDER,
    work_tracking=build_work_tracking_adapter,
    source_control=build_source_control_adapter,
    test_management=build_test_management_adapter,
    event=build_event_adapter,
)
