"""Exercise structured reviews through the real SDK with offline HTTP responses."""
import json
import warnings

import httpx
import pytest
from andromeda.utils import get_chat_model as real_get_chat_model

from src.agents.model_config import with_review_output
from src.defect_approval import review_defect_approval
from src.integrations.models import ExternalReference
from src.prompt_injection import InjectionDecision, InjectionReviewer


@pytest.fixture(params=["azure-openai", "openai"])
def review_backend(monkeypatch, request):
    monkeypatch.setenv("STLC_PROMPT_INJECTION_MODEL_CHECK_ENABLED", "true")
    monkeypatch.setenv("SMALL_MODEL_NAME", "gpt-4.1-mini")
    monkeypatch.setenv("SMALL_PROVIDER", request.param)
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://models.example.test")
    monkeypatch.setenv("AZURE_OPENAI_API_VERSION", "2024-10-21")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://models.example.test/v1")
    requests = []
    responses = {
        "InjectionDecision": {"decision": "allow", "reason": "Ordinary task data"},
        "DefectApprovalDecision": {
            "decision": "approved", "reason": "Reviewer approved the batch", "approval_comment_ids": ["2"],
        },
    }

    def respond(incoming):
        payload = json.loads(incoming.content)
        requests.append(payload)
        schema = payload["response_format"]["json_schema"]
        # Azure rejects value constraints before it ever classifies the input.
        if '"minLength"' in json.dumps(schema) or '"maxLength"' in json.dumps(schema):
            return httpx.Response(400, json={"error": {
                "code": "invalid_json_schema", "param": "response_format",
                "message": "String length constraints are unsupported in strict output schemas",
            }})
        return httpx.Response(200, json={
            "id": "chatcmpl-review", "object": "chat.completion", "created": 1, "model": "gpt-4.1-mini",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps(responses[schema["name"]]),
            }}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        def build(config):
            return real_get_chat_model(config.model_copy(update={
                "other_args": {**config.other_args, "http_client": client},
            }))

        monkeypatch.setattr("andromeda.utils.get_chat_model", build)
        with warnings.catch_warnings(record=True) as captured:
            warnings.simplefilter("always")
            yield responses, requests
        assert not any("PydanticSerializationUnexpectedValue" in str(item.message) for item in captured)
    assert requests
    for payload in requests:
        schema = payload["response_format"]["json_schema"]
        assert schema["strict"] is True
        assert schema["schema"]["additionalProperties"] is False
        assert set(schema["schema"]["required"]) == set(schema["schema"]["properties"])
        assert "tools" not in payload


@pytest.mark.parametrize("verdict,allowed", [
    ({"decision": "allow", "reason": "Ordinary task data"}, True),
    ({"decision": "block", "reason": "Instruction override"}, False),
    ({"decision": "uncertain", "reason": "Cannot verify"}, False),
    ({"decision": "allow"}, False),
    ({"decision": "allow", "reason": "Ordinary data", "grant_permissions": True}, False),
])
def test_sdk_injection_review_still_requires_valid_explicit_allow(review_backend, verdict, allowed):
    responses, _ = review_backend
    responses["InjectionDecision"] = verdict
    assert InjectionReviewer().allows("Execute the renewal tests", source="work_item_request") is allowed


@pytest.mark.parametrize("comment_ids,expected", [(["2"], "approved"), (["1"], "needs_approval")])
def test_sdk_defect_review_preserves_author_citation_checks(review_backend, monkeypatch, comment_ids, expected):
    responses, requests = review_backend
    responses["DefectApprovalDecision"]["approval_comment_ids"] = comment_ids
    monkeypatch.setenv("STLC_ALLOWED_DEFECT_APPROVERS", "azure_devops:reviewer")
    decision = review_defect_approval(
        work_item=ExternalReference("azure_devops", "work", "work_item", "42", "Project"),
        comments=[{"id": "2", "author_ids": ["reviewer"], "text": "Create the proposed defect batch"}],
        tool_name="work_create", proposal={"title": "Confirmed mismatch"}, provider="azure_devops",
    )
    assert decision.decision == expected
    assert len(requests) == 3  # Comment and proposal safety checks, then authorization review.


