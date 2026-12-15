"""Read-only client for backend/pietrader-gateway.

Deliberately exposes only GET/read endpoints. Section 19 of the master
prompt is absolute: GenAI must never submit a broker order, bypass the
Risk Manager, or independently change trading/risk/capital state. The
gateway's write endpoints (POST /api/mode, /api/manual-trade,
/api/squareoff) have no client method here on purpose — this is not an
oversight to "add later", it is the Stage G scope boundary itself.

Every call that reaches the gateway successfully returns real data with
DataProvenance attached. A call that cannot reach the gateway raises
PieTraderIntegrationError rather than returning fabricated or stale data
silently — per Section 18, "if the source is unavailable, report that
clearly."
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

from pie_genai.http_client import open_client
from pie_genai.integrations.pie_trader.auth import StaticTokenProvider, TokenError, TokenProvider
from pie_genai.integrations.pie_trader.dto import (
    Dashboard,
    DashboardResult,
    DataProvenance,
    Position,
    PositionsResult,
    RiskStateEntry,
    RiskStateResult,
    TradeCard,
    TradeCardResult,
)


class PieTraderIntegrationError(RuntimeError):
    """Raised for any failure talking to backend/pietrader-gateway —
    unreachable, timed out, or an unexpected response shape. Callers must
    treat this as "no data available", never fall back to inventing one."""


_AUTH_HINTS = {
    401: " (token missing or rejected - check PIE_TRADER_CLIENT_* and the gateway's JWT_ISSUER_URI)",
    403: " (token accepted, but this client lacks the trader.read role in Keycloak)",
}


def _bearer(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def _provenance(symbol: str, status: str = "live") -> DataProvenance:
    return DataProvenance(
        instrument=symbol,
        source="pie-trader-gateway",
        fetched_at=datetime.now(timezone.utc),
        status=status,  # type: ignore[arg-type]
    )


class PieTraderClient:
    def __init__(
        self,
        base_url: str,
        token_provider: TokenProvider | None = None,
        timeout_s: float = 5.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token_provider = token_provider or StaticTokenProvider()
        self._timeout_s = timeout_s

    async def _send(
        self, client: httpx.AsyncClient, url: str, params: dict[str, str] | None
    ) -> httpx.Response:
        """GET with a bearer token. On a 401 the token is replaced and the
        call repeated once: it may have been revoked, or Keycloak's signing
        keys rotated, before its expiry. Never more than once, and never on
        403, where a new token would carry the same permissions."""
        token = await self._token_provider.get_token()
        resp = await client.get(url, params=params, headers=_bearer(token))
        if resp.status_code == 401 and token and self._token_provider.invalidate(token):
            token = await self._token_provider.get_token()
            resp = await client.get(url, params=params, headers=_bearer(token))
        return resp

    async def _get(self, path: str, params: dict[str, str] | None = None) -> dict:
        url = f"{self._base_url}{path}"
        try:
            async with open_client(self._timeout_s) as client:
                resp = await self._send(client, url, params)
                resp.raise_for_status()
                return resp.json()
        except TokenError as exc:
            raise PieTraderIntegrationError(str(exc)) from exc
        except httpx.TimeoutException as exc:
            raise PieTraderIntegrationError(f"Timed out calling {url}") from exc
        except httpx.ConnectError as exc:
            raise PieTraderIntegrationError(f"Could not reach pie-trader gateway at {url}") from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise PieTraderIntegrationError(
                f"{url} returned {status}{_AUTH_HINTS.get(status, '')}"
            ) from exc
        except ValueError as exc:  # non-JSON body
            raise PieTraderIntegrationError(f"{url} did not return valid JSON") from exc

    async def get_trade_card(self, symbol: str) -> TradeCardResult:
        raw = await self._get("/api/trade-card", params={"symbol": symbol})
        card = TradeCard.model_validate(raw)
        return TradeCardResult(card=card, provenance=_provenance(symbol))

    async def get_dashboard(self) -> DashboardResult:
        raw = await self._get("/api/dashboard")
        dashboard = Dashboard.model_validate(raw)
        return DashboardResult(dashboard=dashboard, provenance=_provenance("ALL"))

    async def get_positions(self) -> PositionsResult:
        raw = await self._get("/api/positions")
        positions = [Position.model_validate(p) for p in raw]
        return PositionsResult(positions=positions, provenance=_provenance("ALL"))

    async def get_risk_state(self) -> RiskStateResult:
        raw = await self._get("/api/risk")
        entries = [RiskStateEntry.model_validate(r) for r in raw]
        return RiskStateResult(risk_state=entries, provenance=_provenance("ALL"))

    async def health(self) -> bool:
        """True only if the gateway's own actuator reports it up. Never
        guesses; a failure here means `reachable: false`, not `True`."""
        try:
            async with open_client(self._timeout_s) as client:
                resp = await client.get(f"{self._base_url}/actuator/health")
                return resp.status_code == 200
        except httpx.HTTPError:
            return False
