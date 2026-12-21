from __future__ import annotations

import asyncio
import json
from unittest.mock import patch
import httpx
import pytest
import hashlib
import hmac
from src import api
from src.integrations.config import IntegrationSettings
from src.integrations.models import ExternalReference
from src.webhooks import jira_webhook
from src.webhooks.jira_webhook import (
    ASSIGNMENT_EVENT,
    COMMENT_MENTION_EVENT,
    SECRET_HEADER,
    AgentIdentity,
    WebhookConfig,
    adf_to_text,
    agent_identity_from_env,
    assignee_matches_agent,
    build_jira_webhook_summary,
    classify_jira_event,
    detect_assigned_to_agent_event,
    detect_comment_mention_event,
    is_event_by_agent,
    work_item_reference_from_summary,
)


def _sample_identity() -> AgentIdentity:
    return AgentIdentity(
        unique_names=frozenset({"agent@example.com"}),
        display_names=frozenset({"stlc agent"}),
        ids=frozenset({"712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832"}),
    )


def _sample_config(**kwargs: object) -> WebhookConfig:
    base = {
        "shared_secret": "test-jira-secret",
        "mention_handle": "@stlc-agent",
        "agent_identity": _sample_identity(),
        "max_payload_bytes": 1024 * 1024,
        "connection_id": "jira-events",
        "settings": IntegrationSettings(
            work_tracking_provider="jira",
            source_control_provider="jira",
            test_management_provider="jira",
            event_provider="jira",
            work_tracking_connection="jira-work",
            source_control_connection="jira-source",
            test_management_connection="jira-test",
            event_connection="jira-events",
        ),
    }
    base.update(kwargs)
    return WebhookConfig(**base)


# ---------------------------------------------------------------------------
# Agent Identity Matching
# ---------------------------------------------------------------------------

def test_assignee_matches_agent_by_account_id() -> None:
    identity = _sample_identity()
    assignee = {
        "accountId": "712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832",
        "displayName": "Any Name",
    }
    assert assignee_matches_agent(assignee, identity) is True


def test_assignee_matches_agent_by_email() -> None:
    identity = _sample_identity()
    assignee = {
        "accountId": "other-id",
        "emailAddress": "Agent@Example.com",
    }
    assert assignee_matches_agent(assignee, identity) is True


def test_assignee_matches_agent_by_display_name() -> None:
    identity = _sample_identity()
    assignee = {
        "accountId": "other-id",
        "displayName": "STLC Agent",
    }
    assert assignee_matches_agent(assignee, identity) is True


def test_assignee_matches_agent_raw_string() -> None:
    identity = _sample_identity()
    assert assignee_matches_agent("agent@example.com", identity) is True
    assert assignee_matches_agent("712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832", identity) is True
    assert assignee_matches_agent("unknown-user", identity) is False


def test_assignee_matches_agent_false_when_unconfigured_or_mismatched() -> None:
    assert assignee_matches_agent({"accountId": "123"}, AgentIdentity()) is False
    assert assignee_matches_agent(None, _sample_identity()) is False
    assert assignee_matches_agent({"accountId": "999", "displayName": "User"}, _sample_identity()) is False


# ---------------------------------------------------------------------------
# Assignment Event Detection
# ---------------------------------------------------------------------------

def test_detect_assigned_to_agent_on_issue_created() -> None:
    identity = _sample_identity()
    payload = {
        "webhookEvent": "jira:issue_created",
        "issue": {
            "key": "SCRUM-100",
            "fields": {
                "assignee": {
                    "accountId": "712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832",
                }
            },
        },
    }
    assert detect_assigned_to_agent_event(payload, identity) is True


def test_detect_assigned_to_agent_on_issue_updated_with_changelog() -> None:
    identity = _sample_identity()
    payload = {
        "webhookEvent": "jira:issue_updated",
        "issue": {
            "key": "SCRUM-101",
            "fields": {
                "assignee": {
                    "accountId": "712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832",
                }
            },
        },
        "changelog": {
            "items": [
                {"field": "assignee", "from": "prev-user", "to": "712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832"}
            ]
        },
    }
    assert detect_assigned_to_agent_event(payload, identity) is True


