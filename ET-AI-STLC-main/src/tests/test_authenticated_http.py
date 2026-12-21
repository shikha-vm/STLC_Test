from __future__ import annotations

import shutil
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import error, request

import pytest
from src.tools.authenticated_http import open_authenticated_request
from src.tools.azure_devops import AzureDevOpsClient, AzureDevOpsError
from src.tools.github import (
    GitHubAuthentication,
    GitHubClient,
    GitHubError,
    _json_request,
)


@pytest.fixture(scope="module")
def https_servers(tmp_path_factory):
    if not shutil.which("openssl"):
        pytest.skip("openssl is required for the local TLS fixture")
    folder = tmp_path_factory.mktemp("authenticated-http")
    cert, key = folder / "cert.pem", folder / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert, key)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            self.server.seen.append((self.path, self.headers.get("Authorization")))
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.path != "/sink":
                self.send_response(self.server.redirect_code)
                self.send_header("Location", self.server.destination)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = do_GET

    servers = []
    threads = []
    for tls in (True, True, False):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.seen = []
        server.redirect_code = 302
        server.destination = "/sink"
        if tls:
            server.socket = server_context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append(server)
        threads.append(thread)
    try:
        yield servers, ssl.create_default_context(cafile=str(cert))
    finally:
        for server, thread in zip(servers, threads):
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


@pytest.fixture
def transport(https_servers, monkeypatch):
    servers, context = https_servers
    for server in servers:
        server.seen.clear()
        server.redirect_code = 302
    build_opener = request.build_opener

    def trusted_tls_opener(*handlers):
        return build_opener(
            request.ProxyHandler({}), request.HTTPSHandler(context=context), *handlers
        )

    monkeypatch.setattr(request, "build_opener", trusted_tls_opener)
    return servers


def _call_client(client, base):
    if client.startswith("github"):
        if client == "github-app":
            return _json_request(
                "POST", base + "/start", authorization="Bearer fixture-token"
            )
        return GitHubClient(
            "fixture/repo",
            GitHubAuthentication(access_token="fixture-token"),
            api_url=base,
            server_url=base,
            max_retries=0,
        )._request("GET", "/start")
    ado = AzureDevOpsClient(base, "fixture", pat="fixture-token")
    if client == "azure-bytes":
        return ado._request_bytes("GET", "/start")
    return ado._request("GET", "/start")


@pytest.mark.parametrize("client", ["github", "github-app", "azure", "azure-bytes"])
@pytest.mark.parametrize("destination", ["host", "port", "downgrade"])
def test_clients_do_not_forward_credentials(transport, client, destination):
    source, sink_tls, sink_http = transport
    if destination == "host":
        source.destination = f"https://localhost:{source.server_port}/sink"
    elif destination == "port":
        source.destination = f"https://127.0.0.1:{sink_tls.server_port}/sink"
    else:
        source.destination = f"http://127.0.0.1:{sink_http.server_port}/sink"
    base = f"https://127.0.0.1:{source.server_port}"
    with pytest.raises((GitHubError, AzureDevOpsError)) as raised:
        _call_client(client, base)
    assert isinstance(raised.value.__cause__, error.HTTPError)
    assert "HTTPS origin" in raised.value.__cause__.reason
    assert len(source.seen) == 1
    assert source.seen[0][1] is not None
    assert sink_tls.seen == sink_http.seen == []


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_codes_block_other_origins(transport, status):
    source, sink, _ = transport
    source.redirect_code = status
    source.destination = f"https://localhost:{sink.server_port}/sink"
    req = request.Request(
        f"https://127.0.0.1:{source.server_port}/start",
        headers={"Authorization": "Bearer fixture-token"},
    )
    with pytest.raises(error.HTTPError, match="HTTPS origin"):
        open_authenticated_request(req, timeout=3)
    assert sink.seen == []


def test_same_origin_relative_redirect_preserves_authentication(transport):
    source, _, _ = transport
    source.destination = "/sink"
    req = request.Request(
        f"https://127.0.0.1:{source.server_port}/start",
        headers={"Authorization": "Bearer fixture-token"},
    )
    with open_authenticated_request(req, timeout=3) as response:
        assert response.read() == b"{}"
    assert source.seen == [
        ("/start", "Bearer fixture-token"),
        ("/sink", "Bearer fixture-token"),
    ]


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/start",
        "file:///tmp/file",
        "https://user:password@localhost/start",
        "https://localhost:invalid/",
        "https://localhost/\nstart",
    ],
)
def test_initial_url_rejected_before_injected_transport(url):
    seen = []
    req = request.Request(url)
    with pytest.raises(ValueError, match="HTTPS URL"):
        open_authenticated_request(
            req, timeout=3, opener=lambda *args, **kwargs: seen.append(args)
        )
    assert seen == []


@pytest.mark.parametrize("client", ["github", "github-app", "azure", "azure-bytes"])
def test_clients_reject_plain_http(transport, client):
    _, _, sink = transport
    base = f"http://127.0.0.1:{sink.server_port}"
    with pytest.raises(ValueError, match="(?i)https"):
        _call_client(client, base)
    assert sink.seen == []


def test_media_redirect_drops_credentials_between_allowed_origins(transport):
    source, sink, _ = transport
    source.destination = f"https://localhost:{sink.server_port}/sink"
    client = GitHubClient(
        "fixture/repo",
        GitHubAuthentication(access_token="fixture-token"),
        api_url=f"https://127.0.0.1:{source.server_port}",
        server_url=f"https://localhost:{source.server_port}",
    )
    assert (
        client._download_media(f"https://127.0.0.1:{source.server_port}/start") == b"{}"
    )
    assert source.seen[0][1] == "Bearer fixture-token"
    assert sink.seen == [("/sink", None)]


def test_media_same_origin_redirect_keeps_credentials(transport):
    source, _, _ = transport
    source.destination = "/sink"
    base = f"https://127.0.0.1:{source.server_port}"
    client = GitHubClient(
        "fixture/repo",
        GitHubAuthentication(access_token="fixture-token"),
        api_url=base,
        server_url=base,
    )
    assert client._download_media(base + "/start") == b"{}"
    assert source.seen == [
        ("/start", "Bearer fixture-token"),
        ("/sink", "Bearer fixture-token"),
    ]


def test_direct_allowed_media_origin_receives_no_credentials(transport):
    source, sink, _ = transport
    client = GitHubClient(
        "fixture/repo",
        GitHubAuthentication(access_token="fixture-token"),
        api_url=f"https://127.0.0.1:{source.server_port}",
        server_url=f"https://localhost:{source.server_port}",
    )
    assert client._download_media(f"https://localhost:{sink.server_port}/sink") == b"{}"
    assert sink.seen == [("/sink", None)]
