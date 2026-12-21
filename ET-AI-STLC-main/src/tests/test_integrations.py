from __future__ import annotations

from dataclasses import replace
import importlib
from pathlib import Path
import tomllib
from urllib.parse import unquote

import pytest

from src.integrations import registry as integration_registry
from src.integrations.providers.azure_devops import (
    AzureDevOpsSourceControlAdapter,
    AzureDevOpsTestManagementAdapter,
    AzureDevOpsWorkTrackingAdapter,
)
from src.integrations.config import IntegrationSettings
from src.integrations.contracts import (
    EventAdapter,
    IntegrationAdapterNotImplemented,
    SourceControlAdapter,
    TestManagementAdapter as IntegrationTestManagementContract,
    WorkTrackingAdapter,
)
from src.integrations.models import ExternalReference, RepositoryReference, WorkItemContext
from src.integrations.factories import ProviderRegistration
from src.integrations.providers import PROVIDER_ADAPTER_STUBS
from src.integrations.registry import (
    DECLARED_PROVIDER_NAMES,
    IntegrationBundle,
    build_integration_bundle,
)
from src.integrations.tool_names import (
    TEST_TOOL_NAMES,
    WORK_READ_TOOL_NAMES,
    WORK_TOOL_NAMES,
    validate_canonical_tool_schemas,
)
from src.tools.azure_devops import AzureDevOpsClient
from src.tools.jira import JiraClient
from src.integrations.providers.jira import (
    JiraWorkTrackingAdapter,
    JiraTestManagementAdapter,
)
from src.integrations.providers.github import GitHubWorkTrackingAdapter
from src.webhooks.azure_devops_webhook import WebhookConfig


def _branch_relation_url(
    repository_id: str,
    branch: str,
    project_id: str = "project-id",
) -> str:
    return (
        f"vstfs:///Git/Ref/{project_id}%2F{repository_id}%2F"
        f"GB{branch.replace('/', '%2F')}"
    )


def _work_item_context(
    *,
    provider: str = "azure_devops",
    connection_id: str = "work",
    **kwargs,
) -> WorkItemContext:
    values = {
        "reference": ExternalReference(
            provider=provider,
            connection_id=connection_id,
            kind="work_item",
            external_id="42",
            namespace="Project",
        )
    }
    values.update(kwargs)
    return WorkItemContext(**values)


def test_integration_settings_select_each_capability_independently(monkeypatch) -> None:
    monkeypatch.setenv("STLC_WORK_TRACKING_PROVIDER", "Jira")
    monkeypatch.setenv("STLC_SOURCE_CONTROL_PROVIDER", "GitLab")
    monkeypatch.setenv("STLC_TEST_MANAGEMENT_PROVIDER", "Xray")
    monkeypatch.setenv("STLC_EVENT_PROVIDER", "Jira")
    monkeypatch.setenv("STLC_WORK_TRACKING_CONNECTION", "jira-primary")
    monkeypatch.setenv("STLC_SOURCE_CONTROL_CONNECTION", "gitlab-engineering")
    monkeypatch.setenv("STLC_TEST_MANAGEMENT_CONNECTION", "xray-qa")
    monkeypatch.setenv("STLC_EVENT_CONNECTION", "jira-events")

    settings = IntegrationSettings.from_env()

    assert settings.configured_providers() == {
        "work_tracking": "jira",
        "source_control": "gitlab",
        "test_management": "xray",
        "event": "jira",
    }
    assert settings.work_tracking_connection == "jira-primary"
    assert settings.source_control_connection == "gitlab-engineering"
    assert settings.test_management_connection == "xray-qa"
    assert settings.event_connection == "jira-events"


