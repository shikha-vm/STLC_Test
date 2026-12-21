"""Andromeda job dispatch with stable work-item sessions and retained workspaces."""
from __future__ import annotations

import hashlib
import asyncio
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import asdict
from typing import Any

from andromeda.runtime import (
    AgentCoreRuntimeConfig,
    AzureHostedAgentsConfig,
    ManagedRuntime,
    RuntimeInvocationContext,
    RuntimeJobConfig,
)

from src.integrations.models import ExternalReference
from src.tools.workspace import get_workspace_base, workspace_base_scope
from src.security import positive_int

logger = logging.getLogger(__name__)
APPLICATION_NAME = "stlc_worker"
APPLICATION_IMPORT_PATH = "src.runtime:run_agent_job"
_components_lock = threading.Lock()
_dispatcher: Dispatcher | None = None


class RuntimeCapacityError(RuntimeError):
    """Admission capacity is exhausted; the sender may retry without losing work."""


def runtime_provider() -> str:
    value = os.getenv("STLC_RUNTIME_PROVIDER", "local").strip().lower()
    provider = {"agentcore": "aws", "foundry": "azure"}.get(value, value)
    if provider not in {"local", "aws", "azure"}:
        raise ValueError(
            "STLC_RUNTIME_PROVIDER must be local, aws/agentcore, or azure/foundry"
        )
    return provider


def work_item_session_id(work_item: ExternalReference | None) -> str:
    if work_item is None:
        return "stlc-adhoc-" + uuid.uuid4().hex
    # Azure's historical path key omits the organization-wide item's project.
    # Include the full canonical identity here, never a delivery ID or display URL.
    identity = [
        work_item.provider,
        work_item.connection_id,
        work_item.namespace,
        work_item.kind,
        work_item.external_id,
    ]
    return (
        "stlc-"
        + hashlib.sha256(
            json.dumps(identity, separators=(",", ":")).encode()
        ).hexdigest()
    )


def build_runtime(provider: str, *, deployment: bool = False) -> ManagedRuntime:
    store = os.getenv("STLC_RUNTIME_JOB_STORE", "memory").strip().lower()
    options = None
    if provider == "aws":
        options = AgentCoreRuntimeConfig()
        if not deployment and not options.runtime_arn:
            raise ValueError("AWS dispatch requires AWS_AGENTCORE_RUNTIME_ARN")
    elif provider == "azure":
        options = AzureHostedAgentsConfig(enable_resilient_background=True)
        if not options.project_endpoint or not options.agent_name:
            raise ValueError(
                "Azure dispatch requires FOUNDRY_PROJECT_ENDPOINT and FOUNDRY_AGENT_NAME"
            )
    elif provider != "local":
        raise ValueError(f"Unsupported runtime provider: {provider}")
    return ManagedRuntime(
        provider,
        options=options,
        jobs=RuntimeJobConfig(
            store=store,
            root=get_workspace_base() / ".runtime-jobs"
            if provider == "local" and store == "session"
            else None,
            poll_interval=1.0,
            max_records=1000,
        ),
    )


def bind_application(runtime: ManagedRuntime, provider: str):
    # Keep local workitems/<id> paths intact. Cloud sessions supply a persistent
    # base through context, with the same STLC layout below it.
    return runtime.job(
        APPLICATION_IMPORT_PATH,
        name=APPLICATION_NAME,
        workspace="session" if provider != "local" else None,
    )


def run_agent_job(
    job: dict[str, Any], context: RuntimeInvocationContext
) -> dict[str, str]:
    """Importable synchronous handler; blocking Git/tools stay off the runtime loop."""
    from src.runtime_secrets import ensure_runtime_secrets

    ensure_runtime_secrets(context.provider)
    from src.observability import configure_observability
    configure_observability()
    from src.webhooks.agent_runner import run_agent_prompt
    from src.prompt_injection import PromptInjectionBlockedError
    work_item = ExternalReference(**job["work_item"]) if job.get("work_item") else None
    if context.provider != "local" and context.workspace_path is None:
        raise ValueError("Cloud STLC jobs require a session workspace")
    scope = (
        workspace_base_scope(context.workspace_path)
        if context.provider != "local"
        else nullcontext()
    )
    from src.defect_approval import approval_scope
    with scope, approval_scope(work_item):
        try:
            run_agent_prompt(
                job["prompt"],
                work_item=work_item,
                event_type=job.get("event_type"),
                capture=job.get("capture"),
                raise_errors=True,
                **({"request_data": job["request_data"]} if "request_data" in job else {}),
            )
        except PromptInjectionBlockedError:
            # The safety gate handled the request and posted its notification.
            # Notification/operational failures still propagate as job failures.
            return {"status": "blocked", "reason": "prompt_injection_check", "run_id": context.run_id}
    return {"status": "completed", "run_id": context.run_id}


