"""Credential selection and actual REST/Git transport boundaries, without cloud access."""

import base64
import io
import os
import subprocess
import traceback
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.integrations.providers import azure_devops as provider
from src.integrations.registry import build_integration_bundle
from src.tools.azure_devops import AzureDevOpsClient
from src.tools import azure_devops_auth as auth
from src.webhooks import agent_runner


@pytest.fixture(autouse=True)
def clean_auth_environment(monkeypatch):
    for name in (
        "ADO_AUTH_MODE",
        "ADO_ENTRA_CREDENTIAL",
        "ADO_PAT",
        "ADO_READ_PAT",
        "AZURE_TENANT_ID",
        "AZURE_CLIENT_ID",
    ):
        monkeypatch.delenv(name, raising=False)


def rotating_credential():
    credential = Mock()
    credential.get_token.side_effect = [
        SimpleNamespace(token=f"token-{index}") for index in range(20)
    ]
    return credential


def source_adapter(client):
    return provider.AzureDevOpsSourceControlAdapter(
        client, connection_id="azure-source", client_factory=lambda _: client
    )


def test_default_prefers_entra_even_when_pat_exists(monkeypatch):
    credential = rotating_credential()
    factory = Mock(return_value=credential)
    monkeypatch.setattr(auth.identity, "DefaultAzureCredential", factory)
    monkeypatch.setenv("ADO_PAT", "unused-pat")
    authentication = auth.authentication_from_env()
    assert isinstance(authentication, auth.EntraAuthentication)
    factory.assert_called_once_with()
    credential.get_token.assert_not_called()  # no login/network at composition time
    assert authentication.authorization_header() == "Bearer token-0"
    credential.get_token.assert_called_once_with(auth.ADO_RESOURCE_SCOPE)


@pytest.mark.parametrize(
    "kind,constructor,environment,kwargs",
    [
        ("environment", "EnvironmentCredential", {}, {}),
        ("workload_identity", "WorkloadIdentityCredential", {}, {}),
        ("managed_identity", "ManagedIdentityCredential", {}, {}),
        (
            "managed_identity",
            "ManagedIdentityCredential",
            {"AZURE_CLIENT_ID": "mi-id"},
            {"client_id": "mi-id"},
        ),
        ("azure_cli", "AzureCliCredential", {}, {}),
        (
            "azure_cli",
            "AzureCliCredential",
            {"AZURE_TENANT_ID": "tenant-id"},
            {"tenant_id": "tenant-id"},
        ),
    ],
)
def test_explicit_entra_credentials(
    monkeypatch, kind, constructor, environment, kwargs
):
    monkeypatch.setenv("ADO_ENTRA_CREDENTIAL", kind)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    factory = Mock(return_value=rotating_credential())
    monkeypatch.setattr(auth.identity, constructor, factory)
    authentication = auth.authentication_from_env()
    factory.assert_called_once_with(**kwargs)
    assert authentication.authorization_header() == "Bearer token-0"


def test_pat_opt_in_uses_renamed_key_and_hides_secret(monkeypatch):
    monkeypatch.setenv("ADO_AUTH_MODE", "pat")
    monkeypatch.setenv("ADO_PAT", "write-capable-pat")
    credential = auth.authentication_from_env()
    expected = "Basic " + base64.b64encode(b":write-capable-pat").decode()
    assert credential.authorization_header() == expected
    client = AzureDevOpsClient(
        "https://dev.azure.com/org", "Project", authentication=credential
    )
    assert client.authorization_header() == expected
    assert "write-capable-pat" not in repr(credential)
    assert "write-capable-pat" not in repr(client)
    assert "write-capable-pat" not in repr(
        AzureDevOpsClient(
            "https://dev.azure.com/org", "Project", pat="write-capable-pat"
        )
    )


@pytest.mark.parametrize("pat", [None, "", "  "])
def test_pat_mode_rejects_missing_pat_and_old_key(monkeypatch, pat):
    monkeypatch.setenv("ADO_AUTH_MODE", "pat")
    monkeypatch.setenv("ADO_READ_PAT", "old-key-is-not-used")
    if pat is not None:
        monkeypatch.setenv("ADO_PAT", pat)
    with pytest.raises(auth.AdoAuthError, match="requires a nonempty ADO_PAT"):
        auth.authentication_from_env()


