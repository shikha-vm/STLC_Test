"""Publication regressions from WI 13901, using Azure-shaped point/run/result responses."""
from __future__ import annotations

import subprocess
import sys

import pytest

from src.tools.azure_devops import AzureDevOpsClient, AzureDevOpsError


def test_client_can_import_before_integration_composition():
    completed = subprocess.run(
        [sys.executable, "-c", "from src.tools.azure_devops import AzureDevOpsClient; "
         "from src.integrations import IntegrationBundle, build_integration_bundle; "
         "assert AzureDevOpsClient and IntegrationBundle and callable(build_integration_bundle)"],
        capture_output=True, text=True, timeout=30,
    )
    assert completed.returncode == 0, completed.stderr


def point(point_id=736, plan_id=13902, case_id=13911, suite_id=13904):
    return {
        "id": point_id,
        "testCase": {"id": str(case_id)},
        "url": f"https://dev.azure.com/org/project/_apis/test/Plans/{plan_id}/Suites/{suite_id}/Points/{point_id}",
    }


@pytest.fixture
def api(monkeypatch):
    client = AzureDevOpsClient(org_url="https://dev.azure.com/org", project="project", pat="test")
    state = {
        "points": [point()], "calls": [], "run_state": "InProgress", "results": [],
        "fail_result": False, "fail_abort": False, "fail_complete": False, "fail_attachment": False,
    }

    def request(method, path, query=None, body=None, **kwargs):
        state["calls"].append((method, path, query, body))
        if path == "/_apis/test/points":
            assert method == "POST"
            assert body == {"pointsFilter": {"testcaseIds": [13911]}}
            start = int(query["$skip"])
            return {"points": state["points"][start:start + int(query["$top"]) ]}
        if path == "/_apis/test/runs" and method == "POST":
            assert body["plan"] == {"id": "13902"}
            assert body["pointIds"] == [736]
            state["results"] = [
                {"id": 100000, "testCase": {"id": "13911"}, "testPoint": {"id": "736"},
                 "state": "Pending", "outcome": "Unspecified"},
            ]
            return {"id": 3074}
        if path == "/_apis/test/runs/3074":
            if method == "GET":
                return {"id": 3074, "plan": {"id": "13902"}, "state": state["run_state"]}
            assert method == "PATCH"
            if (body["state"] == "Aborted" and state["fail_abort"]) or (
                body["state"] == "Completed" and state["fail_complete"]
            ):
                raise AzureDevOpsError("run state write unavailable")
            state["run_state"] = body["state"]
            return {"id": 3074, "state": body["state"]}
        if path == "/_apis/test/Runs/3074/results":
            if method == "GET":
                start = int(query["$skip"])
                return {"value": state["results"][start:start + int(query["$top"]) ]}
            if state["fail_result"]:
                raise AzureDevOpsError("result write unavailable")
            assert isinstance(body, list)
            if method == "PATCH":
                assert body[0]["id"] == 100000
                state["results"][0].update(body[0])
            else:
                assert method == "POST"
                state["results"].append({**body[0], "id": 100000})
            return {"value": state["results"]}
        if path.endswith("/attachments"):
            if state["fail_attachment"]:
                raise AzureDevOpsError("attachment upload unavailable")
            return {"id": 1}
        raise AssertionError((method, path, query, body))

    monkeypatch.setattr(client, "_request", request)
    return client, state


def test_resolves_point_updates_seeded_result_and_completes_new_run(api):
    client, state = api
    result = client.testresult_publish("Blocked", 13911, plan_id=13902)
    assert result == {
        "run_id": 3074, "result_id": 100000, "outcome": "Blocked", "attachments_added": 0,
        "test_point_id": 736, "run_state": "Completed",
    }
    assert len(state["results"]) == 1
    assert state["results"][0]["state"] == "Completed"
    assert not any(method == "POST" and path.endswith("/results") for method, path, _, _ in state["calls"])


def test_infers_plan_only_from_unique_existing_point(api):
    client, state = api
    assert client.testresult_publish("Passed", 13911)["run_state"] == "Completed"


@pytest.mark.parametrize("points,kwargs", [
    ([], {}),
    ([point(), point(737)], {}),
    ([point()], {"test_point_id": 999}),
    ([point(plan_id=999)], {}),
])
def test_missing_ambiguous_or_mismatched_point_creates_no_run(api, points, kwargs):
    client, state = api
    state["points"] = points
    with pytest.raises(AzureDevOpsError, match="Expected one existing test point"):
        client.testresult_publish("Blocked", 13911, plan_id=13902, **kwargs)
    assert all(path == "/_apis/test/points" for _, path, _, _ in state["calls"])


def test_explicit_point_disambiguates_and_plan_excludes_other_plans(api):
    client, state = api
    state["points"] = [point(), point(737), point(738, plan_id=999)]
    assert client.testresult_publish("Blocked", 13911, plan_id=13902, test_point_id=736)["test_point_id"] == 736


def test_ambiguity_reports_configuration_so_caller_can_select_intended_point(api):
    client, state = api
    state["points"] = [
        {**point(), "configuration": {"id": "1", "name": "Windows 10"}},
        {**point(737), "configuration": {"id": "2", "name": "Linux"}},
    ]
    with pytest.raises(AzureDevOpsError) as caught:
        client.resolve_test_point(13911, 13902)
    assert "Windows 10" in str(caught.value) and "Linux" in str(caught.value)
    assert "736" in str(caught.value) and "737" in str(caught.value)


