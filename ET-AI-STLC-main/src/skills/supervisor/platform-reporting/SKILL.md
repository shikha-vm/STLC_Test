---
name: platform-reporting
description: Enforce the native test-management QA lifecycle for the main supervisor across configured providers, including plan and suite publication, test-case Design to Ready transitions, execution results, child bug creation, comments, evidence fallbacks, coverage summary reports, and repository change-request decisions. Use before publishing planner/designer output, reconciling executor results, attaching artifacts, reporting status, or handling an application defect.
---
# Platform Reporting

Use this for work-item comments, attachments, status updates, test-management publishing, and repository change requests.

## Comment Rules

- Format comments and inline media for the selected work-tracking adapter, using its prompt context and tool guidance.
- Use one short heading and at most 5 bullets or 120 words for normal updates; the coverage matrix is exempt.
- Every execution-oriented comment starts with one status label: `Executed`, `Blocked`, `Planned`, or `Updated`.
- Do not post `Planned` for a resumed execution after a stakeholder clears a prior blocker. Attempt the retry first,
  then post the evidence-based `Executed` or new `Blocked` outcome.
- Do not mention local workspace paths, machine-specific directories, or internal routing details.
- Reference external entities by IDs, titles, URLs, suite names, plan names, attachment names, and counts.
- If an image is already uploaded to the work tracker and you know its attachment URL, you may reference it inline
  in the selected provider's supported format when that improves evidence clarity.
  Keep it compact: one or two important images, meaningful `alt` text, and a short caption or sentence. If the URL is
  unavailable or inline rendering is uncertain, attach the image to the work item and reference it by attachment name instead.

## Native Test-Management Gate

When test management is explicitly disabled, use only the configured work adapter's supported issue mapping
for plans, suites, cases, outcomes and evidence. Reuse external IDs and preserve complete steps and assertions.
Do not call absent test tools or claim native test runs exist. Apply the same approval, evidence and
Design-to-Ready rules; use the qualified JSON fallback when no supported mapping is available.

Treat planner/designer JSON as an intermediate handoff, never the completed test-management deliverable. When native
test-management tools are enabled and planning or design is part of the approved flow:

1. Reconcile the current story and dated stakeholder comments with linked plans/cases, local artifacts, and
   automation expectations. Record the current expected value and source, identify stale artifact IDs/paths, and
   apply clear later directions to the authorized target artifacts before publishing or executing. Ask only if
   the intended requirement remains ambiguous after reading the discussion.
2. Inspect linked plans/cases and call `test_plan_list` before creating anything. Reuse known IDs and update
   existing entities when they match; do not duplicate a plan, suite, or case on retries.
   Use `work_search` only when a focused title/type search is needed to rule out a duplicate case or bug;
   do not perform broad inventory searches on every run.
   When deliberately updating existing entities, carry the selected `external_plan_id`, `external_suite_id`, and
   `external_test_case_id` through the planner/designer artifact so the native publisher updates rather than guesses.
3. Publish the planner artifact through native plan/suite tools. Use `test_plan_publish_artifact` for a new
   structure or targeted `test_plan_update` / `test_suite_update` / `test_suite_create` calls for an
   existing structure. Record the returned plan and suite IDs.
4. Publish the designer artifact into the selected native plan/suite. Use
   `test_cases_publish_artifact(..., state="Design")` for missing cases and `test_case_update` for
   known case IDs. Add cases to the intended suite and link them to the originating work item.
   When concrete navigation is requested, defer cases whose page sequence/actions are still unknown; generic
   discovery instructions are not a completed route. Publish independent supported cases and name the deferred gaps.
5. Verify that native calls returned plan, suite, and test-case IDs before reporting planning/design complete.

For an explicitly requested existing Test Case change, read and deliberately select the authoritative case ID before
editing. Use `test_case_update` for a direct edit or carry `external_test_case_id` in the designer artifact so the
publisher updates instead of creates. A step update replaces the full step list: preserve all intended existing steps
and apply the requested delta. Preserve omitted fields, keep the case in `Design` until validated, and never infer the
target case from title similarity or silently create a replacement.

Do not create plan/design artifacts merely to satisfy this gate when the reuse-first workflow correctly skips those
stages. Native publication is mandatory for the supported portion of planner/designer output.

## JSON Fallback Gate

- Do not upload or attach raw planner/designer JSON when native publication succeeded or has not been attempted.
- Use JSON attachment only when a required native tool is unavailable, access is denied, a required native ID cannot
  be resolved after inspection, or one corrected retry still fails.
- For a path/schema error, repair the same artifact and retry the native operation once before falling back.
- For an ambiguous timeout on a create call, inspect the configured test-management system for the created entity before any retry.
- On fallback, attach the JSON once, post the exact native failure in the work-item update, and do not claim that an external
  plan, suite, or case was created.

## Test-Case Lifecycle

- Create every new test case in `Design`; keep an updated but unvalidated case in `Design`.
- Maintain a case ledger from design through execution: external test-case ID, source scenario/tag, execution check,
  outcome, evidence, and test result/run IDs when published.
