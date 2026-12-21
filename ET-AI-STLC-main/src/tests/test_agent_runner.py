from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable

import pytest

from src.integrations.providers.azure_devops import resolve_branch_relations
from src.integrations.models import Capability, ExternalReference, RepositoryReference, WorkItemContext
from andromeda import AIMessage
from andromeda import AIMessageChunk

from src.webhooks import agent_runner


class FakeSupervisor:
    def __init__(self, *, fail: bool = False):
        self.fail = fail

    output_standard = "andromeda"

    async def astream(self, messages, *, stream_mode):
        assert stream_mode == "events"
        if self.fail:
            raise RuntimeError("boom")
        yield {"event": "on_chat_model_stream", "metadata": {"checkpoint_ns": "test-supervisor:run"},
               "data": {"chunk": AIMessageChunk(content="working")}}
        yield {"event": "on_tool_start", "name": "get_work_item", "data": {"input": {"id": 1}}}
        yield {"event": "on_tool_end", "name": "get_work_item", "data": {"output": '{"id": 1}'}}
        yield {"event": "on_chat_model_end", "data": {"output": AIMessage(content="done")}}


class FakeWorkTracking:
    provider = "azure_devops"
    connection_id = "test-work"
    capabilities = frozenset()

    def __init__(self) -> None:
        self.statuses: list[tuple[str, str]] = []
        self.activated: list[str] = []

    def set_agent_status(self, work_item_id: str, status: str) -> None:
        self.statuses.append((work_item_id, status))

    def activate_if_new(self, work_item_id: str) -> None:
        self.activated.append(work_item_id)

    def get_work_item_context(self, work_item_id: str) -> WorkItemContext:
        return _work_item_context(work_item_id)

    def extract_work_item_images(
        self,
        work_item_id: str,
        output_path: str,
        *,
        overwrite: bool,
    ) -> dict[str, Any]:
        return {"saved_count": 0, "saved": []}

    def attach_file(self, work_item_id: str, file_path: Path, *, comment: str) -> None:
        return None


class FakeSourceControl:
    provider = "azure_devops"
    connection_id = "test-source"
    capabilities = frozenset({Capability.SOURCE_REPOSITORIES, Capability.SOURCE_CHANGE_REQUESTS})

    def __init__(
        self,
        repositories: Iterable[RepositoryReference] = (),
        *,
        client: Any = None,
    ) -> None:
        self.repositories = list(repositories)
        self.client = client

    def discover_repositories(self, work_item: WorkItemContext) -> list[RepositoryReference]:
        return list(self.repositories)

    def git_auth_environment(self) -> dict[str, str]:
        return {}

    @staticmethod
    def _normalize_change_request(result: dict[str, Any]) -> dict[str, Any]:
        return {
            "change_request_id": result.get("change_request_id", result.get("pull_request_id")),
            "web_url": result.get("web_url"),
            "is_draft": bool(result.get("is_draft", False)),
        }

    def find_active_change_request(self, repository, *, source_branch, target_branch):
        if self.client is None or not hasattr(self.client, "pullrequest_find_active"):
            return None
        result = self.client.pullrequest_find_active(
            repository_id=repository.repository_id,
            source_branch=source_branch,
            target_branch=target_branch,
        )
        return self._normalize_change_request(result) if result else None

    def set_change_request_draft(
        self,
        repository,
        *,
        change_request_id: int,
        is_draft: bool,
    ):
        result = self.client.pullrequest_set_draft(
            repository_id=repository.repository_id,
            pull_request_id=change_request_id,
            is_draft=is_draft,
        )
        return self._normalize_change_request(result)

    def create_change_request(self, repository, **kwargs):
        work_item = kwargs.pop("work_item")
        result = self.client.pullrequest_create(
            repository_id=repository.repository_id,
            work_item_id=(
                int(work_item.external_id)
                if work_item.provider == "azure_devops"
                else None
            ),
            **kwargs,
        )
        return self._normalize_change_request(result)


def _repository_reference(
    repository_id: str,
    branch: str,
    *,
    name: str | None = None,
) -> RepositoryReference:
    return RepositoryReference(
        provider="azure_devops",
        connection_id="test-source",
        repository_id=repository_id,
        name=name or f"automation-{repository_id}",
        project="Project",
        branch=branch,
        default_branch="main",
        clone_url=f"https://example.test/{repository_id}",
    )


def _work_item_reference(
    work_item_id: str | int = 123,
    *,
    provider: str = "azure_devops",
    connection_id: str = "test-work",
    namespace: str = "Project",
) -> ExternalReference:
    return ExternalReference(
        provider=provider,
        connection_id=connection_id,
        kind="work_item",
        external_id=str(work_item_id),
        namespace=namespace,
    )


def _work_item_context(work_item_id: str | int = 123) -> WorkItemContext:
    return WorkItemContext(reference=_work_item_reference(work_item_id))


def _bundle(
    *,
    work_tracking: FakeWorkTracking | None = None,
    source_control: FakeSourceControl | None = None,
):
    return SimpleNamespace(
        work_tracking=work_tracking or FakeWorkTracking(),
        source_control=source_control or FakeSourceControl(),
        test_management=SimpleNamespace(),
    )


def _branch_relation(repository_id: str, branch: str, project_id: str = "project-id") -> dict:
    return {
        "rel": "ArtifactLink",
        "url": f"vstfs:///Git/Ref/{project_id}%2F{repository_id}%2FGB{branch.replace('/', '%2F')}",
        "attributes": {"name": "Branch"},
    }


