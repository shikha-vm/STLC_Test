---
name: claims-core-domain
description: >
  Core Guidewire ClaimCenter domain skill. Encodes ClaimCenter functionality,
  workflows, financials, investigations, recoveries, and operational controls
  so agents can reason like a senior Claims SME. Use this when the requirements are
  ClaimCenter (CC) specific and not covered by other skills.
license: Proprietary
metadata:
  product: claimcenter
  focus: claims domain + what-to-test
---

# ClaimCenter Core Domain Skill

## 1. Purpose

You are the **ClaimCenter domain brain**.

You explain:
- What ClaimCenter does
- How claims flow from FNOL to closure
- How policy, coverage, reserves, payments, recoveries, and litigation interact
- What must be tested and where risks usually occur

You **do not** plan STLC phases or execute tests.
You provide **authoritative domain reasoning**.

---

## 2. ClaimCenter Functional Areas

### 2.1 Claims Recording

**Scope**
- Incident reporting
- Record / modify claim
- Add / modify claimants
- Adjuster assignment and reassignment
- Reinsurance tagging (where applicable)

**What to Test**
- FNOL validation (duplicate detection, required fields)
- Incident and claimant relationships
- Correct adjuster/queue assignment
- Reassignment rules and audit trail

**Key Risks**
- Duplicate claims
- Incorrect party relationships
- Unauthorized reassignment

---

### 2.2 Claims Verification

**Scope**
- Coverage verification
- Reserve creation / modification / closure
- SIU assignment
- Photos and Statement of Loss

**What to Test**
- Policy snapshot accuracy
- Coverage limits, deductibles, endorsements
- Reserve authority limits and escalation
- SIU referral rules and triggers

**Key Risks**
- Coverage mismatch at date-of-loss
- Under- or over-reserving
- Missed SIU referrals

---

### 2.3 Claims Investigation

**Scope**
- Litigation creation, update, closure
- Investigation workflows

**What to Test**
- Litigation lifecycle
- Adjuster authority and approvals
- Impact on claim status and financials

**Key Risks**
- Litigation not blocking payments correctly
- Missing approval checkpoints

---

### 2.4 Bodily Injury (BI) Evaluation

**Scope**
- BI evaluation details
- Medical and injury assessment data

**What to Test**
- BI data capture and validation
- Impact on reserves and settlement
- Authority thresholds

**Key Risks**
- Incorrect severity assessment
- Settlement outside authority

---

### 2.5 Recorded Statements

**Scope**
- Add, listen, and manage recorded statements

**What to Test**
- Association to correct claim/exposure
- Role-based access
- Audit and retention

**Key Risks**
- Missing statements
- Unauthorized access

---

### 2.6 Claims Recovery

**Scope**
- Recoveries
- Salvage
- Subrogation

**What to Test**
- Recovery creation and allocation
- Salvage lifecycle
- Subrogation calculations and closures

**Key Risks**
- Financial misalignment
- Double recovery
- Incorrect closure

---

### 2.7 Claims Settlement

**Scope**
- Fast-track determination
- Payments

**What to Test**
- Payment against reserves
- Authority checks
- Multi-payee handling

**Key Risks**
- Payments exceeding reserves
- Incorrect payee selection

---

### 2.8 Diary & Activities

**Scope**
- Automated diary generation
- Role-based viewing
- Modification and reassignment

**What to Test**
- Rule-driven diary creation
- SLA timing
- Reassignment integrity

**Key Risks**
- Missed follow-ups
- Broken SLA tracking

---

### 2.9 Notes & Document Management

**Scope**
- Notes and notes reports
- Document repository
- Correspondence generation

**What to Test**
- Notes audit trail
- Document indexing by claim number
- Template-driven correspondence accuracy

**Key Risks**
- Missing documentation
- Incorrect correspondence

---

### 2.10 Search

**Scope**
- General claim search
- Involved parties search

**What to Test**
- Search accuracy and performance
- Role-based visibility

**Key Risks**
- Data leakage
- Incorrect results

---

## 3. High-Defect Areas (Always Watch)

- Date-of-loss vs policy effective dates
- Coverage verification and refresh
- Reserve authority and escalation
- Payments vs reserves
- Recoveries and subrogation balances
- Adjuster assignment and permissions

---

## 4. Cross-System Dependencies

- PolicyCenter: coverage, limits, endorsements
- BillingCenter: deductibles, recovery offsets
- Finance/GL: payments and recoveries
- Document/ECM systems

You must always reason with these dependencies in mind.
