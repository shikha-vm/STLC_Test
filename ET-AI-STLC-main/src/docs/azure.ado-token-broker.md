# ADO tokens from the existing ACA API

This opt-in feature keeps all ADO tools and Git operations in the Foundry worker.
The existing ACA API obtains ADO tokens with its attached managed identity.
The worker fetches a token on first use and renews it before expiry.
No token is included in the job payload or agent prompt. No new compute service is required.

## 1. Prepare the ACA identity

Assign the intended user-assigned managed identity to the ACA app under
**Settings > Identity > User assigned**. It must be available to the main container
(`Main` or `All`, rather than `None`). Add that identity to the ADO organization.
Give it the required project, Test Plans and repository permissions. Clone needs
Read; publishing needs Contribute/Create branch and PR access. An ADO access level
does not itself grant those permissions.

## 2. Protect the API with Entra

Create or reuse a single-tenant app registration for the credential API. This
registration identifies the API audience. It needs no client secret or certificate
and does not need to be enrolled in ADO.

1. Under **Expose an API**, set its application ID URI to `api://<API-client-ID>`.
2. Set the manifest's `api.requestedAccessTokenVersion` to `2`.
3. Create its enterprise application if it is not already present. For ACL-based
   app-only access, leave **Assignment required** off. The endpoint grants access
   only to the explicitly configured worker object IDs.
4. Use the API's **Application (client) ID** as `ADO_TOKEN_BROKER_AUDIENCE` on both
   ACA and the worker. Do not use the ADO resource ID or the managed identity ID.

The endpoint validates the JWT signature with the tenant's Microsoft signing keys,
issuer, tenant, API audience, expiry and the caller's principal object ID. It accepts
the v1/v2 Entra issuer forms. It never trusts forwarded identity headers.
The implementation currently targets Azure public cloud.
See Microsoft's [ACL-based app-only authorization](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-client-creds-grant-flow#access-control-lists).

## 3. Configure the existing ACA API

Deploy the normal webhook/API image with these additional **non-secret** settings:

```dotenv
STLC_RUNTIME_PROVIDER=azure
ADO_TOKEN_BROKER_ENABLED=true
ADO_TOKEN_BROKER_TENANT_ID=<Entra-tenant-ID>
ADO_TOKEN_BROKER_AUDIENCE=<API-application-client-ID>
ADO_TOKEN_BROKER_ALLOWED_PRINCIPAL_IDS=<Foundry-agent-principal-object-ID>
ADO_TOKEN_BROKER_MANAGED_IDENTITY_CLIENT_ID=<attached-ACA-identity-client-ID>
```

`ALLOWED_PRINCIPAL_IDS` is a comma-separated list of **Entra principal object IDs**,
not application client IDs or ADO identity IDs. Find the current worker principal
in its Foundry instance identity. Include old/new worker principals during a rollout
if both must finish jobs. The endpoint is absent unless explicitly enabled; missing
or invalid configuration fails startup. Existing webhook authentication still applies
to webhook routes and cannot be used to retrieve ADO tokens.

The API exposes one operation:

```http
POST /auth/azure-devops/token
Authorization: Bearer <Foundry-agent-token-for-the-API-audience>
```

There are no request parameters or body. Success returns JSON containing
`access_token` and `expires_on` (Unix seconds), with `Cache-Control: no-store`.
Unauthorized callers get 401. Credential acquisition failures get a fixed 503
without provider error text. Existing request/body rate limits also cover this route.
The target managed identity and ADO resource are fixed by server configuration.

## 4. Configure the Foundry worker

```dotenv
STLC_RUNTIME_PROVIDER=azure
ADO_AUTH_MODE=entra
ADO_ENTRA_CREDENTIAL=broker
STLC_ALLOWED_ADO_AUTH_MODES=entra
ADO_TOKEN_BROKER_URL=https://<reachable-ACA-host>/auth/azure-devops/token
ADO_TOKEN_BROKER_AUDIENCE=<API-application-client-ID>
```

