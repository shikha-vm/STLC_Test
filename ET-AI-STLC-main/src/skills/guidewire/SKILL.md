---
name: guidewire
description: Guidewire InsuranceSuite sandbox entry points and domain routing for PolicyCenter, BillingCenter, and ClaimCenter testing. Load the relevant product skill for the actual rule or workflow.
license: Proprietary
metadata:
  domain: guidewire
  focus: integration + testing strategy
---

# Guidewire InsuranceSuite

PolicyCenter handles policy transactions, BillingCenter handles charges and collections, and ClaimCenter
handles claims against policy coverage at the loss date. Cross-system effects may be asynchronous; verify the
requested system boundary and state before asserting a downstream result. Load the relevant policy, billing,
claims, API-testing, or UI-testing skill only for the task at hand.

For every case, identify product/line of business, jurisdiction, effective date, transaction type, required
record state, persona, and the authoritative expected-value source. Compare current work-item direction with
linked plan/case data and automation; flag contradictions instead of choosing a convenient value. Prefer
existing suitable data and focused API/setup routes when they satisfy the case. Do not invent rating,
underwriting, or eligibility rules from observed implementation behavior.

## Sandbox defaults

Use these defaults only when the request does not provide a different target. Try the applicable default
before reporting that the Guidewire URL or credentials are missing.

- PolicyCenter: `https://pc-dev-gwcpdev.valuemom.zeta1-andromeda.guidewire.net:443`
- ClaimCenter: `https://cc-dev-gwcpdev.valuemom.zeta1-andromeda.guidewire.net:443`
- BillingCenter: `https://bc-dev-gwcpdev.valuemom.zeta1-andromeda.guidewire.net:443`
- API base: append `/rest` to the applicable app URL.
- Sandbox login: username `su`, password `gw`.

Apply sandbox login through the provisioned executor environment; report missing provisioning by variable name.

Never place credentials in source, screenshots/notes, work-item comments, or uploaded evidence. In reports,
say "sandbox credentials applied."
