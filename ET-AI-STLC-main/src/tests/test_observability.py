"""PII/PHI masking at the SDK and OpenTelemetry export boundaries, without network I/O."""
import copy
import json
from functools import partial
from uuid import uuid4

import pytest

from src import observability


@pytest.mark.parametrize("field", [
    "email", "phoneNumber", "fax_number", "SSN", "socialSecurityNumber",
    "dateOfBirth", "DOB", "birthdate", "first_name", "lastName", "full_name",
    "displayName", "uniqueName", "username", "contactName", "physicianName",
    "patientId", "member_id", "subscriberNumber", "insuredName", "claimant_name",
    "mailingAddress", "postal_code", "medicalRecordNumber", "MRN",
    "diagnosis", "diagnoses", "medicalHistory", "medications", "prescription",
    "treatment", "clinical_notes", "labResults", "health_data", "patient",
    "insuranceId", "policyNumber", "account_number", "claim_id",
    "passport_number", "driverLicenseNumber", "creditCardNumber", "bank_account",
    "langfuse.trace.metadata.patient_name", "app.patient.id", "PII", "PHI",
])
@pytest.mark.parametrize("value", ["sensitive value", 123456789, {"nested": ["private"]}])
def test_sensitive_fields_are_masked_regardless_of_value_type(field, value):
    raw = {"metadata": [{field: value}], "name": "test_case_get", "input_tokens": 123}
    original = copy.deepcopy(raw)
    masked = observability.mask_data(data=raw)
    assert masked == {
        "metadata": [{field: "[REDACTED PII/PHI]"}],
        "name": "test_case_get", "input_tokens": 123,
    }
    assert raw == original


@pytest.mark.parametrize("value", [
    "person@example.test", "123-45-6789", "123 45 6789", "123456789",
    "(415) 555-0123", "+1 415-555-0123 ext. 42", "415.555.0123", "4155550123",
    "+44 20 7946 0958", "+442079460958", "4111 1111 1111 1111",
    "4111-1111-1111-1111", "4111111111111111",
])
def test_common_identifiers_in_free_text(value):
    masked = observability.mask_data(data=f"Received {value}; status=ok")
    assert value not in masked
    assert "[REDACTED " in masked
    assert masked.endswith("; status=ok")


@pytest.mark.parametrize("text,values", [
    ("Patient Name: Jane Doe; status=ok", ["Jane Doe"]),
    ("DOB=1980-04-12; status=ok", ["1980-04-12"]),
    ("Medical record number: MRN-87654; status=ok", ["MRN-87654"]),
    ("Mailing address: 123 Oak Street, Boston MA 02110; status=ok", ["123 Oak Street", "02110"]),
    ("Diagnosis: diabetes, hypertension; status=ok", ["diabetes", "hypertension"]),
    ('Medications: "insulin, metformin"; status=ok', ["insulin", "metformin"]),
    ("**Clinical notes:** private findings; status=ok", ["private findings"]),
    ("response={'full_name': 'Jane Doe', 'diagnosis': 'asthma'}; status=ok", ["Jane Doe", "asthma"]),
])
def test_labeled_personal_and_health_text(text, values):
    masked = observability.mask_data(data=text)
    assert all(value not in masked for value in values)
    assert masked.endswith("; status=ok")


@pytest.mark.parametrize("encode", [
    lambda value: value,
    lambda value: json.dumps(value),
    lambda value: value.replace("patient_name", r"patient\u005fname"),
])
def test_serialized_json_preserves_shape_and_masks_escaped_fields(encode):
    payload = {
        "messages": [{"content": {"patient_name": "Jane Doe", "diagnosis": "diabetes"}}],
        "output": {"text": "SSN 123-45-6789"},
        "metadata": {"fullName": "Jane Doe", "date_of_birth": "1980-04-12"},
        "input_tokens": 123, "success": True,
    }
    serialized = encode(json.dumps(payload))
    masked = observability.mask_data(data=serialized)
    assert all(value not in masked for value in ("Jane Doe", "diabetes", "123-45-6789", "1980-04-12"))
    decoded = json.loads(masked)
    if isinstance(decoded, str):
        decoded = json.loads(decoded)
    assert decoded["messages"][0]["content"]["patient_name"] == "[REDACTED PII/PHI]"
    assert decoded["input_tokens"] == 123
    assert decoded["success"] is True