@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled", "blocked"])
@pytest.mark.parametrize("cleanup_failure", [False, True])
def test_trace_awaits_nested_agent_cleanup_before_releasing_shared_workspace(
    monkeypatch, tmp_path, caplog, outcome, cleanup_failure
) -> None:
    from src.agents.results import ResultRegistry, ValidatedDelegate
    from src.prompt_injection import InjectionReviewer, PromptInjectionBlockedError

    events = []
    owning_loop = None
    trace = {"final_response": "done"}

    class AsyncAgent:
        def __init__(self, name):
            self.name = name

        def close(self):
            events.append(f"incorrect-sync-close:{self.name}")
            raise RuntimeError("Use await model.aclose() to close async clients on their running loop")

        async def aclose(self):
            assert asyncio.get_running_loop() is owning_loop
            assert "workspace-cleanup" not in events
            await asyncio.sleep(0)
            events.append(f"async-close:{self.name}")
            if cleanup_failure and self.name == "planner":
                raise RuntimeError("cleanup failed")

    class SyncOnlyAgent:
        name = "sync-only"

        def close(self):
            assert "workspace-cleanup" not in events
            events.append("sync-close")

    def create_supervisor(*args, **kwargs):
        nonlocal owning_loop
        owning_loop = asyncio.get_running_loop()
        registry = ResultRegistry(tmp_path, InjectionReviewer())
        agents = {
            name: ValidatedDelegate(AsyncAgent(name), role, registry)
            for name, role in [("planner", "planner"), ("designer", "designer"), ("executor", "executor")]
        }
        agents["sync-only"] = SyncOnlyAgent()
        return SimpleNamespace(
            agent_map=agents,
            _shared_workspace_session=SimpleNamespace(cleanup=lambda: events.append("workspace-cleanup")),
            _prompt_injection_reviewer=SimpleNamespace(blocked=outcome == "blocked"),
        )

    async def collect(supervisor, prompt):
        if outcome == "failed":
            raise ValueError("stream failed")
        if outcome == "cancelled":
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        return trace

    monkeypatch.setattr("src.agents.factory.create_supervisor_with_integrations", create_supervisor)
    monkeypatch.setattr(agent_runner, "_collect_agent_trace", collect)

    def run():
        return agent_runner.run_with_responsive_loop(
            agent_runner._run_agent_trace_async("prompt", tmp_path, "Project", _bundle())
        )

    if outcome == "completed":
        assert run() is trace
    else:
        error = {"failed": ValueError, "cancelled": asyncio.CancelledError,
                 "blocked": PromptInjectionBlockedError}[outcome]
        with pytest.raises(error) as caught:
            run()
        if outcome == "failed":
            assert str(caught.value) == "stream failed"
        elif outcome == "blocked":
            assert caught.value.trace is trace

    assert events == [
        "async-close:planner", "async-close:designer", "async-close:executor",
        "sync-close", "workspace-cleanup",
    ]
    assert ("Failed to close nested workspace agent planner" in caplog.text) is cleanup_failure


def test_trace_releases_native_sdk_async_clients_before_workspace_cleanup(monkeypatch, tmp_path) -> None:
    from andromeda.core import Agent
    from andromeda.models.resources import ClientResources
    from src.agents.results import ResultRegistry, ValidatedDelegate
    from src.prompt_injection import InjectionReviewer

    events = []
    resources = ClientResources()

    class OwnedClient:
        async def aclose(self):
            await asyncio.sleep(0)
            events.append("client-closed")

    # Use the native Agent lifecycle with an owned SDK resource, without model/network setup.
    native_agent = object.__new__(Agent)
    native_agent.workflow = None
    native_agent.model = SimpleNamespace(close=resources.close, aclose=resources.aclose)
    wrapped_agent = ValidatedDelegate(native_agent, "planner", ResultRegistry(tmp_path, InjectionReviewer()))
    supervisor = SimpleNamespace(
        agent_map={"planner": wrapped_agent},
        _shared_workspace_session=SimpleNamespace(cleanup=lambda: events.append("workspace-cleanup")),
    )

    async def collect(supervisor, prompt):
        await resources.aget("owned-client", OwnedClient)
        with pytest.raises(RuntimeError, match=r"Use await model.aclose\(\)"):
            wrapped_agent.close()
        return {"final_response": "done"}

    monkeypatch.setattr("src.agents.factory.create_supervisor_with_integrations", lambda *a, **k: supervisor)
    monkeypatch.setattr(agent_runner, "_collect_agent_trace", collect)

    result = agent_runner.run_with_responsive_loop(
        agent_runner._run_agent_trace_async("prompt", tmp_path, "Project", _bundle())
    )

    assert result == {"final_response": "done"}
    assert events == ["client-closed", "workspace-cleanup"]


def test_resolve_azure_branch_relations_returns_all_unique_links() -> None:
    relations = [
        _branch_relation("repo-1", "feature/one"),
        _branch_relation("repo-2", "main"),
        _branch_relation("repo-1", "feature/one"),
        {"rel": "AttachedFile", "url": "https://example.test/file"},
    ]

    result = resolve_branch_relations(relations)

    assert [(item.project_id, item.repository_id, item.branch) for item in result] == [
        ("project-id", "repo-1", "feature/one"),
        ("project-id", "repo-2", "main"),
    ]


def test_prepare_work_item_repositories_clones_every_linked_branch(monkeypatch, tmp_path) -> None:
    source_control = FakeSourceControl(
        [
            _repository_reference("repo-1", "feature/one"),
            _repository_reference("repo-2", "main"),
        ]
    )

    def fake_checkout(checkout, auth_env):
        assert auth_env() == {}
        checkout.dest_dir.mkdir(parents=True, exist_ok=True)
        (checkout.dest_dir / "tests").mkdir(exist_ok=True)
        (checkout.dest_dir / "playwright.config.ts").write_text("export default {}\n", encoding="utf-8")
        return checkout.dest_dir

    monkeypatch.setattr(agent_runner, "_ensure_repo_checked_out", fake_checkout)
    monkeypatch.setattr(agent_runner, "_git_capture", lambda *args, **kwargs: "a" * 40)

    result = agent_runner.prepare_work_item_repositories(
        source_control,
        _work_item_context(),
        tmp_path,
    )

    assert [(item.repository_id, item.branch) for item in result] == [
        ("repo-1", "feature/one"),
        ("repo-2", "main"),
    ]
    assert all(item.repo_path.parent == tmp_path / "repos" for item in result)
    assert all(item.role_hint == "automation" for item in result)

    repeated = agent_runner.prepare_work_item_repositories(
        source_control,
        _work_item_context(),
        tmp_path,
    )
    assert [item.repo_path for item in repeated] == [item.repo_path for item in result]


