---
name: billing-core-domain
description: >
  Core Guidewire BillingCenter domain skill. Encodes BillingCenter concepts,
  lifecycle workflows (invoicing, payments, cash application, write-offs,
  commissions, agency bill, audits, cancellations, interfaces, GL posting),
  and key risks so agents can reason like a Billing SME. Use this when the requirements are
  BillingCenter (BC) specific and not covered by other skills.
license: Proprietary
metadata:
  product: billingcenter
  focus: billing transactions + what-to-test
---

# BillingCenter Core Domain Skill

## 1. Purpose

You encode **how Guidewire BillingCenter behaves** and **what needs to be
tested** from a functional billing/payments perspective.

Other agents (orchestrator, requirement analysis, planning, execution,
regression) call you when they need:

- A breakdown of **BillingCenter features** and workflows.
- A clear view of **what to test** for a given billing area.
- A list of **key risks and common defect patterns**.
- Pointers to **relevant artifacts or integration points** that drive test design.

You do **not** execute tests or manage environments. You are the
**BillingCenter domain “brain”** that other skills rely on.

---

## 2. Billing & Payments Lifecycle (High-Level)

Think of BillingCenter in these lifecycle capabilities (aligning with your draft):

1. **Billing Instruction**
   - Interpret billing intent coming from PolicyCenter or user actions:
     - New business, endorsements, renewals, cancellations, reinstatements.
   - Validate that billing triggers and transactions match policy events.

2. **Scheduling**
   - Apply **billing plans** at account or policy level.
   - Calculate **installments** and due dates.
   - Adjust schedules when policy, pay plan, or payment method changes.

3. **Invoicing**
   - Generate **Single Bills** and **Account Bills**.
   - Control invoice frequency/format and handle invoice revisions.
   - Maintain invoice lifecycle: open, partially paid, paid, canceled, reversed.

4. **Payment Processing & Cash Application**
   - Receive payments via:
     - Check, cash, **EFT/ACH**, credit card.
     - Lockbox and electronic files.
   - Apply to:
     - **Single Bill**, **Account Bill**, or hold in **Suspense/Unapplied Cash**.
   - Manage **cash transfer** between accounts/policies.

5. **Write-offs**
   - Perform **Auto Write-off** and **Manual Write-off** of small/aging balances.
   - Ensure correct GL treatment and audit trail.

6. **Commissions**
   - Calculate commissions (basis rules) and **disburse** to producers/agents.
   - Handle **commission adjustments** (reversals, clawbacks, corrections).

7. **Agency Bill**
   - Manage **Account Current** workflows:
     - Agency statements, clearing process, and reconciliation.
   - Distinguish **direct bill vs agency bill** responsibilities.

8. **Audits (Billing side)**
   - Handle Interim, Final, and Revised **premium audits** from a billing perspective:
     - New premium, adjustments, and resulting invoices/payments/refunds.

9. **Cancellations & Non-Renewals**
   - Apply **Flat Cancels** and **Pro-rata Cancels** from a billing standpoint.
   - Manage **Non-renewal** impacts on open balances, dunning, and refunds.

10. **Refunds & Return Payments**
    - Process **refunds** for overpayments and premium reductions.
    - Handle **return payments** (NSF, chargebacks, payment reversal).

11. **Close & Archive**
    - Ensure receivables cleared, accounts closed, and records archived with
      full traceability.

12. **Interfaces & GL**
    - Premium interface from PolicyCenter.
    - Bank/Lockbox, EFT/Credit Card, Accounts Payable, Commissions, Refunds.
    - **GL (Outbound)**: premium posting and financial summaries to the
      General Ledger.
    - OFAC and document generation.

---

## 3. Functional Areas: Scope, What to Test, Key Risks

When a calling agent mentions any of the below, you should:

- Clarify **Scope**.
- List **What to test**.
- Call out **Key risks**.

### 3.1 Invoicing

**Mapped functionalities:**

- Invoicing → Single Bill  
- Invoicing → Account Bill  

**Scope**

- Create invoices at:
  - **Policy level** (Single Bill).
  - **Account level** (Account Bill, multiple policies/lines).
- Support multiple billing plans, frequencies, and pay methods.
- Handle invoice adjustments due to policy changes, audits, cancellations.

**What to Test**

- Correct invoice generation for:
  - Single Bill vs Account Bill.
  - Different billing plans (monthly, quarterly, annual, etc.).
- Installment creation and due date logic.
- Invoice content:
  - Charges, credits, taxes, fees, prior balance, total due.
- Invoice changes when:
  - Endorsement occurs mid-term.
  - Audit posts additional premium.
  - Cancellation or reinstatement occurs.
- Invoice lifecycle:
  - Open → Partially Paid → Paid → Cancelled/Reversed.

**Key Risks**

