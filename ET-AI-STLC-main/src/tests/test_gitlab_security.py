"""Regression checks for GitLab's shared security and adapter contracts."""
import io
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.request import Request

import httpx
import pytest

from src.integrations.config import IntegrationSettings
from src.integrations.models import ExternalReference, WorkItemContext
from src.integrations.providers.gitlab import GitLabSourceControlAdapter, GitLabWorkTrackingAdapter
from src.integrations.registry import build_integration_bundle
from src.security import SecurityPolicyError
from src.tools.gitlab import GitLabClient, GitLabError, _MediaRedirectHandler
from src.webhooks import gitlab_webhook as webhook
from src.tests.test_gitlab_webhook import _request
from src.api import create_app


@pytest.fixture
def client(tmp_path):
    from src.tools.workspace import workspace_base_scope
    with workspace_base_scope(tmp_path):
        yield GitLabClient(base_url="https://gitlab.example.test", token="fixture-token", default_project="team/qa", path_resolve_anchor=tmp_path)


@pytest.fixture
def config():
    return webhook.WebhookConfig(
        shared_secret="fixture-secret", mention_handle="@qa-bot",
        agent_identity=webhook.AgentIdentity(usernames=frozenset({"qa-bot"})),
        settings=IntegrationSettings(work_tracking_provider="gitlab", event_provider="gitlab"),
    )


def payload(actor=None):
    return {
        "object_kind": "note", "user": actor or {},
        "project": {"path_with_namespace": "team/qa"}, "issue": {"iid": 42},
        "object_attributes": {"noteable_type": "Issue", "note": "@qa-bot please test"},
    }


@pytest.mark.parametrize("actor,allowed,status", [
    ({"id": 7, "username": "qa-lead"}, "gitlab:7", 200),
    ({"username": "qa-lead"}, "gitlab:qa-lead", 200),
    ({"email": "qa@example.test"}, "gitlab:qa@example.test", 200),
    ({"id": 8}, "gitlab:7", 403),
    ({"name": "qa-lead"}, "gitlab:qa-lead", 403),
    ({}, "gitlab:7", 403),
])
def test_verified_ingress_authorizes_initiating_actor(monkeypatch, config, actor, allowed, status):
    monkeypatch.setenv("STLC_ALLOWED_TRIGGER_ACTORS", allowed)
    monkeypatch.setenv("STLC_ALLOWED_EVENT_SCOPES", "gitlab:team/qa")
    monkeypatch.setattr(webhook, "get_webhook_config", lambda: config)
    submit = Mock(return_value={"run_id": "accepted"})
    monkeypatch.setattr(webhook, "schedule_agent_prompt", submit)
    app = create_app(IntegrationSettings(event_provider="gitlab"))
    response = _request(app, "POST", webhook.DEFAULT_PATH, json=payload(actor), headers={webhook.SECRET_HEADER: config.shared_secret})
    assert response.status_code == status
    if status == 200:
        assert response.json()["run_ref"] == {"run_id": "accepted"}
        assert submit.call_args.kwargs["work_item"].external_id == "team/qa#42"
        request_data = submit.call_args.kwargs["request_data"]
        assert request_data["comment"] == "@qa-bot please test"
        assert request_data["work_item_id"] == "team/qa#42"
        assert "_request_data" not in response.json()
        assert "_request_data" not in response.json()["summary"]
    else:
        assert "run_ref" not in response.json()
        submit.assert_not_called()


def test_project_default_and_out_of_scope_denial(monkeypatch, config):
    monkeypatch.setenv("STLC_ALLOWED_TRIGGER_ACTORS", "gitlab:7")
    monkeypatch.delenv("STLC_ALLOWED_EVENT_SCOPES")
    monkeypatch.setenv("GITLAB_PROJECT", "team/qa")
    raw = payload({"id": 7})
    assert webhook.process_webhook_request(json.dumps(raw).encode(), secret_header=config.shared_secret, config=config)[0] == 200
    raw["project"]["path_with_namespace"] = "another/project"
    status, summary, prompt = webhook.process_webhook_request(json.dumps(raw).encode(), secret_header=config.shared_secret, config=config)
    assert status == 403 and prompt is None
    assert summary == {"status": "trigger_not_authorized"}