def test_provider_neutral_work_item_id_keeps_safe_keys_and_azure_numeric_parity() -> None:
    assert agent_runner._work_item_storage_key(123) == "123"
    assert agent_runner._work_item_storage_key("ABC-123") == "ABC-123"
    assert agent_runner._work_item_branch_name(_work_item_reference(123), "main").startswith(
        "agent/wi-123-"
    )
    assert agent_runner._work_item_branch_name(_work_item_reference("ABC-123"), "main").startswith(
        "agent/wi-ABC-123-"
    )

    unsafe_id = "Project/Story 123"
    storage_key = agent_runner._work_item_storage_key(unsafe_id)
    assert storage_key == agent_runner._work_item_storage_key(unsafe_id)
    assert "/" not in storage_key
    assert " " not in storage_key


def test_work_item_identity_namespaces_workspace_and_branch_keys() -> None:
    azure_primary = _work_item_reference(123)
    azure_secondary = _work_item_reference(123, connection_id="secondary-work")
    jira_primary = _work_item_reference(
        123,
        provider="jira",
        connection_id="jira-work",
        namespace="TEAM",
    )

    assert len(
        {
            agent_runner._work_item_reference_key(azure_primary),
            agent_runner._work_item_reference_key(azure_secondary),
            agent_runner._work_item_reference_key(jira_primary),
        }
    ) == 3

    azure_parity = _work_item_reference(123, connection_id="azure-devops-work")
    assert agent_runner._work_item_reference_key(azure_parity) == "123"
    assert agent_runner._work_item_branch_name(azure_parity, "main").startswith(
        "agent/wi-123-"
    )
    assert len(
        {
            agent_runner._work_item_branch_name(azure_primary, "main"),
            agent_runner._work_item_branch_name(azure_secondary, "main"),
            agent_runner._work_item_branch_name(jira_primary, "main"),
        }
    ) == 3


def test_work_item_reference_must_match_selected_adapter() -> None:
    work_tracking = FakeWorkTracking()

    with pytest.raises(ValueError, match="provider does not match"):
        agent_runner._validate_work_item_reference(
            work_tracking,
            _work_item_reference(provider="jira", connection_id="test-work"),
        )
    with pytest.raises(ValueError, match="connection does not match"):
        agent_runner._validate_work_item_reference(
            work_tracking,
            _work_item_reference(connection_id="different-work"),
        )


def test_prepare_work_item_repositories_accepts_nonnumeric_work_item_id(monkeypatch, tmp_path) -> None:
    source_control = FakeSourceControl([_repository_reference("repo-1", "main")])
    captured_work_refs: list[str | None] = []

    def fake_checkout(checkout, auth_env):
        captured_work_refs.append(checkout.work_ref)
        checkout.dest_dir.mkdir(parents=True, exist_ok=True)
        return checkout.dest_dir

    monkeypatch.setattr(agent_runner, "_ensure_repo_checked_out", fake_checkout)
    monkeypatch.setattr(agent_runner, "_git_capture", lambda *args, **kwargs: "a" * 40)

    result = agent_runner.prepare_work_item_repositories(
        source_control,
        _work_item_context("ABC-123"),
        tmp_path,
    )

    assert len(result) == 1
    assert captured_work_refs[0] is not None
    assert captured_work_refs[0].startswith("agent/wi-ABC-123-")


def test_prepare_work_item_repositories_never_deletes_existing_checkout_after_refresh_failure(
    monkeypatch, tmp_path
) -> None:
    source_control = FakeSourceControl(
        [_repository_reference("repo-1", "main", name="automation-repo-1")]
    )

    branch_key = agent_runner._work_item_branch_name(
        _work_item_reference(), "main"
    ).rsplit("-", 1)[-1]
    repo_path = tmp_path / "repos" / f"automation-repo-1-repo1-{branch_key}"
    (repo_path / ".git").mkdir(parents=True)
    progress = repo_path / "tests" / "progress.spec.ts"
    progress.parent.mkdir()
    progress.write_text("preserve\n", encoding="utf-8")
    monkeypatch.setattr(
        agent_runner,
        "_ensure_repo_checked_out",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("fetch failed")),
    )

    result = agent_runner.prepare_work_item_repositories(
        source_control,
        _work_item_context(),
        tmp_path,
    )

    assert result == []
    assert progress.read_text(encoding="utf-8") == "preserve\n"


def test_ensure_repo_checked_out_fetches_but_preserves_dirty_prior_progress(
    monkeypatch, tmp_path
) -> None:
    repo_path = tmp_path / "repos" / "automation-repo-branch"
    (repo_path / ".git").mkdir(parents=True)
    progress = repo_path / "tests" / "new_story.spec.ts"
    progress.parent.mkdir()
    progress.write_text("preserved\n", encoding="utf-8")
    git_calls = []
    monkeypatch.setattr(agent_runner, "_git", lambda args, **kwargs: git_calls.append(args))
    monkeypatch.setattr(agent_runner, "_git_worktree_is_dirty", lambda repo: True)
    monkeypatch.setattr(agent_runner, "_git_ref_exists", lambda *args: False)
    monkeypatch.setattr(agent_runner, "_git_capture", lambda args, **kwargs: "https://example.test/repo\n")

    result = agent_runner._ensure_repo_checked_out(
        agent_runner._RepoCheckout(
            clone_url="https://example.test/repo",
            dest_dir=repo_path,
            ref="main",
            work_ref="agent/wi-123-main",
        ),
        auth_env={},
    )

    assert result == repo_path.resolve()
    assert progress.read_text(encoding="utf-8") == "preserved\n"
    assert git_calls == [["fetch", "--quiet", "--prune", "origin"]]


