import asyncio
import base64
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata

CALLBACK = "http://127.0.0.1:9812/callback"


def reserve_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http_command(database, port):
    return (
        sys.executable,
        "-m",
        "marketradar.cli",
        "--db",
        str(database),
        "serve",
        "--transport",
        "streamable-http",
        "--port",
        str(port),
    )


def clean_environment():
    return {key: value for key, value in os.environ.items() if not key.startswith("MARKETRADAR_OAUTH_")}


@contextmanager
def fixture_oauth_issuer(resource_url):
    challenges: dict[str, str] = {}

    class IntrospectionHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/.well-known/oauth-authorization-server/issuer":
                self.respond(
                    {
                        "issuer": issuer,
                        "authorization_endpoint": f"{origin}/authorize",
                        "token_endpoint": f"{origin}/token",
                        "response_types_supported": ["code"],
                        "grant_types_supported": ["authorization_code"],
                        "code_challenge_methods_supported": ["S256"],
                        "token_endpoint_auth_methods_supported": ["none"],
                    }
                )
                return
            if url.path != "/authorize":
                self.send_error(404)
                return
            arguments = self.arguments(url.query)
            expected = {
                "client_id": "fixture-hermes",
                "resource": resource_url,
                "response_type": "code",
                "scope": "marketradar",
                "redirect_uri": CALLBACK,
                "code_challenge_method": "S256",
            }
            if not (
                expected.items() <= arguments.items()
                and arguments.get("state")
                and arguments.get("code_challenge")
            ):
                self.send_error(400, "Expected a resource-bound authorization request with PKCE")
                return
            code = "fixture-code"
            challenges[code] = arguments["code_challenge"]
            self.send_response(302)
            self.send_header(
                "Location", CALLBACK + "?" + urlencode({"code": code, "state": arguments["state"]})
            )
            self.end_headers()

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            arguments = self.arguments(body)
            if self.path == "/token":
                self.exchange_token(arguments)
                return
            if self.path != "/introspect":
                self.send_error(404)
                return
            credentials = base64.b64encode(b"fixture-resource-server:fixture-secret").decode()
            if self.headers.get("Authorization") != f"Basic {credentials}":
                self.send_error(401)
                return
            token = arguments.get("token", "")
            claims = {
                "active": True,
                "iss": issuer,
                "aud": [resource_url],
                "client_id": "fixture-hermes",
                "exp": int(time.time()) + 300,
                "sub": "fixture-user",
                "scope": "openid marketradar",
                "token_type": "Bearer",
            }
            fixture_tokens = {
                "valid": {},
                "wrong-issuer": {"iss": issuer + "/another"},
                "wrong-audience": {"aud": [resource_url + "-other"]},
                "wrong-subject": {"sub": "someone-else"},
                "expired": {"exp": int(time.time()) - 30},
                "missing-scope": {"scope": "openid"},
                "refresh-token": {"token_type": "Refresh"},
            }
            self.respond(claims | fixture_tokens[token] if token in fixture_tokens else {"active": False})

        @staticmethod
        def arguments(value):
            return {key: values[0] for key, values in parse_qs(value).items()}

        def exchange_token(self, arguments):
            expected = {
                "client_id": "fixture-hermes",
                "resource": resource_url,
                "grant_type": "authorization_code",
                "redirect_uri": CALLBACK,
            }
            verifier = arguments.get("code_verifier", "").encode()
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier).digest()).decode().rstrip("=")
            if not (
                expected.items() <= arguments.items()
                and challenge == challenges.pop(arguments.get("code", ""), None)
            ):
                self.send_error(400, "Expected a resource-bound token request with a valid PKCE verifier")
                return
            self.respond({"access_token": "valid", "token_type": "Bearer", "expires_in": 300})

        def respond(self, value):
            response = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), IntrospectionHandler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        issuer = f"{origin}/issuer"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {
                "MARKETRADAR_OAUTH_RESOURCE_URL": resource_url,
                "MARKETRADAR_OAUTH_ISSUER_URL": issuer,
                "MARKETRADAR_OAUTH_INTROSPECTION_URL": f"{origin}/introspect",
                "MARKETRADAR_OAUTH_INTROSPECTION_CLIENT_ID": "fixture-resource-server",
                "MARKETRADAR_OAUTH_INTROSPECTION_CLIENT_SECRET": "fixture-secret",
                "MARKETRADAR_OAUTH_ALLOWED_SUBJECTS": "fixture-user",
            }
        finally:
            server.shutdown()
            thread.join(timeout=5)


