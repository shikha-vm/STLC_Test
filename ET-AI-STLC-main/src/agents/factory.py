"""
Factory for agents: supervisor, planner, designer, executor, executor subagent, general-purpose agent.
"""

import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, List, Optional
from andromeda.core import Agent, Supervisor
from andromeda.config import SupervisorConfig, AgentConfig, MiddlewareConfig, WorkspaceAgentConfig
from andromeda.core.middleware import SkillsMiddleware, ContextEditingMiddleware, build_middleware
from andromeda.workspace import (
    BubblewrapProcessSettings,
    FilePolicy,
    ShellPolicy,
    WorkspacePolicy,
    WorkspaceSession,
)
from andromeda.tools import BaseTool

from src.agents.model_config import base_agent_model_config, coding_agent_model_config
from src.agents.guarded_workspace import GuardedWorkspaceAgent
from src.agents.results import (
    ResultEvidenceMiddleware, ResultPublicationMiddleware, ResultRegistry,
    ValidatedDelegate, execution_receipts, result_instructions, result_schema,
)
from src.prompt_injection import (
    InjectionReviewer, PromptInjectionGuard, UNTRUSTED_CONTENT_POLICY, current_injection_reviewer,
)
from src.security import SecurityPolicyError, positive_int, validate_model_provider
from src.agents.prompts import (
    MAIN_SUPERVISOR_PROMPT,
    PLANNER_PROMPT,
    DESIGNER_PROMPT,
    EXECUTOR_SUPERVISOR_PROMPT,
    GENERAL_PURPOSE_PROMPT,
)
from src.tools.review import validate_test_design, validate_test_plan

DEFAULT_AGENT_RECURSION_LIMIT = 150
MAX_AGENT_RECURSION_LIMIT = 300
DEFAULT_EXECUTOR_RECURSION_LIMIT = 500
MAX_EXECUTOR_RECURSION_LIMIT = 750


def _agent_recursion_limit() -> int:
    limit = positive_int("STLC_AGENT_RECURSION_LIMIT", DEFAULT_AGENT_RECURSION_LIMIT)
    if limit > MAX_AGENT_RECURSION_LIMIT:
        raise SecurityPolicyError(
            f"STLC_AGENT_RECURSION_LIMIT must not exceed {MAX_AGENT_RECURSION_LIMIT}"
        )
    return limit


def _executor_recursion_limit() -> int:
    limit = positive_int(
        "STLC_EXECUTOR_RECURSION_LIMIT", DEFAULT_EXECUTOR_RECURSION_LIMIT
    )
    if limit < DEFAULT_EXECUTOR_RECURSION_LIMIT:
        raise SecurityPolicyError(
            f"STLC_EXECUTOR_RECURSION_LIMIT must be at least "
            f"{DEFAULT_EXECUTOR_RECURSION_LIMIT}"
        )
    if limit > MAX_EXECUTOR_RECURSION_LIMIT:
        raise SecurityPolicyError(
            f"STLC_EXECUTOR_RECURSION_LIMIT must not exceed "
            f"{MAX_EXECUTOR_RECURSION_LIMIT}"
        )
    return limit