- After execution, prefer `test_case_record_outcome` (or `test_result_publish`) for each executed case: the agent chooses the case, outcome,
  run/plan context, comment, and evidence; the tool publishes the result and promotes only `Passed` cases to `Ready`.
  Use separate `test_result_publish` / `test_case_update` calls only when the combined tool does not fit.
  An overall run pass is insufficient when individual case coverage is unknown.
- Keep `FAIL`, `BLOCKED`, `PARTIAL`, skipped, or unexecuted cases in `Design`. Never promote them in bulk.
- Record `FAIL` only when trustworthy execution reaches the case's acceptance assertion and observes a product or
  business-behavior mismatch. Authentication, navigation, setup, configuration, locator, and automation-code failures
  before the assertion are `BLOCKED`, `PARTIAL`, or unexecuted according to what was actually reached.
- Report case-specific unmet dependencies for unexecuted cases. A setup probe is not an execution of every case in
  the plan; independent document/data checks can remain actionable even when a UI route fails.
- If a result publisher needs a test point, use the case/plan identity and select from returned candidate IDs on
  ambiguity; do not invent point IDs or create suites merely to publish a result. Reuse only an explicitly supplied
  open run whose lifecycle is managed by the caller, never a completed run. Preserve returned run/result IDs even
  when evidence upload warns.
- A publication failure is separate from the test outcome. Inspect the reported run before retrying, especially
  after a timeout; switching from `test_case_record_outcome` to `test_result_publish` repeats the same write path.
  Report the actual tool error or warning rather than assuming unavailable metadata means the platform has none.

## Application Defects

When execution demonstrates an application/business-logic defect rather than an automation or environment issue:

1. Inspect already linked bugs and reuse/comment on an existing matching defect instead of duplicating it.
2. Use `defect_create_child` with the agent's own title, description, priority, tags, and assignment choices. Include
   concise repro steps, expected versus actual behavior, environment/data, affected case IDs, and evidence references.
   Pass the originating item as `parent_work_item_id`; the canonical tool creates and links a native defect.
   Supply priority from the observed impact and use a context override only when justified. If creation succeeds
   but linking fails, inspect the created defect before retrying to avoid a duplicate.
   When defect approval is configured, present proposed defects together with repro steps, expected/actual behavior,
   severity and evidence, and ask a configured reviewer for approval in natural language. One approval can cover
   the whole batch regardless of size; do not request separate approvals per defect. A structured LLM review reads the
   current work-item comments to determine whether each proposed defect is covered, rejected, or needs approval.
   `defect_approval_required` or `defect_approval_rejected` means no defect was created. Explain the returned reason
   and ask for a clear approval or revision of the affected batch. No special command or approval ID is needed.
   Approval for tests or test-case creation is separate from defect approval; this gate applies only to defects.
   Pending defect approval does not block authorized test execution, evidence upload or test-result publication;
   report the observed failures and the proposed defects awaiting approval separately.
   If a creation was already attempted, inspect its result and existing defects instead of blindly creating again.
3. If an external run/result exists, call `test_result_link_defect(run_id=<run_id>, result_id=<result_id>, bug_id=<bug_id>)`.
4. Keep the failed case in `Design` and include the bug ID/link in the dynamic execution comment.

Do not create a product bug for test-code failures, locator drift, credentials, infrastructure, unavailable test data,
or an unconfirmed suspicion. Report those as automation/environment blockers instead.

## Human-Judgment Work-Item Updates

- Use `work_update` only when the observed outcome and known team workflow justify changing state,
  assignee, or priority. Keep the parent work item open for stakeholder review. Do not mechanically close, activate, reassign, or reprioritize an item after every run.
- Use `work_tags_add` only for durable, useful classification chosen from the work context. Do not add generic
  processing tags such as `agent-run`, `processed`, or `tested` merely to show activity.
- Use `work_link` for meaningful `related`, `tests`, `tested_by`, parent, or child relationships that are not
  already created by a higher-level tool. Do not create redundant relation links.
- Write comments dynamically from the actual decisions and evidence. Tool outputs supply IDs and URLs, not prose.

## Evidence Rules

- For UI executions mapped to native test cases, capture a Playwright `video.webm` for every test across
  providers and attach each video to its mapped case. Use failure-only retention only when requested.
- Attach useful execution evidence: mapped videos, screenshots, traces, error-context text, PDFs, concise
  result JSON, and trace markdown. Pass video/evidence paths through `test_result_publish` or
  `test_case_record_outcome` using `attachment_paths_csv`. Do not attach a video when its case mapping is uncertain.
- Attach execution evidence independently of the JSON fallback rule; raw plan/design JSON is not execution evidence.
- If the selected provider exposes no attachment-upload tool, report the evidence filename and concise result in the
  work-item comment; do not invent an attachment URL or claim the local file was uploaded.

## Test Coverage Matrix

When reporting execution, including blocked or partial runs, reconcile the full planned case list with
case-specific evidence. Include planned cases that were not selected or attempted; do not report only returned checks.
- Adapt the layout to the selected adapter's formatting guidance and supported capabilities. Prefer native tables;
  if tables are unsupported or unreliable, use clear headings and labeled case entries or a linked report.
  Preserve the same coverage information without assuming a universal table syntax.
