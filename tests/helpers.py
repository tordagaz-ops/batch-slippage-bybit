"""Test helpers: recorded venue payloads, a hand-made venue, and a live client.

Two markets are available to the tests:

``recorded_market()``
    Replays the real Bybit responses in ``tests/fixtures/venues.json`` through
    ``httpx.MockTransport``. The recording is trimmed (six pairs, forty levels
    per side) to keep it in the repository, so its exact counts are those of the
    fixture, not of the live venue.

``scenario_market()``
    A hand-built venue whose book has round numbers, so the arithmetic in the
    assertions can be done in your head: mid is exactly 60 000, the first two
    levels are one and two ticks away, and the third is 20 bps away.
"""

from __future__ import annotations

import json
import math
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Iterable

import httpx
from mcp.shared.memory import create_connected_server_and_client_session

from mcp_batch_slippage.books import Instrument, Ladder
from mcp_batch_slippage.i18n import Locale
from mcp_batch_slippage.server import build_server
from mcp_batch_slippage.venues import Ticker, MarketData, Venue, build_venues

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "venues.json"

#: Pairs the recording keeps.
RECORDED_PAIRS = ("BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "DOGE/USDT", "PEPE/USDT")
RECORDED_DEPTH = 40
RECORDED_UNLISTED = "NOPE/USDT"

# --------------------------------------------------------------------------- #
# The hand-made market
# --------------------------------------------------------------------------- #

SCENARIO_MID = 60_000.0
SCENARIO_ASKS = ((60_005.0, 2.0), (60_010.0, 3.0), (60_120.0, 5.0))
SCENARIO_BIDS = ((59_995.0, 2.0), (59_990.0, 3.0), (59_880.0, 5.0))
SCENARIO_BOOK_USD = sum(price * size for price, size in SCENARIO_ASKS)

#: A pair whose book is worth only 100 USD, so a 1 000 USD order cannot fill.
TINY_ASKS = ((1.0, 100.0),)
TINY_BIDS = ((0.99, 100.0),)


def make_instrument(symbol: str = "BTC/USDT", **overrides: Any) -> Instrument:
    """Bybit-like lot filters, with round numbers for the tests."""
    fields: dict[str, Any] = {
        "symbol": symbol,
        "venue_symbol": symbol.replace("/", ""),
        "status": "Trading",
        "tick_size": 0.01,
        "qty_step": 0.000001,
        "min_qty": 0.000048,
        "max_qty": 230.0,
        "max_market_qty": 120.0,
        "min_amount": 5.0,
        "max_amount": 8_000_000.0,
    }
    fields.update(overrides)
    return Instrument(**fields)


def scenario_ladder(symbol: str = "BTC/USDT", **overrides: Any) -> Ladder:
    fields: dict[str, Any] = {
        "symbol": symbol,
        "bids": list(SCENARIO_BIDS),
        "asks": list(SCENARIO_ASKS),
        "fetched_at_ms": 1_700_000_000_000,
    }
    fields.update(overrides)
    return Ladder(**fields)


def scenario_tickers() -> dict[str, Ticker]:
    return {
        "BTC/USDT": Ticker(
            symbol="BTC/USDT",
            venue_symbol="BTCUSDT",
            bid=59_995.0,
            ask=60_005.0,
            last=60_000.0,
            turnover_24h=1_500_000_000.0,
            volume_24h=25_000.0,
        ),
        "TINY/USDT": Ticker(
            symbol="TINY/USDT",
            venue_symbol="TINYUSDT",
            bid=0.99,
            ask=1.0,
            last=1.0,
            turnover_24h=12_000.0,
            volume_24h=12_000.0,
        ),
        "QUIET/USDT": Ticker(
            symbol="QUIET/USDT",
            venue_symbol="QUIETUSDT",
            bid=2.0,
            ask=2.02,
            last=2.01,
            turnover_24h=900.0,
            volume_24h=450.0,
        ),
    }


class FakeVenue(Venue):
    """A venue that answers from dictionaries and can be told to fail per pair."""

    def __init__(
        self,
        name: str = "bybit",
        *,
        tickers: dict[str, Ticker] | None = None,
        books: dict[str, Ladder] | None = None,
        instruments: dict[str, Instrument] | None = None,
        fail: dict[str, Any] | None = None,
        docs: str = "https://example.invalid/docs",
    ) -> None:
        self.name = name
        self.docs = docs
        self.market_scan = True
        self._tickers = scenario_tickers() if tickers is None else tickers
        self._books = books if books is not None else {"BTC/USDT": scenario_ladder()}
        self._instruments = (
            {"BTC/USDT": make_instrument()}
            if instruments is None
            else instruments
        )
        self._fail = fail or {}
        self.calls: list[str] = []
        self.closed = False

    async def tickers(self) -> dict[str, Ticker]:
        self.calls.append("tickers")
        failure = self._fail.get("tickers")
        if failure is not None:
            raise failure
        return dict(self._tickers)

    async def ladder(self, symbol: str, levels: int = 200) -> Ladder:
        self.calls.append(f"ladder:{symbol}:{levels}")
        failure = self._fail.get(symbol)
        if failure is not None:
            raise failure
        ladder = self._books.get(symbol)
        if ladder is None:
            raise _unknown_symbol(symbol)
        return ladder

    async def instruments(self) -> dict[str, Instrument]:
        self.calls.append("instruments")
        failure = self._fail.get("instruments")
        if failure is not None:
            raise failure
        return dict(self._instruments)

    async def aclose(self) -> None:
        self.closed = True


def _unknown_symbol(symbol: str):
    from mcp_batch_slippage.core import UpstreamError

    return UpstreamError("unknown_symbol", f"{symbol} is not listed: 10001: Not supported symbols")


def scenario_market(**overrides: Any) -> MarketData:
    """A market with one fake venue: BTC/USDT, a book too small, and a quiet pair."""
    defaults: dict[str, Any] = {
        "tickers": scenario_tickers(),
        "books": {
            "BTC/USDT": scenario_ladder(),
            "TINY/USDT": Ladder(
                symbol="TINY/USDT", bids=list(TINY_BIDS), asks=list(TINY_ASKS)
            ),
        },
        "instruments": {
            "BTC/USDT": make_instrument(),
            "TINY/USDT": make_instrument(
                "TINY/USDT",
                tick_size=0.0001,
                qty_step=1.0,
                min_qty=10.0,
                max_qty=100_000.0,
                max_market_qty=50_000.0,
                min_amount=5.0,
                max_amount=100_000.0,
            ),
            "QUIET/USDT": make_instrument("QUIET/USDT", qty_step=0.01, min_qty=1.0),
        },
    }
    defaults.update(overrides)
    return MarketData({"bybit": FakeVenue(**defaults)})


# --------------------------------------------------------------------------- #
# The recorded market
# --------------------------------------------------------------------------- #


def recorded() -> dict[str, dict[str, Any]]:
    """The recording table: ``{"path?query": {"status", "url", "body"}}``."""
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def replay(
    status: dict[str, int] | None = None,
    missing: int = 404,
) -> httpx.MockTransport:
    """Serve the recording; anything not recorded answers ``missing``.

    ``status`` overrides the reply code for chosen keys, so a test can ask what
    the adapter does with a 429 on the order book.
    """

    table = recorded()
    overrides = status or {}

    def handler(request: httpx.Request) -> httpx.Response:
        key = f"{request.url.path}?{request.url.query.decode()}"
        entry = table.get(key)
        if entry is None:
            return httpx.Response(
                missing,
                json={"retCode": -1, "retMsg": f"not recorded: {key}"},
            )
        code = overrides.get(key, int(entry.get("status") or 200))
        return httpx.Response(code, json=entry.get("body"))

    return httpx.MockTransport(handler)


def recorded_market(status: dict[str, int] | None = None) -> MarketData:
    """A market backed by the recording instead of the network."""
    return MarketData(build_venues(["bybit"], transport=replay(status)))


def live_market() -> MarketData:
    """The real venue. Only ``pytest -m live`` should build this."""
    return MarketData(build_venues(["bybit"]))


# --------------------------------------------------------------------------- #
# Talking to the server
# --------------------------------------------------------------------------- #


def json_round(value: Any) -> Any:
    """What a value becomes after a round trip through JSON, for exact asserts."""
    return json.loads(json.dumps(value))


def payload_of(result: Any) -> dict[str, Any]:
    """The dict a FastMCP tool call answered with."""
    if not result.content:
        return {}
    text = result.content[0].text
    try:
        return json.loads(text)
    except ValueError:  # pragma: no cover - a tool must always answer JSON
        raise AssertionError(f"tool answered non-JSON: {text!r}") from None


@asynccontextmanager
async def session(locale: str = "en", market: MarketData | None = None):
    """An in-process client connected to the server built around ``market``."""
    data = market if market is not None else scenario_market()
    server = build_server(Locale(locale), data)
    async with create_connected_server_and_client_session(server) as client:
        yield client


async def call(client: Any, name: str, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(name, arguments)
    return payload_of(result)


@asynccontextmanager
async def live_session(locale: str = "en"):
    """A session on the real venue, with a fresh client and a clean close.

    A fresh client per test is deliberate: an ``httpx`` pool is bound to the event
    loop that created it, so a client reused across tests would fail in whichever
    loop did not build it.
    """
    data = live_market()
    try:
        async with session(locale, data) as client:
            yield client
    finally:
        await data.aclose()


async def tool_specs(client: Any) -> dict[str, dict[str, Any]]:
    listing = await client.list_tools()
    return {tool.name: tool for tool in listing.tools}


def close_enough(actual: float, expected: float, tolerance: float = 1e-6) -> bool:
    return math.isclose(actual, expected, rel_tol=tolerance, abs_tol=tolerance)


def price_of(levels: Iterable[tuple[float, float]], quantity: float) -> float:
    """The VWAP of ``quantity`` base units taken from ``levels`` (test oracle)."""
    remaining = quantity
    spent = 0.0
    for price, size in levels:
        take = min(size, remaining)
        spent += take * price
        remaining -= take
        if remaining <= 0:
            break
    return spent / quantity if quantity else 0.0
