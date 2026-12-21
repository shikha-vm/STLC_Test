"""Shared FastAPI service for the configured provider webhook."""

from __future__ import annotations
import asyncio
import uvicorn
import logging
import os
from contextlib import asynccontextmanager, suppress

from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

# Andromeda configures its Langfuse callback when imported by the modules below.
load_dotenv()

from src.observability import configure_observability
configure_observability()

from src.integrations.config import AZURE_DEVOPS, IntegrationSettings
from src.integrations.contracts import IntegrationAdapterNotImplemented
from src.runtime import close_runtime, get_dispatcher
from src.webhooks import azure_devops_webhook, github_webhook, jira_webhook, gitlab_webhook
from src.webhooks.limits import WebhookLimitsMiddleware
from src.webhooks.ado_token_broker import mount_token_broker
from src.webhooks.service_bus import ServiceBusSettings, consume_events
from src.security import configured_values, SecurityPolicyError, EventAuthorizationError

API_BIND_HOST = "0.0.0.0"
API_BIND_PORT = 8080
WEBHOOK_PORT_ENV = "STLC_WEBHOOK_PORT"

EVENT_ROUTERS: dict[str, APIRouter] = {
    AZURE_DEVOPS: azure_devops_webhook.router,
    "github": github_webhook.router,
    "jira": jira_webhook.router,
    "gitlab": gitlab_webhook.router,
}

EVENT_CONFIG_MODULES = {
    AZURE_DEVOPS: azure_devops_webhook,
    "github": github_webhook,
    "jira": jira_webhook,
    "gitlab": gitlab_webhook,
}

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    from src.defect_approval import approval_required
    approval_required()
    config = EVENT_CONFIG_MODULES[app.state.event_provider].get_webhook_config()
    if not config.shared_secret:
        raise SecurityPolicyError("The selected webhook requires authentication")
    if not configured_values("STLC_ALLOWED_TRIGGER_ACTORS"):
        raise SecurityPolicyError("STLC_ALLOWED_TRIGGER_ACTORS must explicitly authorize trigger accounts")
    bus_settings = ServiceBusSettings.from_env()
    if bus_settings and app.state.event_provider != AZURE_DEVOPS:
        raise SecurityPolicyError("Service Bus ingress currently requires Azure DevOps events")
    await run_in_threadpool(get_dispatcher)
    consumer = None
    app.state.service_bus_enabled = bus_settings is not None
    app.state.service_bus_connected = False
    try:
        if bus_settings:
            consumer = asyncio.create_task(consume_events(app, bus_settings, config.shared_secret))
        yield
    finally:
        try:
            if consumer is not None:
                consumer.cancel()
                with suppress(asyncio.CancelledError):
                    await consumer
        finally:
            try:
                await run_in_threadpool(close_runtime)
            finally:
                broker = getattr(app.state, "ado_token_broker", None)
                if broker is not None:
                    await run_in_threadpool(broker.credential.close)


def create_app(settings: IntegrationSettings | None = None) -> FastAPI:
    selected = settings or IntegrationSettings.from_env()
    try:
        router = EVENT_ROUTERS[selected.event_provider]
    except KeyError:
        raise IntegrationAdapterNotImplemented(
            f"Event provider '{selected.event_provider}' is not implemented"
        ) from None

    application = FastAPI(title="ET-AI-STLC", version="0.1.0", lifespan=lifespan)
    application.state.event_provider = selected.event_provider
    application.add_middleware(WebhookLimitsMiddleware)
    mount_token_broker(application)

    @application.exception_handler(EventAuthorizationError)
    async def unauthorized_trigger(request: Request, exc: EventAuthorizationError) -> JSONResponse:
        # Keep authorization denials consistent for every mounted provider,
        # including adapters that delegate directly to the shared prompt builder.
        return JSONResponse(status_code=403, content={"detail": {"status": "trigger_not_authorized"}})

    @application.get("/health")
    async def health():
        if getattr(application.state, "service_bus_enabled", False) and not application.state.service_bus_connected:
            return JSONResponse({"status": "unavailable", "service": "et-ai-stlc"}, status_code=503)
        return {"status": "ok", "service": "et-ai-stlc"}

    application.include_router(router)
    return application


def webhook_port() -> int:
    raw = os.getenv(WEBHOOK_PORT_ENV, str(API_BIND_PORT)).strip()
    try:
        port = int(raw)
    except ValueError:
        raise ValueError(f"{WEBHOOK_PORT_ENV} must be an integer") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"{WEBHOOK_PORT_ENV} must be between 1 and 65535")
    return port


app = create_app()


def main() -> None:

    load_dotenv()
    uvicorn.run(
        "src.api:app",
        host=API_BIND_HOST,
        port=webhook_port(),
        factory=False,
        log_level=os.getenv("UVICORN_LOG_LEVEL", "info").lower(),
    )


if __name__ == "__main__":
    main()