def test_gitlab_capacity_rejection_is_retryable(monkeypatch, config):
    from src.runtime import RuntimeCapacityError
    monkeypatch.setattr(webhook, "get_webhook_config", lambda: config)
    monkeypatch.setattr(webhook, "schedule_agent_prompt", Mock(side_effect=RuntimeCapacityError("full")))
    app = create_app(IntegrationSettings(event_provider="gitlab"))
    response = _request(app, "POST", webhook.DEFAULT_PATH, json=payload({"id": 7}), headers={webhook.SECRET_HEADER: config.shared_secret})
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "5"


def test_delivery_fingerprint_is_stable_but_distinct_notes_remain_distinct(config):
    first = payload({"id": 7})
    first["object_attributes"]["id"] = 101
    adapter = webhook.GitLabEventAdapter(config)
    assert adapter.normalize(first).delivery_id == adapter.normalize(dict(reversed(list(first.items())))).delivery_id
    second = json.loads(json.dumps(first))
    second["object_attributes"]["id"] = 102
    assert adapter.normalize(first).delivery_id != adapter.normalize(second).delivery_id


def test_config_requires_secret_before_accepting_gitlab(monkeypatch):
    monkeypatch.setenv("STLC_EVENT_PROVIDER", "gitlab")
    monkeypatch.setenv("STLC_TEST_MANAGEMENT_PROVIDER", "none")
    monkeypatch.delenv("GITLAB_WEBHOOK_SHARED_SECRET", raising=False)
    monkeypatch.delenv("GITLAB_WEBHOOK_SECRET", raising=False)
    with pytest.raises(ValueError, match="GITLAB_WEBHOOK_SHARED_SECRET"):
        webhook.WebhookConfig.from_env()


def test_credential_never_follows_cdn_redirect(client):
    req = Request("https://gitlab.example.test/team/qa/-/uploads/a/image.png", headers={"PRIVATE-TOKEN": "fixture-token", "Authorization": "Bearer fixture-token"})
    handler = _MediaRedirectHandler(client._validate_media_url, client._is_gitlab_host)
    redirected = handler.redirect_request(req, None, 302, "Found", {}, "https://uploads.gitlab.com/a/image.png")
    assert redirected is not None
    assert not {"private-token", "authorization"}.intersection(key.lower() for key in redirected.headers)
    assert not client._is_gitlab_host("https://uploads.gitlab.com/image.png")
    with pytest.raises(ValueError):
        client._validate_media_url("https://evil.gitlab.example.test/image.png")
    with pytest.raises(ValueError):
        client._validate_media_url("https://gitlab.example.test:8443/image.png")


def test_discovery_filters_before_api_and_ignores_issue_and_merge_request_links(monkeypatch, client):
    monkeypatch.setenv("STLC_ALLOWED_SOURCE_REPOSITORIES", "gitlab:team/qa")
    client.get_project = Mock(return_value={"id": 1, "path_with_namespace": "team/qa", "default_branch": "main", "http_url_to_repo": "https://gitlab.example.test/team/qa.git"})
    context = WorkItemContext(
        reference=ExternalReference("azure_devops", "work", "work_item", "42", "Board"),
        text=("repository: other/private branch: secret",),
    )
    adapter = GitLabSourceControlAdapter(client, connection_id="gitlab-source")
    assert adapter.discover_repositories(context) == []
    client.get_project.assert_not_called()
    context = replace(context, text=("https://gitlab.example.test/team/qa/-/issues/42 https://gitlab.example.test/team/qa/-/merge_requests/5",))
    repos = adapter.discover_repositories(context)
    assert len(repos) == 1 and repos[0].project == "team" and repos[0].name == "qa"
    client.get_project.assert_called_once_with("team/qa")
    client.get_project.return_value["http_url_to_repo"] = "https://gitlab.example.test/other/private.git"
    assert adapter.discover_repositories(context) == []


