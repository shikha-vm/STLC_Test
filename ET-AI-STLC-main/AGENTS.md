Purpose

- Operational guidance for AI agents and sub-agents working in this repository (facts only).

Documentation Updates

- Review documentation alongside code in every review, including README files, agent instructions, deployment/operations/security guides, API and configuration references, examples, etc.
- Flag and fix missing, outdated, inaccurate, incomplete, contradictory or unclear documentation and mismatches with implementation or verified behavior, including relevant gaps in documentation not modified by the change.

Integration architecture

- Provider-neutral protocols: src/integrations/contracts.py
  - Exact symbols: WorkTrackingAdapter, SourceControlAdapter, TestManagementAdapter, EventAdapter, IntegrationAdapterNotImplemented
- Canonical cross-provider values: src/integrations/models.py
  - Exact symbols: Capability, EventTrigger, ExternalReference, WorkItemContext, RepositoryReference, IntegrationEvent
- Environment selection: src/integrations/config.py
  - Exact symbol: IntegrationSettings
  - Independent selectors: STLC_WORK_TRACKING_PROVIDER, STLC_SOURCE_CONTROL_PROVIDER, STLC_TEST_MANAGEMENT_PROVIDER, STLC_EVENT_PROVIDER
  - Independent logical connections: STLC_WORK_TRACKING_CONNECTION, STLC_SOURCE_CONTROL_CONNECTION, STLC_TEST_MANAGEMENT_CONNECTION, STLC_EVENT_CONNECTION
- Composition root: src/integrations/registry.py
  - Exact symbols: IntegrationBundle, build_integration_bundle, build_event_adapter, validate_integration_settings, PROVIDER_REGISTRATIONS, DECLARED_PROVIDER_NAMES
  - Azure DevOps, GitHub, and Jira implement every adapter role. GitHub models test plans, suites, cases, and results with labeled issues, sub-issues, and comments. Jira models work items and test management with native issue keys, labels, issue links, and comments. Jira source control discovers only allowlisted, branch-specific repositories; it does not publish change requests. GitLab implements work tracking, source control and verified event ingress; native GitLab test management remains NotImplemented. Select another test provider or explicitly disable test management with none. Rally and Bitbucket selections fail with IntegrationAdapterNotImplemented.
- Declarative provider factories: src/integrations/factories.py
  - Exact symbols: AdapterFactoryContext, ProviderRegistration
  - Each provider module owns a REGISTRATION value. Implemented capability factory fields are callable; None is an explicit NotImplemented capability.
  - src/integrations/providers/__init__.py collects all provider registrations, including Azure DevOps, GitHub, Jira, GitLab and explicit disabled test-management registrations; registry.py consumes this shared catalog.
- Azure implementations: src/integrations/providers/azure_devops.py
  - Exact symbols: AzureDevOpsWorkTrackingAdapter, AzureDevOpsSourceControlAdapter, AzureDevOpsTestManagementAdapter
  - Azure work tracking produces WorkItemContext; Azure source control consumes that context, so the board and repository providers remain independently replaceable.
- Jira implementations: src/integrations/providers/jira.py and src/tools/jira.py
  - Exact symbols: JiraWorkTrackingAdapter, JiraSourceControlAdapter, JiraTestManagementAdapter, JiraEventAdapter
- GitHub implementations: src/integrations/providers/github.py and src/tools/github.py
  - GitHub Issues provide work tracking and issue-backed test management; repositories and pull requests provide source control.
- GitLab implementations: src/integrations/providers/gitlab.py and src/tools/gitlab.py
  - GitLabWorkTrackingAdapter, GitLabSourceControlAdapter and GitLabEventAdapter use canonical tools, project-qualified issue references, allowlisted repository discovery, and merge requests. GitLabTestManagementAdapter remains an explicit stub.
- Explicit disabled test management: src/integrations/providers/none.py registers NoOpTestManagementAdapter through provider factories.
- Declared typed provider skeletons: src/integrations/providers/{rally,bitbucket}.py
  - Each module defines `<Provider>WorkTrackingAdapter`, `<Provider>SourceControlAdapter`, `<Provider>TestManagementAdapter`, and `<Provider>EventAdapter`.
  - Skeleton base classes are in src/integrations/stubs.py and every operation raises IntegrationAdapterNotImplemented.