def test_detect_assigned_to_agent_false_when_changelog_assignee_not_changed() -> None:
    identity = _sample_identity()
    payload = {
        "webhookEvent": "jira:issue_updated",
        "issue": {
            "key": "SCRUM-102",
            "fields": {
                "assignee": {
                    "accountId": "712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832",
                }
            },
        },
        "changelog": {
            "items": [
                {"field": "status", "from": "Open", "to": "In Progress"}
            ]
        },
    }
    assert detect_assigned_to_agent_event(payload, identity) is False


def test_detect_assigned_to_agent_false_when_assigned_to_someone_else() -> None:
    identity = _sample_identity()
    payload = {
        "webhookEvent": "jira:issue_updated",
        "issue": {
            "key": "SCRUM-103",
            "fields": {
                "assignee": {"accountId": "other-user"}
            },
        },
        "changelog": {
            "items": [
                {"field": "assignee", "from": "prev-user", "to": "other-user"}
            ]
        },
    }
    assert detect_assigned_to_agent_event(payload, identity) is False


# ---------------------------------------------------------------------------
# Comment Mention Detection & ADF Handling
# ---------------------------------------------------------------------------

def test_detect_comment_mention_plain_text() -> None:
    payload = {
        "webhookEvent": "comment_created",
        "comment": {
            "body": "Hey @stlc-agent please generate tests for this story."
        },
    }
    assert detect_comment_mention_event(payload, mention_handle="@stlc-agent") is True
    assert detect_comment_mention_event(payload, mention_handle="@other-bot") is False


def test_detect_comment_mention_adf_format() -> None:
    payload = {
        "webhookEvent": "comment_created",
        "comment": {
            "body": {
                "type": "doc",
                "version": 1,
                "content": [
                    {
                        "type": "paragraph",
                        "content": [
                            {"type": "text", "text": "Please analyze @stlc-agent now."}
                        ],
                    }
                ],
            }
        },
    }
    assert detect_comment_mention_event(payload, mention_handle="@stlc-agent") is True


def test_detect_comment_mention_by_agent_id() -> None:
    identity = _sample_identity()
    payload = {
        "webhookEvent": "comment_created",
        "comment": {
            "body": "[~accountid:712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832] can you verify?"
        },
    }
    assert detect_comment_mention_event(payload, mention_handle=None, identity=identity) is True


def test_detect_comment_mention_word_boundary() -> None:
    payload_suffix = {
        "webhookEvent": "comment_created",
        "comment": {"body": "Hey @stlc-agent-helper please check this."},
    }
    assert detect_comment_mention_event(payload_suffix, mention_handle="@stlc-agent") is False

    payload_prefix = {
        "webhookEvent": "comment_created",
        "comment": {"body": "Contact user@stlc-agent for details."},
    }
    assert detect_comment_mention_event(payload_prefix, mention_handle="@stlc-agent") is False

    payload_exact = {
        "webhookEvent": "comment_created",
        "comment": {"body": "@stlc-agent: please verify this issue."},
    }
    assert detect_comment_mention_event(payload_exact, mention_handle="@stlc-agent") is True


def test_detect_comment_mention_ignores_issue_updated() -> None:
    payload = {
        "webhookEvent": "jira:issue_updated",
        "comment": {"body": "Hey @stlc-agent please verify this."},
        "issue": {
            "key": "SCRUM-102",
            "fields": {
                "comment": {
                    "comments": [
                        {"body": "Hey @stlc-agent please verify this."}
                    ]
                }
            },
        },
    }
    assert detect_comment_mention_event(payload, mention_handle="@stlc-agent") is False

def test_detect_comment_mention_adf_mention_node() -> None:
    payload = {
        "webhookEvent": "comment_created",
        "comment": {
            "body": {
                "type": "doc",
                "version": 1,
                "content": [
                    {
                        "type": "paragraph",
                        "content": [
                            {
                                "type": "mention",
                                "attrs": {
                                    "id": "712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832",
                                    "text": "@stlc-agent",
                                },
                            },
                            {"type": "text", "text": " please run the suite."},
                        ],
                    }
                ],
            }
        },
    }
    assert detect_comment_mention_event(payload, mention_handle="@stlc-agent") is True


def test_detect_comment_mention_false_when_unmatched() -> None:
    payload = {
        "webhookEvent": "comment_created",
        "comment": {"body": "Just a regular comment with no mention."},
    }
    assert detect_comment_mention_event(payload, mention_handle="@stlc-agent") is False


