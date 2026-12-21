# AWS deployment and setup

This guide deploys webhook ingress on Amazon ECS Fargate behind an HTTPS Application Load Balancer (ALB), workers on Amazon Bedrock AgentCore Runtime, images in ECR and credentials in Secrets Manager. It uses the current application and Andromeda 1.3.0 integration. Hosting on AWS does not require GitHub or Bedrock models: the example retains Azure DevOps and Azure OpenAI integrations.

Read [security configuration](security.md) alongside this guide. Commands are operator instructions, not evidence of a completed deployment. Run application commands from the repository root.

## 1. Provision network boundaries and IAM roles

Create the approved VPC, private subnets, ECR repositories, Secrets Manager secrets, ECS cluster, ALB/certificate and AgentCore execution role in supported regions. Put Fargate tasks and AgentCore VPC interfaces in private subnets without public IPs. For the ALB, choose externally reachable HTTPS when the SaaS webhook sender needs it, or use a validated reachable gateway. Allow target-port 8080 into Fargate only from the ALB security group.

Use separate roles:

| Role | Required responsibility |
| --- | --- |
| Deployment role | Create/update approved runtime and ECS resources, with narrowly scoped `iam:PassRole`. Never inject it into the worker. |
| Fargate execution role | Pull approved ECR image, deliver logs and resolve the configured ingress secret references. |
| Fargate task role | Invoke the approved AgentCore runtime, including required polling/control operations. Add provider API access only where ingress behavior actually requires it. |
| AgentCore execution role | Pull approved image, write approved logs, perform required VPC interface operations and read only the worker's secret ARN; use KMS decrypt only if required by its encryption key. No broad administrative access. |

Configure the runtime role trust for AgentCore according to the current AWS service guidance, with supported source-account/source-ARN conditions. The ECR image-pull role and the task/runtime application role have different purposes. Establish retention and restricted log access before enabling intake.

VPC placement alone is not outbound filtering. Route external traffic through a reviewed firewall/proxy that enforces approved destinations. A NAT gateway with unrestricted outbound routes is insufficient. Use private endpoints and scoped endpoint policies where appropriate for Secrets Manager, logs, ECR/S3 and AgentCore APIs. Provide approved connectivity to Azure DevOps, Azure OpenAI, identity providers, test applications and package registries. Follow [AgentCore VPC setup](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/agentcore-vpc.html) and validate image-startup dependencies as well as runtime traffic.

AgentCore's metadata protection is not a promise that shell code cannot use the runtime role. Code in the same worker can use credentials exposed to that worker. Scope the execution role for the entire agent context; block unnecessary internal/metadata destinations while preserving required workload authentication. Separating privileged tools from shell execution needs an additional credential/execution boundary if required by organizational policy.

## 2. Install dependencies and build images

Use Python 3.12, AWS CLI, Docker Buildx and approved private-package access or an Andromeda wheel bundle. Keep registry credentials outside the ZIP and use transient pip configuration:

```bash
PIP_CONFIG_FILE=/secure/private-pip.conf python3 -m pip install \
  --require-hashes -r src/requirements.aws.txt
aws ecr get-login-password --region <region> | \
  docker login --username AWS --password-stdin <account>.dkr.ecr.<region>.amazonaws.com
docker buildx build --platform linux/amd64 --target webhook \
  --build-arg STLC_RUNTIME_DEPENDENCY_PROFILE=aws \
  --secret id=pip_config,src=/secure/private-pip.conf \
  --tag <account>.dkr.ecr.<region>.amazonaws.com/stlc-webhook:<version> --push .
docker buildx build --platform linux/arm64 --target managed_runtime \
  --build-arg STLC_RUNTIME_DEPENDENCY_PROFILE=aws \
  --secret id=pip_config,src=/secure/private-pip.conf \
  --tag <account>.dkr.ecr.<region>.amazonaws.com/stlc-worker:<version> --push .
```