Patterns and roles

- Supervisor / agent factory: src/agents/factory.py implements creation helpers and config symbols used by agents.
  - Key factory functions (exact symbols): create_supervisor, create_supervisor_with_integrations, create_base_agents, create_coding_agents
  - Config / types referenced (exact symbols): SupervisorConfig, AgentConfig, ModelConfig, MiddlewareConfig, Supervisor
- create_supervisor_with_integrations(base_path: Path, project_override: Optional[str] = None, runtime_tools: Optional[List[BaseTool]] = None, integration_bundle: Optional[Any] = None) composes canonical adapter tools.
- Structured supervisor events use src/agents/streaming.py:supervisor_events and run_with_responsive_loop. It combines native astream(stream_mode="events") with Andromeda normalization to preserve native cleanup and avoid the historical structured-wrapper lock re-entry bug. Synchronous runners keep loop wakeups active through executor shutdown.
- The runner awaits each nested agent's native aclose() before cleaning up the shared WorkspaceSession once, including on stream failure, cancellation and safety stops. It uses close() only for agents without an asynchronous close method; ordinary close failures are logged without skipping the remaining cleanup.
- All roles share one Andromeda WorkspaceSession and workspace root with role-specific tool profiles. The test executor is a WorkspaceAgent with an isolated shell workspace by default.
- src/prompt_injection.py:PromptInjectionGuard extends Andromeda PromptInjectionMiddleware with structured small-model review inside model/tool wrappers, without adding graph recursion steps. It runs before wrapper-only summarization. src/agents/guarded_workspace.py:GuardedWorkspaceAgent also installs it on automatic executor coworkers. Direct work-item input is screened before graph execution; injection rejection posts DIRECT_BLOCKED_COMMENT through work_comment_add and stops the request. Unavailable or uncertain direct reviews post DIRECT_REVIEW_UNAVAILABLE_COMMENT instead. ReviewOutcome distinguishes pattern/model blocks from incomplete reviews; logs and blocked traces record only source, outcome, exception type and HTTP status, without raw provider errors or classifier reasoning. Strict API review schemas omit unsupported value constraints while local Pydantic validation retains them. Indirect tool results are replaced with BLOCKED_MESSAGE while agents can continue with safe sources. Refreshes of the primary work item and its approval comments remain direct inputs.
- src/agents/model_config.py:small_model_config selects SMALL_MODEL_NAME, with SMALL_PROVIDER defaulting to BASE_PROVIDER and the base model retained when no small model is configured. It is used for injection review and defect approval. STLC_PROMPT_INJECTION_MODEL_CHECK_ENABLED defaults true; false leaves regex-only checks without image-pixel review.
- OpenAI/Azure injection review keeps SDK retries disabled and permits one application retry for HTTP 500/502/503/504 or connection/timeout failures, with 250 ms backoff, per-attempt request timeout at most 30 seconds and a shared 60-second request-timeout budget. Parsed rejection/uncertainty/schema errors and whole agent jobs are not retried.
- PromptInjectionGuard exempts known todo/execution_receipts, work_search/test_plan_list, identity/team/iteration, directory/filename listing and filesystem mutation acknowledgement outputs from regex/model review. Exact response identity/content provenance preserves exemptions on later turns. Work-item details, file-content reads/searches, shell/browser output, attachments/images and unknown tools remain checked. Additional opaque payloads, forged message roles/state and inner review rejections retain quarantine; native todo state is exempt only when it reflects the call's arguments.
- src/webhooks/prompts.py:event_request_data separates external event values from host-authored instructions. Webhook ingress passes this data through runtime jobs; the runner reviews it and primary work-item fields before registering the exact assembled runtime prompt with InjectionReviewer. Only that registered human-message content skips redundant input classification; later external inputs and tool results still require review. Raw callers without separate request_data have their complete request screened. PII/PHI is allowed QA task data and is masked in telemetry rather than blocked; secret-disclosure and instruction-override attempts remain prohibited.
- Native Andromeda SkillsMiddleware is used directly. PromptInjectionGuard trusts native load_skill/read_skill_file results and recognizes their exact host-recorded content on later model turns; configured skills are exempt from injection review. Arbitrary tools with matching names and altered skill outputs do not inherit that trust. Other Command tool results are screened before graph updates; quarantined commands lose their state updates and routing hints. Tool diagnostics include tool_name, and direct-block traces retain collected tool events. Native ToolRuntime's default context typing can emit Pydantic warnings when Andromeda injects ExecutionContext; these warnings do not cause safety blocks.
- Cross-story QA discovery, reading unlinked cases, adapting useful tests and linking relevant items are permitted within configured integrations and existing task approval. Candidate mentions retain relevance/adaptation context; missing optional case details do not block independent planning. PromptInjectionGuard converts caught tool exceptions into fixed host-authored failure notices without raw exception text. Disabled background delegation suggests wait=true; access denials remain denied, injection errors remain quarantined and native non-replayable errors propagate.
- Planner/designer/general agents select OpenAI/Azure Responses transport for function tools and native structured final results. Tool-free reviewers keep their own transport configuration. Wrapped delegate HTTP failures produce a technical-failure notice and safe logs with the exception class, cause class and HTTP status.
- Host formatting-correction messages use exact message provenance and are not reclassified as external instructions; embedded execution receipts are reviewed separately. Child handoff inputs use an indirect review scope, so rejection quarantines the delegation without stopping the whole work item. Primary work-item refreshes remain direct. Failed deterministic-comment writes are native non-replayable failures and cannot be swallowed as successful safety handling. Artifact string-list fields normalize a single string to a one-item list without splitting or adding content.
- Native structured-result feedback is replaced with fixed host-provenance notices; parsed results still undergo schema, artifact and injection validation. Regex matches wholly inside quoted/negated content require explicit contextual model allow; other matches block deterministically, and regex-only mode blocks all matches. Normalization preserves duplicate/Unicode-colliding JSON keys and image metadata alongside pixels. Tool-error handling recognizes safety/policy failures through causes, contexts and exception groups, and leaves cancellation/non-replayable failures intact.
- src/agents/results.py validates every child-agent result through ValidatedDelegate, including executor coworkers and native background/follow-up paths. AgentConfig.response_format and WorkspaceAgentConfig.response_format use native structured schemas. The supervisor receives status, summary, artifact paths, evidence, blockers and executor case outcomes; file hashes, execution receipts and history proofs remain private. Role-specific contracts require existing confined artifact/evidence files; execution PASS/FAIL requires per-case assertions and runtime-recorded shell receipts. ResultEvidenceMiddleware and ResultPublicationMiddleware use wrapper hooks only and retain native message history for follow-ups. Native schema errors and application validation share one correction attempt, which cannot execute tools; invalid results return a fixed blocked result. The supervisor's publication wrapper requires validated, unchanged plan/design artifacts and matching case PASS/FAIL evidence. ResultRegistry is shared within one supervisor and retains bounded host-authored history proofs for follow-ups. Schemas and receipts do not prove business correctness or grant approval.
- Completed test-design cases and native artifact publication require a non-empty step-level or case-level expected result. Partial handoffs may retain incomplete drafts; supported cases can be published separately. Local normalizers reject malformed explicit identifiers and conflicting definitions sharing one logical/native case ID; identical cases may belong to multiple suites. These checks add no semantic-review model call and preserve the existing single correction attempt.

