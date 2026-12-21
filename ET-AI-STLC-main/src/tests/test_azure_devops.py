from __future__ import annotations

import html
import json
import sys
import types
from pathlib import Path
from unittest.mock import Mock
from xml.etree import ElementTree

import pytest

from src.tools.azure_devops import (
    AzureDevOpsClient, AzureDevOpsError, _build_test_steps_xml, _parse_test_steps,
)
from src.security import SecurityPolicyError


@pytest.fixture
def client() -> AzureDevOpsClient:
    return AzureDevOpsClient(
        org_url="https://dev.azure.com/myorg",
        project="MyProject",
        pat="pat-token",
    )


def test_ado_file_paths_map_workspace_mount_to_per_run_anchor(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    outer = tmp_path / "workspace"
    anchor = outer / "workitems" / "13773"
    artifact = anchor / "artifacts" / "plan.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text('{"artifact_type":"test_plan"}', encoding="utf-8")
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(outer))
    scoped_client = AzureDevOpsClient(
        org_url="https://dev.azure.com/myorg",
        project="MyProject",
        pat="pat-token",
        path_resolve_anchor=anchor,
    )

    assert scoped_client._resolve_tool_output_path("artifacts/plan.json") == artifact.resolve()
    assert scoped_client._resolve_tool_output_path("/workspace/artifacts/plan.json") == artifact.resolve()
    resolved, payload = scoped_client._load_json_tool_artifact("/workspace/artifacts/plan.json")
    assert resolved == artifact.resolve()
    assert payload["artifact_type"] == "test_plan"


