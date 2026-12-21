---
name: ims
description: IMS application access and test context for IMS work items. Use when planning, designing, or executing tests for IMS workflows.
license: Proprietary
metadata:
  domain: ims
---

# IMS Testing

Use the configured IMS environment through `IMS_BASE_URL`, `IMS_USERNAME`, and `IMS_PASSWORD`.
The operator must provision these variables and include them in `STLC_SANDBOX_ENV_VARS` for executor
access. Refer to variable names in scripts and report missing provisioning by name; keep credential
values out of tool arguments, source, logs, and evidence. Do not ask the story author to repeat
credentials already provisioned in the execution environment.

Inspect the current work item, application context, and linked automation before selecting cases.
Reuse verified IMS features/specs, page objects, fixtures, test IDs, and repository-native commands.
Coverage from another application may provide an adaptation reference; verify IMS applicability
against the current acceptance criteria before claiming reusable coverage.
