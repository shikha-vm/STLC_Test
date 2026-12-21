"""Explicit trusted fixture deployment; security tests override these policies."""
import os
import pytest

# Disable external exports before test collection imports src.api/Andromeda.
os.environ["STLC_TELEMETRY_ENABLED"] = "false"
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"
os.environ["STLC_PROMPT_INJECTION_MODEL_CHECK_ENABLED"] = "false"


@pytest.fixture(autouse=True)
def fixture_security_policy(monkeypatch):
    monkeypatch.delenv("STLC_SANDBOX_ENV_VARS", raising=False)
    for role in ("WORK_TRACKING", "SOURCE_CONTROL", "TEST_MANAGEMENT", "EVENT"):
        monkeypatch.delenv(f"STLC_{role}_PROVIDER", raising=False)
        monkeypatch.delenv(f"STLC_{role}_CONNECTION", raising=False)
    # Historic fixtures exercise provider behavior, not production authorization.
    monkeypatch.setenv("STLC_ALLOWED_TRIGGER_ACTORS", "*")
    monkeypatch.setenv("STLC_ALLOWED_EVENT_SCOPES", "*")
    monkeypatch.setenv("STLC_ALLOWED_SOURCE_REPOSITORIES", "*")
    monkeypatch.setenv("STLC_ALLOWED_MODEL_PROVIDERS", "azure-openai,openai")
    monkeypatch.setenv("STLC_ALLOWED_ADO_AUTH_MODES", "entra,pat")
    monkeypatch.setenv("STLC_TELEMETRY_ENABLED", "false")
    # Content-review tests explicitly enable the model with an offline fake.
    monkeypatch.setenv("STLC_PROMPT_INJECTION_MODEL_CHECK_ENABLED", "false")
    for setting in ("SMALL_MODEL_NAME", "SMALL_PROVIDER"):
        monkeypatch.delenv(setting, raising=False)
