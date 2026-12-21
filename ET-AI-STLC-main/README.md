# ET-AI-STLC

ET-AI-STLC is an Andromeda-based agentic software-testing lifecycle. The agents and orchestration use provider-neutral contracts for work tracking, source control, test management, and inbound events. Vendor APIs and payloads remain inside integration adapters.

Azure DevOps, GitHub, and Jira implement every adapter role. GitHub uses Issues for work tracking and test-management records, repositories/pull requests for source control, and signed issue webhooks for ingress. Jira models work items, test plans, suites, cases, and results with labeled issues, issue links, and comments. Its source adapter discovers explicitly approved repositories from issue text and relation URLs. GitLab implements Issues work tracking, repositories/merge requests and verified issue/note webhooks. Native GitLab test management remains unavailable: select an independent test provider, or explicitly choose `none` and use its supported issue-backed work-item mapping. Rally and Bitbucket remain typed adapter and webhook skeletons.

## Architecture

The runtime boundary is in [`src/integrations`](src/integrations):

- `WorkTrackingAdapter` owns work-item reads/writes, comments, attachments, agent status, and a canonical `WorkItemContext`.
- `SourceControlAdapter` resolves repositories from that canonical context, supplies transient Git authentication, and owns change requests.
- `TestManagementAdapter` owns native plans, suites, cases, runs, results, and evidence.
- `EventAdapter` normalizes a vendor webhook payload into `IntegrationEvent` before dispatch.

The capabilities are independently selected. A deployment can therefore use a Jira work item, a GitLab repository, and a separate test-management platform without changing supervisor prompts or the agent runner.

```text
provider webhook -> IntegrationEvent -> provider-neutral agent runner
                                            |
work tracker -> WorkItemContext -> source-control repository resolution
                                            |
                         canonical tools + STLC agents
                                            |
                  native work/test/change-request updates
```

Canonical cross-provider values live in [`src/integrations/models.py`](src/integrations/models.py): `EventTrigger`, `ExternalReference`, `WorkItemContext`, `RepositoryReference`, and `IntegrationEvent`. Provider payload dictionaries must not cross this boundary.

External work-item identifiers are opaque strings throughout the canonical layer and runner, so values such as Azure `123` and Jira `ABC-123` use the same lifecycle. The runner derives deterministic path- and Git-ref-safe storage keys without changing existing numeric Azure workspace or branch names.

## Provider status

| Provider | Work tracking | Source control | Test management | Webhook |
| --- | --- | --- | --- | --- |
| Azure DevOps | Implemented | Implemented | Implemented | Implemented |
| Jira | Implemented | Implemented (allowlisted repo discovery only) | Implemented (issue-backed) | Implemented |
| Rally | Stub | Stub | Stub | Stub |
| GitLab | Implemented (Issues) | Implemented | Stub; select another provider or `none` | Implemented |
| GitHub | Implemented (Issues) | Implemented | Implemented (issue-backed) | Implemented |
| Bitbucket | Stub | Stub | Stub | Stub |

Every stub has the complete protocol method shape and fails explicitly. This prevents a configured but unfinished provider from silently falling back to Azure DevOps.

## Configuration

Provider and logical connection selection use independent environment variables:

```dotenv
STLC_WORK_TRACKING_PROVIDER=azure_devops
STLC_SOURCE_CONTROL_PROVIDER=azure_devops
STLC_TEST_MANAGEMENT_PROVIDER=azure_devops
STLC_EVENT_PROVIDER=azure_devops

STLC_WORK_TRACKING_CONNECTION=azure-devops-work
STLC_SOURCE_CONTROL_CONNECTION=azure-devops-source
STLC_TEST_MANAGEMENT_CONNECTION=azure-devops-test
STLC_EVENT_CONNECTION=azure-devops-events
```

Use [`src/.env.azure-devops.example`](src/.env.azure-devops.example) for the explicit all-Azure profile that matches the current prototype, including webhook identity, status field, and executor settings. Copy its values into `src/.env` or export them through the deployment environment; never commit real credentials. [`src/.env.example`](src/.env.example) contains the full generic application configuration.

The Azure adapter uses `ADO_ORG_URL` and `ADO_PROJECT`. Microsoft Entra authentication is the preferred default (`ADO_AUTH_MODE=entra`), with managed identity, workload identity, service-principal certificate/secret, and local Azure CLI options. PAT authentication requires explicit `STLC_ALLOWED_ADO_AUTH_MODES=entra,pat`, `ADO_AUTH_MODE=pat` and `ADO_PAT` (renamed from `ADO_READ_PAT`; it is not read-only). Option 2, Entra, supplies refreshable bearer tokens for both REST and Git. See [Azure deployment and authentication setup](src/docs/azure.deployment.md) for configuration, identity provisioning and permission checks.

