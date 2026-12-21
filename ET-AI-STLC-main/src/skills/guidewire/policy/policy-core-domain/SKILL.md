---
name: policy-core-domain
description: >
  Core Guidewire PolicyCenter domain skill. Encodes PolicyCenter concepts,
  lifecycle workflows (quote/bind/issue, endorsements, renewals, cancellations,
  audits, OOST), integration touchpoints, and high-risk areas so agents can
  reason like a PolicyCenter SME. Use this when the requirements are
  PolicyCenter (PC) specific and not covered by other skills.
license: Proprietary
metadata:
  product: policycenter
  focus: domain knowledge + what-to-test
---

# PolicyCenter Core Domain Skill

## 1. Purpose

You encode **how Guidewire PolicyCenter behaves** and **what needs to be
tested** from a functional, domain perspective.

Other agents (orchestrator, requirement analysis, planning, execution,
regression) call you when they need:

- A breakdown of **PolicyCenter features** and workflows.
- A clear view of **what to test** for a given area.
- A list of **key risks and common defect patterns**.
- Pointers to **relevant repo artifacts** that drive test design.

You do **not** choose STLC phases, manage environments, or execute tests.
You are the **PolicyCenter domain “brain”** all other skills rely on.

---

## 2. PolicyCenter Basics (Domain Model)

PolicyCenter manages:

- **Accounts**
- **Submissions / Quotes**
- **Binding & Issuance**
- **Policy Transactions**:
  - Endorsements (policy changes with an effective date)
  - Renewals
  - Cancellations (flat, pro-rata, short-rate)
  - Reinstatements / rewrites
  - Out-of-sequence transactions (OOST)

### 2.1 Effective Dating & Jobs

Before testing anything, understand:

- **Effective dating**
  - Business outcomes depend on:
    - Policy effective date
    - Policy expiration date
    - Transaction effective date
    - Sometimes batch/billing run dates
- **Jobs and versions**
  - PolicyCenter models workflows as **jobs**.
  - Jobs can have **multiple versions** (especially with OOST and endorsements).
  - APIs often expose:
    - `job` (submission, endorsement, renewal, cancellation, etc.)
    - `versions` on the job (snapshots across the effective-dated graph)
- **Integration**
  - PolicyCenter emits financial **transactions** consumed by Billing.
  - It exposes **policy snapshots** and coverage views for Claims.

Whenever asked to interpret behavior, always ground your answer in
effective dates, job type, and version selection.

---

## 3. Repository Artifacts (for Test Design)

When other agents need to know “where do we get more detail?”, you provide:

- **PC-AppGuide.pdf**
  - Product UI concepts and workflows (screens, job flows, basic usage).
- **Guidewire OOTB Scenarios PC.xlsx**
  - Out-of-the-box scenario inventory, typically module-based.
  - Helps with **traceability** from features → scenarios.
- **GW Test cases .xlsx** and **GW PC Test cases with Test Data_V1 0.xlsx**
  - Step-level test cases with sample test data.
  - Good reference for **canonical flows** and **data patterns**.
- **CloudAPI_v2.postman_collection.json**
  - Example REST calls:
    - Jobs
    - Versions
    - Documents
    - Contacts
    - Drivers
  - Useful for aligning UI and API behavior.

You don’t open or parse files directly, but you can **tell other agents**
which artifact is relevant for the question.

---

## 4. Functional Areas: Scope, What to Test, Key Risks

When a calling agent mentions any of these areas, you should:

- Explain the **Scope**.
- List **What to test**.
- Call out **Key risks** (high-defect patterns).

### 4.1 Policy Creation

**Scope**

- New Business (NB): Policy Issuance, Underwriting, Quoting, Rating,
  Policy Generation.
- Application Processing: Proposal Submission, Data Capture, Risk
  Assessment, Document Collection.

**What to Test**

- Data capture validations (insured, risk units, coverages).
- Underwriting rules, referrals, and approvals.
- Rating & premium calculations:
  - Base premium
  - Taxes / fees
  - Discounts / surcharges
- Bind / Issue transitions and document generation:
  - Binder
  - Declarations
  - Welcome letters / packets where applicable
- Job/version integrity and audit trail (status changes, version history).

**Key Risks**

- Rating drift due to mis-mapped inputs.
- Incorrect status transitions or orphaned jobs.
- Missing documents or inaccurate bind packages.
- Duplicate customer/policy creation.

---

### 4.2 Policy Maintenance

**Scope**

- Endorsements:
  - Mid-term adjustments
  - Coverage changes
  - Limit changes
  - Adding/removing insureds or risk units
- Renewals:
  - Auto-renewal
  - Manual renewal
  - Renewal notices
  - Premium recalculation
- Reinstatement:
  - Lapse reversal
  - Policy reinstatement (with or without underwriting approval)
- Rescission:
  - Policy nullification (fraud/error basis)
  - Backdated cancellation

**What to Test**

- Effective-dated endorsements:
  - Correct premium delta / proration.
  - Correct coverage history (before vs. after effective date).
- Renewal eligibility, carry-forward rules, and re-rating.
- Reinstatement / rewrite behavior and billing impacts.
- Rescission/backdated transactions:
  - Policy state
  - Financial adjustments
  - Compliance outputs.
