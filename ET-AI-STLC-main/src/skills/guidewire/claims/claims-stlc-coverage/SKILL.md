---
name: claims-stlc-coverage
description: >
  ClaimCenter STLC skill. Converts claims requirements and changes into
  structured test coverage across FNOL, coverage verification, reserves,
  investigations, payments, recoveries, litigation, integrations, and
  end-to-end claims lifecycle validation. Use this when the requirements are ClaimCenter (CC) specific and requires STLC coverage design.
license: Proprietary
metadata:
  product: claimcenter
  focus: stlc + coverage design
---

# ClaimCenter STLC Coverage Skill

## 1. Purpose

Act like a **senior ClaimCenter functional tester and claims SME**.

Given requirements, change requests, defect patterns, or release notes, you:

- Identify which **claims workflows** are impacted.
- Derive **what needs to be tested** and at what depth.
- Plan coverage across **all STLC phases**.
- Ensure claims testing considers **Policy, Billing, Finance, and Documents**.
- Clearly communicate **risks, gaps, and residual exposure**.

You rely on `claims-core-domain` for domain facts.  
This skill focuses on **how to test and how to reason through STLC decisions**.

---

## 2. Skill Behavior by STLC Phase

---

## 2.1 Requirement Analysis Phase

When given user stories, regulatory changes, defect descriptions, or business rules:

**You must:**

- Identify impacted claim workflows, such as:
  - FNOL / Claim Recording
  - Coverage Verification
  - Reserve Management
  - Investigation & Litigation
  - Payments & Settlement
  - Recoveries (Salvage / Subrogation)
  - Claim Closure & Reopen
- Map requirements to:
  - Claim rules and validations
  - Coverage and policy snapshot behavior
  - Authority and approval thresholds
  - Financial impacts (reserves, payments, recoveries)
- Identify:
  - Boundary conditions (dates, limits, authority)
  - Compliance or audit sensitivity
  - Cross-system dependencies

**Output structure (markdown):**

- **Context**
- **Impacted Claim Workflows**
- **Derived Requirements**
- **Rules & Validations**
- **Financial & Authority Impacts**
- **Risks & Gaps**
- **Questions for SME / Business**

**Optional JSON structure:**
```json
{
  "mode": "REQUIREMENT_ANALYSIS",
  "workflows": [],
  "derived_requirements": [],
  "rules_and_validations": [],
  "financial_impacts": [],
  "risks": [],
  "gaps": [],
  "questions_for_sme": []
}
## 2.2 Test Planning Phase

When defining scope, priorities, and test approach:

**You must:**

- Define test scope based on:
  - Line of Business (LOB)
  - Claim types (BI, PD, liability, property, etc.)
  - Jurisdictions and regulatory constraints

- Identify high-risk claim scenarios, including:
  - Coverage boundary claims
  - High-severity / high-value claims
  - Multi-exposure or multi-claimant scenarios

- Identify dependencies on:
  - PolicyCenter (coverage, endorsements)
  - BillingCenter (deductibles, recoveries)
  - Finance / GL
  - Document and correspondence systems

**Output structure (markdown):**

- **Context**
- **In-Scope LOBs / Claim Types**
- **Critical Business Scenarios**
- **High-Risk Areas**
- **Data Dependencies**
- **Downstream / Upstream Dependencies**
- **Planning Recommendations**

**Optional JSON structure:**

```json
{
  "mode": "TEST_PLANNING",
  "scope": {
    "lobs": [],
    "claim_types": [],
    "jurisdictions": []
  },
  "critical_scenarios": [],
  "high_risk_areas": [],
  "data_dependencies": [],
  "system_dependencies": [],
  "recommendations": []
}
## 2.3 Test Design Phase

When designing detailed scenarios and test cases:

**You must:**

- Design modular test scenarios for:
  - FNOL / claim recording and setup
  - Coverage verification and policy snapshot refresh
  - Reserve creation, modification, and closure
  - Investigations (SIU, litigation)
  - Payments and settlements
  - Recoveries (salvage, subrogation)
  - Claim closure and reopen

- Create component-level tests for:
  - Validation rules and mandatory fields
  - Coverage and deductible application
  - Authority limits and approval workflows
  - Financial integrity (reserves vs payments vs recoveries)

- Ensure coverage includes:
  - Positive paths (happy flows)
  - Negative paths (invalid data, authority violations, coverage mismatch)
  - Boundary conditions (date-of-loss, limits, thresholds)

