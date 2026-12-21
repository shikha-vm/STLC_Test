"""Exercise the broker trust boundary, expiry and real REST/Git credential wiring."""

from concurrent.futures import ThreadPoolExecutor
import io
import json
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import Mock
from urllib import error

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from src import api, observability
from src.agents.streaming import run_with_responsive_loop
from src.integrations.providers.azure_devops import AzureDevOpsSourceControlAdapter
from src.tools import ado_token_broker as worker
from src.tools import azure_devops_auth as auth
from src.tools.azure_devops import AzureDevOpsClient
from src.tools.git_process import run_git
from src.webhooks import ado_token_broker as server

TENANT = "11111111-1111-4111-8111-111111111111"
PRINCIPAL = "22222222-2222-4222-8222-222222222222"
MI = "33333333-3333-4333-8333-333333333333"
AUDIENCE = "44444444-4444-4444-8444-444444444444"
URL = "https://aca.example.test" + worker.TOKEN_PATH


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setenv("STLC_RUNTIME_PROVIDER", "azure")
    monkeypatch.setenv("ADO_AUTH_MODE", "entra")
    monkeypatch.delenv("ADO_TOKEN_BROKER_ENABLED", raising=False)
    monkeypatch.setattr(observability, "_dynamic_secrets", {})


def settings(monkeypatch):
    for key, value in {
        "ADO_TOKEN_BROKER_ENABLED": "true", "ADO_TOKEN_BROKER_TENANT_ID": TENANT,
        "ADO_TOKEN_BROKER_AUDIENCE": AUDIENCE,
        "ADO_TOKEN_BROKER_ALLOWED_PRINCIPAL_IDS": PRINCIPAL,
        "ADO_TOKEN_BROKER_MANAGED_IDENTITY_CLIENT_ID": MI,
    }.items():
        monkeypatch.setenv(key, value)


def response(token, expires_on):
    return io.BytesIO(json.dumps({"access_token": token, "expires_on": expires_on}).encode())


def credential(monkeypatch, tokens=None):
    caller = Mock()
    caller.get_token.return_value = SimpleNamespace(token="opaque-broker-caller-credential", expires_on=int(time.time()) + 3600)
    factory = Mock(return_value=caller)
    monkeypatch.setattr(worker, "ManagedIdentityCredential", factory)
    opener = Mock()
    opener.open.side_effect = tokens or [response("opaque-ado-credential-one", int(time.time()) + 3600)]
    monkeypatch.setattr(worker.request, "build_opener", Mock(return_value=opener))
    return worker.BrokerAuthentication(URL, AUDIENCE), factory, opener


def test_worker_cache_is_thread_safe_and_uses_current_foundry_identity(monkeypatch):
    monkeypatch.setenv("AZURE_CLIENT_ID", "unrelated-global-client-id")
    value, factory, opener = credential(monkeypatch)
    with ThreadPoolExecutor(max_workers=8) as pool:
        headers = list(pool.map(lambda _: value.authorization_header(), range(16)))
    assert set(headers) == {"Bearer opaque-ado-credential-one"}
    assert opener.open.call_count == 1
    factory.assert_called_once_with()
    value._caller.get_token.assert_called_once_with(AUDIENCE + "/.default")
    assert "opaque" not in repr(value)
    assert observability.contains_runtime_secret(b"opaque-ado-credential-one")
    assert "opaque-ado-credential-one" not in observability.redact("opaque-ado-credential-one")


def test_worker_renewal_before_expiry_and_single_refresh_for_concurrent_rejection(monkeypatch):
    now = int(time.time())
    value, _, opener = credential(monkeypatch, [
        response("opaque-ado-credential-one", now + 3600),
        response("opaque-ado-credential-two", now + 3600),
        response("opaque-ado-credential-three", now + 3600),
    ])
    old = value.authorization_header()
    with ThreadPoolExecutor(max_workers=8) as pool:
        renewed = list(pool.map(lambda _: value.refresh_authorization_header(old), range(12)))
    assert set(renewed) == {"Bearer opaque-ado-credential-two"}
    assert opener.open.call_count == 2
    value._expires_on = now + 60
    assert value.authorization_header() == "Bearer opaque-ado-credential-three"
    assert opener.open.call_count == 3