@pytest.mark.parametrize(
    "name,value", [("ADO_AUTH_MODE", "auto"), ("ADO_ENTRA_CREDENTIAL", "unknown")]
)
def test_invalid_selection_fails(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(auth.AdoAuthError, match=name):
        auth.authentication_from_env()


def test_entra_failure_never_falls_back_or_exposes_sdk_secret(monkeypatch):
    monkeypatch.setenv("ADO_PAT", "available-but-unselected")
    credential = Mock()
    credential.get_token.side_effect = RuntimeError("sensitive-endpoint-details")
    monkeypatch.setattr(
        auth.identity, "DefaultAzureCredential", Mock(return_value=credential)
    )
    with pytest.raises(auth.AdoAuthError, match="will not fall back") as exc:
        auth.authentication_from_env().authorization_header()
    rendered = "".join(traceback.format_exception(exc.value))
    assert "sensitive-endpoint-details" not in rendered
    assert "available-but-unselected" not in rendered


def test_entra_headers_refresh_for_every_rest_transport(monkeypatch):
    credential = rotating_credential()
    client = AzureDevOpsClient(
        "https://dev.azure.com/org",
        "Project With Spaces",
        authentication=auth.EntraAuthentication(credential),
    )
    requests = []

    def urlopen(req, timeout):
        requests.append(req)
        response = io.BytesIO(b"{}")
        response.headers = {}
        response.geturl = lambda: req.full_url
        return response

    monkeypatch.setattr("src.tools.azure_devops.open_authenticated_request", urlopen)
    from types import SimpleNamespace
    monkeypatch.setattr("src.tools.downloads.request.build_opener", lambda *_: SimpleNamespace(open=urlopen))
    client._request("GET", "/_apis/wit/workitems/42")
    client._request("PATCH", "/_apis/wit/workitems/42", body=[])
    client._request_bytes("POST", "/_apis/wit/attachments", raw_body=b"evidence")
    client._request_vssps("GET", "/_apis/identities")
    client.download_attachment_bytes(
        "https://dev.azure.com/org/_apis/wit/attachments/1"
    )
    client.download_url_bytes("https://dev.azure.com/org/_apis/wit/attachments/2")
    assert [r.get_header("Authorization") for r in requests] == [
        f"Bearer token-{i}" for i in range(6)
    ]
    assert "Project%20With%20Spaces" in requests[0].full_url
    assert all(
        call.args == (auth.ADO_RESOURCE_SCOPE,)
        for call in credential.get_token.call_args_list
    )


def test_shared_entra_credential_across_capabilities_and_projects(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("ADO_ORG_URL", "https://dev.azure.com/org")
    monkeypatch.setenv("ADO_PROJECT", "Project")
    monkeypatch.setenv("STLC_SOURCE_CONTROL_PROVIDER", "azure_devops")
    monkeypatch.setenv("STLC_WORK_TRACKING_PROVIDER", "azure_devops")
    monkeypatch.setenv("STLC_TEST_MANAGEMENT_PROVIDER", "azure_devops")
    authentication = auth.EntraAuthentication(rotating_credential())
    factory = Mock(return_value=authentication)
    monkeypatch.setattr(provider, "authentication_from_env", factory)
    bundle = build_integration_bundle(tmp_path)
    other = bundle.source_control._client_for_project("OtherProject")
    factory.assert_called_once_with()
    assert bundle.work_tracking.client.authentication is authentication
    assert bundle.test_management.client.authentication is authentication
    assert other.authentication is authentication
    assert other.project == "OtherProject"
    assert bundle.work_tracking.client.authorization_header() == "Bearer token-0"
    assert other.authorization_header() == "Bearer token-1"


@pytest.mark.parametrize("mode", ["pat", "entra"])
def test_git_receives_current_auth_only_in_environment(monkeypatch, tmp_path, mode):
    authentication = (
        auth.PatAuthentication("git-pat")
        if mode == "pat"
        else auth.EntraAuthentication(rotating_credential())
    )
    adapter = source_adapter(
        AzureDevOpsClient(
            "https://dev.azure.com/org", "Project", authentication=authentication
        )
    )
    run = Mock()
    monkeypatch.setattr(agent_runner.subprocess, "run", run)
    for command in ("fetch", "push"):
        agent_runner._git(
            [command, "origin"], cwd=tmp_path, env=adapter.git_auth_environment
        )
    for index, call in enumerate(run.call_args_list):
        env = call.kwargs["env"]
        expected = (
            auth.PatAuthentication("git-pat").authorization_header()
            if mode == "pat"
            else f"Bearer token-{index}"
        )
        assert env["GIT_CONFIG_VALUE_0"] == f"Authorization: {expected}"
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert expected not in str(call.args)


def test_checkout_reacquires_token_after_clone(monkeypatch, tmp_path):
    credential = rotating_credential()
    adapter = source_adapter(
        AzureDevOpsClient(
            "https://dev.azure.com/org",
            "Project",
            authentication=auth.EntraAuthentication(credential),
        )
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if "clone" in command:
            (tmp_path / "repo").mkdir()
        if "get-url" in command:
            return SimpleNamespace(returncode=0, stdout="https://dev.azure.com/org/Project/_git/repo\n")
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(agent_runner.subprocess, "run", run)
    agent_runner._ensure_repo_checked_out(
        agent_runner._RepoCheckout(
            "https://dev.azure.com/org/Project/_git/repo", tmp_path / "repo", "main"
        ),
        auth_env=adapter.git_auth_environment,
    )
    network = [kwargs["env"] for cmd, kwargs in calls if "clone" in cmd or "fetch" in cmd]
    assert [env["GIT_CONFIG_VALUE_0"] for env in network] == [
        "Authorization: Bearer token-0",
        "Authorization: Bearer token-1",
    ]


def test_git_environment_is_not_persisted(tmp_path):
    client = AzureDevOpsClient(
        "https://dev.azure.com/org", "Project", pat="ephemeral-pat"
    )
    env = {**os.environ, **source_adapter(client).git_auth_environment()}
    subprocess.run(
        ["git", "init", "--quiet", str(tmp_path)], check=True, capture_output=True
    )
    result = subprocess.run(
        ["git", "config", "--get-urlmatch", "http.extraHeader", "https://dev.azure.com/org/Project/_git/repo"],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.strip() == f"Authorization: {client.authorization_header()}"
    for unapproved_url in (
        "https://dev.azure.com/another-org/Project/_git/repo",
        "https://unapproved.example.test/org/Project/_git/repo",
    ):
        unrelated = subprocess.run(
            ["git", "config", "--get-urlmatch", "http.extraHeader", unapproved_url],
            cwd=tmp_path, env=env, capture_output=True, text=True,
        )
        assert unrelated.returncode == 1
        assert not unrelated.stdout
    assert "extraheader" not in (tmp_path / ".git/config").read_text().lower()