def test_declared_provider_stubs_implement_every_contract_shape() -> None:
    assert DECLARED_PROVIDER_NAMES == {
        "azure_devops",
        "jira",
        "rally",
        "gitlab",
        "github",
        "bitbucket",
        "none", "disabled", "null", "false", "off",
    }
    work_item = _work_item_context()
    assert set(PROVIDER_ADAPTER_STUBS) == {"rally", "bitbucket"}
    for provider, adapters in PROVIDER_ADAPTER_STUBS.items():
        assert set(adapters) == {
            "work_tracking",
            "source_control",
            "test_management",
            "event",
        }
        work = adapters["work_tracking"](connection_id=f"{provider}-work")
        source = adapters["source_control"](connection_id=f"{provider}-source")
        tests = adapters["test_management"](connection_id=f"{provider}-test")
        events = adapters["event"](connection_id=f"{provider}-events")
        assert isinstance(work, WorkTrackingAdapter)
        assert isinstance(source, SourceControlAdapter)
        assert isinstance(tests, IntegrationTestManagementContract)
        assert isinstance(events, EventAdapter)
        with pytest.raises(IntegrationAdapterNotImplemented, match=provider):
            work.get_work_item_context("42")
        with pytest.raises(IntegrationAdapterNotImplemented, match=provider):
            source.discover_repositories(work_item)
        with pytest.raises(IntegrationAdapterNotImplemented, match=provider):
            tests.make_tools()
        with pytest.raises(IntegrationAdapterNotImplemented, match=provider):
            events.normalize({})


@pytest.mark.parametrize("provider", ["rally", "bitbucket"])
def test_declared_webhook_entrypoints_are_explicit_not_implemented_stubs(
    provider: str,
    monkeypatch,
) -> None:
    monkeypatch.setenv("STLC_EVENT_PROVIDER", provider)
    monkeypatch.delenv("STLC_EVENT_CONNECTION", raising=False)
    module = importlib.import_module(f"src.webhooks.{provider}_webhook")

    config = module.WebhookConfig.from_env()

    assert config.connection_id == f"{provider}-events"
    with pytest.raises(IntegrationAdapterNotImplemented, match=provider):
        module.normalize_event({}, config)
    with pytest.raises(IntegrationAdapterNotImplemented, match=provider):
        module.create_handler(config)


def test_declared_webhook_console_scripts_are_registered() -> None:
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    scripts = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["scripts"]

    assert scripts == {
        "src": "src.main:main",
        "azure-devops-webhook": "src.webhooks.azure_devops_webhook:main",
        "jira-webhook": "src.webhooks.jira_webhook:main",
        "rally-webhook": "src.webhooks.rally_webhook:main",
        "gitlab-webhook": "src.webhooks.gitlab_webhook:main",
        "github-webhook": "src.webhooks.github_webhook:main",
        "bitbucket-webhook": "src.webhooks.bitbucket_webhook:main",
        "api": "src.api:main",
    }


def test_explicit_all_azure_profile_selects_every_capability() -> None:
    profile = Path(__file__).resolve().parents[1] / ".env.azure-devops.example"
    configured = {
        key.strip(): value.strip()
        for line in profile.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#") and "=" in line
        for key, value in [line.split("=", 1)]
    }

    assert configured["STLC_WORK_TRACKING_PROVIDER"] == "azure_devops"
    assert configured["STLC_SOURCE_CONTROL_PROVIDER"] == "azure_devops"
    assert configured["STLC_TEST_MANAGEMENT_PROVIDER"] == "azure_devops"
    assert configured["STLC_EVENT_PROVIDER"] == "azure_devops"
    assert configured["STLC_WORKSPACE_BACKEND"] == "bubblewrap_process"
    assert configured["STLC_SANDBOX_NETWORK_ENABLED"] == "true"
    assert "ADO_ORG_URL" in configured
    assert "ADO_PROJECT" in configured
    assert "ADO_PAT" in configured
    assert "BASE_MODEL_NAME" in configured
    assert "BASE_PROVIDER" in configured
    assert "CODING_MODEL_NAME" in configured
    assert "CODING_PROVIDER" in configured
    assert "AZURE_OPENAI_ENDPOINT" in configured
    assert "AZURE_OPENAI_API_KEY" in configured
    assert "AZURE_OPENAI_API_VERSION" in configured


