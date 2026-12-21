from __future__ import annotations

from pathlib import Path

from src.agents.prompts import (
    DESIGNER_PROMPT,
    EXECUTOR_SUPERVISOR_PROMPT,
    MAIN_SUPERVISOR_PROMPT,
    PLANNER_PROMPT,
)


def test_supervisor_routes_by_exact_requirement_coverage() -> None:
    assert "Coverage classification" in MAIN_SUPERVISOR_PROMPT
    assert "`reuse unchanged`" in MAIN_SUPERVISOR_PROMPT
    assert "`minimal extension`" in MAIN_SUPERVISOR_PROMPT
    assert "`no relevant coverage`" in MAIN_SUPERVISOR_PROMPT
    assert "unrelated product, platform, or same-named business operation" in MAIN_SUPERVISOR_PROMPT
    assert "route directly to\n    `test-executor`" in MAIN_SUPERVISOR_PROMPT
    assert "the approval request must propose creating and natively publishing a native Test Plan" in MAIN_SUPERVISOR_PROMPT
    assert "Do not skip from requirement analysis" in MAIN_SUPERVISOR_PROMPT


def test_supervisor_can_update_explicitly_selected_existing_test_cases() -> None:
    assert "Explicit existing-case update" in MAIN_SUPERVISOR_PROMPT
    assert "use\n  `test_case_update` or a designer artifact carrying `external_test_case_id`" in MAIN_SUPERVISOR_PROMPT
    assert "Updating steps replaces the complete step" in MAIN_SUPERVISOR_PROMPT
    assert "Never guess a case ID, silently create a duplicate" in MAIN_SUPERVISOR_PROMPT
    assert "authoritative contents" in DESIGNER_PROMPT
    assert "never select an existing case by title similarity alone" in DESIGNER_PROMPT


def test_requirements_analysis_bootstraps_test_repository_profile_only_when_missing() -> None:
    assert "load `repository-profile`" in MAIN_SUPERVISOR_PROMPT
    assert "repository_profile_publish" in MAIN_SUPERVISOR_PROMPT
    assert "Never\n  create this file in application, mixed, or unknown repositories" in MAIN_SUPERVISOR_PROMPT
    assert "do not ask agents to update it" in MAIN_SUPERVISOR_PROMPT
    assert "When delegated a `repository-profile` task" in EXECUTOR_SUPERVISOR_PROMPT


def test_publication_decision_separates_source_changes_from_run_local_files() -> None:
    assert "their presence\n  is not a reason to withhold" in MAIN_SUPERVISOR_PROMPT
    assert "publishable_source_changes" in EXECUTOR_SUPERVISOR_PROMPT
    assert "run_local_exclusions" in EXECUTOR_SUPERVISOR_PROMPT
    assert "Remove literal run credentials" in EXECUTOR_SUPERVISOR_PROMPT
    assert "Do not ask for a second publication approval" in MAIN_SUPERVISOR_PROMPT
    assert "On `retryable_failure` or `invalid_target_branch`" in MAIN_SUPERVISOR_PROMPT
    assert "must be published to the guarded work-item branch and its change request" in MAIN_SUPERVISOR_PROMPT
    assert "including `FAIL`,\n  `BLOCKED`, and `PARTIAL` outcomes" in MAIN_SUPERVISOR_PROMPT
    assert "reuse the active work-item change request and add commits" in MAIN_SUPERVISOR_PROMPT


def test_supervisors_self_heal_delegate_failures_before_accepting_a_true_blocker() -> None:
    assert "Run execution as a completion loop" in MAIN_SUPERVISOR_PROMPT
    assert "Treat delegate output as evidence, not a final decision" in MAIN_SUPERVISOR_PROMPT
    assert "most specific failing file, symbol, and line" in MAIN_SUPERVISOR_PROMPT
    assert "Discovery and diagnosis do not consume" in MAIN_SUPERVISOR_PROMPT
    assert "A true blocker requires external state or authority" in MAIN_SUPERVISOR_PROMPT
    assert "self-healing owner of ephemeral subagents" in EXECUTOR_SUPERVISOR_PROMPT
    assert "Before accepting a subagent `BLOCKED`/`PARTIAL`" in EXECUTOR_SUPERVISOR_PROMPT
    assert "A subagent summary is a claim, not proof" in EXECUTOR_SUPERVISOR_PROMPT
    assert "A verified application assertion mismatch reached by trustworthy automation is" in EXECUTOR_SUPERVISOR_PROMPT


