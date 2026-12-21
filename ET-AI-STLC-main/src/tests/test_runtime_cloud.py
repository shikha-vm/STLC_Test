"""Real Andromeda AWS/Foundry adapters with injected offline transports."""
import io
import json
from dataclasses import asdict
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from andromeda.runtime import (
    AgentCoreRuntimeConfig,
    AzureHostedAgentsConfig,
    ManagedRuntime,
)
from andromeda.runtime.wire import PROTOCOL_VERSION, dumps, loads
from src import runtime
from src.integrations.models import ExternalReference


def test_cloud_rollout_changes_new_sessions_and_can_reattach_previous_runs(monkeypatch):
    from andromeda.runtime import RuntimeJobConfig
    from dataclasses import replace

    requests = []
    def open_request(request, *, timeout):
        payload = loads(request.data)
        session = parse_qs(urlparse(request.full_url).query)["agent_session_id"][0]
        requests.append((payload["operation"], session))
        run = dict(run_id=payload["run_id"], provider="azure", application=runtime.APPLICATION_NAME,
                   session_id=session, status="accepted" if payload["operation"] == "submit" else "succeeded",
                   accepted_at=1.0, started_at=None, completed_at=None, error_type=None, error_message=None)
        response = {"protocol_version": PROTOCOL_VERSION, "ok": True, "run": run}
        if payload["operation"] == "submit":
            response["ref"] = {"run_id": payload["run_id"], "provider": "azure", "application": runtime.APPLICATION_NAME,
                               "session_id": session, "accepted_at": 1.0, "protocol_version": PROTOCOL_VERSION,
                               "capabilities": ["background_submission", "job_status", "job_results"]}
        return io.BytesIO(dumps(response))

    def build(_):
        return ManagedRuntime("azure", options=AzureHostedAgentsConfig(
            project_endpoint="https://offline.services.ai.azure.com/api/projects/test", agent_name="stlc-worker",
            enable_resilient_background=True, http_open=open_request,
            credential=SimpleNamespace(get_token=lambda _: SimpleNamespace(token="offline-test")),
        ), jobs=RuntimeJobConfig(store="session"))

    monkeypatch.setattr(runtime, "runtime_provider", lambda: "azure")
    monkeypatch.setattr(runtime, "build_runtime", build)
    monkeypatch.delenv("STLC_RUNTIME_SESSION_GENERATION", raising=False)
    item = ExternalReference("azure_devops", "azure-devops-work", "work_item", "13773", "Project")
    canonical = runtime.work_item_session_id(item)
    previous = runtime.Dispatcher()
    try:
        old_ref = previous.submit({"prompt": "ping"}, canonical, "old-event")
        assert old_ref["session_id"] == canonical
    finally:
        previous.close()
    monkeypatch.setenv("STLC_RUNTIME_SESSION_GENERATION", "azure-observability-v3")
    current = runtime.Dispatcher()
    try:
        new_ref = current.submit({"prompt": "ping"}, canonical, "new-event")
        assert new_ref["session_id"] != old_ref["session_id"]
        assert current.submit({"prompt": "ping"}, canonical, "new-event") == new_ref
        assert runtime.work_item_session_id(item) == canonical
        assert current.application.attach(old_ref).refresh().status.value == "succeeded"
        assert ("status", old_ref["session_id"]) in requests
        followup = current.submit({"prompt": "follow up"}, canonical, "next-event")
        assert followup["session_id"] == new_ref["session_id"]
        other = current.submit({"prompt": "independent"}, runtime.work_item_session_id(replace(item, external_id="13774")), "other-event")
        assert other["session_id"] != new_ref["session_id"]
    finally:
        current.close()


@pytest.mark.parametrize("provider", ["aws", "azure"])
def test_cloud_submit_status_result_and_session_routing(provider):
    item = ExternalReference(
        "azure_devops", "azure-devops-work", "work_item", "42", "Project"
    )
    session_id = runtime.work_item_session_id(item)
    requests = []

    def response(payload, session):
        assert session == session_id
        requests.append(payload)
        operation = payload["operation"]
        run = {
            "run_id": payload["run_id"],
            "provider": provider,
            "status": "accepted" if operation == "submit" else "succeeded",
            "session_id": session,
            "application": runtime.APPLICATION_NAME,
            "accepted_at": 1.0,
            "started_at": None,
            "completed_at": None,
            "error_type": None,
            "error_message": None,
        }
        result = {"protocol_version": PROTOCOL_VERSION, "ok": True, "run": run}
        if operation == "submit":
            result["ref"] = {
                "run_id": payload["run_id"],
                "provider": provider,
                "application": runtime.APPLICATION_NAME,
                "session_id": session,
                "accepted_at": 1.0,
                "protocol_version": PROTOCOL_VERSION,
                "capabilities": ["background_submission", "job_status", "job_results"],
            }
        elif operation == "result":
            result.update(ready=True, result={"status": "completed"})
        return result

    if provider == "aws":

        def invoke(**request):
            return {
                "statusCode": 200,
                "response": io.BytesIO(
                    dumps(
                        response(loads(request["payload"]), request["runtimeSessionId"])
                    )
                ),
            }

        options = AgentCoreRuntimeConfig(
            runtime_arn="arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/test",
            runtime_client=SimpleNamespace(invoke_agent_runtime=invoke),
        )
    else:

        def open_request(request, *, timeout):
            assert request.get_header("Authorization") == "Bearer offline-test"
            session = parse_qs(urlparse(request.full_url).query)["agent_session_id"][0]
            return io.BytesIO(dumps(response(loads(request.data), session)))

        options = AzureHostedAgentsConfig(
            project_endpoint="https://offline.services.ai.azure.com/api/projects/test",
            agent_name="stlc-worker",
            enable_resilient_background=True,
            credential=SimpleNamespace(
                get_token=lambda _: SimpleNamespace(token="offline-test")
            ),
            http_open=open_request,
        )
    rt = ManagedRuntime(provider, options=options)
    try:
        app = runtime.bind_application(rt, provider)
        job = {
            "prompt": "review",
            "work_item": asdict(item),
            "event_type": "workitem.updated",
            "capture": {},
        }
        handle = app.submit(job, session_id=session_id, idempotency_key="delivery-1")
        ref = json.loads(json.dumps(handle.ref.as_dict()))
        attached = app.attach(ref)
        assert attached.refresh().status.value == "succeeded"
        assert attached.result(wait=False) == {"status": "completed"}
        assert [p["operation"] for p in requests] == ["submit", "status", "result"]
        assert requests[0]["input"] == job
        assert requests[0]["idempotency_key"] == "delivery-1"
        assert ref["session_id"] == session_id
    finally:
        rt.close()
