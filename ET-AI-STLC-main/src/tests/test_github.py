from __future__ import annotations

import io
import json
import sys
from types import SimpleNamespace
from urllib import error

import pytest

from src.integrations.config import IntegrationSettings
from src.integrations.models import (
    ExternalReference,
    RepositoryReference,
    WorkItemContext,
)
from src.integrations.providers import PROVIDER_REGISTRATIONS
from src.integrations.providers.azure_devops import AzureDevOpsTestManagementAdapter
from src.integrations.providers.github import (
    GitHubSourceControlAdapter,
    GitHubTestManagementAdapter,
    GitHubWorkTrackingAdapter,
)
from src.integrations.registry import build_integration_bundle
from src.integrations.tool_names import validate_canonical_tool_schemas
from src.tools.github import GitHubAuthentication, GitHubClient, GitHubError


def client(repository: str = "acme/tests") -> GitHubClient:
    return GitHubClient(
        repository,
        authentication=GitHubAuthentication(access_token="secret"),
    )


def test_github_registration_implements_every_adapter_role() -> None:
    registration = PROVIDER_REGISTRATIONS["github"]
    assert registration.work_tracking is not None
    assert registration.source_control is not None
    assert registration.event is not None
    assert registration.test_management is not None


def test_authentication_prefers_token_and_git_auth_is_process_scoped() -> None:
    auth = GitHubAuthentication(access_token="secret")
    assert auth.authorization_header("acme/tests") == "Bearer secret"
    env = client().git_auth_environment()
    assert env["GIT_CONFIG_KEY_0"] == "credential.helper"
    assert env["GIT_CONFIG_VALUE_0"] == ""
    assert env["GIT_CONFIG_KEY_1"] == "http.https://github.com/.extraheader"
    assert "secret" not in env["GIT_CONFIG_VALUE_1"]


def test_github_app_authentication_caches_installation_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def json_request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if url.endswith("/installation"):
            return {"id": 123}
        return {"token": "installation-token", "expires_at": "2099-01-01T00:00:00Z"}

    monkeypatch.setitem(
        sys.modules,
        "jwt",
        SimpleNamespace(encode=lambda *args, **kwargs: "app-jwt"),
    )
    monkeypatch.setattr("src.tools.github._json_request", json_request)
    auth = GitHubAuthentication(app_id="7", private_key="private-key")
    assert auth.token_for_repository("acme/tests") == "installation-token"
    assert auth.token_for_repository("acme/tests") == "installation-token"
    assert [(method, url.rsplit("/", 1)[-1]) for method, url, _ in calls] == [
        ("GET", "installation"),
        ("POST", "access_tokens"),
    ]