The Fargate example uses x86_64 ingress; its ECS task definition must match that image. AgentCore requires the ARM64 worker and its own runtime HTTP contract, supplied by `andromeda-runtime-server`; do not deploy the webhook target as the worker. See [AgentCore container requirements](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-http-protocol-contract.html).

Scan/sign both images, record digests and SBOM, and deploy reviewed immutable digests. Both Dockerfiles pin the Node.js 22.23.4 donor by multi-platform digest; resolve/pin the remaining Python base-image tag in the release build definition. Verify any private wheel/native dependencies support ARM64. The base image does not install all Playwright browsers/OS libraries: prepare a reviewed derived worker image with versions matching the automation repository lock and readable by UID 10001, or validate approved runtime installation. Set `PLAYWRIGHT_BROWSERS_PATH` accordingly.

## 3. Set worker credentials and environment

Create the worker JSON bundle in Secrets Manager through an approved secure process. For an Azure OpenAI plus explicitly approved ADO PAT profile it contains:

```json
{
  "ADO_PAT": "<secret-value>",
  "AZURE_OPENAI_ENDPOINT": "https://<approved-resource>.openai.azure.com/",
  "AZURE_OPENAI_API_VERSION": "<validated-api-version>",
  "AZURE_OPENAI_API_KEY": "<secret-value>"
}
```

Use a narrowly scoped, expiring PAT only when that authentication mode is approved. AWS IAM is not an Azure managed identity. If using Entra instead, explicitly provision and validate a supported cross-cloud workload/environment credential; do not select `managed_identity` and assume an AWS role will satisfy it.

Add these non-secret worker settings to the integration/policy block below:

```dotenv
STLC_RUNTIME_PROVIDER=aws
AWS_REGION=<region>
AWS_AGENTCORE_ROLE_ARN=arn:aws:iam::<account>:role/stlc-runtime
STLC_RUNTIME_AWS_SECRET_ID=arn:aws:secretsmanager:<region>:<account>:secret:<worker-secret>
ADO_AUTH_MODE=pat
STLC_ALLOWED_ADO_AUTH_MODES=pat
```

Store the ingress webhook authentication secret separately. The worker bundle does not accept `ADO_WEBHOOK_SHARED_SECRET` or arbitrary application secret names. Inject application credentials through a supported provider definition/bootstrap path, or review an explicit loader extension; test their availability in the selected executor backend. Keep policy and deployment variables outside the bundle.

Choose the workspace backend explicitly. Use the isolated shell backend only after validating host support without privileged mode. `local_fs` is an explicit decision to trust the whole AgentCore session as the worker boundary; shell execution then shares its identity and service capabilities. Neither option substitutes for VPC egress controls.

## 4. Deploy AgentCore with explicit VPC and lifetime configuration

**The stock `python -m src.deploy_runtime --provider aws` helper defaults to public networking. It has no VPC/lifecycle flags.** Do not use its default apply path for this restricted production design. Use reviewed provider-aware deployment code or IaC that preserves Andromeda's application/job/session settings and sets these options explicitly.

The following operator script uses the supported Andromeda configuration. Save it outside the source checkout, for example `/secure/deploy-stlc-aws.py`. It plans by default; `--deploy` applies. Supply non-secret `STLC_DEPLOY_SUBNETS` and `STLC_DEPLOY_SECURITY_GROUPS` as comma-separated IDs in the operator environment. These are script inputs, not application settings or hidden core CLI flags.