@pytest.mark.parametrize("runtime", ["local", "aws", "agentcore"])
def test_broker_mode_is_foundry_only(monkeypatch, runtime):
    monkeypatch.setenv("STLC_RUNTIME_PROVIDER", runtime)
    monkeypatch.setenv("ADO_ENTRA_CREDENTIAL", "broker")
    monkeypatch.setenv("ADO_TOKEN_BROKER_URL", URL)
    monkeypatch.setenv("ADO_TOKEN_BROKER_AUDIENCE", AUDIENCE)
    with pytest.raises(auth.AdoAuthError, match="azure/foundry"):
        auth.authentication_from_env()


@pytest.mark.parametrize("url", ["http://aca.example.test" + worker.TOKEN_PATH,
                                 URL + "?token=private", URL + "/other", "https://user:password@aca.example.test" + worker.TOKEN_PATH])
def test_worker_rejects_unsafe_broker_urls(url):
    with pytest.raises((ValueError, auth.AdoAuthError)):
        worker.BrokerAuthentication(url, AUDIENCE)


def test_worker_never_follows_a_redirect():
    assert worker._NoRedirect().redirect_request(None, None, 302, None, None, "https://elsewhere.test") is None


def test_broker_refuses_an_ado_audience_for_its_own_authentication():
    with pytest.raises(auth.AdoAuthError, match="separate"):
        worker.broker_audience(auth.ADO_RESOURCE_SCOPE.split("/")[0])


@pytest.mark.parametrize("payload", [b"not-json", b"x" * 65537,
    json.dumps({"access_token": "opaque-expired-token", "expires_on": 1}).encode(),
    json.dumps({"access_token": "bad\r\nheader", "expires_on": 9999999999}).encode(),
    json.dumps({"access_token": "opaque-invalid-expiry", "expires_on": True}).encode()],
    ids=["invalid-json", "oversized", "expired", "header-injection", "invalid-expiry"])
def test_worker_fails_closed_for_bad_broker_responses(monkeypatch, payload):
    value, _, _ = credential(monkeypatch, [io.BytesIO(payload)])
    with pytest.raises(auth.AdoAuthError, match="Could not acquire") as exc:
        value.authorization_header()
    assert "opaque" not in str(exc.value)
    assert value._token == ""


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def signed_token(key, **changes):
    now = int(time.time())
    values = {"exp": now + 3600, "iat": now, "nbf": now - 1,
              "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
              "tid": TENANT, "oid": PRINCIPAL, "aud": AUDIENCE}
    values.update(changes)
    return jwt.encode(values, key, algorithm="RS256", headers={"kid": "test-key"})


@pytest.mark.parametrize("changes", [{}, {"iss": f"https://sts.windows.net/{TENANT}/"},
    {"aud": "wrong-api"}, {"tid": MI}, {"oid": MI}, {"exp": 1},
    {"iss": "https://attacker.example.test/"}, {"nbf": 9999999999}])
def test_server_verifies_signature_audience_tenant_issuer_expiry_and_worker(monkeypatch, signing_key, changes):
    settings(monkeypatch)
    value = server.TokenBroker(server.BrokerSettings.from_env())
    value.keys = Mock()
    value.keys.get_signing_key_from_jwt.return_value = SimpleNamespace(key=signing_key.public_key())
    assert value.authorize("Bearer " + signed_token(signing_key, **changes)) is (not changes or "iss" in changes and changes["iss"].startswith("https://sts.windows.net/"))
    assert not value.authorize("Bearer " + signed_token(rsa.generate_private_key(public_exponent=65537, key_size=2048)))
    assert not value.authorize("Basic " + signed_token(signing_key))