The worker uses `ManagedIdentityCredential()` for its **current Foundry agent
identity** to authenticate to ACA. It does not select the ACA identity through
`AZURE_CLIENT_ID`. Broker mode is rejected for local/AWS runtimes.
The URL must use HTTPS and the exact endpoint path, without credentials, query or
fragment. Redirects are refused. Foundry must be able to reach that URL and ADO.
An internal-only ACA deployment needs a working private network route; this feature
does not change ingress exposure or create network connectivity.

When using the Azure release helper with a gateway or private endpoint outside
the ACA environment, set top-level `ingressExternal` to `true` in the release
configuration. The default is `false`. For an internal ACA environment with public
network access disabled, this permits the private ingress path without enabling
direct public access to ACA. Preserve the gateway and DNS configuration separately.

REST and Git share a thread-safe in-memory token cache. Renewal starts within two
minutes of the returned expiry. Explicit REST 401 responses and Git authentication
failures receive **one** renewal/retry. Upload bodies are preserved. Permission
denials (403), redirects and generic transport failures are not retried. Persistent
authentication failures stop after the second attempt. No PAT fallback is used.
Attachment renewal is limited to authenticated ADO attachment destinations.

The existing Azure release helper accepts these settings. Put the audience in
`commonEnvironment`, broker URL/selector in `workerEnvironment`, and the enabled
flag/tenant in `ingressEnvironment`. When enabled, the helper defaults to the ACA
identity it already attaches and adds the deployed worker principal to the API
allowlist before rolling out ingress. Existing explicitly allowed principals are
preserved. Deploy a new worker version and use fresh sessions after configuration
changes, as described in [the deployment guide](azure.deployment.md).

To use a separate ADO identity, set the release configuration's optional
`adoTokenBrokerManagedIdentityId` to its full Azure resource ID and set
`ADO_TOKEN_BROKER_MANAGED_IDENTITY_CLIENT_ID` in `ingressEnvironment` to that
identity's client ID. The release attaches both identities. It retains the platform
identity for image pulls, Key Vault references, queues and Foundry dispatch;
only ADO token acquisition selects the separate identity. Verify that the resource
ID and client ID identify the same managed identity. The identity can be attached
while the broker remains disabled for a staged rollout. The setting does not
create the identity or grant ADO permissions.

App-registration creation requires Entra directory authority; Azure subscription
Owner or managed-identity administration alone does not grant it. If registration
creation is denied, an Entra administrator must prepare the API registration before
the endpoint can be enabled. Do not substitute another service's token audience.

## Optional Entra authentication for LLM inference

```dotenv
AZURE_OPENAI_AUTH_MODE=entra
```

`api_key` remains the default. Entra mode uses a separate renewable provider for
`https://cognitiveservices.azure.com/.default`. It tries the current managed identity,
then Azure CLI for development. It never uses the ACA-issued ADO token, environment
service-principal credentials or the ADO client selector. Remove any static
`AZURE_OPENAI_AD_TOKEN` when selecting this mode. Keep the normal Azure OpenAI
endpoint, deployment names and API version. Assign the inference identity a suitable
role such as Cognitive Services OpenAI User on that resource. Token authentication
does not correct an invalid model endpoint or explain unrelated redirects.

Andromeda 1.3.0 supports `azure_ad_token_provider` through `ModelConfig.other_args`
and forwards it to its native Azure OpenAI SDK adapter. Offline transport tests
exercise synchronous/asynchronous Chat Completions and Responses, including renewal,
for base, coding and small-model settings. No Andromeda patch is required.

## Security and acceptance

The returned ADO token is a bearer credential. Its holder can exercise the managed
identity's effective ADO permissions, not merely the repository named in a job.
It cannot authenticate to Storage, ACR or model inference. Keep the identity's ADO
permissions narrow. Foundry becomes part of this ADO credential's trust boundary.
Tokens remain in host credential memory and transient Git environments, not Git
configuration, general executor environments, prompts or artifacts. Dynamically
acquired tokens are registered with telemetry masking and outbound secret checks.
Do not log token endpoint response bodies at an upstream gateway.

Use the SDK's returned expiry; token lifetime is controlled by Entra, not this API.
Verify a real ADO read, comment/Test Plans write, clone, branch push/PR, token renewal,
unauthorized caller denial and independent LLM inference before enabling intake.
Offline tests do not establish tenant permissions or private network reachability.