DEFAULT_EXECUTOR_COMMANDS = (
    "bash",
    "sh",
    "make",
    "python",
    "python3",
    "pytest",
    "node",
    "npm",
    "npx",
    "pnpm",
    "yarn",
    "playwright",
    "playwright-cli",
    "hopp",
    "dotnet",
    "mvn",
    "mvnw",
    "gradle",
    "gradlew",
    "java",
    "go",
    "cargo",
    "rustc",
    "curl",
    "rg",
    "grep",
    "find",
    "ls",
    "pwd",
    "which",
    "cat",
    "sed",
    "git",
    "corepack",
    "jq",
    "tar",
    "unzip",
    "gzip",
    "pip",
    "pip3",
    "uv",
    "tsc",
)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _executor_application_environment() -> dict[str, str]:
    """Copy only operator-selected application variables into executor processes."""
    reserved = {
        "PATH", "HOME", "USER", "LOGNAME", "PWD", "OLDPWD", "TMPDIR", "TEMP", "TMP",
        "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "NODE_OPTIONS", "LD_PRELOAD", "LD_LIBRARY_PATH",
        "ENV", "BASH_ENV", "SHELLOPTS", "BASHOPTS", "CDPATH", "IFS",
        "PLAYWRIGHT_BROWSERS_PATH", "PLAYWRIGHT_HTML_OPEN",
    }
    selected: dict[str, str] = {}
    for raw in os.getenv("STLC_SANDBOX_ENV_VARS", "").split(","):
        name = raw.strip()
        if not name:
            continue
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name in reserved or name.startswith("STLC_"):
            raise SecurityPolicyError(
                "STLC_SANDBOX_ENV_VARS accepts exact application variable names, not wildcards or runtime controls"
            )
        if name not in os.environ:
            raise SecurityPolicyError(f"STLC_SANDBOX_ENV_VARS selected an unset variable: {name}")
        selected[name] = os.environ[name]
    return selected


def _node_toolchain_version(root: Path) -> tuple[int, int, int]:
    """Extract a sortable Node version from common version-manager directory names."""
    for part in reversed(root.parts):
        match = re.search(r"(?:node-)?v?(\d+)\.(\d+)\.(\d+)", part)
        if match:
            return tuple(int(value) for value in match.groups())
    return (0, 0, 0)


def _discover_modern_node_toolchain() -> Optional[Path]:
    """Find a complete Node >=22 installation even when a service PATH only exposes distro Node."""
    configured = (os.getenv("STLC_NODE_TOOLCHAIN_PATH") or "").strip()
    if configured:
        root = Path(configured).expanduser().resolve()
        complete = (root / "bin" / "node").is_file() and (root / "bin" / "npm").exists()
        return root if complete else None

    home = Path.home()
    candidates: List[Path] = []
    for pattern in (
        ".local/share/pi-node/node-v*-linux-*",
        ".nvm/versions/node/v*",
        ".local/share/mise/installs/node/*",
        ".asdf/installs/nodejs/*",
    ):
        candidates.extend(home.glob(pattern))

    complete = [
        root
        for root in candidates
        if _node_toolchain_version(root)[0] >= 22
        and (root / "bin" / "node").is_file()
        and (root / "bin" / "npm").exists()
    ]
    return max(complete, key=_node_toolchain_version, default=None)


