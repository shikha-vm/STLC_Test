---
name: explore-ui
description: Focused discovery for a genuinely uncharted UI capability or navigation question. Optional when existing automation, traces, or a focused validation run can answer the question.
# allowed-tools: []
metadata:
  domain: test-design
  focus: ui-exploration
  version: "3.0"
---

# Focused UI Discovery

Use this skill only when a specific unanswered UI fact prevents planning or validation and resolving it inside
the pending focused execution is impractical. Discovery is evidence, not a test case result. In this repository,
only the executor has browser-capable shell tools; planners and designers should hand off the precise question.

## Method

1. State the missing fact in one sentence. Check relevant specs, page objects, traces, screenshots, prior results,
   and `ui-workflow-*.md` notes before opening a browser. Do not repeat a path already verified.
2. Reuse the current authenticated session and suitable existing records when possible. For an unknown route,
   inspect only the screens and branches needed to answer the question. Preserve the user's mutation limits.
3. Record the actual URL/title, visible validation errors, stable locator or role, relevant precondition, and
   evidence path. Mark unvisited steps as hypotheses. If the target is in a list, inspect total count and paging
   controls before deciding it is absent.
4. Once the fact is known, return it to the pending plan or continue directly to the focused validation. Do not
   restart navigation to produce a separate map. If progress stalls, report the exact observed blocker and the
   next untried action, if any.

Create or update a compact `artifacts/notes/ui-workflow-<slug>.md` under the work-item root only when the
observed path is reusable beyond this run and no existing spec or note already records it. Keep these notes
outside linked repository checkouts. Include environment/date, entry conditions, observed screens and
controls, completion signal, evidence path, and open questions. Keep run-specific record IDs and failed-attempt
history in the execution checkpoint instead. Never put credentials in documentation.

## Browser execution

Do not assume separate shell calls share a browser process. Use a focused Playwright Test spec or one Node
process for live discovery; `shell_start` and `shell_status` may monitor that process. Use
multi-call `playwright-cli` only with a verified persistent session backend. Install only missing dependencies.
For a locator timeout, inspect the trace or screenshot and current page before changing the selector. Rerun the
focused check only after the premise changes. Save evidence under workspace-relative `artifacts/...` paths.

Discovery alone cannot establish `PASS` or a product `FAIL`.
