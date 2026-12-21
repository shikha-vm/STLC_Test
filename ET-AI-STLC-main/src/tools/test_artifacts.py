from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional


def format_agent_artifact_fix_retry_guidance(detail: str) -> str:
    """
    Appended to ValueError / tool errors so the LLM gets explicit repair-and-retry instructions.
    """
    return (
        f"{detail}\n\n"
        "Agent guidance: have the owning planner/designer repair the same workspace file, supplying its path "
        "and this exact error. Use edit_file or write_file directly only if those tools are available to your role. "
        "For JSON, ensure there are no raw line breaks inside quoted strings (use `\\n` in the string, "
        "or merge the string onto one line). Check the required artifact schema, then retry the failed step once "
        "on the same path: `test_plan_publish_artifact`, "
        "`test_cases_publish_artifact`, `artifact_upload`, or `work_attachment_add` as appropriate. "
        "Do not loop the same failing call indefinitely; one repair + one retry, then use fallback (attach + comment) if still blocked."
    )


def _raise_artifact_error(message: str) -> None:
    raise ValueError(format_agent_artifact_fix_retry_guidance(message))


def artifact_search_roots() -> list[Path]:
    from src.tools.workspace import get_workspace_base

    src_root = Path(__file__).resolve().parents[1]
    repo_root = src_root.parent
    roots: list[Path] = []
    for root in (get_workspace_base(), Path.cwd(), src_root, repo_root):
        resolved = root.resolve()
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _relative_artifact_path_variants(relative: str) -> list[str]:
    """
    The agent often invents a duplicate name like `foo.publish.json` when the file on disk is
    `foo.json`. Try the exact path first, then the canonical `.json` sibling.
    """
    rel = relative.replace("\\", "/").lstrip("/")
    variants = [rel]
    if rel.endswith(".publish.json"):
        stem = rel[: -len(".publish.json")]
        if stem:
            variants.append(f"{stem}.json")
    out: list[str] = []
    seen: set[str] = set()
    for v in variants:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def resolve_artifact_path(file_path: str) -> Path:
    candidate = Path(file_path).expanduser()
    if candidate.is_absolute():
        resolved = candidate.resolve()
        if resolved.is_file():
            return resolved
        if str(resolved).endswith(".publish.json"):
            alt = Path(str(resolved)[: -len(".publish.json")] + ".json")
            if alt.is_file():
                return alt.resolve()
        _raise_artifact_path_not_found(file_path, candidate_is_absolute=True, tried_path=resolved)

    roots = artifact_search_roots()
    for rel in _relative_artifact_path_variants(str(candidate)):
        for root in roots:
            resolved = (root / rel).resolve()
            if resolved.is_file():
                return resolved

    _raise_artifact_path_not_found(file_path, candidate_is_absolute=False, tried_path=None)


def _raise_artifact_path_not_found(
    file_path: str, *, candidate_is_absolute: bool, tried_path: Optional[Path]
) -> None:
    roots = artifact_search_roots()
    searched = ", ".join(str(root) for root in roots)
    hint = (
        " The designer/supervisor usually writes `artifacts/test-designs/<name>_test-design.json` "
        "(not `..._test-design.publish.json` unless you created that file explicitly). "
        "Use list_directory on `artifacts/test-designs` to confirm the exact filename, or pass the "
        "path returned by the test-designer. Ensure `ET_AI_STLC_WORKSPACE` points at the package `src/` "
        "directory if artifacts live there."
    )
    if candidate_is_absolute and tried_path is not None:
        msg = f"Artifact file does not exist: {tried_path}.{hint}"
    else:
        msg = f"Artifact file does not exist: {file_path}. Searched under: {searched}.{hint}"
    raise FileNotFoundError(msg)