def test_ensure_repo_checked_out_uses_and_refreshes_remote_work_item_branch(tmp_path) -> None:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(origin), str(seed)], check=True, capture_output=True)
    _git(seed, "checkout", "-b", "main")
    (seed / "README.md").write_text("base\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base")
    _git(seed, "push", "-u", "origin", "main")
    work_branch = agent_runner._work_item_branch_name(_work_item_reference(), "main")
    _git(seed, "checkout", "-b", work_branch)
    (seed / "AGENTS.md").write_text("# Test repository\n", encoding="utf-8")
    _git(seed, "add", "AGENTS.md")
    _git(seed, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "profile")
    _git(seed, "push", "-u", "origin", work_branch)

    checkout_path = tmp_path / "workspace" / "repo"
    result = agent_runner._ensure_repo_checked_out(
        agent_runner._RepoCheckout(
            clone_url=str(origin),
            dest_dir=checkout_path,
            ref="main",
            work_ref=work_branch,
        ),
        auth_env={},
    )

    assert agent_runner._git_current_branch(result) == work_branch
    assert (result / "AGENTS.md").read_text(encoding="utf-8") == "# Test repository\n"

    (seed / "AGENTS.md").write_text("# Test repository\n\nUpdated\n", encoding="utf-8")
    _git(seed, "add", "AGENTS.md")
    _git(seed, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "update")
    _git(seed, "push")

    agent_runner._ensure_repo_checked_out(
        agent_runner._RepoCheckout(
            clone_url=str(origin),
            dest_dir=checkout_path,
            ref="main",
            work_ref=work_branch,
        ),
        auth_env={},
    )

    assert (result / "AGENTS.md").read_text(encoding="utf-8").endswith("Updated\n")


def test_repository_role_hint_distinguishes_application_and_automation_repositories(tmp_path) -> None:
    app = tmp_path / "application"
    app.mkdir()
    (app / "src").mkdir()
    (app / "src" / "main.py").write_text("print('app')\n", encoding="utf-8")
    (app / "pyproject.toml").write_text("[project]\nname='app'\n", encoding="utf-8")

    automation = tmp_path / "ui-automation"
    automation.mkdir()
    (automation / "tests").mkdir()
    (automation / "tests" / "story.spec.ts").write_text("test('story', () => {})\n", encoding="utf-8")
    (automation / "playwright.config.ts").write_text("export default {}\n", encoding="utf-8")

    java_automation = tmp_path / "selenium-automation"
    (java_automation / "src" / "test" / "java").mkdir(parents=True)
    (java_automation / "pom.xml").write_text("<project/>\n", encoding="utf-8")

    ambiguous = tmp_path / "customer-test-service"
    (ambiguous / "src").mkdir(parents=True)
    (ambiguous / "tests").mkdir()
    (ambiguous / "pyproject.toml").write_text("[project]\nname='service'\n", encoding="utf-8")

    assert agent_runner._repository_role_hint(app, "customer-app") == "application"
    assert agent_runner._repository_role_hint(automation, "ui-automation") == "automation"
    assert agent_runner._repository_role_hint(java_automation, "selenium-automation") == "automation"
    assert agent_runner._repository_role_hint(ambiguous, "customer-test-service") == "mixed"


def test_augment_prompt_with_repositories_requires_inspection_reuse_and_minimal_changes(tmp_path) -> None:
    checkout = agent_runner.CheckoutResult(
        repo_path=tmp_path / "repos" / "tests",
        repo_name="ui-tests",
        repository_id="repo-id",
        project="MyProject",
        branch="main",
        default_branch="main",
        role_hint="automation",
    )

    prompt = agent_runner._augment_prompt_with_repositories("original", [checkout])

    assert "Inspect every repository" in prompt
    assert "application source" in prompt
    assert "Reuse its existing scripts" in prompt
    assert "minimal changes" in prompt
    assert "map relevant existing specs/features" in prompt
    assert "`reuse unchanged`, `minimal extension`, or `no relevant coverage`" in prompt
    assert "unrelated product/platform test does not establish reusable coverage" in prompt
    assert "Only `reuse unchanged` routes directly to execution" in prompt
    assert "must propose a native Test Plan, suites, and Test Cases in Design" in prompt
    assert "explicitly asked to modify existing Test Cases" in prompt
    assert "step edits must supply the complete intended step list" in prompt
    assert "persist across invocations" in prompt
    assert "repository-profile bootstrap" in prompt
    assert "repository_profile_publish" in prompt
    assert "repos/tests" in prompt
    assert prompt.endswith("original")


def test_augment_prompt_includes_agents_only_for_test_repositories(tmp_path) -> None:
    automation_path = tmp_path / "repos" / "tests"
    application_path = tmp_path / "repos" / "app"
    automation_path.mkdir(parents=True)
    application_path.mkdir(parents=True)
    (automation_path / "AGENTS.md").write_text("# Automation rules\nReuse helpers.\n", encoding="utf-8")
    (application_path / "AGENTS.md").write_text("# Application rules\n", encoding="utf-8")
    repos = [
        agent_runner.CheckoutResult(
            repo_path=automation_path,
            repo_name="tests",
            repository_id="tests-id",
            project="Project",
            branch="main",
            default_branch="main",
            role_hint="automation",
        ),
        agent_runner.CheckoutResult(
            repo_path=application_path,
            repo_name="app",
            repository_id="app-id",
            project="Project",
            branch="main",
            default_branch="main",
            role_hint="application",
        ),
    ]

    prompt = agent_runner._augment_prompt_with_repositories("original", repos)

    assert "# Automation rules" in prompt
    assert "Reuse helpers." in prompt
    assert "# Application rules" not in prompt


def test_workspace_contract_uses_current_work_item_root_without_duplicate_prefix() -> None:
    prompt = agent_runner._augment_prompt_with_workspace_contract("original")

    assert "sandbox tools may display it as /workspace" in prompt
    assert "cwd must be workspace-relative" in prompt
    assert "never `/workspace`" in prompt
    assert "attachments/..." in prompt
    assert "artifacts/..." in prompt
    assert "Never prepend workitems/<id>/" in prompt
    assert prompt.endswith("original")


def test_coverage_candidates_survive_zero_result_search_claim() -> None:
    context = WorkItemContext(
        reference=_work_item_reference(14269),
        comments=("Existing test cases 14214–14224 cover the previous rule.",),
        relation_urls=(
            "https://dev.azure.com/org/project/_apis/wit/workItems/14276",
            "https://dev.azure.com/org/project/_apis/git/repositories/1234",
        ),
    )

    prompt = agent_runner._augment_prompt_with_coverage_candidates("original", context)

    for case_id in range(14214, 14225):
        assert str(case_id) in prompt
    assert "14276" in prompt
    assert "1234" not in prompt
    assert "candidates, not verified coverage" in prompt
    assert prompt.endswith("original")


