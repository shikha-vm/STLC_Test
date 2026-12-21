"""Plan or explicitly deploy the STLC worker to AgentCore or Foundry."""
from __future__ import annotations

import argparse
import json
import os

from dotenv import load_dotenv
from src.runtime import bind_application, build_runtime

# Credentials come from workload identity and an optional JSON secret bundle.
# Never copy the caller's entire environment into a deployment.
DEPLOYMENT_ENV_NAMES = (
    "AWS_REGION",
    "STLC_RUNTIME_AWS_SECRET_ID",
    "STLC_RUNTIME_AZURE_KEY_VAULT_URL",
    "STLC_RUNTIME_AZURE_SECRET_NAME",
    "STLC_RUNTIME_JOB_STORE",
    "BASE_MODEL_NAME",
    "BASE_PROVIDER",
    "CODING_MODEL_NAME",
    "CODING_PROVIDER",
    "SMALL_MODEL_NAME",
    "SMALL_PROVIDER",
    "STLC_PROMPT_INJECTION_MODEL_CHECK_ENABLED",
    "ADO_ORG_URL",
    "ADO_PROJECT",
    "ADO_AUTH_MODE",
    "ADO_ENTRA_CREDENTIAL",
    "ADO_TOKEN_BROKER_URL",
    "ADO_TOKEN_BROKER_AUDIENCE",
    "AZURE_OPENAI_AUTH_MODE",
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_API_VERSION",
    "AZURE_TENANT_ID",
    "AZURE_CLIENT_ID",
    "AZURE_AUTHORITY_HOST",
    "AZURE_CLIENT_CERTIFICATE_PATH",
    "AZURE_CLIENT_SEND_CERTIFICATE_CHAIN",
    "AZURE_FEDERATED_TOKEN_FILE",
    "ADO_AGENT_STATUS_FIELD",
    "GITLAB_URL",
    "GITLAB_PROJECT",
    "GITLAB_AGENT_IDENTITY_IDS",
    "GITLAB_AGENT_IDENTITY_USERNAMES",
    "GITLAB_AGENT_IDENTITY_DISPLAY_NAMES",
    "GITLAB_WEBHOOK_MENTION_HANDLE",
    "GITLAB_WEBHOOK_MAX_PAYLOAD_BYTES",
    "STLC_WORK_TRACKING_PROVIDER",
    "STLC_SOURCE_CONTROL_PROVIDER",
    "STLC_TEST_MANAGEMENT_PROVIDER",
    "STLC_EVENT_PROVIDER",
    "STLC_WORK_TRACKING_CONNECTION",
    "STLC_SOURCE_CONTROL_CONNECTION",
    "STLC_TEST_MANAGEMENT_CONNECTION",
    "STLC_EVENT_CONNECTION",
    "STLC_WORKSPACE_BACKEND",
    "STLC_SANDBOX_NETWORK_ENABLED",
    "STLC_SANDBOX_COMMAND_TIMEOUT_SECONDS",
    "STLC_SANDBOX_EXTRA_COMMANDS",
    "STLC_SANDBOX_ENV_VARS",
    "STLC_SANDBOX_TOOLCHAIN_PATHS",
    "STLC_NODE_TOOLCHAIN_PATH",
    "PLAYWRIGHT_BROWSERS_PATH",
    "STLC_ALLOWED_MODEL_PROVIDERS",
    "STLC_ALLOWED_ADO_AUTH_MODES",
    "STLC_ALLOWED_SOURCE_REPOSITORIES",
    "STLC_ALLOWED_EVENT_SCOPES",
    "STLC_ALLOWED_TRIGGER_ACTORS",
    "STLC_REQUIRE_DEFECT_APPROVAL",
    "STLC_ALLOWED_DEFECT_APPROVERS",
    "STLC_ALLOWED_ATTACHMENT_HOSTS",
    "STLC_ATTACHMENT_MAX_BYTES",
    "STLC_ATTACHMENT_MAX_IMAGES",
    "STLC_ATTACHMENT_MAX_FILES",
    "STLC_ATTACHMENT_MAX_TOTAL_BYTES",
    "STLC_TELEMETRY_ENABLED",
    "STLC_ALLOWED_TELEMETRY_HOSTS",
    "LANGFUSE_BASE_URL",
    "LANGFUSE_HOST",
    "LANGFUSE_TRACING_ENVIRONMENT",
    "STLC_RUNTIME_MAX_PENDING_RUNS",
    "STLC_RUNTIME_MAX_PENDING_PER_WORK_ITEM",
    "STLC_WEBHOOK_DEDUP_TTL_SECONDS",
)


def deployment_environment() -> dict[str, str]:
    return {
        key: value.strip()
        for key in DEPLOYMENT_ENV_NAMES
        if (value := os.getenv(key, "")).strip()
    }


def deployment_plan(provider: str, image_uri: str):
    runtime = build_runtime(provider, deployment=True)
    try:
        application = bind_application(runtime, provider)
        return runtime, runtime.plan(
            application, image_uri=image_uri, environment=deployment_environment()
        )
    except BaseException:
        runtime.close()
        raise


def main(argv=None):
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("aws", "azure"), required=True)
    parser.add_argument("--image-uri", required=True)
    parser.add_argument(
        "--deploy",
        action="store_true",
        help="Create/update cloud resources; default is plan only",
    )
    args = parser.parse_args(argv)
    runtime, plan = deployment_plan(args.provider, args.image_uri)
    try:
        if args.deploy:
            result = runtime.deploy(plan)
            print(
                json.dumps(
                    {
                        "provider": result.provider,
                        "name": result.name,
                        "deployment_id": result.deployment_id,
                        "version": result.version,
                        "status": result.status,
                        "endpoint": result.endpoint,
                        "metadata": dict(result.metadata),
                    },
                    default=str,
                    sort_keys=True,
                )
            )
        else:
            print(json.dumps(plan.as_dict(), default=str, sort_keys=True, indent=2))
    finally:
        runtime.close()


if __name__ == "__main__":
    main()