def test_registry_composes_independently_registered_provider_factories(
    monkeypatch,
    tmp_path: Path,
) -> None:
    built: list[tuple[str, str, Path]] = []

    class Adapter:
        capabilities = frozenset()

        def __init__(self, provider: str, connection_id: str) -> None:
            self.provider = provider
            self.connection_id = connection_id

    def factory(provider: str, capability: str):
        def build(context, connection_id):
            built.append((provider, capability, context.base_path))
            return Adapter(provider, connection_id)

        return build

    monkeypatch.setitem(
        integration_registry.PROVIDER_REGISTRATIONS,
        "jira",
        ProviderRegistration(provider="jira", work_tracking=factory("jira", "work")),
    )
    monkeypatch.setitem(
        integration_registry.PROVIDER_REGISTRATIONS,
        "gitlab",
        ProviderRegistration(provider="gitlab", source_control=factory("gitlab", "source")),
    )
    monkeypatch.setitem(
        integration_registry.PROVIDER_REGISTRATIONS,
        "rally",
        ProviderRegistration(provider="rally", test_management=factory("rally", "test")),
    )
    for name in ("ADO_ORG_URL", "ADO_PROJECT", "ADO_PAT"):
        monkeypatch.delenv(name, raising=False)

    settings = IntegrationSettings(
        work_tracking_provider="jira",
        source_control_provider="gitlab",
        test_management_provider="rally",
        work_tracking_connection="jira-primary",
        source_control_connection="gitlab-primary",
        test_management_connection="rally-primary",
    )
    bundle = build_integration_bundle(tmp_path, settings=settings)

    assert (bundle.work_tracking.provider, bundle.work_tracking.connection_id) == (
        "jira",
        "jira-primary",
    )
    assert (bundle.source_control.provider, bundle.source_control.connection_id) == (
        "gitlab",
        "gitlab-primary",
    )
    assert (bundle.test_management.provider, bundle.test_management.connection_id) == (
        "rally",
        "rally-primary",
    )
    assert built == [
        ("jira", "work", tmp_path.resolve()),
        ("gitlab", "source", tmp_path.resolve()),
        ("rally", "test", tmp_path.resolve()),
    ]


@pytest.mark.parametrize(
    ("field", "provider", "expected"),
    [
        ("work_tracking_provider", "rally", "work_tracking provider 'rally'"),
        ("source_control_provider", "rally", "source_control provider 'rally'"),
        ("source_control_provider", "bitbucket", "source_control provider 'bitbucket'"),
        ("test_management_provider", "xray", "test_management provider 'xray'"),
    ],
)
def test_unimplemented_provider_selection_fails_before_credentials(
    field: str,
    provider: str,
    expected: str,
    tmp_path: Path,
) -> None:
    settings = replace(IntegrationSettings(), **{field: provider})

    with pytest.raises(IntegrationAdapterNotImplemented, match=expected):
        build_integration_bundle(tmp_path, settings=settings)


def test_azure_event_configuration_rejects_unimplemented_provider(monkeypatch) -> None:
    monkeypatch.setenv("STLC_EVENT_PROVIDER", "rally")

    with pytest.raises(IntegrationAdapterNotImplemented, match="event provider 'rally'"):
        WebhookConfig.from_env()


def test_azure_webhook_preflight_rejects_unimplemented_runtime_provider(monkeypatch) -> None:
    monkeypatch.setenv("STLC_EVENT_PROVIDER", "azure_devops")
    monkeypatch.setenv("STLC_WORK_TRACKING_PROVIDER", "rally")

    with pytest.raises(IntegrationAdapterNotImplemented, match="work_tracking provider 'rally'"):
        WebhookConfig.from_env()