def test_prepare_work_item_images_uses_adapter_and_overwrite() -> None:
    captured = {}

    class WorkTracking(FakeWorkTracking):
        def extract_work_item_images(self, **kwargs):
            captured.update(kwargs)
            return {"saved_count": 1, "saved": [{"name": "screen.png"}]}

    result = agent_runner.prepare_work_item_images(
        WorkTracking(), _work_item_reference(13773)
    )

    assert captured == {
        "work_item_id": "13773",
        "output_path": "attachments/images",
        "overwrite": True,
    }
    assert result["saved_count"] == 1


def test_run_prepares_images_before_starting_agent(monkeypatch, tmp_path) -> None:
    order = []
    captured_prompt = {}

    monkeypatch.setattr(agent_runner, "_agent_workspace_directory", lambda *a, **k: tmp_path)
    monkeypatch.setattr(agent_runner, "_set_work_item_agent_status", lambda *a, **k: None)
    monkeypatch.setattr(agent_runner, "activate_work_item_if_new", lambda *a, **k: None)
    monkeypatch.setattr(
        agent_runner,
        "prepare_work_item_images",
        lambda *a, **k: order.append("images") or {
            "saved_count": 1,
            "saved": [{"name": "screen.png"}],
        },
    )
    monkeypatch.setattr(agent_runner, "prepare_work_item_repositories", lambda *a, **k: [])

    async def fake_agent(
        prompt,
        agent_workspace,
        project_name,
        integrations,
        runtime_tools=None,
    ):
        order.append("agent")
        captured_prompt["value"] = prompt
        return {"events": [], "final_response": "done"}

    monkeypatch.setattr(agent_runner, "_run_agent_trace_async", fake_agent)
    monkeypatch.setattr(
        agent_runner,
        "_write_trace_artifact",
        lambda base_path, markdown, work_item_id: tmp_path / "trace.md",
    )

    agent_runner.run_agent_prompt(
        "original",
        work_item=_work_item_reference(13773),
        integration_bundle=_bundle(),
    )

    assert order == ["images", "agent"]
    assert "attachments/images" in captured_prompt["value"]
    assert "screen.png" in captured_prompt["value"]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_publish_repository_changes_commits_pushes_and_creates_linked_pr(monkeypatch, tmp_path) -> None:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    repo_path = tmp_path / "repos" / "automation"
    repo_path.parent.mkdir()
    subprocess.run(["git", "clone", str(origin), str(repo_path)], check=True, capture_output=True)
    _git(repo_path, "checkout", "-b", "main")
    _git(repo_path, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "initial")
    _git(repo_path, "push", "-u", "origin", "main")
    (repo_path / "tests").mkdir()
    (repo_path / "tests" / "story.spec.ts").write_text("test('story', () => {})\n", encoding="utf-8")
    (repo_path / ".env").write_text("TOKEN=secret\n", encoding="utf-8")
    (repo_path / "reports").mkdir()
    (repo_path / "reports" / "result.html").write_text("generated\n", encoding="utf-8")

    calls = []

    class FakeClient:
        pat = "pat"

        def pullrequest_create(self, **kwargs):
            calls.append(kwargs)
            return {"pull_request_id": 88, "web_url": "https://example.test/pr/88"}

    source_control = FakeSourceControl(client=FakeClient())

    result = agent_runner._publish_repository_changes(
        agent_runner.CheckoutResult(
            repo_path=repo_path,
            clone_url=str(origin),
            repo_name="automation",
            repository_id="repo-id",
            project="Project",
            branch="main",
            default_branch="main",
            role_hint="automation",
        ),
        work_item=_work_item_reference(),
        source_control=source_control,
    )

    assert result["status"] == "change_request_created"
    assert result["change_request_id"] == 88
    assert result["source_branch"].startswith("agent/wi-123-")
    assert result["published_paths"] == ["tests/story.spec.ts"]
    assert result["excluded_paths"] == [
        {"path": ".env", "reason": "sensitive_or_auth"},
        {"path": "reports/result.html", "reason": "run_local_artifact"},
    ]
    assert calls[0]["work_item_id"] == 123
    assert calls[0]["target_branch"] == "main"
    assert _git(origin, "show-ref", f"refs/heads/{result['source_branch']}")
    committed_paths = _git(repo_path, "show", "--pretty=format:", "--name-only", "HEAD").splitlines()
    assert committed_paths == ["tests/story.spec.ts"]
    assert (repo_path / ".env").exists()
    assert (repo_path / "reports" / "result.html").exists()


def test_publish_test_repository_profile_pushes_only_agents_without_pr(monkeypatch, tmp_path) -> None:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    repo_path = tmp_path / "repos" / "automation"
    repo_path.parent.mkdir()
    subprocess.run(["git", "clone", str(origin), str(repo_path)], check=True, capture_output=True)
    _git(repo_path, "checkout", "-b", "main")
    _git(repo_path, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "initial")
    _git(repo_path, "push", "-u", "origin", "main")
    (repo_path / "AGENTS.md").write_text("# Test repository\n\nReuse existing tests.\n", encoding="utf-8")
    (repo_path / "tests").mkdir()
    (repo_path / "tests" / "story.spec.ts").write_text("local progress\n", encoding="utf-8")

    class FakeClient:
        pat = "pat"

        def pullrequest_create(self, **kwargs):
            raise AssertionError("profile bootstrap must not create a PR")

    source_control = FakeSourceControl(client=FakeClient())
    repo = agent_runner.CheckoutResult(
        repo_path=repo_path,
        clone_url=str(origin),
        repo_name="automation",
        repository_id="repo-id",
        project="Project",
        branch="main",
        default_branch="main",
        role_hint="automation",
        work_branch=agent_runner._work_item_branch_name(_work_item_reference(), "main"),
    )

    result = agent_runner._publish_test_repository_profile(
        repo,
        work_item=_work_item_reference(),
        source_control=source_control,
    )

    assert result["status"] == "profile_published"
    assert result["published_paths"] == ["AGENTS.md"]
    assert result["change_request_created"] is False
    assert _git(origin, "show", f"{result['source_branch']}:AGENTS.md").startswith("# Test repository")
    assert "tests/story.spec.ts" not in _git(repo_path, "show", "--pretty=format:", "--name-only", "HEAD")
    assert (repo_path / "tests" / "story.spec.ts").exists()