def test_safe_content_and_metrics_are_preserved():
    payload = {
        "name": "test_case_get", "model": "gpt-test", "role": "assistant",
        "work_item_id": 13825, "input_tokens": 123456789, "output_tokens": 456,
        "gen_ai.usage.input_tokens": 123, "token_count": 123456789012345,
        "cost": 0.123456789012345, "success": True, "empty": None,
        "messages": ["Run the regression tests for work item 13825."],
    }
    assert observability.mask_data(data=payload) == payload
    serialized = json.dumps(payload, indent=2)
    assert observability.mask_data(data=serialized) == serialized


def test_serialized_keys_keep_existing_secret_and_email_protection(monkeypatch):
    monkeypatch.setenv("ADO_PAT", "runtime-private-value")
    serialized = json.dumps({"runtime-private-value": "ok", "person@example.test": "ok"})
    masked = observability.mask_data(data=serialized)
    assert "runtime-private-value" not in masked
    assert "person@example.test" not in masked
    assert list(json.loads(masked).values()) == ["ok", "ok"]
    assert observability.mask_data(data=json.loads(serialized)) == json.loads(masked)


def test_disabling_pii_redaction_keeps_credential_redaction(monkeypatch):
    monkeypatch.setenv("ADO_PAT", "runtime-private-secret")
    payload = {
        "diagnosis": "diabetes", "patient_name": "Jane Doe", "api_key": "private-key",
        "text": "person@example.test 123-45-6789 runtime-private-secret",
    }
    masked = observability.redact(payload, redact_pii=False)
    assert masked["diagnosis"] == "diabetes"
    assert masked["patient_name"] == "Jane Doe"
    assert masked["api_key"] == "[REDACTED]"
    assert masked["text"] == "person@example.test 123-45-6789 [REDACTED]"


def test_enabled_langfuse_masks_sdk_and_framework_exports(monkeypatch):
    import langfuse
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    # Use the installed SDK and its real export processor with an in-memory sink.
    # No trace payload or credential is sent to an external service.
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    public_key = f"pk-test-{uuid4().hex}"
    monkeypatch.setenv("STLC_TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://approved.test")
    monkeypatch.setenv("STLC_ALLOWED_TELEMETRY_HOSTS", "approved.test")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", public_key)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "test-secret")
    monkeypatch.setattr(observability, "_client", None)
    monkeypatch.setattr(observability, "_configuration", None)
    monkeypatch.setattr(langfuse, "Langfuse", partial(
        langfuse.Langfuse, tracer_provider=provider, span_exporter=exporter,
    ))
    observability.configure_observability()
    client = observability._client
    try:
        observability.configure_observability()
        assert observability._client is client
        # Andromeda callbacks obtain this same masked shared client.
        shared = langfuse.get_client(public_key=public_key)
        assert shared._resources is client._resources
        assert shared._mask is observability.mask_data
        assert shared._resources.mask_otel_spans is observability.mask_exported_spans

        raw_input = {"patientName": "Jane Doe", "request": "Call (415) 555-0123"}
        original = copy.deepcopy(raw_input)
        with client.start_as_current_observation(name="agent", as_type="span", input=raw_input) as span:
            span.update(output={"diagnosis": "diabetes"}, metadata={"mrn": "MRN-87654"})
        assert raw_input == original

        with provider.get_tracer("openai").start_as_current_span("framework") as span:
            span.set_attributes({
                "gen_ai.request.model": "gpt-test",
                "gen_ai.input.messages": json.dumps({"patient_name": "Jane Doe", "diagnosis": "diabetes"}),
                "gen_ai.output.messages": "SSN 123-45-6789",
                "app.member_id": 87654321,
                "app.notes": ("DOB: 1980-04-12", "person@example.test"),
                "app.person@example.test": "keyed note",
                "gen_ai.usage.input_tokens": 123,
                "gen_ai.usage.output_tokens": 456,
                "app.success": True,
            })
        client.flush()
        exported = {span.name: span.attributes for span in exporter.get_finished_spans()}
        assert set(exported) == {"agent", "framework"}
        serialized = json.dumps({name: dict(attributes) for name, attributes in exported.items()})
        for value in ("Jane Doe", "diabetes", "MRN-87654", "123-45-6789", "1980-04-12", "person@example.test", "415", "87654321"):
            assert value not in serialized
        assert exported["framework"]["app.member_id"] == "[REDACTED PII/PHI]"
        assert "app.person@example.test" not in exported["framework"]
        assert exported["framework"]["gen_ai.usage.input_tokens"] == 123
        assert exported["framework"]["gen_ai.usage.output_tokens"] == 456
        assert exported["framework"]["app.success"] is True
    finally:
        client.shutdown()
        provider.shutdown()
