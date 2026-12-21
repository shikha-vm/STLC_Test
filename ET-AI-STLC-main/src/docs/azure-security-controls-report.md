# ET AI STLC Security Controls and Azure Deployment Report

Date: 15 October 2026

## Executive overview

ET AI STLC applies layered security controls to the processing of work items, source repositories, test automation and execution evidence. The application includes authenticated webhook intake, configurable authorization policies, role-specific agent tools, guarded repository publication, protected attachment handling, credential controls, resource limits and security checks in the development pipeline.

The Azure deployment architecture complements these controls with Microsoft Entra identities, Azure Key Vault, HTTPS ingress, network restrictions, isolated hosted-agent sessions and controlled container delivery. Application safeguards and Azure configuration work together: application policy limits supported operations, while effective identity permissions and network boundaries limit what the running service can access.

This report distinguishes controls implemented in the solution from controls established during Azure deployment and operation. It describes the security baseline and associated validation requirements; it is not a certification or a statement that a deployed environment has already completed production acceptance.

## Azure service architecture

The reference architecture separates incoming event delivery from agent execution.

| Component | Function | Security role |
| --- | --- | --- |
| Azure Container Apps | Hosts the webhook ingress service | HTTPS entry point, managed identity, secret references and restricted ingress configuration |
| Microsoft Foundry Hosted Agents | Runs background agent jobs | Managed execution lifecycle and session isolation, with configured worker identity and network access |
| Azure DevOps | Supplies work items, repositories and test management | Project permissions, repository permissions, service-hook filters and pull-request governance |
| Azure OpenAI | Provides the configured language models | Approved Azure model resources, endpoint configuration and applicable Azure data-processing controls |
| Azure Key Vault | Holds webhook and runtime secrets | Identity-based secret access, access logging and managed secret lifecycle |
| Azure Container Registry | Stores approved service images | Controlled image access and release provenance |

Work-item identities determine stable runtime session identifiers, allowing related jobs to use the intended retained workspace. Microsoft documents per-session VM-isolated sandboxes for hosted agents. Session isolation is a platform boundary; the permissions available inside a session remain those of its configured execution context. [Microsoft Foundry hosted-agent documentation](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents).

## Controls implemented in the application

### Webhook intake and authorization policy

The service mounts the webhook router for the selected event provider. In the Azure DevOps profile, this is `/webhooks/azure-devops`, alongside the service health endpoint.

Azure webhook requests require the configured `X-ADO-Webhook-Secret`, compared using a constant-time comparison. Startup requires a webhook secret and an explicit trigger-actor policy. Separate checks evaluate the configured actor policy and permitted project/event scope before dispatch. Assignment and mention classification identify the events relevant to the automation account.

These application checks complement service-hook filters for work-item type, area and assignment or mention conditions. The Azure deployment must verify the actual delivery authentication. Where a gateway adds the application header, it must authenticate the original service-hook delivery before doing so; the shared secret must not appear in URLs or request logs.

### Configuration ownership

Integration selection, permitted model providers, repository access, trigger policies and Azure DevOps authentication modes are supplied through operator-controlled configuration. They are not exposed as agent tools or authorized by instructions in a work item, comment or repository file.

The deployment helper forwards an explicit allowlist of environment settings rather than copying the deployment process's entire environment. Planning is the default operation; cloud changes require the explicit deployment option. Configuration changes should be reviewed and versioned with the release.

### Agent roles and workspace execution

Agents receive tools appropriate to their responsibilities:

- The supervisor receives integration operations and read-only workspace tools.
- Planning and design roles can author workspace files without shell tools.
- General-purpose assistance uses read-only workspace tools.
- The execution role receives the configured workspace and shell profile for running automation.

Workspace policies include restrictions on symbolic links, file size, raw shell use, allowed commands, command output, background process count and command duration. The default execution backend is the isolated shell backend; the Azure deployment guide also supports `local_fs` when the whole hosted worker session is the accepted execution and identity boundary.

