from __future__ import annotations

from pathlib import Path
import pytest

from andromeda.core.middleware import SkillsMiddleware

from src.agents.factory import (
    MAX_AGENT_RECURSION_LIMIT,
    MAX_EXECUTOR_RECURSION_LIMIT,
    DEFAULT_EXECUTOR_RECURSION_LIMIT,
    _agent_recursion_limit,
    _executor_recursion_limit,
    _executor_workspace_runtime,
    _sandbox_toolchain_configuration,
    create_supervisor,
)
from src.security import SecurityPolicyError


def test_agent_recursion_limit_has_a_configurable_hard_ceiling(monkeypatch) -> None:
    monkeypatch.delenv("STLC_AGENT_RECURSION_LIMIT", raising=False)
    assert _agent_recursion_limit() == 150

    monkeypatch.setenv("STLC_AGENT_RECURSION_LIMIT", str(MAX_AGENT_RECURSION_LIMIT))
    assert _agent_recursion_limit() == MAX_AGENT_RECURSION_LIMIT

    monkeypatch.setenv("STLC_AGENT_RECURSION_LIMIT", str(MAX_AGENT_RECURSION_LIMIT + 1))
    with pytest.raises(SecurityPolicyError, match="must not exceed"):
        _agent_recursion_limit()


def test_executor_recursion_limit_has_a_500_minimum_and_1000_ceiling(monkeypatch) -> None:
    monkeypatch.delenv("STLC_EXECUTOR_RECURSION_LIMIT", raising=False)
    assert _executor_recursion_limit() == DEFAULT_EXECUTOR_RECURSION_LIMIT == 500

    monkeypatch.setenv("STLC_EXECUTOR_RECURSION_LIMIT", "750")
    assert _executor_recursion_limit() == 750

    monkeypatch.setenv(
        "STLC_EXECUTOR_RECURSION_LIMIT", str(MAX_EXECUTOR_RECURSION_LIMIT)
    )
    assert _executor_recursion_limit() == MAX_EXECUTOR_RECURSION_LIMIT

    monkeypatch.setenv("STLC_EXECUTOR_RECURSION_LIMIT", "499")
    with pytest.raises(SecurityPolicyError, match="must be at least"):
        _executor_recursion_limit()

    monkeypatch.setenv(
        "STLC_EXECUTOR_RECURSION_LIMIT", str(MAX_EXECUTOR_RECURSION_LIMIT + 1)
    )
    with pytest.raises(SecurityPolicyError, match="must not exceed"):
        _executor_recursion_limit()


def test_sandbox_prefers_selected_external_toolchain_over_system_bins(monkeypatch) -> None:
    external_root = Path("/opt/test-node-v22")
    selected = {
        "node": str(external_root / "bin" / "node"),
        "npm": str(external_root / "bin" / "npm"),
    }

    monkeypatch.setattr(
        "src.agents.factory.shutil.which",
        lambda command: selected.get(command, f"/usr/bin/{command}"),
    )
    monkeypatch.setattr("src.agents.factory._discover_modern_node_toolchain", lambda: None)

    binds, sandbox_path, _ = _sandbox_toolchain_configuration()
    path_entries = sandbox_path.split(":")

    assert path_entries.index(str(external_root / "bin")) < path_entries.index("/usr/bin")
    assert (str(external_root), str(external_root)) in binds