- State the run/scope and summarize planned, executed, unexecuted/incomplete, passed, failed, and execution coverage.
  For each case include requirement/AC mapping, ID/title, risk, impact, brief rationale, execution status, outcome,
  and evidence or the reason it remains unexecuted with its next action.
- Planned is the complete baseline, not a third execution status. Executed = Passed + Failed;
  Planned = Executed + Unexecuted/incomplete. Execution coverage = Executed / Planned.
  BLOCKED, PARTIAL, SKIPPED, and NOT RUN remain unexecuted/incomplete; show partial attempts without claiming completion.
  Count each case once using its latest evidenced outcome in the stated scope; retain prior attempts as evidence.
  List extra cases discovered during execution separately from baseline totals. Use N/A when planned count is zero or unknown.
- Sort by risk then impact; keep lower-priority and unassessed cases visible. Flag unresolved high-risk/high-impact
  cases and unmapped acceptance criteria. Risk/impact reflect the assessment, not an invented score or the test outcome.
- Include every planned case. If the matrix exceeds comment limits, split it into labeled continuations or attach a
  complete report and link it beside the inline totals; never silently truncate or invent an upload URL.
- Execution coverage is not pass rate or proof of requirement coverage. Claim requirement coverage only from mapped
  assertions, and statement/branch/line coverage only from a programmatic report; otherwise state it was not measured.

## Repository Publication Decision

- Treat executor changes as evidence, not an instruction to publish. A dirty workspace alone does not identify
  work-item-owned changes. After the single required HITL approval authorizes execution, publishing necessary,
  minimal, reviewable work-item-owned automation source/test changes through the guarded work-item branch and change request is
  mandatory before the final work-item update, including for `FAIL`, `BLOCKED`, and `PARTIAL`, unless the stakeholder
  explicitly prohibits publication; do not ask for a second publication approval. No change request is required when there is no
  publishable source/test change.
- Publish only from a verified automation repository. The selected changes must be necessary, minimal, relevant to
  the work item, and coherent enough for review. A blocked or partial execution result does not waive publication.
  Correct or exclude known-incorrect and irrelevant patches rather than publishing them to satisfy the requirement.
- Do not publish application, mixed, or unknown repositories. Do not use the publication tool merely to discover whether a repository is dirty; use the executor's repository-by-repository report.
- Decide publication at path level. Temporary `.env`/credential/auth-state files, caches, and generated reports,
  screenshots, traces, or result artifacts belong in the work-item artifact root and must never be staged.
  Their presence in an existing checkout requires an ownership-aware cleanup report, not publication.
  Their presence does not justify
  withholding necessary validated feature/spec/step/helper/config source changes.
- Before publication, ensure selected source/test files contain no run-local credentials or secret literals; use the
  repository's established environment/configuration pattern instead. Evidence remains attached/reported separately.
- When publishable changes exist, call `repository_changes_publish` with the exact linked repository ID and
  reviewed source/test paths in `include_paths_csv` when the workspace contains mixed changes. Omit `target_branch`
  unless validating the linked target; never pass the work-item source branch as the target. Use `mode="ready"` when
  the automation itself is fully validated, including when it reliably exposes a product failure. Use `mode="draft"`
  for `BLOCKED` or `PARTIAL`, when full validation is unavailable, or when explicitly asked. A draft change request is the durable
  continuation point for blocked work; on every follow-up run, invoke the publisher with new or updated reviewed paths
  so it reuses the active work-item change request, pushes a follow-up commit, and updates draft/ready state instead of creating a
  replacement change request.
  The guarded tool selects source/target branches internally, excludes sensitive/generated paths, and returns both
  `published_paths` and `excluded_paths`. Use only its returned change-request ID/URL/status and path results in reporting.
- Treat `retryable_failure` and `invalid_target_branch` as self-healing tool results. Apply the returned
  `retry_arguments` and `recovery_action`, retry once in the same supervisor run, and do not recreate already committed
  changes. Report a publication blocker only after that corrected retry fails.
- Compose the work-item update dynamically from the actual result. Include the required change-request link when publishable
  source/test changes existed. Otherwise state the concrete no-change-request reason: no publishable change, publication explicitly
  prohibited, repository not eligible, or publication failed after its corrected retry.
- If publication fails, preserve the test result, report the failure accurately, and do not imply that a change request exists.

## Status Updates

- Requirement analysis: update the work item with impact, assumptions, affected systems/screens/APIs, risks, and proposed QA path.
- Planning/design: report completion only after native plan/suite/case IDs exist, or explicitly report the qualified
  JSON fallback and native error.
- Execution: reconcile every mapped case outcome, promote only passed cases to `Ready`, create/link child bugs for
  confirmed application defects, and update the story plus result context.
- Partial execution is intermediate evidence. Continue while a concrete in-scope recovery action remains;
  when truly unresolved, report what was completed, evidence, blocker, and next action.
- Do not post a final `Blocked` comment for business-flow validation when the only concrete result
  is successful login/access plus missing path/data. Continue focused validation;
  if the route remains unavailable, report the exact screens searched and evidence.
