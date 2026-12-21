from typing import TypedDict
import textwrap

from andromeda.tools import tool
from andromeda.utils import get_chat_model
from andromeda.core.middleware import ToolRuntime

from src.agents.model_config import base_agent_model_config
from src.prompt_injection import require_safe_content
from src.tools.test_artifacts import (
    format_agent_artifact_fix_retry_guidance,
    load_json_artifact,
    normalize_test_design_artifact,
    normalize_test_plan_artifact,
    pretty_json,
)


class Result(TypedDict):
    valid: bool
    reasoning: str


@tool
def validate_test_plan(file_path: str, runtime: ToolRuntime) -> Result:
    """Validates a JSON test plan artifact against the user's request and required schema."""
    resolved_path, payload = load_json_artifact(file_path)
    normalized = normalize_test_plan_artifact(payload)
    user_message = "\n\n".join([msg.content for msg in runtime.state.get("messages", [])])
    require_safe_content({"request": user_message, "artifact": normalized}, source="test_plan_review")
    chat_model = get_chat_model(base_agent_model_config())

    validation_prompt = textwrap.dedent(
        f"""
        You are a strict test plan validation agent.
        Your job is to verify whether the generated JSON test plan artifact correctly satisfies the user's request.
        USER REQUEST
        {user_message}
        TEST PLAN ARTIFACT PATH
        {resolved_path}
        TEST PLAN ARTIFACT JSON
        {pretty_json(normalized)}
        Compare the user request with the test plan artifact and determine:
            - whether all requested functionality is covered
            - whether any scenarios are missing
            - whether the plan fully satisfies the request
        Provide your reasoning and conclude with a final judgement of whether the test plan is valid or not.
        """
    )
    result = chat_model.with_structured_output(Result).invoke(validation_prompt)
    if not result["valid"]:
        raise ValueError(
            format_agent_artifact_fix_retry_guidance(
                f"Test plan validation failed. Reviewer reasoning: {result['reasoning']}"
            )
        )
    return result


@tool
def validate_test_design(file_path: str, runtime: ToolRuntime) -> Result:
    """Validates a JSON test design artifact against the user's request and required schema."""
    resolved_path, payload = load_json_artifact(file_path)
    normalized = normalize_test_design_artifact(payload)
    user_message = "\n\n".join([msg.content for msg in runtime.state.get("messages", [])])
    require_safe_content({"request": user_message, "artifact": normalized}, source="test_design_review")
    chat_model = get_chat_model(base_agent_model_config())
    validation_prompt = textwrap.dedent(
        f"""
        You are a strict test design validation agent.
        Your job is to verify whether the generated JSON test design artifact correctly satisfies the user's request.
        USER REQUEST
        {user_message}
        TEST DESIGN ARTIFACT PATH
        {resolved_path}
        TEST DESIGN ARTIFACT JSON
        {pretty_json(normalized)}
        Compare the user request with the test design artifact and determine:
            - if all functional requirements from the user request are covered
            - whether important scenarios are missing
            - whether the test cases properly validate the requested behavior
        Provide your reasoning and conclude with a final judgement of whether the test design is valid or not.
        """
    )
    result = chat_model.with_structured_output(Result).invoke(validation_prompt)
    if not result["valid"]:
        raise ValueError(
            format_agent_artifact_fix_retry_guidance(
                f"Test design validation failed. Reviewer reasoning: {result['reasoning']}"
            )
        )
    return result