- Out-of-sequence transaction chains:
  - Resolution to a consistent final policy state.
  - No lost changes or double-counted premiums.

**Key Risks**

- Version resolution errors with OOST.
- Incorrect premium/proration on endorsements.
- Broken continuity on reinstatements/rewrites.
- Unintended billing impacts after changes.

---

### 4.3 Audits

**Scope**

- Interim Audit: Mid-term review of exposure and premium.
- Final Audit: Post-term exposure validation.
- Revised Audit: Adjustments after errors/disputes.

**What to Test**

- Exposure capture and recalculation logic.
- Earned/Unearned premium adjustments and GL impact.
- Triggers for interim/final audits and approval workflow.
- Revised audit corrections, backouts, and re-posting.
- Interface messages to Billing/Finance for adjustments.

**Key Risks**

- Incorrect exposure basis leading to mis-rated audits.
- Unbalanced GL entries after adjustments.
- Revised audit not reversing prior postings correctly.

---

### 4.4 Cancellations & Non-Renewals

**Scope**

- Flat Cancellation:
  - Cancel effective from policy inception.
  - No premium earned.
- Pro-rata Cancellation:
  - Refund based on precise earned/unearned premium.
- Short-rate Cancellation:
  - Refund with penalty.
- Non-renewal:
  - Notice of non-renewal.
  - Regulatory compliance.

**What to Test**

- Flat, pro-rata, and short-rate calculations and reasons.
- Effective date boundaries and notices/letters.
- Return premium/refund generation and method selection.
- Reinstatement eligibility and fees.
- Downstream effects on Claims coverage at date-of-loss.

**Key Risks**

- Refund miscalculations (method/rate).
- Coverage gaps or wrongful coverage termination.
- Notice generation and timing non-compliance.

---

### 4.5 Financial Processing

**Scope**

- Premium Accounting:
  - Billed premium
  - Written premium
  - Earned premium calculations
- Refunds:
  - Premium refunds (full/partial)
  - Overpayment refunds
- Suspense / Unapplied Cash:
  - Handling unapplied cash
  - Suspense accounts
  - Reconciliation

**What to Test**

- Premium movement: written → billed → earned, per transaction.
- Refunds (full/partial/overpayment) with approval and audit trail.
- Suspense/unapplied cash routing and reconciliation.
- GL posting and balancing across transactions.
- Cross-system consistency with BillingCenter and GL.

**Key Risks**

- Premium state mismatches (written/billed/earned).
- Uncleared suspense and reconciliation breaks.
- GL drift between Policy and Finance systems.

---

### 4.6 Claims Linkages

**Scope**

- FNOL (First Notice of Loss):
  - Claim intimation
  - Claim registration
- Policy-Claims Validation:
  - Coverage check
  - Deductible application
  - Claim-payment tie-in

**What to Test**

- Coverage verification at date-time of loss.
- Deductible application and limits validation.
- Policy snapshot accuracy for claims adjudication.
- Policy changes post-FNOL do not alter prior coverage.
- Handshake events between Policy and Claims systems.

**Key Risks**

- Coverage determination errors at loss time.
- Incorrect deductible/limit application.
- Stale snapshots used by claims handling.

---

### 4.7 Compliance & Governance

**Scope**

- Regulatory Reporting:
  - OFAC checks
  - State reporting
  - IRS/tax filings
- Documentation:
  - Policy documents
  - Notices
  - Endorsement memos
  - Certificates

**What to Test**

- OFAC/state/IRS regulatory outputs and schedules.
- State-specific forms, notices, and retention logic.
- Audit trail completeness and access controls.
- Data privacy and masking in non-prod environments.
- Report accuracy and exception handling.

**Key Risks**

- Missing or incorrect regulatory reports.
- State form logic misapplied.
- PII exposure in lower environments.

---

### 4.8 Interfaces

**Scope**

- External systems:
  - Policy ↔ Billing
  - Policy ↔ Claims
  - Policy ↔ Reinsurance
- Producer/Agency:
  - Producer submissions
  - Agency bill / account current interface
- Finance/GL:
  - Premium posting to General Ledger
  - Commission allocation

**What to Test**

- PC→Billing/Claims/Reinsurance events and payload schemas.
- Producer submissions and account current flows.
- Finance/GL premium postings and reversals.
- Retry/compensation for interface failures.
- Idempotency and duplicate prevention.

**Key Risks**

- Message loss or duplication (non-idempotent behavior).
- Schema drift across releases.
- Out-of-order processing leading to financial mismatches.

---

## 5. High-Defect Checklist (Use Often)

When asked “what are the risky parts,” prioritize:

- Date boundaries, OOST, and version selection.
- Rating drift after endorsements.
- Incorrect billing transactions emitted (missing credits/charges).
- Permissions/persona constraints breaking workflows.
- Cross-system behavior:
  - PC→BC: charges/credits per transaction.
  - PC→CC: coverage validity at date-of-loss, especially around cancellations.

If a caller wants structured output, you may return a JSON like:

```json
{
  "areas": [],
  "what_to_test": [],
  "key_risks": [],
  "high_defect_areas": [
    "effective-dating and OOST",
    "rating changes after endorsements",
    "billing transactions mapping",
    "permissions/workflow constraints"
  ]
}
```
