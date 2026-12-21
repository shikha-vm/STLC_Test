from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest

from src.integrations.models import ExternalReference, WorkItemContext
from src.integrations.providers.jira import (
    JiraEventAdapter,
    JiraSourceControlAdapter,
    JiraWorkTrackingAdapter,
)
from src.tools.jira import (
    JiraClient,
    adf_to_text,
    html_to_markdown,
    markdown_to_adf,
    parse_inline_markdown,
)


@pytest.fixture
def client() -> JiraClient:
    return JiraClient(
        base_url="https://example.atlassian.net",
        email="agent-bot@example.com",
        api_token="jira-token-secret",
    )


# ---------------------------------------------------------------------------
# ADF & Markdown Conversion Utilities
# ---------------------------------------------------------------------------

def test_html_to_markdown_converts_common_elements() -> None:
    html_input = "<h1>Title</h1><p>Hello <b>bold</b> and <i>italic</i></p><br><hr>"
    md = html_to_markdown(html_input)
    assert "# Title" in md
    assert "**bold**" in md
    assert "---" in md


def test_markdown_to_adf_structure() -> None:
    md_input = "# Heading 1\n\nThis is a **bold** paragraph with [link](https://example.com)."
    adf = markdown_to_adf(md_input)
    assert adf["type"] == "doc"
    assert adf["version"] == 1
    assert len(adf["content"]) >= 2
    assert adf["content"][0]["type"] == "heading"
    assert adf["content"][0]["attrs"]["level"] == 1


def test_adf_to_text_roundtrip() -> None:
    adf = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "Extracted plain text description."}
                ],
            }
        ],
    }
    extracted = adf_to_text(adf)
    assert "Extracted plain text description." in extracted


# ---------------------------------------------------------------------------
# JiraClient CRUD & Work Item Operations
# ---------------------------------------------------------------------------

def test_get_issue_returns_normalized_fields(client: JiraClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_request(method, endpoint, params=None, body=None, headers=None):
        assert method == "GET"
        assert endpoint == "/rest/api/3/issue/SCRUM-100"
        return {
            "id": "10001",
            "key": "SCRUM-100",
            "fields": {
                "issuetype": {"name": "Story"},
                "summary": "Implement OAuth flow",
                "status": {"name": "In Progress"},
                "assignee": {"displayName": "QE Agent Bot", "emailAddress": "agent-bot@example.com"},
                "updated": "2026-06-04T12:00:00Z",
                "labels": ["stlc-tested"],
                "description": {
                    "type": "doc",
                    "version": 1,
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [{"type": "text", "text": "Detailed story requirements"}],
                        }
                    ],
                },
                "comment": {
                    "comments": [
                        {
                            "id": "20001",
                            "author": {"displayName": "Reviewer"},
                            "created": "2026-06-04T13:00:00Z",
                            "body": "Please add unit tests",
                        }
                    ]
                },
                "attachment": [],
                "issuelinks": [],
            },
        }

    monkeypatch.setattr(client, "_request", fake_request)
    issue = client.get_issue("SCRUM-100", include_comments=True)
    assert issue["key"] == "SCRUM-100"
    assert issue["state"] == "In Progress"
    assert "Detailed story requirements" in issue["body"]
    assert len(issue["comments"]) == 1
    assert issue["comments"][0]["text"] == "Please add unit tests"