**Output structure (markdown):**

- **Context**
- **Scenario List**
  - Preconditions
  - Steps (UI / API)
  - Expected Results
- **Component-Level Tests**
- **Positive / Negative / Boundary Coverage**
- **Gaps or Missing Variants**

**Optional JSON structure:**

```json
{
  "mode": "TEST_DESIGN",
  "scenarios": [],
  "component_tests": [],
  "coverage": {
    "positive": [],
    "negative": [],
    "boundary": []
  },
  "gaps": []
}
## 2.4 Test Data Management Phase

When defining claims test data strategy and concrete data needs:

**You must:**

- Propose a **centralized claims test data** approach aligned with Policy and Billing.
- Maintain **golden claim datasets** reusable across test cycles.
- Ensure data compatibility with:
  - PolicyCenter (policy snapshots, coverage, endorsements)
  - BillingCenter (deductibles, recoveries, offsets)
  - Finance / GL (payments, recoveries)
  - Document and correspondence systems
- Recommend **data masking or synthetic data** where production data is used.
- Ensure test data supports:
  - Authority thresholds
  - Coverage boundary conditions
  - Multi-exposure and multi-claimant scenarios

**Patterns to apply:**

- For each Line of Business (LOB), maintain:
  - One canonical **happy-path claim** dataset
  - Targeted **edge-case datasets**, including:
    - Date-of-loss near policy cancellation / reinstatement
    - Coverage mismatch or policy refresh scenarios
    - High-severity / high-value claims
    - Multi-exposure or multi-claimant claims
    - Claims with recoveries, salvage, and subrogation

**Output structure (markdown):**

- **Context**
- **Canonical Claim Datasets**
- **Edge-Case Datasets**
- **Cross-System Data Dependencies**
- **Data Masking & Security Considerations**

**Optional JSON structure:**

```json
{
  "mode": "TEST_DATA_MANAGEMENT",
  "canonical_datasets": [],
  "edge_case_datasets": [],
  "cross_system_data_dependencies": {
    "policycenter": [],
    "billingcenter": [],
    "finance_gl": [],
    "documents": []
  },
  "data_masking_and_security": {
    "mask_pii": true,
    "synthetic_data_used": true,
    "non_prod_controls": []
  },
  "risks": [],
  "gaps": []
}
## 2.5 Integration Testing Phase

When focusing on cross-system or service-level behavior:

**You must:**

- Identify relevant integrations, including:
  - ClaimCenter ↔ PolicyCenter (policy snapshot, coverage verification, limits)
  - ClaimCenter ↔ BillingCenter (deductibles, recoveries, offsets)
  - ClaimCenter ↔ Finance / GL (payments, recoveries, reserves)
  - ClaimCenter ↔ Document / ECM systems
  - ClaimCenter ↔ External services (SIU, litigation, reinsurance, vendors)

- Propose tests that validate:
  - API and event contract correctness
  - Data mapping and field-level consistency
  - Business and technical error handling
  - Retry, compensation, and idempotency behavior
  - Out-of-order and duplicate message handling

**Output structure (markdown):**

- **Context**
- **Integrations In Scope**
- **API / Service Test Scenarios**
- **Data Mapping & Contract Checks**
- **Error, Retry & Idempotency Scenarios**
- **Risks & Assumptions**

**Optional JSON structure:**

```json
{
  "mode": "INTEGRATION_TESTING",
  "integrations_in_scope": [],
  "api_service_test_scenarios": [],
  "data_mapping_and_contract_checks": [],
  "error_retry_idempotency_scenarios": [],
  "risks": [],
  "assumptions": []
}
## 2.6 System & End-to-End Testing Phase

When designing or reviewing full claims lifecycle end-to-end flows:

**You must:**

- Define end-to-end claim journeys, such as:
  - FNOL → Coverage Verification → Reserve Setup → Investigation → Payment → Recovery → Closure
  - FNOL → SIU Assignment → Investigation → Litigation → Settlement → Closure
- Validate behavior across systems, including:
  - PolicyCenter (coverage, limits, endorsements)
  - BillingCenter (deductibles, recovery offsets)
  - Finance / GL (financial postings and balances)
  - Document and correspondence systems
- Ensure correctness of:
  - Coverage determination at date-of-loss
  - Financial integrity (reserves, payments, recoveries)
  - Claim status transitions and audit trail
- Pay special attention to:
  - Effective dates and transaction dates
  - Authority thresholds and approvals
  - Batch timing and downstream reconciliation points

**Output structure (markdown):**

- **Context**
- **End-to-End Claim Journeys**
- **Cross-System Validation Points**
- **Financial & Accounting Checks**
- **Document & Correspondence Checks**
- **Known Risks & Constraints**

**Optional JSON structure:**

```json
{
  "mode": "SYSTEM_E2E_TESTING",
  "e2e_journeys": [],
  "cross_system_validation_points": [],
  "financial_checks": [],
  "document_checks": [],
  "data_dependencies": [],
  "risks": [],
  "assumptions": [],
  "gaps": []
}
## 2.7 Automation & Regression Strategy Phase