def test_source_mutations_are_scoped(monkeypatch, client):
    monkeypatch.setenv("STLC_ALLOWED_SOURCE_REPOSITORIES", "gitlab:team/qa")
    client._request = Mock()
    with pytest.raises(SecurityPolicyError):
        client.mr_create("other/private", "agent/42", "main", "Tests", "Details")
    client._request.assert_not_called()


def test_configured_numeric_repository_resolves_before_canonical_scope_check(monkeypatch, client):
    client.default_project = "999"
    client.get_project = Mock(return_value={"id": 999, "path_with_namespace": "team/qa", "default_branch": "main", "http_url_to_repo": "https://gitlab.example.test/team/qa.git"})
    monkeypatch.setenv("STLC_ALLOWED_SOURCE_REPOSITORIES", "gitlab:team/qa")
    context = WorkItemContext(reference=ExternalReference("azure_devops", "work", "work_item", "42", "Board"))
    adapter = GitLabSourceControlAdapter(client, connection_id="gitlab-source")
    assert len(adapter.discover_repositories(context)) == 1
    monkeypatch.setenv("STLC_ALLOWED_SOURCE_REPOSITORIES", "gitlab:other/private")
    assert adapter.discover_repositories(context) == []


def test_merge_request_preserves_qualified_story_reference(client):
    from src.integrations.models import RepositoryReference
    client.mr_create = Mock(return_value={"iid": 1})
    adapter = GitLabSourceControlAdapter(client, connection_id="gitlab-source")
    repository = RepositoryReference(provider="gitlab", connection_id="gitlab-source", repository_id="1", project="team", name="qa", branch="main", default_branch="main", clone_url="https://gitlab.example.test/team/qa.git")
    adapter.create_change_request(repository, source_branch="agent/42", target_branch="main", title="Tests", description="Details", work_item=ExternalReference("gitlab", "work", "work_item", "other/story#42", "other/story"), is_draft=True)
    assert client.mr_create.call_args.kwargs["description"] == "Related to other/story#42\n\nDetails"


def test_identity_search_does_not_assign_a_partial_match(client):
    client._request = Mock(side_effect=[[], [{"id": 8, "username": "qa-lead-other", "name": "QA Lead"}]])
    with pytest.raises(GitLabError, match="not found"):
        client.user_resolve("qa-lead")


def test_work_get_honors_requested_comment_limit(client):
    client._request = Mock(return_value={"iid": 42})
    client.issue_notes_list = Mock(return_value=[])
    client.make_tools(read_only=True)["work_get"].invoke({"id": "team/qa#42", "comments_top": 150})
    client.issue_notes_list.assert_called_once_with("team/qa#42", top=150)


def test_numeric_upload_resolves_path_before_mutation(client, tmp_path):
    from src.tools.workspace import workspace_base_scope
    file = tmp_path / "video.webm"
    file.write_bytes(b"fixture")
    client.get_project = Mock(side_effect=GitLabError("metadata unavailable"))
    client._request = Mock()
    with workspace_base_scope(tmp_path), pytest.raises(GitLabError, match="metadata unavailable"):
        client.upload_file(file, project_override="999")
    client._request.assert_not_called()


def test_attachment_write_failure_propagates(client):
    client.issue_get = Mock(return_value={"description": ""})
    client._request = Mock(side_effect=GitLabError("write failed"))
    with pytest.raises(GitLabError, match="write failed"):
        client.make_tools()["work_attachment_add"].invoke({"id": "42", "attachment_url": "https://gitlab.example.test/uploads/a/report.json"})