def test_supervisor_resumes_execution_without_repeating_hitl_after_blocker_is_cleared() -> None:
    assert "Comment/mention continuation rule" in MAIN_SUPERVISOR_PROMPT
    assert "is direction to retry and continue" in MAIN_SUPERVISOR_PROMPT
    assert "Do not load `requirements-analysis`" in MAIN_SUPERVISOR_PROMPT
    assert "route to\n  `test-executor` in the same run" in MAIN_SUPERVISOR_PROMPT
    assert "instead of sending general-purpose agents through the same broad inventory" in MAIN_SUPERVISOR_PROMPT


def test_planner_and_designer_require_repository_delta_not_greenfield_cases() -> None:
    assert "coverage/delta plan" in PLANNER_PROMPT
    assert "duplicate" in PLANNER_PROMPT
    assert "source_paths" in PLANNER_PROMPT
    assert "Extend those assets minimally" in DESIGNER_PROMPT
    assert "unrelated manual cases" in DESIGNER_PROMPT
    assert "existing_automation" in DESIGNER_PROMPT


def test_supervisor_skills_match_reuse_first_routing() -> None:
    skills_root = Path(__file__).resolve().parents[1] / "skills" / "supervisor"
    requirements = (skills_root / "requirements-analysis" / "SKILL.md").read_text(encoding="utf-8")
    governance = (skills_root / "execution-governance" / "SKILL.md").read_text(encoding="utf-8")
    reporting = (skills_root / "platform-reporting" / "SKILL.md").read_text(encoding="utf-8")
    repository_profile = (skills_root.parent / "repository-profile" / "SKILL.md").read_text(encoding="utf-8")

    assert "Existing automation coverage" in requirements
    assert "Coverage Classification And Required Route" in requirements
    assert "The assignment comment must propose creating and natively publishing a native Test Plan" in requirements
    assert "Explicit Existing Test-Case Changes" in requirements
    assert "Use `test_case_update` for a direct selected-case edit" in requirements
    assert "do not repeat this skill or ask for approval again" in requirements
    assert "Resume After A Cleared Blocker" in governance
    assert "Do not post a preliminary `Planned` comment" in governance
    assert "Route `reuse unchanged` and `minimal extension` directly to the executor" in governance
    assert "Supervisor Self-Healing Loop" in governance
    assert "identify the most specific failing file, symbol, and line and inspect the diff" in governance
    assert "Discovery and diagnosis do not consume" in governance
    assert 'Use `mode="draft"`' in reporting
    assert "A draft change request is the durable" in reporting
    assert "pushes a follow-up commit" in reporting
    assert "Treat `retryable_failure` and `invalid_target_branch` as self-healing tool results" in reporting
    assert "Do not create plan/design artifacts merely to satisfy this gate" in reporting
    assert "Do not post `Planned` for a resumed execution" in reporting
    assert "dedicated test or automation repository" in repository_profile
    assert "Do not ask the agent to rewrite" in repository_profile
    assert "work-item coverage map separate" in repository_profile
    assert "repository_profile_publish" in repository_profile


def test_platform_reporting_skill_enforces_native_lifecycle_and_child_bugs() -> None:
    skills_root = Path(__file__).resolve().parents[1] / "skills" / "supervisor"
    reporting = (skills_root / "platform-reporting" / "SKILL.md").read_text(encoding="utf-8")
    governance = (skills_root / "execution-governance" / "SKILL.md").read_text(encoding="utf-8")

    assert "planner/designer JSON as an intermediate handoff" in reporting
    assert "test_plan_publish_artifact" in reporting
    assert 'test_cases_publish_artifact(..., state="Design")' in reporting
    assert "prefer `test_case_record_outcome`" in reporting
    assert "Keep `FAIL`, `BLOCKED`, `PARTIAL`, skipped, or unexecuted cases in `Design`" in reporting
    assert "Record `FAIL` only when trustworthy execution reaches" in reporting
    assert "Use `defect_create_child`" in reporting
    assert "parent_work_item_id" in reporting
    assert all(provider not in reporting for provider in ("Azure DevOps", "Jira", "GitHub"))
    assert "For an explicitly requested existing Test Case change" in reporting
    assert "A step update replaces the full step list" in reporting
    assert "Use `work_search` only when a focused" in reporting
    assert "Do not mechanically close, activate, reassign, or reprioritize" in reporting
    assert "Do not add generic" in reporting
    assert "Decide publication at path level" in reporting
    assert "include_paths_csv" in reporting
    assert "mandatory before the final work-item update" in reporting
    assert "Their presence does not justify" in reporting
    assert "Do not upload or attach raw planner/designer JSON when native publication succeeded" in reporting
    assert "Completion Reconciliation" in governance
    assert "Never substitute raw planner/designer JSON for native publication" in governance
