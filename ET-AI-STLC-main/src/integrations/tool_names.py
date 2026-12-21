"""Canonical agent-facing tool names and input contracts shared by every adapter."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Tuple


@dataclass(frozen=True)
class CanonicalToolContract:
    arguments: Tuple[str, ...]
    required: FrozenSet[str] = frozenset()
    external_id_arguments: FrozenSet[str] = frozenset()


def _contract(
    arguments: tuple[str, ...],
    *,
    required: tuple[str, ...] = (),
    external_ids: tuple[str, ...] = (),
) -> CanonicalToolContract:
    return CanonicalToolContract(
        arguments=arguments,
        required=frozenset(required),
        external_id_arguments=frozenset(external_ids),
    )

WORK_READ_TOOL_NAMES = frozenset(
    {
        "work_search",
        "work_get",
        "identity_resolve",
        "work_team_settings_get",
        "work_current_iteration",
        "work_attachments_download",
    }
)

WORK_WRITE_TOOL_NAMES = frozenset(
    {
        "work_create",
        "work_update",
        "work_comment_add",
        "work_tags_add",
        "work_link",
        "defect_create_child",
        "artifact_upload",
        "work_attachment_add",
    }
)

WORK_TOOL_NAMES = WORK_READ_TOOL_NAMES | WORK_WRITE_TOOL_NAMES

TEST_TOOL_NAMES = frozenset(
    {
        "test_plan_list",
        "test_plan_create",
        "test_plan_update",
        "test_suite_create",
        "test_suite_update",
        "test_case_add_to_suite",
        "test_case_create",
        "test_case_update",
        "test_plan_publish_artifact",
        "test_cases_publish_artifact",
        "test_result_publish",
        "test_case_record_outcome",
        "test_result_link_defect",
    }
)

CANONICAL_INTEGRATION_TOOL_NAMES = WORK_TOOL_NAMES | TEST_TOOL_NAMES


CANONICAL_TOOL_CONTRACTS = {
    "work_search": _contract(("query", "top", "work_item_types_csv", "states_csv", "tags_csv", "assigned_to", "area_paths_csv")),
    "work_get": _contract(("id", "include_comments", "comments_top"), required=("id",), external_ids=("id",)),
    "identity_resolve": _contract(("identity",), required=("identity",)),
    "work_team_settings_get": _contract(("team",), required=("team",)),
    "work_current_iteration": _contract(("team",), required=("team",)),
    "work_attachments_download": _contract(("work_item_id", "output_path"), required=("work_item_id", "output_path"), external_ids=("work_item_id",)),
    "work_create": _contract(("work_item_type", "title", "description", "assigned_to", "state", "priority", "tags_csv", "area_path", "iteration_path"), required=("work_item_type", "title")),
    "work_update": _contract(("id", "state", "assigned_to", "priority"), required=("id",), external_ids=("id",)),
    "work_comment_add": _contract(("id", "comment"), required=("id", "comment"), external_ids=("id",)),
    "work_tags_add": _contract(("id", "tags_csv"), required=("id", "tags_csv"), external_ids=("id",)),
    "work_link": _contract(("source_id", "target_id", "link_type", "comment"), required=("source_id", "target_id", "link_type"), external_ids=("source_id", "target_id")),
    "defect_create_child": _contract(("parent_work_item_id", "title", "description", "assigned_to", "state", "priority", "tags_csv", "area_path", "iteration_path", "relation_comment"), required=("parent_work_item_id", "title", "description"), external_ids=("parent_work_item_id",)),
    "artifact_upload": _contract(("file_path",), required=("file_path",)),
    "work_attachment_add": _contract(("id", "attachment_url", "comment"), required=("id", "attachment_url"), external_ids=("id",)),
    "test_plan_list": _contract(("top",)),
    "test_plan_create": _contract(("name", "area_path", "iteration"), required=("name",)),
    "test_plan_update": _contract(("plan_id", "name", "area_path", "iteration"), required=("plan_id",), external_ids=("plan_id",)),
    "test_suite_create": _contract(("plan_id", "name", "suite_type", "parent_suite_id"), required=("plan_id", "name"), external_ids=("plan_id", "parent_suite_id")),
    "test_suite_update": _contract(("plan_id", "suite_id", "name"), required=("plan_id", "suite_id"), external_ids=("plan_id", "suite_id")),
    "test_case_add_to_suite": _contract(("plan_id", "suite_id", "test_case_id"), required=("plan_id", "suite_id", "test_case_id"), external_ids=("plan_id", "suite_id", "test_case_id")),
    "test_case_create": _contract(("title", "steps", "description", "priority", "assigned_to", "state", "tags_csv"), required=("title",)),
    "test_case_update": _contract(("id", "title", "steps", "description", "priority", "assigned_to", "state"), required=("id",), external_ids=("id",)),
    "test_plan_publish_artifact": _contract(("work_item_id", "file_path", "plan_name", "suite_name", "plan_id"), required=("work_item_id", "file_path"), external_ids=("work_item_id", "plan_id")),
    "test_cases_publish_artifact": _contract(("work_item_id", "file_path", "plan_id", "suite_id", "state", "tags_csv"), required=("work_item_id", "file_path"), external_ids=("work_item_id", "plan_id", "suite_id")),
    "test_result_publish": _contract(("outcome", "test_case_id", "test_point_id", "run_id", "run_name", "plan_id", "duration_ms", "comment", "attachment_paths_csv"), required=("outcome", "test_case_id"), external_ids=("test_case_id", "test_point_id", "run_id", "plan_id")),
    "test_case_record_outcome": _contract(("test_case_id", "outcome", "test_point_id", "run_id", "run_name", "plan_id", "duration_ms", "comment", "attachment_paths_csv"), required=("test_case_id", "outcome"), external_ids=("test_case_id", "test_point_id", "run_id", "plan_id")),
    "test_result_link_defect": _contract(("run_id", "result_id", "bug_id"), required=("run_id", "result_id", "bug_id"), external_ids=("run_id", "result_id", "bug_id")),
}


def validate_canonical_tool_schemas(tools: Dict[str, Any]) -> None:
    """Reject adapters whose agent-facing input schema drifts under a canonical name."""
    for name, tool in tools.items():
        contract = CANONICAL_TOOL_CONTRACTS[name]
        if getattr(tool, "name", None) != name:
            raise ValueError(
                f"Canonical integration tool '{name}' has a different agent-facing name: "
                f"{getattr(tool, 'name', None)!r}"
            )
        args_schema = getattr(tool, "args_schema", None)
        if args_schema is None or not hasattr(args_schema, "model_json_schema"):
            raise ValueError(f"Canonical integration tool '{name}' has no inspectable args schema")
        schema = args_schema.model_json_schema()
        properties = schema.get("properties") or {}
        if tuple(properties) != contract.arguments:
            raise ValueError(
                f"Canonical integration tool '{name}' arguments differ from the contract: "
                f"expected {contract.arguments}, got {tuple(properties)}"
            )
        required = frozenset(schema.get("required") or ())
        if required != contract.required:
            raise ValueError(
                f"Canonical integration tool '{name}' required arguments differ from the contract"
            )
        for argument in contract.external_id_arguments:
            if argument not in properties:
                continue
            encoded = json.dumps(properties[argument], sort_keys=True)
            if '"string"' not in encoded:
                raise ValueError(
                    f"Canonical integration tool '{name}' identifier '{argument}' must accept strings"
                )