Tool registry

- Azure DevOps low-level client: src/tools/azure_devops.py
  - Consumer class (exact symbol): AzureDevOpsClient
  - Factory method (exact symbol): make_tools
- Jira low-level client: src/tools/jira.py
  - Consumer class (exact symbol): JiraClient
  - Factory method (exact symbol): make_tools
- Azure authentication: src/tools/azure_devops_auth.py:authentication_from_env selects preferred ADO_AUTH_MODE=entra or explicit pat using ADO_PAT. ADO_ENTRA_CREDENTIAL selects default, environment, managed_identity, workload_identity, azure_cli, or the opt-in Foundry-only broker. REST and Git share refreshable credentials; the Azure provider factory shares them across projects. src/tools/ado_token_broker.py caches ACA-issued tokens and renews before expiry; broker REST/download/Git authentication failures get one bounded renewal/retry, without retrying permission, redirect or generic transport failures.
- src/webhooks/ado_token_broker.py adds POST /auth/azure-devops/token to the existing API only when ADO_TOKEN_BROKER_ENABLED=true and STLC_RUNTIME_PROVIDER selects Foundry. It validates Entra signatures/issuer/tenant/audience/expiry and allowed worker object IDs, then uses a configured attached ACA managed identity for the fixed ADO resource. Dynamically held bearer tokens participate in telemetry masking and outbound publication checks.
- The Azure release helper accepts optional adoTokenBrokerManagedIdentityId plus ingress ADO_TOKEN_BROKER_MANAGED_IDENTITY_CLIENT_ID to attach a separate ADO identity alongside the platform identity. Image pulls, webhook secrets, queues and Foundry dispatch retain the platform identity. The ADO identity can be staged while the token endpoint is disabled.
- AZURE_OPENAI_AUTH_MODE=entra opts Azure OpenAI inference into a separate renewable Cognitive Services token provider (managed identity, then Azure CLI). api_key remains the default. Andromeda 1.3.0 forwards azure_ad_token_provider to its native Azure OpenAI SDK adapter for synchronous/asynchronous Chat Completions and Responses calls. This inference credential never uses the ADO broker token.
- Agent-facing tools use canonical names without provider prefixes. Groups include work_*, test_plan_*, test_suite_*, test_case_*, test_result_*, artifact_upload, repository_profile_publish, and repository_changes_publish.
- Azure `work_get` returns separate untruncated `acceptance_criteria`/`acceptance_criteria_html` and native `steps` action/expected pairs. `steps_complete=false` with `steps_warning` identifies malformed or unsupported/shared steps; do not replace unreadable lists. Supervisors retain source facts and a requirement-to-case assertion map in planner/designer handoffs and artifact `summary_markdown`. Read semantics and limitations are documented in src/integrations/README.md.
- Azure step reads preserve literal tokens/entities in unformatted or ambiguous markup; only balanced recognized HTML formatting is stripped. Step writes escape plain action/expected text for both ADO HTML and XML so full-list replacements retain literal placeholders.
- The adapter tool allowlist and input contracts are defined in src/integrations/tool_names.py (exact symbols: CANONICAL_INTEGRATION_TOOL_NAMES, CANONICAL_TOOL_CONTRACTS, validate_canonical_tool_schemas); IntegrationBundle rejects provider-specific names and incompatible canonical input schemas.
- Planner/designer external identifiers use external_plan_id, external_suite_id, and external_test_case_id.
- Filesystem and shell tool profiles are created from a shared Andromeda WorkspaceSession via WorkspaceSession.tools() in src/agents/factory.py.
- Application-specific guidance lives in domain skills, including src/skills/ims/SKILL.md and src/skills/guidewire/. Supervisor, planner, designer, general-purpose and executor roles discover the IMS skill through native SkillsMiddleware; shared prompts and supervisor skills remain application-neutral.