def test_endpoint_is_opt_in_and_rejects_missing_allowlist(monkeypatch):
    application = api.create_app()
    assert worker.TOKEN_PATH not in {r.path for r in application.routes}
    settings(monkeypatch)
    monkeypatch.delenv("ADO_TOKEN_BROKER_ALLOWED_PRINCIPAL_IDS")
    with pytest.raises(Exception, match="explicitly allow"):
        api.create_app()


def test_endpoint_cannot_be_enabled_for_non_foundry_runtime(monkeypatch):
    settings(monkeypatch)
    monkeypatch.setenv("STLC_RUNTIME_PROVIDER", "local")
    with pytest.raises(auth.AdoAuthError, match="azure/foundry"):
        api.create_app()


def test_endpoint_authorizes_before_token_acquisition_and_never_accepts_scope_input(monkeypatch, signing_key):
    settings(monkeypatch)
    application = api.create_app()
    broker = application.state.ado_token_broker
    broker.keys = Mock()
    broker.keys.get_signing_key_from_jwt.return_value = SimpleNamespace(key=signing_key.public_key())
    broker.credential = Mock()
    broker.credential.get_token.return_value = SimpleNamespace(token="opaque-server-ado-credential", expires_on=int(time.time()) + 3600)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="https://aca.test") as client:
            denied = await client.post(worker.TOKEN_PATH)
            assert denied.status_code == 401
            broker.credential.get_token.assert_not_called()
            headers = {"Authorization": "Bearer " + signed_token(signing_key)}
            assert (await client.post(worker.TOKEN_PATH, headers=headers, json={"scope": "https://storage.azure.com"})).status_code == 400
            result = await client.post(worker.TOKEN_PATH, headers=headers)
            assert result.status_code == 200
            assert result.headers["Cache-Control"] == "no-store"
            assert result.json()["access_token"] == "opaque-server-ado-credential"
            broker.credential.get_token.assert_called_once_with(auth.ADO_RESOURCE_SCOPE)
            broker.credential.get_token.side_effect = RuntimeError("PRIVATE-SDK-ERROR")
            result = await client.post(worker.TOKEN_PATH, headers=headers)
            assert result.status_code == 503
            assert "PRIVATE-SDK-ERROR" not in result.text
    run_with_responsive_loop(exercise())


def rotating_auth():
    value = Mock()
    value.authorization_header.return_value = "Bearer opaque-initial-credential"
    value.refresh_authorization_header.return_value = "Bearer opaque-renewed-credential"
    return value


@pytest.mark.parametrize("kind", ["json", "upload", "identities"])
@pytest.mark.parametrize("status", [401, 403, 302])
def test_rest_retries_only_an_explicit_401_and_preserves_the_body(monkeypatch, kind, status):
    value = rotating_auth()
    client = AzureDevOpsClient("https://dev.azure.com/org", "Project", authentication=value)
    calls = []
    def open_request(req, timeout):
        calls.append((req.data, req.get_header("Authorization")))
        if len(calls) == 1:
            raise error.HTTPError(req.full_url, status, "private", {}, io.BytesIO())
        return io.BytesIO(b"{}")
    monkeypatch.setattr("src.tools.azure_devops.open_authenticated_request", open_request)
    operation = {"json": lambda: client._request("POST", "/_apis/test/plans", body={"name": "test"}),
                 "upload": lambda: client._request_bytes("POST", "/_apis/wit/attachments", raw_body=b"evidence"),
                 "identities": lambda: client._request_vssps("GET", "/_apis/identities")}[kind]
    if status == 401:
        assert operation() == {}
        assert len(calls) == 2 and calls[0][0] == calls[1][0]
        assert calls[1][1] == "Bearer opaque-renewed-credential"
        value.refresh_authorization_header.assert_called_once_with("Bearer opaque-initial-credential")
    else:
        with pytest.raises(Exception): operation()
        assert len(calls) == 1
        value.refresh_authorization_header.assert_not_called()


