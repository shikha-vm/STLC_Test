"""Provider-identity secret loading for managed runtime job containers."""

from __future__ import annotations

import base64
import json
import os
import threading
from collections.abc import Mapping
from functools import partial
from typing import Any


class RuntimeSecretError(RuntimeError):
    pass


# A managed-runtime secret is a JSON object. Keep the accepted surface explicit so an
# accidentally broad secret cannot mutate process behavior or runtime routing.
RUNTIME_SECRET_ENV_NAMES = frozenset(
    {
        "ADO_PAT",
        "GITHUB_APP_ID",
        "GITHUB_PRIVATE_KEY",
        "GITHUB_TOKEN",
        "GITLAB_TOKEN",
        "GITLAB_WEBHOOK_SHARED_SECRET",
        "AZURE_CLIENT_SECRET",
        "AZURE_CLIENT_CERTIFICATE_PASSWORD",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_API_VERSION",
        "AZURE_OPENAI_ENDPOINT",
        "JIRA_API_TOKEN",
        "JIRA_USER_EMAIL",
        "JIRA_SITE_URL",
        "JIRA_WEBHOOK_SHARED_SECRET",
        "JIRA_AGENT_IDENTITY_EMAILS",
        "JIRA_AGENT_IDENTITY_DISPLAY_NAMES",
        "JIRA_WEBHOOK_MENTION_HANDLE",
        "JIRA_AGENT_STATUS_FIELD",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "LANGFUSE_HOST",
        "LANGFUSE_BASE_URL",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
    }
)


_load_lock = threading.Lock()
_loaded_references: set[tuple[str, ...]] = set()


def _parse_secret_bundle(payload: str | bytes) -> dict[str, str]:
    try:
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8")
        values: Any = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeSecretError(
            "managed runtime secret must be a JSON object"
        ) from exc
    if not isinstance(values, Mapping):
        raise RuntimeSecretError("managed runtime secret must be a JSON object")

    invalid = sorted(set(values).difference(RUNTIME_SECRET_ENV_NAMES))
    if invalid:
        raise RuntimeSecretError(
            "managed runtime secret contains unsupported keys: " + ", ".join(invalid)
        )
    if any(not isinstance(value, str) for value in values.values()):
        raise RuntimeSecretError("managed runtime secret values must be strings")
    return {name: value for name, value in values.items() if value}


def _install_secret_bundle(payload: str | bytes) -> None:
    for name, value in _parse_secret_bundle(payload).items():
        if not os.environ.get(name):
            os.environ[name] = value


def _load_aws_secret(secret_id: str) -> None:
    try:
        import boto3
    except ImportError as exc:
        raise RuntimeSecretError(
            "AWS managed runtime secrets require andromeda[runtime-aws]"
        ) from exc

    client = boto3.client("secretsmanager")
    try:
        response = client.get_secret_value(SecretId=secret_id)
    except Exception as exc:
        raise RuntimeSecretError(
            "could not load the AWS managed runtime secret"
        ) from exc
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            close()

    payload = response.get("SecretString")
    if payload is None:
        binary = response.get("SecretBinary")
        if isinstance(binary, str):
            try:
                payload = base64.b64decode(binary, validate=True)
            except ValueError as exc:
                raise RuntimeSecretError(
                    "AWS managed runtime secret binary is invalid"
                ) from exc
        else:
            payload = binary
    if not isinstance(payload, (str, bytes)):
        raise RuntimeSecretError("AWS managed runtime secret has no usable value")
    _install_secret_bundle(payload)


def _load_azure_secret(vault_url: str, secret_name: str) -> None:
    try:
        from azure.identity import DefaultAzureCredential
        from azure.keyvault.secrets import SecretClient
    except ImportError as exc:
        raise RuntimeSecretError(
            "Azure managed runtime secrets require azure-keyvault-secrets"
        ) from exc

    credential = DefaultAzureCredential()
    client = SecretClient(vault_url=vault_url, credential=credential)
    try:
        secret = client.get_secret(secret_name)
        payload = secret.value
    except Exception as exc:
        raise RuntimeSecretError(
            "could not load the Azure managed runtime secret"
        ) from exc
    finally:
        client.close()
        credential.close()
    if not isinstance(payload, str):
        raise RuntimeSecretError("Azure managed runtime secret has no usable value")
    _install_secret_bundle(payload)


def _ensure_runtime_secrets_blocking(provider: str) -> None:
    if provider == "aws":
        secret_id = (os.getenv("STLC_RUNTIME_AWS_SECRET_ID") or "").strip()
        if not secret_id:
            return
        reference = (provider, secret_id)
        loader = partial(_load_aws_secret, secret_id)
    elif provider == "azure":
        vault_url = (os.getenv("STLC_RUNTIME_AZURE_KEY_VAULT_URL") or "").strip()
        secret_name = (os.getenv("STLC_RUNTIME_AZURE_SECRET_NAME") or "").strip()
        if not vault_url and not secret_name:
            return
        if not vault_url or not secret_name:
            raise RuntimeSecretError(
                "Azure runtime secrets require both "
                "STLC_RUNTIME_AZURE_KEY_VAULT_URL and "
                "STLC_RUNTIME_AZURE_SECRET_NAME"
            )
        reference = (provider, vault_url, secret_name)
        loader = partial(_load_azure_secret, vault_url, secret_name)
    else:
        return

    with _load_lock:
        if reference in _loaded_references:
            return
        loader()
        _loaded_references.add(reference)


def ensure_runtime_secrets(provider: str) -> None:
    """Load one optional provider secret bundle through workload identity."""

    _ensure_runtime_secrets_blocking(provider)


__all__ = [
    "RUNTIME_SECRET_ENV_NAMES",
    "RuntimeSecretError",
    "ensure_runtime_secrets",
]