class Dispatcher:
    def __init__(self):
        self.provider = runtime_provider()
        # Foundry sessions are pinned to their original deployment version. An
        # operator can choose a fresh cloud generation without deleting prior
        # workspaces or changing the broker's canonical per-work-item identity.
        self._session_generation = (
            os.getenv("STLC_RUNTIME_SESSION_GENERATION", "").strip()
            if self.provider != "local" else ""
        )
        if self._session_generation and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", self._session_generation):
            raise ValueError("STLC_RUNTIME_SESSION_GENERATION must be a short deployment identifier")
        self._max_pending = positive_int("STLC_RUNTIME_MAX_PENDING_RUNS", 32)
        self._max_per_item = positive_int("STLC_RUNTIME_MAX_PENDING_PER_WORK_ITEM", 4)
        self._dedup_ttl = positive_int("STLC_WEBHOOK_DEDUP_TTL_SECONDS", 86400)
        self.runtime = build_runtime(self.provider)
        self.application = bind_application(self.runtime, self.provider)
        self._lock = threading.Lock()
        self._handles: dict[str, Any] = {}
        self._sessions: dict[str, str] = {}
        self._deliveries: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._stop = threading.Event()
        self._observer = threading.Thread(
            target=self._observe, name="stlc-runtime-observer", daemon=True
        )
        self._observer.start()

    def submit(self, payload: dict[str, Any], session_id: str, delivery_id: str | None):
        if self._session_generation:
            session_id = "stlc-" + hashlib.sha256(json.dumps(
                [session_id, self._session_generation], separators=(",", ":"),
            ).encode()).hexdigest()
        # A provider's delivery identifier may collide across distinct events.
        # Deduplicate only retries with the same session, identifier and job.
        key = (
            hashlib.sha256(
                json.dumps(
                    [session_id, delivery_id, payload],
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            if delivery_id else None
        )
        with self._lock:
            if self._stop.is_set():
                raise RuntimeError("STLC runtime is shutting down")
            now = time.monotonic()
            while self._deliveries and next(iter(self._deliveries.values()))[0] <= now:
                self._deliveries.popitem(last=False)
            if key and key in self._deliveries:
                return dict(self._deliveries[key][1])
            if len(self._handles) >= self._max_pending or sum(value == session_id for value in self._sessions.values()) >= self._max_per_item:
                raise RuntimeCapacityError("STLC runtime admission capacity exhausted")
            handle = self.application.submit(
                payload, session_id=session_id, idempotency_key=key
            )
            self._handles[handle.run_id] = handle
            self._sessions[handle.run_id] = session_id
            reference = handle.ref.as_dict()
            if key:
                self._deliveries[key] = (now + self._dedup_ttl, reference)
                if len(self._deliveries) > 1000:
                    self._deliveries.popitem(last=False)
        logger.info(
            "STLC runtime accepted run_ref=%s", json.dumps(reference, sort_keys=True)
        )
        return reference

    def _observe(self):
        while not self._stop.wait(1.0):
            with self._lock:
                handles = list(self._handles.values())
            for handle in handles:
                if self._stop.is_set():
                    break
                try:
                    snapshot = handle.refresh()
                except Exception:
                    logger.exception(
                        "STLC runtime status unavailable run_id=%s", handle.run_id
                    )
                    continue  # Transport failure is not job completion.
                if not snapshot.status.terminal:
                    continue
                try:
                    result = handle.result(wait=False)
                    if isinstance(result, dict) and result.get("status") == "blocked":
                        logger.warning(
                            "STLC runtime blocked run_id=%s reason=prompt_injection_check", handle.run_id,
                        )
                    else:
                        logger.info("STLC runtime completed run_id=%s", handle.run_id)
                except (Exception, asyncio.CancelledError):
                    logger.exception("STLC runtime failed run_id=%s", handle.run_id)
                with self._lock:
                    self._handles.pop(handle.run_id, None)
                    self._sessions.pop(handle.run_id, None)

    def close(self):
        self._stop.set()
        self._observer.join()
        if self.provider == "local":
            # Preserve accepted local work on graceful shutdown. Forced process
            # termination remains a failure boundary, as with the old threads.
            with self._lock:
                handles = list(self._handles.values())
            for handle in handles:
                try:
                    handle.result()
                except (Exception, asyncio.CancelledError):
                    logger.exception(
                        "STLC runtime failed during shutdown run_id=%s", handle.run_id
                    )
        self.runtime.close()


def get_dispatcher() -> Dispatcher:
    global _dispatcher
    with _components_lock:
        if _dispatcher is None:
            _dispatcher = Dispatcher()
        return _dispatcher


def close_runtime() -> None:
    global _dispatcher
    with _components_lock:
        current, _dispatcher = _dispatcher, None
    if current is not None:
        current.close()


def submit_agent_prompt(
    prompt: str,
    *,
    work_item: ExternalReference | None = None,
    event_type: str | None = None,
    capture: dict[str, Any] | None = None,
    delivery_id: str | None = None,
    request_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = {
        "prompt": prompt,
        "work_item": asdict(work_item) if work_item else None,
        "event_type": event_type,
        "capture": capture,
    }
    if request_data is not None:
        payload["request_data"] = request_data
    return get_dispatcher().submit(
        payload, work_item_session_id(work_item), delivery_id
    )
