# Azure deployment and setup

This guide deploys the webhook service to Azure Container Apps (ACA), workers to Microsoft Foundry hosted agents, images to Azure Container Registry (ACR), and secrets to Azure Key Vault. It describes the current application and Andromeda 1.3.0 integration. Run commands from the repository root unless stated otherwise. Commands are operator instructions; preparing this guide does not deploy resources.

Read [security configuration](security.md) alongside this guide. The current Markdown instructions supersede older deployment examples that use `BASE_PROVIDER=openai`, describe the removed legacy shell parser as enforced, or install the shared dependency profile for a Foundry deployment.

For reusable infrastructure templates, CI-neutral build/release commands and the
GitHub workflow setup, follow [repeatable deployment](../../deployment/azure/README.md).

## 1. Provision the network and identities first

Create an approved subscription/resource group, ACR, Key Vault and Foundry project in supported regions. Create a VNet-integrated ACA environment and choose Foundry's supported outbound-isolation option **before** creating the Foundry account/project. Validate regional support and required DNS/private endpoints against [Foundry networking guidance](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/networking-options). A private Foundry inbound endpoint does not restrict worker egress.

For controlled public dependencies, route outbound traffic through an approved firewall/proxy or the supported managed-network rules. Permit only required Azure model, Key Vault, registry, identity, Azure DevOps, application and package endpoints. A NAT gateway alone does not filter destinations. Maintain DNS/TLS access; avoid broad wildcard internet rules. If the selected Foundry networking mode cannot reach required SaaS endpoints under the intended restrictions, resolve that design before enabling intake.

Keep identities separate:

| Identity | Minimum responsibility |
| --- | --- |
| Deployment principal | Provision/update selected resources and assign approved execution identities. Do not make its credentials available to agents. |
| ACA ingress identity | Pull the webhook image, resolve its webhook secret, invoke/read the selected Foundry agent runtime. Add integration API permissions only if the ingress's actual behavior requires them. |
| Foundry worker identity | Pull its approved image, read its runtime secret bundle and use approved integration/application services. Give it no resource-management or unrelated secret access. |

Assign the intended worker identity using Foundry's supported identity setup and verify which identity `DefaultAzureCredential` actually selects in the hosted container. Do not assume the deploying user's identity or ACA identity is also the worker's. Prefer explicit managed identity for Azure DevOps where the host exposes the required credential mechanism. Follow [Azure DevOps managed-identity provisioning](https://learn.microsoft.com/en-us/azure/devops/integrate/get-started/authentication/service-principal-managed-identity?view=azure-devops).

Metadata and identity endpoints need special treatment: block unnecessary paths, but preserve the mechanism required for approved workload authentication. A shell sharing the worker context may acquire that worker's tokens. Therefore, its identity must be safe for the full agent execution context. If separate tool and shell privileges are mandatory, the current shared-context design needs an additional execution/credential boundary; network rules alone cannot promise it.

## 2. Prepare dependencies and container images

Use Python 3.12, Docker Buildx, Azure CLI and authenticated access to the private Andromeda package. A source ZIP needs either read-only package-registry access or an approved wheel bundle; it cannot build from the lock alone without the package. Do not distribute registry tokens, local virtual environments or an uncontrolled copy of site-packages.

On the deployment workstation, install the complete Azure lock with a transient authenticated pip configuration:

```bash
PIP_CONFIG_FILE=/secure/private-pip.conf python3 -m pip install \
  --require-hashes -r src/requirements.azure.txt
```

Use `Dockerfile.azure` for **both** targets: ingress itself needs Azure dispatch libraries. Supply the approved Andromeda wheel through a named build context; registry credentials stay on the builder. Replace registry/version placeholders and authenticate to the approved ACR before pushing.

```bash
az acr login --name <acr-name>
docker buildx build --platform linux/amd64 --file Dockerfile.azure --target webhook \
  --build-context stlc_wheels=./wheelhouse \
  --tag <acr-name>.azurecr.io/stlc-webhook:<version> --push .
docker buildx build --platform linux/amd64 --file Dockerfile.azure --target managed_runtime \
  --build-context stlc_wheels=./wheelhouse \
  --tag <acr-name>.azurecr.io/stlc-worker:<version> --push .
```

Use reviewed immutable digests in deployment, scan both images, sign/record provenance, and generate an SBOM. The Node.js donor is pinned to 22.23.4 by multi-platform digest in both Dockerfiles. Resolve and pin the remaining Python base-image tag in the release build definition. A versioned output tag alone does not make the base build reproducible.

The Azure worker target installs the pinned Playwright package, Chromium, headless shell, video support and OS libraries during the image build. Its lock is in `deployment/azure/playwright/`. Match the automation repository's Playwright version to this lock; browser revisions from different package versions are not interchangeable. `PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright` points to a cache readable by UID 10001. Keep executable test dependencies pinned and avoid global installs at runtime.

## 3. Configure Key Vault and the worker

`AZURE_OPENAI_ENDPOINT` and `AZURE_OPENAI_API_VERSION` can be set as non-secret worker
environment settings. Set them explicitly when deploying to a different inference
resource; they override legacy values in the runtime bundle. API keys stay in Key Vault.

Create separate secret references for ingress authentication and worker credentials. A worker runtime bundle can contain, for example:

```json
{
  "AZURE_OPENAI_ENDPOINT": "https://<approved-resource>.openai.azure.com/",
  "AZURE_OPENAI_API_VERSION": "<validated-api-version>",
  "AZURE_OPENAI_API_KEY": "<secret-value>"
}
```

Enter real values through the secure administrative workflow, not repository files, terminal history or deployment arguments. For managed-identity ADO access use these **non-secret worker settings** alongside the integration/policy block below:

