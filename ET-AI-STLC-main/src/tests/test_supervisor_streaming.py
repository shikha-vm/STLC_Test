"""Exercise the installed Supervisor and native Andromeda stream, mocking only the model."""
import asyncio
from types import SimpleNamespace

import pytest
from andromeda import AIMessage
from andromeda.models.fake import GenericFakeChatModel

from src import runtime
from src.agents.factory import create_supervisor
from src.agents.streaming import run_with_responsive_loop
from src.webhooks import agent_runner


class OfflineModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


@pytest.fixture
def offline_factory(monkeypatch, tmp_path):
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("STLC_RUNTIME_PROVIDER", "local")
    monkeypatch.setenv("STLC_RUNTIME_JOB_STORE", "memory")
    monkeypatch.setenv("STLC_WORKSPACE_BACKEND", "local_fs")
    monkeypatch.setenv("BASE_MODEL_NAME", "test-model")
    monkeypatch.setenv("BASE_PROVIDER", "openai")
    monkeypatch.setenv("CODING_MODEL_NAME", "test-model")
    monkeypatch.setenv("CODING_PROVIDER", "openai")
    # Agent construction and native summarization resolve models separately.
    # Keep both paths offline, without relying on a developer's credentials.
    for variable in ("OPENAI_API_KEY", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_AD_TOKEN"):
        monkeypatch.delenv(variable, raising=False)
    for target in ("andromeda.core.agent.get_chat_model", "andromeda.utils.langtils.get_chat_model"):
        monkeypatch.setattr(target, lambda *a, **kw: OfflineModel(
            messages=iter([AIMessage(content="STLC_STREAM_OK")])
        ))
    return tmp_path


def close_supervisor(supervisor):
    supervisor.close()
    for agent in supervisor.agent_map.values():
        if callable(getattr(agent, "close", None)):
            agent.close()
    supervisor._shared_workspace_session.cleanup()


def test_factory_keeps_base_and_coding_model_providers_independent(
    monkeypatch, offline_factory
):
    configs = []
    summarization_configs = []

    def capture_model(model_config, **kwargs):
        configs.append(model_config)
        return OfflineModel(messages=iter([AIMessage(content="OK")]))

    def capture_summarization_model(model_config, **kwargs):
        summarization_configs.append(model_config)
        return capture_model(model_config, **kwargs)

    monkeypatch.setenv("BASE_MODEL_NAME", "azure-base-deployment")
    monkeypatch.setenv("BASE_PROVIDER", "azure-openai")
    monkeypatch.setenv("CODING_MODEL_NAME", "openai-coding-model")
    monkeypatch.setenv("CODING_PROVIDER", "openai")
    monkeypatch.setattr("andromeda.core.agent.get_chat_model", capture_model)
    monkeypatch.setattr("andromeda.utils.langtils.get_chat_model", capture_summarization_model)
    supervisor = create_supervisor(offline_factory)
    try:
        assert supervisor.config.model.name == "openai-coding-model"
        assert supervisor.config.model.provider == "openai"
        assert {config.name for config in configs} == {
            "azure-base-deployment", "openai-coding-model"
        }
        assert {config.name for config in summarization_configs} == {
            "azure-base-deployment", "openai-coding-model"
        }
        for config in configs:
            assert config.provider == (
                "azure_openai" if config.name == "azure-base-deployment" else "openai"
            )
    finally:
        close_supervisor(supervisor)


def test_real_factory_supervisor_stream_reaches_model_and_releases_lock(
    offline_factory,
):
    supervisor = create_supervisor(offline_factory)
    try:
        # A rename to astream_with_structured_events alone deadlocks in 1.2.2.
        # Exercise the actual native stream; don't mock the Supervisor interface.
        trace = run_with_responsive_loop(
            asyncio.wait_for(
                agent_runner._collect_agent_trace(supervisor, "Say hello"), timeout=5
            )
        )
        assert trace["last_response"] == "STLC_STREAM_OK"
        assert any("STLC_STREAM_OK" in block["content"] for block in trace["blocks"])
        assert not supervisor._invocation_lock.locked()
        names = {tool.name for tool in supervisor.tools}
        assert "delegate_task" in names
        assert not names.intersection({"route_to_agent", "parallel_task", "async_task"})
    finally:
        close_supervisor(supervisor)


def test_real_supervisor_stream_cancellation_releases_invocation(offline_factory):
    supervisor = create_supervisor(offline_factory)
    entered = asyncio.Event()
    cleaned = []

    async def blocked_workflow(**kwargs):
        try:
            entered.set()
            await asyncio.Event().wait()
            yield  # pragma: no cover
        finally:
            cleaned.append(True)

    supervisor.workflow = SimpleNamespace(astream=blocked_workflow, close=lambda: None)

    async def exercise():
        task = asyncio.create_task(
            agent_runner._collect_agent_trace(supervisor, "test")
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        run_with_responsive_loop(exercise())
        assert cleaned == [True]
        assert not supervisor._invocation_lock.locked()
    finally:
        close_supervisor(supervisor)


def test_real_managed_job_runs_factory_supervisor_and_writes_success_trace(
    monkeypatch, offline_factory
):
    # No work item and no integration tools: this test cannot mutate ADO.
    bundle = SimpleNamespace(
        work_tracking=SimpleNamespace(),
        make_tools=lambda **kw: {},
        prompt_context=lambda: "",
    )
    monkeypatch.setattr(
        agent_runner, "build_integration_bundle", lambda *a, **kw: bundle
    )
    runtime.close_runtime()
    try:
        ref = runtime.submit_agent_prompt("Say hello")
        result = runtime.get_dispatcher().application.attach(ref).result(timeout=10)
        assert result["status"] == "completed"
        traces = list((offline_factory / "_trace_store").glob("*.md"))
        assert len(traces) == 1
        assert "STLC_STREAM_OK" in traces[0].read_text()
    finally:
        runtime.close_runtime()
