---
name: repository-profile
description: Bootstrap or consume a compact root AGENTS.md for a linked dedicated test or automation repository. Use during requirements analysis when repository-native instructions must be established before test planning or execution, and when passing those instructions to the test executor. Never use to create or update AGENTS.md in application, mixed, or unknown repositories.
---

# Test Repository Profile

Establish durable repository practices before work-item-specific test work begins.

## Existing Profile

- Treat a root `AGENTS.md` on the checked-out branch as the repository's durable agent instructions.
- Do not ask the agent to rewrite, improve, or refresh an existing profile.
- Include its constraints and path in every executor handoff. Require the executor to read the file before editing.
- Keep the work-item coverage map separate; it changes per requirement and does not belong in `AGENTS.md`.

## Missing Profile

During requirements analysis, delegate one bounded `repository-profile` task to `test-executor` before planning,
design, or execution:

1. Verify from repository contents that it is a dedicated test or automation repository. If it is application,
   mixed, or unknown, return the classification and do not create a file.
2. Inspect available repository guidance first: `.github/`, `CONTRIBUTING*`, `README*`, framework documentation,
   manifests and lockfiles, runner configuration, representative executable tests, shared fixtures/data,
   helpers, page/API objects, and CI workflows.
3. Derive only evidence-backed, stable practices. Resolve contradictions by preferring executable configuration
   and established implementation patterns; report unresolved conflicts instead of inventing a rule.
4. Create a concise root `AGENTS.md` describing:
   - repository purpose and test stack;
   - architecture and reuse order;
   - canonical source, fixture/data, configuration, and evidence locations;
   - credential and secret handling;
   - repository-native install, build, lint, and narrow execution commands;
   - required validation gates;
   - high-value prohibited patterns that would bypass the framework.
5. Exclude work-item IDs, current acceptance criteria, temporary paths, run results, credentials, selectors found
   for only the current story, and speculative guidance.
6. Return the verified role, sources inspected, `AGENTS.md` path, compact instruction summary, uncertainties, and a
   separate work-item coverage map.

## Bootstrap Publication

After reviewing the executor result:

- Invoke `repository_profile_publish` with the exact linked repository ID and base branch.
- This authorized bootstrap commits and pushes only root `AGENTS.md` to the stable work-item branch. It does not
  create a change request.
- Do not substitute `repository_changes_publish`; ordinary test changes and change-request creation remain a later,
  evidence-based supervisor decision.
- If bootstrap publication fails, retain the local file and report the exact failure; continue analysis using the
  returned profile when safe.