```dotenv
STLC_RUNTIME_PROVIDER=azure
FOUNDRY_PROJECT_ENDPOINT=https://<account>.services.ai.azure.com/api/projects/<project>
FOUNDRY_AGENT_NAME=stlc-worker
STLC_RUNTIME_AZURE_KEY_VAULT_URL=https://<vault>.vault.azure.net
STLC_RUNTIME_AZURE_SECRET_NAME=stlc-worker-runtime
ADO_AUTH_MODE=entra
ADO_ENTRA_CREDENTIAL=managed_identity
STLC_ALLOWED_ADO_AUTH_MODES=entra
```

In a Foundry hosted container, `ManagedIdentityCredential` calls the platform's agent token service. It uses the current agent instance's identity by default; supplying an arbitrary service principal's client ID does not make that principal available. The token service rejects unsupported identity selections, and the project managed identity is not available to hosted-agent code. See [the hosted-agent token service identity selection rules](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agent-token-service#identity-selection). Keep the ACA ingress identity selection in its own configuration.

For a separate conventional service principal, select `ADO_ENTRA_CREDENTIAL=environment` and configure `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, and either `AZURE_CLIENT_SECRET` or `AZURE_CLIENT_CERTIFICATE_PATH`. This explicitly constructs `EnvironmentCredential`, which authenticates with that principal's secret or certificate and does not fall back to managed identity. `ADO_ENTRA_CREDENTIAL=managed_identity` does not consume a client secret. The principal must be enrolled in the Azure DevOps organization and have the required project/resource permissions independently of any Foundry role assignments. A `302` or `VS403283` message alone does not establish which identity was authenticated or why onboarding failed.

These `AZURE_*` names are shared with other Azure SDK clients, including the Key Vault bundle loader; the current ADO client has no separate service-principal environment namespace. Changing them can change Key Vault authentication as well. If the service principal's secret is supplied by the bundle itself, it is not yet available to authenticate the initial bundle read. Provide an approved credential before bundle loading, or implement separate ADO credential configuration while preserving the worker's bootstrap identity. Never silently fall back to a PAT.

Custom inference integrations based on `DefaultAzureCredential` can also select environment service-principal credentials before managed identity. The built-in `AZURE_OPENAI_AUTH_MODE=entra` option avoids that coupling: it uses current managed identity with Azure CLI fallback and never consumes the ADO client selector or environment service-principal credentials. Key Vault bootstrap still uses `DefaultAzureCredential`. Separate ADO-only certificate/secret settings are not currently supported; the broker mode below supplies a separate ADO credential without changing shared `AZURE_*` settings. See [Azure Identity credential chains](https://learn.microsoft.com/en-us/azure/developer/python/sdk/authentication/credential-chains).

The runtime bundle loader uses `DefaultAzureCredential` and caches successful loads. Existing nonempty environment values take precedence over the bundle. Do not put webhook or arbitrary application secrets into the bundle: `ADO_WEBHOOK_SHARED_SECRET` and custom application names are not accepted there. Supply the ingress secret using an ACA Key Vault reference. Supply application secrets through a validated platform injection path, or make a reviewed loader/environment-propagation extension.

Verify authentication settings in the deployed **worker**, not only the ingress or a local `.env` file. Deployment helpers forward the allowlisted non-secret variables; client secrets belong in an approved secret injection path. After changing worker configuration, deploy a new agent version and test in a new session: existing Foundry sessions retain their original version. The Azure deployment tooling's `sessionGeneration` setting can route new work to fresh sessions when a release requires it.

For the `azure-openai` model provider, `AZURE_OPENAI_AUTH_MODE=api_key` is the default and uses `AZURE_OPENAI_API_KEY`. The optional `entra` mode installs an independent renewable Cognitive Services token provider and omits API-key headers, even if a key remains configured. Both modes retain `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_VERSION` and the role's deployment name. Use the Azure OpenAI resource API endpoint expected by that client (for example, `https://<resource>.openai.azure.com/`), rather than a portal URL or the Foundry project endpoint. See [Entra inference setup](azure.ado-token-broker.md#optional-entra-authentication-for-llm-inference).

If ADO and model calls both report `302`, capture a separate failing request for each service before assuming a shared cause. Collect the exception class/message, request scheme/host/path, status and redirect `Location` scheme/host/path, with query strings, credentials and request content omitted. Check effective worker model-provider/endpoint settings and whether HTTP proxy variables or an approved access gateway are involved. A shared proxy or gateway is a hypothesis until the redirect destinations establish it; an ADO enrollment failure does not establish the cause of a model request failure.

### ADO authentication alternatives and collaboration

An app registration with a client secret is one option, not a Foundry requirement. Distinguish the identity used for model/Key Vault access, the identity used for outbound ADO API calls, and the identity or text alias used to route incoming work-item events.

| ADO access method | ADO identity used for writes | Status for this application in Foundry |
| --- | --- | --- |
| Direct Foundry agent identity | The enrolled agent identity | Existing `managed_identity` path. Requires successful ADO organization enrollment and resource permissions; a failed enrollment cannot be bypassed by token acquisition. |
| Conventional application with a certificate or secret | The application's service principal | Existing `environment` path uses shared Azure variables, which can affect Key Vault bootstrap. The opt-in inference credential is independent. |
| Workload federation/token exchange | The enrolled identity receiving the exchanged ADO token | Entra supports federation in supported trust configurations. The existing `workload_identity` path expects `AZURE_FEDERATED_TOKEN_FILE`; it does not establish a Foundry-agent-to-application or managed-identity trust. Verify that specific flow before selecting it. |
| ACA credential service using an attached managed identity | That managed identity | `ADO_ENTRA_CREDENTIAL=broker` uses the opt-in credential endpoint on the existing ACA API. Entra authenticates approved workers; the shared helper caches/renews ADO tokens for REST and Git. See [setup](azure.ado-token-broker.md). |
| ADO API service hosted on compute assigned the existing managed identity | That managed identity | The Foundry agent can call an authenticated service on ACA/Functions or other supported compute; that service calls ADO. This requires an additional service and integration changes. ADO operations then execute outside the Foundry worker. |
| Organization-scoped PAT | The PAT owner's user identity | Existing explicit `pat` path, subject to operator/organization policy. Set `ADO_AUTH_MODE=pat`, allow `pat` in `STLC_ALLOWED_ADO_AUTH_MODES`, and supply `ADO_PAT` securely. |
| Delegated user OAuth/remote ADO MCP | The delegated ADO user | Appropriate for attended sessions with user sign-in/consent. Current webhook jobs carry actor metadata, not the actor's delegated access token; this needs a different integration/authentication flow. |

