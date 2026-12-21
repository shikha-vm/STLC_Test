"""Queue delivery must preserve webhook authorization and runtime acceptance."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from src.security import SecurityPolicyError
from src.webhooks import service_bus


@pytest.fixture
def settings():
    return service_bus.ServiceBusSettings("stlc-test.servicebus.windows.net", "events", 1024)


@pytest.fixture
def message():
    pytest.importorskip("azure.servicebus")
    from azure.servicebus.amqp import AmqpMessageBodyType

    return SimpleNamespace(body_type=AmqpMessageBodyType.DATA, body=[b'{"id":"delivery-1"}'], sequence_number=1)


def session():
    return SimpleNamespace(get_state=AsyncMock(return_value=None), set_state=AsyncMock())


def test_optional_queue_configuration(monkeypatch):
    monkeypatch.delenv("STLC_SERVICE_BUS_NAMESPACE", raising=False)
    monkeypatch.delenv("STLC_SERVICE_BUS_QUEUE", raising=False)
    assert service_bus.ServiceBusSettings.from_env() is None
    monkeypatch.setenv("STLC_SERVICE_BUS_NAMESPACE", "sb://invalid.example/")
    monkeypatch.setenv("STLC_SERVICE_BUS_QUEUE", "events")
    with pytest.raises(SecurityPolicyError):
        service_bus.ServiceBusSettings.from_env()
    monkeypatch.setenv("STLC_SERVICE_BUS_NAMESPACE", "stlc-test.servicebus.windows.net")
    monkeypatch.setenv("STLC_WEBHOOK_MAX_PAYLOAD_BYTES", "64")
    monkeypatch.setenv("ADO_WEBHOOK_MAX_PAYLOAD_BYTES", "128")
    assert service_bus.ServiceBusSettings.from_env().max_body_bytes == 64


@pytest.mark.parametrize(
    ("status", "settlement", "delay"),
    [(200, "complete_message", 0), (403, "dead_letter_message", 0),
     (400, "dead_letter_message", 0), (413, "dead_letter_message", 0),
     (429, "abandon_message", 60), (503, "abandon_message", 60),
     (401, "abandon_message", 60)],
)
def test_delivery_settlement(settings, message, status, settlement, delay):
    receiver = SimpleNamespace(
        complete_message=AsyncMock(), dead_letter_message=AsyncMock(), abandon_message=AsyncMock(),
        session=session(),
    )
    client = SimpleNamespace(post=AsyncMock(return_value=httpx.Response(status, json={}, headers={"Retry-After": "999"})))
    assert asyncio.run(service_bus.deliver_message(message, receiver, client, "test-secret", settings)) == delay
    getattr(receiver, settlement).assert_awaited_once()
    assert client.post.call_args.kwargs["content"] == b'{"id":"delivery-1"}'
    assert client.post.call_args.kwargs["headers"]["X-ADO-Webhook-Secret"] == "test-secret"
    for name in ("complete_message", "dead_letter_message", "abandon_message"):
        if name != settlement:
            getattr(receiver, name).assert_not_awaited()


def test_oversized_message_is_preserved_in_dead_letter_queue(settings, message):
    message.body = [b"a" * 1024, b"b"]
    receiver = SimpleNamespace(dead_letter_message=AsyncMock(), session=session())
    client = SimpleNamespace(post=AsyncMock())
    asyncio.run(service_bus.deliver_message(message, receiver, client, "test-secret", settings))
    receiver.dead_letter_message.assert_awaited_once_with(message, reason="InvalidWebhookBody")
    client.post.assert_not_awaited()


def test_submission_exception_does_not_complete_message(settings, message):
    receiver = SimpleNamespace(complete_message=AsyncMock(), session=session())
    client = SimpleNamespace(post=AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(service_bus.deliver_message(message, receiver, client, "test-secret", settings))
    receiver.complete_message.assert_not_awaited()


def test_actual_webhook_denial_is_dead_lettered(monkeypatch, settings, message):
    from src import api
    from src.integrations.config import IntegrationSettings
    from src.security import EventAuthorizationError
    from src.webhooks import azure_devops_webhook as webhook

    monkeypatch.setattr(webhook, "get_webhook_config", lambda: webhook.WebhookConfig(shared_secret="test-secret"))
    monkeypatch.setattr(webhook, "build_webhook_summary", Mock(side_effect=EventAuthorizationError("denied")))
    application = api.create_app(IntegrationSettings(event_provider="azure_devops"))
    receiver = SimpleNamespace(dead_letter_message=AsyncMock(), session=session())

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
            await service_bus.deliver_message(message, receiver, client, "test-secret", settings)

    asyncio.run(exercise())
    receiver.dead_letter_message.assert_awaited_once_with(message, reason="WebhookRejected")


def test_eligible_events_use_stable_distinct_work_item_sessions(monkeypatch, settings, message):
    import json
    from src.integrations.models import ExternalReference
    from src.webhooks import azure_devops_webhook as webhook

    item = ExternalReference("azure_devops", "ado-work", "work_item", "1", "Project")
    selected = [item]
    monkeypatch.setattr(webhook, "get_webhook_config", lambda: None)
    monkeypatch.setattr(webhook, "build_webhook_summary", lambda *args: ({}, "eligible"))
    monkeypatch.setattr(webhook, "work_item_reference_from_summary", lambda _: selected[0])
    sender = SimpleNamespace(send_messages=AsyncMock())
    receiver = SimpleNamespace(complete_message=AsyncMock())

    async def route():
        await service_bus.route_message(message, receiver, sender, settings)
        first = sender.send_messages.call_args.args[0]
        selected[0] = ExternalReference("azure_devops", "ado-work", "work_item", "1", "project-guid-alias")
        message.body = [b'{"id":"delivery-2"}']
        await service_bus.route_message(message, receiver, sender, settings)
        second = sender.send_messages.call_args.args[0]
        selected[0] = ExternalReference("azure_devops", "ado-work", "work_item", "2", "Project")
        await service_bus.route_message(message, receiver, sender, settings)
        third = sender.send_messages.call_args.args[0]
        assert first.session_id == second.session_id
        assert first.session_id != third.session_id
        assert len({first.message_id, second.message_id, third.message_id}) == 3
        assert json.loads(b"".join(first.body))["id"] == "delivery-1"

    asyncio.run(route())


def test_session_acknowledges_only_after_job_finishes_and_other_items_progress(monkeypatch, settings, message):
    import json

    async def exercise():
        started, independent, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        order = []

        async def wait(reference):
            name = reference["run_id"]
            order.append("start-" + name)
            if name == "a1":
                started.set()
                await release.wait()
            elif name == "b1":
                independent.set()
            order.append("done-" + name)

        monkeypatch.setattr(service_bus, "wait_for_run", wait)
        a = SimpleNamespace(session=session(), complete_message=AsyncMock())
        b = SimpleNamespace(session=session(), complete_message=AsyncMock())
        client = SimpleNamespace(post=AsyncMock(side_effect=lambda *args, **kwargs: httpx.Response(
            200, json={"run_ref": {"run_id": json.loads(kwargs["content"])["id"]}},
        )))

        def event(name, seq):
            return SimpleNamespace(body_type=message.body_type, body=[json.dumps({"id": name}).encode()], sequence_number=seq)

        async def item_a():
            await service_bus.deliver_message(event("a1", 1), a, client, "test-secret", settings)
            await service_bus.deliver_message(event("a2", 2), a, client, "test-secret", settings)

        first = asyncio.create_task(item_a())
        await asyncio.wait_for(started.wait(), 1)
        other = asyncio.create_task(service_bus.deliver_message(event("b1", 3), b, client, "test-secret", settings))
        await asyncio.wait_for(independent.wait(), 1)
        assert "start-a2" not in order
        a.complete_message.assert_not_awaited()
        release.set()
        await asyncio.gather(first, other)
        assert order.index("done-a1") < order.index("start-a2")
        assert order.index("done-b1") < order.index("done-a1")
        assert a.complete_message.await_count == 2
        assert a.session.set_state.await_count == 4

    asyncio.run(exercise())


def test_restarted_receiver_reattaches_existing_job_before_next_event(monkeypatch, settings, message):
    import json

    wait = AsyncMock()
    monkeypatch.setattr(service_bus, "wait_for_run", wait)
    state = session()
    state.get_state.return_value = json.dumps({"sequence_number": 1, "run_ref": {"run_id": "existing"}}).encode()
    receiver = SimpleNamespace(session=state, complete_message=AsyncMock())
    client = SimpleNamespace(post=AsyncMock())
    asyncio.run(service_bus.deliver_message(message, receiver, client, "test-secret", settings))
    wait.assert_awaited_once_with({"run_id": "existing"})
    client.post.assert_not_awaited()
    receiver.complete_message.assert_awaited_once_with(message)
    state.set_state.assert_awaited_once_with(None)


def test_runtime_status_failure_count_resets_after_success(monkeypatch):
    from src import runtime

    def snapshot(terminal):
        return SimpleNamespace(status=SimpleNamespace(terminal=terminal, value="succeeded" if terminal else "running"))

    handle = SimpleNamespace(refresh=Mock(side_effect=[
        RuntimeError(), RuntimeError(), RuntimeError(), snapshot(False),
        RuntimeError(), RuntimeError(), RuntimeError(), RuntimeError(), snapshot(True),
    ]))
    monkeypatch.setattr(runtime, "get_dispatcher", lambda: SimpleNamespace(application=SimpleNamespace(attach=Mock(return_value=handle))))
    monkeypatch.setattr(service_bus.asyncio, "sleep", AsyncMock())
    health = []
    asyncio.run(service_bus.wait_for_run({"run_id": "existing"}, on_status=health.append))
    assert handle.refresh.call_count == 9
    assert health == [False, False, False, True, False, False, False, False, True]


def test_status_outage_reconnects_and_reattaches_without_repeating_submission(monkeypatch, settings, message):
    import json
    from dataclasses import replace
    from azure.servicebus import aio as bus_sdk
    from azure.identity import aio as identity_sdk
    from src import runtime

    async def exercise():
        finished, idle = asyncio.Event(), asyncio.Event()
        receiver_instances, closed = [], []
        application = SimpleNamespace(state=SimpleNamespace(service_bus_connected=False))
        reference = {"run_id": "already-accepted"}
        state = session()
        state.get_state.return_value = json.dumps({"sequence_number": message.sequence_number, "run_ref": reference}).encode()
        async def clear(value):
            assert value is None
            finished.set()
        state.set_state.side_effect = clear
        handle = SimpleNamespace(refresh=Mock(side_effect=[RuntimeError()] * 5 + [
            SimpleNamespace(status=SimpleNamespace(terminal=True, value="succeeded")),
        ]))
        attach = Mock(return_value=handle)
        monkeypatch.setattr(runtime, "get_dispatcher", lambda: SimpleNamespace(application=SimpleNamespace(attach=attach)))

        class Context:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass

        class Receiver(Context):
            session = state
            complete_message = AsyncMock()
            def __init__(self, work):
                self.work, self.delivered = work, False
                if work: receiver_instances.append(self)
            async def __aexit__(self, *args):
                if self.work: closed.append((self, application.state.service_bus_connected))
            async def receive_messages(self, **kwargs):
                if not self.work or self.delivered:
                    await idle.wait()
                self.delivered = True
                return [message]

        class Bus(Context):
            def get_queue_receiver(self, queue, **kwargs):
                return Receiver(queue == settings.work_queue)
            def get_queue_sender(self, *args): return Context()

        monkeypatch.setattr(identity_sdk, "ManagedIdentityCredential", lambda **kwargs: Context())
        monkeypatch.setattr(bus_sdk, "ServiceBusClient", lambda *args, **kwargs: Bus())
        monkeypatch.setattr(bus_sdk, "AutoLockRenewer", lambda **kwargs: Context())
        post = AsyncMock()
        monkeypatch.setattr(httpx.AsyncClient, "post", post)
        original_sleep = asyncio.sleep
        async def fast_retry(delay):
            await original_sleep(0 if delay < 15 else delay)
        monkeypatch.setattr(service_bus.asyncio, "sleep", fast_retry)
        task = asyncio.create_task(service_bus.consume_events(
            application, replace(settings, max_concurrent_work_items=1), "test-secret"))
        try:
            await asyncio.wait_for(finished.wait(), timeout=3)
            assert len(receiver_instances) == 2
            assert closed[0] == (receiver_instances[0], False)
            assert application.state.service_bus_connected
            assert [c.args[0] for c in attach.call_args_list] == [reference, reference]
            Receiver.complete_message.assert_awaited_once_with(message)
            state.set_state.assert_awaited_once_with(None)
            post.assert_not_awaited()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(exercise())