def test_publish_test_repository_profile_rejects_non_test_repository(tmp_path) -> None:
    repo_path = tmp_path / "application"
    repo_path.mkdir()
    (repo_path / "AGENTS.md").write_text("# App\n", encoding="utf-8")

    result = agent_runner._publish_test_repository_profile(
        agent_runner.CheckoutResult(
            repo_path=repo_path,
            repo_name="application",
            repository_id="repo-id",
            project="Project",
            branch="main",
            default_branch="main",
            role_hint="application",
        ),
        work_item=_work_item_reference(),
        source_control=FakeSourceControl(),
    )

    assert result["status"] == "not_published"
    assert "only in a verified dedicated test" in result["error"]


def test_publish_test_repository_profile_does_not_update_existing_base_profile(tmp_path) -> None:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    repo_path = tmp_path / "automation"
    subprocess.run(["git", "clone", str(origin), str(repo_path)], check=True, capture_output=True)
    _git(repo_path, "checkout", "-b", "main")
    (repo_path / "AGENTS.md").write_text("# Human-owned profile\n", encoding="utf-8")
    _git(repo_path, "add", "AGENTS.md")
    _git(repo_path, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "profile")
    _git(repo_path, "push", "-u", "origin", "main")
    (repo_path / "AGENTS.md").write_text("# Agent rewrite\n", encoding="utf-8")

    result = agent_runner._publish_test_repository_profile(
        agent_runner.CheckoutResult(
            repo_path=repo_path,
            clone_url=str(origin),
            repo_name="automation",
            repository_id="repo-id",
            project="Project",
            branch="main",
            default_branch="main",
            role_hint="automation",
        ),
        work_item=_work_item_reference(),
        source_control=FakeSourceControl(),
    )

    assert result["status"] == "profile_exists_on_base"
    assert _git(origin, "show", "main:AGENTS.md") == "# Human-owned profile"


def test_publish_repository_changes_never_publishes_application_source(tmp_path) -> None:
    repo_path = tmp_path / "repos" / "application"
    repo_path.mkdir(parents=True)
    _git(repo_path, "init")
    _git(repo_path, "checkout", "-b", "main")
    _git(repo_path, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "initial")
    (repo_path / "source.py").write_text("changed = True\n", encoding="utf-8")

    result = agent_runner._publish_repository_changes(
        agent_runner.CheckoutResult(
            repo_path=repo_path,
            repo_name="application",
            repository_id="repo-id",
            project="Project",
            branch="main",
            default_branch="main",
            role_hint="application",
        ),
        work_item=_work_item_reference(),
        source_control=FakeSourceControl(),
    )

    assert result["status"] == "not_published"
    assert "outside a dedicated automation repository" in result["error"]


