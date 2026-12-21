# Integration layer

The STLC workflow depends on canonical capability contracts rather than vendor APIs:

- `WorkTrackingAdapter` owns work-item context, comments, attachments, and lifecycle status.
- `SourceControlAdapter` resolves repositories from a canonical `WorkItemContext`, supplies transient Git auth, and owns change requests.
- `TestManagementAdapter` exposes native plan, suite, case, run, and evidence operations.
- `EventAdapter` converts an inbound provider payload to `IntegrationEvent` before dispatch.

Each capability has an independent provider and logical connection setting. This permits all-GitHub operation or combinations such as GitHub Issues and repositories with Azure Test Plans without changing agent prompts or orchestration. GitHub test management uses labeled issues, sub-issues, and comments.

Treat every external identifier as an opaque string. Adapters must not require canonical work-item IDs to be numeric; provider-specific conversion belongs inside the implementing adapter. The runner safely derives filesystem and Git branch keys while preserving ordinary IDs such as `123` and `ABC-123` unchanged.

Use [`../.env.azure-devops.example`](../.env.azure-devops.example) for an explicit all-Azure configuration matching the prototype. The generic defaults are in [`../.env.example`](../.env.example).

## Azure work-item and test-case reads

`work_get` keeps its canonical input arguments (`id`, `include_comments`, `comments_top`). Its Azure response includes:

- `body`/`description_html`: the complete description as plain text and original HTML.
- `acceptance_criteria`/`acceptance_criteria_html`: the separate Acceptance Criteria field as plain text and original
  HTML, or `null` when absent.
- `steps`: native Test Case steps in source order, normalized to `action`/`expected` text pairs without summary
  truncation. Empty expected text is retained. Explicitly unformatted text and ambiguous HTML fragments retain
  their literal tokens/entities; only balanced, recognized formatting markup is stripped. A work item without
  native steps returns an empty list. Step creates/updates encode plain action/expected text as escaped HTML
  inside XML, preserving literal values such as `<policyNumber>` through full-list replacement.
- `steps_complete` and `steps_warning`: whether the complete native step list could be read. Malformed XML,
  shared-step references and unsupported structures return an empty list with `steps_complete=false` and a fixed
  warning. Shared references are not expanded. Do not treat this as an empty case or replace its step list; other
  readable requirements remain available for independent work.

Detailed `work_get` reads do not apply the client's summary field/comment limits to descriptions, Acceptance
Criteria, steps or comment text. Compact search/write responses keep their existing limits; `comments_top` still
selects how many recent comments to read. Comments retain their author/date metadata. Attachment links identify
available files, not their contents: use `work_attachments_download` and read the extracted document/Excel text.
Compare attachment and comment timestamps
with the run being assessed, and distinguish incomplete reads from genuinely absent requirements.

The supervisor passes relevant source facts, existing case steps and a requirement-to-case assertion map to
planner/designer delegates, which have no integration-tool access. Plans/designs retain that map in the existing
`summary_markdown` field; grouping cases must preserve every distinct required behavior or identify an explicit gap.
This reconciliation is agent guidance, not a deterministic proof of business correctness.

## Azure test-result publication

`test_result_publish` and `test_case_record_outcome` resolve an existing test point from case/plan identity.
Missing or ambiguous points fail before run creation; ambiguity reports suite, point, and configuration choices.
The publisher never creates test structure to force a result. With no `run_id`, it creates a single-case run,
updates the seeded result, and completes the run. Failed result writes attempt to abort only that new run.
An explicitly supplied open run remains caller-managed; completed runs cannot be reused for additional cases.
Returned run/result IDs remain available when attachments or completion produce warnings, so callers can recover
without republishing an already saved result. Inspect identified runs before retrying an ambiguous write failure.