The federation row is a conditional option, not a verified secretless recipe for a general Foundry hosted agent. In particular, the existence of federated-credential settings on a user-assigned managed identity does not establish that it accepts a Foundry agent assertion. [Entra federation guidance](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation) documents supported trust scenarios. Foundry also documents [user delegation](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/user-delegation); that is distinct from the autonomous service-hook flow implemented here.

The existing runner clones, fetches and pushes inside the worker through `SourceControlAdapter.git_auth_environment`, using the same ADO authentication object as REST. Broker mode preserves this design: the Foundry worker authenticates to the existing ACA API and retrieves a token plus expiry. Tokens remain in host memory and transient Git environments, outside job data and model-visible content. Explicit authentication failures get one renewal/retry. The API validates the caller's Entra token and allowlisted principal object ID, then uses a fixed attached ACA identity and ADO audience. The feature is disabled by default and limited to Foundry deployments. See [the broker deployment and inference guide](azure.ado-token-broker.md).

The ADO bearer token carries the managed identity's effective ADO permissions; it is not repository-scoped merely because a job names one repository. Protect Foundry as part of this credential's trust boundary and grant narrow ADO permissions. Dynamically acquired tokens participate in masking and outbound secret checks. The returned expiry controls renewal; the API does not choose the Entra token lifetime. Broker mode keeps model/Key Vault authentication separate and refuses redirects, permission-denial retries and PAT fallback.