def test_all_azure_bundle_uses_independent_connection_labels(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ADO_ORG_URL", "https://dev.azure.com/org")
    monkeypatch.setenv("ADO_PROJECT", "Project")
    monkeypatch.setenv("ADO_PAT", "secret")
    monkeypatch.setenv("ADO_AUTH_MODE", "pat")
    monkeypatch.setenv("STLC_WORK_TRACKING_PROVIDER", "azure_devops")
    monkeypatch.setenv("STLC_SOURCE_CONTROL_PROVIDER", "azure_devops")
    monkeypatch.setenv("STLC_TEST_MANAGEMENT_PROVIDER", "azure_devops")
    monkeypatch.setenv("STLC_WORK_TRACKING_CONNECTION", "work-primary")
    monkeypatch.setenv("STLC_SOURCE_CONTROL_CONNECTION", "source-primary")
    monkeypatch.setenv("STLC_TEST_MANAGEMENT_CONNECTION", "test-primary")

    bundle = build_integration_bundle(tmp_path)

    assert isinstance(bundle.work_tracking, AzureDevOpsWorkTrackingAdapter)
    assert isinstance(bundle.source_control, AzureDevOpsSourceControlAdapter)
    assert isinstance(bundle.test_management, AzureDevOpsTestManagementAdapter)
    assert bundle.work_tracking.connection_id == "work-primary"
    assert bundle.source_control.connection_id == "source-primary"
    assert bundle.test_management.connection_id == "test-primary"
    assert bundle.work_tracking.client is bundle.source_control.client
    assert bundle.source_control.client is bundle.test_management.client


def test_azure_work_tracking_produces_canonical_context_and_preserves_lifecycle(
    monkeypatch,
    tmp_path: Path,
) -> None:
    calls: list[tuple] = []

    class Client:
        project = "Project"

        def get_work_item_raw(self, work_item_id, expand="Relations"):
            calls.append(("raw", work_item_id, expand))
            return {
                "fields": {
                    "System.Title": "Checkout flow",
                    "System.Description": "Repository Project/ui-tests branch main",
                },
                "relations": [
                    {"rel": "ArtifactLink", "url": _branch_relation_url("repo-1", "main")},
                    {"rel": "AttachedFile", "url": "https://example.test/screenshot"},
                ],
            }

        def get_work_item_comments(self, work_item_id, top=100):
            calls.append(("comments", work_item_id, top))
            return {"comments": [{"text": "See the repository URL in this comment"}]}

        def get_work_item(self, work_item_id, include_comments=False):
            calls.append(("get", work_item_id, include_comments))
            return {"state": "New"}

        def workitem_update_fields(self, work_item_id, **kwargs):
            calls.append(("update", work_item_id, kwargs))
            return {"updated": {"id": work_item_id}}

        def workitem_set_agent_status(self, work_item_id, status, field_ref_name):
            calls.append(("status", work_item_id, status, field_ref_name))

        def workitem_extract_images(self, **kwargs):
            calls.append(("images", kwargs))
            return {"saved_count": 1}

        def attachment_upload(self, file_path):
            calls.append(("upload", file_path))
            return {"url": "https://example.test/attachment"}

        def workitem_attach(self, **kwargs):
            calls.append(("attach", kwargs))

    monkeypatch.setenv("ADO_AGENT_STATUS_FIELD", "Custom.AutomationState")
    client = Client()
    adapter = AzureDevOpsWorkTrackingAdapter(client, connection_id="azure-work")

    context = adapter.get_work_item_context("42")
    adapter.activate_if_new("42")
    adapter.set_agent_status("42", "Running")
    adapter.extract_work_item_images("42", "attachments/images", overwrite=True)
    trace = tmp_path / "trace.md"
    trace.write_text("trace", encoding="utf-8")
    adapter.attach_file("42", trace, comment="trace attached")

    assert context.reference.external_id == "42"
    assert context.reference.connection_id == "azure-work"
    assert context.title == "Checkout flow"
    assert "Repository Project/ui-tests branch main" in context.text
    assert context.comments == ("See the repository URL in this comment",)
    assert context.relation_urls == (
        _branch_relation_url("repo-1", "main"),
        "https://example.test/screenshot",
    )
    assert ("update", 42, {"state": "Active"}) in calls
    assert ("status", 42, "Running", "Custom.AutomationState") in calls
    assert (
        "images",
        {"work_item_id": 42, "output_path": "attachments/images", "overwrite": True},
    ) in calls
    assert (
        "attach",
        {
            "id": 42,
            "attachment_url": "https://example.test/attachment",
            "comment": "trace attached",
        },
    ) in calls


def test_azure_source_control_discovers_structured_url_and_natural_language_repositories() -> None:
    metadata = {
        repository: {
            "id": repository,
            "name": repository,
            "defaultBranch": "refs/heads/main",
            "project": {"name": "Project"},
        }
        for repository in ("repo-1", "repo-2", "repo-3", "repo-4", "repo-5")
    }

    class Client:
        org_url = "https://dev.azure.com/org"
        organization = "org"
        project = "Project"
        pat = "secret"

        def _request(self, method, path):
            return metadata[unquote(path.rsplit("/", 1)[-1])]

    client = Client()
    adapter = AzureDevOpsSourceControlAdapter(
        client,
        connection_id="azure-source",
        client_factory=lambda project: client,
    )
    context = _work_item_context(
        provider="jira",
        connection_id="jira-work",
        text=(
            "<a href='https://dev.azure.com/org/Project/_git/repo-2?version=GBrelease%2Ftwo'>code</a>",
            "Repository Project/repo-3 branch develop.",
            "https://github.com/example/not-approved",
        ),
        comments=(
            "Use https://dev.azure.com/org/Project/_git/repo-4?version=GBbugfix%2Fx",
            "The repo is repo-5, branch main.",
        ),
        relation_urls=(_branch_relation_url("repo-1", "feature/one"),),
    )

    repositories = adapter.discover_repositories(context)

    assert [repository.repository_id for repository in repositories] == [
        "repo-1",
        "repo-2",
        "repo-4",
        "repo-3",
        "repo-5",
    ]
    assert [repository.branch for repository in repositories] == [
        "feature/one",
        "release/two",
        "bugfix/x",
        "develop",
        "main",
    ]
    assert [repository.provenance for repository in repositories] == [
        "structured_relation",
        "work_item_url",
        "comment_url",
        "natural_language_hint",
        "natural_language_hint",
    ]
    assert all(repository.provider == "azure_devops" for repository in repositories)
    assert all(repository.connection_id == "azure-source" for repository in repositories)


def test_azure_repository_discovery_supports_quoted_names_and_local_branch_association() -> None:
    metadata = {
        "QA Automation": {
            "id": "qa-id",
            "name": "QA Automation",
            "defaultBranch": "refs/heads/main",
            "project": {"name": "Project"},
        },
        "alpha": {
            "id": "alpha-id",
            "name": "alpha",
            "defaultBranch": "refs/heads/main",
            "project": {"name": "Project"},
        },
        "beta": {
            "id": "beta-id",
            "name": "beta",
            "defaultBranch": "refs/heads/main",
            "project": {"name": "Project"},
        },
    }

    class Client:
        org_url = "https://dev.azure.com/org"
        organization = "org"
        project = "Project"
        pat = "secret"

        def _request(self, method, path):
            return metadata[unquote(path.rsplit("/", 1)[-1])]

    client = Client()
    adapter = AzureDevOpsSourceControlAdapter(
        client,
        connection_id="azure-source",
        client_factory=lambda project: client,
    )

    repositories = adapter.discover_repositories(
        _work_item_context(
            text=(
                'Repository "QA Automation" branch release/1.',
                "Repository alpha; repository beta branch develop.",
            )
        )
    )

    assert [(repo.name, repo.branch) for repo in repositories] == [
        ("QA Automation", "release/1"),
        ("alpha", "main"),
        ("beta", "develop"),
    ]


def test_azure_repository_discovery_ignores_pull_request_artifacts() -> None:
    class Client:
        org_url = "https://dev.azure.com/org"
        organization = "org"
        project = "Project"
        pat = "secret"

        def _request(self, method, path):
            raise AssertionError("A pull-request artifact must not become a repository candidate")

    client = Client()
    adapter = AzureDevOpsSourceControlAdapter(
        client,
        connection_id="azure-source",
        client_factory=lambda project: client,
    )

    repositories = adapter.discover_repositories(
        _work_item_context(
            relation_urls=(
                "vstfs:///Git/PullRequestId/project-guid/repository-guid/2302",
            )
        )
    )

    assert repositories == []


def test_azure_structured_repository_resolution_preserves_cross_project_fallback() -> None:
    calls: list[tuple[str, str]] = []

    class Client:
        org_url = "https://dev.azure.com/org"
        organization = "org"
        pat = "secret"

        def __init__(self, project: str) -> None:
            self.project = project

        def _request(self, method, path):
            calls.append((self.project, unquote(path.rsplit("/", 1)[-1])))
            if self.project == "Project":
                raise RuntimeError("not in configured project")
            return {
                "id": "cross-repo",
                "name": "cross-repo",
                "defaultBranch": "refs/heads/main",
                "project": {"name": "OtherProject"},
            }

    client = Client("Project")
    adapter = AzureDevOpsSourceControlAdapter(
        client,
        connection_id="azure-source",
        client_factory=Client,
    )

    repositories = adapter.discover_repositories(
        _work_item_context(
            relation_urls=(
                _branch_relation_url("cross-repo", "release", project_id="other-project-id"),
            )
        )
    )

    assert calls == [
        ("Project", "cross-repo"),
        ("other-project-id", "cross-repo"),
    ]
    assert repositories[0].project == "OtherProject"
    assert repositories[0].branch == "release"


def test_azure_change_request_operations_are_normalized() -> None:
    calls: list[tuple[str, dict]] = []

    class Client:
        org_url = "https://dev.azure.com/org"
        organization = "org"
        project = "Project"
        pat = "secret"

        def pullrequest_find_active(self, **kwargs):
            calls.append(("find", kwargs))
            return {"pull_request_id": 7, "is_draft": True, "web_url": "https://example/pr/7"}

        def pullrequest_set_draft(self, **kwargs):
            calls.append(("draft", kwargs))
            return {"pull_request_id": 7, "is_draft": kwargs["is_draft"]}

        def pullrequest_create(self, **kwargs):
            calls.append(("create", kwargs))
            return {"pull_request_id": 8, "is_draft": kwargs["is_draft"]}

    client = Client()
    adapter = AzureDevOpsSourceControlAdapter(
        client,
        connection_id="azure-source",
        client_factory=lambda project: client,
    )
    repository = RepositoryReference(
        provider="azure_devops",
        connection_id="azure-source",
        repository_id="repo",
        name="repo",
        project="Project",
        branch="main",
        default_branch="main",
        clone_url="https://dev.azure.com/org/Project/_git/repo",
    )

    active = adapter.find_active_change_request(
        repository,
        source_branch="agent/wi-42-main",
        target_branch="main",
    )
    updated = adapter.set_change_request_draft(
        repository,
        change_request_id=7,
        is_draft=False,
    )
    created = adapter.create_change_request(
        repository,
        source_branch="agent/wi-42-main",
        target_branch="main",
        title="title",
        description="description",
        work_item=_work_item_context().reference,
        is_draft=True,
    )

    assert active == {
        "change_request_id": 7,
        "title": None,
        "status": None,
        "is_draft": True,
        "source_branch": None,
        "target_branch": None,
        "web_url": "https://example/pr/7",
    }
    assert updated["change_request_id"] == 7
    assert updated["is_draft"] is False
    assert created["change_request_id"] == 8
    assert calls[-1][1]["work_item_id"] == 42


def test_integration_bundle_exposes_only_canonical_tools() -> None:
    client = AzureDevOpsClient(
        "https://dev.azure.com/org",
        "Project",
        "secret",
    )
    work = AzureDevOpsWorkTrackingAdapter(client, connection_id="azure-work")
    tests = AzureDevOpsTestManagementAdapter(client, connection_id="azure-test")
    bundle = IntegrationBundle(
        settings=IntegrationSettings(),
        work_tracking=work,
        source_control=object(),
        test_management=tests,
    )

    assert set(bundle.make_tools(read_only=False)) == WORK_TOOL_NAMES | TEST_TOOL_NAMES
    assert set(bundle.make_tools(read_only=True)) == {
        "work_search",
        "work_get",
        "identity_resolve",
        "work_team_settings_get",
        "work_current_iteration",
        "work_attachments_download",
    }
    assert "azure_internal" not in bundle.make_tools(read_only=False)


def test_integration_bundle_rejects_provider_specific_tool_names() -> None:
    class Work:
        capabilities = frozenset()

        def make_tools(self, *, read_only=False):
            return {"jira_issue_get": object()}

    class Tests:
        capabilities = frozenset()

        def make_tools(self, *, read_only=False):
            return {}

    bundle = IntegrationBundle(
        settings=IntegrationSettings(),
        work_tracking=Work(),
        source_control=object(),
        test_management=Tests(),
    )

    with pytest.raises(ValueError, match="non-canonical tools: jira_issue_get"):
        bundle.make_tools()


def test_jira_integration_bundle_exposes_canonical_tools() -> None:
    client = JiraClient(
        "https://domain.atlassian.net",
        "bot@example.com",
        "token",
    )
    work = JiraWorkTrackingAdapter(client, connection_id="jira-work")
    tests = JiraTestManagementAdapter(client, connection_id="jira-test")
    bundle = IntegrationBundle(
        settings=IntegrationSettings(),
        work_tracking=work,
        source_control=object(),
        test_management=tests,
    )

    tools = bundle.make_tools(read_only=False)
    assert set(tools) == WORK_TOOL_NAMES | TEST_TOOL_NAMES
    validate_canonical_tool_schemas(tools)
    assert set(client.make_tools(read_only=False)) == set(tools)
    assert set(client.make_tools(read_only=True)) == WORK_READ_TOOL_NAMES
    assert all(tool.name == name for name, tool in tools.items())


def test_canonical_schema_rejects_provider_prefixed_tool_object() -> None:
    client = JiraClient("https://domain.atlassian.net", "bot@example.com", "token")
    tools = client.make_tools(read_only=True)
    tools["work_get"] = tools["work_search"]

    with pytest.raises(ValueError, match="different agent-facing name"):
        validate_canonical_tool_schemas(tools)


def test_work_tracking_comment_format_is_supplied_by_adapters(monkeypatch) -> None:
    monkeypatch.delenv("ADO_AGENT_IDENTITY_DISPLAY_NAMES", raising=False)
    monkeypatch.delenv("GITHUB_AGENT_LOGIN", raising=False)

    adapters = (
        AzureDevOpsWorkTrackingAdapter(object(), connection_id="ado-work"),
        JiraWorkTrackingAdapter(object(), connection_id="jira-work"),
        GitHubWorkTrackingAdapter(object(), connection_id="github-work"),
    )
    assert "rich-text HTML" in adapters[0].prompt_context()
    assert "Markdown" in adapters[1].prompt_context()
    assert "Markdown" in adapters[2].prompt_context()


def test_none_test_management_provider_produces_bundle_without_tools(monkeypatch, tmp_path: Path) -> None:
    from src.integrations.providers.none import NoOpTestManagementAdapter

    monkeypatch.setenv("ADO_ORG_URL", "https://dev.azure.com/org")
    monkeypatch.setenv("ADO_PROJECT", "Project")
    monkeypatch.setenv("ADO_PAT", "secret")
    monkeypatch.setenv("ADO_AUTH_MODE", "pat")
    settings = IntegrationSettings(test_management_provider="none")
    bundle = build_integration_bundle(tmp_path, settings=settings)

    assert isinstance(bundle.test_management, NoOpTestManagementAdapter)
    assert bundle.test_management.provider == "none"
    assert bundle.test_management.capabilities == frozenset()
    assert bundle.test_management.make_tools() == {}


def test_gitlab_adapters_implement_contract_shapes() -> None:
    from src.integrations.providers.gitlab import (
        GitLabSourceControlAdapter,
        GitLabTestManagementAdapter,
        GitLabWorkTrackingAdapter,
    )
    from src.tools.gitlab import GitLabClient

    client = GitLabClient(
        base_url="https://gitlab.example.com",
        token="test-token",
        default_project="test/proj",
    )
    work = GitLabWorkTrackingAdapter(client, connection_id="gitlab-work")
    source = GitLabSourceControlAdapter(client, connection_id="gitlab-source")
    tests = GitLabTestManagementAdapter(client, connection_id="gitlab-test")

    assert isinstance(work, WorkTrackingAdapter)
    assert isinstance(source, SourceControlAdapter)
    assert isinstance(tests, IntegrationTestManagementContract)

    assert tests.capabilities == frozenset()
    with pytest.raises(IntegrationAdapterNotImplemented):
        tests.make_tools()


def test_gitlab_repository_discovery_extracts_urls_and_hints() -> None:
    from src.integrations.providers.gitlab import GitLabSourceControlAdapter
    from src.tools.gitlab import GitLabClient

    class MockClient:
        base_url = "https://gitlab.example.com"
        token = "test-token"
        default_project = "test-org/main-repo"

        def get_project(self, project_id_or_path: str):
            return {
                "id": 999,
                "name": "auto-tests",
                "path_with_namespace": "test-org/auto-tests",
                "default_branch": "main",
                "http_url_to_repo": f"https://gitlab.example.com/test-org/auto-tests.git",
                "web_url": f"https://gitlab.example.com/test-org/auto-tests",
            }

    adapter = GitLabSourceControlAdapter(MockClient(), connection_id="gitlab-source")
    context = _work_item_context(
        provider="gitlab",
        connection_id="gitlab-work",
        text=("repository: test-org/auto-tests branch: feature/login",),
        relation_urls=("https://gitlab.example.com/test-org/auto-tests/-/tree/feature/login",),
    )

    repos = adapter.discover_repositories(context)
    assert len(repos) == 1
    repo = repos[0]
    assert repo.provider == "gitlab"
    assert repo.name == "auto-tests"
    assert repo.branch == "feature/login"
    assert repo.clone_url == "https://gitlab.example.com/test-org/auto-tests.git"


def test_gitlab_git_auth_environment() -> None:
    from src.integrations.providers.gitlab import GitLabSourceControlAdapter
    from src.tools.gitlab import GitLabClient

    client = GitLabClient(base_url="https://gitlab.example.com", token="my-token", default_project="p")
    adapter = GitLabSourceControlAdapter(client, connection_id="gitlab-source")
    env = adapter.git_auth_environment()

    assert env["GIT_CONFIG_KEY_0"] == "http.https://gitlab.example.com/.extraHeader"
    assert "Authorization: Basic" in env["GIT_CONFIG_VALUE_0"]
    assert env["GIT_CONFIG_KEY_1"] == "http.https://gitlab.example.com/.extraHeader"
    assert "PRIVATE-TOKEN: my-token" in env["GIT_CONFIG_VALUE_1"]
    assert env["GIT_TERMINAL_PROMPT"] == "0"