def test_request_retries_transient_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return b'{"ok": true}'

    def urlopen(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise error.HTTPError(
                "https://api.github.com/test",
                503,
                "unavailable",
                {"Retry-After": "0"},
                io.BytesIO(b"unavailable"),
            )
        return Response()

    monkeypatch.setattr("src.tools.github.open_authenticated_request", urlopen)
    monkeypatch.setattr("src.tools.github.time.sleep", lambda _: None)
    assert client()._request("GET", "/test") == {"ok": True}
    assert calls == 2


def test_request_does_not_retry_validation_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def urlopen(*args, **kwargs):
        raise error.HTTPError(
            "https://api.github.com/test",
            422,
            "invalid",
            {},
            io.BytesIO(b'{"message":"invalid"}'),
        )

    monkeypatch.setattr("src.tools.github.open_authenticated_request", urlopen)
    with pytest.raises(GitHubError, match="422"):
        client()._request("POST", "/test", body={})


def test_request_does_not_replay_ambiguous_write_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def urlopen(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise error.HTTPError(
            "https://api.github.com/test", 503, "unavailable",
            {"Retry-After": "0"}, io.BytesIO(b"unavailable"),
        )

    monkeypatch.setattr("src.tools.github.open_authenticated_request", urlopen)
    with pytest.raises(GitHubError, match="503"):
        client()._request("POST", "/test", body={})
    assert calls == 1


def test_pagination_honors_top(monkeypatch: pytest.MonkeyPatch) -> None:
    github = client()
    requests: list[tuple[int, int]] = []

    def fake_request(method, path, *, query=None, body=None):
        requests.append((query["page"], query["per_page"]))
        if query["page"] == 1:
            return [{"id": value} for value in range(100)]
        return [{"id": 100}]

    monkeypatch.setattr(github, "_request", fake_request)
    assert len(github._paginate("/items", top=101)) == 101
    assert requests == [(1, 100), (2, 100)]


def test_canonical_github_tools_have_valid_names_and_schemas() -> None:
    github = client()
    work_adapter = GitHubWorkTrackingAdapter(github, connection_id="github-work")
    test_adapter = GitHubTestManagementAdapter(github, connection_id="github-test")
    read_tools = work_adapter.make_tools(read_only=True)
    assert set(read_tools) == {
        "work_search",
        "work_get",
        "identity_resolve",
        "work_team_settings_get",
        "work_current_iteration",
        "work_attachments_download",
    }
    assert set(github.make_tools()) == set(read_tools)
    validate_canonical_tool_schemas(read_tools)

    write_tools = work_adapter.make_tools(read_only=False)
    assert set(write_tools) == {
        *read_tools,
        "work_create",
        "work_update",
        "work_comment_add",
        "work_tags_add",
        "work_link",
        "defect_create_child",
    }
    validate_canonical_tool_schemas(write_tools)

    test_tools = test_adapter.make_tools(read_only=False)
    assert set(test_tools) == {
        "test_plan_list",
        "test_plan_create",
        "test_plan_update",
        "test_suite_create",
        "test_suite_update",
        "test_case_add_to_suite",
        "test_case_create",
        "test_case_update",
        "test_plan_publish_artifact",
        "test_cases_publish_artifact",
        "test_result_publish",
        "test_case_record_outcome",
        "test_result_link_defect",
    }
    validate_canonical_tool_schemas(test_tools)
    assert test_adapter.make_tools(read_only=True) == {}


def test_test_management_models_plan_suite_case_and_result_as_issues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = client()
    creates = []

    def create_issue(**kwargs):
        creates.append(kwargs)
        return {
            "created": {
                "id": len(creates) + 10,
                "title": kwargs["title"],
                "state": "open",
            }
        }

    monkeypatch.setattr(github, "create_issue", create_issue)
    monkeypatch.setattr(github, "_request", lambda *a, **k: {"id": 900})
    plan = github.testplan_create("Regression")
    suite = github.testsuite_create(plan["id"], "Checkout")
    case = github.testcase_create(
        title="Successful checkout",
        steps=[{"action": "Submit order", "expected": "Order is created"}],
        priority="P1",
    )
    assert creates[0]["tags"] == ["stlc:test-plan"]
    assert creates[1]["parent_issue_id"] == 900
    assert creates[1]["tags"] == ["stlc:test-suite"]
    assert "stlc:test-case" in creates[2]["tags"]
    assert "## Steps" in creates[2]["description"]
    assert creates[2]["priority"] == 1
    assert suite["id"] == 12
    assert case["created"]["id"] == 13

    monkeypatch.setattr(github, "_replace_test_label", lambda *a: {})
    monkeypatch.setattr(
        github,
        "add_comment",
        lambda *a, **k: {"id": 77, "text": a[1]},
    )
    result = github.testresult_publish(
        outcome="Passed",
        test_case_id="13",
        duration_ms=125,
        comment="Verified in CI",
    )
    assert result["run_id"] == "github-77"
    assert result["result_id"] == "13"
    assert result["outcome"] == "Passed"


def test_test_case_description_update_preserves_existing_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = client()
    monkeypatch.setattr(
        github,
        "get_issue",
        lambda *a, **k: {
            "id": 13,
            "body": "Old description\n\n## Steps\n\n1. Submit order",
            "tags": ["stlc:test-case"],
        },
    )
    captured = {}

    def request(method, path, *, query=None, body=None):
        captured.update(body)
        return {
            "number": 13,
            "title": "Successful checkout",
            "body": body["body"],
            "state": "open",
            "labels": [{"name": "stlc:test-case"}],
        }

    monkeypatch.setattr(github, "_request", request)
    github.testcase_update("13", description="Updated description")
    assert captured["body"] == "Updated description\n\n## Steps\n\n1. Submit order"


def test_test_management_publishes_plan_and_design_artifacts(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    github = GitHubClient(
        "acme/tests",
        authentication=GitHubAuthentication(access_token="secret"),
        path_resolve_anchor=tmp_path,
    )
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(
        json.dumps(
            {
                "artifact_type": "test_plan",
                "title": "Regression",
                "objective": "Cover checkout",
                "suites": [{"name": "Checkout", "scenarios": []}],
            }
        ),
        encoding="utf-8",
    )
    suites = []
    monkeypatch.setattr(
        github,
        "testplan_create",
        lambda name, **kwargs: {
            "id": 20,
            "name": name,
            "state": "open",
            "root_suite": {"id": 20, "name": name},
        },
    )
    monkeypatch.setattr(
        github,
        "testsuite_create",
        lambda plan_id, name: (
            suites.append((plan_id, name)) or {"id": 21, "name": name}
        ),
    )
    monkeypatch.setattr(github, "add_comment", lambda *a, **k: {"id": 1})
    published_plan = github.publish_test_plan_artifact(
        work_item_id="5", file_path="plan.json"
    )
    assert published_plan["plan_action"] == "created"
    assert suites == [(20, "Checkout")]

    design_file = tmp_path / "design.json"
    design_file.write_text(
        json.dumps(
            {
                "artifact_type": "test_design",
                "title": "Checkout cases",
                "suites": [
                    {
                        "name": "Checkout",
                        "test_cases": [
                            {
                                "title": "Successful checkout",
                                "steps": [
                                    {
                                        "action": "Submit order",
                                        "expected": "Order is created",
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    links = []
    memberships = []
    monkeypatch.setattr(
        github,
        "testsuite_create",
        lambda *a, **k: {"id": 30, "name": "Checkout"},
    )
    monkeypatch.setattr(
        github,
        "testcase_create",
        lambda **kwargs: {
            "created": {"id": 31, "title": kwargs["title"], "state": "open"}
        },
    )
    monkeypatch.setattr(
        github,
        "link_issues",
        lambda *args, **kwargs: links.append((args, kwargs)) or {"linked": True},
    )
    monkeypatch.setattr(
        github,
        "testcase_add_to_suite",
        lambda *args: memberships.append(args) or {"linked": True},
    )
    published_cases = github.publish_test_cases_from_artifact(
        work_item_id="5",
        file_path="design.json",
        plan_id="20",
    )
    assert published_cases["created_count"] == 1
    assert links[0][0] == ("5", 31)
    assert memberships == [("20", 30, 31)]


def test_get_issue_normalizes_comments_and_rejects_pull_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = client()

    def fake_request(method, path, *, query=None, body=None):
        return {
            "number": 12,
            "title": "Test checkout",
            "body": "Use the repository",
            "state": "open",
            "labels": [{"name": "bug"}],
            "assignees": [{"login": "alice"}],
            "html_url": "https://github.com/acme/tests/issues/12",
        }

    monkeypatch.setattr(github, "_request", fake_request)
    monkeypatch.setattr(
        github,
        "_paginate",
        lambda *args, **kwargs: [
            {"id": 1, "user": {"login": "bob"}, "created_at": "now", "body": "comment"}
        ],
    )
    issue = github.get_issue("12")
    assert issue["id"] == 12
    assert issue["assigned_to"] == "alice"
    assert issue["comments"][0]["text"] == "comment"

    monkeypatch.setattr(
        github,
        "_request",
        lambda *a, **k: {"number": 12, "pull_request": {"url": "pull"}},
    )
    with pytest.raises(GitHubError, match="pull request"):
        github.get_issue("12", include_comments=False)


def test_team_settings_and_current_iteration_use_repository_milestone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = client()
    monkeypatch.setattr(
        github,
        "repository_metadata",
        lambda: {
            "full_name": "acme/tests",
            "default_branch": "main",
            "owner": {"login": "acme"},
        },
    )
    monkeypatch.setattr(
        github,
        "_paginate",
        lambda *a, **k: [
            {
                "number": 7,
                "title": "Sprint 7",
                "state": "open",
                "due_on": "2026-09-30T00:00:00Z",
            }
        ],
    )
    assert github.teamsettings_get("QA")["default_branch"] == "main"
    iteration = github.iteration_current("QA")
    assert iteration["count"] == 1
    assert iteration["iterations"][0]["name"] == "Sprint 7"


def test_create_issue_maps_iteration_to_milestone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = client()
    monkeypatch.setattr(
        github,
        "_paginate",
        lambda *a, **k: [{"number": 7, "title": "Sprint 7"}],
    )
    captured = {}

    def request(method, path, *, query=None, body=None):
        captured.update(body)
        return {
            "number": 42,
            **body,
            "milestone": {"number": body["milestone"], "title": "Sprint 7"},
            "state": "open",
        }

    monkeypatch.setattr(github, "_request", request)
    github.create_issue(
        work_item_type="Issue",
        title="Test checkout",
        iteration_path="sprint 7",
    )
    assert captured["milestone"] == 7


def test_create_child_defect_uses_native_parent_issue_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = client()
    captured = {}
    monkeypatch.setattr(github, "_request", lambda *a, **k: {"id": 987, "number": 7})

    def create_issue(**kwargs):
        captured.update(kwargs)
        return {"created": {"id": 8}}

    monkeypatch.setattr(github, "create_issue", create_issue)
    result = github.create_child_defect(
        parent_work_item_id="7",
        title="Defect",
        description="Broken",
    )
    assert result["created"]["id"] == 8
    assert captured["parent_issue_id"] == 987
    assert captured["work_item_type"] == "bug"


def test_work_tracking_context_keeps_repository_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = client()
    monkeypatch.setattr(
        github,
        "get_issue",
        lambda *a, **k: {
            "id": 42,
            "url": "https://github.com/acme/tests/issues/42",
            "title": "Run tests",
            "body": "Repository https://github.com/acme/tests/tree/release",
            "comments": [{"text": "See https://github.com/acme/api"}],
        },
    )
    adapter = GitHubWorkTrackingAdapter(github, connection_id="github-work")
    context = adapter.get_work_item_context("42")
    assert context.reference.external_id == "42"
    assert context.reference.namespace == "acme/tests"
    assert context.relation_urls == (
        "https://github.com/acme/tests/tree/release",
        "https://github.com/acme/api",
    )


def test_repository_discovery_uses_issue_repo_urls_and_ignores_pull_urls() -> None:
    clients: dict[str, GitHubClient] = {}

    def factory(repository: str) -> GitHubClient:
        if repository not in clients:
            value = client(repository)
            value.repository_metadata = lambda repo=repository: {
                "id": f"id-{repo}",
                "name": repo.split("/")[1],
                "full_name": repo,
                "owner": {"login": repo.split("/")[0]},
                "default_branch": "main",
                "clone_url": f"https://github.com/{repo}.git",
            }
            clients[repository] = value
        return clients[repository]

    adapter = GitHubSourceControlAdapter(
        factory("acme/tests"),
        connection_id="github-source",
        client_factory=factory,
    )
    context = WorkItemContext(
        reference=ExternalReference(
            provider="github",
            connection_id="github-work",
            kind="work_item",
            external_id="42",
            namespace="acme/tests",
            url="https://github.com/acme/tests/issues/42",
        ),
        text=(
            "Use `https://github.com/acme/api/tree/release` and ignore https://github.com/acme/tests/pull/9",
        ),
        comments=("repository web branch develop",),
    )
    repositories = adapter.discover_repositories(context)
    assert [(item.metadata["full_name"], item.branch) for item in repositories] == [
        ("acme/tests", "main"),
        ("acme/api", "release"),
        ("acme/web", "develop"),
    ]


def test_change_request_operations_are_normalized_and_link_same_repo_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = client()
    captured = {}

    def create_pull_request(**kwargs):
        captured.update(kwargs)
        return {
            "number": 9,
            "title": kwargs["title"],
            "state": "open",
            "draft": kwargs["is_draft"],
            "head": {"ref": kwargs["source_branch"]},
            "base": {"ref": kwargs["target_branch"]},
            "html_url": "https://github.com/acme/tests/pull/9",
        }

    monkeypatch.setattr(github, "create_pull_request", create_pull_request)
    adapter = GitHubSourceControlAdapter(
        github,
        connection_id="github-source",
        client_factory=lambda _: github,
    )
    repository = RepositoryReference(
        provider="github",
        connection_id="github-source",
        repository_id="1",
        name="tests",
        project="acme",
        branch="main",
        default_branch="main",
        clone_url="https://github.com/acme/tests.git",
        metadata={"full_name": "acme/tests"},
    )
    result = adapter.create_change_request(
        repository,
        source_branch="agent/42",
        target_branch="main",
        title="Add tests",
        description="Adds coverage.",
        work_item=ExternalReference(
            provider="github",
            connection_id="github-work",
            kind="work_item",
            external_id="42",
            namespace="acme/tests",
        ),
        is_draft=True,
    )
    assert result == {
        "change_request_id": 9,
        "title": "Add tests",
        "status": "open",
        "is_draft": True,
        "source_branch": "agent/42",
        "target_branch": "main",
        "web_url": "https://github.com/acme/tests/pull/9",
    }
    assert captured["description"].endswith("Closes #42")


def test_pull_request_draft_transition_uses_github_graphql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = client()
    calls = []

    def request(method, path, *, query=None, body=None):
        calls.append((method, path, body))
        if path == github.graphql_url:
            return {
                "data": {"convertPullRequestToDraft": {"pullRequest": {"id": "PR_1"}}}
            }
        return {
            "number": 9,
            "node_id": "PR_1",
            "draft": len(calls) > 2,
        }

    monkeypatch.setattr(github, "_request", request)
    assert github.set_pull_request_draft("9", True)["draft"] is True
    assert "convertPullRequestToDraft" in calls[1][2]["query"]


def test_media_parser_accepts_github_uploaded_images() -> None:
    url = "https://github.com/user-attachments/assets/1234"
    assert client()._media_urls(f"![proof]({url})") == [url]
    assert client()._media_urls(f"[results.zip]({url})") == [url]


def test_media_download_rejects_untrusted_hosts_and_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = client()
    openers = []
    monkeypatch.setattr(
        "src.tools.github.request.build_opener",
        lambda handler: openers.append(handler),
    )
    with pytest.raises(ValueError, match="host is not allowed"):
        github._download_media("https://127.0.0.1/admin")
    assert openers == []

    class RedirectingOpener:
        def __init__(self, handler):
            self.handler = handler

        def open(self, req, timeout):
            return self.handler.redirect_request(
                req,
                None,
                302,
                "Found",
                {},
                "https://internal.example/secrets",
            )

    monkeypatch.setattr("src.tools.github.request.build_opener", RedirectingOpener)
    with pytest.raises(ValueError, match="host is not allowed"):
        github._download_media("https://github.com/user-attachments/assets/1234")


def test_all_github_bundle_shares_one_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "github-token")
    settings = IntegrationSettings(
        work_tracking_provider="github",
        source_control_provider="github",
        test_management_provider="github",
        event_provider="github",
    )
    bundle = build_integration_bundle(
        tmp_path,
        project_override="acme/issues",
        settings=settings,
    )
    assert isinstance(bundle.work_tracking, GitHubWorkTrackingAdapter)
    assert isinstance(bundle.test_management, GitHubTestManagementAdapter)
    assert bundle.work_tracking.client is bundle.source_control.client
    assert bundle.source_control.client is bundle.test_management.client
    assert bundle.test_management.client.repository == "acme/issues"
    assert {
        "work_get",
        "test_plan_create",
        "test_case_create",
        "test_result_publish",
    } <= set(bundle.make_tools(read_only=False))


def test_mixed_github_and_azure_bundle_keeps_provider_project_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "github-token")
    monkeypatch.setenv("ADO_ORG_URL", "https://dev.azure.com/acme")
    monkeypatch.setenv("ADO_PROJECT", "Test Project")
    monkeypatch.setenv("ADO_PAT", "ado-token")
    monkeypatch.setenv("ADO_AUTH_MODE", "pat")
    settings = IntegrationSettings(
        work_tracking_provider="github",
        source_control_provider="github",
        test_management_provider="azure_devops",
    )
    bundle = build_integration_bundle(
        tmp_path,
        project_override="acme/issues",
        settings=settings,
    )
    assert isinstance(bundle.work_tracking, GitHubWorkTrackingAdapter)
    assert bundle.work_tracking.client.repository == "acme/issues"
    assert isinstance(bundle.test_management, AzureDevOpsTestManagementAdapter)
    assert bundle.test_management.client.project == "Test Project"
