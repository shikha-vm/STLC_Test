"""Foundry-only ADO bearer credentials fetched from the trusted ACA API."""

from __future__ import annotations

import json
import os
import threading
import time
from urllib import parse, request
from uuid import UUID

from azure.identity import ManagedIdentityCredential

from src.observability import register_runtime_secret
from src.tools.authenticated_http import https_origin
from src.tools.azure_devops_auth import ADO_RESOURCE_SCOPE, AdoAuthError

TOKEN_PATH = "/auth/azure-devops/token"
REFRESH_MARGIN = 120


def require_foundry() -> None:
    if os.getenv("STLC_RUNTIME_PROVIDER", "local").strip().lower() not in {"azure", "foundry"}:
        raise AdoAuthError("The ADO token broker requires STLC_RUNTIME_PROVIDER=azure/foundry")


def broker_audience(value: str) -> str:
    try:
        audience = str(UUID(value))
    except ValueError:
        raise AdoAuthError("ADO_TOKEN_BROKER_AUDIENCE must be the broker API application client ID") from None
    if audience == ADO_RESOURCE_SCOPE.split("/")[0]:
        raise AdoAuthError("The broker API audience must be separate from the ADO resource")
    return audience


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class BrokerAuthentication:
    """One thread-safe cache per integration bundle; no process environment changes."""

    def __init__(self, url: str, audience: str):
        require_foundry()
        https_origin(url)
        parts = parse.urlsplit(url)
        if parts.query or parts.path != TOKEN_PATH:
            raise AdoAuthError(f"ADO_TOKEN_BROKER_URL must be HTTPS with path {TOKEN_PATH} and no query")
        self.url, self.audience = url, broker_audience(audience)
        # Foundry's current agent identity; never select the ACA identity here.
        self._caller = ManagedIdentityCredential()
        self._lock = threading.Lock()
        self._token = ""
        self._expires_on = 0

    def __repr__(self) -> str:
        return "BrokerAuthentication()"

    def authorization_header(self) -> str:
        return self._header()

    def refresh_authorization_header(self, rejected: str) -> str:
        return self._header(rejected)

    def _header(self, rejected: str | None = None) -> str:
        with self._lock:
            if (self._expires_on - time.time() <= REFRESH_MARGIN
                    or rejected == f"Bearer {self._token}"):
                self._token, self._expires_on = "", 0
                try:
                    caller = self._caller.get_token(self.audience.rstrip("/") + "/.default")
                    register_runtime_secret(caller.token, caller.expires_on)
                    req = request.Request(self.url, method="POST", data=b"", headers={
                        "Authorization": f"Bearer {caller.token}", "Accept": "application/json",
                    })
                    with request.build_opener(_NoRedirect()).open(req, timeout=15) as response:
                        raw = response.read(65537)
                    if len(raw) > 65536:
                        raise ValueError("oversized broker response")
                    value = json.loads(raw)
                    token, expiry = value["access_token"], value["expires_on"]
                    if (not isinstance(token, str) or not token or len(token) > 32768
                            or any(c.isspace() for c in token)
                            or type(expiry) is not int or expiry <= time.time() + 30):
                        raise ValueError("invalid broker response")
                    register_runtime_secret(token, expiry)
                    self._token, self._expires_on = token, expiry
                except Exception:
                    raise AdoAuthError("Could not acquire an ADO token from the configured broker; check API access and ACA identity") from None
            return f"Bearer {self._token}"


def from_env() -> BrokerAuthentication:
    return BrokerAuthentication(
        os.getenv("ADO_TOKEN_BROKER_URL", "").strip(),
        os.getenv("ADO_TOKEN_BROKER_AUDIENCE", "").strip(),
    )