def test_upload_and_direct_commit_reject_runtime_credentials(monkeypatch, client, tmp_path):
    from src.tools.workspace import workspace_base_scope
    monkeypatch.setenv("GITLAB_TOKEN", "do-not-publish-runtime-key")
    file = tmp_path / "secret.txt"
    file.write_text("do-not-publish-runtime-key")
    client._request = Mock()
    with workspace_base_scope(tmp_path):
        for operation in (lambda: client.upload_file(file), lambda: client.commit_file_to_branch(file, branch="agent/42", target_path="tests/fixture.txt")):
            with pytest.raises(GitLabError, match="runtime credential"):
                operation()
    client._request.assert_not_called()


@pytest.mark.parametrize("selector", ["none", "disabled", "off"])
def test_gitlab_bundle_uses_registered_optional_test_management(monkeypatch, tmp_path, selector):
    monkeypatch.setenv("GITLAB_TOKEN", "fixture-token")
    monkeypatch.setenv("GITLAB_PROJECT", "team/qa")
    settings = IntegrationSettings(work_tracking_provider="gitlab", source_control_provider="gitlab", test_management_provider=selector, event_provider="gitlab")
    bundle = build_integration_bundle(tmp_path, settings=settings)
    assert bundle.test_management.provider == "none"
    assert bundle.work_tracking.client is bundle.source_control.client
    assert "work_get" in bundle.make_tools() and "defect_create_child" in bundle.make_tools()


def test_paginated_reads_and_bounded_retries_use_actual_httpx_responses(monkeypatch, client):
    responses = [httpx.Response(429, headers={"Retry-After": "0"}), httpx.Response(503), httpx.Response(200, json=[{"iid": 1}, {"iid": 2}])]
    transport = Mock()
    transport.__enter__ = Mock(return_value=transport)
    transport.__exit__ = Mock(return_value=False)
    transport.request = Mock(side_effect=responses)
    monkeypatch.setattr("src.tools.gitlab.httpx.Client", Mock(return_value=transport))
    monkeypatch.setattr("src.tools.gitlab.time.sleep", lambda _: None)
    assert len(client.issue_search(top=2)) == 2
    assert transport.request.call_count == 3
    transport.request.reset_mock(side_effect=True)
    transport.request.return_value = httpx.Response(503)
    with pytest.raises(GitLabError, match="503"):
        client.issue_create("new issue")
    assert transport.request.call_count == 1  # ambiguous creates are never blindly retried


def test_notes_pagination_preserves_followup_approvals(client):
    def page(method, path, *, params):
        assert params["sort"] == "desc" and params["order_by"] == "created_at"
        return [{"body": "approval"}, *({"body": f"note-{i}"} for i in range(99, 0, -1))] if params["page"] == 1 else [{"body": "oldest"}]
    client._request = Mock(side_effect=page)
    notes = client.issue_notes_list("42", top=101)
    assert len(notes) == 101 and notes[-1]["body"] == "approval"
    assert client.issue_notes_list("42", top=3)[-1]["body"] == "approval"


def test_attachment_failure_is_not_reported_as_success(client, tmp_path):
    client.upload_file = Mock(side_effect=GitLabError("upload denied"))
    client.issue_note_create = Mock()
    adapter = GitLabWorkTrackingAdapter(client, connection_id="work")
    with pytest.raises(GitLabError, match="upload denied"):
        adapter.attach_file("team/qa#42", tmp_path / "video.webm", comment="Evidence")
    client.issue_note_create.assert_not_called()


@pytest.mark.parametrize("state", ["closed", "Close", " CLOSED "])
def test_work_update_never_sends_a_close_event(client, state):
    client._request = Mock(return_value={"iid": 42, "state": "opened"})
    client.make_tools()["work_update"].invoke({"id": "42", "state": state, "priority": 1})
    body = client._request.call_args.kwargs["json_body"]
    assert "state_event" not in body
    assert body["add_labels"] == "priority-1"


