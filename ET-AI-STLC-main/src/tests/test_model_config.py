"""Exercise actual SDK client construction without making model requests."""
import pytest
from andromeda.utils.langtils import get_chat_model

from src.agents.model_config import base_agent_model_config, coding_agent_model_config, small_model_config
from src.security import SecurityPolicyError


@pytest.mark.parametrize("provider", ["azure-openai", "openai"])
@pytest.mark.parametrize("role", ["BASE", "CODING", "SMALL"])
def test_model_clients_use_selected_provider_credentials(monkeypatch, provider, role):
    monkeypatch.setenv(f"{role}_MODEL_NAME", "test-deployment")
    monkeypatch.setenv(f"{role}_PROVIDER", provider)
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "azure-test-key")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://test.openai.azure.com/")
    monkeypatch.setenv("AZURE_OPENAI_API_VERSION", "2024-10-21")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://openai.example.test/v1")
    config = {"BASE": base_agent_model_config, "CODING": coding_agent_model_config, "SMALL": small_model_config}[role]()
    model = get_chat_model(config)
    if provider == "azure-openai":
        assert model.root_client.api_key == "azure-test-key"
        assert str(model.root_client.base_url) == (
            "https://test.openai.azure.com/openai/deployments/test-deployment/"
        )
        assert model.client_options["api_version"] == "2024-10-21"
    else:
        assert model.root_client.api_key == "openai-test-key"
        assert str(model.root_client.base_url) == "https://openai.example.test/v1/"
        assert not {"azure_endpoint", "azure_deployment", "api_version"}.intersection(config.other_args)
    assert model.model_name == "test-deployment"
    assert model.use_responses_api is (role == "CODING")


def test_other_approved_provider_does_not_receive_azure_or_openai_options(monkeypatch):
    monkeypatch.setenv("STLC_ALLOWED_MODEL_PROVIDERS", "anthropic")
    monkeypatch.setenv("CODING_MODEL_NAME", "claude-test-model")
    monkeypatch.setenv("CODING_PROVIDER", "anthropic")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "azure-test-key")
    config = coding_agent_model_config()
    assert config.provider == "anthropic"
    assert config.other_args == {}


@pytest.mark.parametrize("role", ["BASE", "CODING", "SMALL"])
def test_model_policy_still_rejects_unapproved_provider(monkeypatch, role):
    monkeypatch.setenv("STLC_ALLOWED_MODEL_PROVIDERS", "azure-openai")
    monkeypatch.setenv(f"{role}_MODEL_NAME", "test-model")
    monkeypatch.setenv(f"{role}_PROVIDER", "openai")
    with pytest.raises(SecurityPolicyError):
        {"BASE": base_agent_model_config, "CODING": coding_agent_model_config, "SMALL": small_model_config}[role]()


def test_small_model_provider_fallback_and_base_compatibility(monkeypatch):
    monkeypatch.setenv("BASE_MODEL_NAME", "base-deployment")
    monkeypatch.setenv("BASE_PROVIDER", "azure-openai")
    assert small_model_config().name == "base-deployment"
    monkeypatch.setenv("SMALL_MODEL_NAME", "small-deployment")
    config = small_model_config()
    assert config.name == "small-deployment" and config.provider == "azure_openai"


def test_small_provider_cannot_be_silently_ignored(monkeypatch):
    monkeypatch.setenv("SMALL_PROVIDER", "azure-openai")
    with pytest.raises(ValueError, match="requires SMALL_MODEL_NAME"):
        small_model_config()


def test_review_wire_schema_preserves_nested_structure_and_property_names():
    from pydantic import BaseModel, ConfigDict, Field
    from src.agents.model_config import review_output_schema

    class Detail(BaseModel):
        model_config = ConfigDict(extra="forbid")
        pattern: str = Field(min_length=1, max_length=5, pattern="^ok")
        minimum: int = Field(ge=1, le=5)

    class Review(BaseModel):
        model_config = ConfigDict(extra="forbid")
        details: list[Detail] = Field(min_length=1, max_length=2)
        optional: Detail | None

    wire = review_output_schema(Review)
    assert wire["additionalProperties"] is False
    assert wire["properties"]["details"]["items"] == {"$ref": "#/$defs/Detail"}
    assert "minItems" not in wire["properties"]["details"]
    assert "maxItems" not in wire["properties"]["details"]
    detail = wire["$defs"]["Detail"]
    assert set(detail["properties"]) == {"pattern", "minimum"}
    assert detail["required"] == ["pattern", "minimum"]
    assert not {"minLength", "maxLength", "pattern"}.intersection(detail["properties"]["pattern"])
    assert not {"minimum", "maximum"}.intersection(detail["properties"]["minimum"])
    # Generating the provider schema never changes the local constraints.
    assert Detail.model_json_schema()["properties"]["pattern"]["minLength"] == 1