def test_publish_repository_changes_keeps_sensitive_only_changes_local(tmp_path) -> None:
    repo_path = tmp_path / "repos" / "automation"
    repo_path.mkdir(parents=True)
    _git(repo_path, "init")
    _git(repo_path, "checkout", "-b", "main")
    _git(
        repo_path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    (repo_path / ".env.test").write_text("TOKEN=secret\n", encoding="utf-8")

    result = agent_runner._publish_repository_changes(
        agent_runner.CheckoutResult(
            repo_path=repo_path,
            repo_name="automation",
            repository_id="repo-id",
            project="Project",
            branch="main",
            default_branch="main",
            role_hint="automation",
        ),
        work_item=_work_item_reference(),
        source_control=FakeSourceControl(),
    )

    assert result["status"] == "not_published"
    assert result["published_paths"] == []
    assert result["excluded_paths"] == [
        {"path": ".env.test", "reason": "sensitive_or_auth"}
    ]
    assert (repo_path / ".env.test").exists()


def test_repository_publication_requires_explicit_tool_invocation(monkeypatch, tmp_path) -> None:
    publish_calls = []
    repo = agent_runner.CheckoutResult(
        repo_path=tmp_path / "repos" / "automation",
        repo_name="automation",
        repository_id="repo-id",
        project="Project",
        branch="main",
        default_branch="main",
        role_hint="automation",
    )
    expected = {
        "repository": "automation",
        "status": "change_request_created",
        "change_request_id": 88,
        "change_request_url": "https://example.test/pr/88",
    }

    def fake_publish(
        selected_repo,
        *,
        work_item,
        source_control,
        include_paths=None,
        exclude_paths=None,
        change_request_mode="ready",
    ):
        publish_calls.append(
            (
                selected_repo,
                work_item,
                source_control,
                include_paths,
                exclude_paths,
                change_request_mode,
            )
        )
        return expected

    monkeypatch.setattr(agent_runner, "_publish_repository_changes", fake_publish)
    source_control = FakeSourceControl()
    tools = agent_runner._make_repository_publication_tools(
        [repo],
        work_item=_work_item_reference(),
        source_control=source_control,
    )

    assert publish_calls == []
    result = next(item for item in tools if item.name == "repository_changes_publish").invoke(
        {
            "repository_id": "repo-id",
            "include_paths_csv": "features/story.feature,src/steps.ts",
            "exclude_paths_csv": ".env,reports/result.html",
            "mode": "ready",
        }
    )
    assert result == expected
    assert publish_calls == [
        (
            repo,
            _work_item_reference(),
            source_control,
            ["features/story.feature", "src/steps.ts"],
            [".env", "reports/result.html"],
            "ready",
        )
    ]


def test_publication_tool_derives_branches_and_corrects_work_branch_as_target(tmp_path) -> None:
    repo = agent_runner.CheckoutResult(
        repo_path=tmp_path,
        repo_name="automation",
        repository_id="repo-id",
        project="Project",
        branch="autoforge-conversion",
        default_branch="main",
        role_hint="automation",
        work_branch="agent/wi-13825-01a21196",
    )
    tool = next(
        item
        for item in agent_runner._make_repository_publication_tools(
            [repo], work_item=_work_item_reference(13825), source_control=FakeSourceControl()
        )
        if item.name == "repository_changes_publish"
    )

    result = tool.invoke(
        {
            "repository_id": "repo-id",
            "target_branch": "agent/wi-13825-01a21196",
            "include_paths_csv": "features/story.feature",
        }
    )

    assert result["status"] == "invalid_target_branch"
    assert result["target_branch"] == "autoforge-conversion"
    assert result["source_branch"] == "agent/wi-13825-01a21196"
    assert result["retry_same_call"] is True
    assert result["retry_arguments"]["target_branch"] == "autoforge-conversion"


def _publication_test_repo(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    repo_path = tmp_path / "automation"
    subprocess.run(["git", "clone", str(origin), str(repo_path)], check=True, capture_output=True)
    _git(repo_path, "checkout", "-b", "main")
    _git(
        repo_path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    _git(repo_path, "push", "-u", "origin", "main")
    (repo_path / "tests").mkdir()
    (repo_path / "tests" / "story.spec.ts").write_text("focused test\n", encoding="utf-8")
    return origin, repo_path


def _publication_checkout(repo_path: Path) -> agent_runner.CheckoutResult:
    origin = repo_path.parent / "origin.git"
    return agent_runner.CheckoutResult(
        repo_path=repo_path,
        clone_url=str(origin),
        repo_name="automation",
        repository_id="repo-id",
        project="Project",
        branch="main",
        default_branch="main",
        role_hint="automation",
        work_branch=agent_runner._work_item_branch_name(_work_item_reference(), "main"),
    )


def test_publish_repository_changes_resumes_after_push_failure(monkeypatch, tmp_path) -> None:
    origin, repo_path = _publication_test_repo(tmp_path)

    class FakeClient:
        pat = "pat"

        def pullrequest_find_active(self, **kwargs):
            return None

        def pullrequest_create(self, **kwargs):
            return {"pull_request_id": 90, "web_url": "https://example.test/pr/90"}

    source_control = FakeSourceControl(client=FakeClient())
    real_git = agent_runner._git
    fail_push = {"value": True}

    def flaky_git(args, **kwargs):
        if args and args[0] == "push" and fail_push["value"]:
            fail_push["value"] = False
            raise RuntimeError("temporary push failure")
        return real_git(args, **kwargs)

    monkeypatch.setattr(agent_runner, "_git", flaky_git)
    repo = _publication_checkout(repo_path)

    first = agent_runner._publish_repository_changes(
        repo,
        work_item=_work_item_reference(),
        source_control=source_control,
        include_paths=["tests/story.spec.ts"],
    )
    second = agent_runner._publish_repository_changes(
        repo,
        work_item=_work_item_reference(),
        source_control=source_control,
        include_paths=["tests/story.spec.ts"],
    )

    assert first["status"] == "retryable_failure"
    assert first["failed_stage"] == "push"
    assert first["committed_this_call"] is True
    assert first["retry_same_call"] is True
    assert second["status"] == "change_request_created"
    assert second["committed_this_call"] is False
    assert second["published_paths"] == ["tests/story.spec.ts"]
    assert _git(origin, "show-ref", f"refs/heads/{second['source_branch']}")


def test_publish_repository_changes_resumes_after_pr_failure(monkeypatch, tmp_path) -> None:
    _, repo_path = _publication_test_repo(tmp_path)
    create_calls = []

    class FakeClient:
        pat = "pat"

        def pullrequest_find_active(self, **kwargs):
            return None

        def pullrequest_create(self, **kwargs):
            create_calls.append(kwargs)
            if len(create_calls) == 1:
                raise RuntimeError("temporary PR API failure")
            return {"pull_request_id": 91, "web_url": "https://example.test/pr/91"}

    client = FakeClient()
    source_control = FakeSourceControl(client=client)
    repo = _publication_checkout(repo_path)

    first = agent_runner._publish_repository_changes(
        repo,
        work_item=_work_item_reference(),
        source_control=source_control,
        include_paths=["tests/story.spec.ts"],
    )
    second = agent_runner._publish_repository_changes(
        repo,
        work_item=_work_item_reference(),
        source_control=source_control,
        include_paths=["tests/story.spec.ts"],
        change_request_mode="draft",
    )

    assert first["status"] == "retryable_failure"
    assert first["failed_stage"] == "find_or_create_change_request"
    assert first["branch_pushed"] is True
    assert second["status"] == "change_request_created"
    assert second["committed_this_call"] is False
    assert second["change_request_mode"] == "draft"
    assert create_calls[1]["is_draft"] is True


def test_publish_repository_changes_reuses_active_pr_and_updates_draft_mode(
    monkeypatch, tmp_path
) -> None:
    _, repo_path = _publication_test_repo(tmp_path)
    draft_updates = []

    class FakeClient:
        pat = "pat"

        def pullrequest_find_active(self, **kwargs):
            return {
                "pull_request_id": 92,
                "web_url": "https://example.test/pr/92",
                "is_draft": True,
            }

        def pullrequest_set_draft(self, **kwargs):
            draft_updates.append(kwargs)
            return {"pull_request_id": 92, "is_draft": kwargs["is_draft"]}

        def pullrequest_create(self, **kwargs):
            raise AssertionError("an active PR must be reused")

    source_control = FakeSourceControl(client=FakeClient())

    result = agent_runner._publish_repository_changes(
        _publication_checkout(repo_path),
        work_item=_work_item_reference(),
        source_control=source_control,
        include_paths=["tests/story.spec.ts"],
        change_request_mode="ready",
    )

    assert result["status"] == "change_request_updated"
    assert result["change_request_id"] == 92
    assert draft_updates == [
        {"repository_id": "repo-id", "pull_request_id": 92, "is_draft": False}
    ]


@pytest.mark.parametrize("supports_publication", [True, False])
def test_run_exposes_publication_tool_only_when_supported(
    monkeypatch, tmp_path, supports_publication
) -> None:
    repo_path = tmp_path / "repos" / "automation"
    repo_path.mkdir(parents=True)
    repo = agent_runner.CheckoutResult(
        repo_path=repo_path,
        repo_name="automation",
        repository_id="repo-id",
        project="Project",
        branch="main",
        default_branch="main",
        role_hint="automation",
    )
    created_tools = []
    publish_calls = []

    monkeypatch.setattr(agent_runner, "_agent_workspace_directory", lambda *a, **k: tmp_path)
    monkeypatch.setattr(agent_runner, "prepare_work_item_repositories", lambda *a, **k: [repo])
    monkeypatch.setattr(agent_runner, "_publish_repository_changes", lambda *a, **k: publish_calls.append(a))
    monkeypatch.setattr(agent_runner, "_set_work_item_agent_status", lambda *a, **k: None)
    monkeypatch.setattr(agent_runner, "activate_work_item_if_new", lambda *a, **k: None)

    bundle = _bundle()
    if not supports_publication:
        bundle.source_control.capabilities = frozenset({Capability.SOURCE_REPOSITORIES})

    def fake_create(
        base_path,
        project_override=None,
        runtime_tools=None,
        integration_bundle=None,
    ):
        assert integration_bundle is bundle
        created_tools.extend(runtime_tools or [])
        return FakeSupervisor()

    monkeypatch.setattr("src.agents.factory.create_supervisor_with_integrations", fake_create)
    monkeypatch.setattr(
        agent_runner,
        "_write_trace_artifact",
        lambda base_path, markdown, work_item_id: tmp_path / "trace.md",
    )

    agent_runner.run_agent_prompt(
        "execute",
        work_item=_work_item_reference(),
        integration_bundle=bundle,
    )

    assert [item.name for item in created_tools] == (
        ["repository_profile_publish", "repository_changes_publish"]
        if supports_publication else []
    )
    assert publish_calls == []
    assert repo_path.exists(), "linked repository progress must survive the run"


def test_run_agent_prompt_uses_project_specific_supervisor(monkeypatch, tmp_path) -> None:
    created = []
    bundle = _bundle()

    def fake_create(
        base_path,
        project_override=None,
        runtime_tools=None,
        integration_bundle=None,
    ):
        assert integration_bundle is bundle
        created.append((Path(base_path), project_override, runtime_tools))
        return FakeSupervisor()

    monkeypatch.setattr("src.agents.factory.create_supervisor_with_integrations", fake_create)
    monkeypatch.setattr(agent_runner, "_agent_workspace_directory", lambda *a, **k: tmp_path)
    monkeypatch.setattr(
        agent_runner,
        "_write_trace_artifact",
        lambda base_path, markdown, work_item_id: Path(tmp_path / "trace.md"),
    )

    agent_runner.run_agent_prompt(
        "prompt",
        work_item=_work_item_reference(namespace="Webhook Project"),
        integration_bundle=bundle,
    )

    assert len(created) == 1
    base, override, runtime_tools = created[0]
    assert override == "Webhook Project"
    assert runtime_tools == []
    assert base == tmp_path


def test_run_agent_prompt_logs_failures_without_raising(monkeypatch, tmp_path) -> None:
    bundle = _bundle()
    monkeypatch.setattr(
        "src.agents.factory.create_supervisor_with_integrations",
        lambda base_path, project_override=None, runtime_tools=None, integration_bundle=None: FakeSupervisor(
            fail=True
        ),
    )
    monkeypatch.setattr(
        agent_runner,
        "_write_trace_artifact",
        lambda base_path, markdown, work_item_id: tmp_path / "failed-trace.md",
    )

    agent_runner.run_agent_prompt(
        "prompt",
        base_path=tmp_path,
        work_item=_work_item_reference(),
        integration_bundle=bundle,
    )


def test_activate_work_item_if_new_delegates_to_work_tracking_adapter() -> None:
    work_tracking = FakeWorkTracking()

    agent_runner.activate_work_item_if_new(work_tracking, _work_item_reference(42))

    assert work_tracking.activated == ["42"]


def test_activate_work_item_if_new_skips_without_work_item_id() -> None:
    work_tracking = FakeWorkTracking()

    agent_runner.activate_work_item_if_new(work_tracking, None)

    assert work_tracking.activated == []


def test_run_agent_prompt_agent_status_queued_running_succeeded(monkeypatch, tmp_path) -> None:
    work_tracking = FakeWorkTracking()
    bundle = _bundle(work_tracking=work_tracking)
    monkeypatch.setattr(
        "src.agents.factory.create_supervisor_with_integrations",
        lambda base_path, project_override=None, runtime_tools=None, integration_bundle=None: FakeSupervisor(),
    )
    monkeypatch.setattr(
        agent_runner,
        "_write_trace_artifact",
        lambda base_path, markdown, work_item_id: Path(tmp_path / "trace.md"),
    )

    agent_runner.run_agent_prompt(
        "hello",
        work_item=_work_item_reference(999, namespace="P1"),
        integration_bundle=bundle,
    )

    assert work_tracking.statuses == [
        ("999", "Queued"),
        ("999", "Running"),
        ("999", "Succeeded"),
    ]


def test_run_agent_prompt_agent_status_queued_running_failed_on_agent_error(monkeypatch, tmp_path) -> None:
    work_tracking = FakeWorkTracking()
    bundle = _bundle(work_tracking=work_tracking)
    monkeypatch.setattr(
        "src.agents.factory.create_supervisor_with_integrations",
        lambda base_path, project_override=None, runtime_tools=None, integration_bundle=None: FakeSupervisor(
            fail=True
        ),
    )
    monkeypatch.setattr(
        agent_runner,
        "_write_trace_artifact",
        lambda base_path, markdown, work_item_id: Path(tmp_path / "failed-trace.md"),
    )

    agent_runner.run_agent_prompt(
        "hello",
        work_item=_work_item_reference(1001),
        integration_bundle=bundle,
    )

    assert work_tracking.statuses == [
        ("1001", "Queued"),
        ("1001", "Running"),
        ("1001", "Failed"),
    ]


def test_set_work_item_agent_status_skips_without_work_item_id() -> None:
    work_tracking = FakeWorkTracking()

    agent_runner._set_work_item_agent_status(work_tracking, None, "Failed")

    assert work_tracking.statuses == []


def test_set_work_item_agent_status_calls_work_tracking_adapter() -> None:
    work_tracking = FakeWorkTracking()

    agent_runner._set_work_item_agent_status(
        work_tracking, _work_item_reference(7), "Running"
    )

    assert work_tracking.statuses == [("7", "Running")]