Role-specific tools are an application control, not separate Azure identities for each agent. External content remains untrusted task data. Prompt guidance is supported by tool policy, repository checks and deployment permissions; it is not a replacement for network or identity isolation.

### Azure DevOps credentials and secret handling

Azure DevOps authentication supports Microsoft Entra credentials, including managed identity and workload identity. REST and Git operations use the shared refreshable credential mechanism. Entra authentication is the default permitted mode. Personal access tokens require explicit configuration and policy approval, with no silent fallback following an Entra authentication failure.

The managed-runtime secret loader supports Azure Key Vault through an Azure credential. It accepts only documented bundle keys, rejects unsupported entries and does not replace existing nonempty environment settings. Successful loads are cached, so secret rotation includes a controlled worker restart or new runtime version.

Ingress and worker secret requirements are separate. The ingress webhook secret uses a Container Apps secret reference; the worker obtains its required runtime bundle independently. Application-specific test credentials require a separately approved injection path.

Azure OpenAI currently uses API-key configuration in this solution. The key is managed as a runtime secret; managed-identity support for Azure DevOps and Key Vault must not be interpreted as passwordless authentication for every connected service.

### Repository access and guarded publication

Source repository policy is checked during discovery, checkout and publication. Host-side Git operations use a minimal process environment and a private, allowlisted configuration snapshot. Credential helpers, repository hooks, executable configuration overrides and Git redirects are suppressed or rejected. Effective fetch and push destinations must match the approved discovery URL in the same snapshot used for the credentialed operation. Azure Git authorization headers are scoped to the configured organization URL.

Publication is an explicit supervisor operation for dedicated automation repositories. Application, mixed and unknown repository classifications are protected from this publication workflow. The publisher checks staged selection and outgoing commit history, including files deleted in subsequent commits and merge history. Sensitive authentication paths and generated execution evidence are excluded, and outgoing blobs are checked for known runtime credentials and private-key material.

The validated commit identifier is pushed rather than relying on a mutable branch reference. A prohibited historical path causes rejection while retained work is preserved for review. Profile-only publication is limited to the root `AGENTS.md` file. Approved source changes are proposed through a change request; the solution does not automatically merge them.

Azure DevOps branch protection, required reviewers and build policies provide the deployment-side approval boundary. Runtime repository permissions should deny direct modification of protected application branches.

### Attachment and authenticated HTTP protections

Azure DevOps API requests require HTTPS. Authenticated transports reject redirects that change the host, effective port or scheme before forwarding credentials. Attachment downloads validate destinations and each redirect. Additional approved attachment hosts receive anonymous requests rather than the configured service credential.

Attachment outputs and evidence upload reads use descriptor-relative, no-follow filesystem operations. Converted document filenames are selected before collision checking. Symlinks and non-regular targets are rejected by these operations, including replacement between path selection and file opening. Evidence reads also enforce the actual byte limit if a file grows after it is opened.

Per-response and per-invocation limits bound accepted attachment input and saved output. Failed downloads consume attempts. Over-limit content is rejected rather than silently truncated; results identify skipped items and limits. Repeated invocations, document decompression and parser CPU or memory consumption additionally require worker-level resource controls.

### Model destinations and data handling

The model-provider allowlist defaults to `azure-openai` and is checked before model initialization. Enabling another provider requires a configuration change. The approved Azure model endpoint, deployment and API version are established during deployment; the provider allowlist does not itself restrict every possible endpoint hostname.