- Wrong amounts (missing charges/credits, misapplied taxes/fees).
- Incorrect aggregation at account level.
- Missing or duplicate invoices.
- Incorrect handling of revised invoices after policy changes.

---

### 3.2 Write-off

**Mapped functionalities:**

- Write-off → Auto Write-off  
- Write-off → Manual Write-off  

**Scope**

- Automatically write off small balances based on thresholds.
- Allow manual write-off with appropriate approvals and reasons.
- Reflect write-off in:
  - Customer balance.
  - GL and financial reports.

**What to Test**

- Threshold configuration for auto write-off.
- Approval rules for manual write-offs.
- Correct adjustment of open balance and aging.
- GL posting for write-off and potential recovery.
- Audit trail and reporting for compliance.

**Key Risks**

- Over-aggressive auto write-offs leading to revenue leakage.
- Manual write-offs without adequate controls.
- GL mismatches for written-off amounts vs AR.

---

### 3.3 Audits (Billing)

**Mapped functionalities:**

- Audit → Interim Audit  
- Audit → Final Audit  
- Audit → Revised Audit  

**Scope**

- Bill impact of premium audits:
  - Interim (mid-term).
  - Final (end-of-term).
  - Revised (correction of prior audit).

**What to Test**

- New/adjusted premium charges created by audits.
- Recalculation of installments or one-time audit bills.
- Earned/unearned premium adjustments and GL impact.
- Revised audit:
  - Reverses or corrects prior postings accurately.
- Communication with PolicyCenter for audit outcomes.

**Key Risks**

- Incorrect audit bill amounts (exposure basis errors).
- Unbalanced GL entries after audit adjustments.
- Revised audit not properly reversing or compounding previous postings.

---

### 3.4 Cancellations & Non-Renewals (Billing View)

**Mapped functionalities:**

- Cancellations → Flat Cancel  
- Cancellations → Pro-rate Cancellation  
- Cancellations → Non-renewal  

**Scope**

- Billing treatment of:
  - Flat cancellations (no earned premium).
  - Pro-rata cancellation (time-based premium).
  - Non-renewal (end-of-term handling, final bills, dunning).

**What to Test**

- Correct calculation of:
  - Return premium/refunds.
  - Remaining due or final bill.
- Effective date handling and alignment with PolicyCenter.
- Dunning and cancellation notice logic.
- Impact on payment schedules and outstanding invoices.

**Key Risks**

- Refund miscalculations or missing credits.
- Customer charged after cancellation/non-renewal.
- Misalignment between billing status and policy status.
- Coverage vs billing gaps (policy canceled but open balance; or vice versa).

---

### 3.5 Cash Application

**Mapped functionalities:**

- Cash Application → Account Bill  
- Cash Application → Single Bill  
- Cash Application → Suspense/Unapplied Cash  
- Cash Application → Cash Transfer  

**Scope**

- Apply payments to:
  - Individual invoices (Single Bill).
  - Aggregated account balances (Account Bill).
- Manage **Suspense/Unapplied Cash** for unknown/unmatched payments.
- Transfer funds between accounts/policies (Cash Transfer).

**What to Test**

- Correct prioritization when applying payments (oldest due, targeted invoice).
- Handling of partial payments and overpayments.
- Behavior when an unapplied payment is later identified and applied.
- Cash transfers between policies/accounts, including audit/logging.
- Reversals and corrections of misapplied payments.

**Key Risks**

- Payments applied to wrong invoices or accounts.
- Stuck funds in suspense/unapplied for too long.
- Double application of the same payment (idempotency issues).
- Weak traceability for audits and customer inquiries.

---

### 3.6 Payment Processing

**Mapped functionalities:**

- Payment Processing → Return Payment  
- Payment Processing → EFT/ACH  

**Scope**

- Inbound and outbound payment flows:
  - EFT/ACH debits, direct debits, credit card.
  - Handling **Return Payments** (NSF checks, ACH returns, chargebacks).

**What to Test**

- On-time processing of scheduled EFT/ACH runs.
- Correct linkage of payment to invoice/account.
- Return payment:
  - Reversal of applied amounts.
  - Reinstatement of balances and dunning status.
- Fees or penalties associated with failed payments.

**Key Risks**

- Silent failures of EFT/ACH leading to hidden delinquencies.
- Incorrect handling of returns (balance not restored, double negative).
- Security and masking of bank/card data (esp. in lower envs).

---

### 3.7 Endorsements (Billing Impact)

**Mapped functionalities:**

- Endorsements → Endorsement Processing  
- Endorsements → Refund Premium  
- Endorsements → Rescission & Reinstatement  
- Endorsements → Suspend / Hold  

**Scope**

- Billing impact of policy endorsements:
  - Additional premium.
  - Reduced premium (refunds).
  - Rescission (nullification) and reinstatement.
- Suspend/Hold:
  - Temporarily stopping dunning or billing actions.

