"""Shared, provider-aware model settings for agents and review/vision tools."""

import os
from functools import lru_cache
from typing import Any

from andromeda.config import ModelConfig
from pydantic import BaseModel
from src.observability import configure_observability
from src.security import validate_model_provider


@lru_cache(maxsize=1)
def _entra_inference_provider():
    from azure.identity import AzureCliCredential, ChainedTokenCredential, ManagedIdentityCredential, get_bearer_token_provider
    from src.observability import register_runtime_secret

    credential = ChainedTokenCredential(ManagedIdentityCredential(), AzureCliCredential())

    class MaskedCredential:
        def get_token(self, *scopes, **kwargs):
            token = credential.get_token(*scopes, **kwargs)
            register_runtime_secret(token.token, token.expires_on)
            return token

    return get_bearer_token_provider(MaskedCredential(), "https://cognitiveservices.azure.com/.default")


def _agent_model_config(
    prefix: str, *, use_responses_api: bool = False, reasoning: bool = False,
    model_name: str | None = None, provider_name: str | None = None,
) -> ModelConfig:
    name = model_name or os.getenv(f"{prefix}_MODEL_NAME")
    if not name:
        raise ValueError(f"{prefix}_MODEL_NAME environment variable is not set")
    provider = provider_name or os.getenv(f"{prefix}_PROVIDER")
    if not provider:
        raise ValueError(f"{prefix}_PROVIDER environment variable is not set")
    validate_model_provider(provider)
    provider = provider.strip().lower().replace("-", "_")
    configure_observability()
    other_args = {}
    if provider == "azure_openai":
        auth_mode = os.getenv("AZURE_OPENAI_AUTH_MODE", "api_key").strip().lower()
        if auth_mode not in {"api_key", "entra"}:
            raise ValueError("AZURE_OPENAI_AUTH_MODE must be api_key or entra")
        other_args.update(
            azure_deployment=name,
            azure_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT"),
            api_version=os.getenv("AZURE_OPENAI_API_VERSION"),
        )
        if auth_mode == "entra":
            from openai import omit
            if os.getenv("AZURE_OPENAI_AD_TOKEN"):
                raise ValueError("Remove the static AZURE_OPENAI_AD_TOKEN when using renewable Entra inference")
            # Explicitly omit environment API keys even when a token provider is set.
            other_args.update(api_key=None, default_headers={"api-key": omit},
                              azure_ad_token_provider=_entra_inference_provider())
        else:
            other_args["api_key"] = os.getenv("AZURE_OPENAI_API_KEY")
    elif provider == "openai":
        # Omit absent values so the SDK can use its native defaults.
        for argument, variable in (
            ("api_key", "OPENAI_API_KEY"),
            ("base_url", "OPENAI_BASE_URL"),
        ):
            if value := os.getenv(variable):
                other_args[argument] = value
    if provider in {"azure_openai", "openai"}:
        other_args["use_responses_api"] = use_responses_api
        if reasoning:
            other_args["reasoning"] = {"effort": "medium", "summary": "auto"}
    # Other explicitly approved providers use their SDK's native environment
    # configuration, without receiving Azure credentials or OpenAI-only options.
    return ModelConfig(name=name, provider=provider, other_args=other_args)


def base_agent_model_config(*, use_responses_api: bool = False) -> ModelConfig:
    """Settings for planner/designer/general agents and review/vision tools."""
    return _agent_model_config("BASE", use_responses_api=use_responses_api)


def coding_agent_model_config() -> ModelConfig:
    """Settings shared by the executor and the main supervisor."""
    return _agent_model_config("CODING", use_responses_api=True, reasoning=True)


def small_model_config() -> ModelConfig:
    """Tool-free injection/approval reviewer; retain BASE when no small model is set."""
    name = os.getenv("SMALL_MODEL_NAME", "").strip()
    provider = os.getenv("SMALL_PROVIDER", "").strip()
    if not name:
        if provider:
            raise ValueError("SMALL_PROVIDER requires SMALL_MODEL_NAME")
        return base_agent_model_config()
    return _agent_model_config(
        "SMALL", model_name=name,
        provider_name=provider or os.getenv("BASE_PROVIDER"),
    )


def review_output_schema(schema: type[BaseModel]) -> dict:
    """Provider-compatible structure; callers still enforce the full local schema.

    Azure strict structured output rejects these value constraints. Removing them
    from the wire schema preserves enums, required fields and extra-field checks.
    """
    def compatible(node):
        if not isinstance(node, dict):
            return
        for keyword in ("minLength", "maxLength", "pattern", "format", "minimum", "maximum",
                        "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minItems", "maxItems", "uniqueItems"):
            node.pop(keyword, None)
        for keyword in ("properties", "$defs"):
            for child in node.get(keyword, {}).values():
                compatible(child)
        compatible(node.get("items"))
        for child in node.get("anyOf", []):
            compatible(child)

    result = schema.model_json_schema()
    compatible(result)
    return result


def with_review_output(model: Any, schema: type[BaseModel], *, provider: str) -> Any:
    """Use strict JSON for OpenAI reviews; callers validate the returned decision.

    Passing a Pydantic class through the SDK's parsed completion currently emits
    serializer warnings for its generic ``parsed`` field. Sending the equivalent
    JSON schema avoids that path. The provider validates its supported structural
    subset; callers validate the complete Pydantic contract locally.
    """
    if provider in {"openai", "azure_openai"}:
        return model.with_structured_output(
            review_output_schema(schema), method="json_schema", strict=True,
        )
    return model.with_structured_output(schema)