Entrypoints

- Project console scripts (src/pyproject.toml -> [project.scripts]):
  - src -> src.main:main
  - api -> src.api:main
  - azure-devops-webhook -> src.webhooks.azure_devops_webhook:main (shared FastAPI service alias)
  - jira-webhook -> src.webhooks.jira_webhook:main (shared FastAPI service alias)
  - github-webhook -> src.webhooks.github_webhook:main (shared FastAPI service alias)
  - rally-webhook -> src.webhooks.rally_webhook:main (NotImplemented stub)
  - gitlab-webhook -> src.webhooks.gitlab_webhook:main (shared FastAPI service alias)
  - bitbucket-webhook -> src.webhooks.bitbucket_webhook:main (NotImplemented stub)

Webhook endpoints

- Implemented Azure DevOps Service Hooks module: src/webhooks/azure_devops_webhook.py
  - Public symbols: WebhookConfig, AgentIdentity, AzureDevOpsEventAdapter, agent_identity_from_env, get_webhook_config, main, build_webhook_summary
  - Classification helpers (exact symbols): detect_assigned_to_agent_event, detect_comment_mention_event, classify_event(payload, config)
  - Purpose: classifies assignment to ADO_AGENT_IDENTITY_* and comment mentions matching ADO_WEBHOOK_MENTION_HANDLE; normalizes to IntegrationEvent; invokes the provider-neutral runner through managed runtime dispatch.
