"""Deployment-owned security policy shared by every integration.

These controls constrain capabilities; work-item text and model output cannot change them.
"""
from __future__ import annotations

import os
import re
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import urlsplit


class SecurityPolicyError(ValueError):
    """The deployment has not authorized the requested capability or destination."""


class EventAuthorizationError(SecurityPolicyError):
    pass


def configured_values(name: str, default: str = "") -> tuple[str, ...]:
    return tuple(v.strip().casefold() for v in os.getenv(name, default).split(",") if v.strip())


def matches_policy(value: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatchcase(value.casefold(), pattern) for pattern in patterns)


def validate_model_provider(provider: str) -> str:
    normalized = provider.strip().lower().replace("_", "-")
    allowed = tuple(p.replace("_", "-") for p in configured_values(
        "STLC_ALLOWED_MODEL_PROVIDERS", "azure-openai"
    ))
    if normalized not in allowed:
        raise SecurityPolicyError("Model provider is not permitted by STLC_ALLOWED_MODEL_PROVIDERS")
    return provider


def validate_ado_auth_mode(mode: str) -> None:
    if mode not in configured_values("STLC_ALLOWED_ADO_AUTH_MODES", "entra"):
        raise SecurityPolicyError("Azure DevOps authentication mode is not permitted by STLC_ALLOWED_ADO_AUTH_MODES")


def require_approved_url(url: str, setting: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise SecurityPolicyError(f"{setting} requires an HTTPS destination without embedded credentials, query or fragment")
    # Exact hosts only. An operator controls the allowed endpoint; agents cannot nominate it.
    if parsed.hostname.casefold() not in configured_values(setting):
        raise SecurityPolicyError(f"Destination is not permitted by {setting}")
    return url


def repository_allowed(provider: str, project: str, repository: str, *, default_scope: str = "") -> bool:
    if not default_scope:
        default_scope = {
            "azure_devops": f"azure_devops:{os.getenv('ADO_PROJECT', '')}/*" if os.getenv("ADO_PROJECT") else "",
            "github": f"github:{os.getenv('GITHUB_REPOSITORY', '')}" if os.getenv("GITHUB_REPOSITORY") else "",
            "gitlab": f"gitlab:{os.getenv('GITLAB_PROJECT', '')}" if os.getenv("GITLAB_PROJECT") else "",
        }.get(provider, "")
        if os.getenv("STLC_SOURCE_CONTROL_PROVIDER") == "jira":
            default_scope = os.getenv("JIRA_SOURCE_REPOSITORIES", "")
    patterns = configured_values("STLC_ALLOWED_SOURCE_REPOSITORIES", default_scope)
    return matches_policy(f"{provider}:{project}/{repository}", patterns)


def require_repository_access(provider: str, project: str, repository: str, *, default_scope: str = "") -> None:
    if not repository_allowed(provider, project, repository, default_scope=default_scope):
        raise SecurityPolicyError("Repository is outside STLC_ALLOWED_SOURCE_REPOSITORIES")


def actor_identifiers(actor: Any) -> tuple[str, ...]:
    """Use stable IDs/logins/emails, never mutable display names, as trigger identities."""
    if isinstance(actor, dict):
        return tuple(str(actor[k]).strip().casefold() for k in (
            "id", "accountId", "uniqueName", "emailAddress", "login"
        ) if actor.get(k))
    if isinstance(actor, str):
        email = re.search(r"<([^<>\s]+@[^<>\s]+)>", actor)
        value = email.group(1) if email else actor.strip()
        if "@" in value or re.fullmatch(r"[0-9a-fA-F-]{36}", value):
            return (value.casefold(),)
    return ()


def require_event_authorization(event: Any) -> None:
    if not event.matched:
        return
    defaults = {
        "azure_devops": os.getenv("ADO_PROJECT", ""),
        "github": os.getenv("GITHUB_REPOSITORY", ""),
        "jira": os.getenv("JIRA_PROJECT", ""),
        "gitlab": os.getenv("GITLAB_PROJECT", ""),
    }
    default = f"{event.provider}:{defaults.get(event.provider)}" if defaults.get(event.provider) else ""
    scopes = configured_values("STLC_ALLOWED_EVENT_SCOPES", default)
    actors = configured_values("STLC_ALLOWED_TRIGGER_ACTORS")
    if event.subject is None or not event.project or not matches_policy(f"{event.provider}:{event.project}", scopes):
        raise EventAuthorizationError("Webhook event is outside the configured event scope")
    # provider:* is an explicit trusted-project/team policy, never an implicit default.
    if not (f"{event.provider}:*" in actors or "*" in actors or any(
        matches_policy(f"{event.provider}:{actor}", actors) for actor in event.actor_ids
    )):
        raise EventAuthorizationError("Webhook actor is not permitted to trigger agents")


def positive_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        raise SecurityPolicyError(f"{name} must be a positive integer") from None
    if value <= 0:
        raise SecurityPolicyError(f"{name} must be a positive integer")
    return value
