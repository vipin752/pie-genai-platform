"""Token fetch, caching, renewal and 401 handling for the gateway client."""

import asyncio

import httpx
import pytest
import respx

from pie_genai.config import Settings
from pie_genai.integrations.pie_trader import PieTraderClient, PieTraderIntegrationError
from pie_genai.integrations.pie_trader.auth import (
    ClientCredentialsTokenProvider,
    StaticTokenProvider,
    TokenError,
    build_token_provider,
)

GATEWAY = "http://gateway.test"
TOKEN_URL = "http://keycloak.test/token"
SECRET = "s3cret-value"


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def provider(clock):
    return ClientCredentialsTokenProvider(TOKEN_URL, "pie-genai-service", SECRET, clock=clock)


def _tokens(*names, expires_in=300):
    return [
        httpx.Response(200, json={"access_token": n, "expires_in": expires_in}) for n in names
    ]


@respx.mock
async def test_token_is_cached_then_renewed_before_expiry(provider, clock):
    route = respx.post(TOKEN_URL).mock(side_effect=_tokens("t1", "t2"))

    assert await provider.get_token() == "t1"
    clock.now += 269
    assert await provider.get_token() == "t1"
    assert route.call_count == 1
    clock.now += 2  # 271s of 300s: inside the 30s margin, not yet expired
    assert await provider.get_token() == "t2"
    sent = route.calls[0].request.content.decode()
    assert "grant_type=client_credentials" in sent


@respx.mock
async def test_short_lived_token_is_still_cached(provider, clock):
    route = respx.post(TOKEN_URL).mock(side_effect=_tokens("t1", "t2", expires_in=20))
    await provider.get_token()
    clock.now += 9
    assert await provider.get_token() == "t1"
    assert route.call_count == 1


@respx.mock
async def test_concurrent_callers_share_one_renewal(provider):
    async def slow(_request):
        await asyncio.sleep(0.02)
        return _tokens("t1")[0]

    route = respx.post(TOKEN_URL).mock(side_effect=slow)
    assert set(await asyncio.gather(*(provider.get_token() for _ in range(20)))) == {"t1"}
    assert route.call_count == 1


@respx.mock
async def test_failed_early_renewal_uses_current_token_until_it_expires(provider, clock):
    respx.post(TOKEN_URL).mock(
        side_effect=[*_tokens("t1"), httpx.ConnectError("down"), httpx.ConnectError("down")]
    )
    await provider.get_token()
    clock.now += 280
    assert await provider.get_token() == "t1"
    clock.now += 21
    with pytest.raises(TokenError):
        await provider.get_token()


@respx.mock
async def test_refusal_reports_the_code_but_never_the_secret(provider):
    respx.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            401, json={"error": "invalid_client", "error_description": f"bad {SECRET}"}
        )
    )
    with pytest.raises(TokenError) as err:
        await provider.get_token()
    assert "invalid_client" in str(err.value)
    assert SECRET not in str(err.value)


@pytest.mark.parametrize("body", [{}, {"access_token": ""}, {"access_token": 5}, []])
@respx.mock
async def test_unusable_token_response_is_an_error(provider, body):
    respx.post(TOKEN_URL).mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(TokenError):
        await provider.get_token()


@respx.mock
async def test_401_gets_a_new_token_and_retries_once(provider):
    respx.post(TOKEN_URL).mock(side_effect=_tokens("old", "new"))
    gateway = respx.get(f"{GATEWAY}/api/positions").mock(
        side_effect=[httpx.Response(401), httpx.Response(200, json=[])]
    )
    result = await PieTraderClient(GATEWAY, provider).get_positions()

    assert result.positions == []
    assert [c.request.headers["authorization"] for c in gateway.calls] == [
        "Bearer old",
        "Bearer new",
    ]


@respx.mock
async def test_repeated_401_stops_after_one_retry(provider):
    respx.post(TOKEN_URL).mock(side_effect=_tokens("a", "b", "c"))
    gateway = respx.get(f"{GATEWAY}/api/positions").mock(return_value=httpx.Response(401))
    with pytest.raises(PieTraderIntegrationError, match="401"):
        await PieTraderClient(GATEWAY, provider).get_positions()
    assert gateway.call_count == 2


@respx.mock
async def test_403_is_not_retried_and_names_the_missing_role(provider):
    tokens = respx.post(TOKEN_URL).mock(side_effect=_tokens("a", "b"))
    respx.get(f"{GATEWAY}/api/positions").mock(return_value=httpx.Response(403))
    with pytest.raises(PieTraderIntegrationError, match="trader.read"):
        await PieTraderClient(GATEWAY, provider).get_positions()
    assert tokens.call_count == 1


@respx.mock
async def test_late_401_does_not_discard_a_newer_token(provider):
    route = respx.post(TOKEN_URL).mock(side_effect=_tokens("old", "new"))
    await provider.get_token()
    provider.invalidate("old")
    assert await provider.get_token() == "new"
    provider.invalidate("old")
    assert await provider.get_token() == "new"
    assert route.call_count == 2


@respx.mock
async def test_keycloak_outage_surfaces_as_integration_error_without_calling_gateway(provider):
    respx.post(TOKEN_URL).mock(side_effect=httpx.ConnectError("down"))
    gateway = respx.get(f"{GATEWAY}/api/positions").mock(return_value=httpx.Response(200, json=[]))
    with pytest.raises(PieTraderIntegrationError, match="Keycloak"):
        await PieTraderClient(GATEWAY, provider).get_positions()
    assert gateway.call_count == 0


def _settings(**values) -> Settings:
    base = dict.fromkeys(
        (
            "pie_trader_token_url",
            "pie_trader_client_id",
            "pie_trader_client_secret",
            "pie_trader_api_token",
        )
    )
    return Settings(_env_file=None, **{**base, **values})


FULL = {
    "pie_trader_token_url": TOKEN_URL,
    "pie_trader_client_id": "pie-genai-service",
    "pie_trader_client_secret": SECRET,
}


def test_provider_selection():
    assert isinstance(build_token_provider(_settings()), StaticTokenProvider)
    assert isinstance(build_token_provider(_settings(**FULL)), ClientCredentialsTokenProvider)
    assert SECRET not in repr(_settings(**FULL))


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({**FULL, "pie_trader_client_secret": ""}, "PIE_TRADER_CLIENT_SECRET"),
        ({**FULL, "pie_trader_api_token": "x"}, "not both"),
        ({**FULL, "app_env": "production"}, "https"),
    ],
)
def test_bad_configuration_fails_at_startup(values, message):
    with pytest.raises(ValueError, match=message):
        build_token_provider(_settings(**values))
