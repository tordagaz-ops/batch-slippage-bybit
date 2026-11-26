"""The venue layer: Bybit spot behind a ``venue`` parameter.

Why one venue and not ten
-------------------------
The product of this server is *Bybit's* order sizing: its depth cap of 200
levels, its per-pair lot filters, its ``minOrderAmt`` of 5 USDT and its split
between limit and market quantity ceilings. Those rules apiece *are* the answer,
so a generic "many venues" server would have to flatten them into something
weaker. One venue is modelled in full.

The tool contract, however, never says "bybit": every tool takes ``venue`` and
validates it against :data:`VENUE_NAMES`. Adding a second venue is one adapter
class plus one entry in that tuple, with no change to a single tool parameter or
response field. That keeps the portfolio rule — exchanges are a parameter, not a
repository — without pretending the first adapter is venue-neutral.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Sequence

from .books import BPS, Instrument, Ladder, base_asset, normalize_symbol, quote_symbol
from .core import HttpClient, TTLCache, UpstreamError

__all__ = [
    "DEFAULT_VENUE",
    "DEPTH_LIMIT",
    "GATHER_TIMEOUT",
    "LADDER_LEVELS",
    "MarketData",
    "Ticker",
    "VENUES",
    "VENUE_NAMES",
    "Venue",
    "build_venues",
]

VENUE_BYBIT = "bybit"
#: Registered venues. A second exchange is one class plus one name here.
VENUE_NAMES: tuple[str, ...] = (VENUE_BYBIT,)
DEFAULT_VENUE = VENUE_BYBIT

#: Bybit spot returns at most 200 levels per side, and asking for more is an error.
DEPTH_LIMIT = 200
LADDER_LEVELS = 200

TICKERS_TTL = 10.0
INSTRUMENTS_TTL = 600.0

#: One whole-batch budget rather than a per-call one: a batch of pairs must not
#: take longer just because it is a batch.
GATHER_TIMEOUT = 6.0
GATHER_CONCURRENCY = 4


@dataclass(frozen=True, slots=True)
class Ticker:
    """A last-traded summary. Good for ranking, not for pricing."""

    symbol: str
    venue_symbol: str
    bid: float | None
    ask: float | None
    last: float | None
    turnover_24h: float | None
    volume_24h: float | None
    ts_ms: int = 0

    @property
    def spread_bps(self) -> float | None:
        if not self.bid or not self.ask or self.ask <= 0 or self.bid <= 0:
            return None
        mid = (self.bid + self.ask) / 2.0
        return (self.ask - self.bid) / mid * BPS

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "venue_symbol": self.venue_symbol,
            "bid": self.bid,
            "ask": self.ask,
            "last": self.last,
            "spread_bps": round(self.spread_bps, 3) if self.spread_bps is not None else None,
            "turnover_24h": self.turnover_24h,
            "volume_24h": self.volume_24h,
        }


def _number(value: Any) -> float | None:
    """Parse a venue number, which is nearly always a string, into a float."""
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed == parsed else None  # reject NaN


class Venue:
    """What the rest of the server is allowed to ask a venue."""

    name: str = ""
    #: True when one call returns the whole market, so a scan needs no pagination.
    market_scan: bool = True
    docs: str = ""

    async def tickers(self) -> dict[str, Ticker]:  # pragma: no cover - interface
        raise NotImplementedError

    async def ladder(self, symbol: str, levels: int = LADDER_LEVELS) -> Ladder:  # pragma: no cover
        raise NotImplementedError

    async def instruments(self) -> dict[str, Instrument]:  # pragma: no cover
        raise NotImplementedError

    async def aclose(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    async def probe(self) -> int:
        """Round-trip latency of the cheapest call this venue has, in ms."""
        started = time.perf_counter()
        await self.tickers()
        return int((time.perf_counter() - started) * 1000)


class BybitSpot(Venue):
    """Bybit v5 spot: public endpoints only, no key required."""

    name = VENUE_BYBIT
    market_scan = True
    docs = "https://bybit-exchange.github.io/docs/v5/market/tickers"
    BASE_URL = "https://api.bybit.com"

    def __init__(self, *, transport: Any = None, timeout: float = 12.0) -> None:
        self._http = HttpClient(self.BASE_URL, timeout=timeout, transport=transport)
        self._cache = TTLCache(max_entries=512)
        self._levels = LADDER_LEVELS

    async def aclose(self) -> None:
        await self._http.aclose()

    # -- raw calls -------------------------------------------------------- #

    async def _get(self, path: str, params: dict[str, Any], *, symbol: str = "") -> dict[str, Any]:
        body = await self._http.get_json(path, params)
        if not isinstance(body, dict):
            raise UpstreamError("bad_payload", f"{path} did not return an object")
        code = body.get("retCode")
        if code in (0, "0", None):
            result = body.get("result")
            if not isinstance(result, dict):
                raise UpstreamError("bad_payload", f"{path} returned no result object")
            return result
        message = str(body.get("retMsg") or "").strip()
        text = f"{code}: {message}"
        lowered = message.lower()
        if str(code) == "10001" or "not supported symbol" in lowered or "symbol invalid" in lowered:
            raise UpstreamError("unknown_symbol", f"{symbol or 'pair'} is not listed: {text}")
        if str(code) in {"10006", "10018", "10016"} or "rate limit" in lowered:
            raise UpstreamError("upstream_unavailable", text, status=429, retriable=True)
        raise UpstreamError("upstream_rejected", text)

    # -- tickers ---------------------------------------------------------- #

    async def tickers(self) -> dict[str, Ticker]:
        async def load() -> dict[str, Ticker]:
            result = await self._get("/v5/market/tickers", {"category": "spot"})
            rows = result.get("list") or []
            out: dict[str, Ticker] = {}
            for row in rows:
                venue_symbol = str(row.get("symbol") or "")
                symbol = normalize_symbol(venue_symbol)
                if not symbol:
                    continue
                out[symbol] = Ticker(
                    symbol=symbol,
                    venue_symbol=venue_symbol,
                    bid=_number(row.get("bid1Price")),
                    ask=_number(row.get("ask1Price")),
                    last=_number(row.get("lastPrice")),
                    turnover_24h=_number(row.get("turnover24h")),
                    volume_24h=_number(row.get("volume24h")),
                )
            return out

        return await self._cache.get_or_set("tickers", TICKERS_TTL, load)

    # -- instruments ------------------------------------------------------ #

    async def instruments(self) -> dict[str, Instrument]:
        async def load() -> dict[str, Instrument]:
            result = await self._get(
                "/v5/market/instruments-info", {"category": "spot", "limit": 1000}
            )
            rows = result.get("list") or []
            out: dict[str, Instrument] = {}
            for row in rows:
                symbol = normalize_symbol(str(row.get("symbol") or ""))
                if not symbol:
                    continue
                lot = row.get("lotSizeFilter") or {}
                price_filter = row.get("priceFilter") or {}
                out[symbol] = Instrument(
                    symbol=symbol,
                    venue_symbol=str(row.get("symbol") or ""),
                    status=str(row.get("status") or ""),
                    tick_size=_number(price_filter.get("tickSize")) or 0.0,
                    qty_step=_number(lot.get("basePrecision")) or 0.0,
                    min_qty=_number(lot.get("minOrderQty")) or 0.0,
                    max_qty=_number(lot.get("maxOrderQty")) or 0.0,
                    min_amount=_number(lot.get("minOrderAmt")) or 0.0,
                    max_amount=_number(lot.get("maxOrderAmt")) or 0.0,
                    max_market_qty=_number(lot.get("maxMarketOrderQty")) or 0.0,
                )
            if not out:
                raise UpstreamError("bad_payload", "instruments-info returned no pairs")
            return out

        return await self._cache.get_or_set("instruments", INSTRUMENTS_TTL, load)

    # -- depth ------------------------------------------------------------ #

    async def ladder(self, symbol: str, levels: int = LADDER_LEVELS) -> Ladder:
        canonical = normalize_symbol(symbol)
        if not canonical:
            raise UpstreamError("invalid_symbol", f"{symbol!r} is not a pair")
        wanted = max(1, min(int(levels or LADDER_LEVELS), DEPTH_LIMIT))

        async def load() -> Ladder:
            venue_symbol = canonical.replace("/", "")
            result = await self._get(
                "/v5/market/orderbook",
                {"category": "spot", "symbol": venue_symbol, "limit": wanted},
                symbol=canonical,
            )
            bids = _levels_of(result.get("b"), reverse=True)
            asks = _levels_of(result.get("a"), reverse=False)
            if not bids and not asks:
                raise UpstreamError("no_data", f"{canonical} has an empty book")
            return Ladder(
                symbol=canonical,
                bids=bids,
                asks=asks,
                fetched_at_ms=int(_number(result.get("ts")) or 0),
            )

        return await self._cache.get_or_set(f"ladder:{canonical}:{wanted}", 2.0, load)


def _levels_of(rows: Any, *, reverse: bool) -> list[tuple[float, float]]:
    """Turn ``[["price", "size"], ...]`` into sorted ``(price, size)`` tuples."""
    out: list[tuple[float, float]] = []
    for row in rows or []:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        price = _number(row[0])
        size = _number(row[1])
        if price is None or size is None or price <= 0 or size <= 0:
            continue
        out.append((price, size))
    out.sort(key=lambda level: level[0], reverse=reverse)
    return out


def build_venues(names: Sequence[str] | None = None, *, transport: Any = None) -> dict[str, Venue]:
    """Instantiate the requested venues, in the caller's order."""
    wanted = [n for n in (names or VENUE_NAMES)]
    out: dict[str, Venue] = {}
    for name in wanted:
        key = str(name).strip().lower()
        if key == VENUE_BYBIT and key not in out:
            out[key] = BybitSpot(transport=transport)
    return out