# ---------------------------------------------------------------------------
# Self-Event Filtering
# ---------------------------------------------------------------------------

def test_is_event_by_agent() -> None:
    identity = _sample_identity()
    payload = {
        "user": {
            "accountId": "712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832",
            "displayName": "STLC Agent",
        }
    }
    assert is_event_by_agent(payload, identity) is True

    payload_other = {"user": {"accountId": "human-user-123"}}
    assert is_event_by_agent(payload_other, identity) is False


def test_classify_jira_event_ignores_agent_self_triggers() -> None:
    config = _sample_config()
    payload = {
        "webhookEvent": "comment_created",
        "user": {
            "accountId": "712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832",
        },
        "comment": {"body": "Self comment mentioning @stlc-agent"},
    }
    result = classify_jira_event(payload, config)
    assert result["matched"] is False
    assert result[ASSIGNMENT_EVENT] is False
    assert result[COMMENT_MENTION_EVENT] is False


# ---------------------------------------------------------------------------
# Summary and Reference Extraction
# ---------------------------------------------------------------------------

def test_build_jira_webhook_summary_and_prompt() -> None:
    config = _sample_config()
    payload = {
        "webhookEvent": "jira:issue_created",
        "issue": {
            "key": "SCRUM-473",
            "self": "https://example.atlassian.net/rest/api/2/issue/SCRUM-473",
            "fields": {
                "project": {"key": "SCRUM", "name": "Scrum Project"},
                "assignee": {
                    "accountId": "712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832",
                },
                "summary": "Implement Policy Search",
            },
        },
    }

    summary, prompt = build_jira_webhook_summary(payload, config)

    assert summary["status"] == "ok"
    assert summary["work_item_id"] == "SCRUM-473"
    assert summary["project_name"] == "Scrum Project"
    assert summary["agent_dispatched"] is True
    assert summary["captured"][ASSIGNMENT_EVENT] is True
    assert summary["captured"][COMMENT_MENTION_EVENT] is False

    ref = summary.get("work_item_reference")
    assert ref is not None
    assert ref["provider"] == "jira"
    assert ref["external_id"] == "SCRUM-473"
    assert ref["connection_id"] == "jira-work"

    assert prompt is not None
    assert "SCRUM-473" in prompt
    assert "<event-trigger>: work item assignment" in prompt
    assert "Issue JSON" not in prompt


def test_work_item_reference_from_summary_conversion() -> None:
    summary = {
        "work_item_reference": {
            "provider": "jira",
            "connection_id": "jira-work",
            "kind": "work_item",
            "external_id": "SCRUM-473",
            "namespace": "SCRUM",
            "url": "https://jira/rest/api/2/issue/SCRUM-473",
        }
    }
    ref = work_item_reference_from_summary(summary)
    assert isinstance(ref, ExternalReference)
    assert ref.provider == "jira"
    assert ref.external_id == "SCRUM-473"
    assert ref.connection_id == "jira-work"

    # Connection override
    ref_custom = work_item_reference_from_summary(summary, connection_id="custom-work")
    assert ref_custom.connection_id == "custom-work"


def test_work_item_reference_from_summary_fallback() -> None:
    summary = {
        "work_item_id": "SCRUM-999",
        "project_name": "SCRUM",
    }
    ref = work_item_reference_from_summary(summary)
    assert isinstance(ref, ExternalReference)
    assert ref.external_id == "SCRUM-999"
    assert ref.connection_id == "jira-work"


# ---------------------------------------------------------------------------
# Environment and Configuration Parsing
# ---------------------------------------------------------------------------

def test_agent_identity_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_AGENT_IDENTITY_UNIQUE_NAMES", "bot@org.com, bot2@org.com")
    monkeypatch.setenv("JIRA_AGENT_IDENTITY_DISPLAY_NAMES", "Bot One, Bot Two")
    monkeypatch.setenv("JIRA_AGENT_IDENTITY_IDS", "id-1, id-2")

    identity = agent_identity_from_env()
    assert identity.unique_names == frozenset({"bot@org.com", "bot2@org.com"})
    assert identity.display_names == frozenset({"bot one", "bot two"})
    assert identity.ids == frozenset({"id-1", "id-2"})
    assert identity.is_configured() is True