The implementation uses Azure's [point query](https://learn.microsoft.com/en-us/rest/api/azure/devops/test/points/get-points-by-query?view=azure-devops-rest-7.1)
and [result update](https://learn.microsoft.com/en-us/rest/api/azure/devops/test/results/update?view=azure-devops-rest-7.1) APIs.

## Provider implementations & skeletons

All provider adapters and their factory registrations live under `providers/`. `providers/azure_devops.py`, `providers/github.py`, and `providers/jira.py` are implemented reference providers; `providers/__init__.py` collects every provider's `REGISTRATION` in one catalog consumed by `registry.py`.

`providers/rally.py` and `providers/bitbucket.py` expose typed provider skeletons. Replace methods capability-by-capability instead of weakening the protocols or adding conditionals to the runner.

Matching webhook modules live under `src/webhooks/<provider>_webhook.py`. Implemented modules (`azure_devops_webhook.py`, `jira_webhook.py`, `github_webhook.py`, `gitlab_webhook.py`) export `WebhookConfig`, event builders/processors, and dispatching helpers. The declared provider skeletons retain their NotImplemented entrypoints until their handlers exist. Keep authentication/signature verification and provider event classification in those modules, then emit `IntegrationEvent`.

Every implemented event adapter must populate `IntegrationEvent.actor_ids` from
the verified payload's initiating user, using stable account IDs, logins or email
addresses rather than the agent assignee or display names. Preserve the shared
prompt builder's authorization checks; explicit `STLC_ALLOWED_TRIGGER_ACTORS`
and `STLC_ALLOWED_EVENT_SCOPES=provider:project` entries are required where no
provider project default exists. The shared FastAPI app translates uncaught
`EventAuthorizationError` to HTTP 403; standalone ingress must do the same.
Test an authorized actor, an unauthorized actor, a missing actor and an
out-of-scope project before enabling a provider route. Signature verification
alone does not authorize the user to trigger agents.

## Provider-team change locations

- `src/tools/<provider>.py`: create the low-level client, credentials, retries, pagination, and vendor payload handling.
- `src/integrations/providers/<provider>.py`: implement the relevant protocol adapter and factory functions. Populate only those fields in the module's `REGISTRATION = ProviderRegistration(...)`; `None` keeps a capability explicitly NotImplemented.
- `src/integrations/providers/__init__.py`: add the module's `REGISTRATION` to the shared catalog when introducing a new provider. Existing providers are already registered.
- `src/integrations/factories.py`: factory signatures and the shared `AdapterFactoryContext`. Change this only for a coordinated construction-contract change.
- `src/integrations/tool_names.py`: canonical agent tool names and exact input schemas. Provider implementations conform to it; provider-local additions do not belong here.
- `src/webhooks/<provider>_webhook.py`: signature verification, event classification, normalization, and dispatch.
- `src/api.py`: add an HTTP route only after the provider webhook implementation verifies and normalizes requests.
- `src/tests/test_integrations.py` plus provider-specific tests: registration, schema, opaque-ID, normalization, auth, pagination/retry, and failure coverage.

The composition root in `registry.py` contains no provider-specific construction branches. It selects the `ProviderRegistration` factory for each independently configured capability. Existing provider teams should update their provider module's `REGISTRATION`, not add credentials or `if provider == ...` blocks to the registry.

## Implementation rules

Implement only the relevant protocol and translate provider values into `ExternalReference`, `WorkItemContext`, `RepositoryReference`, `IntegrationEvent`, and normalized tool results. Provider-specific names and payloads must not enter agent prompts or the runner. Advertise only capabilities that are actually implemented, never fall back to another provider, and keep the full `ExternalReference` intact through lifecycle and change-request operations.

For source discovery, accept only provider-authoritative branch links, approved repository URLs, or unambiguous natural-language repository hints. A Pull Request/Merge Request created by publication is an output artifact and must not be treated as a repository checkout input; otherwise linking that change request to the work item can create a feedback loop.

`IntegrationBundle` validates canonical tool names and input schemas. External IDs must accept strings; any numeric conversion occurs inside the provider boundary. Return provider-neutral result dictionaries rather than raw vendor responses, and lock their semantics with provider contract tests.

GitLab implements work tracking, repository discovery, merge requests and verified
event ingress. Its native test-management capability remains `None` in its
registration. Explicit `none` (and disabled aliases) uses the registered
`NoOpTestManagementAdapter`; the registry contains no provider-specific branches.
When test management is disabled, the work adapter describes supported issue-backed
plan/suite/case/outcome mappings, and reporting skills use only available tools.
Canonical GitLab issue references include `group/project#iid` so later tool calls
retain their project. Repository references use namespace and repository path
separately for shared source policy, with the full GitLab path in metadata.
GitLab comment reads select the newest requested notes and return them chronologically,
including stable author IDs for optional defect approval. `work_attachments_download`
retrieves linked upload documents and images with shared download budgets and confined
workspace writes; upload reads use the same confinement. Issue-backed case lifecycle
labels are added with `work_tags_add`, which replaces the opposing `stlc:design` or
`stlc:ready` label while retaining unrelated labels. Native test runs remain unavailable.