Foundry deployments can opt into `ADO_ENTRA_CREDENTIAL=broker` to retrieve renewable ADO tokens from the existing ACA API while keeping all tools and Git operations in Foundry. Azure OpenAI inference independently supports `AZURE_OPENAI_AUTH_MODE=entra`; API-key mode remains the default. See [the setup guide](src/docs/azure.ado-token-broker.md) for API authentication, deployment settings and expiry/retry behavior.

Selecting a currently stubbed capability fails at runtime composition before provider credentials are read. GitHub represents test plans, suites, cases, and results as labeled issues, sub-issues, and comments because GitHub has no native Test Plans product. Local result files are named in the result comment but cannot be uploaded through the GitHub Issues API. Connection names are logical identifiers carried in canonical references and traces.

GitHub accepts `GITHUB_TOKEN`, or `GITHUB_APP_ID` plus `GITHUB_PRIVATE_KEY`. Set `GITHUB_REPOSITORY=owner/repo` when the incoming work item does not already carry a GitHub repository namespace. The shared FastAPI service mounts the router selected by `STLC_EVENT_PROVIDER` on `STLC_WEBHOOK_PORT` (default `8080`). GitHub webhook requests at `/webhooks/github` require `GITHUB_WEBHOOK_SECRET`; assignment routing uses `GITHUB_AGENT_LOGIN`, and comment routing uses `GITHUB_WEBHOOK_MENTION_HANDLE`.

Jira Cloud authentication uses `JIRA_SITE_URL`, `JIRA_USER_EMAIL`, and `JIRA_API_TOKEN` (generated from the Jira profile API-token page). Agent status is tracked in issue labels by default; set `JIRA_AGENT_STATUS_FIELD` to a custom field key to use a custom field instead. Jira webhook requests at `/webhooks/jira` require `JIRA_WEBHOOK_SHARED_SECRET` and a matching HMAC SHA-256 `X-Hub-Signature` header; assignment routing uses `JIRA_AGENT_IDENTITY_UNIQUE_NAMES`, `JIRA_AGENT_IDENTITY_DISPLAY_NAMES`, or `JIRA_AGENT_IDENTITY_IDS`, and comment routing uses `JIRA_WEBHOOK_MENTION_HANDLE`. Jira does not host Git. If selecting Jira for source control, set `JIRA_SOURCE_REPOSITORIES` to comma-separated provider-qualified repository names, such as `github:acme/qa-tests` or `azure_devops:org/project/qa-tests`, and provide repository URLs with an explicit branch. Jira source discovery cannot authenticate or publish change requests; select the GitHub or Azure DevOps source adapter when those operations are needed. Standalone Jira issue and test-plan creation requires `JIRA_PROJECT` or a project supplied by the work item.

## Azure DevOps parity behavior

The Azure path preserves these runtime behaviors:

- assignment-to-agent and configured comment-mention webhook routing;
- queued, running, succeeded, and failed agent status updates;
- work-item comments, fields, tags, links, attachments, and image preparation;
- native Test Plan, suite, Test Case, result, evidence, and child-defect operations;
- durable per-work-item repository checkouts and stable work branches;
- guarded, explicit publication of reviewed automation changes with sensitive and run-local files excluded;
- active change-request reuse and draft/ready updates;
- non-fatal handling of individual repository checkout failures.

Completed test designs require an expected result for every case, either in a
step or the case-level `expected` list. Partial drafts can record unresolved
behavior, but cases without expected results cannot be published from artifacts.
Local validation also rejects malformed explicit identifiers and conflicting
definitions of the same case ID. These checks do not add a model review or prove
business correctness; see [result validation](src/docs/security.md).

Repository discovery is additive. The Azure work-tracking adapter first emits provider-neutral work-item text, comments, and relation URLs. The Azure source-control adapter then resolves, in order:

1. structured Azure DevOps `Branch` artifact relations;
2. Azure repository URLs in fields or comments, including branch query parameters;
3. natural-language hints such as `repository Project/ui-tests branch main`.

Candidates must resolve through the configured Azure DevOps organization before checkout. Duplicate repository-and-branch pairs are collapsed while preserving the strongest, earliest provenance.

