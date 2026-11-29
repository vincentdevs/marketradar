from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from urllib.parse import quote_plus, urlsplit

import httpx
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings

log = logging.getLogger(__name__)
MAX_INTROSPECTION_RESPONSE = 64 * 1024


def _read_setting(name: str) -> str:
    variable = "MARKETRADAR_OAUTH_" + name
    value = os.environ.get(variable, "")
    if not value or not value.strip():
        raise ValueError(f"Set {variable} to enable authenticated HTTP")
    return value


def _check_url(value: str, setting: str, *, path: str | None = None) -> str:
    try:
        parts = urlsplit(value)
        _ = parts.port
        loopback = parts.hostname in {"127.0.0.1", "localhost", "::1"}
        if (
            not (parts.scheme == "https" or (parts.scheme == "http" and loopback))
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or any(c.isspace() or ord(c) < 32 for c in value)
            or any(c in value for c in ("?", "#", "\\"))
            or (path is not None and parts.path != path)
        ):
            raise ValueError
    except ValueError:
        suffix = f" ending in {path}" if path else ""
        raise ValueError(
            f"MARKETRADAR_OAUTH_{setting} must be an HTTPS URL{suffix}, without credentials, "
            "query or fragment. Plain HTTP is allowed only on loopback."
        ) from None
    return value


@dataclass(frozen=True)
class HttpOAuthConfig:
    resource_url: str
    issuer_url: str
    introspection_url: str
    introspection_client_id: str
    introspection_client_secret: str = field(repr=False)
    allowed_subjects: frozenset[str]
    required_scope: str

    @classmethod
    def from_env(cls) -> HttpOAuthConfig:
        subjects = frozenset(s.strip() for s in _read_setting("ALLOWED_SUBJECTS").split(",") if s.strip())
        if not subjects or "*" in subjects:
            raise ValueError("MARKETRADAR_OAUTH_ALLOWED_SUBJECTS must list actual OAuth subject IDs")
        scope = os.environ.get("MARKETRADAR_OAUTH_REQUIRED_SCOPE", "marketradar")
        if not scope or any(not (0x21 <= ord(c) <= 0x7E) or c in {'"', "\\"} for c in scope):
            raise ValueError("MARKETRADAR_OAUTH_REQUIRED_SCOPE must contain one OAuth scope")
        return cls(
            resource_url=_check_url(_read_setting("RESOURCE_URL"), "RESOURCE_URL", path="/mcp"),
            issuer_url=_check_url(_read_setting("ISSUER_URL"), "ISSUER_URL"),
            introspection_url=_check_url(_read_setting("INTROSPECTION_URL"), "INTROSPECTION_URL"),
            introspection_client_id=_read_setting("INTROSPECTION_CLIENT_ID"),
            introspection_client_secret=_read_setting("INTROSPECTION_CLIENT_SECRET"),
            allowed_subjects=subjects,
            required_scope=scope,
        )

    def settings(self) -> AuthSettings:
        return AuthSettings(
            issuer_url=self.issuer_url,
            resource_server_url=self.resource_url,
            required_scopes=[self.required_scope],
            validate_token_resource=True,
        )

    def transport_security(self) -> TransportSecuritySettings:
        resource = urlsplit(self.resource_url)
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[resource.netloc],
            allowed_origins=[f"{resource.scheme}://{resource.netloc}"],
        )


class IntrospectionVerifier:
    def __init__(self, config: HttpOAuthConfig):
        self.config = config

    async def verify_token(self, token: str) -> AccessToken | None:
        config = self.config
        auth = httpx.BasicAuth(
            quote_plus(config.introspection_client_id), quote_plus(config.introspection_client_secret)
        )
        try:
            async with (
                asyncio.timeout(8.0),
                httpx.AsyncClient(timeout=5.0, follow_redirects=False, trust_env=False) as client,
            ):
                async with client.stream(
                    "POST",
                    config.introspection_url,
                    data={"token": token, "token_type_hint": "access_token"},
                    auth=auth,
                    headers={"Accept": "application/json"},
                ) as response:
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=8192):
                        if len(body) + len(chunk) > MAX_INTROSPECTION_RESPONSE:
                            return None
                        body.extend(chunk)
            claims = json.loads(body)
        except (TimeoutError, httpx.HTTPError, UnicodeError, ValueError, RecursionError):
            log.warning("OAuth introspection could not verify an access token")
            return None
        return self._validated_access_token(token, claims)

    def _validated_access_token(self, token: str, claims: object) -> AccessToken | None:
        if not isinstance(claims, dict) or claims.get("active") is not True:
            return None

        config = self.config
        subject = claims.get("sub")
        expires = claims.get("exp")
        client_id = claims.get("client_id")
        scopes = claims.get("scope", "")
        token_type = claims.get("token_type")
        audience = claims.get("aud")
        audiences = [audience] if isinstance(audience, str) else audience
        if (
            claims.get("iss") != config.issuer_url
            or not isinstance(subject, str)
            or subject not in config.allowed_subjects
            or type(expires) is not int
            or expires <= time.time()
            or not isinstance(client_id, str)
            or not client_id
            or not isinstance(scopes, str)
            or not isinstance(token_type, str)
            or token_type.casefold() != "bearer"
            or not isinstance(audiences, list)
            or config.resource_url not in audiences
        ):
            return None

        return AccessToken(
            token=token,
            client_id=client_id,
            subject=subject,
            scopes=scopes.split(),
            expires_at=expires,
            resource=config.resource_url,
        )