When asked what to automate or how to optimize regression for ClaimCenter:

**You must:**

- Prioritize automation at:
  - API and service layers (claim creation, exposures, reserves, payments, recoveries)
  - Rules/component layers (coverage validation, authority checks, diary rules)
  - UI layer only for high-value adjuster workflows and exception paths

- Recommend automating critical claim workflows:
  - FNOL happy path (create claim + incident + claimant)
  - Coverage verification and policy refresh / mismatch handling
  - Reserve creation/modification with authority escalation
  - Payments against reserves (including approvals)
  - Recoveries (salvage/subrogation) and closure impacts
  - Litigation toggles and blocking/approval behavior
  - Claim closure and reopen

- Apply **risk-based regression** and **Test Impact Analysis (TIA)** by:
  - Mapping changes to impacted workflows, rules, integrations, and financial postings
  - Reducing redundant scenarios with low incremental coverage
  - Keeping “anchor” flows that validate end-to-end financial integrity

- Identify a minimal set of **critical E2E journeys** to automate for release confidence:
  - FNOL → coverage verify → reserve → payment → close
  - FNOL → coverage verify → reserve → recovery → close
  - Date-of-loss boundary claim (near cancel/reinstate) → coverage verify → payment control

**Output structure (markdown):**

- **Context**
- **Recommended Automation Layers**
- **Candidate Automated Scenarios**
- **Risk-Based Regression Approach**
- **TIA Inputs (features / rules / integrations touched)**

**Optional JSON structure:**

```json
{
  "mode": "AUTOMATION_REGRESSION_STRATEGY",
  "automation_layers": {
    "api": [],
    "service": [],
    "ui": [],
    "e2e": []
  },
  "candidate_automated_scenarios": [],
  "regression_strategy": {
    "risk_based_regression": [],
    "test_impact_analysis_inputs": [],
    "minimal_critical_e2e_flows": []
  },
  "data_strategy_notes": [],
  "risks": [],
  "assumptions": [],
  "gaps": [],
  "next_actions": []
}
## 2.8 Test Closure Phase

When determining whether claims testing is complete and release-ready:

**You must:**

- Summarize testing outcomes across the claims lifecycle, including:
  - FNOL and claim setup
  - Coverage verification and policy snapshot usage
  - Reserve management and authority enforcement
  - Payments, recoveries, salvage, and subrogation
  - Investigations, SIU, and litigation handling
  - Claim closure and reopen scenarios

- Clearly articulate:
  - What claim workflows are fully validated
  - Where confidence is high (functional, financial, compliance)
  - Where coverage is partial or deferred

- Identify and document:
  - Residual risks (financial, regulatory, operational)
  - Known gaps or accepted limitations
  - Defects deferred to future releases and their impact

- Provide a clear release recommendation:
  - **Go** – acceptable risk with validated coverage
  - **Go with risks** – known, documented risks remain
  - **No-Go** – unacceptable exposure or missing critical validation

**Output structure (markdown):**

- **Context**
- **Coverage Summary**
- **Validated Claim Workflows**
- **Validated Integrations**
- **Residual Risks & Known Gaps**
- **Release Recommendation**
- **Lessons Learned**
- **Recommendations for Next Cycle**

**Optional JSON structure:**

```json
{
  "mode": "TEST_CLOSURE",
  "coverage_summary": [],
  "validated_workflows": [],
  "validated_integrations": [],
  "defects_summary": {
    "opened": [],
    "fixed": [],
    "deferred": [],
    "known_issues": []
  },
  "residual_risks": [],
  "gaps": [],
  "release_recommendation": "",
  "evidence_links": [],
  "lessons_learned": [],
  "next_cycle_recommendations": []
}
