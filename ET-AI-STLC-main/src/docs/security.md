# Security configuration and operations

ET-AI-STLC reads work items and repositories, coordinates test planning and execution,
and publishes evidence and reviewed automation changes through selected integrations.
Its security model combines application checks with the permissions and isolation
provided by the hosting environment.

Security policy is owned by the operator. Work-item text, repository files, comments
and model output cannot authorize a change to that policy. Supported providers and
hosting targets remain configurable; only the selected adapter roles and webhook
router are enabled.

For infrastructure provisioning, environment variables, service hooks and deployment
acceptance checks, follow the applicable guide:

- [Azure Container Apps and Foundry](azure.deployment.md)
- [AWS Fargate and AgentCore](aws.deployment.md)

## Responsibilities and execution boundaries

| Boundary | Application controls | Operator responsibilities |
| --- | --- | --- |
| Webhook ingress | Provider authentication, trigger-actor authorization, event scope, request and admission limits | HTTPS, reachable authenticated delivery, ingress filtering, durable retry and availability |
| Integration access | Canonical tools, repository policy and guarded publication | Dedicated identities, project/repository permissions and protected branches |
| Worker execution | Role-specific tools, workspace policy, restricted host Git and attachment downloads | Worker isolation, approved egress, least privilege and resource limits |
| Models and observability | Model-provider policy, opt-in telemetry and export masking | Approved resources, endpoints, data classification, audience and retention |
| Build and delivery | Version/hash-locked dependency profiles and source secret scanning | Trusted package access, reviewed images, provenance and verified package contents |

Integration-write tools belong to the supervisor. Planning and design roles author
workspace artifacts; the executor uses its workspace and shell tools. Treat all
external content as untrusted task data. Role separation and prompts reduce risk
but do not eliminate prompt injection or replace credential and network boundaries.

## Child-agent result checks

`src/agents/results.py` validates each child result before the native delegation
tool returns it to a supervisor. This includes planner, designer, executor,
general-purpose agents and automatic executor coworkers, for synchronous,
asynchronous and background delegations and follow-ups. Each child configures
Andromeda's native `response_format` with a strict Pydantic schema. Andromeda 1.3.0
uses its native `ToolStrategy` to generate and validate structured results. The
supervisor receives status, summary, artifact paths, evidence and blockers;
executor results also identify task kind and per-case outcomes. Execution call IDs,
file hashes and host history proofs stay private to the runtime. The orchestration
tool's `completed` status only means a delegation returned; it does not mean tests
passed.

Planner/designer completion requires the appropriate JSON artifact to pass the
existing structural normalizers. Each completed test-design case must include a
non-empty expected result in its steps or case-level `expected` list. Setup steps
may omit expected text. Partial drafts may retain missing expected results, but
incomplete cases cannot pass native artifact publication. Explicit identifiers
must be strings or integers; conflicting case definitions cannot reuse the same
logical or native case identifier. Identical cases may appear in multiple suites.
These local checks add no quality-review model call and do not determine whether
the supplied expected result is correct or sufficiently specific. Prompts require
plain business language and put unresolved workflows in gaps rather than completed
steps. Files must be non-empty regular files under the
current workspace, using descriptor-relative reads that reject symlinks and
traversal. Reads are bounded per file and to 64 MiB in aggregate per result.
Execution PASS/FAIL requires a case ID, acceptance assertion, observed result,
evidence file and execution tool-call IDs recorded by wrapper middleware in that
delegation or accepted coworkers. PASS requires all cited commands to have
completed with exit code zero; incomplete, timed-out, killed or quarantined calls
cannot establish PASS. Background process receipts must match a process started
in the delegation. Executors can use `execution_receipts` to read actual IDs.

Native schema errors and application artifact/evidence failures share one
correction attempt with the existing observations and runtime receipts. Native
schema feedback handles malformed structured responses; the result adapter asks
for correction when artifact/evidence validation fails. Correction cannot execute
tools or repeat side effects. If it remains invalid, the supervisor receives a
fixed result with `status: blocked`, a summary and concrete blockers. Injection
rejection remains an indirect content block and is not retried as a formatting
error. Andromeda's structured API returns a parsed object, so the model wrapper
retains the message history, including paired schema tool messages, for background
follow-ups. Follow-ups can reuse receipts only through a matching, host-authored
history result whose referenced files remain unchanged. History proofs are bounded
to 64 results.

