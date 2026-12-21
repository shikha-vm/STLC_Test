"""Azure DevOps authentication shared by REST clients and Git operations."""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass, field
from typing import Protocol
from urllib import error

from azure.core.credentials import TokenCredential
from azure import identity


ADO_RESOURCE_SCOPE = "499b84ac-1321-427f-aa17-267ca6975798/.default"


class AdoAuthError(RuntimeError):
    """An Azure DevOps credential could not be configured or acquired."""


class AdoAuthentication(Protocol):
    def authorization_header(self) -> str:
        ...


def open_with_auth_retry(req, *, authentication, opener, timeout):
    """Retry one explicit 401 with a renewed broker token, including write bodies.

    Permission denials, redirects, timeouts and ambiguous write failures are not replayed.
    Existing credential modes keep their previous behavior.
    """
    try:
        return opener(req, timeout=timeout)
    except error.HTTPError as exc:
        refresh = getattr(authentication, "refresh_authorization_header", None)
        if exc.code != 401 or not callable(refresh):
            raise
        rejected = req.get_header("Authorization")
        exc.close()
        req.add_header("Authorization", refresh(rejected))
        return opener(req, timeout=timeout)


class GitAuthEnvironment(dict):
    """Transient Git headers with an optional bounded authentication renewal hook."""

    def __init__(self, values, authentication):
        super().__init__(values)
        self.authentication = authentication
        if not callable(getattr(authentication, "refresh_authorization_header", None)):
            self.refresh_after_rejection = None

    def refresh_after_rejection(self):
        refresh = getattr(self.authentication, "refresh_authorization_header", None)
        if not callable(refresh):
            return None
        header = self["GIT_CONFIG_VALUE_0"].removeprefix("Authorization: ")
        return {**self, "GIT_CONFIG_VALUE_0": f"Authorization: {refresh(header)}"}


@dataclass(frozen=True)
class PatAuthentication:
    pat: str = field(repr=False)

    def __post_init__(self) -> None:
        if not self.pat.strip():
            raise AdoAuthError("ADO_AUTH_MODE=pat requires a nonempty ADO_PAT")

    def authorization_header(self) -> str:
        encoded = base64.b64encode(f":{self.pat}".encode("utf-8")).decode("ascii")
        return f"Basic {encoded}"


@dataclass(frozen=True)
class EntraAuthentication:
    credential: TokenCredential = field(repr=False)

    def authorization_header(self) -> str:
        # Ask the shared SDK credential on every operation. It caches tokens and
        # refreshes them before expiry; STLC never retains a static bearer token.
        try:
            token = self.credential.get_token(ADO_RESOURCE_SCOPE).token
            if not token:
                raise ValueError("empty token")
        except Exception:
            # SDK/identity endpoint exceptions can contain credential details.
            raise AdoAuthError(
                "Microsoft Entra token acquisition for Azure DevOps failed; check "
                "ADO_ENTRA_CREDENTIAL and the selected Azure identity configuration. "
                "STLC will not fall back to a PAT."
            ) from None
        return f"Bearer {token}"


def authentication_from_env() -> AdoAuthentication:
    """Prefer Entra; PAT use must be explicitly selected by the operator."""
    mode = os.getenv("ADO_AUTH_MODE", "entra").strip().lower()
    if mode not in {"entra", "pat"}:
        raise AdoAuthError("ADO_AUTH_MODE must be 'entra' or 'pat'")
    from src.security import validate_ado_auth_mode
    validate_ado_auth_mode(mode)
    if mode == "pat":
        return PatAuthentication(os.getenv("ADO_PAT", "").strip())

    kind = os.getenv("ADO_ENTRA_CREDENTIAL", "default").strip().lower()
    if kind == "broker":
        from src.tools.ado_token_broker import from_env
        return from_env()
    if kind == "default":
        credential = identity.DefaultAzureCredential()
    elif kind == "environment":
        # Standard AZURE_TENANT_ID / AZURE_CLIENT_ID plus client secret or certificate.
        credential = identity.EnvironmentCredential()
    elif kind == "managed_identity":
        client_id = os.getenv("AZURE_CLIENT_ID", "").strip()
        credential = identity.ManagedIdentityCredential(
            **({"client_id": client_id} if client_id else {})
        )
    elif kind == "workload_identity":
        credential = identity.WorkloadIdentityCredential()
    elif kind == "azure_cli":
        tenant_id = os.getenv("AZURE_TENANT_ID", "").strip()
        credential = identity.AzureCliCredential(
            **({"tenant_id": tenant_id} if tenant_id else {})
        )
    else:
        raise AdoAuthError(
            "ADO_ENTRA_CREDENTIAL must be 'default', 'environment', "
            "'managed_identity', 'workload_identity', 'azure_cli', or 'broker'"
        )
    return EntraAuthentication(credential)