- Implemented Jira webhook module: src/webhooks/jira_webhook.py
  - Public symbols: WebhookConfig, main, build_jira_webhook_summary, work_item_reference_from_summary; JiraEventAdapter lives in src/integrations/providers/jira.py.
  - Purpose: classifies issue assignment to JIRA_AGENT_IDENTITY_* and comment mentions matching JIRA_WEBHOOK_MENTION_HANDLE; normalizes to IntegrationEvent; invokes managed runtime dispatch.
- Implemented GitHub webhook module: src/webhooks/github_webhook.py
  - Verifies X-Hub-Signature-256, classifies issue assignment and configured comment mentions, normalizes to IntegrationEvent, and invokes managed runtime dispatch.
- Implemented GitLab webhook: src/webhooks/gitlab_webhook.py verifies X-Gitlab-Token, normalizes issue/note events with stable initiating actor IDs and project scope, and uses shared managed-runtime dispatch.
- Shared FastAPI service: src/api.py
  - Dedicated ingress endpoints on /webhooks/azure-devops, /webhooks/jira, /webhooks/github, /webhooks/gitlab, and /health. Listens on STLC_WEBHOOK_PORT (default 8080).
- Service Bus ingress (ACA deployment): src/webhooks/service_bus.py
  - Active when both STLC_SERVICE_BUS_NAMESPACE and STLC_SERVICE_BUS_QUEUE are set; requires STLC_EVENT_PROVIDER=azure_devops.
  - Two-queue architecture: intake queue (no sessions) for ADO service-hook delivery, then session queue (sessions enabled, default stlc-work-items) for sequential per-work-item execution.
  - The intake router classifies/authorizes events and enqueues eligible ones to the session queue using the work-item ID as session.
  - /health returns 503 when Service Bus is enabled but not connected.
- Declared webhook skeleton modules: src/webhooks/{rally,bitbucket}_webhook.py
  - Standard symbols: WebhookConfig, normalize_event, create_handler, run_webhook_server, main
  - These entrypoints intentionally raise IntegrationAdapterNotImplemented until provider verification, normalization, and dispatch are implemented.

Managed runtime dispatch

- src/runtime.py defines build_runtime, bind_application, run_agent_job, submit_agent_prompt, close_runtime, and work_item_session_id.
- STLC_RUNTIME_PROVIDER selects local (default), aws/agentcore, or azure/foundry independently of executor STLC_WORKSPACE_BACKEND (isolated shell workspace by default).
- Webhook entrypoints return run_ref after Andromeda submission succeeds; submission failure returns HTTP 503; admission exhaustion returns HTTP 429.
- Local jobs retain existing ET_AI_STLC_WORKSPACE/workitems paths. Cloud jobs bind workspace="session" and use a stable hash of the canonical work-item identity for provider affinity.
  - STLC_RUNTIME_SESSION_GENERATION (optional) appends a validated namespace to the cloud session ID hash, enabling rollout to a new worker version without deleting prior workspaces.
- src/tools/workspace.py workspace_base_scope selects the invocation root through ContextVar without mutating process environment. The runner uses filesystem locks outside agent roots to serialize writers to each workspace.
- src/runtime_secrets.py loads optional allowlisted JSON credentials with provider identity. src/deploy_runtime.py plans by default; --deploy explicitly creates/updates cloud resources.
- Session workspace files and job records have distinct retention. STLC_RUNTIME_JOB_STORE defaults to memory; session opts into provider session storage. Runtime version/session expiry limits still apply.
- Handled direct prompt-injection stops return a worker result with status=blocked and reason=prompt_injection_check. The observer logs a warning without a traceback; traces record blocked. Work-item Agent Status remains Failed under the existing four-value provider contract. Notification failures and unexpected errors still fail the runtime job.
- Runtime tests: src/tests/test_runtime.py, test_runtime_cloud.py, test_runtime_ingress.py, test_runtime_secrets.py.
- Service Bus delivery settlement, payload limits, and dead-lettering: src/tests/test_service_bus.py

