---
name: policy-stlc-coverage
description: Derive focused PolicyCenter test coverage from requirements, rating or underwriting references, and changed work-item direction. Use for planning and case design, not UI navigation.
license: Proprietary
metadata:
  product: policycenter
  focus: stlc + coverage design
---

# PolicyCenter Coverage Design

Use `policy-core-domain` for domain detail. This skill turns a specific change into a small, traceable
coverage delta. Reuse native cases and executable automation for the same product/workflow before proposing
new cases. Follow the supervisor's required JSON schema when producing plan or design artifacts; do not
copy generic phase templates into each artifact.

## Establish the rule before the test

- Read the story, acceptance criteria, dated stakeholder comments, linked plan/case steps, applicable filed
  or underwriting reference, and existing automation. Record each expected value with its source.
- Compare thresholds, boundaries, jurisdictions, effective dates, transaction types, states, and exact
  messages across those sources. A later clear direction may change an earlier value; update only the
  artifacts it authorizes and identify other stale IDs or paths. Ask about a value only if the evidence
  remains genuinely ambiguous.
- Keep unknown navigation and unverified product behavior provisional. Do not infer a business rule from
  the current UI or source implementation and then use that same implementation as the expected oracle.

## Select the minimum coverage

Identify the affected lifecycle action: new business, quote, bind, endorsement, renewal, cancellation,
reinstatement, or out-of-sequence transaction. Then choose only relevant dimensions:

- Positive, negative, and boundary conditions around the actual changed rule.
- Required LOB, jurisdiction, effective date, coverage/limit/deductible, persona, and policy state.
- Required data shape and reuse route; use one canonical fixture plus targeted variants rather than
  recreating every policy for each assertion.
- Downstream BillingCenter, ClaimCenter, document, reporting, or integration checks only when the change
  crosses that boundary. For asynchronous effects, specify a stable completion signal and the expected mapping.

Each scenario should name the precondition, action, expected result, expected-value source, and existing
case/spec ID or uncovered gap. For automation, favor a rule/API/component assertion when it proves the
behavior; retain only the UI checks needed for user-visible workflow or validation. Keep one focused
end-to-end path when the acceptance criterion requires it.

## Completion check

Reconcile the designed scenarios against every acceptance criterion and the latest explicit stakeholder
value. Mark case-specific dependencies and unexecuted assertions; do not turn setup discovery into a case
PASS. If a linked plan, case, local artifact, or automation assertion still encodes an outdated value,
report the exact ID/path and correction needed before publication or execution.
