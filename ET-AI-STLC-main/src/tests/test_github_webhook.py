from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from src import api
from src.integrations.config import IntegrationSettings
from src.integrations.models import EventTrigger
from src.webhooks import github_webhook as webhook
from src.webhooks.agent_runner import _validate_work_item_reference


async def run_inline(function, *args, **kwargs):
    return function(*args, **kwargs)


def request(application, method, path, **kwargs):
    async def send():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application),
            base_url="http://test",
        ) as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(send())


def config() -> webhook.WebhookConfig:
    return webhook.WebhookConfig(
        shared_secret="test-secret",
        mention_handle="@qa-bot",
        agent_logins=frozenset({"qa-bot"}),
        settings=IntegrationSettings(
            work_tracking_provider="github",
            source_control_provider="github",
            test_management_provider="azure_devops",
            event_provider="github",
            work_tracking_connection="github-work",
            source_control_connection="github-source",
            test_management_connection="azure-test",
            event_connection="github-events",
        ),
    )


def assignment_payload() -> dict:
    return {
        "_github_event": "issues",
        "_github_delivery": "delivery-1",
        "action": "assigned",
        "assignee": {"login": "qa-bot"},
        "issue": {
            "number": 42,
            "title": "Test checkout",
            "html_url": "https://github.com/acme/tests/issues/42",
        },
        "repository": {"full_name": "acme/tests"},
        "installation": {"id": 123},
    }


def signature(raw: bytes) -> str:
    digest = hmac.new(b"test-secret", raw, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def test_verify_webhook_signature() -> None:
    raw = b'{"ok":true}'
    assert webhook.verify_webhook_signature(
        payload=raw,
        signature_header=signature(raw),
        secret="test-secret",
    )
    assert not webhook.verify_webhook_signature(
        payload=raw,
        signature_header="sha256=bad",
        secret="test-secret",
    )
    assert not webhook.verify_webhook_signature(
        payload=raw,
        signature_header=signature(raw),
        secret="",
    )


def test_assignment_matches_only_configured_agent() -> None:
    payload = assignment_payload()
    assert webhook.detect_assigned_to_agent_event(payload, frozenset({"qa-bot"}))
    assert not webhook.detect_assigned_to_agent_event(payload, frozenset({"other"}))
    payload["action"] = "opened"
    assert not webhook.detect_assigned_to_agent_event(payload, frozenset({"qa-bot"}))


def test_comment_mention_uses_handle_boundaries_and_ignores_pull_requests() -> None:
    payload = {
        "_github_event": "issue_comment",
        "action": "created",
        "issue": {"number": 42},
        "comment": {"body": "Please check this @qa-bot"},
    }
    assert webhook.detect_comment_mention_event(payload, "@qa-bot")
    payload["comment"]["body"] = "Please check with @qa-bot-helper"
    assert not webhook.detect_comment_mention_event(payload, "@qa-bot")
    payload["comment"]["body"] = "@qa-bot check"
    payload["issue"]["pull_request"] = {"url": "pull"}
    assert not webhook.detect_comment_mention_event(payload, "@qa-bot")


def test_classification_ignores_events_sent_by_agent() -> None:
    payload = assignment_payload()
    payload["sender"] = {"login": "QA-Bot"}
    assert webhook.classify_event(payload, config())["matched"] is False


def test_normalize_event_preserves_github_issue_identity() -> None:
    event = webhook.normalize_event(assignment_payload(), config())
    assert event.provider == "github"
    assert event.connection_id == "github-events"
    assert event.subject is not None
    assert event.subject.provider == "github"
    assert event.subject.connection_id == "github-work"
    assert event.subject.kind == "work_item"
    assert event.subject.external_id == "42"
    assert event.subject.namespace == "acme/tests"
    assert event.delivery_id == "delivery-1"
    assert event.triggers == frozenset({EventTrigger.WORK_ITEM_ASSIGNED})
    assert event.raw_metadata["installation_id"] == 123
    _validate_work_item_reference(
        SimpleNamespace(provider="github", connection_id="github-work"),
        event.subject,
    )


def test_webhook_summary_builds_prompt_only_for_matched_event() -> None:
    summary, prompt = webhook.build_webhook_summary(assignment_payload(), config())
    assert summary["matched"] is True
    assert summary["work_item_reference"]["namespace"] == "acme/tests"
    assert prompt and "work item assignment" in prompt

    payload = assignment_payload()
    payload["assignee"] = {"login": "someone-else"}
    summary, prompt = webhook.build_webhook_summary(payload, config())
    assert summary["matched"] is False
    assert prompt is None


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(webhook, "get_webhook_config", config)
    monkeypatch.setattr(webhook, "run_in_threadpool", run_inline)
    return api.create_app(config().settings)


@pytest.mark.parametrize("failure", [False, True])
def test_fastapi_github_route_acknowledges_only_accepted_runs(
    monkeypatch: pytest.MonkeyPatch, failure: bool, app
) -> None:
    submit = Mock(
        side_effect=RuntimeError("unavailable") if failure else None,
        return_value={"run_id": "accepted-run"},
    )
    monkeypatch.setattr(webhook, "schedule_agent_prompt", submit)
    value = assignment_payload()
    value.pop("_github_event")
    value.pop("_github_delivery")
    raw = json.dumps(value).encode()
    response = request(
        app,
        "POST",
        webhook.DEFAULT_PATH,
        content=raw,
        headers={
            "Content-Type": "application/json",
            webhook.SIGNATURE_HEADER: signature(raw),
            webhook.EVENT_HEADER: "issues",
            webhook.DELIVERY_HEADER: "delivery-1",
        },
    )
    assert response.status_code == (503 if failure else 200)
    assert submit.call_args.kwargs["delivery_id"] == "delivery-1"
    assert submit.call_args.kwargs["request_data"]["delivery_id"] == "delivery-1"
    if not failure:
        assert "_request_data" not in response.json()


def test_fastapi_github_route_rejects_invalid_signature(app) -> None:
    raw = json.dumps(assignment_payload()).encode()
    response = request(
        app,
        "POST",
        webhook.DEFAULT_PATH,
        content=raw,
        headers={
            webhook.SIGNATURE_HEADER: "sha256=" + "0" * 64,
            webhook.EVENT_HEADER: "issues",
        },
    )
    assert response.status_code == 401


def test_webhook_config_from_env_requires_github_event_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("STLC_EVENT_CONNECTION", raising=False)
    monkeypatch.setenv("STLC_EVENT_PROVIDER", "github")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "secret")
    monkeypatch.setenv("GITHUB_AGENT_LOGIN", "qa-bot")
    monkeypatch.setenv("GITHUB_WEBHOOK_MENTION_HANDLE", "qa-bot")
    selected = webhook.WebhookConfig.from_env()
    assert selected.connection_id == "github-events"
    assert selected.shared_secret == "secret"
    assert selected.agent_logins == frozenset({"qa-bot"})
    assert selected.mention_handle == "@qa-bot"