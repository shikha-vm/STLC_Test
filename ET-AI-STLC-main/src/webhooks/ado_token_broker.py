"""Opt-in token endpoint on the existing ACA API; accepts approved Entra agents."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from uuid import UUID

import jwt
from azure.identity import ManagedIdentityCredential
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from src.observability import register_runtime_secret
from src.security import SecurityPolicyError
from src.tools.ado_token_broker import TOKEN_PATH, broker_audience, require_foundry
from src.tools.azure_devops_auth import ADO_RESOURCE_SCOPE

NO_CACHE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _guid(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, AttributeError):
        raise SecurityPolicyError("Token broker requires valid tenant and principal object IDs") from None


@dataclass(frozen=True)
class BrokerSettings:
    tenant_id: str
    audience: str
    allowed_principals: frozenset[str]
    managed_identity_client_id: str

    @classmethod
    def from_env(cls):
        require_foundry()
        audience = broker_audience(os.getenv("ADO_TOKEN_BROKER_AUDIENCE", "").strip())
        allowed = frozenset(_guid(v.strip()) for v in os.getenv(
            "ADO_TOKEN_BROKER_ALLOWED_PRINCIPAL_IDS", ""
        ).split(",") if v.strip())
        if not allowed:
            raise SecurityPolicyError("ADO_TOKEN_BROKER_ALLOWED_PRINCIPAL_IDS must explicitly allow worker object IDs")
        return cls(
            _guid(os.getenv("ADO_TOKEN_BROKER_TENANT_ID", "").strip()), audience, allowed,
            _guid(os.getenv("ADO_TOKEN_BROKER_MANAGED_IDENTITY_CLIENT_ID", "").strip()),
        )


class TokenBroker:
    def __init__(self, settings: BrokerSettings):
        self.settings = settings
        self.keys = jwt.PyJWKClient(
            f"https://login.microsoftonline.com/{settings.tenant_id}/discovery/v2.0/keys",
            timeout=10,
        )
        self.credential = ManagedIdentityCredential(client_id=settings.managed_identity_client_id)
        self._lock = threading.Lock()

    def authorize(self, authorization: str) -> bool:
        scheme, separator, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not separator or not token or len(token) > 32768:
            return False
        try:
            key = self.keys.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token, key, algorithms=["RS256"], audience=self.settings.audience,
                issuer=[f"https://sts.windows.net/{self.settings.tenant_id}/",
                        f"https://login.microsoftonline.com/{self.settings.tenant_id}/v2.0"],
                options={"require": ["exp", "iat", "nbf", "tid", "oid"]},
                leeway=30,
            )
            return (claims["tid"] == self.settings.tenant_id
                    and _guid(claims["oid"]) in self.settings.allowed_principals)
        except Exception:
            return False

    def token(self):
        # The target identity and resource are operator-owned, never request parameters.
        with self._lock:
            value = self.credential.get_token(ADO_RESOURCE_SCOPE)
            if value.expires_on <= time.time() + 30:
                raise RuntimeError("No usable ADO token")
            register_runtime_secret(value.token, value.expires_on)
            return {"access_token": value.token, "expires_on": value.expires_on}


def mount_token_broker(app) -> None:
    enabled = os.getenv("ADO_TOKEN_BROKER_ENABLED", "false").strip().lower()
    if enabled not in {"true", "false"}:
        raise SecurityPolicyError("ADO_TOKEN_BROKER_ENABLED must be true or false")
    if enabled == "false":
        return
    broker = TokenBroker(BrokerSettings.from_env())

    @app.post(TOKEN_PATH)
    async def acquire_ado_token(request: Request):
        if not await run_in_threadpool(broker.authorize, request.headers.get("Authorization", "")):
            return JSONResponse({"detail": "Unauthorized"}, status_code=401,
                                headers={**NO_CACHE, "WWW-Authenticate": "Bearer"})
        if request.url.query or await request.body():
            return JSONResponse({"detail": "This endpoint accepts no parameters"}, status_code=400, headers=NO_CACHE)
        try:
            value = await run_in_threadpool(broker.token)
        except Exception:
            return JSONResponse({"detail": "ADO token unavailable"}, status_code=503, headers=NO_CACHE)
        return JSONResponse(value, headers=NO_CACHE)

    app.state.ado_token_broker = broker