@asynccontextmanager
async def running_http_server(database, port, environment):
    process = await asyncio.create_subprocess_exec(
        *http_command(database, port),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        env=clean_environment() | environment,
    )
    resource_url = environment["MARKETRADAR_OAUTH_RESOURCE_URL"]
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=5) as probe:
            for _ in range(100):
                if process.returncode is not None:
                    _, diagnostics = await process.communicate()
                    raise AssertionError(f"HTTP server stopped during startup: {diagnostics.decode()}")
                try:
                    await probe.get(resource_url)
                    break
                except httpx.ConnectError:
                    await asyncio.sleep(0.05)
            else:
                raise AssertionError("HTTP server did not become available")
        yield
    finally:
        if process.returncode is None:
            process.terminate()
            await asyncio.wait_for(process.communicate(), timeout=10)


def test_streamable_http_requires_oauth_configuration(tmp_path):
    result = subprocess.run(
        http_command(tmp_path / "unauthenticated.sqlite3", reserve_port()),
        capture_output=True,
        text=True,
        env=clean_environment(),
        timeout=8,
    )
    assert result.returncode == 2
    assert "Set MARKETRADAR_OAUTH_" in result.stderr
    assert not (tmp_path / "unauthenticated.sqlite3").exists()


async def assert_oauth_login(resource, issuer):
    metadata = OAuthClientMetadata(redirect_uris=[CALLBACK], token_endpoint_auth_method="none")

    class CredentialStore:
        tokens = None

        async def get_tokens(self):
            return self.tokens

        async def set_tokens(self, tokens):
            self.tokens = tokens

        async def get_client_info(self):
            return OAuthClientInformationFull(
                **metadata.model_dump(), client_id="fixture-hermes", issuer=issuer
            )

        async def set_client_info(self, _):
            raise AssertionError("The fixture already has a pre-registered OAuth client")

    received_callback = {}

    async def follow_authorization_redirect(url):
        async with httpx.AsyncClient(trust_env=False, timeout=5) as browser:
            response = await browser.get(url)
        assert response.status_code == 302, response.text
        destination = response.headers["Location"]
        assert destination.startswith(CALLBACK + "?")
        received_callback.update(parse_qs(urlsplit(destination).query))

    async def get_callback():
        return received_callback["code"][0], received_callback["state"][0]

    storage = CredentialStore()
    auth = OAuthClientProvider(
        resource,
        metadata,
        storage,
        redirect_handler=follow_authorization_redirect,
        callback_handler=get_callback,
    )
    async with httpx.AsyncClient(auth=auth, trust_env=False) as http:
        async with streamable_http_client(resource, http_client=http) as (read, write, _):
            async with ClientSession(read, write) as client:
                assert (await client.initialize()).serverInfo.name == "MarketRadar"
                assert "radar_status" in {tool.name for tool in (await client.list_tools()).tools}
                result = await client.call_tool("radar_status", {})
                assert not result.isError and result.structuredContent["data"]["database_ready"]
                assert result.structuredContent["data"]["signals"] == 0
    assert storage.tokens.access_token == "valid"


async def test_authenticated_streamable_http_transport(tmp_path):
    port = reserve_port()
    origin = f"http://127.0.0.1:{port}"
    resource = f"{origin}/mcp"
    metadata_url = f"{origin}/.well-known/oauth-protected-resource/mcp"
    with fixture_oauth_issuer(resource) as environment:
        async with running_http_server(tmp_path / "http.sqlite3", port, environment):
            async with httpx.AsyncClient(trust_env=False, timeout=5) as probe:
                for method in ("GET", "POST", "DELETE"):
                    response = await probe.request(method, resource)
                    assert response.status_code == 401
                    assert response.headers["WWW-Authenticate"].startswith("Bearer ")
                    assert f'resource_metadata="{metadata_url}"' in response.headers["WWW-Authenticate"]

                metadata = await probe.get(metadata_url)
                metadata.raise_for_status()
                assert metadata.json()["resource"] == resource
                assert metadata.json()["authorization_servers"] == [
                    environment["MARKETRADAR_OAUTH_ISSUER_URL"]
                ]
                assert metadata.json()["scopes_supported"] == ["marketradar"]

                for token in ("unknown", "wrong-issuer", "wrong-audience", "wrong-subject", "expired", "refresh-token"):
                    response = await probe.post(resource, headers={"Authorization": f"Bearer {token}"})
                    assert response.status_code == 401, token
                    assert response.json()["error"] == "invalid_token"

                denied = await probe.post(resource, headers={"Authorization": "Bearer missing-scope"})
                assert denied.status_code == 403
                assert denied.json()["error"] == "insufficient_scope"

            await assert_oauth_login(resource, environment["MARKETRADAR_OAUTH_ISSUER_URL"])