def _sandbox_toolchain_configuration(
    *, default_browser_path: str = "/workspace/.cache/ms-playwright",
) -> tuple[tuple[tuple[str, str], ...], str, str]:
    """Bind non-system runtime toolchains/browser cache and return sandbox paths."""
    standard_roots = tuple(Path(path) for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/usr/local"))
    bind_roots: set[Path] = set()
    external_path_dirs: List[str] = []
    system_path_dirs: List[str] = []

    modern_node_root = _discover_modern_node_toolchain()
    if modern_node_root is not None:
        bind_roots.add(modern_node_root)
        external_path_dirs.append(str(modern_node_root / "bin"))

    explicit = [
        Path(value).expanduser().resolve()
        for value in os.getenv("STLC_SANDBOX_TOOLCHAIN_PATHS", "").split(os.pathsep)
        if value.strip()
    ]
    bind_roots.update(path for path in explicit if path.exists())
    bind_roots.update(
        path
        for path in (
            Path("/etc/maven"),
            Path("/etc/gradle"),
            Path("/etc/dotnet"),
        )
        if path.exists()
    )
    bind_roots.update(path for path in Path("/etc").glob("java-*-openjdk") if path.is_dir())
    configured_browser_path = os.getenv("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    host_browser_path = None
    # Playwright's literal "0" selects package-local browsers; it is not a host path.
    if configured_browser_path and configured_browser_path != "0":
        host_browser_path = Path(configured_browser_path).expanduser().resolve()
        if host_browser_path.is_dir():
            bind_roots.add(host_browser_path)

    runtime_prefix = Path(sys.prefix).resolve()
    if runtime_prefix.exists() and not any(runtime_prefix.is_relative_to(root) for root in standard_roots):
        bind_roots.add(runtime_prefix)

    for command in DEFAULT_EXECUTOR_COMMANDS:
        executable = shutil.which(command)
        if not executable:
            continue
        selected = Path(executable).expanduser()
        resolved = selected.resolve()
        if any(resolved.is_relative_to(root) for root in standard_roots):
            system_path_dirs.append(str(selected.parent))
            continue
        # Keep the non-system tool selected by the host ahead of /usr/bin inside
        # the sandbox. Otherwise a host Node 22 installation can silently become
        # the distro Node 20 even though both the selected toolchain and /usr/bin
        # are visible to bubblewrap.
        external_path_dirs.append(str(selected.parent))
        if not any(selected.is_relative_to(root) for root in standard_roots):
            bind_roots.add(selected.parent)
        candidate = resolved.parent.parent if resolved.parent.name == "bin" else resolved.parent
        bind_roots.add(candidate)

    collapsed_roots: List[Path] = []
    for root in sorted(bind_roots, key=lambda path: (len(path.parts), str(path))):
        if any(root == parent or root.is_relative_to(parent) for parent in collapsed_roots):
            continue
        collapsed_roots.append(root)

    for root in collapsed_roots:
        bin_dir = root / "bin"
        if bin_dir.is_dir():
            external_path_dirs.append(str(bin_dir))
        elif root.name == "bin" and root.is_dir():
            external_path_dirs.append(str(root))

    sandbox_path = os.pathsep.join(
        dict.fromkeys(
            [*external_path_dirs, *system_path_dirs, "/usr/local/bin", "/usr/bin", "/bin"]
        )
    )
    binds = tuple((str(root), str(root)) for root in collapsed_roots)
    browser_path = (
        "0"
        if configured_browser_path == "0"
        else str(host_browser_path)
        if host_browser_path is not None and host_browser_path.is_dir()
        else default_browser_path
    )
    return binds, sandbox_path, browser_path


def _executor_workspace_runtime(agent_workspace: Path) -> tuple[str, WorkspacePolicy, Optional[BubblewrapProcessSettings]]:
    """Build trusted native Andromeda workspace policy/settings for the executor."""
    backend = (os.getenv("STLC_WORKSPACE_BACKEND") or "bubblewrap_process").strip()
    application_env = _executor_application_environment()
    extra_commands = tuple(
        command.strip()
        for command in os.getenv("STLC_SANDBOX_EXTRA_COMMANDS", "").split(",")
        if command.strip()
    )
    default_browser_path = (
        str(Path(agent_workspace).expanduser().resolve() / ".cache" / "ms-playwright")
        if backend == "local_fs" else "/workspace/.cache/ms-playwright"
    )
    binds, sandbox_path, browser_path = _sandbox_toolchain_configuration(default_browser_path=default_browser_path)
    network_enabled = _env_bool("STLC_SANDBOX_NETWORK_ENABLED", True)
    timeout_seconds = int(os.getenv("STLC_SANDBOX_COMMAND_TIMEOUT_SECONDS", "900"))
    artifact_root = (
        "/workspace/artifacts"
        if backend == "bubblewrap_process"
        else str(Path(agent_workspace).expanduser().resolve() / "artifacts")
    )
    policy = WorkspacePolicy(
        read_only=False,
        enable_shell=True,
        # Andromeda sandboxed-shell backends deliberately pair shell with the minimal
        # file profile (read_file/view_image/apply_patch); discovery uses allowed shell tools.
        tool_profile="minimal",
        file=FilePolicy(max_file_size_mb=25, allow_symlinks=False, protect_root=True),
        shell=ShellPolicy(
            timeout_seconds=timeout_seconds,
            max_output_chars=80_000,
            allow_raw_shell=False,
            enable_background_shell=True,
            max_background_processes=2,
            background_timeout_seconds=timeout_seconds,
            network_enabled=network_enabled,
            extra_env={
                **application_env,
                "PATH": sandbox_path,
                "PLAYWRIGHT_BROWSERS_PATH": browser_path,
                "PLAYWRIGHT_HTML_OPEN": "never",
                "STLC_WORK_ITEM_ARTIFACTS_DIR": artifact_root,
            },
            command_env_allowlist=("PLAYWRIGHT_BROWSERS_PATH",),
            allowed_commands=tuple(dict.fromkeys((*DEFAULT_EXECUTOR_COMMANDS, *extra_commands))),
        ),
    )
    settings: Optional[BubblewrapProcessSettings] = None
    if backend == "bubblewrap_process":
        settings = BubblewrapProcessSettings(
            workspace_mount="/workspace",
            network=network_enabled,
            network_mode="host" if network_enabled else "none",
            timeout_seconds=timeout_seconds,
            max_output_bytes=10_000_000,
            tmpfs_size_bytes=512 * 1024 * 1024,
            inherit_host_env=False,
            extra_ro_binds=binds,
            max_background_processes=2,
            background_timeout_seconds=timeout_seconds,
        )
    return backend, policy, settings


def _guarded_middleware_config(model_config, custom, reviewer=None) -> MiddlewareConfig:
    """Put the wrapper guard before Andromeda's wrapper-only summarization."""
    summarization = build_middleware(
        MiddlewareConfig(summarization=MiddlewareConfig.SummarizationOptions(trigger_tokens=180000)),
        fallback_model=model_config,
    )
    return MiddlewareConfig(
        tool_error_handler=True,
        custom=[ResultEvidenceMiddleware(), PromptInjectionGuard(reviewer), *summarization, *custom],
    )


def create_base_agents(
    planner_tools: List[BaseTool],
    designer_tools: List[BaseTool],
    general_tools: List[BaseTool],
    skills_repo_root: str,
    agent_workspace: Path,
    injection_reviewer: Optional[InjectionReviewer] = None,
    result_registry: Optional[ResultRegistry] = None,
) -> List[ValidatedDelegate]:
    """
    Create test planner, designer and general-purpose agent.
    """
    ws = Path(agent_workspace).expanduser().resolve()
    injection_reviewer = injection_reviewer if injection_reviewer is not None else InjectionReviewer()
    registry = result_registry if result_registry is not None else ResultRegistry(ws, injection_reviewer)
    custom_middleware = [
        SkillsMiddleware(
            backend="filesystem",
            repo_root=skills_repo_root,
            sources=[
                "/skills/ims/",
                "/skills/guidewire/",
                "/skills/guidewire/policy/",
                "/skills/guidewire/billing/",
                "/skills/guidewire/claims/",
            ],
        ),
        ContextEditingMiddleware(),
    ]
    # Native response_format uses function tools. Reasoning models require
    # Responses for tool calling, including the structured final-result tool.
    planner_designer_model = base_agent_model_config(use_responses_api=True)
    middleware_config = _guarded_middleware_config(
        planner_designer_model, custom_middleware, injection_reviewer,
    )

    configs = [
        AgentConfig(
            name="test-planner",
            response_format=result_schema("planner"),
            model=planner_designer_model,
            tools=planner_tools,
            prompt=UNTRUSTED_CONTENT_POLICY + "\n\n" + PLANNER_PROMPT + result_instructions("planner"),
            debug=3,
            middleware=middleware_config,
            recursion_limit=_agent_recursion_limit(),
        ),
        AgentConfig(
            name="test-designer",
            response_format=result_schema("designer"),
            model=planner_designer_model,
            tools=designer_tools,
            debug=3,
            prompt=UNTRUSTED_CONTENT_POLICY + "\n\n" + DESIGNER_PROMPT + result_instructions("designer"),
            middleware=middleware_config,
            recursion_limit=_agent_recursion_limit(),
        ),
        AgentConfig(
            name="general-purpose",
            response_format=result_schema("general"),
            model=planner_designer_model,
            tools=general_tools,
            debug=3,
            prompt=UNTRUSTED_CONTENT_POLICY + "\n\n" + GENERAL_PURPOSE_PROMPT + result_instructions("general"),
            middleware=middleware_config,
            recursion_limit=_agent_recursion_limit(),
        ),
    ]
    return [ValidatedDelegate(Agent(config), role, registry)
            for config, role in zip(configs, ("planner", "designer", "general"))]

def create_coding_agents(
    tools: List[BaseTool],
    skills_repo_root: str,
    agent_workspace: Path,
    workspace_session: Optional[WorkspaceSession] = None,
    injection_reviewer: Optional[InjectionReviewer] = None,
    result_registry: Optional[ResultRegistry] = None,
) -> ValidatedDelegate:
    """
    Create coding agent.
    """
    model_config = coding_agent_model_config()
    reviewer = injection_reviewer if injection_reviewer is not None else InjectionReviewer()

    ws = Path(agent_workspace).expanduser().resolve()
    registry = result_registry if result_registry is not None else ResultRegistry(ws, reviewer)
    custom_middleware = [
        SkillsMiddleware(
            backend="filesystem",
            repo_root=skills_repo_root,
            sources=[
                "/skills/ims/",
                "/skills/guidewire/",
                "/skills/guidewire/policy/",
                "/skills/guidewire/billing/",
                "/skills/guidewire/claims/",
                "/skills/explore-ui/",
                "/skills/playwright-cli/",
                "/skills/repository-profile/",
            ],
        ),
        ContextEditingMiddleware(),
    ]
    middleware_config = _guarded_middleware_config(model_config, custom_middleware, reviewer)

    backend, workspace_policy, workspace_settings = _executor_workspace_runtime(ws)
    if workspace_session is not None:
        backend = str(workspace_session.backend)
    supervisor_cfg = WorkspaceAgentConfig(
        name="test-executor",
        response_format=result_schema("executor"),
        model=model_config,
        tools=[*tools, execution_receipts],
        prompt=UNTRUSTED_CONTENT_POLICY + "\n\n" + EXECUTOR_SUPERVISOR_PROMPT + result_instructions("executor"),
        middleware=middleware_config,
        recursion_limit=_executor_recursion_limit(),
        workspace_backend=backend,
        workspace_root=str(ws),
        coworker_tool_profile="default",
        coworker_tools=[execution_receipts],
    )

    if workspace_session is not None:
        executor = GuardedWorkspaceAgent(
            agents=[],
            injection_reviewer=reviewer,
            result_registry=registry,
            config=supervisor_cfg,
            min_agents=1,
            session=workspace_session,
        )
    else:
        executor = GuardedWorkspaceAgent(
            agents=[],
            injection_reviewer=reviewer,
            result_registry=registry,
            config=supervisor_cfg,
            min_agents=1,
            policy=workspace_policy,
            settings=workspace_settings,
        )
    return ValidatedDelegate(executor, "executor", registry)

def create_supervisor(
    base_path: Path,
    extra_tools: Optional[List[BaseTool]] = None,
    integration_prompt: str = "",
) -> Supervisor:
    """
    Create the provider-neutral supervisor with optional integration tools and context.
    """
    skills_repo_root = str(Path(__file__).resolve().parents[1])
    extra = list(extra_tools or [])
    ws = Path(base_path).expanduser().resolve()

    base_model_name = os.getenv("BASE_MODEL_NAME")
    if not base_model_name:
        raise ValueError("BASE_MODEL_NAME environment variable is not set")
    base_provider = os.getenv("BASE_PROVIDER")
    if not base_provider:
        raise ValueError("BASE_PROVIDER environment variable is not set")
    validate_model_provider(base_provider)
    
    supervisor_model_config = coding_agent_model_config()
    injection_reviewer = current_injection_reviewer()
    if injection_reviewer is None:
        injection_reviewer = InjectionReviewer()
    result_registry = ResultRegistry(ws, injection_reviewer)

    backend, workspace_policy, workspace_settings = _executor_workspace_runtime(ws)
    shared_session = WorkspaceSession.create(
        backend=backend,
        root=ws,
        policy=workspace_policy,
        settings=workspace_settings,
    )

    # Every role uses the same native session/root. Tool profiles differ by responsibility:
    # supervisor/general are read-only, planner/designer have file mutation without shell,
    # and the WorkspaceAgent executor receives the session's minimal-file + shell profile.
    read_only_tools = list(
        shared_session.tools(
            read_only=True,
            enable_shell=False,
            tool_profile="read_only",
        ).values()
    )
    file_authoring_tools = list(
        shared_session.tools(
            read_only=False,
            enable_shell=False,
            tool_profile="full_compatibility",
        ).values()
    )
    supervisor_tools = read_only_tools + extra
    planner_tools = file_authoring_tools
    designer_tools = file_authoring_tools
    general_tools = read_only_tools
    executor_tools: List[BaseTool] = []

    custom_middleware = [
        ResultPublicationMiddleware(result_registry),
        SkillsMiddleware(
            backend="filesystem",
            repo_root=skills_repo_root,
            sources=[
                "/skills/supervisor/",
                "/skills/ims/",
                "/skills/guidewire/",
                "/skills/repository-profile/",
                # "/skills/playwright-cli/",
            ],
        ),
        ContextEditingMiddleware(),
    ]
    middleware_config = _guarded_middleware_config(
        supervisor_model_config, custom_middleware, injection_reviewer,
    )

    try:
        supervisor_prompt = UNTRUSTED_CONTENT_POLICY + "\n\n" + MAIN_SUPERVISOR_PROMPT.lstrip("\n")
        if integration_prompt.strip():
            supervisor_prompt = integration_prompt.strip() + "\n\n" + supervisor_prompt
        supervisor = Supervisor(
            agents=[
                *create_base_agents(
                    planner_tools,
                    designer_tools,
                    general_tools,
                    skills_repo_root,
                    ws,
                    injection_reviewer=injection_reviewer,
                    result_registry=result_registry,
                ),
                create_coding_agents(
                    executor_tools,
                    skills_repo_root,
                    ws,
                    workspace_session=shared_session,
                    injection_reviewer=injection_reviewer,
                    result_registry=result_registry,
                ),
            ],
            config=SupervisorConfig(
                name="test-supervisor",
                model=supervisor_model_config,
                tools=supervisor_tools,
                prompt=supervisor_prompt,
                middleware=middleware_config,
                recursion_limit=_agent_recursion_limit(),
                debug=3
            ),
        )
    except BaseException:
        shared_session.cleanup()
        raise
    # The webhook runner owns this shared session and closes it once after every role is done.
    setattr(supervisor, "_shared_workspace_session", shared_session)
    setattr(supervisor, "_prompt_injection_reviewer", injection_reviewer)
    setattr(supervisor, "_result_registry", result_registry)
    return supervisor


def create_supervisor_with_integrations(
    base_path: Path,
    project_override: Optional[str] = None,
    runtime_tools: Optional[List[BaseTool]] = None,
    integration_bundle: Optional[Any] = None,
) -> Supervisor:
    """
    Supervisor with tools supplied by the configured capability adapters.

    ``base_path`` is both the filesystem root and the resolve anchor for integration artifact paths.
    Provider roles may all use GitHub or be composed independently.
    """
    from src.integrations.registry import build_integration_bundle

    bundle = integration_bundle or build_integration_bundle(
        base_path,
        project_override=project_override,
    )
    integration_tools = list(bundle.make_tools(read_only=False).values())
    return create_supervisor(
        base_path,
        extra_tools=[*integration_tools, *list(runtime_tools or [])],
        integration_prompt=bundle.prompt_context(),
    )