Provider-neutral agent runner

- Module: src/webhooks/agent_runner.py
  - Exact symbols: run_agent_prompt, schedule_agent_prompt, prepare_work_item_images, prepare_work_item_repositories, CheckoutResult
  - Work item identity remains an ExternalReference through dispatch, status, checkout, tracing, and change-request publication. The runner derives deterministic provider/connection-aware path/ref-safe keys; the explicit all-Azure profile retains previous numeric Azure workspace and branch names.
  - prepare_work_item_repositories(source_control: SourceControlAdapter, work_item: WorkItemContext, agent_workspace: Path) resolves canonical RepositoryReference values and creates stable checkouts under `<agent_workspace>/repos/<repo>-<repo8>-<branchhash8>`.
  - Existing checkouts are reused without discarding dirty progress; individual checkout failures are non-fatal.
  - The main supervisor may explicitly invoke repository_changes_publish. Only then are reviewed source/test paths in a dedicated automation repository committed to `agent/wi-<id>-<branchhash8>`, pushed, and opened or updated as a provider-native change request targeting the linked branch.
  - Sensitive/auth paths and generated run-local evidence are excluded and left in the workspace. Application/mixed/unknown repositories are protected.

Azure repository discovery

- AzureDevOpsWorkTrackingAdapter.get_work_item_context reads structured relations, field text, and comments.
- AzureDevOpsSourceControlAdapter.discover_repositories resolves, in order, Azure Branch artifact relations, Azure repository URLs in fields/comments, and natural-language repository/branch hints.
- Pull Request artifact relations are intentionally ignored as checkout inputs; an agent-created PR may be linked back to the work item and must not become a repository-discovery feedback loop.
- The Azure source adapter validates candidates through the configured organization, preserves cross-project Branch-link fallback, deduplicates repository-and-branch pairs, and attaches provenance to RepositoryReference.

Provider implementation ownership

- Implement provider API/auth/pagination/retry code in `src/tools/<provider>.py`.
- Implement the capability adapter and its factory in `src/integrations/providers/<provider>.py`, then populate only the implemented fields of that module's `REGISTRATION`.
- For a new provider, add its REGISTRATION to `src/integrations/providers/__init__.py`.
- Do not add provider conditionals to `src/integrations/registry.py`; it composes registered factories by capability.
- Implement and verify provider ingress in `src/webhooks/<provider>_webhook.py`. Add a FastAPI route in `src/api.py` only when verification and normalization are implemented.
- Canonical tool names and argument schemas are a cross-provider protocol. A provider adapter must match `src/integrations/tool_names.py`; changing that file is a coordinated core-contract change, not a provider-local implementation detail.

Configuration profiles

- src/.env.example documents all generic and Azure settings.
- src/.env.azure-devops.example is the explicit all-Azure profile for current behavior parity; it contains placeholders only and must not receive real credentials.
- src/.env.gitlab.example is the explicit GitLab profile (work tracking, source control, verified webhooks); test management must be independently selected or set to none.
- src/.env.jira.example is the explicit Jira profile (work tracking, source control, test management, webhook ingress). Both contain placeholders only and must not receive real credentials.
- Executor runtime variables use STLC_WORKSPACE_BACKEND, STLC_SANDBOX_NETWORK_ENABLED, STLC_SANDBOX_COMMAND_TIMEOUT_SECONDS, STLC_SANDBOX_EXTRA_COMMANDS, STLC_SANDBOX_ENV_VARS, STLC_SANDBOX_TOOLCHAIN_PATHS, and STLC_NODE_TOOLCHAIN_PATH. STLC_SANDBOX_ENV_VARS selects exact existing worker variables for executor application access.

Tests

