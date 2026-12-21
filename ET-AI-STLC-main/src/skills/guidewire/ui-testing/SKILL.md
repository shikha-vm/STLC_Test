---
name: ui-testing
description: Focused Guidewire InsuranceSuite UI validation with reusable automation and evidence. Use when testing PolicyCenter, BillingCenter, or ClaimCenter workflows.
# allowed-tools: []
metadata:
  domain: guidewire-insurancesuite
  focus: ui-testing
  version: "3.0"
---

# Guidewire UI Testing

Use the repository's existing framework and the smallest executable scenario for the requested behavior.
Use Playwright Test for new repeatable validation only when it fits the repository. Use `playwright-cli` for a
specific discovery/debug question when a persistent session is verified. `explore-ui` is optional for a
separate, genuinely uncharted flow; a workflow map is never a prerequisite to writing or running a test.

## Before opening the UI

- Reconcile the current story, acceptance criteria, dated comments, native case steps, and automation's test
  data/assertions. Record the expected value and its authoritative source; flag stale plan/case/spec values.
  A product mismatch requires an observed assertion against that source, not an inferred rule.
- Inspect relevant specs/features, steps, page objects, fixtures, prior traces/screenshots, and work-item notes.
  Keep a compact checkpoint under the work-item root with the last verified account/job ID, screen, completed
  preconditions, observed failure, and next action. Reuse a suitable record and resume from that screen.
- Choose data for the product, jurisdiction, effective date, and transaction. Read-only existing-record views
  can answer some cases without creating another account or submission. Preserve any stated mutation limits.

## Focused execution

1. Run the narrowest existing scenario or create a minimal test only for uncovered behavior. Keep login/setup
   separate from the business assertion. Continue past successful login toward the requested result.
2. If navigation is unknown, inspect that step in the same run and continue. PolicyCenter commonly uses top
   tabs, account/job search, a wizard stepper, and controls such as Next, Quote, and Save Draft; verify the
   actual current screen before using a locator. Search screens and creation screens are different.
3. Prefer stable Guidewire DOM IDs or test IDs, then role/label locators, then text. Check locator count before
   `evaluate` or actions that require a unique element. Re-resolve after Save, Quote, modal close, step change,
   or refresh. Use web-first assertions rather than fixed sleeps or `networkidle`.
4. On a timeout, capture URL, page title/heading, visible validation messages, screenshot/trace, and locator
   count. Check required earlier fields and whether a modal or click overlay intercepts input. A Guidewire
   overlay can remain in the DOM while its pointer events are disabled; wait for it to stop blocking the click,
   rather than requiring the overlay element to become hidden.
5. After saving a ListView row, verify the item through a unique business key and the grid's full result set.
   Inspect exact pager controls and the displayed total, then visit other pages or use an authorized
   detail/search view. A row missing from the current page is not proof that save failed. Record both the
   saved detail and list-level verification when possible.
6. Continue while transitions or assertions make progress. If the same state repeats, change the premise or
   inspect failure evidence before rerunning. Do not convert incomplete setup into `PASS` or a product `FAIL`.

## A blocked path is not a blocked case

Check the case's actual preconditions before treating one setup route as required. If creating a record is
blocked, inspect suitable existing records or permitted read-only views, then try another authorized route
that reaches the same business state. Preserve explicit user constraints. Verify the record's product, date,
state, and suitability before using it. If an authoritative reference is linked, attempt the link and
attachments with available access; report an observed access failure separately from an absent local copy.

## Oracles and outcomes

- Assert the case's expected behavior, not merely that a field or screen is visible. For rating or referral
  rules, use the story, filed specification, or another authoritative reference. The current implementation
  cannot validate itself. Mark unavailable expected values as unresolved and name the affected assertions.
- Distinguish a product failure at the acceptance assertion from automation, locator, access, configuration,
  or data setup failures. Report `PARTIAL` only when no concrete in-scope recovery remains, with the last
  verified state and next action. Continue independent checks if one route is blocked.
- Evidence belongs under the work-item root `artifacts/...`, outside `repos/...`. Configure the test runner's
  output, screenshots, traces, and reports to use that location. Test scripts can read the shell's
  `STLC_WORK_ITEM_ARTIFACTS_DIR` value. If the framework hardcodes repository-local output, make a small
  reusable configuration change to honor that directory. Keep temporary scripts, probes, notes, auth
  state, and generated results out of linked repository checkouts. Only reusable source, fixtures, and test
  configuration needed to run automation belong in the automation repository.
- Report exact commands, case-specific outcomes, evidence paths, and changed source paths. Upload evidence
  through the supervisor when supported. Do not include credentials in code, notes, or uploaded evidence.

If no automation repository exists, use a minimal workspace-local test/config. Install only missing packages
or browser binaries needed for that check. Do not assume browser state persists across separate shell calls;
use one test or Node process unless a persistent interactive session is verified.