def test_webhook_config_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_WEBHOOK_MAX_PAYLOAD_BYTES", "not-a-number")
    with pytest.raises(ValueError, match="must be an integer"):
        WebhookConfig.from_env()

    monkeypatch.setenv("JIRA_WEBHOOK_MAX_PAYLOAD_BYTES", "-5")
    with pytest.raises(ValueError, match="must be > 0"):
        WebhookConfig.from_env()


# ---------------------------------------------------------------------------
# FastAPI Ingress Endpoint Tests (/webhooks/jira)
# ---------------------------------------------------------------------------

app = api.create_app(IntegrationSettings(event_provider="jira"))


def request(method: str, path: str, **kwargs) -> httpx.Response:
    async def send() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(send())


async def run_inline(function, *args, **kwargs):
    return function(*args, **kwargs)


def test_jira_webhook_health_endpoint() -> None:
    response = request("GET", "/webhooks/jira")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["path"] == "/webhooks/jira"
    assert ASSIGNMENT_EVENT in data["captures"]
    assert COMMENT_MENTION_EVENT in data["captures"]


def test_jira_webhook_ingress_unauthorized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_WEBHOOK_SHARED_SECRET", "super-secret-123")

    # Missing header
    res1 = request("POST", "/webhooks/jira", json={"webhookEvent": "jira:issue_created"})
    assert res1.status_code == 401
    assert res1.json()["detail"]["status"] == "unauthorized"

    # Wrong secret
    res2 = request(
        "POST",
        "/webhooks/jira",
        headers={SECRET_HEADER: "wrong-secret"},
        json={"webhookEvent": "jira:issue_created"},
    )
    assert res2.status_code == 401


def test_jira_webhook_ingress_hmac_sha256_signature(monkeypatch: pytest.MonkeyPatch) -> None:

    monkeypatch.setenv("JIRA_WEBHOOK_SHARED_SECRET", "super-secret-123")
    payload = json.dumps({"webhookEvent": "jira:issue_created"}).encode("utf-8")
    signature = "sha256=" + hmac.new(b"super-secret-123", payload, hashlib.sha256).hexdigest()
    response = request(
        "POST",
        "/webhooks/jira",
        headers={"X-Hub-Signature": signature},
        content=payload,
    )
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_jira_webhook_ingress_secret_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JIRA_WEBHOOK_SHARED_SECRET", raising=False)
    response = request("POST", "/webhooks/jira", json={"webhookEvent": "jira:issue_created"})
    assert response.status_code == 503
    assert response.json()["detail"]["status"] == "webhook_secret_missing"


def test_jira_webhook_ingress_rejects_raw_secret_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_WEBHOOK_SHARED_SECRET", "super-secret-123")
    response = request(
        "POST",
        "/webhooks/jira",
        headers={"X-Hub-Signature": "super-secret-123"},
        json={"webhookEvent": "jira:issue_created"},
    )
    assert response.status_code == 401
    assert response.json()["detail"]["status"] == "unauthorized"


def test_jira_webhook_ingress_empty_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JIRA_WEBHOOK_SHARED_SECRET", "super-secret-123")
    response = request("POST", "/webhooks/jira", content=b"")
    assert response.status_code == 400
    assert response.json()["detail"]["status"] == "empty_body"