Pull Request artifacts are deliberately not repository inputs. A PR may be linked to its work item after `repository_changes_publish`; treating that generated link as a checkout instruction could feed the agent's own output back into repository discovery. To request checkout, use a `Branch` artifact, an approved Azure `_git` URL (optionally with a branch query), or an unambiguous repository/branch statement in the work item or comments.

## Canonical agent tools

Agents use stable capability names rather than vendor-prefixed names. Important groups include:

- work tracking: `work_search`, `work_get`, `work_create`, `work_update`, `work_comment_add`, `work_tags_add`, `work_link`, `artifact_upload`, `work_attachment_add`;
- test management: `test_plan_*`, `test_suite_*`, `test_case_*`, `test_result_*`;
- repository publication: `repository_profile_publish`, `repository_changes_publish`.

Azure-specific low-level methods remain private to [`src/tools/azure_devops.py`](src/tools/azure_devops.py). Planner and designer artifacts use `external_plan_id`, `external_suite_id`, and `external_test_case_id` for portable native identifiers.

Azure `work_get` returns separate `acceptance_criteria`/`acceptance_criteria_html` and structured native Test Case
`steps` (`action`/`expected`) in addition to the description, comments and attachment links. Descriptions, Acceptance
Criteria, steps and selected comment text are returned without summary truncation. Check `steps_complete` before
replacing an existing case's step list; see the [read contract and limitations](src/integrations/README.md#azure-work-item-and-test-case-reads).
Planning/design handoffs retain source facts and a requirement-to-case assertion map in artifact `summary_markdown`.

The allowlist and exact input schemas are centralized in [`src/integrations/tool_names.py`](src/integrations/tool_names.py). `IntegrationBundle` rejects provider-specific names and schema drift, so a new adapter cannot leak tools such as `jira_issue_get` or silently redefine the arguments of `work_get`. Canonical IDs accept opaque strings; provider-specific integer conversion belongs at the adapter/client boundary. Provider teams must also normalize tool results to the established provider-neutral dictionaries instead of returning raw vendor payloads.

## Provider implementation guide

Provider work is intentionally split so different teams can implement it independently:

1. Put the low-level API client, authentication, pagination, retries, and vendor payload handling in `src/tools/<provider>.py`. This layer may use vendor terminology; agents never call it directly.
2. In [`src/integrations/providers/<provider>.py`](src/integrations/providers), replace only the relevant typed stub with a real adapter. Translate provider data into `ExternalReference`, `WorkItemContext`, `RepositoryReference`, `IntegrationEvent`, and normalized tool-result dictionaries. Leave unrelated capabilities as explicit stubs.
3. Add capability factory functions matching the types in [`src/integrations/factories.py`](src/integrations/factories.py). Factories resolve the logical `connection_id` to that provider's environment variables or secret/configuration store and construct the client privately.
4. Populate only the implemented fields of that provider module's `REGISTRATION = ProviderRegistration(...)`. Every provider, including Azure DevOps, is registered in [`src/integrations/providers/__init__.py`](src/integrations/providers/__init__.py). Add a new provider's registration there; existing providers are already listed. [`src/integrations/registry.py`](src/integrations/registry.py) selects each capability factory from that catalog without provider-specific imports or conditionals.
5. Advertise only implemented `Capability` values. Return the canonical tool names and match `CANONICAL_TOOL_CONTRACTS` exactly. If a needed operation is absent, propose a coordinated canonical-contract change rather than exposing a provider-prefixed tool.
6. Implement the provider webhook module under [`src/webhooks`](src/webhooks). Each implemented module exposes `WebhookConfig.from_env`, `normalize_event`, an `APIRouter`, and a `main` alias for the shared service. Verify signatures/secrets before normalization, emit `IntegrationEvent`, and dispatch the full `ExternalReference` rather than a bare ID.
7. Register the provider router in [`src/api.py`](src/api.py) only after verification and normalization are implemented. The shared service mounts the router selected by `STLC_EVENT_PROVIDER` and listens on `STLC_WEBHOOK_PORT`. Do not acknowledge unsupported configuration; startup/preflight must reject it. If a durable queue is introduced, persist the event before returning success.
8. Add contract tests covering declarative registration without Azure credentials, canonical tool names and schemas, opaque IDs, authentication isolation, pagination/retries, webhook verification, repository discovery, change-request idempotency, and explicit failure behavior.
9. Run the full regression suite. Azure behavior is the reference implementation, not a vendor schema to copy into the core.

