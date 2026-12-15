"""Access tokens for calling backend/pietrader-gateway.

The gateway is a Keycloak-backed OAuth2 resource server: every /api/**
call needs a short-lived JWT. This platform calls it as a *service*, not
as a logged-in user, so it uses the OAuth2 client-credentials grant with
its own Keycloak client (pie-genai-service), which holds only the
trader.read role.

There is deliberately no refresh_token here. Client-credentials does not
issue one (RFC 6749 section 4.4.3): the service already holds its own
credential, so "refresh" means asking for a new access token. That leaves
one less long-lived secret to store, leak or revoke.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from pie_genai.http_client import open_client
from pie_genai.config import Settings

logger = logging.getLogger(__name__)

# Used only if the token endpoint omits expires_in (it is optional in the
# spec). Short on purpose: guessing low costs one extra call, guessing
# high means sending expired tokens.
_DEFAULT_LIFETIME_S = 60.0


class TokenError(RuntimeError):
    """No usable access token could be obtained. The message never
    contains the client secret, a token, or the raw response body."""


class TokenProvider(Protocol):
    async def get_token(self) -> str | None:
        """A token to send now, or None if no auth is configured."""

    def invalidate(self, rejected_token: str) -> bool:
        """The gateway answered 401 to this token. Returns True if a
        different token can be obtained, so one retry is worthwhile."""


class StaticTokenProvider:
    """A fixed token (PIE_TRADER_API_TOKEN), or none. Handy for a quick
    manual test with a pasted token; it cannot renew itself."""

    def __init__(self, token: str | None = None) -> None:
        self._token = token or None

    async def get_token(self) -> str | None:
        return self._token

    def invalidate(self, rejected_token: str) -> bool:
        return False


class ClientCredentialsTokenProvider:
    """Fetches, caches and renews an access token.

    - Cached in memory only; never written to disk or logged.
    - Renewed `refresh_skew_s` before expiry, so a token does not expire
      while a request is in flight.
    - Single-flight: concurrent callers share one renewal.
    - If an early renewal fails but the current token is still valid, the
      current token is used, so a brief Keycloak outage is not an outage here.
    """

    def __init__(
        self,
        token_url: str,
        client_id: str,
        client_secret: str,
        refresh_skew_s: float = 30.0,
        timeout_s: float = 3.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._token_url = token_url
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_skew_s = refresh_skew_s
        self._timeout_s = timeout_s
        self._clock = clock
        self._lock = asyncio.Lock()
        self._token: str | None = None
        self._refresh_at = 0.0
        self._expires_at = 0.0

    async def get_token(self) -> str:
        if self._token and self._clock() < self._refresh_at:
            return self._token
        async with self._lock:
            # Another caller may have renewed it while this one waited.
            if self._token and self._clock() < self._refresh_at:
                return self._token
            try:
                await self._renew()
            except TokenError as exc:
                if self._token and self._clock() < self._expires_at:
                    logger.warning("Early token renewal failed, using current token: %s", exc)
                    return self._token
                raise
            assert self._token is not None
            return self._token

    def invalidate(self, rejected_token: str) -> bool:
        # Only drop the token that was actually rejected: a slow 401 must
        # not discard a newer token another request has already fetched.
        if self._token == rejected_token:
            self._token = None
        return True

    async def _renew(self) -> None:
        requested_at = self._clock()
        try:
            async with open_client(self._timeout_s) as client:
                resp = await client.post(
                    self._token_url,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self._client_id,
                        "client_secret": self._client_secret,
                    },
                )
        except httpx.HTTPError as exc:
            raise TokenError(
                f"Could not reach Keycloak at {self._token_url} ({type(exc).__name__})"
            ) from exc

        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}

        if resp.status_code != 200:
            # "error" is a short standard code such as invalid_client. The
            # rest of the body is left out of messages and logs.
            code = body.get("error")
            detail = f" ({code})" if isinstance(code, str) else ""
            raise TokenError(
                f"Keycloak refused a token for client '{self._client_id}': "
                f"HTTP {resp.status_code}{detail}"
            )

        token = body.get("access_token")
        if not isinstance(token, str) or not token:
            raise TokenError("Keycloak's token response had no access_token")
        try:
            lifetime = float(body.get("expires_in", _DEFAULT_LIFETIME_S))
        except (TypeError, ValueError):
            lifetime = _DEFAULT_LIFETIME_S

        # Measured from before the request, so network time never makes a
        # token look longer-lived than it is. For very short lifetimes the
        # margin is capped at half, or every call would renew.
        skew = min(self._refresh_skew_s, lifetime / 2)
        self._token = token
        self._expires_at = requested_at + lifetime
        self._refresh_at = self._expires_at - skew


def build_token_provider(settings: Settings) -> TokenProvider:
    """Picks the provider from settings. A half-finished configuration
    fails at startup with the missing names, not later as a 401."""
    secret = (
        settings.pie_trader_client_secret.get_secret_value()
        if settings.pie_trader_client_secret
        else ""
    )
    values = {
        "PIE_TRADER_TOKEN_URL": settings.pie_trader_token_url,
        "PIE_TRADER_CLIENT_ID": settings.pie_trader_client_id,
        "PIE_TRADER_CLIENT_SECRET": secret,
    }
    missing = [name for name, value in values.items() if not value]
    if len(missing) == len(values):
        return StaticTokenProvider(settings.pie_trader_api_token)
    if missing:
        raise ValueError(f"Incomplete PIE Trader login configuration, also set: {', '.join(missing)}")
    if settings.pie_trader_api_token:
        raise ValueError(
            "Set either PIE_TRADER_API_TOKEN or the PIE_TRADER_CLIENT_* settings, not both"
        )

    token_url = settings.pie_trader_token_url or ""
    if settings.app_env != "development" and urlsplit(token_url).scheme != "https":
        raise ValueError("PIE_TRADER_TOKEN_URL must use https outside development")
    return ClientCredentialsTokenProvider(
        token_url=token_url,
        client_id=settings.pie_trader_client_id or "",
        client_secret=secret,
    )