```python
import argparse
import json
import os
from andromeda.runtime import AgentCoreRuntimeConfig, ManagedRuntime, RuntimeJobConfig
from src.deploy_runtime import deployment_environment
from src.runtime import bind_application

parser = argparse.ArgumentParser()
parser.add_argument("--image-uri", required=True)
parser.add_argument("--deploy", action="store_true")
args = parser.parse_args()

def required_list(name):
    values = [v.strip() for v in os.environ[name].split(",") if v.strip()]
    if not values:
        raise ValueError(f"{name} must contain at least one ID")
    return values

options = AgentCoreRuntimeConfig(
    network_configuration={
        "networkMode": "VPC",
        "networkModeConfig": {
            "subnets": required_list("STLC_DEPLOY_SUBNETS"),
            "securityGroups": required_list("STLC_DEPLOY_SECURITY_GROUPS"),
        },
    },
    lifecycle_configuration={
        "idleRuntimeSessionTimeout": 7200,
        "maxLifetime": 28800,
    },
)
runtime = ManagedRuntime("aws", options=options,
    jobs=RuntimeJobConfig(store="session", poll_interval=1.0, max_records=1000))
try:
    application = bind_application(runtime, "aws")
    plan = runtime.plan(application, image_uri=args.image_uri,
                        environment=deployment_environment())
    print(json.dumps(plan.as_dict(), default=str, indent=2))
    # The portable plan need not serialize every provider option: review these too.
    print(json.dumps({"network": options.network_configuration,
                      "lifecycle": options.lifecycle_configuration}, indent=2))
    if args.deploy:
        result = runtime.deploy(plan)
        print(json.dumps({"name": result.name, "deployment_id": result.deployment_id,
                          "endpoint": result.endpoint, "metadata": dict(result.metadata)},
                         default=str, indent=2))
finally:
    runtime.close()
```

Load the reviewed worker environment and ensure the source root is importable when running the external script:

```bash
set -a
. /secure/stlc.worker.env
set +a
PYTHONPATH="$PWD" python /secure/deploy-stlc-aws.py \
  --image-uri <account>.dkr.ecr.<region>.amazonaws.com/stlc-worker@sha256:<digest>
```

Review the network/lifecycle options and plan, then repeat with `--deploy`. Set `AWS_AGENTCORE_RUNTIME_ID` when updating an existing runtime, rather than accidentally creating another. Record the runtime ARN from deployment and configure it as `AWS_AGENTCORE_RUNTIME_ARN` in ingress. Review the effective runtime using the AWS control plane after deployment; verify VPC mode, role, image digest, lifetime and session storage. The [network API schema](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_NetworkConfiguration.html) defines these options.

The example gives a two-hour idle allowance and an eight-hour maximum session lifetime to accommodate 30–60 minute jobs. These are session settings, not application success criteria; expiry still terminates work and requires reconciliation. Validate background processing and status polling under real conditions. See [AgentCore lifecycle settings](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-lifecycle-settings.html). Session state is not a permanent evidence archive.

## 5. Deploy Fargate ingress and HTTPS routing

Create a Fargate task definition using the webhook image digest, its x86_64 architecture, UID 10001 image user, container port 8080 and `awslogs` with restricted access/retention. Preserve the image entrypoint `python -m src.api`; use one task and one ASGI process initially. Allocate CPU/memory from a pilot rather than interpreting worker limits as ingress limits.

Set `STLC_RUNTIME_PROVIDER=aws`, `AWS_REGION`, `AWS_AGENTCORE_RUNTIME_ARN` and `STLC_RUNTIME_JOB_STORE=session`, plus the integration/policy block. Give the task role permission to invoke/control only the selected runtime. Inject the webhook secret using the task definition's `secrets` list, resolved by the execution role:

```json
{
  "name": "ADO_WEBHOOK_SHARED_SECRET",
  "valueFrom": "arn:aws:secretsmanager:<region>:<account>:secret:<ingress-hook-secret>"
}
```

This fragment assumes a dedicated secret whose entire string is the shared-secret value. For JSON-key selection use the supported ECS ARN syntax and platform version. Do not inject the worker JSON bundle wholesale as this variable. Configure any additional ingress API credentials as separate secret references only if needed. Secret rotation requires new tasks; a running task does not reread injected values automatically. Follow [ECS Secrets Manager injection guidance](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/secrets-envvar-secrets-manager.html).

Create the ECS service in private subnets with `assignPublicIp=DISABLED`. Register the target group with type `ip`, HTTP port 8080 and `/health` health checks. Configure an ALB HTTPS listener with an approved ACM certificate and restricted forwarding to the selected webhook route and required health checks. Reject or redirect external HTTP, apply WAF/body/rate controls and keep secrets/payloads out of access logs. Configure target/task security groups so the ALB is the only external ingress path. Ensure private tasks can reach AgentCore and other required API endpoints.

