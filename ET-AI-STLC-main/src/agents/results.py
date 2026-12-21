"""Validate child-agent handoffs without adding graph nodes.

Schemas establish a result contract, not the truth of model-authored claims.
Runtime tool receipts and confined file reads provide separately checked evidence.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
import uuid
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from andromeda.core.middleware.wrappers import as_model_response, replace_tool_result
from andromeda.utils.confined_filesystem import ConfinedFilesystem
from andromeda.core.middleware import AgentMiddleware
from andromeda.core.middleware.types import ModelResponse
from andromeda.core.structured_output import ToolStrategy
from andromeda import AIMessage, BaseMessage, HumanMessage, ToolMessage
from andromeda.models.openai import ChatOpenAI
from andromeda.tools import tool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.prompt_injection import (
    BLOCKED_MESSAGE, DIRECT_BLOCKED_MESSAGE, InjectionReviewer, PromptInjectionBlockedError,
    delegated_input_scope,
)
from src.tools.test_artifacts import normalize_test_design_artifact, normalize_test_plan_artifact

_MAX_RESULT = 120_000
_MAX_FILE = 64 * 1024 * 1024
_MAX_RECEIPTS = 512


class ArtifactReference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["test_plan", "test_design", "execution_result", "repository_profile", "file"]
    path: str = Field(min_length=1, max_length=1024)


class DelegateResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["completed", "partial", "blocked", "failed"]
    summary: str = Field(min_length=1, max_length=4000)
    artifacts: list[ArtifactReference] = Field(max_length=32)
    evidence: list[str] = Field(max_length=64)
    blockers: list[str] = Field(max_length=16)


class ExecutionCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    case_id: str = Field(min_length=1, max_length=256)
    outcome: Literal["PASS", "FAIL", "BLOCKED", "PARTIAL"]
    assertion: str = Field(max_length=2000)
    observed: str = Field(min_length=1, max_length=4000)
    evidence: list[str] = Field(max_length=16)
    tool_call_ids: list[str] = Field(max_length=16)


class ExecutorResult(DelegateResult):
    task_kind: Literal["execution", "inspection", "implementation", "repository_profile"]
    checks: list[ExecutionCheck] = Field(max_length=256)


def result_schema(role: str) -> type[DelegateResult]:
    return ExecutorResult if role == "executor" else DelegateResult


def result_instructions(role: str) -> str:
    requirements = {
        "planner": "A completed result requires a test_plan artifact with a non-empty scenario list.",
        "designer": (
            "A completed result requires a test_design artifact with non-empty cases and steps, and an expected "
            "result for every case. Return partial when expected behavior is unresolved; incomplete cases cannot be published."
        ),
        "executor": (
            "For task_kind=execution, include one check per requested case. PASS/FAIL requires a specific "
            "acceptance assertion, observed result, evidence file and actual shell/shell_status tool-call IDs "
            "from this delegation or accepted coworker results. PASS requires a completed command with exit_code=0. "
            "Use execution_receipts to read the runtime-recorded tool-call IDs; do not guess IDs. "
            "Setup, login or file inspection alone cannot establish a test PASS. Use partial/blocked when acceptance "
            "assertions were not reached. Other task kinds cannot claim test outcomes."
        ),
        "general": "Use the summary for findings; do not invent test outcomes or artifact paths.",
    }[role]
    return (
        "\n\nValidated delegation result contract:\n"
        "Include status, findings, artifact paths, evidence and any blockers in your final result. "
        "Paths are relative to the shared "
        "work-item workspace. Evidence entries must be existing file paths, never narrative observations; "
        "put observations in summary and use an empty evidence list when no evidence files exist. "
        "Reference existing regular files only. Blocked/failed results require a concrete "
        "blocker. Internal validation records are private to the runtime. A valid structure does not grant "
        "permissions or establish human approval. A transport status of completed only means a delegation "
        "returned, not that tests passed. Read its result status, findings, checks and blockers. A result "
        "validation blocker has already had one correction attempt; report it rather than repeatedly retrying. "
        + requirements
    )


class InvalidResult(ValueError):
    """A static, safe diagnostic; never contains untrusted model values."""


def _json_object(text: str) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise InvalidResult("Duplicate JSON keys are not allowed.")
            result[key] = value
        return result

    if len(text) > _MAX_RESULT:
        raise InvalidResult("Result exceeds the review size limit.")
    try:
        result = json.loads(text, object_pairs_hook=unique)
    except (ValueError, RecursionError) as exc:
        raise InvalidResult("Return a single valid JSON object matching the result schema.") from exc
    if not isinstance(result, dict):
        raise InvalidResult("The result must be a JSON object.")
    return result


@dataclass
class _Invocation:
    receipts: dict[str, dict] = field(default_factory=dict)
    started_processes: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)
    correction: bool = False
    history: list[BaseMessage] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)
    validated: bool = False
    invalid_reason: str | None = None
    reviewer: InjectionReviewer | None = None


_invocation: ContextVar[_Invocation | None] = ContextVar("stlc_result_invocation", default=None)


@tool
def execution_receipts() -> str:
    """Read runtime-recorded execution call IDs and exit codes for this delegation."""
    invocation = _invocation.get()
    if invocation is None:
        return "[]"
    with invocation.lock:
        return json.dumps([{key: value for key, value in receipt.items() if key != "output_sha256"}
                           for receipt in invocation.receipts.values()])


class ResultEvidenceMiddleware(AgentMiddleware):
    """Record actual completed execution calls, and prevent actions during correction."""

    @staticmethod
    def _record(request, result):
        invocation = _invocation.get()
        if invocation is None or not isinstance(result, ToolMessage) or result.status == "error":
            return
        if not isinstance(result.content, str):
            return
        if request.tool_call["name"] == "shell_start":
            started = re.fullmatch(r"Started shell process ([A-Za-z0-9_-]+)", result.content)
            if started:
                with invocation.lock:
                    if len(invocation.started_processes) < _MAX_RECEIPTS:
                        invocation.started_processes.add(started[1])
            return
        if request.tool_call["name"] not in {"shell", "shell_status"}:
            return
        header = re.fullmatch(r"exit_code=(-?\d+)( timed_out=true)?", result.content.split("\n", 1)[0])
        if request.tool_call["name"] == "shell" and header:
            payload = {"exit_code": int(header[1]), "timed_out": bool(header[2])}
        else:
            try:
                payload = _json_object(result.content)
            except (InvalidResult, TypeError):
                return
        code = payload.get("exit_code")
        if type(code) is not int or payload.get("timed_out") or payload.get("running") or payload.get("killed"):
            return
        with invocation.lock:
            if request.tool_call["name"] == "shell_status" and (
                payload.get("process_id") not in invocation.started_processes
                or payload.get("process_id") != request.tool_call["args"].get("process_id")
            ):
                return
            if len(invocation.receipts) < _MAX_RECEIPTS:
                invocation.receipts[request.tool_call["id"]] = {
                    "tool_call_id": request.tool_call["id"], "tool": request.tool_call["name"],
                    "exit_code": code, "output_sha256": hashlib.sha256(result.content.encode()).hexdigest(),
                }

    def wrap_tool_call(self, request, handler):
        invocation = _invocation.get()
        if invocation is not None and invocation.correction:
            return ToolMessage(content="Result correction cannot run tools or repeat actions.",
                               tool_call_id=request.tool_call["id"], status="error")
        result = handler(request)
        self._record(request, result)
        return result

    async def awrap_tool_call(self, request, handler):
        invocation = _invocation.get()
        if invocation is not None and invocation.correction:
            return ToolMessage(content="Result correction cannot run tools or repeat actions.",
                               tool_call_id=request.tool_call["id"], status="error")
        result = await handler(request)
        self._record(request, result)
        return result

    @staticmethod
    def _response(request, result):
        invocation = _invocation.get()
        if invocation is None:
            return result
        response = as_model_response(result)
        schema = getattr(getattr(request, "response_format", None), "schema", None)
        calls = [call for message in response.result if isinstance(message, AIMessage) for call in message.tool_calls]
        real_calls = [call for call in calls if call["name"] != getattr(schema, "__name__", None)]
        direct_block = invocation.reviewer is not None and invocation.reviewer.blocked
        if isinstance(schema, type) and issubclass(schema, DelegateResult):
            # Native ToolStrategy supplies schema feedback and performs its retry.
            # Bound that repair, and prevent it from repeating application actions.
            malformed = response.structured_response is None and any(
                call["name"] == schema.__name__ for call in calls
            )
            missing = response.structured_response is None and not calls
            if direct_block or (invocation.correction and (real_calls or malformed or missing)):
                invocation.invalid_reason = (
                    "The request was stopped by its safety check." if direct_block else
                    "The result could not be corrected without additional actions."
                )
                blocked = {"status": "blocked", "summary": "The delegate result could not be validated.",
                           "artifacts": [], "evidence": [], "blockers": [invocation.invalid_reason]}
                if issubclass(schema, ExecutorResult):
                    blocked.update(task_kind="execution", checks=[])
                response = ModelResponse(
                    result=[AIMessage(content=json.dumps(blocked))], structured_response=schema.model_validate(blocked),
                )
                result = response
            elif malformed:
                invocation.correction = True
            schema_calls = {call["id"] for call in calls if call["name"] == schema.__name__}
            for index, message in enumerate(response.result):
                if (isinstance(message, ToolMessage) and message.name == schema.__name__
                        and message.tool_call_id in schema_calls and invocation.reviewer is not None):
                    feedback = (
                        "Error: The final result did not match the required schema. Return one corrected result "
                        "with the required fields and allowed values. Do not call tools or repeat actions."
                        if malformed else "Structured result received; application validation follows."
                    )
                    notice = replace_tool_result(message, feedback, source_name="ResultEvidenceMiddleware")
                    notice.status = "error" if malformed else "success"
                    invocation.reviewer.register_host_message(notice)
                    response.result[index] = notice
                    result = response
        invocation.history = [*(request.messages or []), *response.result]
        return result

    @staticmethod
    def _model_request(request):
        # Andromeda 1.3.0 defaults structured tools to "any", which its native
        # OpenAI adapter treats as a function name. Use the provider's supported
        # choice through the public middleware API, preserving explicit choices.
        if (isinstance(request.model, ChatOpenAI)
                and isinstance(request.response_format, ToolStrategy)
                and (request.tool_choice is None or request.tool_choice == "any")):
            return request.override(tool_choice="required")
        return request

    def wrap_model_call(self, request, handler):
        request = self._model_request(request)
        return self._response(request, handler(request))

    async def awrap_model_call(self, request, handler):
        request = self._model_request(request)
        return self._response(request, await handler(request))


class ResultRegistry:
    """Per-supervisor/run proofs; agent text cannot register its own validation."""

    def __init__(self, root: Path, reviewer: InjectionReviewer):
        self.root = Path(root).absolute()
        self.reviewer = reviewer
        self.filesystem = ConfinedFilesystem([self.root], allow_symlinks=False, max_read_bytes=_MAX_FILE)
        self._lock = threading.Lock()
        self._artifacts: dict[str, dict] = {}
        self._checks: dict[str, dict] = {}
        self._histories: OrderedDict[str, dict] = OrderedDict()

    def resume(self, agent: str, messages: list, invocation: _Invocation) -> None:
        """Only host-authored, unchanged AI results in native task history can resume receipts."""
        for message in reversed(messages):
            if not isinstance(message, AIMessage) or message.name != agent or not isinstance(message.content, str):
                continue
            with self._lock:
                proof = self._histories.get(message.id)
            if proof and proof["agent"] == agent and proof["digest"] == hashlib.sha256(message.content.encode()).hexdigest():
                try:
                    if any(self.read(path)[2] != digest for path, digest in proof["files"].items()):
                        return
                except InvalidResult:
                    return
                invocation.receipts.update(proof["receipts"])
                invocation.started_processes.update(proof["started_processes"])
                return

    def remember(self, message: AIMessage, invocation: _Invocation) -> None:
        with invocation.lock:
            receipts = dict(invocation.receipts)
            started = set(invocation.started_processes)
        with self._lock:
            self._histories[message.id] = {
                "agent": message.name, "digest": hashlib.sha256(message.content.encode()).hexdigest(),
                "receipts": receipts, "started_processes": started,
                "files": dict(invocation.files),
            }
            while len(self._histories) > 64:
                self._histories.popitem(last=False)

    def path(self, raw: str) -> tuple[str, Path]:
        if not raw.strip() or "\\" in raw or "\x00" in raw or raw.startswith("~"):
            raise InvalidResult("Use an existing workspace-relative file path.")
        candidate = Path(raw)
        if ".." in candidate.parts:
            raise InvalidResult("Result paths cannot traverse workspace boundaries.")
        if candidate.is_absolute() and candidate.is_relative_to("/workspace"):
            candidate = self.root / candidate.relative_to("/workspace")
        elif not candidate.is_absolute():
            candidate = self.root / candidate
        if not candidate.is_relative_to(self.root) or candidate == self.root:
            raise InvalidResult("Result paths must stay within the current workspace.")
        return candidate.relative_to(self.root).as_posix(), candidate

    def read(self, raw: str, *, json_artifact: bool = False, budget: list[int] | None = None) -> tuple[str, bytes, str]:
        relative, path = self.path(raw)
        limit = _MAX_RESULT if json_artifact else _MAX_FILE
        if budget is not None:
            limit = min(limit, _MAX_FILE - budget[0])
        try:
            with self.filesystem.open(path, "rb") as handle:
                data = handle.read(limit + 1)
        except (OSError, ValueError) as exc:
            raise InvalidResult("A referenced file is missing, unreadable, non-regular or a symbolic link.") from exc
        if not data or len(data) > limit:
            raise InvalidResult("Referenced files must be non-empty and within the review size limit.")
        if budget is not None:
            budget[0] += len(data)
        return relative, data, hashlib.sha256(data).hexdigest()

    def validate(self, raw: Any, role: str, invocation: _Invocation) -> dict:
        try:
            result = result_schema(role).model_validate(raw)
        except ValidationError as exc:
            raise InvalidResult("Result fields, types or allowed values do not match the role's JSON schema.") from exc
        if not result.summary.strip() or any(not item.strip() for item in result.blockers):
            raise InvalidResult("Summary and any blocker entries must be non-empty.")
        if result.status in {"blocked", "failed"} and not result.blockers:
            raise InvalidResult("Blocked/failed results must explain the concrete blocker.")
        files = {}
        budget = [0]
        artifacts = []
        for reference in result.artifacts:
            allowed_kinds = {
                "planner": {"test_plan", "file"}, "designer": {"test_design", "file"},
                "executor": {"execution_result", "repository_profile", "file"}, "general": {"file"},
            }[role]
            if reference.kind not in allowed_kinds:
                raise InvalidResult("An artifact's kind is not permitted for this delegate role.")
            is_json = reference.kind in {"test_plan", "test_design", "execution_result"}
            path, data, digest = self.read(reference.path, json_artifact=is_json, budget=budget)
            if path in files:
                raise InvalidResult("Artifact references must have unique workspace paths.")
            if is_json:
                try:
                    payload = _json_object(data.decode("utf-8"))
                    if payload.get("artifact_type") != reference.kind:
                        raise InvalidResult("Artifact type does not match its declared role.")
                    if reference.kind == "test_plan":
                        normalized = normalize_test_plan_artifact(payload)
                        if not any(suite["scenarios"] for suite in normalized["suites"]):
                            raise InvalidResult("Test plans require at least one scenario.")
                    elif reference.kind == "test_design":
                        normalize_test_design_artifact(
                            payload, require_expected_results=result.status == "completed",
                        )
                except (ValueError, UnicodeError, RecursionError) as exc:
                    detail = (" Test designs require expected results and valid, consistent explicit identifiers; "
                              "return partial when expected behavior is unresolved.") if reference.kind == "test_design" else ""
                    raise InvalidResult("A referenced JSON artifact failed its structural checks." + detail) from exc
                if not self.reviewer.allows(payload, source="delegated_artifact"):
                    raise PromptInjectionBlockedError(BLOCKED_MESSAGE)
            elif reference.kind == "repository_profile":
                if Path(path).name != "AGENTS.md":
                    raise InvalidResult("Repository profiles must reference an AGENTS.md file.")
                try:
                    safe = self.reviewer.allows(data.decode("utf-8"), source="delegated_artifact")
                except UnicodeError:
                    safe = False
                if not safe:
                    raise PromptInjectionBlockedError(BLOCKED_MESSAGE)
            reference.path = path
            files[path] = digest
            artifacts.append({"kind": reference.kind, "path": path, "sha256": digest})
        if result.status == "completed" and role in {"planner", "designer"}:
            required = "test_plan" if role == "planner" else "test_design"
            if not any(item["kind"] == required for item in artifacts):
                raise InvalidResult("A completed planner/designer result requires its role's validated artifact.")
        result.evidence = [self._evidence(path, files, budget) for path in result.evidence]
        checks = []
        with invocation.lock:
            receipts = dict(invocation.receipts)
        if isinstance(result, ExecutorResult):
            if result.task_kind != "execution" and result.checks:
                raise InvalidResult("Only execution tasks can report test-case outcomes.")
            if result.task_kind == "execution" and result.status == "completed" and not result.checks:
                raise InvalidResult("Completed execution requires case-specific outcomes and evidence.")
            if result.task_kind == "repository_profile" and result.status == "completed" and not any(
                item["kind"] == "repository_profile" for item in artifacts
            ):
                raise InvalidResult("Completed profile work requires its AGENTS.md artifact.")
            seen = set()
            for check in result.checks:
                check.case_id = check.case_id.strip()
                if not check.case_id.strip() or check.case_id in seen:
                    raise InvalidResult("Case identifiers must be non-empty and unique within a result.")
                seen.add(check.case_id)
                check.evidence = [self._evidence(path, files, budget) for path in check.evidence]
                if any(call_id not in receipts for call_id in check.tool_call_ids):
                    raise InvalidResult("A check cites an execution call that was not recorded in this delegation.")
                if check.outcome in {"PASS", "FAIL"}:
                    if not check.assertion.strip() or not check.observed.strip() or not check.evidence or not check.tool_call_ids:
                        raise InvalidResult("PASS/FAIL requires an assertion, observed result, evidence and recorded execution calls.")
                    if check.outcome == "PASS" and not all(receipts[call_id]["exit_code"] == 0 for call_id in check.tool_call_ids):
                        raise InvalidResult("PASS requires a completed execution call with exit_code=0.")
                elif result.status == "completed":
                    raise InvalidResult("Incomplete case outcomes cannot be declared completed execution.")
                checks.append(check.model_dump())
        output = result.model_dump()
        for check in output.get("checks", []):
            check.pop("tool_call_ids", None)
        if len(json.dumps(output)) > _MAX_RESULT - 1024:
            raise InvalidResult("The validated result is too large; return a more focused result.")
        with self._lock:
            for artifact in artifacts:
                self._artifacts[artifact["path"]] = artifact
            for check in checks:
                self._checks[check["case_id"]] = {**check, "files": dict(files)}
        invocation.files = files
        invocation.validated = True
        return output

    def _evidence(self, raw: str, files: dict, budget: list[int]) -> str:
        path, _ = self.path(raw)
        if path in files:
            return path
        if len(files) >= 96:
            raise InvalidResult("A result can reference at most 96 distinct files.")
        try:
            path, _, digest = self.read(raw, budget=budget)
        except InvalidResult as exc:
            raise InvalidResult("Evidence entries must be existing workspace file paths. Put observations in summary, "
                                "or return an empty evidence list when no evidence files exist.") from exc
        files[path] = digest
        return path

    def authorize_publication(self, name: str, arguments: dict) -> None:
        if name in {"test_plan_publish_artifact", "test_cases_publish_artifact"}:
            path, data, digest = self.read(arguments["file_path"], json_artifact=True)
            kind = "test_plan" if name == "test_plan_publish_artifact" else "test_design"
            with self._lock:
                proof = self._artifacts.get(path)
            if proof is None or proof["kind"] != kind or proof["sha256"] != digest:
                raise InvalidResult("Publication requires an unchanged artifact from a validated delegate result. Have its owner return a corrected result.")
            if kind == "test_design":
                try:
                    normalize_test_design_artifact(_json_object(data.decode("utf-8")))
                except ValueError as exc:
                    raise InvalidResult("Publication requires an expected result for every case and valid explicit identifiers.") from exc
        elif name in {"test_result_publish", "test_case_record_outcome"}:
            outcome = str(arguments.get("outcome", "")).strip().upper()
            outcome = {"PASSED": "PASS", "FAILED": "FAIL"}.get(outcome, outcome)
            if outcome not in {"PASS", "FAIL"}:
                return
            with self._lock:
                proof = self._checks.get(str(arguments["test_case_id"]).strip())
            if proof is None or proof["outcome"] != outcome:
                raise InvalidResult("Publishing PASS/FAIL requires the same case outcome from a validated executor result.")
            for path in proof["evidence"]:
                if self.read(path)[2] != proof["files"][path]:
                    raise InvalidResult("Execution evidence changed after validation; request a corrected executor result.")
            for raw in str(arguments.get("attachment_paths_csv") or "").split(","):
                if raw.strip() and self.path(raw.strip())[0] not in proof["evidence"]:
                    raise InvalidResult("Case attachments must belong to that case's validated evidence.")


class ResultPublicationMiddleware(AgentMiddleware):
    def __init__(self, registry: ResultRegistry):
        self.registry = registry

    def wrap_tool_call(self, request, handler):
        self.registry.authorize_publication(request.tool_call["name"], request.tool_call["args"])
        return handler(request)

    async def awrap_tool_call(self, request, handler):
        await asyncio.to_thread(self.registry.authorize_publication, request.tool_call["name"], request.tool_call["args"])
        return await handler(request)


class ValidatedDelegate:
    """Native duck-typed Agent contract covers sync, async and background delegation."""

    def __init__(self, agent: Any, role: str, registry: ResultRegistry):
        self._delegate = agent
        self._role = role
        self._registry = registry

    def __getattr__(self, name):
        return getattr(self._delegate, name)

    @staticmethod
    def _content(response):
        if isinstance(response, BaseModel):
            return response.model_dump()
        if isinstance(response, dict):
            return response
        raise InvalidResult("The delegate did not return a structured result.")

    def _validate(self, response, invocation):
        if self._registry.reviewer.blocked:
            raise PromptInjectionBlockedError(DIRECT_BLOCKED_MESSAGE)
        raw = self._content(response)
        if not self._registry.reviewer.allows(raw, source="delegate_result"):
            raise PromptInjectionBlockedError(BLOCKED_MESSAGE)
        return self._registry.validate(raw, self._role, invocation)

    def _finish(self, result, invocation):
        final = AIMessage(content=json.dumps(result), name=self.name, id="stlc-result-" + uuid.uuid4().hex)
        if invocation.validated:
            self._registry.remember(final, invocation)
        history = list(invocation.history)
        # Keep native schema-tool AI/ToolMessage pairs intact for background follow-ups.
        if history and isinstance(history[-1], AIMessage) and not history[-1].tool_calls:
            history.pop()
        return [*history, final]

    def _correction(self, messages, reason, invocation):
        history = list(invocation.history or messages)
        with invocation.lock:
            public_receipts = [{key: value for key, value in receipt.items() if key != "output_sha256"}
                               for receipt in invocation.receipts.values()]
        if public_receipts and not self._registry.reviewer.allows(public_receipts, source="execution_receipts"):
            raise PromptInjectionBlockedError(BLOCKED_MESSAGE)
        receipts = json.dumps(public_receipts)
        correction = HumanMessage(id="stlc-correction-" + uuid.uuid4().hex, content=(
            "Your final delegation result failed validation. " + str(reason) +
            " Return one corrected result using existing observations and files only. Do not rerun tools, "
            "tests or side effects. If the required artifact/evidence does not exist, return partial or blocked "
            "and explain the missing evidence. This is the only formatting correction attempt.\n" + result_instructions(self._role)
            + "\nRuntime-recorded execution receipts:\n" + receipts
        ))
        self._registry.reviewer.register_host_message(correction)
        return [*history, correction]

    @staticmethod
    def _invalid(reason):
        return {"status": "blocked", "summary": "The delegate result could not be validated.",
                "artifacts": [], "evidence": [], "blockers": [str(reason)]}

    def _checked(self, response, invocation):
        if self._registry.reviewer.blocked:
            raise PromptInjectionBlockedError(DIRECT_BLOCKED_MESSAGE)
        return self._invalid(invocation.invalid_reason) if invocation.invalid_reason else self._validate(response, invocation)

    def invoke(self, messages, **kwargs):
        parent = _invocation.get()
        invocation = _Invocation(reviewer=self._registry.reviewer)
        self._registry.resume(self.name, messages, invocation)
        token = _invocation.set(invocation)
        try:
            with delegated_input_scope():
                response = self._delegate.invoke(messages, **kwargs)
            try:
                result = self._checked(response, invocation)
            except InvalidResult as exc:
                if invocation.correction:
                    result = self._invalid(exc)
                else:
                    invocation.correction = True
                    corrected = self._correction(messages, exc, invocation)
                    with delegated_input_scope():
                        response = self._delegate.invoke(corrected, **kwargs)
                    try:
                        result = self._checked(response, invocation)
                    except InvalidResult as correction_error:
                        result = self._invalid(correction_error)
            if parent is not None and invocation.validated:
                with parent.lock:
                    parent.started_processes.update(invocation.started_processes)
                    for call_id, receipt in invocation.receipts.items():
                        if len(parent.receipts) < _MAX_RECEIPTS:
                            parent.receipts[call_id] = receipt
            return self._finish(result, invocation)
        finally:
            _invocation.reset(token)

    async def ainvoke(self, messages, **kwargs):
        parent = _invocation.get()
        invocation = _Invocation(reviewer=self._registry.reviewer)
        await asyncio.to_thread(self._registry.resume, self.name, messages, invocation)
        token = _invocation.set(invocation)
        try:
            with delegated_input_scope():
                response = await self._delegate.ainvoke(messages, **kwargs)
            try:
                result = await asyncio.to_thread(self._checked, response, invocation)
            except InvalidResult as exc:
                if invocation.correction:
                    result = self._invalid(exc)
                else:
                    invocation.correction = True
                    # Receipt review is synchronous and can need callbacks on
                    # this loop. Keep it off-loop, like result validation above.
                    corrected = await asyncio.to_thread(self._correction, messages, exc, invocation)
                    with delegated_input_scope():
                        response = await self._delegate.ainvoke(corrected, **kwargs)
                    try:
                        result = await asyncio.to_thread(self._checked, response, invocation)
                    except InvalidResult as correction_error:
                        result = self._invalid(correction_error)
            if parent is not None and invocation.validated:
                with parent.lock:
                    parent.started_processes.update(invocation.started_processes)
                    for call_id, receipt in invocation.receipts.items():
                        if len(parent.receipts) < _MAX_RECEIPTS:
                            parent.receipts[call_id] = receipt
            return self._finish(result, invocation)
        finally:
            _invocation.reset(token)