Provider-specific terminology belongs only in adapter implementations and their tests. Agent prompts use work item, repository, test case, artifact, and change request.

## Entrypoints

Console scripts are defined in [`src/pyproject.toml`](src/pyproject.toml):

- `src` -> `src.main:main`
- `api` -> `src.api:main`
- `azure-devops-webhook` -> `src.webhooks.azure_devops_webhook:main`
- `jira-webhook` -> `src.webhooks.jira_webhook:main`
- `rally-webhook` -> `src.webhooks.rally_webhook:main` (stub)
- `gitlab-webhook` -> `src.webhooks.gitlab_webhook:main` (shared FastAPI service alias)
- `github-webhook` -> `src.webhooks.github_webhook:main`
- `bitbucket-webhook` -> `src.webhooks.bitbucket_webhook:main` (stub)

The FastAPI service exposes the configured Azure DevOps or GitHub webhook router. The implemented provider-specific console scripts are aliases for this shared service.

## Main implementation files

- [`src/agents/factory.py`](src/agents/factory.py): provider-neutral supervisor composition.
- [`src/agents/prompts.py`](src/agents/prompts.py): canonical agent behavior.
- [`src/integrations/contracts.py`](src/integrations/contracts.py): adapter protocols.
- [`src/integrations/registry.py`](src/integrations/registry.py): configuration and composition root.
- [`src/integrations/providers/azure_devops.py`](src/integrations/providers/azure_devops.py): implemented Azure adapters.
- [`src/webhooks/agent_runner.py`](src/webhooks/agent_runner.py): provider-neutral durable execution and publication.
- [`src/webhooks/azure_devops_webhook.py`](src/webhooks/azure_devops_webhook.py): implemented Azure event ingress.
- [`src/tests/test_integrations.py`](src/tests/test_integrations.py): cross-provider contracts and stub behavior.

Application-specific instructions live in domain skills: [`ims`](src/skills/ims/SKILL.md) for IMS
environment access and test context, and [`guidewire`](src/skills/guidewire/SKILL.md) for InsuranceSuite.
All agent roles can discover the IMS skill; its contents load only when selected for an IMS task.
Provision its application variables through the executor environment as described in the skill.

## Andromeda runtimes

STLC targets `andromeda==1.3.0` with hash-locked dependencies. The default remains
`STLC_RUNTIME_PROVIDER=local`: the webhook service runs jobs in its own process,
while the executor continues using `STLC_WORKSPACE_BACKEND=bubblewrap_process`.
Existing `ET_AI_STLC_WORKSPACE/workitems/<id>` checkouts and dirty progress remain
in place. There is no automatic reset, publication, or workspace deletion.

Both webhook servers submit the importable `src.runtime:run_agent_job` handler
through Andromeda. A matched webhook returns `run_ref` only after submission is
accepted; submission failure returns HTTP 503. Matching delivery IDs and job payloads provide idempotency within the configured deduplication window
and retained job records. Admission exhaustion returns HTTP 429 so the sender
can retry; accepted executions have no new elapsed-time or model-call cap. Follow-up deliveries use new jobs in the
same work-item session. The service logs terminal results and waits for accepted
local jobs on graceful shutdown. Forced process termination can still lose local
jobs and in-memory status; this is not a durable local queue.

After each run, the runner awaits nested agents' native `aclose()` methods on the running event loop before
cleaning up the shared workspace session once. Agents exposing only synchronous `close()` use that fallback.
Cleanup also runs after stream failure, cancellation or a handled safety block; an ordinary agent-close failure
is logged while the remaining agents and shared session still receive cleanup.

Jira delivery identity uses a canonical payload fingerprint rather than a timestamp
or issue ID, so simultaneous events for one issue remain separate jobs while
retries of the same event reuse the accepted run.

Install in TestBot using the authenticated private CodeArtifact index:

```bash
conda activate TestBot
python -m pip install --require-hashes -r src/requirements.txt
python -m pytest -q src/tests
python -m src.api
```

CI uses CodeArtifact and GitHub OIDC, matching GitHubAgent. It uses
`AWS_CI_ROLE_ARN` when set, otherwise the repository's existing `AWS_ROLE_ARN`.
The role must trust this repository and permit CodeArtifact reads. Optional
repository variables are `AWS_REGION`, `CODEARTIFACT_DOMAIN`,
`CODEARTIFACT_DOMAIN_OWNER`, and `CODEARTIFACT_REPOSITORY`. The old Git `PIP_TOKEN`
installation is no longer used.

