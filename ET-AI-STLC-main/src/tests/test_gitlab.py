"""Unit tests for GitLab client and canonical agent tools."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.integrations.models import ExternalReference, RepositoryReference, WorkItemContext
from src.integrations.providers.gitlab import GitLabSourceControlAdapter, _gitlab_repo_url_locator
from src.integrations.tool_names import CANONICAL_TOOL_CONTRACTS, validate_canonical_tool_schemas
from src.tools.gitlab import GitLabClient, GitLabError, _format_subtask_description
from src.tools.workspace import workspace_base_scope


@pytest.fixture
def mock_client():
    client = GitLabClient(
        base_url="https://gitlab.example.com",
        token="test-gl-token",
        default_project="testing-org/stlc-project",
    )
    return client


def test_gitlab_client_init_and_auth(mock_client):
    assert mock_client.base_url == "https://gitlab.example.com"
    assert mock_client.api_url == "https://gitlab.example.com/api/v4"
    assert mock_client.token == "test-gl-token"
    assert mock_client.default_project == "testing-org/stlc-project"
    assert mock_client.auth_headers() == {
        "PRIVATE-TOKEN": "test-gl-token",
        "Accept": "application/json",
    }
    assert mock_client.authorization_header() == "Bearer test-gl-token"


def test_gitlab_client_missing_token(monkeypatch):
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    with pytest.raises(GitLabError, match="GITLAB_TOKEN is required"):
        GitLabClient(token="")


def test_gitlab_client_parse_issue_reference(mock_client):
    assert mock_client.parse_issue_reference("42") == ("testing-org/stlc-project", 42)
    assert mock_client.parse_issue_reference("other/proj#99") == ("other/proj", 99)
    assert mock_client.parse_issue_reference("other/proj:101") == ("other/proj", 101)
    with pytest.raises(GitLabError, match="Invalid GitLab issue identifier"):
        mock_client.parse_issue_reference("invalid-id")


@patch("src.tools.gitlab.httpx.Client")
def test_gitlab_get_project(mock_httpx_cls, mock_client):
    mock_resp = MagicMock(status_code=200, is_success=True)
    mock_resp.json.return_value = {
        "id": 123,
        "name": "stlc-project",
        "path_with_namespace": "testing-org/stlc-project",
        "default_branch": "main",
        "http_url_to_repo": "https://gitlab.example.com/testing-org/stlc-project.git",
        "web_url": "https://gitlab.example.com/testing-org/stlc-project",
    }
    mock_http_instance = MagicMock()
    mock_http_instance.request.return_value = mock_resp
    mock_http_instance.__enter__.return_value = mock_http_instance
    mock_httpx_cls.return_value = mock_http_instance

    res = mock_client.get_project("testing-org/stlc-project")
    assert res["id"] == 123
    assert res["default_branch"] == "main"


@patch("src.tools.gitlab.httpx.Client")
def test_gitlab_issue_lifecycle(mock_httpx_cls, mock_client):
    mock_http_instance = MagicMock()
    mock_http_instance.__enter__.return_value = mock_http_instance
    mock_httpx_cls.return_value = mock_http_instance

    # 1. Create issue
    mock_create_resp = MagicMock(
        status_code=201,
        is_success=True,
        json=lambda: {
            "id": 1,
            "iid": 42,
            "title": "New issue",
            "description": "Details",
            "web_url": "https://gitlab.example.com/testing-org/stlc-project/-/issues/42",
            "state": "opened",
        },
    )
    # 2. Get issue
    mock_get_resp = MagicMock(
        status_code=200,
        is_success=True,
        json=lambda: {
            "id": 1,
            "iid": 42,
            "title": "New issue",
            "description": "Details",
            "web_url": "https://gitlab.example.com/testing-org/stlc-project/-/issues/42",
            "state": "opened",
        },
    )
    # 3. Notes list
    mock_notes_resp = MagicMock(
        status_code=200,
        is_success=True,
        json=lambda: [
            {"id": 10, "body": "First comment", "system": False, "created_at": "2026-09-01T00:00:00Z"}
        ],
    )
    # 4. Note create
    mock_note_create_resp = MagicMock(
        status_code=201,
        is_success=True,
        json=lambda: {"id": 11, "body": "Agent comment"},
    )
    # 5. Update issue
    mock_update_resp = MagicMock(
        status_code=200,
        is_success=True,
        json=lambda: {"id": 1, "iid": 42, "state": "closed", "title": "Updated title"},
    )

    mock_http_instance.request.side_effect = [
        mock_create_resp,
        mock_get_resp,
        mock_notes_resp,
        mock_note_create_resp,
        mock_update_resp,
    ]

    created = mock_client.issue_create("New issue", description="Details")
    assert created["iid"] == 42

    fetched = mock_client.issue_get("42", include_notes=True)
    assert fetched["iid"] == 42
    assert len(fetched["notes"]) == 1

    note = mock_client.issue_note_create("42", "Agent comment")
    assert note["id"] == 11

    updated = mock_client.issue_update("42", state="closed")
    assert updated["state"] == "closed"


@patch("src.tools.gitlab.httpx.Client")
def test_gitlab_merge_request_operations(mock_httpx_cls, mock_client):
    mock_http_instance = MagicMock()
    mock_http_instance.__enter__.return_value = mock_http_instance
    mock_httpx_cls.return_value = mock_http_instance

    # 1. mr_find_active: found
    mock_find_resp = MagicMock(
        status_code=200,
        is_success=True,
        json=lambda: [
            {
                "id": 100,
                "iid": 5,
                "title": "Draft: Work progress",
                "state": "opened",
                "draft": True,
                "source_branch": "agent/wi-42",
                "target_branch": "main",
                "web_url": "https://gitlab.example.com/testing-org/stlc-project/-/merge_requests/5",
            }
        ],
    )
    # 2. mr_create
    mock_create_resp = MagicMock(
        status_code=201,
        is_success=True,
        json=lambda: {
            "id": 101,
            "iid": 6,
            "title": "Draft: New feature",
            "state": "opened",
            "draft": True,
            "source_branch": "agent/wi-43",
            "target_branch": "main",
            "web_url": "https://gitlab.example.com/testing-org/stlc-project/-/merge_requests/6",
        },
    )
    # 3. mr_set_draft: GET current MR then PUT updated MR
    mock_get_mr_resp = MagicMock(
        status_code=200,
        is_success=True,
        json=lambda: {"id": 101, "iid": 6, "title": "Draft: New feature"},
    )
    mock_put_mr_resp = MagicMock(
        status_code=200,
        is_success=True,
        json=lambda: {
            "id": 101,
            "iid": 6,
            "title": "New feature",
            "state": "opened",
            "source_branch": "agent/wi-43",
            "target_branch": "main",
            "web_url": "https://gitlab.example.com/testing-org/stlc-project/-/merge_requests/6",
        },
    )

    mock_http_instance.request.side_effect = [
        mock_find_resp,
        mock_create_resp,
        mock_get_mr_resp,
        mock_put_mr_resp,
    ]

    active = mock_client.mr_find_active("testing-org/stlc-project", "agent/wi-42", "main")
    assert active is not None
    assert active["change_request_id"] == 5
    assert active["is_draft"] is True

    created = mock_client.mr_create(
        "testing-org/stlc-project",
        source_branch="agent/wi-43",
        target_branch="main",
        title="New feature",
        description="PR desc",
        is_draft=True,
    )
    assert created["change_request_id"] == 6

    undrafted = mock_client.mr_set_draft("testing-org/stlc-project", mr_iid=6, is_draft=False)
    assert undrafted["title"] == "New feature"
    assert undrafted["is_draft"] is False


def test_gitlab_canonical_tool_schemas(mock_client):
    tools = mock_client.make_tools(read_only=False)
    # Ensure every tool satisfies validate_canonical_tool_schemas
    validate_canonical_tool_schemas(tools)
    expected_names = {
        "work_search",
        "work_get",
        "identity_resolve",
        "work_team_settings_get",
        "work_current_iteration",
        "work_attachments_download",
        "work_create",
        "work_update",
        "work_comment_add",
        "work_tags_add",
        "work_link",
        "defect_create_child",
        "artifact_upload",
        "work_attachment_add",
    }
    assert set(tools.keys()) == expected_names


def test_gitlab_repo_url_locator_brackets_and_punctuation():
    # Regular clean URL
    loc = _gitlab_repo_url_locator("https://gitlab.example.com/org/my-project.git", gitlab_host="gitlab.example.com")
    assert loc is not None
    assert loc.project_id_or_path == "org/my-project"

    # URL with trailing markdown brackets and punctuation
    loc_trailing = _gitlab_repo_url_locator("https://gitlab.example.com/org/my-project)]>.,;", gitlab_host="gitlab.example.com")
    assert loc_trailing is not None
    assert loc_trailing.project_id_or_path == "org/my-project"

    # URL containing square brackets that would otherwise crash urllib.parse with ValueError: Invalid IPv6 URL
    loc_bracketed = _gitlab_repo_url_locator("[https://gitlab.example.com/org/my-project]", gitlab_host="gitlab.example.com")
    # Should not raise ValueError; can return None or clean locator safely
    assert loc_bracketed is None or loc_bracketed.project_id_or_path == "org/my-project"

    # Completely malformed URL with unclosed bracket
    loc_invalid = _gitlab_repo_url_locator("http://[invalid-ipv6-url", gitlab_host="gitlab.example.com")
    assert loc_invalid is None


def test_gitlab_discover_repositories_safe_with_malformed_urls(mock_client):
    adapter = GitLabSourceControlAdapter(mock_client, connection_id="gitlab_test")
    mock_client.get_project = MagicMock(return_value={
        "id": 55,
        "name": "my-project",
        "path_with_namespace": "org/my-project",
        "default_branch": "main",
        "http_url_to_repo": "https://gitlab.example.com/org/my-project.git",
        "web_url": "https://gitlab.example.com/org/my-project",
    })

    work_item = WorkItemContext(
        reference=ExternalReference(provider="gitlab", connection_id="conn", kind="work_item", external_id="2"),
        title="Check feature",
        text=["Description with malformed [link](http://[invalid:host) and valid https://gitlab.example.com/org/my-project.git."],
        comments=["Check also with trailing punctuation https://gitlab.example.com/org/my-project)"],
        relation_urls=[],
        metadata={"project": "org/my-project"},
    )

    repos = adapter.discover_repositories(work_item)
    assert len(repos) == 1
    assert repos[0].repository_id == "55"
    assert repos[0].project == "org"


def test_gitlab_work_create_task_type(mock_client):
    tools = mock_client.make_tools(read_only=False)
    with patch.object(mock_client, "issue_create") as mock_create:
        mock_create.return_value = {
            "id": 10,
            "iid": 101,
            "title": "[Test Case] IMS-001",
            "issue_type": "issue",
            "web_url": "https://gitlab.example.com/testing-org/stlc-project/-/work_items/101",
            "state": "opened",
        }
        res = tools["work_create"].invoke(
            {
                "work_item_type": "task",
                "title": "[Test Case] IMS-001",
                "description": "Case description",
                "tags_csv": "test-case,qa",
            }
        )
        assert res["created"]["id"] == "101"
        assert res["created"]["issue_type"] == "issue"
        mock_create.assert_called_once()
        call_kwargs = mock_create.call_args[1]
        assert call_kwargs["issue_type"] == "issue"


def test_gitlab_defect_create_child_links_to_parent(mock_client):
    tools = mock_client.make_tools(read_only=False)
    with patch.object(mock_client, "issue_create") as mock_create, \
         patch.object(mock_client, "issue_link_create") as mock_link:
        mock_create.return_value = {
            "id": 11,
            "iid": 102,
            "title": "[Bug] Button not clickable",
            "web_url": "https://gitlab.example.com/testing-org/stlc-project/-/issues/102",
        }
        mock_link.return_value = {"id": 1, "link_type": "relates_to"}

        res = tools["defect_create_child"].invoke(
            {
                "parent_work_item_id": "4",
                "title": "Button not clickable",
                "description": "Details on button error",
                "tags_csv": "bug,regression",
            }
        )
        assert res["created"]["id"] == "testing-org/stlc-project#102"
        assert res["created"]["linked"] is True
        mock_link.assert_called_once_with("4", "testing-org/stlc-project#102", link_type="relates_to")


def test_gitlab_work_attachment_add_no_comment_updates_description(mock_client):
    tools = mock_client.make_tools(read_only=False)
    with patch.object(mock_client, "issue_get") as mock_get, \
         patch.object(mock_client, "issue_note_create") as mock_note, \
         patch.object(mock_client, "_request") as mock_req:
        mock_get.return_value = {"id": 1, "iid": 4, "description": "Original description"}

        res = tools["work_attachment_add"].invoke(
            {
                "id": "4",
                "attachment_url": "https://gitlab.example.com/repo/-/blob/branch/artifacts/test-plan.json",
                "comment": None,
            }
        )
        assert res["attached"] is True
        assert res["note_id"] is None
        mock_note.assert_not_called()
        mock_req.assert_called_once()
        put_body = mock_req.call_args[1]["json_body"]
        assert "### Attachments" in put_body["description"]
        assert "test-plan.json" in put_body["description"]


def test_gitlab_commit_file_to_branch(mock_client, tmp_path):
    with workspace_base_scope(tmp_path):
        test_file = tmp_path / "test-plan.json"
        test_file.write_text(json.dumps({"plan": "ok"}), encoding="utf-8")
        mock_client.path_resolve_anchor = tmp_path

        with patch.object(mock_client, "_request") as mock_req, \
             patch.object(mock_client, "get_project") as mock_proj:
            mock_proj.return_value = {"default_branch": "main"}

            # Simulate branch exists (GET branches returns 200)
            # and file does not exist (GET files raises Exception -> action = "create")
            def fake_request(method, path, **kwargs):
                if "branches" in path:
                    return {"name": "agent/wi-4"}
                if "files" in path:
                    raise Exception("Not found")
                if "commits" in path:
                    return {"id": "abcdef123456"}
                return {}

            mock_req.side_effect = fake_request

            res = mock_client.commit_file_to_branch(
                file_path="test-plan.json",
                target_path="tests/fixture.json",
                branch="agent/wi-4",
            )
            assert res["branch"] == "agent/wi-4"
            assert res["commit_id"] == "abcdef123456"
            assert "agent/wi-4" in res["blob_url"]
            assert "test-plan.json" in res["markdown"]


def test_format_subtask_description_converts_plain_sample():
    sample = (
        r"Suite: Policy Listing - Details Action\n"
        r"Priority: Critical\n"
        r"Tags: AC1, policy-listing, smoke\n\n"
        r"Preconditions:\n"
        r"- User is logged in as Admin\n"
        r"- User is on the Policy Listing page\n"
        r"- At least one policy record is visible in the listing\n\n"
        r"Steps:\n"
        r"1. Navigate to IMS Base URL\n"
        r"2. Login with Admin/Admin1234\n"
        r"3. Navigate to Policy Listing page\n"
        r"4. Wait for policy listing to load\n"
        r"5. Locate at least one policy record row\n"
        r"6. Assert a Details action (link/button/menu item) is visible and enabled\n\n"
        r"Expected: A Details action is visible and enabled for the policy record, identifiable by a stable locator."
    )
    formatted = _format_subtask_description(sample)
    assert "### Summary" in formatted
    assert "- **Suite**: Policy Listing - Details Action" in formatted
    assert "- **Priority**: Critical" in formatted
    assert "### Preconditions" in formatted
    assert "- User is logged in as Admin" in formatted
    assert "### Test Steps" in formatted
    assert "1. Navigate to IMS Base URL" in formatted
    assert "### Expected Result" in formatted
    assert "Details action is visible" in formatted


def test_gitlab_work_create_formats_subtask_description(mock_client):
    tools = mock_client.make_tools(read_only=False)
    with patch.object(mock_client, "issue_create") as mock_create:
        mock_create.return_value = {
            "id": 20,
            "iid": 201,
            "title": "[Test Case] IMS-002",
            "issue_type": "issue",
        }
        raw_desc = "Suite: Policy Listing\nPriority: High\n\nSteps:\n1. Click button\n\nExpected: Details displayed."
        tools["work_create"].invoke(
            {
                "work_item_type": "task",
                "title": "[Test Case] IMS-002",
                "description": raw_desc,
            }
        )
        mock_create.assert_called_once()
        desc_passed = mock_create.call_args[1]["description"]
        assert "### Summary" in desc_passed
        assert "### Test Steps" in desc_passed
        assert "### Expected Result" in desc_passed

@pytest.mark.parametrize("path", ["[report.json](<url>)", "artifacts/missing-report.json"])
def test_gitlab_attachment_rejects_missing_file_instead_of_claiming_success(mock_client, path):
    tools = mock_client.make_tools(read_only=False)
    with patch.object(mock_client, "issue_note_create") as note:
        with pytest.raises(FileNotFoundError):
            tools["work_attachment_add"].invoke({"id": "15", "attachment_url": path, "comment": "Uploaded"})
        note.assert_not_called()


def test_gitlab_commit_file_to_branch_resolves_project_namespace(mock_client, tmp_path):
    with workspace_base_scope(tmp_path):
        test_file = tmp_path / 'summary.json'
        test_file.write_text(json.dumps({'summary': 'ok'}), encoding='utf-8')
        mock_client.path_resolve_anchor = tmp_path
        mock_client.default_project = '999'

        with patch.object(mock_client, '_request') as mock_req, \
             patch.object(mock_client, 'get_project') as mock_proj:
            mock_proj.return_value = {
                'default_branch': 'main',
                'path_with_namespace': 'my-group/my-repo',
                'web_url': 'https://gitlab.example.com/my-group/my-repo',
            }

            def fake_request(method, path, **kwargs):
                if 'branches' in path:
                    return {'name': 'main'}
                if 'files' in path:
                    raise Exception('Not found')
                if 'commits' in path:
                    return {'id': 'c0ffee123456'}
                return {}

            mock_req.side_effect = fake_request

            res = mock_client.commit_file_to_branch(
                file_path='summary.json',
                target_path='tests/summary.json',
                branch='agent/wi-4',
                project_override='999',
            )
            assert 'my-group/my-repo' in res['blob_url']
            assert '999' not in res['blob_url']
            assert res['path_display'] == 'agent/wi-4/tests/summary.json'
            assert '(path: `agent/wi-4/tests/summary.json`)' in res['markdown']


def test_gitlab_attach_file_formats_attachments_section(mock_client, tmp_path):
    from src.integrations.providers.gitlab import GitLabWorkTrackingAdapter

    test_file = tmp_path / 'test_report.json'
    test_file.write_text('{}', encoding='utf-8')

    adapter = GitLabWorkTrackingAdapter(mock_client, connection_id='gl_conn')
    with patch.object(mock_client, 'upload_file') as mock_upload, \
         patch.object(mock_client, 'issue_note_create') as mock_note:
        mock_upload.return_value = {
            'blob_url': 'https://gitlab.example.com/team/repo/-/blob/main/artifacts/test_report.json',
            'branch': 'main',
            'rel_path': 'artifacts/test_report.json',
        }

        adapter.attach_file('33', test_file, comment='Test executed successfully')
        mock_note.assert_called_once()
        body = mock_note.call_args[1]['body']
        assert 'Test executed successfully' in body
        assert '### Attachments' in body
        assert '[test_report.json](https://gitlab.example.com/team/repo/-/blob/main/artifacts/test_report.json)' in body


def test_gitlab_upload_file_preserves_dash_segment(mock_client, tmp_path):
    with workspace_base_scope(tmp_path):
        test_file = tmp_path / 'evidence.png'
        test_file.write_bytes(b'dummy-image-bytes')
        mock_client.path_resolve_anchor = tmp_path
        mock_client.default_project = 'group/my-proj'

        with patch.object(mock_client, 'get_project') as mock_proj, \
             patch.object(mock_client, '_request') as mock_req:
            mock_proj.return_value = {'path_with_namespace': 'group/my-proj'}

            # Case 1: GitLab returns url with /uploads/ and full_path with /-/uploads/
            mock_req.return_value = {
                'url': '/uploads/def456/evidence.png',
                'full_path': '/-/uploads/def456/evidence.png',
            }
            res1 = mock_client.upload_file('evidence.png')
            assert res1['full_url'] == 'https://gitlab.example.com/group/my-proj/-/uploads/def456/evidence.png'
            assert '/-/uploads/' in res1['full_url']

            # Case 2: GitLab returns only url: /uploads/... without full_path
            mock_req.return_value = {
                'url': '/uploads/abc123/evidence.png',
            }
            res2 = mock_client.upload_file('evidence.png')
            assert res2['full_url'] == 'https://gitlab.example.com/group/my-proj/-/uploads/abc123/evidence.png'
            assert '/-/uploads/' in res2['full_url']


def test_gitlab_work_attachment_add_normalizes_uploads_url(mock_client):
    tools = mock_client.make_tools(read_only=False)
    with patch.object(mock_client, 'issue_note_create') as mock_note:
        mock_note.return_value = {'id': 99}

        # Passing an un-normalized /uploads/... URL should be converted to /-/uploads/...
        res = tools['work_attachment_add'].invoke(
            {
                'id': '10',
                'attachment_url': 'https://gitlab.example.com/group/my-proj/uploads/abc/img.png',
                'comment': 'Done',
            }
        )
        assert res['attached'] is True
        mock_note.assert_called_once()
        body = mock_note.call_args[1]['body']
        assert 'https://gitlab.example.com/group/my-proj/-/uploads/abc/img.png' in body


def test_gitlab_work_attachment_add_preserves_local_uploads_path(mock_client, tmp_path):
    with workspace_base_scope(tmp_path):
        uploads_dir = tmp_path / 'artifacts' / 'uploads'
        uploads_dir.mkdir(parents=True, exist_ok=True)
        local_file = uploads_dir / 'screenshot.png'
        local_file.write_bytes(b'fake-image-bytes')
        mock_client.path_resolve_anchor = tmp_path

        tools = mock_client.make_tools(read_only=False)
        with patch.object(mock_client, 'upload_file') as mock_upload, \
             patch.object(mock_client, 'issue_note_create') as mock_note:
            mock_upload.return_value = {
                'blob_url': 'https://gitlab.example.com/group/my-proj/-/uploads/xyz/screenshot.png',
                'branch': 'main',
                'rel_path': 'artifacts/screenshot.png',
            }
            mock_note.return_value = {'id': 101}

            res = tools['work_attachment_add'].invoke(
                {
                    'id': '10',
                    'attachment_url': 'artifacts/uploads/screenshot.png',
                    'comment': 'Uploaded local screenshot',
                }
            )
            assert res['attached'] is True
            mock_upload.assert_called_once()
            called_path = mock_upload.call_args[0][0]
            assert Path(called_path) == local_file
            assert '-/uploads' not in str(called_path)
