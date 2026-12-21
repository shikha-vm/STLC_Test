"""Cheap design checks shared by handoff validation and provider publication."""
from copy import deepcopy

import pytest

from src.tools.test_artifacts import normalize_test_design_artifact


def design(case):
    return {"artifact_type": "test_design", "title": "Renewal", "test_cases": [case]}


@pytest.mark.parametrize("case", [
    {"title": "Renew", "steps": ["Submit renewal"]},
    {"title": "Renew", "steps": [{"action": "Submit renewal", "expected": " "}], "expected": []},
])
def test_incomplete_cases_are_drafts_and_cannot_pass_publication_checks(case):
    payload = design(case)
    assert normalize_test_design_artifact(payload, require_expected_results=False)["total_test_cases"] == 1
    with pytest.raises(ValueError, match="must state an expected result"):
        normalize_test_design_artifact(payload)


@pytest.mark.parametrize("case", [
    {"title": "Renew", "steps": ["Submit renewal"], "expected": ["The renewal is issued"]},
    {"title": "Renew", "steps": ["Open policy", {"action": "Submit renewal", "expected": "The renewal is issued"}]},
])
def test_case_or_step_results_allow_setup_steps_without_assertions(case):
    assert normalize_test_design_artifact(design(case))["total_test_cases"] == 1


@pytest.mark.parametrize("expected", [True, False, [], {}, 42])
def test_non_text_step_results_cannot_satisfy_the_expected_result_gate(expected):
    with pytest.raises(ValueError, match="expected result must be a string"):
        normalize_test_design_artifact(design({"title": "Renew", "steps": [
            {"action": "Submit renewal", "expected": expected},
        ]}))


@pytest.mark.parametrize("field", ["id", "external_test_case_id"])
@pytest.mark.parametrize("reference", [True, False, [], {}, 1.5])
def test_explicit_case_identifiers_cannot_be_opaque_objects_or_booleans(field, reference):
    case = {"title": "Renew", "steps": ["Submit renewal"], "expected": ["The renewal is issued"], field: reference}
    with pytest.raises(ValueError, match="must be a string or integer identifier"):
        normalize_test_design_artifact(design(case))


@pytest.mark.parametrize("field", ["id", "external_test_case_id"])
def test_conflicting_case_references_are_rejected_before_any_native_write(field):
    case = {"title": "Renew", "steps": ["Submit renewal"], "expected": ["The renewal is issued"], field: "CASE-42"}
    payload = design(case)
    payload["test_cases"].append({**case, "expected": ["The request is rejected"]})
    with pytest.raises(ValueError, match="Conflicting test cases reference the same"):
        normalize_test_design_artifact(payload)


def test_same_native_case_can_belong_to_multiple_suites_without_mutating_input():
    case = {"id": "CASE-42", "external_test_case_id": 42, "title": "Renew",
            "steps": ["Submit renewal"], "expected": ["The renewal is issued"]}
    payload = {"artifact_type": "test_design", "title": "Renewal", "suites": [
        {"name": "Smoke", "test_cases": [deepcopy(case)]},
        {"name": "Regression", "test_cases": [deepcopy(case)]},
    ]}
    original = deepcopy(payload)
    normalized = normalize_test_design_artifact(payload)
    assert normalized["suites"][0]["test_cases"][0]["external_test_case_id"] == "42"
    assert payload == original