Cloud hosting is optional and independent of the work-tracking provider:

| Hosting | Selector | Invocation coordinates | Retained workspace base |
| --- | --- | --- | --- |
| Local | `local` | Existing local configuration | `ET_AI_STLC_WORKSPACE` |
| AgentCore | `aws` or `agentcore` | `AWS_AGENTCORE_RUNTIME_ARN`, AWS region/identity | `/mnt/andromeda-workspace` |
| Foundry | `azure` or `foundry` | `FOUNDRY_PROJECT_ENDPOINT`, `FOUNDRY_AGENT_NAME`, Azure identity | `~/workspace` |

For cloud jobs, `workspace="session"` requests provider-managed storage. A stable
hash of provider, connection, namespace, kind, and work-item ID selects the
session. STLC's work-item folders and traces live below that session base.
Filesystem locks outside the agent roots serialize writers to the same workspace;
other work items can execute concurrently. Affinity retains files, not the Python
supervisor, model conversation, or background processes.

`STLC_RUNTIME_JOB_STORE=memory` is the default. `session` retains job-control
records outside the agent workspace across process restarts within a managed
session; configure the same value on the caller and deployment. In local mode,
these records live in `ET_AI_STLC_WORKSPACE/.runtime-jobs`, outside agent roots. Terminal records
are pruned on later submissions above 1,000 records. Job records and workspace
files have separate retention: pruning a job record does not delete its workspace.
Foundry resilient background execution is enabled for the optional Azure route;
its recovery can repeat side effects, so provider session records alone do not
guarantee exactly-once work-item updates or publications.