def load_json_artifact(file_path: str) -> tuple[Path, Dict[str, Any]]:
    resolved = resolve_artifact_path(file_path)
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(
            format_agent_artifact_fix_retry_guidance(
                f"Artifact must be valid JSON: {resolved} "
                f"(line {exc.lineno}, column {exc.colno}: {exc.msg})"
            )
        ) from exc
    if not isinstance(payload, dict):
        raise ValueError(
            format_agent_artifact_fix_retry_guidance(
                "Artifact root must be a JSON object (a single top-level `{ ... }`)."
            )
        )
    return resolved, payload


def pretty_json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True)


def _require_string(payload: Dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        _raise_artifact_error(f"Artifact field '{key}' must be a non-empty string")
    return value.strip()


def _normalize_string_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        _raise_artifact_error("Expected a list of strings")
    result: List[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            continue
        result.append(item.strip())
    return result


def _normalize_step_list(value: Any) -> List[Dict[str, str]]:
    if value is None:
        return []
    if not isinstance(value, list):
        _raise_artifact_error("Expected a list of steps")

    steps: List[Dict[str, str]] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            steps.append({"action": item.strip(), "expected": ""})
            continue
        if isinstance(item, dict):
            action = str(item.get("action") or "").strip()
            if item.get("expected") is not None and not isinstance(item["expected"], str):
                _raise_artifact_error("A step's expected result must be a string")
            expected = str(item.get("expected") or "").strip()
            if not action:
                continue
            steps.append({"action": action, "expected": expected})
    return steps


def _normalize_optional_external_id(value: Any, field: str) -> Optional[str]:
    """Normalize an opaque provider-owned identifier without imposing Azure semantics."""
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        _raise_artifact_error(f"Artifact field '{field}' must be a string or integer identifier")
    normalized = str(value).strip()
    if not normalized or len(normalized) > 256:
        _raise_artifact_error(
            f"Artifact field '{field}' must be a non-empty external identifier no longer than 256 characters"
        )
    return normalized


def normalize_test_plan_artifact(payload: Dict[str, Any]) -> Dict[str, Any]:
    if payload.get("artifact_type") != "test_plan":
        _raise_artifact_error("Artifact field 'artifact_type' must be 'test_plan'")

    title = _require_string(payload, "title")
    objective = _require_string(payload, "objective")
    summary_markdown = str(payload.get("summary_markdown") or "").strip()
    suites_value = payload.get("suites")
    suites: List[Dict[str, Any]] = []
    if suites_value is None:
        suites_value = [{"name": title, "scenarios": payload.get("scenarios") or []}]
    if not isinstance(suites_value, list) or not suites_value:
        _raise_artifact_error("Test plan artifact must contain a non-empty 'suites' list")

    for suite in suites_value:
        if not isinstance(suite, dict):
            _raise_artifact_error("Each suite must be a JSON object")
        suite_name = _require_string(suite, "name")
        scenarios_raw = suite.get("scenarios") or []
        if not isinstance(scenarios_raw, list):
            _raise_artifact_error("Suite field 'scenarios' must be a list")
        scenarios: List[Dict[str, Any]] = []
        for scenario in scenarios_raw:
            if not isinstance(scenario, dict):
                _raise_artifact_error("Each scenario must be a JSON object")
            scenario_title = _require_string(scenario, "title")
            scenarios.append(
                {
                    "id": str(scenario.get("id") or "").strip(),
                    "title": scenario_title,
                    "purpose": str(scenario.get("purpose") or "").strip(),
                    "preconditions": _normalize_string_list(scenario.get("preconditions")),
                    "expected": _normalize_string_list(scenario.get("expected")),
                    "tags": _normalize_string_list(scenario.get("tags")),
                }
            )
        suites.append(
            {
                "name": suite_name,
                "external_suite_id": _normalize_optional_external_id(suite.get("external_suite_id"), "external_suite_id"),
                "scenarios": scenarios,
            }
        )

    return {
        "artifact_type": "test_plan",
        "title": title,
        "external_plan_id": _normalize_optional_external_id(payload.get("external_plan_id"), "external_plan_id"),
        "objective": objective,
        "summary_markdown": summary_markdown,
        "scope_in": _normalize_string_list(payload.get("scope_in")),
        "scope_out": _normalize_string_list(payload.get("scope_out")),
        "assumptions": _normalize_string_list(payload.get("assumptions")),
        "risks": _normalize_string_list(payload.get("risks")),
        "dependencies": _normalize_string_list(payload.get("dependencies")),
        "entry_criteria": _normalize_string_list(payload.get("entry_criteria")),
        "exit_criteria": _normalize_string_list(payload.get("exit_criteria")),
        "suites": suites,
    }


def normalize_test_design_artifact(
    payload: Dict[str, Any], *, require_expected_results: bool = True,
) -> Dict[str, Any]:
    if payload.get("artifact_type") != "test_design":
        _raise_artifact_error("Artifact field 'artifact_type' must be 'test_design'")

    title = _require_string(payload, "title")
    summary_markdown = str(payload.get("summary_markdown") or "").strip()
    suites_value = payload.get("suites")
    if suites_value is None:
        suites_value = [{"name": title, "test_cases": payload.get("test_cases") or payload.get("cases") or []}]
    if not isinstance(suites_value, list) or not suites_value:
        _raise_artifact_error("Test design artifact must contain a non-empty 'suites' list")

    suites: List[Dict[str, Any]] = []
    total_cases = 0
    references: Dict[tuple[str, str], Dict[str, Any]] = {}
    for suite in suites_value:
        if not isinstance(suite, dict):
            _raise_artifact_error("Each suite must be a JSON object")
        suite_name = _require_string(suite, "name")
        cases_raw = suite.get("test_cases")
        if cases_raw is None:
            cases_raw = suite.get("cases")
        if cases_raw is None:
            cases_raw = suite.get("scenarios")
        if not isinstance(cases_raw, list) or not cases_raw:
            _raise_artifact_error("Each suite must contain a non-empty test case list")

        cases: List[Dict[str, Any]] = []
        for case in cases_raw:
            if not isinstance(case, dict):
                _raise_artifact_error("Each test case must be a JSON object")
            case_title = _require_string(case, "title")
            steps = _normalize_step_list(case.get("steps"))
            if not steps:
                _raise_artifact_error(f"Test case '{case_title}' must contain at least one step")
            expected = _normalize_string_list(case.get("expected"))
            if require_expected_results and not expected and not any(step["expected"] for step in steps):
                _raise_artifact_error(
                    f"Test case '{case_title}' must state an expected result in its steps or case-level expected list. "
                    "Keep unresolved cases in a partial draft instead of publishing them as complete."
                )
            cases.append(
                {
                    "id": _normalize_optional_external_id(case.get("id"), "id") or "",
                    "external_test_case_id": _normalize_optional_external_id(
                        case.get("external_test_case_id"),
                        "external_test_case_id",
                    ),
                    "title": case_title,
                    "purpose": str(case.get("purpose") or "").strip(),
                    "preconditions": _normalize_string_list(case.get("preconditions")),
                    "steps": steps,
                    "expected": expected,
                    "priority": case.get("priority"),
                    "tags": _normalize_string_list(case.get("tags")),
                }
            )
            normalized_case = cases[-1]
            for field in ("id", "external_test_case_id"):
                reference = normalized_case[field]
                if reference:
                    key = (field, reference)
                    if key in references and references[key] != normalized_case:
                        _raise_artifact_error(
                            f"Conflicting test cases reference the same {field} '{reference}'"
                        )
                    references[key] = normalized_case
            total_cases += 1
        suites.append({"name": suite_name, "test_cases": cases})

    return {
        "artifact_type": "test_design",
        "title": title,
        "summary_markdown": summary_markdown,
        "suites": suites,
        "total_test_cases": total_cases,
    }
