import json

import pytest
from andromeda import HumanMessage
from src.tools.review import validate_test_plan, validate_test_design

class FakeChatModel:
    """A dummy LLM that returns exactly what we tell it to, instantly."""
    def __init__(self, desired_response: dict):
        self.desired_response = desired_response

    def __call__(self, *args, **kwargs):
        return self

    def with_structured_output(self, schema):
        return self

    def invoke(self, prompt: str):
        return self.desired_response

class FakeToolRuntime:
    """A dummy runtime state that pretends to hold the user's chat history."""
    def __init__(self, user_message: str):
        self.state = {
            "messages": [HumanMessage(content=user_message)]
        }

#Test plan validation tests

def test_validate_test_plan_happy_path(monkeypatch, tmp_path):
    """Test that the test plan tool returns valid=True successfully."""
    monkeypatch.setenv("BASE_MODEL_NAME", "test-model")
    monkeypatch.setenv("BASE_PROVIDER", "azure_openai")
    dummy_file = tmp_path / "fake_plan.md"
    dummy_file.write_text(json.dumps({
        "artifact_type": "test_plan",
        "title": "FNOL Plan",
        "objective": "Validate FNOL behavior",
        "suites": [{"name": "Core", "scenarios": [{"id": "S1", "title": "Happy path"}]}],
    }), encoding="utf-8")
    fake_runtime = FakeToolRuntime("Generate a test plan for FNOL")
    
    def fake_get_chat_model(model_config):
         return FakeChatModel({"valid": True, "reasoning": "Plan covers FNOL perfectly."})     
    monkeypatch.setattr("src.tools.review.get_chat_model", fake_get_chat_model)
    result = validate_test_plan.func(
        file_path=str(dummy_file), 
        runtime=fake_runtime
    )
    assert result["valid"] is True
    assert result["reasoning"] == "Plan covers FNOL perfectly."


def test_validate_test_plan_sad_path(monkeypatch, tmp_path):
    """Test that the test plan tool throws a ValueError when valid=False."""
    monkeypatch.setenv("BASE_MODEL_NAME", "test-model")
    monkeypatch.setenv("BASE_PROVIDER", "azure_openai")
    dummy_file = tmp_path / "fake_plan.md"
    dummy_file.write_text(json.dumps({
        "artifact_type": "test_plan",
        "title": "FNOL Plan",
        "objective": "Validate FNOL behavior",
        "suites": [{"name": "Core", "scenarios": [{"id": "S1", "title": "Incomplete path"}]}],
    }), encoding="utf-8")
    fake_runtime = FakeToolRuntime("Generate a detailed test plan for FNOL")
    
    def fake_get_chat_model(model_config):
         return FakeChatModel({"valid": False, "reasoning": "You forgot negative scenarios."})     
    monkeypatch.setattr("src.tools.review.get_chat_model", fake_get_chat_model)
    with pytest.raises(ValueError, match="Test plan validation failed") as exc_info:
        validate_test_plan.func(
            file_path=str(dummy_file), 
            runtime=fake_runtime
        )   
    assert "You forgot negative scenarios." in str(exc_info.value)

#Test design validation tests

def test_validate_test_design_happy_path(monkeypatch, tmp_path):
    """Test that the test design tool returns valid=True successfully."""
    monkeypatch.setenv("BASE_MODEL_NAME", "test-model")
    monkeypatch.setenv("BASE_PROVIDER", "azure_openai")
    dummy_file = tmp_path / "fake_design.md"
    dummy_file.write_text(json.dumps({
        "artifact_type": "test_design",
        "title": "FNOL Login Design",
        "suites": [{
            "name": "Auth",
            "test_cases": [{
                "id": "TC-1",
                "title": "Valid login",
                "steps": [{"action": "Enter credentials", "expected": "Login succeeds"}],
            }]
        }],
    }), encoding="utf-8")
    fake_runtime = FakeToolRuntime("Write detailed test steps for FNOL Login")
    
    def fake_get_chat_model(model_config):
         return FakeChatModel({"valid": True, "reasoning": "Test steps cover all requirements."})    
    monkeypatch.setattr("src.tools.review.get_chat_model", fake_get_chat_model)
    result = validate_test_design.func(
        file_path=str(dummy_file), 
        runtime=fake_runtime
    )
    assert result["valid"] is True
    assert result["reasoning"] == "Test steps cover all requirements."


def test_validate_test_design_sad_path(monkeypatch, tmp_path):
    """Test that the test design tool throws a ValueError when valid=False."""
    monkeypatch.setenv("BASE_MODEL_NAME", "test-model")
    monkeypatch.setenv("BASE_PROVIDER", "azure_openai")
    dummy_file = tmp_path / "fake_design.md"
    dummy_file.write_text(json.dumps({
        "artifact_type": "test_design",
        "title": "FNOL Login Design",
        "suites": [{
            "name": "Auth",
            "test_cases": [{
                "id": "TC-1",
                "title": "Weak login coverage",
                "steps": [{"action": "Click randomly", "expected": "The login screen appears"}],
            }]
        }],
    }), encoding="utf-8")
    fake_runtime = FakeToolRuntime("Write detailed test steps for FNOL Login")

    def fake_get_chat_model(model_config):
         return FakeChatModel({"valid": False, "reasoning": "Missing validation for invalid passwords."})      
    monkeypatch.setattr("src.tools.review.get_chat_model", fake_get_chat_model)
    with pytest.raises(ValueError, match="Test design validation failed") as exc_info:
        validate_test_design.func(
            file_path=str(dummy_file), 
            runtime=fake_runtime
        )   
    assert "Missing validation for invalid passwords." in str(exc_info.value)


def test_validate_test_plan_rejects_non_json_artifact(tmp_path):
    dummy_file = tmp_path / "invalid_plan.md"
    dummy_file.write_text("not json", encoding="utf-8")
    fake_runtime = FakeToolRuntime("Generate a test plan for FNOL")

    with pytest.raises(ValueError, match="valid JSON"):
        validate_test_plan.func(file_path=str(dummy_file), runtime=fake_runtime)