AgentCore session storage is Preview, expires after 14 idle days, and resets on a
runtime version update ([AWS filesystem lifecycle](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html)).
Foundry retains its session home across idle/resume according to its session
retention policy ([Foundry session management](https://learn.microsoft.com/azure/foundry/agents/how-to/manage-hosted-sessions)).
For preservation beyond these boundaries, use customer-owned persistent storage
or explicitly publish reviewed repository progress before the boundary. Existing
local workspaces are not automatically copied to a cloud session.

For cloud infrastructure, identity and network setup, service hooks, environment
variables and acceptance checks, follow the [Azure deployment guide](src/docs/azure.deployment.md)
or [AWS deployment guide](src/docs/aws.deployment.md). The AWS guide provides an
explicit VPC deployment path; the stock helper defaults to public networking.

For Azure Container Apps (ACA) deployments, [`deployment/azure/`](deployment/azure/README.md) provides Bicep templates, a CI-neutral provisioning script (`deploy.py`), image build (`build.sh`), and the Foundry managed-runtime bootstrap. The GitHub workflows `azure-build.yml` and `azure-deploy.yml` are CI wrappers around these tools. The ACA ingress path uses Azure Service Bus: ADO service hooks deliver to an intake queue, and a single ACA intake router forwards eligible events to a session queue that preserves per-work-item ordering. Direct webhook ingress remains available as an alternative.

Optional deployment tooling is in `src/deploy_runtime.py`; plans do not call cloud
APIs. Install the complete hash-locked `src/requirements.aws.txt` profile for AWS
or `src/requirements.azure.txt` for Azure. The default `src/requirements.txt`
contains shared application/integration dependencies and local runtime support.
The cloud profiles include the shared dependencies; install exactly the profile
you need with `python -m pip install --require-hashes -r <profile>`.
For customer zip packages, delete the irrelevant `requirements.aws.{in,txt}` or
`requirements.azure.{in,txt}` files. Keep `requirements.in` and `requirements.txt`.
Azure DevOps identity libraries remain shared because board/repository adapters
are independent of worker hosting. The `runtime-aws` and `runtime-azure` optional
extras in `src/pyproject.toml` support package installation; lock files are the
reproducible deployment path.
The shared Dockerfile has `webhook` (default) and `managed_runtime` targets. Build
AgentCore images for `linux/arm64` and Foundry images for `linux/amd64`, supplying
an authenticated pip configuration as a BuildKit secret named `pip_config`.
Set `STLC_RUNTIME_DEPENDENCY_PROFILE=azure` for Foundry; the Docker build argument
defaults to `local` for the webhook image:

```bash
docker buildx build --target managed_runtime --platform linux/arm64 \
  --build-arg STLC_RUNTIME_DEPENDENCY_PROFILE=aws \
  --secret id=pip_config,src=/path/to/private-pip.conf \
  -t <registry>/stlc:<immutable-version> .
python -m src.deploy_runtime --provider aws \
  --image-uri <registry>/stlc:<immutable-version>
```

A deployment needs a pushed versioned image and provider identity/networking.
AWS plans require `AWS_AGENTCORE_ROLE_ARN`; set `AWS_AGENTCORE_RUNTIME_ID` when
updating an existing runtime. Azure plans require the project endpoint and agent
name. Append `--deploy` to apply a reviewed plan. Host-specific Node/browser paths
must be replaced with paths available in the image. Bubblewrap needs user namespace
support in the target host; if it is unavailable, choosing `local_fs` is an explicit
operator decision. Browser binaries and target application connectivity must also
be provisioned for the chosen automation repository.

Worker credentials can be injected by the hosting platform or loaded through
`STLC_RUNTIME_AWS_SECRET_ID` (Secrets Manager), or
`STLC_RUNTIME_AZURE_KEY_VAULT_URL` plus `STLC_RUNTIME_AZURE_SECRET_NAME` (Key Vault).
These are JSON bundles restricted to the allowlist in `src/runtime_secrets.py`;
explicit environment credentials take precedence. They are loaded once per
process/reference. No credentials or local `.env` files are included in deployment
plans or images. Configure the worker's ADO organization/project, model settings,
and integration selectors as shown in the environment examples.

## Tests

The CI workflow runs `pytest` against `src/tests`. A self-contained local invocation is:

```bash
uv run --python 3.12 --no-project \
  --with-requirements src/requirements.txt \
  pytest -q
```

Leave `PLAYWRIGHT_BROWSERS_PATH` blank for normal STLC execution. Browser installs
then use the writable `.cache/ms-playwright` directory in the work-item workspace
(`/workspace/.cache/ms-playwright` in Bubblewrap, the actual work-item path in `local_fs`). Run
`npx playwright install chromium` through the executor's shell when the repository requires a new browser version.

`PLAYWRIGHT_BROWSERS_PATH=0` selects Playwright's package-local browser directory.
The shell tool also accepts this variable as a per-command `env` override; use
the same value for installation and execution. An existing host directory instead
selects a **read-only, pre-provisioned** browser cache. The agent cannot install
new versions into that mount, and removing the host directory while a session
uses it prevents that session's shell from starting. See [Playwright browser
management](https://playwright.dev/docs/browsers#managing-browser-binaries).

Preserve the repository's verified browser configuration. Otherwise use Playwright's managed browser rather
than a host `chromium-browser`/Chrome wrapper found on `PATH`; executable presence does not prove it can run
inside the executor. Match the Playwright package and installed browser revision. Use the repository lock and
install only missing dependencies; a new minimal test workspace may need:

```bash
npm install --save-dev @playwright/test
npx playwright install chromium
```

Application URLs and credentials can use any application-specific environment names. Set
`STLC_SANDBOX_ENV_VARS=APP_BASE_URL,APP_USERNAME,APP_PASSWORD` to select exact names already provisioned in the
worker environment. The default is empty. Values reach executor child processes through native shell policy,
without broad host-environment inheritance or per-command credential overrides. Scripts read `process.env` or
`os.environ`; use names, never values, in handoffs and evidence. Wildcards, runtime-control names and selected
but unset variables fail configuration. Provision values through the deployment's approved secret injection;
the deployment helper forwards the selector only, and the managed-runtime secret bundle's key allowlist is
unchanged. This is worker configuration, not a per-dispatch environment payload.

When page-by-page navigation is requested, instructions keep unresolved routes as partial design gaps rather
than publishing placeholder navigation cases as completed end-to-end coverage. Independent supported cases can
still be published. This is agent guidance, not a deterministic semantic publication gate.

## Security policy and customer packaging

See [security configuration](src/docs/security.md) for required actor/scope
authorization, model/authentication policy, telemetry approval and redaction,
network controls, and the security review disposition. Local credential files
are ignored; only placeholder `.env` examples should be shipped.

GitLab setup is documented in `src/.env.gitlab.example`. Webhook authentication
and the initiating actor/project policies are independent. Use `gitlab:group/project`
for event and source-repository scopes, and stable user IDs or usernames for actors.
Repositories are filtered before discovery API calls; issue/merge-request URLs are
not checkout inputs. Git credentials are scoped to the configured HTTPS origin.
Evidence uses project uploads rather than commits to source repositories.
GitLab task requests map to task-labeled issues and relation links through the REST
adapter; this does not claim native child-task hierarchy.