def test_persistent_401_has_only_one_retry(monkeypatch):
    value = rotating_auth()
    opener = Mock(side_effect=lambda req, timeout: (_ for _ in ()).throw(
        error.HTTPError(req.full_url, 401, "denied", {}, io.BytesIO())))
    req = worker.request.Request(URL, headers={"Authorization": value.authorization_header()})
    with pytest.raises(error.HTTPError):
        auth.open_with_auth_retry(req, authentication=value, opener=opener, timeout=1)
    assert opener.call_count == 2


@pytest.mark.parametrize("command", ["clone", "fetch", "push"])
@pytest.mark.parametrize("message,tries", [(b"fatal: Authentication failed for 'https://dev.azure.com/org'", 2),
    (b"fatal: unable to access URL: The requested URL returned error: 401", 2),
    (b"fatal: unable to access URL: The requested URL returned error: 403", 1),
    (b"fatal: connection reset", 1)])
def test_git_renews_once_only_for_authentication_failures(monkeypatch, tmp_path, command, message, tries):
    value = rotating_auth()
    adapter = AzureDevOpsSourceControlAdapter(
        AzureDevOpsClient("https://dev.azure.com/org", "Project", authentication=value),
        connection_id="source", client_factory=lambda _: None)
    initial = subprocess.CalledProcessError(128, ["git", command], stderr=message)
    run = Mock(side_effect=[initial, SimpleNamespace(returncode=0, stderr=b"")])
    monkeypatch.setattr("src.tools.git_process.subprocess.run", run)
    if tries == 2:
        run_git([command, "origin"], cwd=tmp_path, env=adapter.git_auth_environment, check=True, capture_output=True)
        assert run.call_args.kwargs["env"]["GIT_CONFIG_VALUE_0"] == "Authorization: Bearer opaque-renewed-credential"
    else:
        with pytest.raises(subprocess.CalledProcessError):
            run_git([command, "origin"], cwd=tmp_path, env=adapter.git_auth_environment, check=True, capture_output=True)
    assert run.call_count == tries
    assert "opaque" not in str(run.call_args.args)


def test_git_persistent_rejection_has_only_one_retry(monkeypatch, tmp_path):
    value = rotating_auth()
    environment = auth.GitAuthEnvironment({
        "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://dev.azure.com/org/.extraHeader",
        "GIT_CONFIG_VALUE_0": "Authorization: Bearer opaque-initial-credential",
    }, value)
    run = Mock(side_effect=subprocess.CalledProcessError(
        128, ["git", "push"], stderr=b"fatal: Authentication failed for URL"))
    monkeypatch.setattr("src.tools.git_process.subprocess.run", run)
    with pytest.raises(subprocess.CalledProcessError):
        run_git(["push", "origin"], cwd=tmp_path, env=environment, check=True, capture_output=True)
    assert run.call_count == 2
    value.refresh_authorization_header.assert_called_once()


@pytest.mark.parametrize("trusted", [True, False])
def test_download_renews_only_for_authenticated_ado_attachment(monkeypatch, trusted):
    from src.tools.downloads import AttachmentDownloader
    value = rotating_auth()
    url = "https://dev.azure.com/org/_apis/wit/attachments/1" if trusted else "https://cdn.example.test/image.png"
    monkeypatch.setenv("STLC_ALLOWED_ATTACHMENT_HOSTS", "cdn.example.test")
    data = io.BytesIO(b"image")
    data.headers = {}
    data.geturl = lambda: url
    opener = Mock()
    opener.open.side_effect = [error.HTTPError(url, 401, "denied", {}, io.BytesIO()), data]
    monkeypatch.setattr("src.tools.downloads.request.build_opener", Mock(return_value=opener))
    downloader = AttachmentDownloader("https://dev.azure.com/org", value.authorization_header,
                                     refresh_authorization=value.refresh_authorization_header)
    if trusted:
        assert downloader.download(url) == b"image"
        assert opener.open.call_count == 2
        value.refresh_authorization_header.assert_called_once()
    else:
        with pytest.raises(error.HTTPError): downloader.download(url)
        assert opener.open.call_count == 1
        value.refresh_authorization_header.assert_not_called()