@pytest.mark.parametrize("role", ["BASE", "CODING", "SMALL"])
@pytest.mark.parametrize("with_api_key", [False, True])
def test_entra_inference_reaches_actual_andromeda_sync_async_sdk_and_renews(monkeypatch, role, with_api_key):
    import time
    import httpx
    from azure.core.credentials import AccessToken
    from unittest.mock import Mock
    from src.agents import model_config
    from src.agents.streaming import run_with_responsive_loop
    from src import observability

    monkeypatch.setattr(observability, "_dynamic_secrets", {})
    model_config._entra_inference_provider.cache_clear()
    monkeypatch.setenv(f"{role}_MODEL_NAME", "test-deployment")
    monkeypatch.setenv(f"{role}_PROVIDER", "azure-openai")
    monkeypatch.setenv("AZURE_OPENAI_AUTH_MODE", "entra")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://test.openai.azure.com/")
    monkeypatch.setenv("AZURE_OPENAI_API_VERSION", "2024-10-21")
    if with_api_key:
        monkeypatch.setenv("AZURE_OPENAI_API_KEY", "unused-model-api-key")
    else:
        monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("ADO_TOKEN_BROKER_AUDIENCE", "unrelated-ado-broker")
    monkeypatch.delenv("AZURE_OPENAI_AD_TOKEN", raising=False)
    credential = Mock()
    credential.get_token.side_effect = [
        AccessToken("opaque-llm-entra-token-first", int(time.time()) + 30),
        AccessToken("opaque-llm-entra-token-renewed", int(time.time()) + 3600),
    ]
    monkeypatch.setattr("azure.identity.ChainedTokenCredential", Mock(return_value=credential))
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path.endswith("/responses"):
            body = {"id": "resp_test", "object": "response", "created_at": 1,
                    "model": "test-deployment", "status": "completed",
                    "output": [{"id": "msg_test", "type": "message", "role": "assistant",
                                "status": "completed", "content": [{"type": "output_text", "text": "ok", "annotations": []}]}]}
        else:
            body = {"id": "chat_test", "object": "chat.completion", "created": 1,
                    "model": "test-deployment", "choices": [{"index": 0,
                    "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
        return httpx.Response(200, json=body)

    transport = httpx.MockTransport(respond)
    sync = httpx.Client(transport=transport)
    asynchronous = httpx.AsyncClient(transport=transport)
    try:
        config = {"BASE": base_agent_model_config, "CODING": coding_agent_model_config, "SMALL": small_model_config}[role]()
        config.other_args.update(http_client=sync, http_async_client=asynchronous)
        model = get_chat_model(config)
        model.invoke("hello")

        async def invoke():
            await model.ainvoke("hello")
            await model.aclose()
            await asynchronous.aclose()
        run_with_responsive_loop(invoke())
        assert [r.headers["Authorization"] for r in requests] == [
            "Bearer opaque-llm-entra-token-first", "Bearer opaque-llm-entra-token-renewed"]
        assert all("api-key" not in r.headers for r in requests)
        assert all(call.args == ("https://cognitiveservices.azure.com/.default",)
                   for call in credential.get_token.call_args_list)
        assert observability.contains_runtime_secret(b"opaque-llm-entra-token-first")
    finally:
        sync.close()
        model_config._entra_inference_provider.cache_clear()


def test_entra_mode_rejects_static_token_and_invalid_auth_mode(monkeypatch):
    monkeypatch.setenv("BASE_PROVIDER", "azure-openai")
    monkeypatch.setenv("BASE_MODEL_NAME", "test-deployment")
    monkeypatch.setenv("AZURE_OPENAI_AUTH_MODE", "entra")
    monkeypatch.setenv("AZURE_OPENAI_AD_TOKEN", "static-token")
    with pytest.raises(ValueError, match="static"):
        base_agent_model_config()
    monkeypatch.setenv("AZURE_OPENAI_AUTH_MODE", "unknown")
    with pytest.raises(ValueError, match="AZURE_OPENAI_AUTH_MODE"):
        base_agent_model_config()
