---
name: execution-governance
description: Main-supervisor governance for execution delegation, linked-repository handling, budgets, stop criteria, partial results, and tool-efficient workflows. Use before delegating to test-executor, handling executor failures, or deciding what to do with test changes in linked repositories.
---

# Execution Governance

Use this when routing execution or interpreting executor output.

## Resume After A Cleared Blocker

When a comment reports that a previously identified environment, network, credential, access, runtime, dependency,
test-data, or tooling blocker is fixed, the comment is a continuation signal and authorization to retry the pending
execution. It does not need to repeat "execute", "test", or "proceed".

- Reuse the prior coverage map, native case ledger, execution artifacts, and persisted repository checkout.
- Inspect only changed state needed for the retry. Do not rerun requirements analysis or broad repository discovery.
- Route to `test-executor` in the same supervisor run. Start the handoff with the prior blocker, the reported change,
  and a bounded preflight that verifies it before continuing the original repository-native command/workflow.
- Do not post a preliminary `Planned` comment or ask for another HITL approval. Post only the actual resumed outcome
  after execution, or a new concrete blocker after the attempt.
- Continue through completion reconciliation and the separate agent-driven publication decision.

## Delegation Contract

Every executor handoff includes:

- Objective.
- Known context and assumptions.
- Environment or sandbox defaults when applicable.
- Constraints and allowed tools.
- Budget class and stop criteria.
- Return criteria: `PASS`, `FAIL`, `BLOCKED`, or `PARTIAL`.
- Expected artifact/evidence path.
- Last verified record/job ID and screen, completed preconditions, current failure premise, and next action when
  resuming a prior UI run. Preserve this checkpoint so a retry does not recreate records or rediscover known paths.
- native case ledger when cases exist: test-case ID to repository scenario/tag/check mapping. Require per-case outcomes
  so the supervisor can reconcile `Design` to `Ready` without guessing.
- Retain the full planned case list, with requirement mapping, risk, impact, rationale, and execution order.
  Use High/Medium/Low or Unassessed; missing evidence is not Low. If a higher-priority case is blocked, continue
  independent cases. Prioritization changes order, not scope; record reasons for any cases left unexecuted.
- Include each case's actual preconditions, expected result, and expected-value source, not just its title.
  Reconcile changed story criteria and dated stakeholder comments with linked plans, cases, and automation;
  name any stale threshold, state, message, or transaction expectation before execution.
  Distinguish required business state from an assumed setup route. 


If the executor reports only login/access success for a business-flow validation, continue the same task with
the known session, focused discovery of the missing step, and reasonable sandbox data.
"Missing submission path/data" needs evidence of the actual screens and routes checked.

Budget classes:

- `small`: known path, one focused check.
- `medium`: one unknown screen, data dependency, or locator discovery step.
- `large`: multi-screen flow, unclear data setup, login uncertainty, or more than one independent check.

## Strategy Selection

The supervisor should guide the executor with an explicit strategy, not only a budget.

Choose one primary strategy for the next handoff:

- `repository-reuse`: map and run existing repository automation, extending it minimally only for a confirmed gap.
- `artifact-first`: inspect existing plans, cases, screenshots, traces, workflow notes, or prior execution artifacts before live actions.
- `access-setup`: establish environment access, login/session reuse, dependency install, or minimal harness creation.
- `workflow-discovery`: answer a specific missing UI or API path/precondition question using existing evidence
  first and a focused live probe if needed. Use `explore-ui` only for a separate, genuinely uncharted capability;
  a workflow-map file is optional. Discovery alone is not a case result.
- `scripted-validation`: write or update the smallest runnable spec/check for the target assertion and collect durable evidence.
- `data-setup`: create or infer the minimum viable data state through API, fixtures, or reasonable sandbox-safe synthetic data.
- `blocker-proof`: capture the shortest reproducible proof for an auth, environment, product, or data blocker and stop.

## Linked Repositories

- Include every linked repository path, branch, repository ID, and role hint in the executor handoff, and require content-based role verification.
- For a dedicated automation repository, include its root `AGENTS.md` path and constraints in the handoff and require
  the executor to read it before editing. If it is missing during initial requirements analysis, complete the
  `repository-profile` bootstrap first. Do not regenerate or update an existing profile.