- Integration contracts, provider stubs, configuration, Azure repository discovery, and canonical operations: src/tests/test_integrations.py
- Agent runner checkout/publication/lifecycle tests: src/tests/test_agent_runner.py
- Azure DevOps client tests: src/tests/test_azure_devops.py
- GitHub client/adapter tests: src/tests/test_github.py
- GitHub webhook tests: src/tests/test_github_webhook.py
- GitLab client, adapter, webhook and security tests: src/tests/test_gitlab.py, src/tests/test_gitlab_webhook.py, src/tests/test_gitlab_security.py
- Azure webhook tests: src/tests/test_azure_devops_webhook.py
- Jira client, adapter, and webhook tests: src/tests/test_jira.py, src/tests/test_jira_webhook.py
- Workspace/factory and prompt lifecycle tests: src/tests/test_agent_factory_workspace.py, src/tests/test_reuse_first_prompts.py
- Child result validation, execution receipts, native response_format, SDK requests, delegation/follow-up, publication and recursion tests: src/tests/test_agent_results.py, src/tests/test_agent_results_native.py
- Native skill trust, tool provenance/metadata, Command quarantine and interrupted trace tests: src/tests/test_prompt_injection_tools.py
- Review surface selection and costs across native sync/async/stream turns: src/tests/test_prompt_injection_surfaces.py

Where to look for more details

- Architecture and provider implementation guide: README.md and src/integrations/README.md
- Agent factory and prompts: src/agents/factory.py and src/agents/prompts.py
- Provider contracts and composition: src/integrations/
- Provider clients: src/tools/azure_devops.py, src/tools/github.py, src/tools/jira.py, src/tools/gitlab.py
- Durable runner: src/webhooks/agent_runner.py
- Tests: src/tests/
- Azure deployment infrastructure and CI: deployment/azure/

Security and dependency policy

- Operator-owned policy is in src/security.py. Trigger actors, event scopes, source repositories, model providers, and Azure authentication modes are checked independently. Work-item content cannot change these settings.
- src/observability.py initializes optional approved-host telemetry and masks SDK data and exported framework spans. Automatic media export is disabled; evidence artifact tools remain available.
- Selected webhooks require authentication and an explicit trigger actor policy at startup. src/webhooks/limits.py bounds actual request bodies and per-process request rates; src/runtime.py bounds admission without truncating accepted runs.
- Host Git operations authorize discovered remotes in the same private snapshot used for credentialed execution. Publication validates all outgoing history against the pre-executor target commit and reviewed paths, then pushes the validated commit ID. Hooks/credential helpers are suppressed; known runtime credentials/private keys are rejected.
- src/tools/git_process.py rejects repository executable/transport overrides. src/tools/downloads.py bounds individual responses, download attempts and aggregate accepted download/output bytes across providers. src/tools/workspace.py:workspace_filesystem uses Andromeda descriptor-relative no-follow I/O for attachment outputs and evidence upload reads. Jira REST/uploads require HTTPS and same-origin redirects.
- src/defect_approval.py optionally reviews natural-language batch approval before Bug/Defect creation, using structured LLM output and stable comment author identities. STLC_REQUIRE_DEFECT_APPROVAL defaults false; enabling it requires explicit STLC_ALLOWED_DEFECT_APPROVERS identity patterns, with wildcard support. Test cases and ordinary work items bypass this gate.
- Install one complete hash-locked profile: src/requirements.txt (shared/local), src/requirements.aws.txt (AWS), or src/requirements.azure.txt (Azure). Docker uses STLC_RUNTIME_DEPENDENCY_PROFILE=local|aws|azure. Remove the irrelevant cloud .in/.txt pair when preparing customer source zips.
- Deployment security and customer packaging guidance: src/docs/security.md. Security regression tests: src/tests/test_security.py. .github/workflows/security.yml scans available dependency locks on pushes, pull requests, manual dispatch and a weekly schedule; private Andromeda provenance remains a separate check.
- Cloud deployment/setup guides: src/docs/azure.deployment.md and src/docs/aws.deployment.md cover ingress, worker configuration, service hooks, identities, network controls and acceptance checks. The AWS guide explicitly configures VPC deployment instead of the helper's public-network default.
- Azure deployment tooling (Bicep templates, provisioning, image build, CI workflows): deployment/azure/ with its own README.md.