def test_get_work_item_returns_body_comments_attachments_and_linked_items(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get_work_item_raw(work_item_id: int, fields=None, expand: str = "Relations"):
        assert work_item_id == 10590
        assert expand == "Relations"
        return {
            "id": 10590,
            "url": "https://example/wi/10590",
            "fields": {
                "System.WorkItemType": "Bug",
                "System.Title": "Login broken",
                "System.State": "Active",
                "System.AssignedTo": {"displayName": "QE Bot"},
                "System.Description": "<div>Hello <b>world</b> &amp; team</div>",
            },
            "relations": [
                {
                    "rel": "AttachedFile",
                    "url": "https://example/attachment/1",
                    "attributes": {"name": "screenshot.png", "comment": "proof"},
                },
                {
                    "rel": "System.LinkTypes.Related",
                    "url": "https://dev.azure.com/myorg/MyProject/_apis/wit/workItems/7",
                },
                {
                    "rel": "System.LinkTypes.Related",
                    "url": "https://dev.azure.com/myorg/MyProject/_apis/wit/workItems/3",
                },
            ],
        }

    def fake_get_work_items_batch(ids, fields=None):
        assert set(ids) == {3, 7}
        return [
            {"id": 7, "fields": {"System.Title": "Linked B", "System.WorkItemType": "Task"}},
            {"id": 3, "fields": {"System.Title": "Linked A", "System.WorkItemType": "Test Case"}},
        ]

    def fake_get_work_item_comments(work_item_id: int, top: int = 30, include_deleted: bool = False):
        assert work_item_id == 10590
        assert top == 5
        return [
            {
                "id": 9,
                "createdBy": {"displayName": "QE Bot"},
                "createdDate": "2026-02-27T12:00:00Z",
                "text": "Investigated",
            }
        ]

    monkeypatch.setattr(client, "get_work_item_raw", fake_get_work_item_raw)
    monkeypatch.setattr(client, "get_work_items_batch", fake_get_work_items_batch)
    monkeypatch.setattr(client, "get_work_item_comments", fake_get_work_item_comments)

    result = client.get_work_item(id=10590, include_comments=True, comments_top=5)

    assert result["id"] == 10590
    assert result["body"] == "Hello world & team"
    assert result["attachments"] == [
        {"name": "screenshot.png", "comment": "proof", "url": "https://example/attachment/1"}
    ]
    assert result["linked_items"] == [
        {"id": 3, "title": "Linked A", "type": "Test Case"},
        {"id": 7, "title": "Linked B", "type": "Task"},
    ]
    assert result["comments"][0]["id"] == 9


def test_work_get_preserves_acceptance_criteria_beyond_summary_limits(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    criteria = (
        "<div>Driver age must be between 18 and 75.</div>" * 100
        + '<p>POST /api/policies/{policyNumber}/drivers</p>'
        + '<pre>{"driver": {"age": 31, "dateOfBirth": "1995-05-15"}}</pre>'
        + "<p>Age must match date of birth; recalculate premium and record the Add Driver event.</p>"
    )
    monkeypatch.setattr(client, "get_work_item_raw", lambda **_: {
        "id": 14726,
        "fields": {
            "System.WorkItemType": "User Story",
            "System.Description": "Validate driver eligibility.",
            "Microsoft.VSTS.Common.AcceptanceCriteria": criteria,
        },
    })

    result = client.make_tools(default_max_field_chars=80)["work_get"].invoke({
        "id": "14726", "include_comments": False,
    })

    assert result["body"] == "Validate driver eligibility."
    assert result["acceptance_criteria_html"] == criteria
    assert "POST /api/policies/{policyNumber}/drivers" in result["acceptance_criteria"]
    assert '"dateOfBirth": "1995-05-15"' in result["acceptance_criteria"]
    assert result["acceptance_criteria"].endswith(
        "Age must match date of birth; recalculate premium and record the Add Driver event."
    )


def test_work_get_reads_complete_native_steps_in_order(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_action = "Enter the approved payload. " * 200
    monkeypatch.setattr(client, "get_work_item_raw", lambda **_: {
        "id": 14730,
        "fields": {
            "System.WorkItemType": "Test Case",
            "System.Description": "Existing case preconditions.",
            "Microsoft.VSTS.TCM.Steps": (
                '<steps id="0" last="7"><step id="2" type="ActionStep">'
                '<parameterizedString isformatted="true">&lt;div&gt;Open Postman&lt;/div&gt;'
                '&lt;div&gt;Select POST&lt;/div&gt;</parameterizedString>'
                '<parameterizedString isformatted="true"></parameterizedString>'
                '<description/></step><step id="7" type="ValidateStep">'
                f'<parameterizedString isformatted="true">{long_action}</parameterizedString>'
                '<parameterizedString isformatted="true">Reject age &lt; 18 or age &gt; 75; '
                'keep A &amp; B unchanged.</parameterizedString><description/></step></steps>'
            ),
        },
    })

    result = client.make_tools(default_max_field_chars=80)["work_get"].invoke({
        "id": "14730", "include_comments": False,
    })

    assert result["steps"] == [
        {"action": "Open Postman Select POST", "expected": ""},
        {"action": long_action.strip(), "expected": "Reject age < 18 or age > 75; keep A & B unchanged."},
    ]
    assert result["steps_complete"] is True
    assert result["steps_warning"] is None


@pytest.mark.parametrize("action,expected", [
    ("Enter the <policyNumber> from the screen", "age < 18 rejected"),
    ("Send <token>value</token> with A & B", "Keep <b>literal</b> and </token>"),
    ("Enter the literal &lt;token&gt; and &#64;", "Keep &amp; unchanged"),
])
def test_step_text_round_trip_preserves_literals(action: str, expected: str) -> None:
    steps = [{"action": action, "expected": expected}]

    assert _parse_test_steps(_build_test_steps_xml(steps)) == (steps, True)


@pytest.mark.parametrize("formatted", [' isformatted="true"', ' isformatted="false"', ""])
@pytest.mark.parametrize("action", [
    "Enter <policyNumber> from the screen",
    "Keep <token>value</token> unchanged",
    "Use <div>Enter <policyNumber></div> as the example",
    "Enter a literal <div> before continuing",
])
def test_step_text_reads_preserve_ambiguous_markup(formatted: str, action: str) -> None:
    steps_xml = (
        f'<steps><step><parameterizedString{formatted}>{html.escape(action)}</parameterizedString>'
        '<parameterizedString>age &lt; 18 rejected</parameterizedString></step></steps>'
    )

    assert _parse_test_steps(steps_xml) == ([{
        "action": action, "expected": "age < 18 rejected",
    }], True)


def test_step_text_unformatted_html_and_entities_are_literal() -> None:
    action = "Keep <b>literal</b> and &lt;token&gt;"
    steps_xml = (
        '<steps><step><parameterizedString isformatted="false">'
        f'{html.escape(action)}</parameterizedString><parameterizedString/></step></steps>'
    )

    assert _parse_test_steps(steps_xml) == ([{"action": action, "expected": ""}], True)


@pytest.mark.parametrize("markup,expected", [
    ("<DIV>Enter &lt;policyNumber&gt;<br/>Keep <b>A &amp; B</b></DIV>",
     "Enter <policyNumber> Keep A & B"),
    ("<p>First line</p><p>Second <em>line</em></p>", "First line Second line"),
    ("<div/>Next line<hr>Continue", "Next line Continue"),
])
def test_step_text_reads_decode_balanced_rich_text(markup: str, expected: str) -> None:
    steps_xml = (
        '<steps><step><parameterizedString isformatted="true">'
        f'{html.escape(markup)}</parameterizedString><parameterizedString/></step></steps>'
    )

    assert _parse_test_steps(steps_xml) == ([{"action": expected, "expected": ""}], True)


def test_step_replacement_preserves_read_placeholders_and_escapes_rich_text(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    action = "Enter <policyNumber> from the screen"
    monkeypatch.setattr(client, "get_work_item_raw", lambda **_: {
        "id": 501, "fields": {"Microsoft.VSTS.TCM.Steps": (
            '<steps><step><parameterizedString isformatted="true">'
            f'{html.escape(action)}</parameterizedString>'
            '<parameterizedString>Old result</parameterizedString></step></steps>'
        )},
    })
    captured = {}

    def fake_update(work_item_id, patch_ops):
        captured["steps_xml"] = next(
            op["value"] for op in patch_ops if op["path"] == "/fields/Microsoft.VSTS.TCM.Steps"
        )
        return {"id": work_item_id, "fields": {}}

    monkeypatch.setattr(client, "update_work_item_raw", fake_update)
    tools = client.make_tools(read_only=False)
    existing = tools["work_get"].invoke({"id": "501", "include_comments": False})
    assert existing["steps_complete"] is True
    existing["steps"][0]["expected"] = "Display <b>literal</b>"

    tools["test_case_update"].invoke({"id": "501", "steps": existing["steps"]})

    assert _parse_test_steps(captured["steps_xml"]) == ([{
        "action": action, "expected": "Display <b>literal</b>",
    }], True)
    # After XML decoding, ADO receives HTML with escaped literals rather than formatting tags.
    parameters = ElementTree.fromstring(captured["steps_xml"]).findall("step/parameterizedString")
    assert "&lt;policyNumber&gt;" in parameters[0].text
    assert "&lt;b&gt;literal&lt;/b&gt;" in parameters[1].text


@pytest.mark.parametrize("steps_xml", [
    "<steps><step>",
    '<steps><compref id="2" ref="456"/></steps>',
    '<steps><step id="2"><parameterizedString>Incomplete step</parameterizedString></step></steps>',
    '<unknown><step><parameterizedString>Action</parameterizedString>'
    '<parameterizedString>Expected</parameterizedString></step></unknown>',
    '<!DOCTYPE steps [<!ENTITY value "untrusted">]><steps/>',
])
def test_work_get_marks_unreadable_steps_without_losing_requirements(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, steps_xml: str
) -> None:
    monkeypatch.setattr(client, "get_work_item_raw", lambda **_: {
        "id": 14730,
        "fields": {
            "System.Description": "Existing case preconditions.",
            "Microsoft.VSTS.Common.AcceptanceCriteria": "<p>Required behavior.</p>",
            "Microsoft.VSTS.TCM.Steps": steps_xml,
        },
    })

    result = client.get_work_item(14730, include_comments=False)

    assert result["body"] == "Existing case preconditions."
    assert result["acceptance_criteria"] == "Required behavior."
    assert result["steps"] == []
    assert result["steps_complete"] is False
    assert "do not replace" in result["steps_warning"].lower()
    assert steps_xml not in result["steps_warning"]


def test_work_get_handles_items_without_acceptance_criteria_or_steps(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "get_work_item_raw", lambda **_: {"id": 123, "fields": {}})

    result = client.get_work_item(123, include_comments=False)

    assert result["acceptance_criteria"] is None
    assert result["acceptance_criteria_html"] is None
    assert result["steps"] == []
    assert result["steps_complete"] is True
    assert result["steps_warning"] is None


def test_work_get_preserves_long_description_and_comment_requirements(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    description = "<div>Business flow. " + "Context. " * 600 + "Record the transaction.</div>"
    comment = "<div>Testing guidance. " + "Context. " * 200 + "Check recalculated premium.</div>"
    monkeypatch.setattr(client, "get_work_item_raw", lambda **_: {
        "id": 123, "fields": {"System.Description": description},
    })
    monkeypatch.setattr(client, "get_work_item_comments", lambda **_: [{
        "id": 456, "createdDate": "2026-11-06T09:21:02Z", "text": comment,
    }])

    result = client.make_tools()["work_get"].invoke({"id": "123"})

    assert result["description_html"] == description
    assert result["body"].endswith("Record the transaction.")
    assert result["comments"][0]["text"] == comment
    assert result["comments"][0]["id"] == 456


def test_pullrequest_create_builds_refs_links_work_item_and_returns_web_url(
    client: AzureDevOpsClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = {}

    def fake_request(method, path, query=None, body=None, **kwargs):
        captured.update(method=method, path=path, query=query, body=body)
        return {
            "pullRequestId": 44,
            "title": body["title"],
            "status": "active",
            "sourceRefName": body["sourceRefName"],
            "targetRefName": body["targetRefName"],
            "_links": {"web": {"href": "https://dev.azure.com/myorg/MyProject/_git/tests/pullrequest/44"}},
        }

    monkeypatch.setattr(client, "_request", fake_request)

    result = client.pullrequest_create(
        repository_id="repo-id",
        source_branch="agent/wi-123-abc",
        target_branch="main",
        title="WI 123: automation coverage",
        description="Focused automation coverage.",
        work_item_id=123,
    )

    assert captured["method"] == "POST"
    assert captured["path"] == "/_apis/git/repositories/repo-id/pullrequests"
    assert captured["query"] == {"api-version": "7.1"}
    assert captured["body"]["sourceRefName"] == "refs/heads/agent/wi-123-abc"
    assert captured["body"]["targetRefName"] == "refs/heads/main"
    assert captured["body"]["workItemRefs"] == [{"id": "123"}]
    assert captured["body"]["isDraft"] is False
    assert result["pull_request_id"] == 44
    assert result["is_draft"] is False
    assert result["web_url"].endswith("/pullrequest/44")


def test_pullrequest_create_and_update_support_draft_mode(
    client: AzureDevOpsClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def fake_request(method, path, query=None, body=None, **kwargs):
        calls.append((method, path, query, body))
        if method == "POST":
            return {"pullRequestId": 46, "status": "active", "isDraft": True}
        return {"pullRequestId": 46, "status": "active", "isDraft": False}

    monkeypatch.setattr(client, "_request", fake_request)

    created = client.pullrequest_create(
        repository_id="repo-id",
        source_branch="agent/wi-123-abc",
        target_branch="main",
        title="Draft automation",
        is_draft=True,
    )
    updated = client.pullrequest_set_draft(
        repository_id="repo-id",
        pull_request_id=46,
        is_draft=False,
    )

    assert calls[0][0] == "POST"
    assert calls[0][3]["isDraft"] is True
    assert calls[1][0] == "PATCH"
    assert calls[1][1].endswith("/pullrequests/46")
    assert calls[1][3] == {"isDraft": False}
    assert created["is_draft"] is True
    assert updated["is_draft"] is False


def test_pullrequest_find_active_filters_by_stable_source_and_target(
    client: AzureDevOpsClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = {}

    def fake_request(method, path, query=None, body=None, **kwargs):
        captured.update(method=method, path=path, query=query)
        return {
            "value": [
                {
                    "pullRequestId": 45,
                    "title": "Existing automation PR",
                    "status": "active",
                    "sourceRefName": "refs/heads/agent/wi-123-deadbeef",
                    "targetRefName": "refs/heads/main",
                    "_links": {"web": {"href": "https://example.test/pr/45"}},
                }
            ]
        }

    monkeypatch.setattr(client, "_request", fake_request)

    result = client.pullrequest_find_active(
        repository_id="repo-id",
        source_branch="agent/wi-123-deadbeef",
        target_branch="main",
    )

    assert captured["method"] == "GET"
    assert captured["path"] == "/_apis/git/repositories/repo-id/pullrequests"
    assert captured["query"]["searchCriteria.status"] == "active"
    assert captured["query"]["searchCriteria.sourceRefName"] == "refs/heads/agent/wi-123-deadbeef"
    assert captured["query"]["searchCriteria.targetRefName"] == "refs/heads/main"
    assert result is not None
    assert result["pull_request_id"] == 45
    assert result["web_url"] == "https://example.test/pr/45"


def test_get_work_item_skips_comments_when_disabled(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        client,
        "get_work_item_raw",
        lambda **_: {"id": 1, "url": "u", "fields": {"System.Description": "<p>x</p>"}, "relations": []},
    )

    called = {"comments": False}

    def fake_comments(**_):
        called["comments"] = True
        return []

    monkeypatch.setattr(client, "get_work_item_comments", fake_comments)

    result = client.get_work_item(id=1, include_comments=False)

    assert result["comments"] == []
    assert called["comments"] is False


def test_workitem_create_resolves_identity_and_builds_patch(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "resolve_identity", lambda identity: {"unique_name": "bot@contoso.com"})

    captured = {}

    def fake_create(work_item_type: str, patch_ops):
        captured["type"] = work_item_type
        captured["ops"] = patch_ops
        return {
            "id": 11,
            "fields": {
                "System.WorkItemType": work_item_type,
                "System.Title": "Created",
                "System.State": "New",
            },
        }

    monkeypatch.setattr(client, "create_work_item_raw", fake_create)

    out = client.workitem_create(
        work_item_type="Bug",
        title="Regression",
        description="desc",
        assigned_to="QE Bot",
        state="Active",
        priority=1,
        area_path="Project\\Area",
        iteration_path="Project\\Sprint 1",
        tags=["smoke", "release"],
    )

    assert captured["type"] == "Bug"
    paths = [op["path"] for op in captured["ops"]]
    assert "/fields/System.AssignedTo" in paths
    assert any(op["value"] == "bot@contoso.com" for op in captured["ops"])
    assert out["created"]["id"] == 11


def test_ado_work_item_content_redacts_runtime_secrets_at_outbound_sinks(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "outbound-secret-value"
    monkeypatch.setenv("AZURE_CLIENT_SECRET", secret)
    outbound: dict[str, object] = {}

    def create_work_item(work_item_type: str, patch_ops):
        outbound["create"] = patch_ops
        return {"id": 11, "fields": {"System.WorkItemType": work_item_type, "System.Title": "safe"}}

    monkeypatch.setattr(client, "create_work_item_raw", create_work_item)
    client.workitem_create(
        work_item_type="Bug",
        title=f"Incident {secret}",
        description=f"Details: {secret}",
        tags=[f"tag-{secret}"],
    )

    monkeypatch.setattr(client, "add_work_item_comment_raw", lambda _id, comment: outbound.update(comment=comment) or {})
    client.workitem_add_comment(11, f"Comment {secret}")

    monkeypatch.setattr(
        client,
        "get_work_item_raw",
        lambda *_args, **_kwargs: {
            "id": 1, "fields": {"System.WorkItemType": "User Story"}, "relations": []
        },
    )
    monkeypatch.setattr(
        client,
        "add_relation_raw",
        lambda _id, _url, _relation, comment: outbound.update(relation_comment=comment) or {
            "id": 1, "fields": {}, "relations": []
        },
    )
    client.workitem_link(1, 2, "child", comment=f"Relation {secret}")

    assert secret not in repr(outbound)
    assert "[REDACTED]" in repr(outbound)


def test_raw_ado_write_transports_also_redact_and_block_secrets(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "direct-transport-secret"
    monkeypatch.setenv("AZURE_CLIENT_SECRET", secret)
    outbound: list[object] = []
    monkeypatch.setattr(
        client,
        "_request",
        lambda _method, _path, **kwargs: outbound.append(kwargs.get("body")) or {},
    )
    client.create_work_item_raw(
        "Task",
        [{"op": "add", "path": "/fields/System.Description", "value": secret}],
    )
    client.add_work_item_comment_raw(1, secret)
    client.add_relation_raw(1, "https://example.test/workitem/2", "related", secret)
    client.add_test_result_attachment_raw(1, 2, "evidence.txt", secret, b"safe")

    assert secret not in repr(outbound)
    assert "[REDACTED]" in repr(outbound)

    upload = Mock(side_effect=AssertionError("sensitive content must not be sent"))
    monkeypatch.setattr(client, "_request_bytes", upload)
    with pytest.raises(SecurityPolicyError, match="runtime secret"):
        client.upload_attachment_raw("evidence.txt", secret.encode())
    with pytest.raises(SecurityPolicyError, match="runtime secret"):
        client.add_test_result_attachment_raw(1, 2, "evidence.txt", None, secret.encode())
    upload.assert_not_called()


def test_bug_create_child_inherits_parent_context_and_links_child(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = {}
    monkeypatch.setattr(
        client,
        "get_work_item",
        lambda **_: {"area_path": "Project\\Area", "iteration_path": "Project\\Sprint 1"},
    )

    def fake_create(**kwargs):
        captured["create"] = kwargs
        return {"created": {"id": 88, "title": kwargs["title"], "type": "Bug"}}

    def fake_link(**kwargs):
        captured["link"] = kwargs
        return {"updated": {"id": kwargs["source_id"]}, "relation": "System.LinkTypes.Hierarchy-Forward"}

    monkeypatch.setattr(client, "workitem_create", fake_create)
    monkeypatch.setattr(client, "workitem_link", fake_link)

    result = client.bug_create_child(
        parent_work_item_id=42,
        title="Account save fails",
        description="Agent-authored repro and evidence",
        priority=1,
        tags=["PolicyCenter"],
    )

    assert captured["create"]["work_item_type"] == "Bug"
    assert captured["create"]["description"] == "Agent-authored repro and evidence"
    assert captured["create"]["area_path"] == "Project\\Area"
    assert captured["create"]["iteration_path"] == "Project\\Sprint 1"
    assert captured["link"]["source_id"] == 42
    assert captured["link"]["target_id"] == 88
    assert captured["link"]["link_type"] == "child"
    assert result["bug"]["id"] == 88


def test_workitem_update_fields_requires_any_field(client: AzureDevOpsClient) -> None:
    with pytest.raises(ValueError, match="At least one"):
        client.workitem_update_fields(id=1)


def test_workitem_update_fields_uses_resolved_identity(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "resolve_identity", lambda identity: {"unique_name": "user@contoso.com"})

    captured = {}

    def fake_update(work_item_id: int, patch_ops):
        captured["id"] = work_item_id
        captured["ops"] = patch_ops
        return {"id": work_item_id, "fields": {"System.WorkItemType": "Task", "System.Title": "T"}}

    monkeypatch.setattr(client, "update_work_item_raw", fake_update)

    client.workitem_update_fields(id=99, assigned_to="John", priority=2)

    assert captured["id"] == 99
    assert any(op["path"] == "/fields/System.AssignedTo" and op["value"] == "user@contoso.com" for op in captured["ops"])
    assert any(op["path"] == "/fields/Microsoft.VSTS.Common.Priority" and op["value"] == 2 for op in captured["ops"])


def test_update_work_item_raw_retries_revision_conflict(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = []

    def fake_request(*args, **kwargs):
        attempts.append(kwargs.get("extra_headers"))
        if len(attempts) == 1:
            raise AzureDevOpsError("Azure DevOps API error 409 for PATCH /_apis/wit/workitems/99: TF26071")
        return {"id": 99, "fields": {"System.Title": "T"}}

    monkeypatch.setattr(client, "_request", fake_request)
    monkeypatch.setattr("src.tools.azure_devops.time.sleep", lambda _: None)

    result = client.update_work_item_raw(99, [{"op": "add", "path": "/fields/System.Title", "value": "T"}])

    assert result["id"] == 99
    assert attempts == [{"If-Match": "*"}, {"If-Match": "*"}]


def test_testcase_create_accepts_priority_labels_p0(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def fake_create(work_item_type: str, patch_ops):
        captured["type"] = work_item_type
        captured["ops"] = patch_ops
        return {"id": 9001, "fields": {"System.WorkItemType": "Test Case", "System.Title": "T"}}

    monkeypatch.setattr(client, "create_work_item_raw", fake_create)
    client.testcase_create(title="Case", steps=[{"action": "go", "expected": "ok"}], priority="P0")
    pri_ops = [op for op in captured["ops"] if op.get("path") == "/fields/Microsoft.VSTS.Common.Priority"]
    assert pri_ops and pri_ops[0].get("value") == 1


def test_test_case_create_tool_defaults_new_cases_to_design(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = {}

    def fake_testcase_create(**kwargs):
        captured.update(kwargs)
        return {"created": {"id": 501, "state": kwargs["state"]}}

    monkeypatch.setattr(client, "testcase_create", fake_testcase_create)
    testcase_tool = client.make_tools(read_only=False)["test_case_create"]

    result = testcase_tool.invoke({"title": "New designed case"})

    assert captured["state"] == "Design"
    assert result["created"]["state"] == "Design"


def test_test_case_update_tool_modifies_explicit_existing_case(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = {}

    def fake_testcase_update(**kwargs):
        captured.update(kwargs)
        return {"updated": {"id": kwargs["id"], "title": kwargs["title"]}}

    monkeypatch.setattr(client, "testcase_update", fake_testcase_update)
    testcase_tool = client.make_tools(read_only=False)["test_case_update"]
    steps = [
        {"action": "Open the renewal", "expected": "The renewal details appear"},
        {"action": "Submit the renewal", "expected": "The renewed policy is created"},
    ]

    result = testcase_tool.invoke({"id": 501, "title": "Renew an IMS policy", "steps": steps})

    assert result["updated"]["id"] == 501
    assert captured["id"] == 501
    assert captured["title"] == "Renew an IMS policy"
    assert captured["steps"] == steps
    assert captured["state"] is None


def test_workitem_set_agent_status_updates_custom_field(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    def fake_update(work_item_id: int, patch_ops):
        captured["id"] = work_item_id
        captured["ops"] = patch_ops
        return {"id": work_item_id, "fields": {"System.WorkItemType": "Task", "System.Title": "T"}}

    monkeypatch.setattr(client, "update_work_item_raw", fake_update)

    result = client.workitem_set_agent_status(id=99, status="Running")

    assert captured["id"] == 99
    assert captured["ops"] == [{"op": "add", "path": "/fields/Custom.AgentState", "value": "Running"}]
    assert result["field"] == "Custom.AgentState"


def test_workitem_add_tags_merges_with_existing_and_dedupes(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "get_work_item", lambda **_: {"tags": "foo; bar"})

    captured = {}

    def fake_set_tags(id: int, tags, max_field_chars: int = 4000):
        captured["id"] = id
        captured["tags"] = tags
        return {"updated": {"id": id, "tags": "; ".join(tags)}}

    monkeypatch.setattr(client, "workitem_set_tags", fake_set_tags)

    result = client.workitem_add_tags(id=8, tags=["bar", "baz"])

    assert captured["id"] == 8
    assert captured["tags"] == ["bar", "baz", "foo"]
    assert result["updated"]["id"] == 8


def test_workitem_link_maps_parent_type_and_builds_target_url(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    def fake_add_relation(work_item_id: int, relation_url: str, rel: str, comment=None):
        captured["id"] = work_item_id
        captured["url"] = relation_url
        captured["rel"] = rel
        captured["comment"] = comment
        return {"id": work_item_id, "fields": {"System.WorkItemType": "Task", "System.Title": "T"}}

    monkeypatch.setattr(client, "add_relation_raw", fake_add_relation)
    monkeypatch.setattr(client, "get_work_item_raw", lambda work_item_id, **_: {"id": work_item_id, "fields": {}, "relations": []})

    result = client.workitem_link(source_id=12, target_id=50, link_type="parent", comment="trace")

    assert captured["id"] == 12
    assert captured["url"].endswith("/MyProject/_apis/wit/workItems/50")
    assert captured["rel"] == "System.LinkTypes.Hierarchy-Reverse"
    assert result["relation"] == "System.LinkTypes.Hierarchy-Reverse"


def test_workitem_link_uses_tested_by_direction_and_avoids_duplicate(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    relation = "Microsoft.VSTS.Common.TestedBy-Forward"
    source = {"id": 42, "fields": {"System.WorkItemType": "User Story"}, "relations": []}
    target = {"id": 501, "fields": {"System.WorkItemType": "Test Case"}}
    monkeypatch.setattr(client, "get_work_item_raw", lambda work_item_id, **_: source if work_item_id == 42 else target)
    additions = []

    def add_relation(work_item_id, relation_url, rel, comment=None):
        additions.append((work_item_id, relation_url, rel))
        source["relations"].append({"rel": rel, "url": relation_url})
        return source

    monkeypatch.setattr(client, "add_relation_raw", add_relation)
    first = client.workitem_link(42, 501, "Tested By")
    second = client.workitem_link(42, 501, "tested_by")

    assert first["relation"] == relation
    assert second["already_linked"] is True
    assert len(additions) == 1
    with pytest.raises(ValueError, match="direction"):
        client.workitem_link(42, 501, "tests")


def test_attachment_upload_success_and_missing_file(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    missing = tmp_path / "missing.bin"
    with pytest.raises(ValueError, match="File does not exist"):
        client.attachment_upload(str(missing))

    existing = tmp_path / "evidence.log"
    existing.write_bytes(b"abc")

    captured = {}

    def fake_upload(file_name: str, content: bytes):
        captured["name"] = file_name
        captured["content"] = content
        return {"name": file_name, "url": "https://example/att/1"}

    monkeypatch.setattr(client, "upload_attachment_raw", fake_upload)

    res = client.attachment_upload(str(existing))

    assert captured["name"] == "evidence.log"
    assert captured["content"] == b"abc"
    assert res["url"] == "https://example/att/1"


def test_attachment_upload_scans_complete_bounded_file_for_runtime_secrets(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("STLC_ATTACHMENT_MAX_BYTES", "131072")
    secret = "secret-beyond-the-old-scan-window"
    monkeypatch.setenv("AZURE_CLIENT_SECRET", secret)
    evidence = tmp_path / "evidence.log"
    evidence.write_bytes(b"x" * 65536 + secret.encode())
    upload = Mock(side_effect=AssertionError("sensitive artifact must not be uploaded"))
    monkeypatch.setattr(client, "upload_attachment_raw", upload)

    with pytest.raises(SecurityPolicyError, match="runtime secret"):
        client.attachment_upload(str(evidence))

    upload.assert_not_called()


@pytest.mark.parametrize("filename", [".env", "auth-state.json", "id_rsa", "service-token.txt"])
def test_attachment_upload_rejects_sensitive_filename(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path, filename: str
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    evidence = tmp_path / filename
    evidence.write_text("ordinary text", encoding="utf-8")
    upload = Mock(side_effect=AssertionError("sensitive filename must not be uploaded"))
    monkeypatch.setattr(client, "upload_attachment_raw", upload)

    with pytest.raises(SecurityPolicyError, match="sensitive"):
        client.attachment_upload(str(evidence))

    upload.assert_not_called()


def test_attachment_upload_url_encodes_project_name(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    client = AzureDevOpsClient(
        org_url="https://dev.azure.com/myorg",
        project="Asset Migration - Cognitive",
        pat="pat-token",
    )
    existing = tmp_path / "trace.md"
    existing.write_bytes(b"abc")
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return json.dumps({"url": "https://example/att/1", "name": "trace.md"}).encode("utf-8")

    def fake_urlopen(req, timeout=30):
        captured["url"] = req.full_url
        return FakeResponse()

    monkeypatch.setattr("src.tools.azure_devops.open_authenticated_request", fake_urlopen)

    client.attachment_upload(str(existing))

    assert "Asset%20Migration%20-%20Cognitive" in captured["url"]
    assert "Asset Migration - Cognitive" not in captured["url"]


def test_workitem_download_attachments_saves_all_files(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(
        client,
        "get_work_item",
        lambda **_: {
            "attachments": [
                {"name": "a.txt", "url": "https://example/a"},
                {"name": "a.txt", "url": "https://example/a2"},
                {"name": None, "url": "https://example/b"},
                {"name": "bad", "url": None},
            ]
        },
    )
    monkeypatch.setattr(
        client,
        "download_attachment_bytes",
        lambda url: {"https://example/a": b"A", "https://example/a2": b"B", "https://example/b": b"C"}[url],
    )

    out_dir = tmp_path / "downloads"
    res = client.workitem_download_attachments(work_item_id=42, output_path=str(out_dir))

    assert res["work_item_id"] == 42
    assert res["attachments_found"] == 4
    assert res["saved_count"] == 3
    assert res["skipped_count"] == 1

    names = [s["name"] for s in res["saved"]]
    assert names == ["a.txt", "a_1.txt", "attachment_3.bin"]
    assert (out_dir / "a.txt").read_bytes() == b"A"
    assert (out_dir / "a_1.txt").read_bytes() == b"B"
    assert (out_dir / "attachment_3.bin").read_bytes() == b"C"
    assert [s["saved_kind"] for s in res["saved"]] == ["binary", "binary", "binary"]


def test_workitem_download_attachments_skips_agent_trace_files(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(
        client,
        "get_work_item",
        lambda **_: {
            "attachments": [
                {"name": "WI-1_20260507T000000Z_agent_trace.md", "url": "https://example/trace"},
                {"name": "notes.txt", "url": "https://example/notes"},
            ]
        },
    )
    calls: list[str] = []

    def capture_download(url: str) -> bytes:
        calls.append(url)
        return b"X"

    monkeypatch.setattr(client, "download_attachment_bytes", capture_download)

    out_dir = tmp_path / "downloads"
    res = client.workitem_download_attachments(work_item_id=42, output_path=str(out_dir))

    assert calls == ["https://example/notes"]
    assert res["attachments_found"] == 2
    assert res["saved_count"] == 1
    assert res["skipped_count"] == 1
    assert (out_dir / "notes.txt").read_bytes() == b"X"


def test_workitem_download_attachments_resolves_relative_paths_under_path_resolve_anchor(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    anchor = tmp_path / "workitems" / "42"
    anchor.mkdir(parents=True)
    client.path_resolve_anchor = anchor
    monkeypatch.setattr(client, "get_work_item", lambda **_: {"attachments": []})

    res = client.workitem_download_attachments(work_item_id=42, output_path="attachments")

    assert Path(res["output_path"]) == anchor / "attachments"


def test_workitem_download_attachments_extracts_supported_documents_to_markdown(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(
        client,
        "get_work_item",
        lambda **_: {
            "attachments": [
                {"name": "suite.xlsx", "url": "https://example/xlsx"},
                {"name": "spec.docx", "url": "https://example/docx"},
            ]
        },
    )
    monkeypatch.setattr(
        client,
        "download_attachment_bytes",
        lambda url: {"https://example/xlsx": b"XLSX", "https://example/docx": b"DOCX"}[url],
    )

    extracted = {
        "suite.xlsx": ("# Spreadsheet\ncase list", {"converter": "XlsxConverter"}),
        "spec.docx": ("# Spec\nrequirements", {"converter": "mammoth"}),
    }
    monkeypatch.setattr(
        "src.tools.azure_devops.extract_office_bytes",
        lambda filename, content, mime_type=None: extracted[filename],
    )

    out_dir = tmp_path / "downloads"
    res = client.workitem_download_attachments(work_item_id=42, output_path=str(out_dir))

    assert res["saved_count"] == 2
    assert [s["name"] for s in res["saved"]] == ["suite.md", "spec.md"]
    assert [s["saved_kind"] for s in res["saved"]] == ["extracted_text", "extracted_text"]
    assert (out_dir / "suite.md").read_text(encoding="utf-8") == "# Spreadsheet\ncase list"
    assert (out_dir / "spec.md").read_text(encoding="utf-8") == "# Spec\nrequirements"


def test_workitem_extract_images_saves_attachment_and_description_images(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(
        client,
        "get_work_item",
        lambda **_: {
            "attachments": [
                {"name": "screen.png", "url": "https://example/attachment-image"},
                {"name": "notes.txt", "url": "https://example/not-image"},
            ],
            "description_images": ["/_apis/wit/attachments/desc-image?fileName=from_desc.png"],
        },
    )
    monkeypatch.setattr(
        client,
        "download_url_bytes",
        lambda url: {
            "https://example/attachment-image": b"A",
            "https://dev.azure.com/myorg/_apis/wit/attachments/desc-image?fileName=from_desc.png": b"B",
        }[url],
    )

    out = client.workitem_extract_images(work_item_id=42, output_path=str(tmp_path))
    overwritten = client.workitem_extract_images(
        work_item_id=42,
        output_path=str(tmp_path),
        overwrite=True,
    )

    assert out["saved_count"] == 2
    assert [item["name"] for item in out["saved"]] == ["screen.png", "from_desc.png"]
    assert [item["source_type"] for item in out["saved"]] == ["attachment", "description"]
    assert [item["name"] for item in overwritten["saved"]] == ["screen.png", "from_desc.png"]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["from_desc.png", "screen.png"]


def test_testresult_publish_creates_run_and_uploads_only_existing_attachments(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    f = tmp_path / "shot.png"
    f.write_bytes(b"img")
    missing = tmp_path / "missing.png"

    monkeypatch.setattr(
        client,
        "create_test_run_raw",
        lambda name, plan_id=None, point_ids=None: {"id": 77},
    )
    monkeypatch.setattr(client, "add_test_results_raw", lambda run_id, results: [{"id": 88, "outcome": "Passed"}])
    monkeypatch.setattr(client, "resolve_test_point", lambda *args: {"plan_id": 7, "test_point_id": 202})
    monkeypatch.setattr(client, "list_test_results_raw", lambda run_id: [
        {"id": 88, "testCase": {"id": "101"}, "testPoint": {"id": "202"}},
    ])
    monkeypatch.setattr(client, "update_test_result_raw", lambda *args: {"id": 88, "outcome": "Passed"})
    monkeypatch.setattr(client, "update_test_run_state_raw", lambda *args: {})

    captured = {"attachments": 0}

    def fake_add_attachment(run_id: int, result_id: int, file_name: str, comment: str, content: bytes):
        captured["attachments"] += 1
        captured["run_id"] = run_id
        captured["result_id"] = result_id
        captured["file_name"] = file_name
        captured["content"] = content
        return {"id": 1}

    monkeypatch.setattr(client, "add_test_result_attachment_raw", fake_add_attachment)

    out = client.testresult_publish(
        outcome="Passed",
        test_case_id=101,
        test_point_id=202,
        run_id=None,
        attachment_file_paths=[str(f), str(missing)],
    )

    assert out == {
        "run_id": 77, "result_id": 88, "outcome": "Passed", "attachments_added": 1,
        "test_point_id": 202, "run_state": "Completed",
    }
    assert captured["attachments"] == 1
    assert captured["file_name"] == "shot.png"
    assert captured["content"] == b"img"


def test_testcase_record_outcome_publishes_result_and_promotes_only_passed_case(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    updates = []
    monkeypatch.setattr(
        client,
        "testresult_publish",
        lambda **kwargs: {"run_id": 7, "result_id": 8, "outcome": kwargs["outcome"]},
    )
    monkeypatch.setattr(
        client,
        "testcase_update",
        lambda **kwargs: updates.append(kwargs) or {"updated": {"id": kwargs["id"], "state": kwargs["state"]}},
    )

    passed = client.testcase_record_outcome(test_case_id=101, outcome="Passed", comment="Observed pass")
    failed = client.testcase_record_outcome(test_case_id=102, outcome="Failed", comment="Observed failure")

    assert updates == [{"id": 101, "state": "Ready"}]
    assert passed["state_update"]["updated"]["state"] == "Ready"
    assert failed["state_update"] is None


def test_publish_test_plan_artifact_creates_plan_suite_and_comment(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    artifact = tmp_path / "plan.json"
    artifact.write_text(
        json.dumps(
            {
                "artifact_type": "test_plan",
                "title": "Story 42 Plan",
                "objective": "Validate story 42",
                "summary_markdown": "## Human Summary\n- Planned",
                "suites": [
                    {"name": "Story 42 Plan", "scenarios": [{"id": "S1", "title": "Happy path"}]},
                    {"name": "Regression", "scenarios": [{"id": "S2", "title": "Negative path"}]},
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(client, "get_work_item", lambda **_: {"area_path": "Area", "iteration_path": "Sprint"})
    monkeypatch.setattr(client, "testplan_list", lambda **_: {"count": 0, "plans": []})
    monkeypatch.setattr(
        client,
        "testplan_create",
        lambda **kwargs: {
            "id": 10,
            "name": kwargs["name"],
            "state": "Active",
            "root_suite": {"id": 100, "name": kwargs["name"], "suite_type": "StaticTestSuite"},
        },
    )
    created_suites = []

    def fake_testsuite_create(plan_id: int, name: str, suite_type: str = "StaticTestSuite", parent_suite_id=None):
        created_suites.append((plan_id, name, parent_suite_id))
        return {"id": 100 + len(created_suites), "name": name, "suite_type": suite_type}

    comments = []
    monkeypatch.setattr(client, "testsuite_create", fake_testsuite_create)
    monkeypatch.setattr(client, "workitem_add_comment", lambda work_item_id, comment, max_comment_chars=1500: comments.append(comment) or {"work_item_id": work_item_id})

    out = client.publish_test_plan_artifact(work_item_id=42, file_path=str(artifact))

    assert out["plan"]["id"] == 10
    assert out["root_suite"]["id"] == 100
    assert len(out["created_suites"]) == 2
    assert created_suites == [(10, "Regression", 100)]
    saved = json.loads(artifact.read_text(encoding="utf-8"))
    assert saved["external_plan_id"] == 10
    assert [suite["external_suite_id"] for suite in saved["suites"]] == [100, 101]
    # commenting out since the automatic comments are removed for time being
    # assert "<h3" in comments[0]
    # assert "Test Plan Published" in comments[0]
    # assert "Artifact title: Story 42 Plan" in comments[0]
    # assert str(artifact) not in comments[0]
    # assert "Human Summary" in comments[0]


def test_publish_test_plan_refuses_duplicate_when_old_artifact_lacks_native_id(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    artifact = tmp_path / "plan.json"
    artifact.write_text(json.dumps({
        "artifact_type": "test_plan", "title": "Story 42 Plan", "objective": "Check story",
        "suites": [{"name": "Smoke", "scenarios": [{"title": "Happy path"}]}],
    }), encoding="utf-8")
    monkeypatch.setattr(client, "get_work_item", lambda **_: {"area_path": "Area"})
    monkeypatch.setattr(client, "testplan_list", lambda **_: {"plans": [{"id": 10, "name": "Story 42 Plan"}]})
    monkeypatch.setattr(client, "testplan_create", lambda **_: pytest.fail("duplicate plan should not be created"))

    with pytest.raises(ValueError, match="external_plan_id"):
        client.publish_test_plan_artifact(42, str(artifact))


def test_publish_test_plan_artifact_updates_agent_selected_plan_and_suite(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    artifact = tmp_path / "plan-update.json"
    artifact.write_text(
        json.dumps(
            {
                "artifact_type": "test_plan",
                "title": "Story 42 Plan",
                "objective": "Update selected native plan",
                "external_plan_id": 10,
                "suites": [
                    {"name": "Story 42 Plan", "scenarios": [{"title": "Happy path"}]},
                    {
                        "name": "Regression",
                        "external_suite_id": 110,
                        "scenarios": [{"title": "Negative path"}],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        client,
        "get_work_item",
        lambda **_: {"area_path": "Area", "iteration_path": "Sprint"},
    )
    monkeypatch.setattr(
        client,
        "get_test_plan_raw",
        lambda plan_id: {"id": plan_id, "rootSuite": {"id": 100, "name": "Story 42 Plan"}},
    )
    monkeypatch.setattr(
        client,
        "testplan_update",
        lambda **kwargs: {"id": kwargs["plan_id"], "name": kwargs["name"], "state": "Active"},
    )
    updated_suites = []
    monkeypatch.setattr(
        client,
        "testsuite_update",
        lambda **kwargs: updated_suites.append(kwargs)
        or {"id": kwargs["suite_id"], "name": kwargs["name"]},
    )
    monkeypatch.setattr(
        client,
        "testsuite_create",
        lambda **_: pytest.fail("selected existing suites should not be recreated"),
    )

    out = client.publish_test_plan_artifact(work_item_id=42, file_path=str(artifact))

    assert out["plan_action"] == "updated"
    assert out["plan"]["id"] == 10
    assert out["created_suites"] == []
    assert out["updated_suites"][0]["id"] == 110
    assert updated_suites == [{"plan_id": 10, "suite_id": 110, "name": "Regression"}]


def test_testsuite_create_requires_parent_for_static_suite(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # When the plan has no rootSuite, it should still require parent_suite_id
    monkeypatch.setattr(client, "get_test_plan_raw", lambda plan_id: {})
    with pytest.raises(AzureDevOpsError, match="parent_suite_id"):
        client.testsuite_create(plan_id=10, name="Child")


def test_testsuite_create_auto_fetches_root_suite(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # When parent_suite_id is not provided, it should auto-fetch from the plan
    monkeypatch.setattr(client, "get_test_plan_raw", lambda plan_id: {"rootSuite": {"id": 42, "name": "Root"}})
    created_suite = None
    def fake_create(plan_id, name, suite_type, parent_suite_id):
        nonlocal created_suite
        created_suite = (plan_id, name, suite_type, parent_suite_id)
        return {"id": 99, "name": name, "suiteType": suite_type}
    monkeypatch.setattr(client, "create_test_suite_raw", fake_create)

    result = client.testsuite_create(plan_id=10, name="Child")
    assert result["id"] == 99
    assert created_suite[3] == 42  # parent_suite_id was auto-resolved to 42


def test_incomplete_case_artifact_is_rejected_before_native_mutations(client, monkeypatch, tmp_path):
    artifact = tmp_path / "incomplete-design.json"
    original = json.dumps({"artifact_type": "test_design", "title": "Renewal", "test_cases": [
        {"title": "Renew a policy", "steps": ["Submit renewal"]},
    ]})
    artifact.write_text(original)
    request = Mock(side_effect=AssertionError("Invalid designs must not call Azure DevOps"))
    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(ValueError, match="must state an expected result"):
        client.publish_test_cases_from_artifact(42, str(artifact), plan_id=1)
    request.assert_not_called()
    assert artifact.read_text() == original


def test_publish_test_cases_from_artifact_creates_cases_links_and_suite_membership(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    artifact = tmp_path / "design.json"
    artifact.write_text(
        json.dumps(
            {
                "artifact_type": "test_design",
                "title": "Story 42 Design",
                "suites": [
                    {
                        "name": "Smoke",
                        "test_cases": [
                            {
                                "id": "TC-1",
                                "title": "Login works",
                                "steps": [{"action": "Login", "expected": ""}],
                                "expected": ["Dashboard appears"],
                                "tags": ["smoke"],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    created_cases = []
    links = []
    suite_membership = []
    comments = []

    def fake_testcase_create(**kwargs):
        created_cases.append(kwargs)
        return {"created": {"id": 501, "title": kwargs["title"]}}

    monkeypatch.setattr(client, "testcase_create", fake_testcase_create)
    monkeypatch.setattr(client, "workitem_link", lambda **kwargs: links.append(kwargs) or {"updated": {"id": kwargs["source_id"]}, "relation": "tests"})
    monkeypatch.setattr(client, "testcase_add_to_suite", lambda plan_id, suite_id, test_case_id: suite_membership.append((plan_id, suite_id, test_case_id)) or {"result": "ok"})
    monkeypatch.setattr(client, "workitem_add_comment", lambda work_item_id, comment, max_comment_chars=1500: comments.append(comment) or {"work_item_id": work_item_id})

    out = client.publish_test_cases_from_artifact(work_item_id=42, file_path=str(artifact), plan_id=7, suite_id=9, tags=["regression"])

    assert out["created_count"] == 1
    assert created_cases[0]["steps"][-1]["expected"] == "Dashboard appears"
    assert set(created_cases[0]["tags"]) == {"smoke", "regression"}
    assert created_cases[0]["state"] == "Design"
    assert "validated test design artifact" in created_cases[0]["description"]
    assert str(artifact) not in created_cases[0]["description"]
    assert links[0]["target_id"] == 501
    assert links[0]["comment"] == "Generated by the background QA agent"
    assert suite_membership == [(7, 9, 501)]
    saved = json.loads(artifact.read_text(encoding="utf-8"))
    assert saved["external_plan_id"] == 7
    assert saved["suites"][0]["external_suite_id"] == 9
    assert saved["suites"][0]["test_cases"][0]["external_test_case_id"] == 501
    assert saved["suites"][0]["test_cases"][0]["publication_link_pending"] is False
    # assert "<h3" in comments[0]
    # assert "Test Cases Published" in comments[0]
    # assert str(artifact) not in comments[0]


def test_publish_test_cases_from_artifact_updates_agent_selected_case(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    artifact = tmp_path / "design-update.json"
    artifact.write_text(
        json.dumps(
            {
                "artifact_type": "test_design",
                "title": "Story 42 Design",
                "suites": [
                    {
                        "name": "Smoke",
                        "test_cases": [
                            {
                                "external_test_case_id": 501,
                                "title": "Login works",
                                "steps": [{"action": "Login", "expected": "Dashboard appears"}],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    updates = []
    links = []
    memberships = []
    monkeypatch.setattr(
        client,
        "testcase_update",
        lambda **kwargs: updates.append(kwargs)
        or {"updated": {"id": kwargs["id"], "title": kwargs["title"], "state": kwargs["state"]}},
    )
    monkeypatch.setattr(
        client,
        "testcase_create",
        lambda **_: pytest.fail("selected existing case should not be recreated"),
    )
    monkeypatch.setattr(client, "workitem_link", lambda **kwargs: links.append(kwargs))
    monkeypatch.setattr(
        client,
        "testcase_add_to_suite",
        lambda plan_id, suite_id, test_case_id: memberships.append((plan_id, suite_id, test_case_id))
        or {"result": "ok"},
    )

    out = client.publish_test_cases_from_artifact(
        work_item_id=42,
        file_path=str(artifact),
        plan_id=7,
        suite_id=9,
    )

    assert out["created_count"] == 0
    assert out["updated_count"] == 1
    assert updates[0]["id"] == 501
    assert updates[0]["state"] == "Design"
    assert links == []
    assert memberships == [(7, 9, 501)]


def test_publish_test_cases_resumes_after_link_failure_without_recreating_case(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    artifact = tmp_path / "design-retry.json"
    artifact.write_text(json.dumps({
        "artifact_type": "test_design", "title": "Story 42 Design",
        "suites": [{"name": "Smoke", "test_cases": [{
            "title": "Login works", "steps": [{"action": "Login", "expected": "Dashboard appears"}],
        }]}],
    }), encoding="utf-8")
    creates = []
    links = []
    memberships = []
    monkeypatch.setattr(client, "testcase_create", lambda **kwargs: creates.append(kwargs) or {"created": {"id": 501}})
    monkeypatch.setattr(client, "testcase_update", lambda **kwargs: {"updated": {"id": kwargs["id"]}})

    def link(**kwargs):
        links.append(kwargs)
        if len(links) == 1:
            raise AzureDevOpsError("temporary link failure")
        return {"relation": "Microsoft.VSTS.Common.TestedBy-Forward"}

    monkeypatch.setattr(client, "workitem_link", link)
    monkeypatch.setattr(client, "testcase_add_to_suite", lambda plan_id, suite_id, case_id: memberships.append((plan_id, suite_id, case_id)))

    with pytest.raises(AzureDevOpsError, match="temporary link failure"):
        client.publish_test_cases_from_artifact(42, str(artifact), plan_id=7, suite_id=9)
    interrupted = json.loads(artifact.read_text(encoding="utf-8"))["suites"][0]["test_cases"][0]
    assert interrupted["external_test_case_id"] == 501
    assert interrupted["publication_link_pending"] is True

    client.publish_test_cases_from_artifact(42, str(artifact), plan_id=7, suite_id=9)
    client.publish_test_cases_from_artifact(42, str(artifact), plan_id=7, suite_id=9)
    complete = json.loads(artifact.read_text(encoding="utf-8"))["suites"][0]["test_cases"][0]
    assert len(creates) == 1
    assert len(links) == 2
    assert memberships == [(7, 9, 501)]
    assert complete["publication_link_pending"] is False
    assert complete["publication_suite_membership"] == {"plan_id": 7, "suite_id": 9}


def test_publish_test_cases_refuses_duplicate_when_old_artifact_lacks_native_id(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    artifact = tmp_path / "design.json"
    artifact.write_text(json.dumps({
        "artifact_type": "test_design", "title": "Story 42 Design",
        "test_cases": [{
            "id": "WI-14269-TC-001", "title": "Login works",
            "steps": [{"action": "Login", "expected": "Dashboard appears"}],
        }],
    }), encoding="utf-8")
    monkeypatch.setattr(client, "search_work_items", lambda **_: {"items": [
        {"id": 501, "title": "WI-14269-TC-001 - Login works"},
    ]})
    monkeypatch.setattr(client, "testcase_create", lambda **_: pytest.fail("duplicate case should not be created"))

    with pytest.raises(ValueError, match="external_test_case_id"):
        client.publish_test_cases_from_artifact(42, str(artifact))


def test_native_case_edit_only_marks_matching_design_artifact_stale(
    client: AzureDevOpsClient, tmp_path
) -> None:
    client.path_resolve_anchor = tmp_path
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    for case_id in (501, 502):
        (artifact_dir / f"design-{case_id}.json").write_text(json.dumps({
            "artifact_type": "test_design", "title": "Design",
            "test_cases": [{"external_test_case_id": case_id, "title": "Case", "steps": [{"action": "Go"}]}],
        }), encoding="utf-8")
    (artifact_dir / "plan.json").write_text(json.dumps({"artifact_type": "test_plan", "title": "Plan"}), encoding="utf-8")

    invalidated = client._invalidate_local_test_artifacts(501)

    assert set(invalidated) == {str(artifact_dir / "design-501.json"), str(artifact_dir / "plan.json")}
    assert json.loads((artifact_dir / "design-501.json").read_text())["stale_native_case_ids"] == [501]
    assert "stale_native_case_ids" not in json.loads((artifact_dir / "design-502.json").read_text())
    assert json.loads((artifact_dir / "plan.json").read_text())["stale_native_case_ids"] == [501]


def test_native_case_edit_finds_pre_mapping_artifact_by_logical_case_id(
    client: AzureDevOpsClient, tmp_path
) -> None:
    client.path_resolve_anchor = tmp_path
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    path = artifact_dir / "design.json"
    path.write_text(json.dumps({
        "artifact_type": "test_design", "title": "Design",
        "test_cases": [{"id": "WI-14269-TC-001", "title": "Case", "steps": [{"action": "Go"}]}],
    }), encoding="utf-8")

    invalidated = client._invalidate_local_test_artifacts(
        14276, "WI-14269-TC-001 - updated threshold",
    )

    assert invalidated == [str(path)]
    assert json.loads(path.read_text())["stale_native_case_ids"] == [14276]


def test_test_case_update_tool_marks_matching_local_artifact_stale(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    client.path_resolve_anchor = tmp_path
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    path = artifact_dir / "design.json"
    path.write_text(json.dumps({
        "artifact_type": "test_design", "title": "Design",
        "test_cases": [{"id": "WI-14269-TC-001", "title": "Old", "steps": [{"action": "Go"}]}],
    }), encoding="utf-8")
    monkeypatch.setattr(client, "testcase_update", lambda **_: {
        "updated": {"id": 14276, "title": "WI-14269-TC-001 - boundary 25"},
    })

    result = client.make_tools(read_only=False)["test_case_update"].invoke({
        "id": 14276, "title": "WI-14269-TC-001 - boundary 25",
    })

    assert result["invalidated_artifacts"] == [str(path)]
    assert json.loads(path.read_text())["stale_native_case_ids"] == [14276]


def test_testcase_create_access_error_includes_attachment_fallback(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_create_work_item_raw(*args, **kwargs):
        raise AzureDevOpsError("Azure DevOps API error 403 for PATCH /_apis/wit/workitems/$Test%20Case: permission denied")

    monkeypatch.setattr(client, "create_work_item_raw", fake_create_work_item_raw)

    with pytest.raises(AzureDevOpsError) as excinfo:
        client.testcase_create(title="Login works")

    message = str(excinfo.value)
    assert "test_case_create failed because Azure DevOps test-management access appears unavailable" in message
    assert "artifact_upload" in message
    assert "work_attachment_add" in message
    assert "work_comment_add" in message


def test_publish_test_cases_from_artifact_access_error_includes_artifact_fallback(
    client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    artifact = tmp_path / "design.json"
    artifact.write_text(
        json.dumps(
            {
                "artifact_type": "test_design",
                "title": "Story 42 Design",
                "suites": [
                    {
                        "name": "Smoke",
                        "test_cases": [
                            {
                                "title": "Login works",
                                "steps": [{"action": "Login", "expected": "Dashboard appears"}],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    def fake_testcase_create(**kwargs):
        raise AzureDevOpsError("Azure DevOps API error 403 for PATCH /_apis/wit/workitems/$Test%20Case: access denied")

    monkeypatch.setattr(client, "testcase_create", fake_testcase_create)

    with pytest.raises(AzureDevOpsError) as excinfo:
        client.publish_test_cases_from_artifact(work_item_id=42, file_path=str(artifact))

    message = str(excinfo.value)
    assert "test_cases_publish_artifact failed because Azure DevOps test-management access appears unavailable" in message
    assert "artifact_upload" in message
    assert "work_attachment_add(id=42" in message
    assert "work_comment_add" in message
    assert str(artifact) in message


def test_attach_file_comment_failure_does_not_block_attachment(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from src.integrations.providers.azure_devops import AzureDevOpsWorkTrackingAdapter

    trace_file = tmp_path / "trace.md"
    trace_file.write_text("trace", encoding="utf-8")
    attachment_calls = []

    monkeypatch.setattr(
        client,
        "attachment_upload",
        lambda file_path: {"url": "https://example/uploaded-trace", "name": Path(file_path).name},
    )
    monkeypatch.setattr(
        client,
        "workitem_attach",
        lambda id, attachment_url, comment=None, max_field_chars=4000: attachment_calls.append((id, attachment_url, comment)) or {"updated": {"id": id}},
    )
    monkeypatch.setattr(
        client,
        "workitem_add_comment",
        lambda id, comment, max_comment_chars=1500: (_ for _ in ()).throw(RuntimeError("comment failed")),
    )

    work_tracking = AzureDevOpsWorkTrackingAdapter(client, connection_id="test-work")
    work_tracking.attach_file(
        "42",
        trace_file,
        comment="Agent execution trace attached from trace.md",
    )

    assert attachment_calls == [(42, "https://example/uploaded-trace", "Agent execution trace attached from trace.md")]


def test_resolve_identity_raises_for_not_found_or_ambiguous(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client, "_request_vssps", lambda *args, **kwargs: {"value": []})
    with pytest.raises(ValueError, match="Identity not found"):
        client.resolve_identity("nobody")

    monkeypatch.setattr(
        client,
        "_request_vssps",
        lambda *args, **kwargs: {"value": [{"id": "1", "providerDisplayName": "A"}, {"id": "2", "providerDisplayName": "B"}]},
    )
    with pytest.raises(ValueError, match="ambiguous"):
        client.resolve_identity("dup")


def test_make_tools_read_only_exposes_minimal_tools_and_delegates(client: AzureDevOpsClient, monkeypatch: pytest.MonkeyPatch) -> None:
    andromeda_mod = types.ModuleType("andromeda")
    andromeda_tools_mod = types.ModuleType("andromeda.tools")

    def fake_tools(fn):
        fn._is_tool = True
        return fn

    andromeda_tools_mod.tools = fake_tools
    andromeda_mod.tools = andromeda_tools_mod
    monkeypatch.setitem(sys.modules, "andromeda", andromeda_mod)
    monkeypatch.setitem(sys.modules, "andromeda.tools", andromeda_tools_mod)

    monkeypatch.setattr(client, "search_work_items", lambda **kwargs: {"count": 0, "items": [], "query": "q"})
    monkeypatch.setattr(client, "get_work_item", lambda **kwargs: {"id": kwargs["id"]})
    monkeypatch.setattr(client, "resolve_identity", lambda identity: {"display_name": identity})
    monkeypatch.setattr(client, "teamsettings_get", lambda team: {"team": team})
    monkeypatch.setattr(client, "iteration_current", lambda team: {"count": 1, "iterations": [{"team": team}]})

    tools = client.make_tools(read_only=True)
    names = tools.keys()

    assert names == {
        "work_search",
        "work_get",
        "identity_resolve",
        "work_team_settings_get",
        "work_current_iteration",
        "work_attachments_download",
    }
    assert "work_images_extract" not in names

    get_tool = tools["work_get"]
    assert get_tool.invoke({"id": 123}) == {"id": 123}