- Use application source read-only to recover behavior, contracts, routes, identifiers, fixtures, and test IDs.
- In a dedicated automation repository, reuse its framework, scripts, helpers, and conventions before adding anything. Permit only the smallest work-item-specific change and the narrowest relevant validation command.
- Before planner, designer, or executor delegation, build a compact coverage map for each relevant automation
  repository: executable feature/spec paths, matching steps/helpers/page objects, fixture/data keys, tags/test IDs,
  configuration, and repository-native commands. State `reuse unchanged`, `minimal extension`, or `no relevant coverage`.
- Route `reuse unchanged` and `minimal extension` directly to the executor after the required HITL approval.
  Do not require a newly generated plan/design as an execution prerequisite.
- Invoke planner/designer only for an explicitly requested test-management deliverable, a targeted update to an
  existing native artifact, or the absence of reusable automation. When invoked with automation, require a delta artifact
  tied to existing paths/IDs/commands rather than new manual cases or a parallel framework.
- Require the executor to report checks and dirty/unchanged status per repository, separating
  `publishable_source_changes` from `run_local_exclusions` such as `.env`, auth state, generated reports,
  screenshots, traces, and caches. Have it direct new run-local output to the work-item root and move
  only files it created there if a test tool wrote them into a checkout. Preserve pre-existing unknown files.
  The executor must not branch, commit, push, or create a change request.
- After execution, load `platform-reporting` and complete the mandatory publication gate. When a verified automation
  repository has reviewable work-item-owned source/test changes, publish them before the final work-item update even when
  execution is `FAIL`, `BLOCKED`, or `PARTIAL`. Use a draft change request when validation is blocked or partial, then reuse that
  change request for follow-up commits. No change request is required when there is no publishable change, the stakeholder explicitly
  prohibited publication, or the guarded publisher fails after its corrected retry. Never infer ownership from a
  dirty workspace, and never include run-local, generated, sensitive, known-incorrect, or irrelevant changes.

When delegating, name the selected strategy directly in the handoff and state what should cause the next
strategy change.

## Strategy Changes

Use strategy changes to prevent repeated low-value retries:

- `artifact-first` -> `access-setup` when no existing artifact answers the next execution question.
- `access-setup` -> `scripted-validation` when the path is known; otherwise answer the missing path question
  inline or with focused `workflow-discovery` and then continue to validation.
- `workflow-discovery` -> `scripted-validation` once the path, locators, or API shape is understood.
- `workflow-discovery` -> `data-setup` when the path is known but the required record/test state is missing.
- `scripted-validation` -> `blocker-proof` when the failure is clear and additional retries would repeat the same evidence.
- `data-setup` -> `scripted-validation` once the required state exists.
- Cleared environment/runtime/network blocker -> resume with a bounded `access-setup` preflight, then move directly
  to the pending `repository-reuse` or `scripted-validation` action when the preflight passes.

For business-flow work, login success is a precondition for the target validation, not a final result.

## Supervisor Self-Healing Loop

The supervisor owns completion; an ephemeral executor or subagent return is evidence, not the final routing decision.

1. Inspect prior artifacts and repository-native coverage, then delegate a bounded preflight plus the narrowest check.
2. If the delegate returns `BLOCKED`, `PARTIAL`, a manual plan, or incomplete evidence, inspect its command, cwd,
   selector, environment assumptions, current URL/screenshot/error context, and changed files. After a code-changing
   rerun fails, identify the most specific failing file, symbol, and line and inspect the diff. Verify that the changed
   symbol affects that call path or a proven dependency; a delegate summary is not proof.
3. If the diff does not address the failing path, reject the conclusion and hand back the exact file/symbol/line,
   observed value, expected invariant, and focused rerun command.
4. Choose the exact correction and re-delegate with a changed strategy, bounded objective, and stop criteria, or have
   the executor supervisor continue directly with its shell. Do not forward the delegate's blocker unchanged.
5. Discovery and diagnosis do not consume the required implementation-plus-focused-rerun attempt after a locally
   actionable root cause is established. Reassess after repeated changed-strategy attempts; continue when a
   concrete untried recovery action remains. Never repeat the same failed command or handoff unchanged.
6. Continue through focused validation, evidence capture, case reconciliation, and mandatory publication of any
   reviewable work-item-owned automation source/test changes.

Recoverable execution issues include wrong paths/cwd/selectors/tool arguments/branch roles/environment aliases,
missing installable dependencies or browser binaries, locator/navigation/test-code failures, missing pre-existing
tests, and dirty run-local evidence. A verified product assertion mismatch is `FAIL`, not `BLOCKED`.