def test_jira_webhook_ingress_invalid_json(monkeypatch: pytest.MonkeyPatch) -> None:

    monkeypatch.setenv("JIRA_WEBHOOK_SHARED_SECRET", "super-secret-123")
    raw = b"invalid-json{"
    sig = "sha256=" + hmac.new(b"super-secret-123", raw, hashlib.sha256).hexdigest()
    response = request(
        "POST",
        "/webhooks/jira",
        content=raw,
        headers={"Content-Type": "application/json", "X-Hub-Signature": sig},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["status"] == "invalid_json"


def test_jira_webhook_ingress_successful_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:

    monkeypatch.setattr(jira_webhook, "run_in_threadpool", run_inline)
    monkeypatch.setenv("JIRA_WEBHOOK_SHARED_SECRET", "test-secret")
    monkeypatch.setenv("JIRA_AGENT_IDENTITY_IDS", "712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832")
    monkeypatch.setenv("STLC_WORK_TRACKING_PROVIDER", "jira")
    monkeypatch.setenv("STLC_EVENT_PROVIDER", "jira")

    payload = {
        "webhookEvent": "jira:issue_created",
        "timestamp": 1727200000000,
        "issue": {
            "key": "SCRUM-473",
            "self": "https://example.atlassian.net/rest/api/2/issue/SCRUM-473",
            "fields": {
                "project": {"key": "SCRUM", "name": "ET AI STLC"},
                "assignee": {
                    "accountId": "712020:3dbc045a-a0e9-43d2-a4e0-eb9da7086832",
                },
                "summary": "Verify Jira Ingress",
            },
        },
    }

    payload_bytes = json.dumps(payload).encode("utf-8")
    signature = "sha256=" + hmac.new(b"test-secret", payload_bytes, hashlib.sha256).hexdigest()

    with patch("src.webhooks.jira_webhook.schedule_agent_prompt", return_value="job-ref-12345") as mock_schedule:
        response = request(
            "POST",
            "/webhooks/jira",
            headers={"X-Hub-Signature": signature, "Content-Type": "application/json"},
            content=payload_bytes,
        )
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"
        assert data["run_ref"] == "job-ref-12345"
        assert data["work_item_id"] == "SCRUM-473"
        assert data["agent_dispatched"] is True
        assert "_request_data" not in data
        mock_schedule.assert_called_once()
        assert mock_schedule.call_args.kwargs["request_data"]["work_item_id"] == "SCRUM-473"


@pytest.mark.parametrize("has_timestamp", [True, False])
@pytest.mark.parametrize("event_kind", ["assignment", "comment"])
def test_jira_ingress_preserves_distinct_events_and_deduplicates_retries(
    monkeypatch, tmp_path, has_timestamp, event_kind
):
    from src import runtime
    from src.agents.streaming import run_with_responsive_loop
    from src.integrations.providers.jira import JiraEventAdapter
    from src.webhooks import agent_runner

    config = _sample_config()
    monkeypatch.setattr(jira_webhook, "get_webhook_config", lambda: config)
    monkeypatch.setenv("STLC_RUNTIME_PROVIDER", "local")
    monkeypatch.setenv("STLC_RUNTIME_JOB_STORE", "memory")
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    calls = []
    monkeypatch.setattr(agent_runner, "run_agent_prompt", lambda *a, **kw: calls.append(a))
    payload = {
        "id": "same-issue-id",
        "webhookEvent": "jira:issue_updated" if event_kind == "assignment" else "comment_created",
        "issue": {
            "key": "SCRUM-473",
            "fields": {
                "project": {"key": "SCRUM"},
                "assignee": {"accountId": next(iter(config.agent_identity.ids))},
            },
        },
    }
    if has_timestamp:
        payload["timestamp"] = 1727200000000

    def event(number):
        result = dict(payload)
        if event_kind == "assignment":
            result["changelog"] = {"id": str(number), "items": [{"field": "assignee"}]}
        else:
            # Two different comments can have exactly the same mention/body.
            result["comment"] = {"id": str(number), "body": "@stlc-agent please test"}
        return result

    def post(value, **encoding):
        raw = json.dumps(value, **encoding).encode()
        signature = "sha256=" + hmac.new(config.shared_secret.encode(), raw, hashlib.sha256).hexdigest()
        async def send():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                return await client.post(
                    "/webhooks/jira", content=raw, headers={"X-Hub-Signature": signature}
                )

        response = run_with_responsive_loop(send())
        assert response.status_code == 200
        return response.json()["run_ref"]

    runtime.close_runtime()
    try:
        first_payload = event(1)
        normalized = JiraEventAdapter(config=config).normalize(first_payload)
        assert normalized.delivery_id == jira_webhook.jira_delivery_id(first_payload)
        first = post(first_payload)
        retry = post(dict(reversed(list(first_payload.items()))), indent=2)
        second = post(event(2))
        assert first == retry
        assert first["run_id"] != second["run_id"]
        assert first["session_id"] == second["session_id"]
        for ref in (first, second):
            runtime.get_dispatcher().application.attach(ref).result(timeout=5)
        assert len(calls) == 2
    finally:
        runtime.close_runtime()
