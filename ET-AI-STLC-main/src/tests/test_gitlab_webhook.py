"""Tests for GitLab webhook verification, normalization, and summary generation."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

from src.api import app, create_app
from src.agents.streaming import run_with_responsive_loop
from src.integrations.models import EventTrigger
from src.webhooks.gitlab_webhook import (
    DEFAULT_PATH,
    SECRET_HEADER,
    AgentIdentity,
    GitLabEventAdapter,
    WebhookConfig,
    build_webhook_summary,
    classify_event,
    detect_assigned_to_agent_event,
    detect_comment_mention_event,
    is_event_by_agent,
    normalize_event,
    process_webhook_request,
    verify_webhook_token,
)

ASSIGNMENT_EVENT = EventTrigger.WORK_ITEM_ASSIGNED.value
COMMENT_MENTION_EVENT = EventTrigger.COMMENT_MENTIONED.value


@pytest.fixture
def webhook_config():
    identity = AgentIdentity(
        usernames=frozenset({"aitesterbot"}),
        display_names=frozenset({"AI Tester Bot"}),
        ids=frozenset({"42"}),
    )
    return WebhookConfig(
        shared_secret="secret123",
        mention_handle="@aitesterbot",
        agent_identity=identity,
    )


def test_verify_webhook_token():
    assert verify_webhook_token("secret123", "secret123") is True
    assert verify_webhook_token("wrong-secret", "secret123") is False
    assert verify_webhook_token(None, "secret123") is False
    assert verify_webhook_token(None, None) is False
    assert verify_webhook_token("any", None) is False


def test_is_event_by_agent(webhook_config):
    # Match by username
    payload_user = {"user": {"username": "aitesterbot"}}
    assert is_event_by_agent(payload_user, webhook_config.agent_identity) is True

    # Match by id
    payload_id = {"user_id": 42}
    assert is_event_by_agent(payload_id, webhook_config.agent_identity) is True

    # Other user
    payload_other = {"user": {"username": "human_developer"}, "user_id": 99}
    assert is_event_by_agent(payload_other, webhook_config.agent_identity) is False


def test_detect_assigned_to_agent_event(webhook_config):
    # Issue event with assignee change
    payload_assigned = {
        "object_kind": "issue",
        "changes": {
            "assignees": {
                "previous": [{"username": "dev1"}],
                "current": [{"username": "aitesterbot", "id": 42}],
            }
        },
        "assignees": [{"username": "aitesterbot", "id": 42}],
    }
    assert detect_assigned_to_agent_event(payload_assigned, webhook_config.agent_identity) is True

    # Issue event where agent was already assigned previously
    payload_not_changed = {
        "object_kind": "issue",
        "changes": {
            "assignees": {
                "previous": [{"username": "aitesterbot"}],
                "current": [{"username": "aitesterbot"}],
            }
        },
    }
    assert detect_assigned_to_agent_event(payload_not_changed, webhook_config.agent_identity) is False


def test_detect_comment_mention_event(webhook_config):
    # Note on an issue with handle mention
    payload_mention = {
        "object_kind": "note",
        "event_type": "note",
        "object_attributes": {
            "noteable_type": "Issue",
            "note": "Can you test this @aitesterbot please?",
        },
    }
    assert detect_comment_mention_event(payload_mention, mention_handle="@aitesterbot") is True
    assert detect_comment_mention_event(payload_mention, mention_handle="@otherbot") is False

    # Note on a merge request should be ignored for work item triggers
    payload_mr_note = {
        "object_kind": "note",
        "event_type": "note",
        "object_attributes": {
            "noteable_type": "MergeRequest",
            "note": "Hey @aitesterbot check this PR",
        },
    }
    assert detect_comment_mention_event(payload_mr_note, mention_handle="@aitesterbot") is False


def test_classify_event_ignores_self_action(webhook_config):
    payload = {
        "object_kind": "note",
        "event_type": "note",
        "user": {"username": "aitesterbot"},
        "object_attributes": {
            "noteable_type": "Issue",
            "note": "@aitesterbot recursive self call",
        },
    }
    capture = classify_event(payload, webhook_config)
    assert capture["matched"] is False
    assert capture[ASSIGNMENT_EVENT] is False
    assert capture[COMMENT_MENTION_EVENT] is False


def test_normalize_event(webhook_config):
    payload = {
        "object_kind": "note",
        "event_type": "note",
        "project": {"id": 10, "path_with_namespace": "mygroup/myproj"},
        "issue": {"iid": 99, "url": "https://gitlab.com/mygroup/myproj/-/issues/99"},
        "object_attributes": {
            "noteable_type": "Issue",
            "note": "Hey @aitesterbot verify fix",
        },
    }
    event = normalize_event(payload, webhook_config)
    assert event.provider == "gitlab"
    assert EventTrigger.COMMENT_MENTIONED in event.triggers
    assert event.subject.kind == "work_item"
    assert event.subject.external_id == "mygroup/myproj#99"
    assert event.subject.namespace == "mygroup/myproj"


def test_build_webhook_summary(webhook_config):
    payload = {
        "object_kind": "note",
        "event_type": "note",
        "project": {"id": 10, "path_with_namespace": "mygroup/myproj"},
        "issue": {"iid": 99, "url": "https://gitlab.com/mygroup/myproj/-/issues/99"},
        "object_attributes": {
            "noteable_type": "Issue",
            "note": "Hey @aitesterbot verify fix",
        },
    }
    summary, prompt = build_webhook_summary(payload, webhook_config)
    assert summary["matched"] is True
    assert summary["agent_dispatched"] is True
    assert summary["captured"][COMMENT_MENTION_EVENT] is True
    assert summary["work_item_id"] == "mygroup/myproj#99"
    assert prompt is not None
    assert "A work-tracking event was received" in prompt


def _request(application, method, path, **kwargs):
    async def send():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application),
            base_url="http://test",
        ) as client:
            return await client.request(method, path, **kwargs)

    return run_with_responsive_loop(send())


def test_gitlab_webhook_fastapi_route(monkeypatch):
    monkeypatch.setenv("STLC_EVENT_PROVIDER", "gitlab")
    monkeypatch.setenv("GITLAB_WEBHOOK_SECRET", "super-secret-token")
    monkeypatch.setenv("GITLAB_WEBHOOK_SHARED_SECRET", "super-secret-token")
    monkeypatch.setenv("GITLAB_AGENT_IDENTITY_USERNAMES", "aitesterbot")
    monkeypatch.setenv("GITLAB_WEBHOOK_MENTION_HANDLE", "aitesterbot")

    test_app = create_app()

    # 1. Health check GET
    get_res = _request(test_app, "GET", DEFAULT_PATH)
    assert get_res.status_code == 200
    assert get_res.json()["status"] == "ok"
    assert get_res.json()["provider"] == "gitlab"

    # 2. Unauthorized request (missing secret header)
    unauth_res = _request(test_app, "POST", DEFAULT_PATH, json={"object_kind": "issue"})
    assert unauth_res.status_code == 401

    # 3. Valid authorized request with matching comment mention
    payload = {
        "object_kind": "note",
        "event_type": "note",
        "project": {"id": 10, "path_with_namespace": "mygroup/myproj"},
        "issue": {"iid": 99, "url": "https://gitlab.com/mygroup/myproj/-/issues/99"},
        "object_attributes": {
            "noteable_type": "Issue",
            "note": "Hey @aitesterbot verify fix",
        },
    }
    with patch("src.webhooks.gitlab_webhook.schedule_agent_prompt") as mock_schedule:
        mock_schedule.return_value = "run_12345"
        res = _request(
            test_app,
            "POST",
            DEFAULT_PATH,
            json=payload,
            headers={SECRET_HEADER: "super-secret-token", "X-Gitlab-Event": "Note Hook"},
        )
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "accepted"
        assert data["run_ref"] == "run_12345"
        assert data["summary"]["work_item_id"] == "mygroup/myproj#99"
        mock_schedule.assert_called_once()


def test_gitlab_webhook_fastapi_route_submission_failed(monkeypatch):
    monkeypatch.setenv("STLC_EVENT_PROVIDER", "gitlab")
    monkeypatch.setenv("GITLAB_WEBHOOK_SECRET", "super-secret-token")
    monkeypatch.setenv("GITLAB_WEBHOOK_SHARED_SECRET", "super-secret-token")
    monkeypatch.setenv("GITLAB_AGENT_IDENTITY_USERNAMES", "aitesterbot")
    monkeypatch.setenv("GITLAB_WEBHOOK_MENTION_HANDLE", "aitesterbot")

    test_app = create_app()
    payload = {
        "object_kind": "note",
        "event_type": "note",
        "project": {"id": 10, "path_with_namespace": "mygroup/myproj"},
        "issue": {"iid": 99, "url": "https://gitlab.com/mygroup/myproj/-/issues/99"},
        "object_attributes": {
            "noteable_type": "Issue",
            "note": "Hey @aitesterbot verify fix",
        },
    }
    with patch("src.webhooks.gitlab_webhook.schedule_agent_prompt", side_effect=RuntimeError("queue full")):
        res = _request(
            test_app,
            "POST",
            DEFAULT_PATH,
            json=payload,
            headers={SECRET_HEADER: "super-secret-token", "X-Gitlab-Event": "Note Hook"},
        )
        assert res.status_code == 503
        assert res.json()["detail"] == {"status": "submission_failed"}


def test_gitlab_webhook_create_handler_standalone(webhook_config):
    import io
    from src.webhooks.gitlab_webhook import create_handler

    handler_class = create_handler(webhook_config)

    # 1. Test GET /
    handler = handler_class.__new__(handler_class)
    handler.wfile = io.BytesIO()
    handler.send_response = MagicMock()
    handler.send_header = MagicMock()
    handler.end_headers = MagicMock()

    handler.do_GET()
    handler.send_response.assert_called_with(200)
    assert b"healthy" in handler.wfile.getvalue()

    # 2. Test POST with submission failure -> 503
    payload = json.dumps({
        "object_kind": "note",
        "event_type": "note",
        "project": {"id": 10, "path_with_namespace": "mygroup/myproj"},
        "issue": {"iid": 99, "url": "https://gitlab.com/mygroup/myproj/-/issues/99"},
        "object_attributes": {
            "noteable_type": "Issue",
            "note": "Hey @aitesterbot verify fix",
        },
    }).encode("utf-8")

    handler_post = handler_class.__new__(handler_class)
    handler_post.headers = {
        "Content-Length": str(len(payload)),
        SECRET_HEADER: "secret123",
        "X-Gitlab-Event": "Note Hook",
    }
    handler_post.rfile = io.BytesIO(payload)
    handler_post.wfile = io.BytesIO()
    handler_post.send_response = MagicMock()
    handler_post.send_header = MagicMock()
    handler_post.end_headers = MagicMock()

    with patch("src.webhooks.gitlab_webhook.schedule_agent_prompt", side_effect=RuntimeError("dispatch failed")):
        handler_post.do_POST()
        handler_post.send_response.assert_called_with(503)
        assert b"submission_failed" in handler_post.wfile.getvalue()