def test_point_pagination_does_not_miss_later_ambiguity(api):
    client, state = api
    state["points"] = [point(1000 + i, plan_id=999) for i in range(99)] + [point(), point(737)]
    with pytest.raises(AzureDevOpsError, match="found 2"):
        client.testresult_publish("Blocked", 13911, plan_id=13902)
    assert [query["$skip"] for _, _, query, _ in state["calls"]] == ["0", "100"]


def test_failed_result_aborts_only_new_run_and_reports_recovery_identity(api):
    client, state = api
    state["fail_result"] = True
    with pytest.raises(AzureDevOpsError, match="run 3074, case 13911, point 736") as caught:
        client.testresult_publish("Blocked", 13911, plan_id=13902)
    assert "New run marked Aborted" in str(caught.value)
    assert state["run_state"] == "Aborted"
    assert len([call for call in state["calls"] if call[1] == "/_apis/test/runs"]) == 1


def test_abort_failure_preserves_original_error_and_run_id(api):
    client, state = api
    state.update(fail_result=True, fail_abort=True)
    with pytest.raises(AzureDevOpsError) as caught:
        client.testresult_publish("Blocked", 13911, plan_id=13902)
    message = str(caught.value)
    assert "run 3074" in message and "result write unavailable" in message
    assert "Could not abort new run" in message


@pytest.mark.parametrize("results", [[], [
    {"id": 100000, "testCase": {"id": "13911"}, "testPoint": {"id": "736"}},
    {"id": 100001, "testCase": {"id": "13911"}, "testPoint": {"id": "736"}},
]])
def test_missing_or_ambiguous_seeded_result_aborts_instead_of_adding_duplicate(api, monkeypatch, results):
    client, state = api
    monkeypatch.setattr(client, "list_test_results_raw", lambda run_id: results)
    with pytest.raises(AzureDevOpsError, match="uniquely identify"):
        client.testresult_publish("Blocked", 13911)
    assert state["run_state"] == "Aborted"
    assert not any(path.endswith("/results") and method in {"POST", "PATCH"}
                   for method, path, _, _ in state["calls"])


def test_explicit_open_run_adds_result_without_taking_over_lifecycle(api):
    client, state = api
    result = client.testresult_publish("Blocked", 13911, run_id=3074)
    assert result["run_state"] == "InProgress"
    assert not any(path == "/_apis/test/runs" or (path == "/_apis/test/runs/3074" and method == "PATCH")
                   for method, path, _, _ in state["calls"])


def test_explicit_run_retry_updates_existing_result_instead_of_duplicating(api):
    client, state = api
    client.testresult_publish("Blocked", 13911, run_id=3074)
    client.testresult_publish("Passed", 13911, run_id=3074)
    assert len(state["results"]) == 1
    assert state["results"][0]["outcome"] == "Passed"


def test_failed_write_does_not_abort_caller_run(api):
    client, state = api
    state["fail_result"] = True
    with pytest.raises(AzureDevOpsError, match="Caller-owned run lifecycle left unchanged"):
        client.testresult_publish("Blocked", 13911, run_id=3074)
    assert state["run_state"] == "InProgress"


@pytest.mark.parametrize("kwargs,state_name", [({"plan_id": 999}, "InProgress"), ({}, "Completed")])
def test_existing_run_rejects_plan_mismatch_or_terminal_state_before_writes(api, kwargs, state_name):
    client, state = api
    state["run_state"] = state_name
    with pytest.raises(AzureDevOpsError):
        client.testresult_publish("Blocked", 13911, run_id=3074, **kwargs)
    assert all(method == "GET" for method, _, _, _ in state["calls"])


def test_attachment_failure_returns_saved_result_and_still_completes_run(api, tmp_path, monkeypatch):
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    client, state = api
    state["fail_attachment"] = True
    screenshot = tmp_path / "screen.png"
    screenshot.write_bytes(b"image")
    result = client.testresult_publish("Passed", 13911, attachment_file_paths=[str(screenshot)])
    assert result["result_id"] == 100000 and result["run_state"] == "Completed"
    assert result["attachments_added"] == 0
    assert "attachment screen.png failed" in result["warnings"][0]


def test_completion_failure_returns_saved_result_with_warning(api):
    client, state = api
    state["fail_complete"] = True
    result = client.testresult_publish("Blocked", 13911)
    assert result["result_id"] == 100000 and result["run_state"] == "Unknown"
    assert "could not complete run 3074" in result["warnings"][0]


def test_result_pagination_finds_seeded_result_after_first_page(api):
    client, state = api
    state["results"] = [{"id": i, "testCase": {"id": "1"}, "testPoint": {"id": "2"}} for i in range(100)]
    state["results"].append({"id": 100000, "testCase": {"id": "13911"}, "testPoint": {"id": "736"}})
    results = client.list_test_results_raw(3074)
    assert len(results) == 101 and results[-1]["id"] == 100000
    assert [query["$skip"] for _, _, query, _ in state["calls"]] == ["0", "100"]