def test_sandbox_discovers_modern_node_when_service_path_only_has_system_node(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.delenv("STLC_NODE_TOOLCHAIN_PATH", raising=False)
    node_root = tmp_path / ".local" / "share" / "pi-node" / "node-v22.22.3-linux-x64"
    node_bin = node_root / "bin"
    node_bin.mkdir(parents=True)
    (node_bin / "node").write_text("", encoding="utf-8")
    (node_bin / "npm").write_text("", encoding="utf-8")
    monkeypatch.setattr("src.agents.factory.Path.home", lambda: tmp_path)
    monkeypatch.setattr("src.agents.factory.shutil.which", lambda command: f"/usr/bin/{command}")

    binds, sandbox_path, _ = _sandbox_toolchain_configuration()
    path_entries = sandbox_path.split(":")

    assert path_entries.index(str(node_bin)) < path_entries.index("/usr/bin")
    assert (str(node_root), str(node_root)) in binds


def test_executor_workspace_runtime_enables_network_and_baseline_tools_by_default(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.delenv("STLC_WORKSPACE_BACKEND", raising=False)
    monkeypatch.delenv("STLC_SANDBOX_NETWORK_ENABLED", raising=False)
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)

    _, policy, settings = _executor_workspace_runtime(tmp_path)

    assert policy.shell.network_enabled is True
    assert {"pwd", "grep", "git", "corepack"}.issubset(policy.shell.allowed_commands)
    assert settings is not None
    assert settings.network is True
    assert settings.network_mode == "host"
    assert policy.shell.extra_env["PLAYWRIGHT_BROWSERS_PATH"] == "/workspace/.cache/ms-playwright"
    assert policy.shell.extra_env["STLC_WORK_ITEM_ARTIFACTS_DIR"] == "/workspace/artifacts"


def test_executor_workspace_runtime_uses_fail_closed_bubblewrap_defaults(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("STLC_WORKSPACE_BACKEND", raising=False)
    monkeypatch.setenv("STLC_SANDBOX_NETWORK_ENABLED", "false")
    monkeypatch.setenv("STLC_SANDBOX_COMMAND_TIMEOUT_SECONDS", "120")

    backend, policy, settings = _executor_workspace_runtime(tmp_path)

    assert backend == "bubblewrap_process"
    assert policy.enable_shell is True
    assert policy.tool_profile == "minimal"
    assert policy.shell.allow_raw_shell is False
    assert "pytest" in policy.shell.allowed_commands
    assert "docker" not in policy.shell.allowed_commands
    assert policy.shell.network_enabled is False
    assert policy.shell.extra_env["PLAYWRIGHT_BROWSERS_PATH"]
    assert settings is not None
    assert settings.inherit_host_env is False
    assert settings.network_mode == "none"
    assert settings.timeout_seconds == 120


@pytest.mark.parametrize("configured", ["", "missing", "0", "host"])
def test_browser_cache_modes_preserve_writable_defaults(monkeypatch, tmp_path, configured):
    monkeypatch.delenv("STLC_WORKSPACE_BACKEND", raising=False)
    host_cache = tmp_path / "host-cache"
    host_cache.mkdir()
    missing_cache = tmp_path / "missing-cache"
    value = {"": "", "missing": str(missing_cache), "0": "0", "host": str(host_cache)}[configured]
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", value)
    # A directory named 0 must not override Playwright's special value.
    (tmp_path / "0").mkdir()
    monkeypatch.chdir(tmp_path)
    _, policy, settings = _executor_workspace_runtime(tmp_path / "workitem")
    assert settings is not None
    mounts = {source for source, _ in settings.extra_ro_binds}
    expected = str(host_cache) if configured == "host" else "0" if configured == "0" else "/workspace/.cache/ms-playwright"
    assert policy.shell.extra_env["PLAYWRIGHT_BROWSERS_PATH"] == expected
    assert (str(host_cache) in mounts) == (configured == "host")
    assert str(missing_cache) not in mounts
    assert str(tmp_path / "0") not in mounts
    assert "PLAYWRIGHT_BROWSERS_PATH" in policy.shell.command_env_allowlist


def test_executor_workspace_runtime_allows_explicit_native_backend_override(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("STLC_WORKSPACE_BACKEND", "local_fs")
    monkeypatch.setenv("STLC_SANDBOX_EXTRA_COMMANDS", "vitest,robot")

    backend, policy, settings = _executor_workspace_runtime(tmp_path)

    assert backend == "local_fs"
    assert settings is None
    assert "vitest" in policy.shell.allowed_commands
    assert "robot" in policy.shell.allowed_commands
    assert policy.shell.extra_env["STLC_WORK_ITEM_ARTIFACTS_DIR"] == str(tmp_path / "artifacts")


@pytest.mark.parametrize("backend", ["bubblewrap_process", "local_fs"])
def test_executor_receives_only_operator_selected_application_environment(monkeypatch, tmp_path, backend):
    monkeypatch.setenv("STLC_WORKSPACE_BACKEND", backend)
    monkeypatch.setenv("STLC_SANDBOX_ENV_VARS", "PORTAL_URL,PORTAL_LOGIN,PORTAL_PASSWORD,PORTAL_LOGIN")
    selected = {
        "PORTAL_URL": "https://application.example.test",
        "PORTAL_LOGIN": "synthetic-user",
        "PORTAL_PASSWORD": "synthetic-password",
    }
    for name, value in selected.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ADO_PAT", "unselected-integration-secret")
    monkeypatch.setenv("UNRELATED_PASSWORD", "unselected-application-secret")

    _, policy, settings = _executor_workspace_runtime(tmp_path)

    assert {name: policy.shell.extra_env.get(name) for name in selected} == selected
    assert "ADO_PAT" not in policy.shell.extra_env
    assert "UNRELATED_PASSWORD" not in policy.shell.extra_env
    assert set(selected).isdisjoint(policy.shell.command_env_allowlist)
    if settings is not None:
        assert settings.inherit_host_env is False


@pytest.mark.parametrize("selection", ["*", "PORTAL_*", "BAD-NAME", "PATH", "HOME", "NODE_OPTIONS", "STLC_WORKSPACE_BACKEND"])
def test_executor_environment_rejects_wildcards_and_runtime_controls(monkeypatch, tmp_path, selection):
    monkeypatch.setenv("STLC_SANDBOX_ENV_VARS", selection)
    with pytest.raises(SecurityPolicyError, match="STLC_SANDBOX_ENV_VARS"):
        _executor_workspace_runtime(tmp_path)


def test_executor_environment_reports_missing_selected_name_without_values(monkeypatch, tmp_path):
    monkeypatch.setenv("STLC_SANDBOX_ENV_VARS", "PORTAL_PASSWORD")
    monkeypatch.delenv("PORTAL_PASSWORD", raising=False)
    with pytest.raises(SecurityPolicyError, match="PORTAL_PASSWORD"):
        _executor_workspace_runtime(tmp_path)


def test_executor_environment_does_not_inherit_application_credentials_by_default(monkeypatch, tmp_path):
    monkeypatch.delenv("STLC_SANDBOX_ENV_VARS", raising=False)
    monkeypatch.setenv("PORTAL_PASSWORD", "synthetic-password")
    _, policy, _ = _executor_workspace_runtime(tmp_path)
    assert "PORTAL_PASSWORD" not in policy.shell.extra_env


@pytest.mark.parametrize("backend", ["bubblewrap_process", "local_fs"])
def test_default_browser_cache_uses_the_executor_workspace(monkeypatch, tmp_path, backend):
    monkeypatch.setenv("STLC_WORKSPACE_BACKEND", backend)
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    _, policy, _ = _executor_workspace_runtime(tmp_path)
    expected = "/workspace/.cache/ms-playwright" if backend == "bubblewrap_process" else str(tmp_path / ".cache/ms-playwright")
    assert policy.shell.extra_env["PLAYWRIGHT_BROWSERS_PATH"] == expected


def test_local_executor_preserves_an_explicit_cache_at_the_sandbox_default_path(monkeypatch, tmp_path):
    configured = "/workspace/.cache/ms-playwright"
    monkeypatch.setenv("STLC_WORKSPACE_BACKEND", "local_fs")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", configured)
    original_is_dir = Path.is_dir
    monkeypatch.setattr(Path, "is_dir", lambda path: str(path) == configured or original_is_dir(path))

    _, policy, _ = _executor_workspace_runtime(tmp_path)

    assert policy.shell.extra_env["PLAYWRIGHT_BROWSERS_PATH"] == configured


def test_supervisor_roles_share_one_workspace_session_with_role_specific_tools(
    monkeypatch, tmp_path
) -> None:
    skill_middlewares = []
    skill_sources = []
    agent_configs = []
    from andromeda.core import Agent

    def capture_agent(config):
        agent_configs.append(config)
        return Agent(config)

    def capture_skills_middleware(*args, **kwargs):
        middleware = SkillsMiddleware(*args, **kwargs)
        skill_middlewares.append(middleware)
        skill_sources.append(kwargs["sources"])
        return middleware

    monkeypatch.setattr("src.agents.factory.SkillsMiddleware", capture_skills_middleware)
    monkeypatch.setattr("src.agents.factory.Agent", capture_agent)
    monkeypatch.setattr("src.agents.guarded_workspace.Agent", capture_agent)
    monkeypatch.setenv("STLC_WORKSPACE_BACKEND", "local_fs")
    monkeypatch.setenv("BASE_MODEL_NAME", "base-model")
    monkeypatch.setenv("BASE_PROVIDER", "azure_openai")
    monkeypatch.setenv("CODING_MODEL_NAME", "coding-model")
    monkeypatch.setenv("CODING_PROVIDER", "azure_openai")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.test")
    monkeypatch.setenv("AZURE_OPENAI_API_VERSION", "2025-01-01-preview")
    monkeypatch.setenv("STLC_AGENT_RECURSION_LIMIT", "150")
    monkeypatch.setenv("STLC_EXECUTOR_RECURSION_LIMIT", "750")

    supervisor = create_supervisor(tmp_path)
    shared_session = supervisor._shared_workspace_session
    executor = supervisor.agent_map["test-executor"]

    try:
        assert executor.session is shared_session
        from src.prompt_injection import PromptInjectionGuard
        from src.agents.results import ValidatedDelegate, ResultPublicationMiddleware
        from src.agents.results import DelegateResult, ExecutorResult
        assert agent_configs
        assert all(config.response_format is (
            ExecutorResult if config.name.startswith("test-execution-worker-") else DelegateResult
        ) for config in agent_configs)
        assert all(
            config.recursion_limit == (
                750 if config.name.startswith("test-execution-worker-") else 150
            )
            for config in agent_configs
        )
        assert all(config.model.other_args["use_responses_api"] is True for config in agent_configs)
        assert executor.workspace_config.response_format is ExecutorResult
        assert executor.workspace_config.recursion_limit == 750
        assert any(isinstance(item, ResultPublicationMiddleware) for item in supervisor.middleware)
        for agent in [*supervisor.agent_map.values(), *executor.agent_map.values()]:
            assert isinstance(agent, ValidatedDelegate)
            assert agent._registry is supervisor._result_registry
        all_agents = [supervisor, *supervisor.agent_map.values(), *executor.agent_map.values()]
        assert executor.agent_map  # Native automatic coworkers must also be guarded.
        for agent in all_agents:
            guards = [item for item in agent.middleware if isinstance(item, PromptInjectionGuard)]
            assert len(guards) == 1
            assert guards[0].reviewer is supervisor._prompt_injection_reviewer
            from andromeda.core.middleware import SummarizationMiddleware
            from andromeda.core.middleware import AgentMiddleware
            for item in agent.middleware:
                for hook in ("before_agent", "abefore_agent", "before_model", "abefore_model", "after_model", "aafter_model"):
                    assert getattr(type(item), hook) is getattr(AgentMiddleware, hook)
            summaries = [item for item in agent.middleware if isinstance(item, SummarizationMiddleware)]
            if summaries:
                assert agent.middleware.index(guards[0]) < agent.middleware.index(summaries[0])

        # Discover from the real skill files for supervisor, base roles, and executor. Adding a
        # prompt reference is insufficient if the role's skill middleware cannot load its metadata.
        assert len(skill_middlewares) == 3
        assert sum("/skills/explore-ui/" in sources for sources in skill_sources) == 1
        for middleware, sources in zip(skill_middlewares, skill_sources):
            update = middleware.before_agent({}, None, {})
            names = {skill["name"] for skill in update["skills_metadata"]}
            assert "ims" in names
            if "/skills/playwright-cli/" in sources:
                assert "explore-ui" in names
            else:
                assert "explore-ui" not in names

        supervisor_tool_names = {item.name for item in supervisor.tools}
        planner_tool_names = {item.name for item in supervisor.agent_map["test-planner"].tools}
        designer_tool_names = {item.name for item in supervisor.agent_map["test-designer"].tools}
        general_tool_names = {item.name for item in supervisor.agent_map["general-purpose"].tools}
        executor_tool_names = {item.name for item in executor.tools}

        assert "shell" not in supervisor_tool_names
        assert "apply_patch" not in supervisor_tool_names
        assert "shell" not in general_tool_names
        assert "apply_patch" not in general_tool_names
        assert "apply_patch" in planner_tool_names
        assert "shell" not in planner_tool_names
        assert "apply_patch" in designer_tool_names
        assert "shell" not in designer_tool_names
        assert "shell" in executor_tool_names
        assert "apply_patch" in executor_tool_names
        assert "execution_receipts" in executor_tool_names
        assert all("execution_receipts" in {tool.name for tool in worker.tools} for worker in executor.agent_map.values())
    finally:
        executor.close()
        shared_session.cleanup()
