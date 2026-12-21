---
name: requirements-analysis
description: Main-supervisor method for new assignment-event requirement analysis and the single HITL checkpoint. Do not use for a continuation after a blocker is cleared.
metadata:
  role: supervisor
---
# Requirements Analysis

Use this for assignment events and for any work item that has not already had QA requirement analysis.

## Inputs To Inspect

- Work item title, description, acceptance criteria, discussion/comments, and state.
- Read any separate `acceptance_criteria` returned by `work_get`; on Azure, `body` alone is not the complete requirement.
  Other providers may keep criteria and case steps in `body`; inspect that content when separate fields are absent.
  Read relevant attachment contents with `work_attachments_download` and filesystem tools, including document/Excel
  extracts. Retain attachment names and sheet/row references, plus comment IDs and dates. Check when an input was
  added or edited before concluding an earlier run ignored it. If a read is incomplete, report that limitation
  rather than asserting the source has no requirements.
- Attachments and embedded images when they may affect scope; use `view_image` after extraction.
- The runtime pre-extracts work-item attachment and description images into `attachments/images`. Inspect only the
  relevant images with filesystem/view tools; do not call integration image extraction again or infer content from filenames.
- Linked bugs, features, test plans, test suites, test cases, and prior execution evidence.
- Existing local artifacts under the work item workspace.
- Every linked repository. Verify whether it is application source, automation, mixed, or unknown from its contents.
- For each verified automation repository, load `repository-profile`. Use an existing root `AGENTS.md`; when absent,
  delegate the bounded profile task to `test-executor`, validate its evidence-based contents, then call
  `repository_profile_publish` before completing analysis. Never create or update this file in application,
  mixed, or unknown repositories, and never rewrite an existing profile.
- For automation repositories, inspect relevant executable features/specs, steps/helpers/page objects, fixtures/data,
  tags/test IDs, configuration, and repository-native test commands.
- Compare the story and acceptance criteria with dated stakeholder comments, linked plan/case steps, local
  artifacts, and executable automation. Record the current expected value with its source and identify stale
  linked artifacts by ID/path; do not resolve genuine ambiguity by guessing.

## Analysis Output

Keep the analysis concise and decision-ready:

- Summary of requested behavior and business intent.
- Impacted applications, services, integrations, documents, batch processes, and data migrations.
- Impacted UI screens, API endpoints, business rules, data entities, and downstream effects.
- Assumptions and known defaults used.
- Risks (failure likelihood and impact), impact on users/business/data/affected systems, dependencies, ambiguities,
  and test-data needs. Propose higher-risk, higher-impact tests first without dropping lower-priority coverage.
- Requirement mismatches that affect coverage or execution, including changed thresholds, dates, states,
  messages, and transaction types; identify the source and the artifact needing correction.
- A compact requirement-to-case map: source field/comment ID/attachment name and row -> required behavior -> existing
  or proposed case and its assertion, or an explicit gap. Preserve each distinct validation, boundary and downstream
  business effect even when cases are grouped to meet a requested count. Pass the source facts and map to delegates;
  retain the reconciled map in the plan/design `summary_markdown` before publication.
- Existing automation coverage and the smallest requirement gap, with repository paths and test IDs/tags.
- One explicit coverage classification: `reuse unchanged`, `minimal extension`, or `no relevant coverage`.
- Proposed QA path determined by that classification, including the native test-management and repository artifacts to create,
  update, reuse, and execute after approval.
- One recommended next route after HITL approval.

## Coverage Classification And Required Route

Classify coverage for the exact requested product and workflow. A linked automation repository does not establish
coverage by itself. Similar terminology or coverage for another product/platform is not reusable coverage.
Search beyond linked items for useful tests and patterns. A case from another story or product may inform an
adapted design without establishing current-product coverage. Verify applicability, adapt to the current
acceptance criteria, and link relevant items through configured integrations under the existing task approval.
Before classifying, collect candidate native Test Case IDs from linked items, prior comments, focused search, and existing
artifacts. Read every candidate with `work_get` and compare its steps and expected results with the current
acceptance criteria. Check executable automation paths, tags, and commands before claiming reuse.
A zero-result text search never disproves specific known case IDs. If candidate cases cannot be read, report
coverage as unverified with the missing IDs and access error instead of asserting reuse or absence.
Missing optional candidate details do not block independent planning/design from the current requirements.
Prior comments can describe rejected candidates or adaptation references. Preserve that context and reuse
existing findings; read an already assessed case again only for new information or a concrete adaptation need.

- `reuse unchanged`: mapped native cases and executable automation already cover the requirement. Propose direct
  execution after approval; do not create replacement plan/design artifacts.
- `minimal extension`: existing coverage is relevant but misses one or more acceptance behaviors. Propose a targeted
  native Test Case/design delta tied to selected plan/suite and case IDs plus exact repository paths, scenario tags/IDs,
  helpers, data keys, and commands. After approval, publish the delta before minimal automation changes and execution.
- `no relevant coverage`: no mapped executable coverage exists for the requested behavior, even if the repository has
  unrelated tests. The assignment comment must propose creating and natively publishing a native Test Plan, suites, and
  Test Cases in `Design`. After approval, route through `test-planner` -> `test-designer` -> native test-management publication to create/publish the Test Plan and Test Cases in `Design` state, post the summary comment to the work item, and wait for approval. Do not proceed to live test execution without an explicit execution instruction or separate execution approval. Do not jump directly to automation implementation or execution.

At assignment time, propose these post-approval artifacts and ask once; do not create them before the HITL checkpoint.

## Explicit Existing Test-Case Changes

When the stakeholder explicitly requests changes to existing native Test Cases:

- Identify the exact case IDs and requested fields or steps. Do not select by title similarity or guess IDs.
- Propose updating those cases rather than creating replacements; do not create a new plan unless requested or needed
  for the cases' intended structure.
- After approval, read the authoritative cases and preserve unspecified content. A step update is a full-list
  replacement, so the designer must return the complete intended steps with `external_test_case_id` set to the verified ID.
- Inspect the returned `steps` action/expected pairs. If `steps_complete` is false, report `steps_warning` and do not
  replace that case's step list or claim verified reuse; continue independent work using readable requirements.
- Use `test_case_update` for a direct selected-case edit or publish the targeted designer artifact, which updates
  cases carrying `external_test_case_id`. Keep an updated but unvalidated case in `Design` until execution proves it passes.

## HITL Checkpoint

- Requirement analysis is the only mandatory human-in-the-loop checkpoint.
- Ask for approval once before creating or changing plan/design/execution artifacts.
- If the stakeholder already approved or explicitly asked to proceed, do not ask again.
- A prior `BLOCKED`/`PARTIAL` execution result, execution evidence, or automation change proves that the workflow
  already passed its checkpoint. When a later comment says its environment/access/runtime/data/tooling blocker is
  cleared, treat that as direction to resume execution; do not repeat this skill or ask for approval again.
- If inputs are incomplete, still provide a best-effort analysis with assumptions and one focused question only when it blocks the next route.

## Work-Item Update

Load `platform-reporting` before posting. Format the work-item comment for the selected provider and include:

- Status label: `Updated` for analysis-only or `Planned` when proposing the QA path.
- Short summary of the requirement.
- Work item impact analysis.
- Coverage classification and its required route: direct reuse, a targeted existing-case/design delta, or a proposed
  native Test Plan with suites and Test Cases in `Design` when no relevant coverage exists.
- For an explicit existing-case edit, the selected case IDs and exact requested delta.
- Effort or complexity estimate: `small`, `medium`, or `large`.
- One approval request for the next step.