def test_search_issues_builds_valid_jql(client: JiraClient, monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    def fake_request(method, endpoint, params=None, body=None, headers=None):
        assert method == "POST"
        assert endpoint == "/rest/api/3/search/jql"
        captured["body"] = body
        return {
            "issues": [
                {
                    "id": "10001",
                    "key": "SCRUM-101",
                    "fields": {
                        "summary": "Fix validation bug",
                        "status": {"name": "Open"},
                        "issuetype": {"name": "Bug"},
                        "assignee": None,
                        "updated": "2026-06-04",
                        "labels": ["regression"],
                    },
                }
            ],
            "nextPageToken": "token-page-2",
        }

    monkeypatch.setattr(client, "_request", fake_request)
    res = client.search_issues(
        query="Fix validation",
        work_item_types=["Bug"],
        states=["Open"],
        next_page_token="token-page-1",
    )
    assert "issuetype in ('Bug')" in captured["body"]["jql"]
    assert "status in ('Open')" in captured["body"]["jql"]
    assert captured["body"]["nextPageToken"] == "token-page-1"
    assert res["count"] == 1
    assert res["items"][0]["key"] == "SCRUM-101"
    assert res["next_page_token"] == "token-page-2"


def test_create_issue_invokes_post(client: JiraClient, monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    def fake_request(method, endpoint, params=None, body=None, headers=None):
        assert method == "POST"
        assert endpoint == "/rest/api/3/issue"
        captured["body"] = body
        return {"id": "10002", "key": "SCRUM-102"}

    monkeypatch.setattr(client, "_request", fake_request)
    res = client.create_issue("SCRUM", "Automated Defect Title", "Description body", "Bug")
    assert res["key"] == "SCRUM-102"
    assert captured["body"]["fields"]["summary"] == "Automated Defect Title"
    assert captured["body"]["fields"]["issuetype"]["name"] == "Bug"


def test_transition_issue_resolves_and_posts(client: JiraClient, monkeypatch: pytest.MonkeyPatch) -> None:
    post_payload = {}

    def fake_request(method, endpoint, params=None, body=None, headers=None):
        if method == "GET" and "/transitions" in endpoint:
            return {
                "transitions": [
                    {"id": "21", "name": "In Progress"},
                    {"id": "31", "name": "Done"},
                ]
            }
        if method == "POST" and "/transitions" in endpoint:
            post_payload["body"] = body
            return {}
        raise ValueError(f"Unexpected request: {method} {endpoint}")

    monkeypatch.setattr(client, "_request", fake_request)
    result = client.transition_issue("SCRUM-100", "Done")
    assert result["status"] == "success"
    assert post_payload["body"]["transition"]["id"] == "31"


def test_testresult_publish_attaches_evidence(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    screenshot = tmp_path / "screenshot.png"
    screenshot.write_bytes(b"screenshot-binary-data")
    attached: list[tuple[str, str]] = []

    monkeypatch.setattr(client, "get_issue", lambda *args, **kwargs: {"tags": "test-case"})
    monkeypatch.setattr(client, "update_issue", lambda *args, **kwargs: {"status": "success"})
    monkeypatch.setattr(client, "add_comment", lambda *args, **kwargs: {"comment_id": "77"})
    monkeypatch.setattr(
        client,
        "_resolve_tool_output_path",
        lambda path: screenshot if path == "artifacts/screenshot.png" else tmp_path / path,
    )
    monkeypatch.setattr(
        client,
        "add_attachment",
        lambda issue_key, file_path: attached.append((issue_key, file_path)) or {"ok": True},
    )

    result = client.testresult_publish(
        outcome="Pass",
        test_case_id="TEST-456",
        attachment_file_paths=["artifacts/screenshot.png"],
    )

    assert result["attachments_added"] == 1
    assert result["run_id"] == "jira-77"
    assert attached == [("TEST-456", str(screenshot))]


def test_jira_result_preserves_record_id_when_evidence_upload_fails(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    video = tmp_path / "evidence.webm"
    video.write_bytes(b"video")
    monkeypatch.setattr(client, "_resolve_tool_output_path", lambda _: video)
    monkeypatch.setattr(client, "get_issue", lambda *args, **kwargs: {"tags": "test-case,test-failed,stlc:test-result:failed"})
    updates = []
    monkeypatch.setattr(client, "update_issue", lambda *args: updates.append(args))
    monkeypatch.setattr(client, "add_comment", lambda *args: {"comment_id": "88"})
    monkeypatch.setattr(client, "add_attachment", lambda *args: (_ for _ in ()).throw(RuntimeError("upload failed")))
    result = client.testresult_publish("Passed", "QA-20", attachment_file_paths=["video.webm"])
    assert result["run_id"] == "jira-88"
    assert result["result_id"] == "QA-20"
    assert result["attachments_added"] == 0
    assert "upload failed" in result["warnings"][0]
    assert updates[0][1]["labels"] == ["test-case", "stlc:test-result:passed"]


def test_jira_identity_resolution_rejects_ambiguous_or_partial_matches(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "_request", lambda *args, **kwargs: [
        {"accountId": "one", "displayName": "Alex Lee"},
        {"accountId": "two", "displayName": "Alex Lee"},
    ])
    with pytest.raises(ValueError, match="exactly one"):
        client.resolve_identity("Alex Lee")
    with pytest.raises(ValueError, match="exactly one"):
        client.resolve_identity("Alex")


def test_jira_agent_status_preserves_labels_and_honors_custom_field(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    monkeypatch.setattr(client, "get_issue", lambda *args, **kwargs: {
        "tags": "business-label, agent-queued, test-case"
    })
    monkeypatch.setattr(client, "workitem_set_field", lambda *args: calls.append(args) or {"ok": True})
    client.workitem_set_agent_status("QA-1", "Running")
    assert calls[0] == ("QA-1", "labels", ["business-label", "test-case", "agent-running"])
    client.workitem_set_agent_status("QA-1", "Succeeded", field_ref_name="customfield_10010")
    assert calls[1] == ("QA-1", "customfield_10010", "Succeeded")


def test_jira_get_issue_fetches_latest_comments_when_embedded_page_is_incomplete(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def fake_request(method, endpoint, params=None, **kwargs):
        calls.append((endpoint, params))
        if endpoint.endswith("/comment"):
            return {"comments": [{"id": "100", "body": "Latest decision"}]}
        return {
            "id": "1", "key": "QA-1",
            "fields": {"comment": {"total": 100, "comments": [{"id": "1", "body": "Old"}]}},
        }

    monkeypatch.setattr(client, "_request", fake_request)
    issue = client.get_issue("QA-1", comments_top=10)
    assert issue["comments"][0]["text"] == "Latest decision"
    assert calls[1] == ("/rest/api/3/issue/QA-1/comment", {"startAt": 90, "maxResults": 10})


def test_jira_work_item_context_uses_untruncated_requirements(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested = {}

    def fake_get_issue(issue_key, **kwargs):
        requested.update(kwargs)
        return {"key": issue_key, "title": "Story", "body": "A" * 5000, "comments": []}

    monkeypatch.setattr(client, "get_issue", fake_get_issue)
    context = JiraWorkTrackingAdapter(client, connection_id="jira-work").get_work_item_context("QA-1")
    assert len(context.text[0]) == 5000
    assert requested["max_field_chars"] is None
    assert requested["max_comment_chars"] is None


def test_jira_test_case_step_update_preserves_existing_purpose(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    updates = []
    monkeypatch.setattr(client, "get_issue", lambda *args, **kwargs: {
        "body": "Purpose and preconditions\n\nSteps:\n1. Existing step", "tags": "test-case",
    })
    monkeypatch.setattr(client, "_request", lambda method, endpoint, body=None: updates.append(body))
    client.testcase_update("QA-20", steps=[{"action": "Submit", "expected": "Saved"}])
    assert "Purpose and preconditions" in adf_to_text(updates[0]["fields"]["description"])
    assert "Submit" in adf_to_text(updates[0]["fields"]["description"])
    assert "Existing step" not in adf_to_text(updates[0]["fields"]["description"])


def test_jira_repository_discovery_requires_explicit_branch_and_clone_url(
    client: JiraClient,
) -> None:
    adapter = JiraSourceControlAdapter(
        client,
        connection_id="jira-source-custom",
        allowed_repositories=["github:acme/tests"],
    )
    context = WorkItemContext(
        reference=ExternalReference("jira", "jira-work", "work_item", "QA-1"),
        text=(
            "https://github.com/acme/tests/pull/4 "
            "https://github.com/acme/tests/issues/5 "
            "`https://github.com/acme/tests/tree/feature/referral` "
            "https://github.com/acme/unapproved/tree/main "
            "repository acme/other branch main",
        ),
    )
    repos = adapter.discover_repositories(context)
    assert [(repo.provider, repo.connection_id, repo.branch, repo.clone_url) for repo in repos] == [
        ("github", "jira-source-custom", "feature/referral", "https://github.com/acme/tests.git")
    ]
    assert repos[0].default_branch == ""


def test_jira_source_requires_repository_allowlist(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("JIRA_SOURCE_REPOSITORIES", raising=False)
    with pytest.raises(ValueError, match="JIRA_SOURCE_REPOSITORIES"):
        JiraSourceControlAdapter(client, connection_id="jira-source")


@pytest.mark.parametrize(
    ("url", "approved", "expected"),
    [
        (
            "https://gitlab.com/acme/qa/tests/-/tree/release/one",
            "gitlab:acme/qa/tests",
            ("gitlab", "acme/qa/tests", "release/one", "https://gitlab.com/acme/qa/tests.git"),
        ),
        (
            "https://dev.azure.com/acme/Quality/_git/tests?version=GBfeature%2Fone",
            "azure_devops:acme/Quality/tests",
            ("azure_devops", "acme/Quality/tests", "feature/one", "https://dev.azure.com/acme/Quality/_git/tests"),
        ),
    ],
)
def test_jira_repository_discovery_normalizes_supported_git_urls(
    client: JiraClient, url: str, approved: str, expected: tuple[str, str, str, str]
) -> None:
    adapter = JiraSourceControlAdapter(
        client, connection_id="jira-source", allowed_repositories=[approved]
    )
    repo = adapter._repository_from_url(url, "structured_relation", url)
    assert repo is not None
    assert (repo.provider, repo.repository_id, repo.branch, repo.clone_url) == expected


def test_jira_plan_publication_reuses_explicit_plan_and_suites(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({
        "artifact_type": "test_plan", "title": "QA plan", "objective": "Verify checkout",
        "external_plan_id": "QA-10",
        "suites": [{"name": "Checkout", "external_suite_id": "QA-11", "scenarios": [{"title": "Success"}]}],
    }))
    calls = []
    monkeypatch.setattr(client, "_resolve_tool_output_path", lambda _: path)
    monkeypatch.setattr(client, "update_issue", lambda *args: calls.append(("update", args)))
    monkeypatch.setattr(client, "workitem_add_tags", lambda *args: calls.append(("labels", args)))
    monkeypatch.setattr(client, "testsuite_update", lambda *args: calls.append(("suite", args)) or {"id": args[1]})
    monkeypatch.setattr(client, "create_issue", lambda **kwargs: pytest.fail("must reuse plan"))
    result = client.publish_test_plan_artifact("QA-1", "plan.json")
    assert result["plan_action"] == "updated"
    assert result["plan_issue_key"] == "QA-10"
    assert result["updated_suites"] == [{"id": "QA-11"}]
    assert ("suite", ("QA-10", "QA-11", "Checkout")) in calls


def test_jira_case_publication_updates_external_case_without_creating(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "cases.json"
    path.write_text(json.dumps({
        "artifact_type": "test_design", "title": "Checkout",
        "suites": [{"name": "Checkout", "test_cases": [{
            "title": "Success", "external_test_case_id": "QA-20",
            "steps": [{"action": "Submit", "expected": "Saved"}],
        }]}],
    }))
    monkeypatch.setattr(client, "_resolve_tool_output_path", lambda _: path)
    monkeypatch.setattr(client, "testcase_update", lambda id, **kwargs: {"updated": {"key": id, "title": kwargs["title"]}})
    monkeypatch.setattr(client, "testcase_create", lambda **kwargs: pytest.fail("must reuse case"))
    result = client.publish_test_cases_from_artifact("QA-1", "cases.json", plan_id="QA-10")
    assert result["created_count"] == 0
    assert result["updated_count"] == 1
    assert result["updated_test_cases"][0]["key"] == "QA-20"


def test_jira_record_outcome_forwards_run_context_and_promotes_passed_case(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    monkeypatch.setattr(client, "testresult_publish", lambda **kwargs: calls.append(kwargs) or {"run_id": "jira-77"})
    monkeypatch.setattr(client, "testcase_update", lambda *args, **kwargs: calls.append((args, kwargs)) or {"updated": True})
    tool = client.make_tools(read_only=False)["test_case_record_outcome"]
    result = tool.invoke({
        "test_case_id": "QA-20", "outcome": "Passed", "run_name": "Regression",
        "plan_id": "QA-10", "comment": "Video attached",
    })
    assert calls[0]["run_name"] == "Regression"
    assert calls[0]["plan_id"] == "QA-10"
    assert calls[0]["comment"] == "Video attached"
    assert calls[1] == (("QA-20",), {"state": "Ready"})
    assert result["state_update"] == {"updated": True}


def test_jira_event_adapter_only_marks_matched_triggers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JIRA_AGENT_IDENTITY_IDS", "agent-123")
    monkeypatch.setenv("JIRA_WEBHOOK_MENTION_HANDLE", "@qa-agent")
    adapter = JiraEventAdapter(connection_id="jira-events")
    payload = {
        "webhookEvent": "comment_created",
        "issue": {"key": "QA-1", "fields": {"project": {"key": "QA"}}},
        "comment": {"body": "An unrelated comment", "author": {"accountId": "human"}},
    }
    assert not adapter.normalize(payload).triggers


def test_canonical_defect_create_child_tool(client: JiraClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def mock_workitem_create(self, **kwargs):
        calls.append(("create", kwargs))
        return {"created": {"key": "BUG-999"}}

    def mock_workitem_link(self, source_id, target_id, link_type, comment=None):
        calls.append(("link", source_id, target_id, link_type, comment))
        return {"relation": "Relates"}

    monkeypatch.setattr(JiraClient, "workitem_create", mock_workitem_create)
    monkeypatch.setattr(JiraClient, "workitem_link", mock_workitem_link)

    adapter = JiraWorkTrackingAdapter(client, connection_id="jira-work")
    defect_tool = adapter.make_tools(read_only=False)["defect_create_child"]
    result = defect_tool.invoke({
        "parent_work_item_id": "STORY-555",
        "title": "Checkout button unresponsive",
        "description": "Clicking checkout does not trigger payment flow",
        "priority": 1,
    })

    assert result["created"]["key"] == "BUG-999"
    assert result["parent_work_item_id"] == "STORY-555"
    assert len(calls) == 2
    assert calls[0][1]["work_item_type"] == "Bug"
    assert calls[0][1]["priority"] == 1
    assert calls[0][1]["area_path"] == "STORY"
    assert result["relation"] == "Relates"
    assert calls[1][:4] == ("link", "BUG-999", "STORY-555", "related")


def test_workitem_attach_valid_workspace_file(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    anchor = tmp_path / "run_artifacts"
    anchor.mkdir(parents=True)
    client.path_resolve_anchor = anchor

    artifact = anchor / "test_report.pdf"
    artifact.write_bytes(b"dummy-pdf-content")
    attached: list[tuple[str, str]] = []
    comments: list[tuple[str, str]] = []

    monkeypatch.setattr(
        client,
        "add_attachment",
        lambda issue_key, file_path: attached.append((issue_key, file_path)) or {"name": "test_report.pdf"},
    )
    monkeypatch.setattr(
        client,
        "add_comment",
        lambda issue_key, comment: comments.append((issue_key, comment)) or {"comment_id": "1"},
    )
    monkeypatch.setattr(
        client,
        "get_issue",
        lambda issue_key, include_comments=False: {"key": issue_key, "fields": {}},
    )

    result = client.workitem_attach("PROJ-123", "test_report.pdf", comment="Test report attached")

    assert result["updated"]["key"] == "PROJ-123"
    assert attached == [("PROJ-123", str(artifact))]
    assert comments == [("PROJ-123", "Test report attached")]


def test_workitem_attach_blocks_path_traversal(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    anchor = tmp_path / "run_artifacts"
    anchor.mkdir(parents=True)
    client.path_resolve_anchor = anchor

    with pytest.raises(ValueError, match="Path must be under workspace"):
        client.workitem_attach("PROJ-123", "../../sensitive_host_file.txt")


def test_workitem_attach_nonexistent_file_raises_error(
    client: JiraClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    anchor = tmp_path / "run_artifacts"
    anchor.mkdir(parents=True)
    client.path_resolve_anchor = anchor

    with pytest.raises(ValueError, match="File does not exist or is not a file"):
        client.workitem_attach("PROJ-123", "nonexistent.txt")
