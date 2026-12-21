---
name: playwright-cli
description: Interactive browser discovery and Playwright Test debugging when a persistent session is available. Use repeatable tests for validation evidence.
metadata:
  version: "3.0"
---

# Playwright CLI

Use this skill for exact CLI mechanics after a focused UI question remains. Do not assume a browser session
survives separate shell calls. For a coherent flow, prefer one Playwright Test spec or one Node process;
use multi-call `playwright-cli` only after verifying session persistence. Use `shell_start` and
`shell_status` to monitor a single long-running process when needed.

## Discovery and debugging

- Reuse an existing spec, trace, screenshot, or checkpoint before opening a browser.
- State the one screen, locator, or blocker to resolve. Inspect the actual URL, heading, visible errors,
  locator count, and relevant controls. Once resolved, continue the pending validation rather than starting
  an unrelated exploration pass.
- On a timeout, inspect the trace/current screen and change the failing premise before rerunning. Stop a
  click/snapshot loop when it repeats the same state without new evidence.
- CLI refs such as `e15` are session-local. Convert them to stable IDs, test IDs, roles, or labels in a spec.

Use `npx playwright-cli --help` or the `references/` files only for an unknown command detail. Install
`playwright-cli` only if the interactive session is needed and can persist; install `@playwright/test` only
when a focused authored spec requires it. The repository's native test command remains the default.

## Evidence and repository boundary

Keep screenshots, traces, reports, auth state, result JSON, and discovery notes in the work-item root's
`artifacts/...`, outside linked `repos/...` checkouts. Configure runner output accordingly; a test invoked
from a repository directory may otherwise write default results into that repository. Test scripts can read
`STLC_WORK_ITEM_ARTIFACTS_DIR` for the workspace artifact root. Pass workspace-relative
paths to filesystem and integration tools. If a reusable source test/config needs to be added to the automation
repository, keep its generated output directed outside that checkout.

A workflow-map note is optional and belongs under work-item `artifacts/notes/...`. Return the observed
locator/path and evidence to the pending test when a map adds no value. Report `PASS` or product `FAIL` only
from the acceptance assertion, with the expected-value source; discovery and setup alone are intermediate.