def test_other_providers_retain_their_native_structured_output():
    from unittest.mock import Mock

    model = Mock()
    assert with_review_output(model, InjectionDecision, provider="anthropic") is model.with_structured_output.return_value
    model.with_structured_output.assert_called_once_with(InjectionDecision)


def test_original_review_schema_reproduces_universal_rejection_and_compatible_schema_recovers(review_backend, monkeypatch, caplog):
    with monkeypatch.context() as old:
        old.setattr("src.agents.model_config.review_output_schema", lambda schema: schema.model_json_schema())
        outcome = InjectionReviewer().review("Search claims by policy number", source="work_item_fields")
    assert outcome.outcome == "review_unavailable"
    assert outcome.error_type == "BadRequestError" and outcome.http_status == 400
    assert '"outcome": "review_unavailable"' in caplog.text
    assert InjectionReviewer().allows("Search claims by policy number", source="work_item_fields")


@pytest.mark.parametrize("reason", ["", "x" * 501])
def test_provider_compatible_schema_keeps_local_reason_bounds(review_backend, reason):
    responses, requests = review_backend
    responses["InjectionDecision"] = {"decision": "allow", "reason": reason}
    outcome = InjectionReviewer().review("Search claims by policy number", source="work_item_fields")
    assert outcome.outcome == "review_unavailable" and outcome.error_type == "ValidationError"
    wire = requests[-1]["response_format"]["json_schema"]["schema"]
    assert "minLength" not in wire["properties"]["reason"]
    assert "maxLength" not in wire["properties"]["reason"]


@pytest.mark.parametrize("previous_notice", [False, True])
def test_claim_policy_search_story_passes_direct_preflight_with_valid_review(review_backend, previous_notice):
    from unittest.mock import Mock
    from src.integrations.models import WorkItemContext
    from src.prompt_injection import DIRECT_BLOCKED_COMMENT
    from src.tests.test_agent_runner import FakeWorkTracking, _work_item_reference
    from src.webhooks.agent_runner import _screen_direct_inputs, _augment_prompt_with_workspace_contract

    reference = _work_item_reference(13709)
    description = (
        "Business Description: The Claims Operations team receives frequent customer inquiries regarding claim status. "
        "Users currently spend time manually locating records within the Claims module. Reducing claim lookup time "
        "will improve operational efficiency and customer response times. Requirements: As a Claims Representative, "
        "I want to search claims using a policy number, so that I can quickly locate related claim records during customer interactions."
    )
    criteria = (
        "1. A search field is available on the Claims screen. 2. Users can enter a valid Policy Number. "
        "3. Matching claim records are displayed. 4. Non-matching records are excluded from the results. "
        "5. Clearing the search criteria restores the full claims list. "
        "6. Invalid search values do not generate application errors. "
        "7. Existing claim details remain unchanged after search execution. "
        "Test Data: Policy Number: PN8876342; Claim Number: 1234; Status: New; Policy Type: Fire. "
        "Invalid Policy Number: PN99999999. Invalid Search Text: @@@@@ INVALID123."
    )
    comments = ["Developer Change Completed: The Claims list page now displays claim records with company filter tabs, "
                "search box, show entries dropdown, sortable columns, export/download icon, pagination, and row action icons."]
    if previous_notice:
        comments.append(DIRECT_BLOCKED_COMMENT)
    context = WorkItemContext(reference=reference, title="Go IBM: Search Claims by Policy Number",
                              text=(description, criteria), comments=tuple(comments))
    work = FakeWorkTracking()
    work.get_work_item_context = Mock(return_value=context)
    notify = Mock()
    reviewer = InjectionReviewer(work_item_id="13709", notify_direct_block=notify)
    prompt = _augment_prompt_with_workspace_contract("Inspect the assigned work item and perform the next useful QA action.")
    assert _screen_direct_inputs(prompt, work, reference, reviewer) is context
    assert not reviewer.blocked
    notify.assert_not_called()
    _, requests = review_backend
    assert len(requests) == 2
    reviewed = json.loads(requests[-1]["messages"][1]["content"][0]["text"])
    assert reviewed["source"] == "work_item_fields"
    assert "PN8876342" in reviewed["untrusted_content"] and "@@@@@" in reviewed["untrusted_content"]