A known expected value, editable failing source location, and available targeted command are sufficient to continue
locally. Do not ask the stakeholder for information already established by artifacts, source, configuration,
screenshots, or runtime evidence.

A true `BLOCKED` result requires unavailable external state or authority after the bounded recovery attempts: the
sandbox cannot start, configured authentication/authorization is rejected, the target service is unreachable, a
required external permission is absent, or a necessary business decision/data state cannot be inferred or created
safely. "The subagent could not complete it" is never sufficient blocker evidence.

## Subagent Use

- Split `medium` or `large` work only when independent slices reduce context or tool churn; preserve a single
  executor's browser/session state for a coherent flow.
- If splitting is useful, give each executor subagent an independent slice: one screen, locator set,
  blocker proof, or API surface. Do not split a stateful browser journey between workers.
- Do not use a subagent as an unbounded worker. Require a concise map, evidence paths, blocker proof, and next validation step.
- Do not retry the same delegation unchanged. Retry only with a changed strategy, scope, data, or tooling.

## Handoff Templates

Prefer concise, strategy-led handoffs such as:

- "Strategy: `workflow-discovery`. Objective: identify the missing submission entry path after login. Return the observed screen, stable locator, evidence, and next validation step."
- "Strategy: `data-setup`. Objective: create the minimum sandbox-safe data needed for the target rule. Budget: medium. Return assumptions, created data shape, evidence, and handoff-ready validation steps."
- "Strategy: `scripted-validation`. Objective: assert the target rule using the documented expected value. Budget: small. Return PASS/FAIL/PARTIAL with spec path and screenshot/trace evidence."

## Stop Criteria

Stop or request `PARTIAL` when:

- Auth or app access is blocked after applicable sandbox defaults and focused recovery have been tried.
- A required screen/field/API remains unavailable after checking current state, validation errors, and
  applicable alternate routes, with no untried recovery action.
- The same URL/title/screen/action repeats without progress or a changed hypothesis.
- The delegated check has a concrete pass/fail result with evidence; reconcile and continue remaining in-scope cases.
- The next step needs human input after the single required HITL checkpoint.

## Completion Reconciliation

After the executor returns, do not finish with only a work-item comment:

1. Load `platform-reporting` and classify each mapped case as `PASS`, `FAIL`, `BLOCKED`, `PARTIAL`, skipped, or unexecuted.
   Use `FAIL` only when trustworthy execution reached the acceptance assertion and observed a product/business
   mismatch. Authentication, navigation, setup, configuration, locator, and automation-code failures before that
   assertion are `BLOCKED`, `PARTIAL`, or unexecuted according to the evidence.
   Require one ledger entry per in-scope case, including the attempted assertion or specific unmet dependency.
   A shared setup failure blocks only cases that need that setup; continue independent checks. Reconcile totals
   against the requested case list instead of turning a single navigation failure into "all cases blocked".
2. Use `test_case_record_outcome` for executed cases when possible. The agent supplies the case-specific outcome,
   evidence, comment, and run/plan context; only `Passed` cases are promoted from `Design` to `Ready`.
3. Publish result context for each genuinely executed case. Follow the publisher's returned run state: do not append
   unrelated cases to a completed run or retry a failed create through another publishing tool without inspecting it.
4. For a confirmed application/business-logic failure, create or reuse a child bug and link the test result when
   available. Do not create product bugs for automation, data, access, or environment failures.
5. Compose the final HTML update from the reconciled native IDs, outcomes, evidence, bug/change-request decisions, and any
   qualified fallback, including the `platform-reporting` coverage matrix for all planned cases.
   Never substitute raw planner/designer JSON for native publication.
6. If reviewable work-item-owned automation source/test changes exist, publish or update their work-item change request before
   the final comment. A blocked or partial outcome requires a draft change request, not omission of the publication step.

## Tool Efficiency

- Prefer repository-native automation over generated plans, manual cases, raw selectors, or new harnesses.
- Prefer existing artifacts before live tools.
- Batch reads/searches where possible.
- Move from exploratory CLI to scripted validation as soon as the path is known.
- Treat `PARTIAL` as intermediate QA evidence. Continue from the last verified state when an actionable
  next step remains; publish an unresolved limitation only after focused recovery is exhausted.