Azure model resource selection must reflect the required processing geography, deployment type, content-filter settings and applicable data terms. Microsoft states that prompts and completions for models sold by Azure are not used to train generative foundation models without permission or instruction. Data processing locations and monitoring behavior depend on the selected service configuration, including Global or DataZone deployment choices. [Microsoft model data privacy documentation](https://learn.microsoft.com/en-us/azure/foundry/responsible-ai/openai/data-privacy).

### Observability and evidence protection

Optional STLC application tracing is disabled by default. Enabling it requires approved HTTPS telemetry destinations and credentials. Configured application exports mask sensitive structured keys, known secret values, authorization headers, private-key material and email addresses. Export-stage masking covers framework-generated spans sent through that configured pipeline, and automatic media export is disabled. Persistent application run traces are redacted before storage.

Azure platform diagnostics, Application Insights and other SDK exporters are governed separately through deployment configuration. Masking is not a universal filter for every stdout message or all confidential free text. Screenshots, videos, browser state and uploaded evidence require access restrictions, content handling and retention appropriate to their data classification.

### Optional defect approval

An optional control reviews approval before Bug or Defect creation. When enabled, it requires configured approver identities and a structured model assessment of comments covering the proposed defect or batch. Missing approval or an unsuccessful assessment prevents the gated creation operation.

This control is disabled by default and must be enabled deliberately. It does not apply to every integration write or require approval for ordinary test plans, test cases or tasks. Because interpretation uses a model, representative approval and rejection scenarios must be validated before operational reliance.

### Admission limits and execution continuity

Webhook middleware counts actual request-body chunks rather than relying only on `Content-Length`. Per-process request rates and runtime admission limits protect service capacity. Exhausted admission returns HTTP 429; a failed runtime submission returns HTTP 503 rather than reporting accepted work as successful.

Delivery caching, idempotency identifiers and workspace writer locks reduce duplicate or concurrent processing. These mechanisms do not establish exactly-once external writes. The Azure baseline uses one active ingress process and replica; shared admission and durable delivery or reconciliation are required before scaling across processes or overlapping revisions.

## Optional integrations in the Azure deployment

The presence of Jira, GitHub or other provider implementation code does not, by itself, activate those integrations, expose their webhook routes or grant access to their services. Integration capabilities are selected independently through environment variables.

The Azure-only profile explicitly selects Azure DevOps for all four roles:

```dotenv
STLC_WORK_TRACKING_PROVIDER=azure_devops
STLC_SOURCE_CONTROL_PROVIDER=azure_devops
STLC_TEST_MANAGEMENT_PROVIDER=azure_devops
STLC_EVENT_PROVIDER=azure_devops
STLC_RUNTIME_PROVIDER=azure
STLC_ALLOWED_MODEL_PROVIDERS=azure-openai
```

Under this configuration:

- The composition root invokes Azure DevOps factories for work tracking, source control and test management, not Jira or GitHub factories.
- Agent-facing integration tools come from the selected adapters; the model is not offered an operation to switch providers.
- The service mounts the Azure DevOps webhook router. Jira and GitHub webhook routes are not mounted.
- Jira or GitHub credentials, service-hook subscriptions and network permissions are not required and should not be provisioned.
- The deployment network policy separately restricts destinations to approved Azure, Azure DevOps, target-application and package services; provider selectors do not configure the firewall.

Accordingly, unused provider code is not an active Jira or GitHub integration exposure in this profile. Modules and shared dependencies can still be imported or installed; all shipped code and dependencies remain subject to normal vulnerability scanning, patching and release review. Provider selection is protected configuration, not a substitute for those supply-chain controls.

## Controls established during Azure deployment

The following controls complete the application baseline. Their effective configuration is recorded during deployment acceptance.

| Security area | Azure deployment control |
| --- | --- |
| HTTPS and ingress | Configure Container Apps with HTTPS and `allowInsecure=false`. Expose only approved service routes through the selected ingress or authenticated gateway. Apply source restrictions, gateway rate limits and WAF policies where required. Container Apps HTTPS ingress uses TLS 1.2 or 1.3. [Ingress documentation](https://learn.microsoft.com/en-us/azure/container-apps/ingress-overview). |
| Identity separation | Use distinct deployment, ingress and worker identities. Keep provisioning credentials outside the worker. Grant Azure RBAC and Azure DevOps permissions only for required resources and operations; validate the identity selected in the running container. [Azure DevOps identity guidance](https://learn.microsoft.com/en-us/azure/devops/integrate/get-started/authentication/service-principal-managed-identity?view=azure-devops). |
| Secret storage | Use Key Vault and identity-based access. Give ingress access only to its required secrets and runtime invocation scope; give workers access only to their required bundle. Configure rotation, access logging, recovery and network protection. [Key Vault guidance](https://learn.microsoft.com/en-us/azure/key-vault/general/secure-key-vault) and [Container Apps secret references](https://learn.microsoft.com/en-us/azure/container-apps/manage-secrets). |
| Network isolation and egress | Configure the supported Foundry outbound-isolation mode and VNet/private endpoint design. Restrict outbound access through supported network rules or an approved firewall/proxy. A private inbound endpoint or NAT gateway alone does not restrict outbound destinations. [Foundry networking guidance](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/networking-options). |
| Execution boundary | Use Foundry session isolation and the explicitly selected workspace backend. If the shell shares the worker identity, grant permissions safe for that whole context. Where policy requires separate shell and privileged-tool credentials, establish an additional execution or service boundary. |
| Encryption and data location | Use the applicable Azure service encryption-at-rest controls and approved regions. Select key-management options where supported and required. Verify storage, model deployment type and data-flow configuration; do not infer data residency solely from the resource group's location. |
| Resource containment | Size worker CPU, memory and disk for representative browser and document workloads. Set session lifetime, command limits and consumption alerts. Validate that required identity endpoints remain reachable while unnecessary internal and metadata paths are restricted. |
| Repository governance | Provision the automation identity in Azure DevOps. Grant read-only access to application code where appropriate and contribution rights only to approved automation repositories. Apply protected branches, required review and build checks. Event filtering does not replace API-level permissions. |
| Monitoring and retention | Configure protected diagnostic destinations, production log verbosity, security/availability alerts and explicit retention for jobs, workspaces, browser state, evidence and logs. Session persistence is not an evidence archive or backup policy. |
| Release governance | Deploy approved image digests from ACR, scan runtime and OS packages, retain provenance and a software bill of materials, and require applicable CI checks before promotion. Verify the exact image and source-package contents. |

## Secure build and delivery measures

The Azure profile uses a complete hash-locked Python dependency set in `src/requirements.azure.txt`. Installation enforces package hashes. Azure build instructions select this dependency profile for both ingress and worker images so their runtime requirements are consistent. The private Andromeda package is pinned to the required version and approved artifact hash.

The container build definition supplies private package configuration through a transient BuildKit secret rather than copying registry credentials into image layers. Container targets specify the non-root `appuser`, UID 10001, with a designated writable workspace. Build-context exclusions omit environment files, retained workspaces and traces, along with unrelated documentation and local development material.

CI includes a pinned source secret scanner and public dependency-advisory checks on pushes, pull requests, manual dispatch and a weekly schedule. Workflow actions are referenced by commit identifiers. Required-check enforcement and release promotion rules must be established in repository and pipeline policy.

Release requirements include approved base/output image digests, image and OS-package scans, provenance, package/license review and a software bill of materials. For offline delivery, the approved wheel bundle must cover the full selected lock, not only the private package. Source distributions must exclude real credentials, local environments, runtime evidence and confidential documents, and be checked against a release manifest.

## Baseline resource and policy settings

Values below are application defaults unless identified as deployment selections. Tuning must preserve the intended protection and be tested against representative workloads.

| Setting or control | Baseline |
| --- | --- |
| Runtime and integrations | Select Azure runtime and Azure DevOps for all integration roles |
| Model provider | `azure-openai` is the default allowed provider |
| Azure DevOps authentication | Entra is the default allowed authentication mode |
| Optional STLC tracing | Disabled by default |
| Webhook body size | 1 MiB maximum, counted from received chunks |
| Webhook request rates | 120 per minute globally and 60 per minute per socket peer, per process |
| Pending runs | 32 globally and 4 per work item, per ingress process |
| Delivery-cache lifetime | 24 hours, within process lifecycle and cache capacity |
| Individual attachment size | 64 MiB maximum per response, saved output or bounded evidence read |
| Attachment attempts | 32 per tool invocation; image-only tools additionally apply the 32-image limit |
| Aggregate attachment budgets | 256 MiB each for accepted downloaded data and saved output, per invocation |
| Shell command duration | 900 seconds by default, independently configurable from overall job/session lifetime |
| Ingress deployment | One active process/revision and one replica until shared coordination is established |
| Defect approval | Optional; enable explicitly and configure approved reviewers if required |

Application rate limits use the socket peer; the gateway must apply the intended original-source policy behind a proxy. Attachment budgets are not a network-wide transfer quota: an individually bounded response can be received before aggregate rejection. Platform limits additionally contain repeated calls and document parsing workloads.

## Verification evidence

The following implementation checks were completed on 15 October 2026 using synthetic credentials and local test fixtures:

| Check | Result |
| --- | --- |
| Application regression suite | 528 tests passed in the sanitized source snapshot; the complete suite also passed with the Azure dependency profile. |
| Focused security coverage | Tests cover authentication/policy behavior, body and admission limits, HTTP redirects, secret masking, repository publication history, Git destination races, attachment symlinks and bounded reads. |
| Azure-only integration selection | Confirmed that all integration roles select Azure DevOps, unselected Jira/GitHub factories are not invoked, their credentials are not required, and their webhook routes are not mounted. |
| Dependency installation | Fresh Azure hash-locked environment installed successfully; dependency consistency checks passed. Azure SDK client construction and synthetic OAuth token handling were checked without external calls. |
| Public dependency advisories | No known public-package advisory matches were returned for the reviewed locks. The private Andromeda package is outside public advisory-service coverage and requires separate provenance/vendor security review. |
| Source secret scan | No matches in the scoped current source scan. Release archives, image layers, deployed secrets and runtime evidence require their own checks. |

These checks establish dated implementation evidence, not the operating configuration of an Azure environment or the absence of all vulnerabilities. Production acceptance adds the deployment evidence below.

## Production acceptance and continuing operation

Before general intake is enabled, retain evidence that:

1. HTTPS routing and actual webhook authentication operate as designed, including denied missing/invalid credentials, unauthorized actors and excluded event scopes.
2. Only Azure DevOps adapters, routes and credentials are enabled for the approved profile; unused provider destinations are not permitted by egress policy.
3. The effective ingress and worker identities have the intended permissions and are denied access to unrelated secrets, projects, repositories and management operations.
4. Unapproved outbound destinations fail from the actual executor, including Python/Node and browser traffic, while approved model, integration, registry and test targets remain usable.
5. Normal attachments and reviewed automation publication succeed, while prohibited destinations and Git configuration are rejected. Protected branches and human review remain effective.
6. Synthetic secret values are handled appropriately in configured logs, traces and evidence. Model resources, processing geography, content filters and data-retention settings are approved.
7. Worker sizing, long-running jobs, duplicate deliveries, restart/session expiry and recovery are tested without blindly repeating external writes or discarding retained work.
8. The exact release images and source package pass the required scans and manifest checks, and rollback references are retained.

Continuing operation includes monitoring authentication failures, rate/admission rejections, identity errors, unusual destinations, queue time, model consumption and worker resource use. Changes to provider selection, permissions, network rules, secrets or images follow the approved change process. Upgrades retain known-good image/runtime references, reconcile outstanding work and refresh security scans before promotion.

## Implementation and operating references

- [Azure deployment and setup](azure.deployment.md) and [security configuration and operations](security.md).
- [Integration selection](../integrations/config.py), [adapter composition](../integrations/registry.py) and [service routing](../api.py).
- [Security policy](../security.py), [Azure DevOps authentication](../tools/azure_devops_auth.py) and [runtime secret loading](../runtime_secrets.py).
- [Agent tool and workspace policy](../agents/factory.py), [workspace I/O](../tools/workspace.py) and [attachment transport and limits](../tools/downloads.py).
- [Host Git controls](../tools/git_process.py), [guarded publication](../webhooks/agent_runner.py), [runtime admission](../runtime.py) and [webhook limits](../webhooks/limits.py).
- [Observability controls](../observability.py), [optional defect approval](../defect_approval.py), [security CI](../../.github/workflows/security.yml) and [container build](../../Dockerfile).