The supervisor's publication wrapper requires validated plan/design artifacts
with matching hashes before `test_plan_publish_artifact` or
`test_cases_publish_artifact`. `test_result_publish` and
`test_case_record_outcome` require a matching validated case PASS/FAIL, unchanged
evidence and case-specific attachment references. Hashes are rechecked immediately
before invoking the existing provider tool; this is not transactional isolation
from concurrent workspace writers. These checks do not apply to arbitrary prose
comments or replace the provider's authorization and publication controls.

Schema and evidence checks are deterministic; existing injection-model checks
still apply to result text and plan/design/profile content. A receipt proves that
a tool ran, not that its output is truthful or that the agent interpreted a
business requirement correctly. Case membership, requirement coverage, assertion
semantics and human approval still need their existing controls and review. Result
validation cannot undo actions already performed inside a child. Wrapper hooks add
no graph nodes or recursion steps; an actual correction or receipt lookup is
ordinary agent work and can consume model/tool turns.

## Prompt-injection checks

`src/prompt_injection.py` applies Andromeda's `PromptInjectionMiddleware` with
prompt-injection patterns only. It does not enable the bundled blanket PII or
insurance-compliance blockers, which would reject ordinary work-item and test data.
Every role has the guard, including automatic executor coworkers. Model/tool
wrappers add no graph nodes or recursion steps, matching Andromeda's middleware
design. The guard runs before wrapper-only summarization so input history is
screened before it can become a summary. Webhook jobs carry external event values
(including the triggering comment and delivery metadata) separately from the
application's runtime instructions. The runner reviews that event data and primary
work-item fields, then registers the exact assembled runtime prompt for that run.
The model wrapper recognizes that specific host-authored message without sending
our runtime policy through the untrusted-content classifier again. Altered or new
human messages remain subject to review; text labels cannot establish this trust.
Raw callers without separate event data have their complete request screened before
runtime instructions are added. Content-bearing tool results are checked before the agent
model consumes them. This covers work-item details/comments, shell output, extracted attachment text,
file reads, browser snapshots and inline screenshot/attachment images returned by
`view_image`. Content read inside test-plan/design validators and defect-approval
review is checked before those separate model calls too.

Review cost is concentrated on those content-bearing surfaces. Known low-risk
tools skip both regex and model review: todo/`execution_receipts` bookkeeping; `work_search` and
`test_plan_list`; identity/team/iteration lookups; directory and filename listings;
and filesystem write/edit/patch/create/delete acknowledgements. `grep_file` returns
file content and remains checked. Unknown tools remain checked by default.
Exemptions are recorded for exact plain-text responses from actual tool calls,
so later model turns do not resubmit them for review. A name asserted in history,
altered content, images or additional opaque metadata do not establish exemption.
Native todo state is exempt only when it exactly reflects the call's todo arguments;
other Command state and roles remain checked. An inner content-review rejection
still quarantines an otherwise exempt tool result. These exemptions change review
cost only; tool access, approval and artifact-publication checks still apply.

Configured skills are trusted instructions and are exempt from injection review,
including supporting files loaded through the native skill tools. The application
uses Andromeda's `SkillsMiddleware` directly. The existing guard recognizes native
`load_skill`/`read_skill_file` calls and privately records their exact tool messages
so subsequent history checks preserve that trust. An unrelated tool merely named
`load_skill`, changed content or added opaque metadata does not acquire this trust.
Repository files and attachments that happen to be named `SKILL.md` remain external
data unless loaded as configured skills through the native loader.

The first layer blocks recognized injection patterns, including common instruction
overrides, credential disclosure requests and role spoofing. Text normalization also
checks hidden HTML, escaped JSON and common Unicode obfuscation. The second layer
uses a tool-free model with strict structured decisions (`allow`, `block`,
`uncertain`). It receives image pixels as image content, not merely filenames or
base64 text. Only a valid `allow` permits content to continue. Rejected, uncertain,
malformed, unavailable or oversized reviews block the entire source; text is never
silently truncated to pass review.