Keep desired task count at one until shared deduplication/admission is designed. Rolling deployments can still overlap tasks: pause/queue intake and reconcile accepted work during upgrades rather than assuming desired count one prevents overlap. Enable service hooks only after the checks below pass.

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

- **Models:** use `azure-openai` for Azure OpenAI, not `openai`. The latter selects the public OpenAI client path. Hosting on AWS does not automatically select Bedrock. Configure approved deployment names, endpoint and API version; evaluate tool use, structured output and vision where needed. The provider allowlist is enforced in code. Exact model-resource endpoint allowlisting is not implemented: protect operator configuration and constrain egress. API-key mode remains the default for this profile. The optional `AZURE_OPENAI_AUTH_MODE=entra` provider uses Azure managed identity or Azure CLI; AWS does not automatically supply either Azure credential. The ADO token broker is restricted to Foundry deployments.
- **Attachments:** the ADO/Jira downloader requires HTTPS, checks each redirect and limits response sizes; service credentials stay within the configured service boundary. Add exact additional CDN hosts only after observing legitimate downloads; they receive anonymous requests. Validate large files and rejected destinations. Parsing CPU/memory and total storage need separate resource controls.
- **Git:** host-side Git uses an allowlisted private configuration snapshot. Standard HTTPS clone/fetch, branch, stage, commit and push workflows are supported. Repository hooks, executable filters including repository-configured LFS, linked worktrees, external object stores, SSH transport and unknown configuration keys are restricted. Test representative repositories before rollout; handle incompatible features through a reviewed execution design rather than weakening the wrapper globally. Permissions must independently protect application repositories and branches. Existing secret checks detect known runtime credentials/private keys; they are not a universal secret detector. Run the organization's scanner on proposed source changes and before merge.
- **Queries:** work-item search escapes values and uses fixed predicate fields, but has no application-enforced maximum query length or requested result count. No injection through the existing escaping has been demonstrated. Use narrow searches and identity permissions; add input/result ceilings if required by organizational resource policy.
- **Shell:** allowed executables are constrained by native workspace policy, but allowed Python/Node can make network requests and execute code. The unused legacy shell-command parser and its tests have been removed. Native workspace policy does not provide an egress firewall or validate all program behavior. For `local_fs`, agent execution shares the worker security context; a cloud session boundary does not isolate the shell from that worker's credentials.
- **Skills and test environments:** provide approved application URLs as configuration and credentials through a supported secret injection path. Check that the executor can obtain those values through its selected workspace backend; injection into the parent process does not imply propagation into an isolated shell. Use synthetic data and non-production accounts by default. Missing credentials must produce a blocker, not guessed defaults.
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
  -r src/requirements.aws.txt
```

If a pinned dependency has no compatible wheel, prepare and review that dependency
and its lock entry explicitly; do not silently fall back to an unpinned source build.
Verify the wheelhouse in a fresh environment using Python 3.12:

```bash
python -m pip install --no-index --find-links=/secure/stlc-release/wheelhouse \
  --require-hashes -r src/requirements.aws.txt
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
docker buildx build --file Dockerfile.offline --platform linux/arm64 \
  --target managed_runtime --build-arg STLC_RUNTIME_DEPENDENCY_PROFILE=aws \
  --tag <approved-registry>/<image>:<release> --push .
```

For AWS, build `managed_runtime` with `linux/arm64`. The Fargate `webhook`
example uses `linux/amd64`; prepare a separate wheelhouse for that architecture
or a reviewed bundle containing both sets of compatible wheels. Both targets
use `STLC_RUNTIME_DEPENDENCY_PROFILE=aws`. Keep each target consistent with its
Python 3.12 platform and verify each in a clean build.

Run the same image scans, application checks and deployment acceptance tests as for
an internally built image. Package inclusion and successful wheel installation do
not establish end-to-end runtime compatibility. Keep old approved wheel bundles
with their corresponding release locks when rollback is required.