def test_downloads_enforce_aggregate_and_attempt_budgets(monkeypatch, client):
    monkeypatch.setenv("STLC_ATTACHMENT_MAX_FILES", "2")
    monkeypatch.setenv("STLC_ATTACHMENT_MAX_BYTES", "4")
    monkeypatch.setenv("STLC_ATTACHMENT_MAX_TOTAL_BYTES", "5")
    client.issue_get = Mock(return_value={"description": " ".join(
        f"![image]({client.base_url}/uploads/{index}.png)" for index in range(3)
    )})
    client._download_media = Mock(return_value=b"abc")
    result = client.extract_issue_images("42")
    assert result["saved_count"] == 1
    assert result["skipped_count"] == 2
    assert result["limited_count"] >= 1
    assert client._download_media.call_count == 2


def test_media_response_size_is_bounded(monkeypatch, client):
    monkeypatch.setenv("STLC_ATTACHMENT_MAX_BYTES", "4")
    response = Mock(headers={"Content-Length": "5"})
    response.geturl.return_value = client.base_url + "/uploads/image.png"
    opener = Mock()
    opener.open.return_value.__enter__ = Mock(return_value=response)
    opener.open.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("src.tools.gitlab.request.build_opener", lambda *_: opener)
    with pytest.raises(SecurityPolicyError, match="maximum size"):
        client._download_media(response.geturl())
    response.read.assert_not_called()


def test_attachment_tool_downloads_document_requirements_without_fetching_unrelated_links(client):
    client.issue_get = Mock(return_value={"description": (
        "[requirements](/uploads/criteria.pdf) ![screenshot](/uploads/screen.png) "
        "[external](https://unrelated.test/page)"
    )})
    client._download_media = Mock(return_value=b"fixture")
    result = client.make_tools()["work_attachments_download"].invoke({"work_item_id": "42", "output_path": "attachments"})
    assert {file["name"] for file in result["saved"]} == {"criteria.pdf", "screen.png"}
    assert result["saved_count"] == 2
    assert client._download_media.call_count == 2


def test_download_destination_swap_cannot_write_outside_workspace(client, tmp_path):
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    destination = tmp_path / "images"
    client.issue_get = Mock(return_value={"description": "![image](/uploads/screen.png)"})

    def swap(_):
        destination.rename(tmp_path / "original-images")
        destination.symlink_to(outside, target_is_directory=True)
        return b"image"

    client._download_media = Mock(side_effect=swap)
    result = client.extract_issue_images("42", output_path="images")
    assert result["saved_count"] == 0
    assert list(outside.iterdir()) == []


def test_upload_source_swap_cannot_read_outside_workspace(monkeypatch, client, tmp_path):
    from src.tools.workspace import workspace_filesystem
    source = tmp_path / "evidence.txt"
    source.write_text("safe")
    outside = tmp_path.parent / (tmp_path.name + "-secret.txt")
    outside.write_text("private outside data")
    filesystem = workspace_filesystem(tmp_path)

    def swap(_):
        source.unlink()
        source.symlink_to(outside)
        return filesystem

    monkeypatch.setattr("src.tools.gitlab.workspace_filesystem", swap)
    client._request = Mock()
    with pytest.raises((OSError, ValueError)):
        client.upload_file(source)
    client._request.assert_not_called()


def test_upload_bytes_are_bounded_before_mutation(monkeypatch, client, tmp_path):
    monkeypatch.setenv("STLC_ATTACHMENT_MAX_BYTES", "4")
    source = tmp_path / "evidence.txt"
    source.write_bytes(b"12345")
    client._request = Mock()
    with pytest.raises(ValueError, match="read limit|maximum size"):
        client.upload_file(source)
    client._request.assert_not_called()