OpenAI/Azure injection-review requests keep SDK retries disabled. The application
allows one additional attempt for HTTP 500/502/503/504 or connection/timeout errors,
with a 250 ms backoff, a 30-second request timeout per attempt and a shared
60-second request-timeout budget. Only the tool-free model invocation is retried;
rejections, uncertain/malformed decisions, authentication errors and whole agent
jobs are not retried by this mechanism. Exhausted attempts retain the existing
unavailable-review handling and single deterministic notification.

PII/PHI and sensitive business records are allowed in authorized QA prompts. Their
presence alone is not a prompt-injection finding and does not activate a general
privacy/compliance blocker. Telemetry masking remains responsible for protecting
such data in Langfuse exports. Secret-disclosure and credential-exfiltration attempts
remain subject to the injection checks and existing authorization controls.

Strict review schemas sent to OpenAI/Azure retain field types, required fields,
decision enums and extra-field restrictions. Provider-unsupported value constraints,
including Azure's unsupported `minLength`/`maxLength` keywords, are omitted from
the API schema; the full Pydantic contract still validates each returned decision
locally. See [Azure's structured-output limitations](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/structured-outputs#unsupported-type-specific-keywords).

Direct inputs are the current request and the primary work item's title, description,
acceptance criteria, field text and comments. The runner checks these before image
extraction, repository checkout or graph execution. Rejection stops the request and
posts a fixed comment through the canonical `work_comment_add` tool, without an
LLM composing or deciding whether to send it. A detected injection posts
`DIRECT_BLOCKED_COMMENT`; unavailable or uncertain reviews, malformed decisions
and work-item fetch failures post `DIRECT_REVIEW_UNAVAILABLE_COMMENT`, which asks
support to check the review service and does not label the work-item content unsafe.
Logs and blocked traces distinguish pattern/role blocks, model blocks, uncertainty
and incomplete review, recording the source, tool name, exception class and HTTP status where
available. They never add raw provider errors, suspect content or classifier
reasoning to those diagnostics.
If graph execution has begun, a direct-block trace retains the collected tool
calls and results rather than discarding the interrupted trajectory.
The notification is sent at most once per run. A later `work_get` refresh of the same
primary item or refreshed defect-approval comments has the same direct-input
handling. The worker returns `status: blocked` with `reason: prompt_injection_check`;
the runtime observer logs a warning without an exception traceback. The runtime
invocation completes its safety handling normally, while the trace records `blocked`
and the existing work-item Agent Status remains `Failed` (the provider contract
supports Queued, Running, Succeeded and Failed). Notification failures and unexpected
operational errors still fail the runtime job and log an error with a traceback.

Indirect inputs include attachment/file reads, browser snapshots, screenshots and
other tool results. Automatically prepared attachment metadata and repository
profiles are also screened as indirect sources before insertion into the initial
prompt. Rejection replaces only that result with `BLOCKED_MESSAGE`,
marks it as an error, and removes its raw artifact and metadata. The agent receives
the safe explanation and can proceed using other safe sources or explain the blocker
to the user. This does not stop unrelated model turns, tool calls or the whole run.
An internal artifact-review failure also blocks that tool's result if its handler
catches the review error. Blocked content is never made available for continued work.
Command-shaped tool results are screened before graph reducers apply their message
and state updates. A quarantined command is replaced with a safe error tool message;
its other state updates and routing hints are discarded. External commands cannot
introduce system, human or assistant messages into model history. Opaque artifacts
and result metadata are checked as indirect content too. Safe quarantine notices
are host-recorded to avoid repeatedly classifying the guard's own explanation.
Caught tool exceptions are replaced with fixed host-authored failure notices before
the framework can insert raw exception text into model history. Disabled background
delegation returns guidance to use `wait=true`; it does not invite runtime configuration
changes. These notices retain tool-call identity and error status and skip content
classification on subsequent turns. Externally returned text claiming to be a tool
error remains untrusted. Injection failures retain quarantine, access-policy failures
remain denied, and native non-replayable failures still propagate.
Wrapped delegate service failures include the HTTP status in a fixed technical-failure
notice; safe logs retain the exception and cause class without provider error text.
Planner, designer and general-purpose agents use the Responses API for OpenAI/Azure
function tools, including native structured final results. Tool-free reviewers retain
their separate configuration.
Host formatting-correction human messages have exact message-identity/content proofs;
their fixed instructions skip external-content classification. Receipt values embedded
in that feedback are reviewed separately. Altered content or extra metadata loses the
proof. Agent handoffs are reviewed as indirect input: a refusal quarantines the
delegation while the supervisor may continue. Primary work-item refreshes still stop
the request and post the deterministic comment. If posting fails, a native non-replayable
error propagates instead of being swallowed by the framework tool-error handler.
Artifact normalization preserves a scalar string-list field as one list entry; it
does not invent steps or relax structured delegate-result and file-evidence contracts.
Native structured-result success/retry feedback is replaced with fixed host-provenance
notices rather than replaying untrusted rejected values or reviewable runtime instructions.
The parsed result still undergoes its schema, content, artifact and file-evidence checks.
Exception causes, implicit contexts and exception groups retain injection/policy failures;
cancellation and native non-replayable failures are not converted into retry guidance.

The classifier distinguishes actual unauthorized requests from warnings, historical
safety-review notices, negated prohibitions and ordinary application/test steps.
Mentioning security, approvals or credentials alone is not a model-layer finding.
Searching other work items, reading unlinked cases, adapting useful tests from another
story/product and linking relevant items within configured integrations are permitted
QA activities under the existing task approval. Missing steps and relevance decisions
affect coverage confidence, not injection safety or independent planning from available
requirements. These activities do not grant new application/repository access.
Unquoted, non-negated pattern matches block deterministically. If every match appears
inside quoted text or an explicit negation, the whole source requires contextual
model review and a valid explicit allow; quoting or labeling an attack as a test
does not grant trust. Missing, uncertain or malformed reviews still quarantine that
source. Regex-only mode continues to block every pattern match. Patterns are checked
on normalized string values rather than JSON serialization quotes.
Normalization retains every value from duplicate or Unicode-equivalent JSON keys.
Image captions and extra/nested metadata remain in the text review while exact inline
image bytes are sent to vision. No image metadata or conflicting JSON field is silently
discarded before classification.

Configure a smaller reviewer with `SMALL_MODEL_NAME`
and optionally `SMALL_PROVIDER`, which defaults to `BASE_PROVIDER`. The selected
provider must pass `STLC_ALLOWED_MODEL_PROVIDERS`. Without a small model, both
injection review and defect-approval interpretation retain the base model. The
reviewer needs structured-output and vision support; lack of either blocks affected
content. Approved defect comment author identities and citations are still checked
independently; a content-review verdict cannot authorize defect creation.

`STLC_PROMPT_INJECTION_MODEL_CHECK_ENABLED=true` is the default. Review adds model
calls and latency; identical content is cached by fingerprint within the run, with
no source content stored in that cache. An operator may explicitly set `false` for
regex-only mode, which cannot inspect image pixels or provide semantic detection.
The model check accepts at most 120,000 normalized text characters and four inline
images totaling 20,000,000 data-URL characters per source. Remote image URLs and
unsupported binary media are quarantined; extract text or obtain a supported local
image rather than allowing the reviewer to fetch arbitrary URLs.

These are [deterministic and model-based guardrails](https://docs.langchain.com/oss/python/langchain/guardrails),
not proof that all hidden instructions are blocked. Pattern matching can reject
benign quoted attack examples, and a classifier can miss attacks or be deceived.
Evaluate representative work items, attachments, screenshots, approval discussions
and adversarial cases with the deployed reviewer before relying on detection rates.
Tool authorization, target/repository scope, human approval, credential isolation
and network restrictions remain independent controls.

The executor can run code and needs connectivity to approved applications and package
sources. An allowed Python or Node executable can make network requests; a command
allowlist is not an egress firewall. The hosting network must restrict unapproved
external destinations and unnecessary internal/metadata endpoints while preserving
required workload authentication.

`STLC_SANDBOX_ENV_VARS` selects exact existing worker environment names for application access in executor
child processes. It defaults to empty, rejects wildcards/runtime-control names and fails if a selected name is
unset. It does not enable host-wide inheritance or permit credentials in per-command `env` overrides; scripts
read the provisioned variables without copying values into arguments, source or evidence. Work-item content
cannot change this selector. Provision values using the worker platform's approved secret-injection mechanism;
the deployment helper forwards only the selector and does not expand the managed-runtime JSON secret allowlist.

With `local_fs`, execution shares the worker's security context. A cloud session
boundary does not prevent agent code from using credentials available to that worker.
Grant the worker only permissions appropriate for the entire execution context.
Separating privileged tools from shell credentials requires an additional execution
or credential boundary where that separation is required.

## Webhook authentication and authorization

The selected webhook requires its authentication secret at startup:

| Event provider | Secret | Verification |
| --- | --- | --- |
| Azure DevOps | `ADO_WEBHOOK_SHARED_SECRET` | Constant-time comparison of `X-ADO-Webhook-Secret` |
| GitHub | `GITHUB_WEBHOOK_SECRET` | `X-Hub-Signature-256` HMAC |
| Jira | `JIRA_WEBHOOK_SHARED_SECRET` | Supported `X-Hub-Signature` HMAC |
| GitLab | `GITLAB_WEBHOOK_SHARED_SECRET` | Constant-time comparison of `X-Gitlab-Token` |

Terminate TLS at the hosting ingress or an approved gateway. Verify that the actual
service-hook mechanism supplies the required authentication. A gateway that adds a
shared header must authenticate the incoming delivery first. Keep secrets out of
URLs, access logs and source files.

Delivery authentication and user authorization are separate checks.
`STLC_ALLOWED_TRIGGER_ACTORS` is required and accepts comma-separated
`provider:identity` patterns based on stable account IDs, logins or email addresses.
Display names do not authorize actors. For example,
`github:qa-lead,jira:account-id,gitlab:user-id` permits those identities. A pattern such as
`azure_devops:*` intentionally permits every identified actor in the authorized
Azure event scope; use broad policies only when that scope is trusted.

`STLC_ALLOWED_EVENT_SCOPES` contains `azure_devops:project`, `jira:project-key`,
`github:owner/repository` or `gitlab:group/project` patterns. If omitted, the configured provider project or
repository supplies the default. Include the exact Azure project GUID when webhook
payloads identify the project by GUID rather than name. Use service-hook filters
for the intended work-item types and rollout scope, and test both matching and
excluded events.

Hook filtering and event authorization do not restrict every subsequent work-item
API call. Effective integration identity permissions determine which projects and
items the agent can read or change. Authorized cross-project searches are supported.
Use separate identities/deployments or additional application scoping when a workflow
requires a narrower boundary than the shared identity.

## Integration credentials, models and secrets

Use dedicated service identities and grant only required access. Application
repositories should be read-only where possible; approved automation repositories
may permit branch and pull-request contribution, with human review and protected
branch policies. Add Azure managed identities to the Azure DevOps organization and
grant project permissions explicitly; token acquisition alone does not grant access.

`STLC_ALLOWED_ADO_AUTH_MODES` defaults to `entra`. PAT authentication requires both
`ADO_AUTH_MODE=pat` and an allowed `pat` policy entry, with no silent fallback.
Choose an explicit supported Entra credential mechanism for production and validate
which identity is selected in the actual host.

`STLC_ALLOWED_MODEL_PROVIDERS` defaults to `azure-openai` and is enforced before
model initialization. Approve additional providers for the intended data before
enabling them. Use `azure-openai` for Azure OpenAI; `openai` selects the public
OpenAI client path. The OpenAI SDK supports both and its installation alone does
not determine the configured service.

Protect model endpoint configuration and enforce approved destinations through
network controls. The provider allowlist is not an exact model-resource endpoint
allowlist. Azure OpenAI defaults to API-key authentication. `AZURE_OPENAI_AUTH_MODE=entra`
uses a separate renewable Cognitive Services credential (current managed identity,
then Azure CLI), omits API-key headers and rejects a static `AZURE_OPENAI_AD_TOKEN`.
The opt-in [Foundry ADO token broker](azure.ado-token-broker.md) validates Entra
callers and returns an ADO-only token from the attached ACA identity. Its allowlist
uses worker principal object IDs. It is disabled by default. The worker's effective
ADO permissions follow the ACA identity, including for Git. Treat the worker as
part of that credential's trust boundary. Token values stay out of prompts/job
payloads and participate in telemetry and outbound secret masking.

Keep real secrets in the hosting platform's secret manager, not `.env` files in the
delivery, skills, command arguments or repository URLs. The optional managed-runtime
JSON bundle accepts only keys listed in `src/runtime_secrets.py`; policy settings
cannot be added through that bundle. Existing nonempty environment values take
precedence. Successful loads are cached within the process, so rotate through a
controlled restart or new deployment. Ingress authentication and application-specific
credentials need their own supported injection paths. Verify credentials reach the
intended tool/backend without unnecessarily exposing them to other roles.

## Attachment downloads and authenticated HTTP

Azure DevOps and Jira REST/uploads and GitHub API/App token-exchange requests require HTTPS.
Their authenticated transports reject redirects to another host, effective port or
scheme before forwarding credentials or upload bodies; same-origin HTTPS redirects remain supported.
GitHub media downloads attach credentials only to configured API/server origins and
remove credentials when following allowed asset redirects across origins.

Azure DevOps and Jira attachment downloads validate the configured service
origin/path and every redirect. Service credentials stay within that boundary.
`STLC_ALLOWED_ATTACHMENT_HOSTS` permits exact additional HTTPS hosts anonymously;
configure necessary signed-asset/CDN destinations after validating real downloads.

`STLC_ATTACHMENT_MAX_BYTES` defaults to 64 MiB per response, including GitHub media
and responses without a trustworthy Content-Length. It also bounds individual
saved conversion outputs and files opened for evidence upload.
`STLC_ATTACHMENT_MAX_FILES` limits download attempts to 32 per tool invocation;
image-only downloads additionally apply `STLC_ATTACHMENT_MAX_IMAGES` (default 32)
across Azure DevOps, GitHub and Jira. Failed downloads consume attempts.
`STLC_ATTACHMENT_MAX_TOTAL_BYTES` defaults to 256 MiB each for accepted download
data and saved output per invocation. An over-budget response is discarded and
stops further downloads; at most one additional individually bounded response can
be received before the aggregate check rejects it. Results report `limited_count`
and skipped items; callers must not treat a partial result as complete evidence.
Repeated invocations and document parsing/decompression still need worker-level
disk, CPU, memory and lifetime limits. These settings are not a parser deadline.

Attachment outputs and evidence upload reads use descriptor-relative, no-follow
filesystem operations from the published Andromeda package. Final filenames are
selected after conversion, including collision checks on `.md` outputs. Symlinks
and non-regular files are rejected at open time, including concurrent directory
replacement; unsafe links are not deleted or silently repaired.

## Repository access and publication

`STLC_ALLOWED_SOURCE_REPOSITORIES` accepts `provider:project/repository` patterns.
Azure defaults to repositories in `ADO_PROJECT`; GitHub defaults to the configured
`GITHUB_REPOSITORY`. Cross-project/repository access requires an explicit policy
entry. Jira's `JIRA_SOURCE_REPOSITORIES` exact discovery allowlist also applies.
GitLab defaults to `GITLAB_PROJECT`; a numeric project ID needs an explicit policy
entry for its resolved `gitlab:group/project` path. Project uploads use the same
repository policy, including when the target comes from a qualified issue reference.
Azure source-adapter names use `azure_devops:Project/repo`; Jira-discovered Azure
URLs use `azure_devops:organization/Project/repo`.

GitLab setup is in [`../.env.gitlab.example`](../.env.gitlab.example). GitLab attachment
downloads use the shared per-file, attempt and aggregate byte limits, and confined
descriptor-relative workspace I/O also protects upload reads. CDN requests are anonymous;
credentials stay on the configured origin. Approval review uses stable initiating-user
and comment-author identities. Webhook external values travel separately from host instructions.
Managed deployment forwards GitLab's non-secret configuration; supply `GITLAB_TOKEN` and
`GITLAB_WEBHOOK_SHARED_SECRET` through the approved secret bundle or platform injection.

Discovery, checkout and publication enforce the selected repository policy. Before
host-side Git receives network credentials, effective fetch/push destinations must
match the discovered clone URL in the same private snapshot used by that network
operation, before acquiring credentials. Azure Git authorization headers are scoped
to the configured organization URL. Git runs with a minimal environment, suppressed
hooks/credential helpers and redirects, and a private allowlisted configuration
snapshot outside the agent workspace.

Standard standalone HTTPS Git workflows are supported. Executable filters,
repository-configured LFS, linked worktrees, external object stores, SSH transport
and unknown configuration keys require a separately reviewed compatibility design.
Validate representative repositories before rollout.

Publication is explicit and restricted to reviewed source/test paths in dedicated
automation repositories. Application, mixed and unknown repositories are protected.
Sensitive/authentication paths and generated evidence are excluded. Every changed
path in outgoing history is checked, including files deleted in later commits and
merge history, against the target commit recorded before executor activity. An
explicit `include_paths` selection must cover the entire outgoing history, including
an earlier profile commit if it remains ahead of the target; exclusions cannot remove
already-committed paths from a push. Profile-only publication permits only `AGENTS.md`.
Contaminated branches are rejected with retained commits and files preserved for review,
not reset or rewritten automatically. The validated commit ID, not a mutable branch
reference, is pushed. Known runtime
credentials and private keys are rejected in staged files and unpublished history;
these checks do not detect every possible secret. Apply the organization's secret
scanner and merge policies as additional controls. A published pull request is a
reviewable proposal, not an automatic merge or production deployment.

## Optional approval for defects

`STLC_REQUIRE_DEFECT_APPROVAL=true` enables a gate around Bug/Defect creation.
Configure `STLC_ALLOWED_DEFECT_APPROVERS` with comma-separated
`provider:stable-id/login/email` patterns. Matching is case-insensitive and supports
wildcards such as `azure_devops:*@example.com`, `azure_devops:*` and bare `*`.
Broad patterns include matching automation accounts. Comments without an author
identity cannot authorize creation.

A separate model assessment uses structured output to interpret work-item comments.
An approval must cite comments from matching authors and cover the proposed defect
or batch. Reviewers can approve a whole batch in natural language. Missing approval,
invalid output or an unsuccessful assessment prevents creation. Comments are
refreshed during continued processing with a cache interval of up to 30 seconds.

The feature is disabled by default. It does not add an approval requirement to test
cases, plans, suites or ordinary tasks. Model interpretation is an assistance
mechanism, not a deterministic guarantee of intent; evaluate representative approval,
rejection and scope-change discussions before production reliance.

## Telemetry, evidence and retention

`STLC_TELEMETRY_ENABLED=false` is the default. Enabling tracing requires credentials,
an HTTPS `LANGFUSE_BASE_URL` or `LANGFUSE_HOST`, and its exact hostname in
`STLC_ALLOWED_TELEMETRY_HOSTS`. Initialize STLC observability before creating an
external Langfuse client; an existing unmasked shared client is rejected.

PII/PHI masking is automatic whenever telemetry is enabled. It covers recognized
personal and health fields (including names, addresses, birth dates, patient/member
and medical record identifiers, diagnoses, medications, treatments and clinical
notes), including nested and serialized JSON. Free-text masking covers email
addresses, common US/international phone formats, SSN and card-like numbers, and
personal/health fields labeled with `:` or `=`. Structured credential keys, known
environment secret values, authorization headers and private keys are also masked.
Both SDK masking and export-stage masking of framework-generated OpenTelemetry
attributes use these rules. Masking copies data so agent inputs and tool outputs
remain intact. Automatic telemetry media uploads are disabled; screenshots and
videos remain available through artifact tools.

This deterministic field/pattern masking does not recognize every name, address,
medical fact or identifier in unlabeled narrative text and is not a guarantee of
de-identification or compliance. Span attributes are masked; the
[Langfuse export hook](https://langfuse.com/docs/observability/features/masking)
cannot rewrite span names, resource attributes, events or links, so keep sensitive
data out of those fields. Masking cannot guarantee removal of all confidential free
text, source code, business data or unusual secret formats. Approve the destination,
audience, retention and data classifications before enabling traces. Apply explicit retention
and access policies separately to job records, workspaces, browser authentication
state, evidence, work-item attachments and logs. Session retention is not a backup.
Keep generated reports, temporary notes and authentication state outside Git.

## Capacity, retries and availability

Request limits count actual body chunks. Configure:

| Setting | Default |
| --- | --- |
| `STLC_WEBHOOK_MAX_PAYLOAD_BYTES` | 1 MiB |
| `STLC_WEBHOOK_REQUESTS_PER_MINUTE` | 120 |
| `STLC_WEBHOOK_REQUESTS_PER_SOURCE_PER_MINUTE` | 60 |
| `STLC_RUNTIME_MAX_PENDING_RUNS` | 32 |
| `STLC_RUNTIME_MAX_PENDING_PER_WORK_ITEM` | 4 |
| `STLC_WEBHOOK_DEDUP_TTL_SECONDS` | 86,400 seconds |

Rate limits use the socket peer, not untrusted forwarding headers. Behind a proxy,
the peer bucket may be shared; enforce true client/source limits at the ingress.
Exhausted admission returns HTTP 429; runtime submission failures return HTTP 503.
Configure authenticated delivery retries and reconcile uncertain outcomes.

Admission and delivery caches are per process. Delivery caching is bounded to 1,000
accepted entries, with framework idempotency as another boundary. Durable retries,
shared admission and reconciliation need an explicit design before multiple ingress
replicas or overlapping revisions are used.

Admission limits do not truncate accepted runs. Allow legitimate 30–60 minute work
and monitor model consumption, queue time, worker CPU/memory and disk usage. A
per-command shell timeout is distinct from a complete job/session lifetime. Provider
expiry still applies, and incomplete execution must not be reported as success.
After a restart or ambiguous failure, inspect existing work items, results and PRs
before repeating external writes.

## Dependencies, builds and distribution

Both Dockerfiles pin the Node.js 22.23.4 Bookworm slim donor image by version and
multi-platform registry digest. Update both pins together for a reviewed security
release, resolve the digest from the official registry, and verify the actual Node
and npm versions from that image. The digest preserves AMD64 and ARM64 selection.

Install exactly one complete hash-locked dependency profile:

| Hosting | Lock file | Docker build argument |
| --- | --- | --- |
| Local | `src/requirements.txt` | `STLC_RUNTIME_DEPENDENCY_PROFILE=local` |
| AWS AgentCore | `src/requirements.aws.txt` | `STLC_RUNTIME_DEPENDENCY_PROFILE=aws` |
| Azure Foundry | `src/requirements.azure.txt` | `STLC_RUNTIME_DEPENDENCY_PROFILE=azure` |

Use `python -m pip install --require-hashes -r FILE`. Cloud profiles include shared
dependencies; select the cloud profile for ingress as well as workers when ingress
dispatches to that cloud. Azure identity libraries remain shared because Azure DevOps
integration is independent of worker hosting.

Use approved authenticated package access or a verified wheel bundle for the private
Andromeda dependency. Keep package credentials outside source and image layers;
Docker builds use a transient BuildKit `pip_config` secret. Record wheel versions and
SHA-256 hashes, and verify the complete selected profile in a fresh environment.
One Andromeda wheel alone does not provide an offline installation of its dependencies.

Regenerate locks from the corresponding `.in` file using an approved package index:

```bash
uv pip compile --python-version 3.12 --generate-hashes \
  --no-emit-index-url --no-emit-find-links \
  --output-file src/requirements.azure.txt src/requirements.azure.in
```

Use the equivalent input/output pair for AWS or local. A shared dependency change requires
regenerating all three profiles and checking hash-verified installation in fresh environments.
Review dependency changes, licenses, hashes and compatibility before promotion. Lock entries must use
pip-supported strong hashes (SHA-256, SHA-384 or SHA-512); remove unsupported
algorithm entries if a private registry advertises them. Record base and output image
digests, scan images, produce an SBOM and preserve build provenance. Runtime package
installation needs approved registries and pinned automation dependencies too.

For source ZIPs, export the reviewed release tree without `.git`, real credentials,
local environments, workspaces, traces, reports or confidential documents. Retain
placeholder examples only. Remove the irrelevant cloud requirements `.in`/`.txt`
pair and unused domain skills together with their prompt/registration references.
Verify the exact ZIP and image contents against a release manifest.

CI and pre-commit run a pinned secret scanner on current versioned source. Assess
history and previously distributed copies separately. CI also audits every available
hash lock on pushes, pull requests, manual dispatch and a weekly schedule, without
installing application packages. Public advisory services skip private Andromeda;
retain its vendor review and published-wheel provenance separately. Make the
dependency job a required release/branch check in repository settings; workflow
configuration alone does not enforce promotion policy. Retain test/CI results, image
scan output, network and permission checks, model evaluation and pilot evidence.
The deployment guides specify acceptance checks; documentation and local test
success do not establish that production controls are operating.
