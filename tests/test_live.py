"""Live tests: the real Bybit spot API, no recordings.

Marked ``live`` and deselected by default (``pytest -m live`` runs only these).
They assert relationships and ranges rather than exact prices, because the market
moves between the call and the assertion: a ladder that cost 0.8 bps at noon is
not wrong at 3 bps in the evening, but a sell priced off the asks is wrong at any
hour.
"""

from __future__ import annotations

import pytest

from mcp_batch_slippage.books import normalize_symbol
from mcp_batch_slippage.venues import DEPTH_LIMIT

from .helpers import call, live_market, live_session

pytestmark = pytest.mark.live

PAIRS = ["BTC/USDT", "ETH/USDT", "SOL/USDT"]


def test_the_venue_lists_a_real_market():
    async def run():
        market = live_market()
        try:
            latency = await market.venue.probe()
            tickers = await market.tickers()
            instruments = await market.instruments()
        finally:
            await market.aclose()
        return latency, tickers, instruments

    import asyncio

    latency, tickers, instruments = asyncio.run(run())
    assert latency >= 0
    assert len(tickers) > 250, f"only {len(tickers)} pairs quoted"
    assert len(instruments) > 250, f"only {len(instruments)} pairs have filters"
    btc = instruments["BTC/USDT"]
    assert btc.status == "Trading"
    assert btc.min_amount == 5.0
    assert btc.qty_step > 0
    assert btc.tick_size > 0
    assert btc.max_market_qty > 0
    assert btc.max_market_qty <= btc.max_qty


async def test_list_venues_probes_the_real_venue():
    async with live_session() as client:
        payload = await call(client, "list_venues")
    probe = payload["venues"][0]["probe"]
    assert probe["ok"] is True
    assert probe["pairs"] > 250
    assert probe["instruments"] > 250
    assert probe["latency_ms"] < 10_000


async def test_list_instruments_finds_the_majors():
    async with live_session() as client:
        payload = await call(client, "list_instruments", search="BTC", limit=10)
    assert payload["total"] > 250
    assert payload["instruments"]
    assert any("BTC" in row["symbol"] for row in payload["instruments"])
    assert all(row["qty_step"] > 0 for row in payload["instruments"])
    assert all(row["min_amount"] >= 0 for row in payload["instruments"])


async def test_batch_prices_three_pairs_at_three_sizes():
    async with live_session() as client:
        payload = await call(
            client,
            "batch_slippage",
            symbols=PAIRS,
            sizes_usd=[1_000, 10_000, 100_000],
            fee_bps=10,
        )
    assert payload["pairs"] == 3
    assert payload["rows"] == 9
    assert payload["summary"]["rejected_rows"] == 0
    for row in payload["matrix"]:
        assert row["complete"] is True
        assert row["slippage_bps"] >= 0
        assert row["total_cost_bps"] == pytest.approx(row["slippage_bps"] + 10.0, abs=1e-2)
        assert row["filled_usd"] > 0
        assert row["quantity"] > 0


async def test_cost_grows_with_size_on_a_real_book():
    async with live_session() as client:
        payload = await call(
            client, "batch_slippage", symbols=["BTC/USDT"], sizes_usd=[1_000, 100_000, 1_000_000]
        )
    costs = [row["slippage_bps"] for row in payload["matrix"]]
    assert costs == sorted(costs), f"slippage fell as the size grew: {costs}"
    assert costs[-1] >= costs[0]


async def test_batch_reports_an_unlisted_pair_without_losing_the_others():
    async with live_session() as client:
        payload = await call(
            client, "batch_slippage", symbols=["BTC/USDT", "ZZZZ/USDT"], sizes_usd=[1_000]
        )
    assert payload["pairs"] == 1
    assert payload["rows"] == 1
    assert "ZZZZ/USDT" in payload["unavailable"]
    assert payload["partial_note"]


async def test_plan_slices_covers_a_large_order():
    async with live_session() as client:
        payload = await call(
            client, "plan_slices", symbol="BTC/USDT", target_usd=500_000, budget_bps=20, max_slices=5
        )
    assert payload["orders_planned"] >= 1
    assert payload["capacity_usd"] >= 0
    assert payload["slices"]
    assert payload["covered_usd"] > 0
    assert payload["slices"][0]["start_usd"] == 0.0
    for previous, current in zip(payload["slices"], payload["slices"][1:]):
        assert current["start_usd"] == pytest.approx(previous["end_usd"], abs=1e-6)
    assert payload["depth_levels"]["bids"] > 0
    assert payload["depth_levels"]["asks"] > 0


async def test_check_order_accepts_a_small_real_order():
    async with live_session() as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=0.001)
    assert payload["accepted"] is True
    assert payload["price_source"] in {"ask", "mid"}
    assert payload["price"] > 0
    assert payload["notional_usd"] > 5.0
    assert payload["rules"]["min_amount"] == 5.0


async def test_check_order_rejects_a_dust_order():
    async with live_session() as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=0.0000001)
    assert payload["accepted"] is False
    assert payload["reject"] in {"zero_qty", "below_min_qty", "below_min_amount"}
    assert payload["hint"]


async def test_a_real_book_has_a_tight_btc_spread():
    async with live_session() as client:
        payload = await call(client, "plan_slices", symbol="BTC/USDT", target_usd=10_000)
    assert 0 <= payload["spread_bps"] < 100, payload["spread_bps"]
    assert payload["depth_levels"]["bids"] == DEPTH_LIMIT
    assert payload["depth_levels"]["asks"] == DEPTH_LIMIT


async def test_symbol_spellings_reach_the_same_book():
    async with live_session() as client:
        first = await call(client, "batch_slippage", symbols=["btcusdt"], sizes_usd=[1_000])
        second = await call(client, "batch_slippage", symbols=["BTC/USDT"], sizes_usd=[1_000])
    assert first["matrix"][0]["symbol"] == "BTC/USDT"
    assert second["matrix"][0]["symbol"] == "BTC/USDT"
    assert normalize_symbol("btcusdt") == "BTC/USDT"


async def test_russian_answers_survive_a_live_call():
    async with live_session("ru") as client:
        payload = await call(client, "batch_slippage", symbols=["BTC/USDT"], sizes_usd=[1_000])
    assert "Комиссия" in payload["fee_note"]
    assert payload["rows"] == 1