If ADO tokens must remain in ACA, the service must instead handle repository transfer or Git transport. For example, it could clone an approved branch at a recorded commit and deliver a [Git bundle](https://git-scm.com/docs/git-bundle) for a local worker checkout. Fetch/update and publication would need corresponding transfer operations that preserve dirty progress and the existing path/history/remote authorization checks. A ZIP snapshot provides files but not the Git history/refs required by the current publication workflow. Neither a Git transfer service nor a Git proxy is implemented by the current adapter.

Azure roles such as AcrPull, Foundry User and Storage Blob Data Reader authorize resource operations after authentication; they do not make the identity available to arbitrary code. A user-assigned managed identity can be assigned to an ACA application, which then exposes a local token endpoint for that identity. Foundry User on a Foundry resource does not make the identity selectable inside a hosted-agent sandbox. The documented [managed-identity-to-application federation flow](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-config-app-trust-managed-identity) also starts with a managed identity already assigned to the workload's compute; it does not establish the reverse Foundry-agent-to-managed-identity flow.

The comment tool sends comment text using the selected ADO credential; it does not select or override the author. Read the returned comment's `createdBy` identity to verify the actual ADO account and display name. An application credential authenticates as the service principal; a PAT authenticates as its owning user. Changing a certificate, secret or federated credential for the same principal does not intentionally change that principal's ADO identity. See [the comment API](https://learn.microsoft.com/en-us/rest/api/azure/devops/wit/comments/add-work-item-comment?view=azure-devops-rest-7.1).

ADO enrollment/API permissions do not establish native **Assigned To** or **@mention** picker support for an application principal. Verify these features in the customer's organization before promising the same UI workflow. Microsoft's [mention guidance](https://learn.microsoft.com/en-us/azure/devops/organizations/notifications/at-mentions?view=azure-devops) describes user/group mentions; application identities do not have user mailboxes.

Service-hook delivery and outbound ADO authentication are configured independently. `ADO_AGENT_IDENTITY_IDS` contains identity IDs from **ADO event payloads**, not assumed Entra client/object IDs. The same identity settings match assignments/native mention tokens and suppress self-authored events; include the actual API writer's ADO ID when configuring a separate routing identity. `ADO_WEBHOOK_MENTION_HANDLE` also matches literal comment text, so `@stlc-bot` can be an application command alias without being a native ADO mention. That alias does not create a directory identity or email notification. The upstream comment subscription must deliver those comments instead of filtering exclusively on a native mention that does not exist. Retain trigger-actor/event-scope policy.

Validate credential changes with a pilot work item: confirm the comment's author, a human's assignment/comment trigger, suppression of the writer's own events, and required Test Plans/repository/publication operations. The current unit tests verify routing of supplied payloads, not whether the live ADO UI exposes a service principal in identity pickers. Keep the model credential provider unchanged during that pilot. Model inference defaults to API keys; `AZURE_OPENAI_AUTH_MODE=entra` opts into an independent renewable provider supported by Andromeda 1.3.0. Verify the deployed image and inference permissions during the pilot.

To validate an existing user-assigned identity from ACA, obtain its identifiers first:

```bash
az identity show --resource-group <identity-resource-group> \
  --name <identity-name> \
  --query '{resourceId:id,clientId:clientId,principalId:principalId,tenantId:tenantId}' \
  --output json
```

In the container app's **Settings > Identity > User assigned**, add that identity if it is not already assigned. Use the returned resource ID for attachment, client ID for the SDK selector, and principal ID for Entra/ADO provisioning checks. If ACA `identitySettings` restrict availability, the identity must be available to the main container (`Main` or `All`), rather than `None` for platform-only ACR pulls. See [ACA identity configuration and availability](https://learn.microsoft.com/en-us/azure/container-apps/managed-identity).

Run an explicit credential check **inside that ACA app**, without changing shared `AZURE_*` settings:

```python
from azure.identity import ManagedIdentityCredential

ado_credential = ManagedIdentityCredential(client_id="<managed-identity-client-id>")
ado_token = ado_credential.get_token("499b84ac-1321-427f-aa17-267ca6975798/.default")
# Send ado_token.token only as the Authorization bearer token to Azure DevOps.
# Do not print it. Token acquisition alone does not verify ADO permissions.
```

This diagnostic does not change the repository's environment-variable contract or move its ADO tools out of Foundry. Using ACA for production ADO calls still requires the authenticated service and integration changes described above.

Choose the executor workspace backend explicitly. `local_fs` can be used when the operator accepts the **entire Foundry worker session** as the execution/identity boundary; it does not separate the shell from the worker. If the isolated shell backend is selected, verify host support for its isolation mechanism. Do not enable privileged containers to make it start.

## 4. Plan and deploy the Foundry worker

Load only reviewed operator configuration into the deployment process. The helper forwards an explicit environment allowlist; verify the plan contains every necessary non-secret setting. Azure model endpoint/version are supplied through the allowed worker bundle in this example.

```bash
set -a
. /secure/stlc.worker.env
set +a
python -m src.deploy_runtime --provider azure \
  --image-uri <acr-name>.azurecr.io/stlc-worker@sha256:<digest>
```

The command plans by default. It does not provision ACR, Key Vault, ACA, network rules, integration permissions or all identity assignments. Inspect the plan, then apply it deliberately:

```bash
python -m src.deploy_runtime --provider azure \
  --image-uri <acr-name>.azurecr.io/stlc-worker@sha256:<digest> --deploy
```

Record the returned deployment/version and verify the Foundry agent is healthy. The current helper uses a 1-vCPU/2-GiB worker configuration. Load-test browser workloads; larger supported CPU/memory settings require a reviewed provider-configured deployment using `AzureHostedAgentsConfig`, rather than an invented environment variable. Retest after changing worker versions. Session workspace and job records are separate; do not treat session storage as indefinite evidence retention. See [hosted-agent storage and sizing](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/hosted-agents).

## 5. Deploy the ACA ingress

Use an approved, existing ACA environment with the planned VNet, routes, DNS and ingress controls. Give a user-assigned ingress identity image-pull permission and read permission for the dedicated webhook secret. Configure it to invoke the approved Foundry project/agent. Keep the service hooks disabled until validation completes.

In ACA, create the app with the webhook image, target port 8080, HTTPS ingress (`allowInsecure=false`), one active revision and minimum/maximum replica counts of one. External ingress is needed when Azure DevOps SaaS cannot reach an internal endpoint; an approved reachable gateway can front an internal app. Expose only required webhook/health routes at the gateway, with body/rate limits and request logging that excludes credentials and payload content.

Set the ingress environment to the reviewed integration/policy block and these hosting values: `STLC_RUNTIME_PROVIDER=azure`, `STLC_RUNTIME_JOB_STORE=session`, `FOUNDRY_PROJECT_ENDPOINT`, `FOUNDRY_AGENT_NAME`, and the ingress's `AZURE_CLIENT_ID` if required. It does not need the worker's model key. Configure this Key Vault reference in the app definition:

```yaml
configuration:
  secrets:
    - name: ado-hook
      keyVaultUrl: https://<vault>.vault.azure.net/secrets/stlc-ado-hook
      identity: <ingress-user-assigned-identity-resource-id>
# Under the webhook container's env list:
# - name: ADO_WEBHOOK_SHARED_SECRET
#   secretRef: ado-hook
```

This is a fragment, not a complete ACA resource definition. In the portal, the equivalent is **Secrets → Key Vault reference**, followed by **Containers → Environment variables → Secret reference**. Set the remaining non-secret variables there or in the reviewed IaC definition. [ACA secret-reference setup](https://learn.microsoft.com/en-us/azure/container-apps/manage-secrets) documents identity requirements and rotation behavior. Configure startup/readiness/liveness probes against `/health`; startup failure usually means missing secret, actor policy, cloud dispatch configuration or identity access. Do not use a multi-worker ASGI command: run the image's `python -m src.api` entrypoint.

Retain the generated HTTPS hostname and configure the service hooks described below. Single-replica ingress preserves the current process-local admission/cache assumptions; it is not a high-availability design. Plan durable delivery and reconciliation before scaling.

## Optional Service Bus intake and work-item ordering

Azure DevOps service hooks can send first to an ordinary Service Bus queue,
for example `stlc-events`. Configure **Send as non-serialized string**, and retain
all resource/message details. Use a queue-scoped **Send-only** SAS policy. For
the legacy ADO connector, remove the `EntityPath` field from the connection
string and set the queue name in its separate field; the policy remains scoped
to its original queue. Do not enable sessions on this intake queue: the native
ADO connector cannot assign a work-item session ID.

ACA routes eligible, authorized events to a separate queue, `stlc-work-items`,
created with sessions and duplicate detection enabled. Its session key includes
the integration connection and native ADO work-item ID. Project-name/GUID aliases
do not split one ADO work item into multiple sessions. Intake routing runs in one
process and preserves arrival order into the work-item queue.

Set these non-secret variables on ACA only:

```dotenv
STLC_SERVICE_BUS_NAMESPACE=your-namespace.servicebus.windows.net
STLC_SERVICE_BUS_QUEUE=stlc-events
STLC_SERVICE_BUS_WORK_QUEUE=stlc-work-items
STLC_SERVICE_BUS_MAX_CONCURRENT_WORK_ITEMS=4
```

Give ACA's managed identity **Azure Service Bus Data Receiver** on the intake
queue, and **Azure Service Bus Data Sender** plus **Azure Service Bus Data
Receiver** on the work-item queue. It does not use the hook's SAS key. Keep one
ACA replica and one ASGI process. Concurrent work-item receivers are bounded by
the lower of the configured concurrency and runtime admission capacity.

Each receiver holds an exclusive broker session until the current Foundry run
reaches a terminal status, renewing its lease throughout execution. Its run
reference is stored in broker session state before waiting. After an ACA restart,
it reattaches the recorded run before starting a later event. Work items can run
in parallel; events for one item execute sequentially. Temporary submission/status
failures retain the event or session; invalid/unauthorized events are dead-lettered.
Job failure is a terminal outcome, not an automatic replay of external writes.
After five consecutive runtime status failures, the receiver releases its broker
session and reconnects. The stored run reference remains intact, so recovery
reattaches the existing job before advancing. Readiness is unhealthy while status
is unavailable; a failure to retrieve status never counts as a completed job.
Session order is enqueue order, not a guarantee about external event timestamps,
and broker deduplication/runtime recovery do not guarantee exactly-once side effects.

The `/health` probe returns 503 until intake and work-item receivers can connect.
Disable overlapping direct webhook subscriptions when cutting over to this path.
Existing local workspaces are not migrated automatically.

`Dockerfile.azure` supports the approved local Andromeda wheel without distributing
private package-registry credentials:

```bash
docker buildx build --platform linux/amd64 --file Dockerfile.azure \
  --build-context stlc_wheels=./wheelhouse --target webhook \
  --tag <registry>/stlc-webhook:<version> --push .
docker buildx build --platform linux/amd64 --file Dockerfile.azure \
  --build-context stlc_wheels=./wheelhouse --target managed_runtime \
  --tag <registry>/stlc-worker:<version> --push .
```

The wheel must match the hash lock. Other dependencies come from the configured
public index; fully offline builds still require the complete wheelhouse described
below. The Foundry target includes Playwright 1.61.1, Chromium (including its
headless shell and video dependency), and required OS libraries. The npm lock is
in `deployment/azure/playwright/`; update it alongside the automation repository's
Playwright version. `PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright` selects a shared
cache readable by UID 10001 and discovered by the executor's native workspace
configuration. The webhook image does not include browser binaries. Verify a
non-root browser launch in the built worker image and again in Foundry; the local
launch alone does not establish hosted executor isolation or application access.

Foundry mounts its persistent session at `$HOME=/home/session`. The managed
runtime target starts a fixed Python bootstrap in isolated mode, initializes only
that mount's directory ownership, and permanently drops supplementary groups and
UID/GID to 10001 before starting Andromeda. The webhook target starts as appuser
directly. Keep the session home persistent: changing it to `/tmp` would discard
the native job records needed for queue recovery. Verify native submit/status
after deploying a new worker version; an active version alone does not prove the
job store is writable.

## Integration and policy setup

Hosting and integrations are independent. The example below uses Azure DevOps for all integration roles on either cloud. GitHub and Jira are also implemented; Rally, GitLab and Bitbucket remain unsupported selections in this release. Only the selected webhook router is mounted.

Create operator-owned **non-secret** configuration outside the repository, for example `/secure/stlc.ingress.env` and `/secure/stlc.worker.env`. Protect them against unauthorized edits. Keep the four connection identifiers stable: they contribute to work-item/session identity. Replace all examples before deployment.

```dotenv
STLC_WORK_TRACKING_PROVIDER=azure_devops
STLC_SOURCE_CONTROL_PROVIDER=azure_devops
STLC_TEST_MANAGEMENT_PROVIDER=azure_devops
STLC_EVENT_PROVIDER=azure_devops
STLC_WORK_TRACKING_CONNECTION=stlc-work
STLC_SOURCE_CONTROL_CONNECTION=stlc-source
STLC_TEST_MANAGEMENT_CONNECTION=stlc-test
STLC_EVENT_CONNECTION=stlc-events
ADO_ORG_URL=https://dev.azure.com/example-org
ADO_PROJECT=ExampleProject
ADO_AGENT_IDENTITY_IDS=replace-with-bot-identity-id
ADO_WEBHOOK_MENTION_HANDLE=@stlc-bot
ADO_AGENT_STATUS_FIELD=Custom.AgentState
STLC_ALLOWED_TRIGGER_ACTORS=azure_devops:qa-lead@example.com
STLC_ALLOWED_EVENT_SCOPES=azure_devops:ExampleProject
STLC_ALLOWED_SOURCE_REPOSITORIES=azure_devops:ExampleProject/automation-tests
BASE_PROVIDER=azure-openai
BASE_MODEL_NAME=replace-with-base-deployment-name
CODING_PROVIDER=azure-openai
CODING_MODEL_NAME=replace-with-coding-deployment-name
SMALL_PROVIDER=azure-openai
SMALL_MODEL_NAME=replace-with-vision-and-structured-output-reviewer-deployment
STLC_PROMPT_INJECTION_MODEL_CHECK_ENABLED=true
STLC_ALLOWED_MODEL_PROVIDERS=azure-openai
STLC_TELEMETRY_ENABLED=false
STLC_ALLOWED_TELEMETRY_HOSTS=
STLC_ATTACHMENT_MAX_BYTES=67108864
STLC_ATTACHMENT_MAX_IMAGES=32
STLC_ATTACHMENT_MAX_FILES=32
STLC_ATTACHMENT_MAX_TOTAL_BYTES=268435456
STLC_ALLOWED_ATTACHMENT_HOSTS=
STLC_REQUIRE_DEFECT_APPROVAL=true
STLC_ALLOWED_DEFECT_APPROVERS=azure_devops:*@example.com
STLC_RUNTIME_JOB_STORE=session
STLC_RUNTIME_MAX_PENDING_RUNS=32
STLC_RUNTIME_MAX_PENDING_PER_WORK_ITEM=4
STLC_WEBHOOK_PORT=8080
STLC_WEBHOOK_MAX_PAYLOAD_BYTES=1048576
STLC_WEBHOOK_REQUESTS_PER_MINUTE=120
STLC_WEBHOOK_REQUESTS_PER_SOURCE_PER_MINUTE=60
STLC_WEBHOOK_DEDUP_TTL_SECONDS=86400
STLC_SANDBOX_NETWORK_ENABLED=true
STLC_SANDBOX_COMMAND_TIMEOUT_SECONDS=900
```

Apply provider/connection settings and applicable policy to both processes. Assignment/mention, webhook secret, request rates and event scope are ingress settings. Models, integration API credentials, attachment policy, repository policy, application test configuration and defect approval must reach the worker. The ingress also validates defect policy at startup. A 900-second shell-command timeout is **per command**, not a limit on the complete agent run. Set it higher for an approved long test command; retain 30–60 minute overall execution where needed.

If event payloads use the Azure project GUID, include `azure_devops:<project-guid>` in the event allowlist alongside the project name. Named trigger actors authorize who can start work; the bot assignment identity identifies its recipient. These are different checks. Exclude bot accounts from trigger authorization when self-triggering is unwanted.

`STLC_ALLOWED_DEFECT_APPROVERS` accepts case-insensitive identity patterns, including `azure_devops:*` or bare `*`. Broad patterns include matching automation accounts. The separate structured model review still requires an explicit approval comment covering the proposed defect or batch. It does not create a new approval requirement for test cases, plans, suites or ordinary tasks. The feature is optional; set `STLC_REQUIRE_DEFECT_APPROVAL=false` if it is not required. Model interpretation needs representative evaluation and is not a deterministic guarantee of human intent.

### Azure DevOps identity, service hooks and repositories

1. Provision a dedicated automation identity and add it to the Azure DevOps organization. Grant work-item and Test Management read/write only where needed, Code read on application repositories, and branch/PR contribution only on approved automation repositories. Entra token acquisition alone does not grant these permissions.
2. Create the configured `Custom.AgentState` field on every allowed work-item type. Validate supported status values against the organization's process. Confirm Test Plans access and licensing.
3. In **Project settings → Service hooks**, create a **Web Hooks → Work item updated** subscription with **Field = Assigned To**. Choose the intended work-item type, Area Path and tag filters; point it to `https://<ingress-host>/webhooks/azure-devops`. Test assignment to the configured bot and a different account.
4. Create a separate **Work item commented on** subscription with the same scope. Configure the bot mention filter where available and test both matching and unrelated comments. Disable old/unfiltered subscriptions before enabling the pilot.
5. Inject a high-entropy `ADO_WEBHOOK_SHARED_SECRET` into the ingress process. The receiver expects the identical value in `X-ADO-Webhook-Secret`. Confirm that the actual Azure DevOps delivery mechanism can supply this header. If it cannot, deploy an authenticated ingress gateway that validates the service hook's supported authentication before adding the header. Never expose an unauthenticated header-injection proxy. Do not put the secret in the URL.
6. Link the intended repository **branch** to a pilot work item, preferably using a structured Azure Branch artifact relation. Pull-request links are intentionally not checkout inputs. Use a dedicated automation repository and a linked target branch; configure human PR review, build checks and prohibited direct pushes to protected branches.

Hook filters select incoming events. They do not constrain subsequent direct-ID API reads, searches or writes. Effective Azure DevOps identity permissions establish the project boundary. Cross-project search is supported when authorized. If individual workflows need narrower boundaries than the shared identity, use separate identities/deployments or implement additional application scoping. Test that results from restricted projects cannot be read or copied into a broader audience.

### Selecting GitHub or Jira instead

Set each of the four provider selectors and connection identifiers deliberately; mixed roles are supported only where the selected adapters implement them. Keep event and work-tracking providers aligned to the same native work items unless an explicit identity mapping has been implemented and verified; independent selectors do not translate an Azure work-item ID into a Jira key or GitHub issue number. The event selector determines the route. Use the following ingress setup in place of the Azure DevOps subscriptions:

| Provider | Setup and configuration |
| --- | --- |
| GitHub | Repository **Settings → Webhooks**: HTTPS `/webhooks/github`, JSON content, configured webhook secret, **Issues** and **Issue comments** events. Set `GITHUB_REPOSITORY=owner/repo`, `GITHUB_AGENT_LOGIN`, `GITHUB_WEBHOOK_MENTION_HANDLE`, and secret `GITHUB_WEBHOOK_SECRET`. The receiver verifies `X-Hub-Signature-256`. Restrict trigger actors and event scope using `github:login` and `github:owner/repo`. Prefer an installation-scoped GitHub App; use the supported `GITHUB_APP_ID` and `GITHUB_PRIVATE_KEY` authentication configuration or an explicitly approved scoped token. |
| Jira | Configure issue update and comment events filtered to approved projects, delivered to HTTPS `/webhooks/jira`. Set `JIRA_SITE_URL`, `JIRA_PROJECT=<approved-project-key>`, `JIRA_USER_EMAIL`, secret `JIRA_API_TOKEN`, `JIRA_AGENT_IDENTITY_IDS` with the bot account ID, `JIRA_WEBHOOK_MENTION_HANDLE`, and secret `JIRA_WEBHOOK_SHARED_SECRET`. Delivery must provide the supported `X-Hub-Signature` HMAC; validate the actual Jira edition/gateway before use. Use `jira:account-id` actors and `jira:PROJECTKEY` event scope. Jira repository discovery additionally requires `JIRA_SOURCE_REPOSITORIES`; its source adapter does not publish change requests. |

The deployment helper's environment allowlist does **not** forward every GitHub/Jira or application-specific non-secret variable. Supply required settings explicitly through the provider deployment definition or a reviewed extension to the helper; do not assume setting them in a deployment shell is sufficient. The runtime JSON secret bundle accepts only keys listed in `src/runtime_secrets.py`; unsupported keys fail loading. Neither policy variables nor arbitrary application credentials can be added to that bundle without a reviewed change.

## Application, Git and data controls

- **Models:** use `azure-openai` for Azure OpenAI, not `openai`. The latter selects the public OpenAI client path. Hosting on AWS does not automatically select Bedrock. Configure approved deployment names, endpoint and API version; evaluate tool use, structured output and vision where needed. The provider allowlist is enforced in code. Exact model-resource endpoint allowlisting is not implemented: protect operator configuration and constrain egress. `AZURE_OPENAI_AUTH_MODE=api_key` is the default; `entra` uses current managed identity with Azure CLI fallback and a renewable Cognitive Services token provider. This credential is independent of ADO. See [Entra inference setup](azure.ado-token-broker.md#optional-entra-authentication-for-llm-inference).
- **Attachments:** the ADO/Jira downloader requires HTTPS, checks each redirect and limits response sizes; service credentials stay within the configured service boundary. Add exact additional CDN hosts only after observing legitimate downloads; they receive anonymous requests. Validate large files and rejected destinations. Parsing CPU/memory and total storage need separate resource controls.
- **Git:** host-side Git uses an allowlisted private configuration snapshot. Standard HTTPS clone/fetch, branch, stage, commit and push workflows are supported. Repository hooks, executable filters including repository-configured LFS, linked worktrees, external object stores, SSH transport and unknown configuration keys are restricted. Test representative repositories before rollout; handle incompatible features through a reviewed execution design rather than weakening the wrapper globally. Permissions must independently protect application repositories and branches. Existing secret checks detect known runtime credentials/private keys; they are not a universal secret detector. Run the organization's scanner on proposed source changes and before merge.
- **Queries:** work-item search escapes values and uses fixed predicate fields, but has no application-enforced maximum query length or requested result count. No injection through the existing escaping has been demonstrated. Use narrow searches and identity permissions; add input/result ceilings if required by organizational resource policy.
- **Shell:** allowed executables are constrained by native workspace policy, but allowed Python/Node can make network requests and execute code. The unused legacy shell-command parser and its tests have been removed. Native workspace policy does not provide an egress firewall or validate all program behavior. For `local_fs`, agent execution shares the worker security context; a cloud session boundary does not isolate the shell from that worker's credentials.
- **Skills and test environments:** provide approved application URLs as configuration and credentials through a supported secret injection path. Check that the executor can obtain those values through its selected workspace backend; injection into the parent process does not imply propagation into an isolated shell. Use synthetic data and non-production accounts by default. Remove unused domain skills and their prompt/source references, including Guidewire when omitted. Missing credentials must produce a blocker, not guessed defaults.
- **Evidence and telemetry:** screenshots, videos, browser state and transcripts can contain sensitive data. Publish evidence through approved artifact tools, keep temporary notes and generated reports outside Git, and exclude authentication state from publication. Set audience and retention separately for workspaces, evidence, work-item attachments, job records and logs. Telemetry remains off unless its destination, masking limits and retention are approved. Installing its SDK does not enable export.

## Acceptance, operations and release evidence

Start with these non-mutating ingress checks, replacing the hostname:

```bash
curl -fsS https://<ingress-host>/health
curl -sS -o /dev/null -w '%{http_code}\n' \
  -H 'Content-Type: application/json' --data '{}' \
  https://<ingress-host>/webhooks/azure-devops
```

The second request intentionally has no authentication and should return 401 for the ADO route. For GitHub/Jira, use the selected route and its expected authentication rejection. Do not send production mutation events during smoke checks.

Complete these checks using a synthetic pilot and authorized test fixtures before enabling general intake:

| Check | Expected result |
| --- | --- |
| HTTPS and health | `/health` returns 200 over the approved HTTPS route; plain external HTTP is rejected or redirected by ingress policy. |
| Authentication and actors | Missing/invalid webhook authentication and a valid delivery from an unauthorized actor cannot submit work. An out-of-scope event is rejected. Display names do not authorize actors. |
| Hook filters | Matching assignment and mention events start the pilot; wrong assignee, unrelated mention and excluded work-item types do not. Type filtering depends on provider subscriptions; there is no general application type allowlist. |
| Project/repository permissions | Runtime identity cannot read/write an excluded project or push to application/protected branches. Approved cross-project access works when configured. |
| Egress | A controlled unapproved HTTPS destination is denied from the actual executor using Python/Node as well as command-line clients; the approved application, models and packages work. Record DNS, firewall and endpoint-policy evidence. |
| Identity access | Verify effective worker permissions and denied access to unrelated secrets/resources without logging tokens. Block unnecessary metadata/internal endpoints while preserving explicitly required identity paths. If shell can use the worker identity, document its full privilege boundary. |
| Downloads and Git | Normal attachment/CDN paths and standalone repository publication work. Rejected download destinations do not receive credentials. Restricted Git configuration is rejected. |
| Defects | Missing approval prevents defect creation; one reviewer comment can approve a batch; later rejection is honored after refresh. Test-case creation does not acquire this gate. Evaluate live model interpretation, not only mocked tests. |
| Complete lifecycle | Plan/case reuse or creation, representative UI/API execution, video/screenshot evidence, correct observed result and reviewed automation PR all work. Product failures remain failures; incomplete runs remain incomplete. |
| Duration and recovery | A 30–60 minute job completes without an ingress HTTP timeout terminating it. Reconcile duplicate delivery, ingress restart and worker-session expiry without blindly repeating external writes. |
| Secrets and delivery | No real credentials or confidential files in ZIP, image layers, logs or published evidence. Scan source and history separately. |

Run `python -m pytest -q src/tests` in a clean environment using the selected hash-locked profile and synthetic credentials. Local tests do not prove cloud networking, permissions, browser compatibility, live approval accuracy or remote CI.

Start with one active ingress process/replica. Admission and delivery caches are process-local; session job records do not provide cluster-wide ingress deduplication. Increasing replicas or overlapping rollout revisions requires durable delivery/reconciliation and shared admission design. Monitor submissions, HTTP 401/403/429/503, queue time, token consumption, runtime duration, disk, browser caches and identity failures. Per-process limits bound admission, not the lifetime of accepted jobs.

Before upgrades, record image digests, worker runtime/version, policy and secret reference versions. Pause intake or use a durable authenticated delivery queue, drain/reconcile accepted work, then update one component at a time. Roll back to the recorded image/runtime configuration without resetting dirty workspaces. Inspect existing work items, test results and PRs before retrying uncertain writes. Rotate secrets through the secret manager and restart/revise workers: runtime bundles are cached within a process and are not automatically reloaded after every job.

Foundry binds an existing session to the version that created it. Set a new
`STLC_RUNTIME_SESSION_GENERATION` in ingress when new submissions must use a new
worker version. This creates fresh cloud workspaces; previous sessions and files
are retained, and previous run references still reattach to their original jobs.
Review and copy any needed progress before switching generations. The broker's
per-work-item session identity continues to serialize events across the rollout.
Keep the generation stable between ordinary ingress restarts.

For Langfuse, enable `STLC_TELEMETRY_ENABLED`, allow the configured host through
`STLC_ALLOWED_TELEMETRY_HOSTS`, provide its credentials in the worker's Key Vault
bundle, and set `LANGFUSE_TRACING_ENVIRONMENT=azure` in the worker version.
Ingress does not need the Langfuse credentials. Verify a trace generated by the
new Foundry version; a trace from a local worker does not validate cloud export.

For source ZIP delivery, export a reviewed release tree without `.git`, real `.env` files, workspaces, reports, local tooling settings or confidential review or business documents. Retain only placeholder configuration examples. Remove the irrelevant cloud requirements `.in`/`.txt` pair while keeping the shared pair and selected cloud profile. Include the applicable deployment guide and arrange private-package access or approved wheels. Verify the exact ZIP manifest and image contents; exclusions are delivery checks, not assumptions.

Retain an architecture/permission record, network test results, model evaluation, image scan/SBOM, CI output, pilot evidence, retention policy and a verified package manifest. Documentation specifies required controls; only this deployment evidence establishes that they are operating.

## Wheel delivery and offline container builds

Deployment pipelines can build without access to the internal package registry by receiving a
reviewed `wheelhouse/` directory with the solution ZIP. Keep this directory out of
Git and add it explicitly when packaging: Git-based source exports omit ignored
files. Do not include package-registry credentials or a local virtual environment.

**Version compatibility:** this solution currently requires Andromeda **1.3.0**.
Deliver the exact version required by the selected solution release, including its
managed-runtime interfaces. A wheel rebuilt from a source tag can have a different
hash from the published wheel; use the artifact matching the approved lock, or
review and regenerate that release's lock. Do not bypass hash checking.

For a fully offline Python installation, supply **all** dependencies in the selected
lock, not just Andromeda. Populate the release wheelhouse on a controlled builder
using the target Python version and architecture:

```bash
PIP_CONFIG_FILE=/secure/private-pip.conf python -m pip download \
  --only-binary=:all: --require-hashes \
  --dest /secure/stlc-release/wheelhouse \
  -r src/requirements.azure.txt
```

If a pinned dependency has no compatible wheel, prepare and review that dependency
and its lock entry explicitly; do not silently fall back to an unpinned source build.
Verify the wheelhouse in a fresh environment using Python 3.12:

```bash
python -m pip install --no-index --find-links=/secure/stlc-release/wheelhouse \
  --require-hashes -r src/requirements.azure.txt
python -m pip check
```

Record filenames, versions, SHA-256 checksums and source/provenance with the release.
The single Andromeda wheel does not include its third-party dependencies, browser
binaries or OS packages. The current Dockerfile still downloads base images and
OS packages; offline Python installation alone does not make the whole build
network-independent. Mirror/pre-provision those resources separately if required.

### Offline Dockerfile variant

**Keep the repository's current `Dockerfile` unchanged for internal deployment.**
In the deployment build workspace, copy it to `Dockerfile.offline`. Replace only
the existing pip installation `RUN --mount=type=secret,id=pip_config,...` block with:

```dockerfile
RUN --mount=type=bind,source=wheelhouse,target=/opt/wheelhouse,readonly \
    case "$STLC_RUNTIME_DEPENDENCY_PROFILE" in local) lock=requirements.txt ;; aws|azure) lock="requirements.${STLC_RUNTIME_DEPENDENCY_PROFILE}.txt" ;; *) exit 1 ;; esac && \
    python -m pip install --no-cache-dir --no-index \
      --find-links=/opt/wheelhouse --require-hashes -r "/app/$lock"
```

Keep the dependency-profile argument, requirements-file copy, non-root user,
application files and both container targets as they are. The bind mount makes
wheels available only during the build step without copying the wheel bundle into
an image layer. No `pip_config` secret is needed for this fully offline variant.

If the ZIP contains **only Andromeda**, use the same bind mount but replace
`--no-index` with `--index-url <approved-dependency-index>/simple/` so pip can fetch
third-party dependencies. Keep `--find-links` and `--require-hashes`. A private
dependency index still needs a transient `pip_config` secret; an approved public
index does not need private Andromeda credentials. This mode requires build-time
network access and is not fully offline. The bundled wheel must still match the
solution's exact version and approved hash.

The existing `.dockerignore` excludes the wheelhouse. Copy it to
`Dockerfile.offline.dockerignore` in the same directory as the offline Dockerfile
and append these two exceptions:

```text
!wheelhouse/
!wheelhouse/**
```

Docker uses the Dockerfile-specific ignore file for that build. Retain all existing
secret/workspace exclusions; do not disable ignore rules globally. Place the complete
release wheelhouse at the build-context root, then build using:

```bash
docker buildx build --file Dockerfile.offline --platform linux/amd64 \
  --target managed_runtime --build-arg STLC_RUNTIME_DEPENDENCY_PROFILE=azure \
  --tag <approved-registry>/<image>:<release> --push .
```

For Azure, build both `webhook` and `managed_runtime` with `linux/amd64` and
`STLC_RUNTIME_DEPENDENCY_PROFILE=azure`. Prepare the wheelhouse for Python 3.12
on Linux AMD64.

Run the same image scans, application checks and deployment acceptance tests as for
an internally built image. Package inclusion and successful wheel installation do
not establish end-to-end runtime compatibility. Keep old approved wheel bundles
with their corresponding release locks when rollback is required.
