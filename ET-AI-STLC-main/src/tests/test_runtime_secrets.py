from unittest.mock import Mock
import pytest
from src import runtime_secrets as secrets


@pytest.mark.parametrize(
    "payload", ["[]", '{"PATH":"/evil"}', '{"ADO_PAT":42}', "bad-json"]
)
def test_secret_bundle_rejects_noncredential_configuration(payload):
    with pytest.raises(secrets.RuntimeSecretError):
        secrets._parse_secret_bundle(payload)


def test_secret_bundle_allows_github_credentials():
    assert secrets._parse_secret_bundle(
        '{"GITHUB_APP_ID":"7","GITHUB_PRIVATE_KEY":"key","GITHUB_TOKEN":"token"}'
    ) == {
        "GITHUB_APP_ID": "7",
        "GITHUB_PRIVATE_KEY": "key",
        "GITHUB_TOKEN": "token",
    }


def test_secrets_preserve_explicit_environment_and_load_once(monkeypatch):
    monkeypatch.setenv("ADO_PAT", "explicit")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    secrets._install_secret_bundle('{"ADO_PAT":"bundle","OPENAI_API_KEY":"model-key"}')
    import os

    assert os.environ["ADO_PAT"] == "explicit"
    assert os.environ["OPENAI_API_KEY"] == "model-key"
    monkeypatch.setattr(secrets, "_loaded_references", set())
    loader = Mock()
    monkeypatch.setattr(secrets, "_load_aws_secret", loader)
    monkeypatch.setenv("STLC_RUNTIME_AWS_SECRET_ID", "test/stlc")
    secrets.ensure_runtime_secrets("aws")
    secrets.ensure_runtime_secrets("aws")
    loader.assert_called_once_with("test/stlc")


def test_partial_key_vault_configuration_fails(monkeypatch):
    monkeypatch.setenv(
        "STLC_RUNTIME_AZURE_KEY_VAULT_URL", "https://test.vault.azure.net"
    )
    monkeypatch.delenv("STLC_RUNTIME_AZURE_SECRET_NAME", raising=False)
    with pytest.raises(secrets.RuntimeSecretError, match="both"):
        secrets.ensure_runtime_secrets("azure")


def test_entra_secrets_are_loaded_before_client_construction(monkeypatch, tmp_path):
    from src.tools import azure_devops_auth as auth
    from src.runtime import run_agent_job
    from types import SimpleNamespace

    monkeypatch.setenv("ADO_AUTH_MODE", "entra")
    monkeypatch.setenv("ADO_ENTRA_CREDENTIAL", "environment")
    monkeypatch.delenv("AZURE_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("AZURE_CLIENT_CERTIFICATE_PASSWORD", raising=False)
    monkeypatch.setenv("STLC_RUNTIME_AWS_SECRET_ID", "test/entra")
    monkeypatch.setattr(secrets, "_loaded_references", set())
    monkeypatch.setattr(
        secrets,
        "_load_aws_secret",
        lambda _: secrets._install_secret_bundle(
            '{"AZURE_CLIENT_SECRET":"runtime-secret",'
            '"AZURE_CLIENT_CERTIFICATE_PASSWORD":"certificate-password"}'
        ),
    )

    def credential():
        import os

        assert os.environ["AZURE_CLIENT_SECRET"] == "runtime-secret"
        assert os.environ["AZURE_CLIENT_CERTIFICATE_PASSWORD"] == "certificate-password"
        return Mock()

    monkeypatch.setattr(auth.identity, "EnvironmentCredential", credential)
    invocation = Mock(
        side_effect=lambda *args, **kwargs: auth.authentication_from_env()
    )
    monkeypatch.setattr("src.webhooks.agent_runner.run_agent_prompt", invocation)
    run_agent_job(
        {"prompt": "test auth bootstrap"},
        SimpleNamespace(
            provider="aws", workspace_path=tmp_path, run_id="auth-bootstrap"
        ),
    )
    invocation.assert_called_once()


def test_secret_bundle_allows_jira_credentials():
    assert secrets._parse_secret_bundle(
        '{"JIRA_API_TOKEN":"token","JIRA_USER_EMAIL":"user@test.com","JIRA_SITE_URL":"https://test.atlassian.net"}'
    ) == {
        "JIRA_API_TOKEN": "token",
        "JIRA_USER_EMAIL": "user@test.com",
        "JIRA_SITE_URL": "https://test.atlassian.net",
    }