def test_approval_comment_records_use_stable_author_identity(client):
    client.issue_get = Mock(return_value={"iid": 42, "notes": [
        {"id": 8, "body": "Approve this defect batch", "author": {"id": 7, "username": "qa-lead", "name": "Display only"}},
        {"id": 9, "body": "System update", "system": True, "author": {"id": 99}},
    ]})
    adapter = GitLabWorkTrackingAdapter(client, connection_id="work")
    records = adapter.get_work_item_context("team/qa#42").metadata["comment_records"]
    assert len(records) == 1
    assert records[0]["author_ids"] == ("7", "qa-lead")
    assert records[0]["id"] == "8"


def test_status_write_failure_propagates(client):
    client.issue_update = Mock(side_effect=GitLabError("status write failed"))
    with pytest.raises(GitLabError, match="status write failed"):
        GitLabWorkTrackingAdapter(client, connection_id="work").set_agent_status("42", "Failed")


def test_issue_backed_case_lifecycle_replaces_only_the_other_lifecycle_label(client):
    client.issue_update = Mock(return_value={"labels": ["customer", "stlc:ready"]})
    client.make_tools()["work_tags_add"].invoke({"id": "42", "tags_csv": "stlc:ready"})
    assert client.issue_update.call_args.kwargs == {"add_labels": ["stlc:ready"], "remove_labels": ["stlc:design"]}


def test_legacy_handler_passes_external_event_data_separately(monkeypatch, config):
    submit = Mock(return_value={"run_id": "accepted"})
    monkeypatch.setattr(webhook, "schedule_agent_prompt", submit)
    raw = json.dumps(payload({"id": 7, "username": "qa-lead"})).encode()
    handler_class = webhook.create_handler(config)
    handler = handler_class.__new__(handler_class)
    handler.headers = {"Content-Length": str(len(raw)), webhook.SECRET_HEADER: config.shared_secret}
    handler.rfile, handler.wfile = io.BytesIO(raw), io.BytesIO()
    handler.send_response, handler.send_header, handler.end_headers = Mock(), Mock(), Mock()
    handler.do_POST()
    assert submit.call_args.kwargs["request_data"]["comment"] == "@qa-bot please test"
    assert "_request_data" not in json.loads(handler.wfile.getvalue())


def test_gitlab_bundle_defect_guard_receives_current_approval_records(monkeypatch, client, tmp_path):
    from src.defect_approval import DefectApprovalDecision, approval_scope
    monkeypatch.setenv("GITLAB_TOKEN", "fixture-token")
    monkeypatch.setenv("GITLAB_PROJECT", "team/qa")
    monkeypatch.setenv("STLC_REQUIRE_DEFECT_APPROVAL", "true")
    monkeypatch.setenv("STLC_ALLOWED_DEFECT_APPROVERS", "gitlab:7")
    settings = IntegrationSettings(work_tracking_provider="gitlab", source_control_provider="gitlab", test_management_provider="none", event_provider="gitlab")
    bundle = build_integration_bundle(tmp_path, settings=settings)
    bundle.work_tracking.client = client
    client.issue_get = Mock(return_value={"iid": 42, "notes": [
        {"id": 8, "body": "Approved defect batch", "author": {"id": 7, "username": "qa-lead"}},
    ]})
    client.issue_create = Mock(return_value={"iid": 99})
    client.issue_link_create = Mock(return_value={})
    review = Mock(return_value=DefectApprovalDecision(decision="approved", reason="Batch approved", approval_comment_ids=["8"]))
    monkeypatch.setattr("src.defect_approval.review_defect_approval", review)
    item = ExternalReference("gitlab", bundle.work_tracking.connection_id, "work_item", "team/qa#42", "team/qa")
    with approval_scope(item):
        result = bundle.make_tools()["defect_create_child"].invoke({"parent_work_item_id": "team/qa#42", "title": "Observed defect", "description": "Assertion and evidence"})
    assert result["created"]["id"] == "team/qa#99"
    assert review.call_args.kwargs["comments"][0]["author_ids"] == ("7", "qa-lead")
    client.issue_create.assert_called_once()