VENUES: dict[str, Callable[..., Venue]] = {VENUE_BYBIT: BybitSpot}


class MarketData:
    """A thin façade over one venue: cached, concurrent, failure-tolerant."""

    def __init__(self, venues: dict[str, Venue] | None = None, *, venue: str = DEFAULT_VENUE) -> None:
        self._venues = venues or build_venues([venue])
        self.venue_name = next(iter(self._venues), venue)
        self.venue = self._venues[self.venue_name]

    async def aclose(self) -> None:
        for venue in self._venues.values():
            await venue.aclose()

    def registered(self) -> dict[str, Venue]:
        """The venues behind this façade, in registration order."""
        return dict(self._venues)

    async def tickers(self) -> dict[str, Ticker]:
        return await self.venue.tickers()

    async def instruments(self) -> dict[str, Instrument]:
        return await self.venue.instruments()

    async def _gather(
        self,
        symbols: Sequence[str],
        fetch: Callable[[str], Any],
    ) -> tuple[dict[str, Any], dict[str, tuple[str, str]]]:
        """Fetch each symbol concurrently; collect failures instead of raising."""
        semaphore = asyncio.Semaphore(GATHER_CONCURRENCY)

        async def one(symbol: str) -> tuple[str, Any, tuple[str, str] | None]:
            async with semaphore:
                try:
                    value = await asyncio.wait_for(fetch(symbol), GATHER_TIMEOUT)
                except UpstreamError as exc:
                    return symbol, None, (exc.code, exc.detail)
                except asyncio.TimeoutError:
                    return symbol, None, ("timeout", f"no answer within {GATHER_TIMEOUT:.0f}s")
            return symbol, value, None

        results = await asyncio.gather(*(one(symbol) for symbol in symbols))
        values: dict[str, Any] = {}
        failures: dict[str, tuple[str, str]] = {}
        for symbol, value, failure in results:
            if failure is not None:
                failures[symbol] = failure
            else:
                values[symbol] = value
        return values, failures

    async def ladders(
        self, symbols: Sequence[str], levels: int = LADDER_LEVELS
    ) -> tuple[dict[str, Ladder], dict[str, tuple[str, str]]]:
        return await self._gather(symbols, lambda symbol: self.venue.ladder(symbol, levels))

    async def instrument_map(
        self, symbols: Sequence[str]
    ) -> tuple[dict[str, Instrument], dict[str, tuple[str, str]]]:
        """Lot filters for ``symbols``; the whole table is one cached call."""
        try:
            table = await self.venue.instruments()
        except UpstreamError as exc:
            return {}, {symbol: (exc.code, exc.detail) for symbol in symbols}
        values: dict[str, Instrument] = {}
        failures: dict[str, tuple[str, str]] = {}
        for symbol in symbols:
            instrument = table.get(symbol)
            if instrument is None:
                failures[symbol] = ("unknown_symbol", f"{symbol} is not listed on {self.venue_name}")
            else:
                values[symbol] = instrument
        return values, failures

    async def turnover(self, symbol: str) -> float | None:
        ticker = (await self.venue.tickers()).get(symbol)
        return ticker.turnover_24h if ticker else None


def asset_pair(symbol: str) -> tuple[str, str]:
    """``BTCUSDT`` -> ``("BTC", "USDT")``, for message building."""
    canonical = normalize_symbol(symbol)
    return base_asset(canonical), quote_symbol(canonical)