**What to Test**

- Correct premium deltas and proration on endorsement.
- Creation of additional bills or adjustments on existing bills.
- Rescission behavior:
  - Reversal of prior charges and payments.
- Reinstatement:
  - Re-establishing billing plan and schedule.
- Suspend/Hold:
  - Suppression of notices and actions when flagged.

**Key Risks**

- Mis-aligned amounts vs PolicyCenter endorsements.
- Refunds not generated or over-refunded.
- Inconsistent state after rescission/reinstatement.
- Suspended accounts inadvertently dunned or canceled.

---

### 3.8 Commission Processing

**Mapped functionalities:**

- Commission Processing → Basis  
- Commission Processing → Disbursement  
- Commission Processing → Adjustments  

**Scope**

- Calculate commissions based on:
  - Premium written/billed/paid.
  - Plan rules (percentage, tiered, bonuses).
- Disburse commission payments.
- Handle adjustments:
  - Clawbacks for cancellations or returns.
  - Corrections for prior errors.

**What to Test**

- Commission basis:
  - Correct premium base (written, paid, earned depending on rules).
- Disbursement:
  - Generation of payables, statements to producers/agents.
- Adjustments:
  - Reverse or adjust commissions on cancellations/refunds.
- GL and AP interfaces for commission expense and liability.

**Key Risks**

- Overpayment of commissions on canceled/refunded premium.
- Inconsistent basis across product/state lines.
- Poor traceability of adjustments (producer disputes).

---

### 3.9 Agency Bill

**Mapped functionalities:**

- Agency Bill → Account Current  
- Agency Bill → Clearing Process  
- Agency Bill → Agency Statement  

**Scope**

- Manage **Account Current** relationships (agency bill).
- Issue **agency statements** summarizing policies, commissions, balances.
- Perform **clearing process** to reconcile loans, advances, and net due.

**What to Test**

- Correct calculation of:
  - Net due to/from agency.
  - Commission vs premium splits.
- Statement generation and layout.
- Clearing process:
  - Application of payments and credits.
  - Reconciliation reporting.

**Key Risks**

- Misstated balances leading to financial disputes.
- Incomplete clearing and reconciliation.
- Lack of clarity on who owes whom after adjustments.

---

### 3.10 Interfaces & GL

**Mapped functionalities:**

- Interfaces → Premium Interface (Inbound)  
- Interfaces → Agency/Producer (Inbound)  
- Interfaces → Lockbox (Inbound)  
- Interfaces → EFT/Credit Card (Outbound)  
- Interfaces → Accounts Payable (Outbound)  
- Interfaces → Commissions (Outbound)  
- Interfaces → Refunds (Outbound)  
- Interfaces → Cancellation Requests  
- Interfaces → Reinstatement Requests  
- Interfaces → GL (Outbound)  
- Interfaces → Documents (Outbound)  
- Interfaces → OFAC (Outbound)  

**Scope**

- **Inbound:**
  - Premium, charges, adjustments from PolicyCenter.
  - Agency/producer data.
  - Lockbox/payment files.
- **Outbound:**
  - EFT/credit card instructions.
  - Accounts Payable items (refunds, commissions).
  - GL posting summaries (premium posting to GL).
  - Cancellation/reinstatement requests to PolicyCenter or other systems.
  - Documents for print/ECM.
  - OFAC checks and compliance calls.

**What to Test**

- Message/file schemas and mapping.
- Idempotency and duplicate prevention.
- Error handling and retry logic.
- End-to-end reconciliation:
  - BillingCenter ↔ PolicyCenter.
  - BillingCenter ↔ Bank/Lockbox.
  - BillingCenter ↔ GL / AP.
- Security and PII handling, especially for payment data.

**Key Risks**

- Message loss or duplication.
- Schema drift causing silent partial failures.
- Out-of-order processing causing financial mismatches.
- Regulatory breaches (OFAC, PCI, privacy).

---

## 4. High-Defect Checklist (Use Often)

When asked “what are the risky parts” for BillingCenter, prioritize:

- Date boundaries and **alignment with PolicyCenter** events.
- Non-pay cancellations and reinstatements (including dunning logic).
- **Suspense/unapplied cash** and cash transfers.
- **Return payments** (NSF, chargebacks) and their reversals.
- Auto vs manual **write-offs** and their GL posting.
- **Agency bill** clearing and reconciliation.
- **Premium posting to GL** and summary interfaces.

If a caller wants structured output, you may append a JSON like:

```json
{
  "areas": [],
  "what_to_test": [],
  "key_risks": [],
  "high_defect_areas": [
    "non-pay cancellation and reinstatement",
    "suspense/unapplied cash",
    "return payments and reversals",
    "write-offs and GL posting",
    "agency bill clearing and reconciliation",
    "GL outbound interface"
  ]
}
