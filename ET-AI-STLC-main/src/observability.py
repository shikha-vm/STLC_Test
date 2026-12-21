"""Opt-in telemetry with destination approval and masking before export."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Mapping
from typing import Any

from src.security import SecurityPolicyError, require_approved_url

_lock = threading.Lock()
_client: Any = None
_configuration: tuple[str, str] | None = None
_dynamic_secrets: dict[str, float] = {}
_secret_lock = threading.Lock()
_sensitive_key = re.compile(r"password|passwd|secret|token|api.?key|authorization|cookie|private.?key|credential|(?:^|[_.-])pat(?:$|[_.-])", re.I)
_email = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_authorization = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9+/_.=-]+", re.I)
_assignment = re.compile(r'''((?:password|passwd|secret|token|api[_-]?key|authorization|cookie)[\w.-]*["']?\s*[:=]\s*["']?)([^\s,"'<>}]+)''', re.I)
# Explicit field names keep tool/model names and ordinary trace metrics useful.
# Match snake_case, camelCase, dotted OTEL attributes and human-readable labels.
_pii_phi_fields = (
    r"email(?:_address)?", r"(?:phone|telephone|mobile|fax)(?:_number)?",
    r"ssn", r"social_security(?:_number)?", r"dob", r"date_of_birth", r"birth_?date",
    r"(?:first|middle|last|full|given|family|maiden)_name",
    r"(?:display|unique|preferred|legal|contact|doctor|physician)_name", r"username",
    r"(?:patient|member|subscriber|claimant|insured|customer|person|user)_(?:id|identifier|name|number)",
    r"(?:street_|postal_|mailing_|home_)?address", r"zip_code", r"postal_code",
    r"mrn", r"medical_record(?:_number)?", r"medical_history", r"medical_conditions?",
    r"diagnos(?:is|es)", r"medications?", r"prescriptions?", r"treatments?",
    r"clinical_notes?", r"lab_results?", r"health_conditions?",
    r"(?:insurance|policy|account|claim)_(?:number|id)",
    r"passport(?:_number)?", r"drivers?_license(?:_number)?", r"national_id", r"tax_id",
    r"(?:credit|debit)_card(?:_number)?", r"bank_account(?:_number)?",
    r"pii", r"phi", r"patient", r"personal_data", r"health_data",
)
_pii_phi_key = re.compile(r"(?:^|_)(?:" + "|".join(_pii_phi_fields) + r")(?:$|_)", re.I)
_pii_phi_assignment = re.compile(
    r'''(\b(?:''' + "|".join(field.replace("_", "[ _-]*") for field in _pii_phi_fields)
    + r''')\b(?:["']|\*\*)?\s*[:=]\s*(?:\*\*)?\s*)("[^"\r\n]*"|'[^'\r\n]*'|[^\r\n;|<>}\]]+)''',
    re.I,
)
_ssn = re.compile(r"(?<!\w)\d{3}[- ]?\d{2}[- ]?\d{4}(?!\w)")
_card = re.compile(r"(?<!\w)(?:\d[ -]?){12,18}\d(?!\w)")
_phone = re.compile(
    r"(?<!\w)(?:\+?1[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]?\d{3}[ .-]?\d{4}"
    r"(?:[ ]*(?:ext\.?|x)[ ]*\d{1,6})?(?!\w)", re.I,
)
_international_phone = re.compile(r"(?<!\w)\+(?:\d[ .()-]?){7,14}\d(?!\w)")


def _is_sensitive_key(key: str) -> bool:
    # This is an SDK credential *selector*, never a credential value. Treating
    # "default" as a secret blocks ordinary source files and destroys traces.
    return key.upper() != "ADO_ENTRA_CREDENTIAL" and bool(_sensitive_key.search(key))


def runtime_secret_values() -> tuple[str, ...]:
    with _secret_lock:
        now = time.time()
        for value, expiry in list(_dynamic_secrets.items()):
            if expiry < now:
                del _dynamic_secrets[value]
        dynamic = tuple(_dynamic_secrets)
    return dynamic + tuple(value for key, value in os.environ.items() if value and len(value) >= 6 and _is_sensitive_key(key))


def register_runtime_secret(value: str, expires_on: float) -> None:
    """Mask in-memory SDK tokens at the same sinks as configured credentials."""
    if not isinstance(value, str) or len(value) < 6:
        raise SecurityPolicyError("Runtime credential is empty or invalid")
    runtime_secret_values()
    with _secret_lock:
        if len(_dynamic_secrets) >= 1024 and value not in _dynamic_secrets:
            raise SecurityPolicyError("Runtime credential masking capacity exceeded")
        _dynamic_secrets[value] = expires_on + 300


def contains_runtime_secret(data: bytes) -> bool:
    return any(value.encode() in data for value in runtime_secret_values()) or bool(
        re.search(rb"-----BEGIN [^-]*PRIVATE KEY-----", data)
    )


def _is_pii_phi_key(key: str) -> bool:
    key = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key)
    key = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    return bool(_pii_phi_key.search(re.sub(r"\W+", "_", key)))


def _mask_labeled_value(match: re.Match[str]) -> str:
    value = match[2]
    replacement = "[REDACTED PII/PHI]"
    if value.startswith(('"', "'")) and value[-1:] == value[:1]:
        replacement = value[0] + replacement + value[0]
    return match[1] + replacement


def redact(data: Any, *, redact_pii: bool = True) -> Any:
    """Copy and mask known secrets plus recognized PII/PHI fields and patterns.

    This is deterministic field/pattern masking, not clinical entity recognition.
    JSON strings are decoded so nested health fields receive the same protection
    as SDK dictionaries, including escaped and Unicode-encoded JSON values.
    """
    if isinstance(data, Mapping):
        masked = {}
        for key, value in data.items():
            key = str(key)
            masked_key = redact(key, redact_pii=redact_pii)
            if _is_sensitive_key(key) and not key.endswith(("_tokens", ".tokens", "token_count")):
                masked[masked_key] = "[REDACTED]"
            elif redact_pii and _is_pii_phi_key(key):
                masked[masked_key] = "[REDACTED PII/PHI]"
            else:
                masked[masked_key] = redact(value, redact_pii=redact_pii)
        return masked
    if isinstance(data, (list, tuple)):
        return [redact(v, redact_pii=redact_pii) for v in data]
    if not isinstance(data, str):
        return data
    if data.lstrip().startswith(("{", "[", '"')):
        try:
            decoded = json.loads(data)
        except (ValueError, RecursionError):
            pass
        else:
            masked = redact(decoded, redact_pii=redact_pii)
            # Mask keys and values as JSON, preserving numeric metrics and syntax.
            return data if masked == decoded else json.dumps(masked, ensure_ascii=False)
    for value in runtime_secret_values():
        data = data.replace(value, "[REDACTED]")
    data = _authorization.sub(r"\1 [REDACTED]", data)
    data = _assignment.sub(r"\1[REDACTED]", data)
    data = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", "[REDACTED PRIVATE KEY]", data, flags=re.S)
    if redact_pii:
        data = _pii_phi_assignment.sub(_mask_labeled_value, data)
        data = _email.sub("[REDACTED EMAIL]", data)
        data = _ssn.sub("[REDACTED SSN]", data)
        data = _card.sub("[REDACTED CARD]", data)
        data = _international_phone.sub("[REDACTED PHONE]", data)
        data = _phone.sub("[REDACTED PHONE]", data)
    return data


def mask_data(*, data: Any, **kwargs: Any) -> Any:
    return redact(data)


def mask_exported_spans(*, params: Any) -> Any:
    from langfuse.types import MaskOtelSpansResult, OtelSpanPatch

    patches = {}
    for identifier, span in params.spans.items():
        attributes = redact(span.attributes)
        patches[identifier] = OtelSpanPatch(
            set_attributes=attributes,
            # Replacing a PII-bearing key must also remove its original spelling.
            delete_attributes=tuple(key for key in span.attributes if key not in attributes),
        )
    return MaskOtelSpansResult(span_patches=patches)


def configure_observability() -> None:
    """Run before Andromeda creates its callback/client, and after cloud secret loading."""
    global _client, _configuration
    enabled = os.getenv("STLC_TELEMETRY_ENABLED", "false").strip().lower() == "true"
    os.environ["LANGFUSE_TRACING_ENABLED"] = "true" if enabled else "false"
    # SDK media uploads happen before export masking; screenshots stay evidence artifacts.
    os.environ["LANGFUSE_MEDIA_UPLOAD_ENABLED"] = "false"
    if not enabled:
        return
    host = os.getenv("LANGFUSE_BASE_URL") or os.getenv("LANGFUSE_HOST") or ""
    require_approved_url(host, "STLC_ALLOWED_TELEMETRY_HOSTS")
    public_key = os.getenv("LANGFUSE_PUBLIC_KEY") or ""
    secret_key = os.getenv("LANGFUSE_SECRET_KEY") or ""
    if not public_key or not secret_key:
        raise SecurityPolicyError("Enabled telemetry requires Langfuse credentials")
    with _lock:
        configuration = (host, public_key)
        if _configuration is not None and _configuration != configuration:
            raise SecurityPolicyError("Telemetry configuration cannot change within a running worker")
        if _client is None:
            from langfuse import Langfuse

            client = Langfuse(
                public_key=public_key, secret_key=secret_key, base_url=host,
                mask=mask_data, mask_otel_spans=mask_exported_spans,
            )
            # Langfuse shares resources by public key. Reject a pre-existing unmasked client.
            if client._resources.mask_otel_spans is not mask_exported_spans:
                raise SecurityPolicyError("Telemetry client was initialized before STLC export masking")
            _client = client
            _configuration = configuration
