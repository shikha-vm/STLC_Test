"""Webhook acceptance must reflect managed runtime acceptance."""

from __future__ import annotations

import asyncio
from unittest.mock import Mock

import httpx
import pytest

from src import api
from src.integrations.config import IntegrationSettings
from src.integrations.contracts import IntegrationAdapterNotImplemented
from src.webhooks import azure_devops_webhook as webhook
from src.webhooks import github_webhook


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


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(webhook, "get_webhook_config", config)
    monkeypatch.setattr(webhook, "run_in_threadpool", run_inline)
    return api.create_app(IntegrationSettings(event_provider="azure_devops"))


def config():
    return webhook.WebhookConfig(
        shared_secret="test-secret",
        mention_handle=None,
        agent_identity=webhook.AgentIdentity(
            unique_names=frozenset({"bot@example.com"})
        ),
        max_payload_bytes=1048576,
    )


def payload():
    return {
        "id": "delivery-1",
        "eventType": "workitem.updated",
        "resource": {
            "workItemId": 13825,
            "fields": {
                "System.AssignedTo": {
                    "oldValue": "other@example.com",
                    "newValue": "bot@example.com",
                }
            },
            "revision": {"fields": {"System.TeamProject": "Test"}},
        },
    }


@pytest.mark.parametrize("failure", [False, True])
def test_fastapi_acknowledges_only_accepted_runs(monkeypatch, failure, app):
    submit = Mock(
        side_effect=RuntimeError("unavailable") if failure else None,
        return_value={"run_id": "accepted-run"},
    )
    monkeypatch.setattr(webhook, "schedule_agent_prompt", submit)
    response = request(
        app,
        "POST",
        webhook.DEFAULT_PATH,
        json=payload(),
        headers={webhook.SECRET_HEADER: "test-secret"},
    )
    assert response.status_code == (503 if failure else 200)
    assert submit.call_args.kwargs["delivery_id"] == "delivery-1"
    assert submit.call_args.kwargs["work_item"].external_id == "13825"
    assert submit.call_args.kwargs["request_data"]["work_item_id"] == "13825"
    assert submit.call_args.kwargs["request_data"]["delivery_id"] == "delivery-1"
    if not failure:
        assert response.json()["run_ref"] == {"run_id": "accepted-run"}
        assert "_request_data" not in response.json()


def test_fastapi_authentication_and_unmatched_events_do_not_submit(monkeypatch, app):
    submit = Mock()
    monkeypatch.setattr(webhook, "schedule_agent_prompt", submit)
    assert request(app, "POST", webhook.DEFAULT_PATH, json=payload()).status_code == 401
    response = request(
        app,
        "POST",
        webhook.DEFAULT_PATH,
        json={"eventType": "unrelated"},
        headers={webhook.SECRET_HEADER: "test-secret"},
    )
    assert response.status_code == 200
    assert "run_ref" not in response.json()
    submit.assert_not_called()


def test_fastapi_lifespan_closes_runtime(monkeypatch):
    monkeypatch.setattr(webhook, "get_webhook_config", config)
    monkeypatch.setenv("STLC_ALLOWED_TRIGGER_ACTORS", "azure_devops:bot@example.com")
    start, close = Mock(), Mock()
    monkeypatch.setattr(api, "get_dispatcher", start)
    monkeypatch.setattr(api, "close_runtime", close)
    monkeypatch.setattr(api, "run_in_threadpool", run_inline)
    application = api.create_app(IntegrationSettings(event_provider="azure_devops"))

    async def exercise_lifespan():
        async with (
            application.router.lifespan_context(application),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application),
                base_url="http://test",
            ) as client,
        ):
            assert (await client.get("/health")).status_code == 200

    asyncio.run(exercise_lifespan())
    start.assert_called_once()
    close.assert_called_once()


def test_shared_app_translates_provider_authorization_denial(monkeypatch):
    from fastapi import APIRouter
    from src.security import EventAuthorizationError

    router = APIRouter()

    @router.post("/webhooks/provider")
    async def ingress():
        raise EventAuthorizationError("private policy details")

    monkeypatch.setitem(api.EVENT_ROUTERS, "fixture-provider", router)
    application = api.create_app(IntegrationSettings(event_provider="fixture-provider"))
    response = request(application, "POST", "/webhooks/provider", json={})
    assert response.status_code == 403
    assert response.json() == {"detail": {"status": "trigger_not_authorized"}}


@pytest.mark.parametrize(
    ("provider", "present", "absent"),
    [
        ("azure_devops", webhook.DEFAULT_PATH, github_webhook.DEFAULT_PATH),
        ("github", github_webhook.DEFAULT_PATH, webhook.DEFAULT_PATH),
    ],
)
def test_create_app_mounts_only_selected_provider(provider, present, absent):
    application = api.create_app(IntegrationSettings(event_provider=provider))
    assert request(application, "GET", present).status_code == 200
    assert request(application, "GET", absent).status_code == 404


def test_create_app_rejects_unimplemented_event_provider():
    with pytest.raises(IntegrationAdapterNotImplemented, match="rally"):
        api.create_app(IntegrationSettings(event_provider="rally"))


def test_webhook_port_is_shared_and_configurable(monkeypatch):
    monkeypatch.setenv("STLC_WEBHOOK_PORT", "9090")
    assert api.webhook_port() == 9090


@pytest.mark.parametrize("value", ["invalid", "0", "65536"])
def test_webhook_port_rejects_invalid_values(monkeypatch, value):
    monkeypatch.setenv("STLC_WEBHOOK_PORT", value)
    with pytest.raises(ValueError, match="STLC_WEBHOOK_PORT"):
        api.webhook_port()
