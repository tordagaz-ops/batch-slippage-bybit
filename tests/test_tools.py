"""Tool-level tests: what a client sees when it calls each tool.

These run in-process through the SDK's in-memory transport, so they exercise the
registered tool, its schema, the validators and the payload shape — everything
except the process boundary, which ``test_e2e.py`` covers.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from mcp_batch_slippage.core import UpstreamError
from mcp_batch_slippage.server import MAX_SIZES, MAX_SYMBOLS
from mcp_batch_slippage.venues import MarketData

from .helpers import (
    FakeVenue,
    call,
    make_instrument,
    recorded_market,
    scenario_ladder,
    scenario_market,
    session,
    tool_specs,
)

TOOL_NAMES = ["batch_slippage", "check_order", "list_instruments", "list_venues", "plan_slices"]


def json_safe(payload) -> bool:
    """No NaN, no inf, no ties to the event loop: a payload a client can keep."""
    return json.loads(json.dumps(payload, allow_nan=False)) == json.loads(json.dumps(payload))


# --------------------------------------------------------------------------- #
# The registered tools
# --------------------------------------------------------------------------- #


async def test_all_five_tools_are_registered():
    async with session() as client:
        specs = await tool_specs(client)
    assert sorted(specs) == TOOL_NAMES


async def test_every_tool_is_marked_read_only():
    async with session() as client:
        specs = await tool_specs(client)
    assert len(specs) == 5
    for name, spec in specs.items():
        assert spec.annotations.readOnlyHint is True, name
        assert spec.annotations.openWorldHint is True, name
        assert spec.description, name
        assert spec.title, name


async def test_every_tool_documents_its_parameters():
    async with session() as client:
        specs = await tool_specs(client)
    for name, spec in specs.items():
        for parameter in spec.inputSchema.get("properties", {}).values():
            assert parameter.get("description"), name
            assert len(parameter["description"]) > 15


async def test_titles_switch_with_the_locale():
    async with session("ru") as client:
        specs = await tool_specs(client)
    assert specs["batch_slippage"].title == "Расчёт множества пар за раз"
    assert "дочерние" in specs["plan_slices"].description


# --------------------------------------------------------------------------- #
# batch_slippage
# --------------------------------------------------------------------------- #


async def test_batch_prices_every_pair_at_every_size():
    async with session() as client:
        payload = await call(
            client,
            "batch_slippage",
            symbols=["BTC/USDT", "TINY/USDT"],
            sizes_usd=[1_000, 50_000],
        )
    assert payload["pairs"] == 2
    assert payload["rows"] == 4
    assert [row["symbol"] for row in payload["matrix"]] == [
        "BTC/USDT",
        "BTC/USDT",
        "TINY/USDT",
        "TINY/USDT",
    ]
    assert [row["requested_usd"] for row in payload["matrix"]] == [1_000, 50_000, 1_000, 50_000]
    assert payload["fee_bps"] == 10.0
    assert payload["fee_bps_round_trip"] == 20.0
    assert json_safe(payload)


async def test_batch_cost_is_slippage_plus_one_side_of_fees():
    async with session() as client:
        payload = await call(client, "batch_slippage", symbols=["BTC/USDT"], sizes_usd=[1_000])
    row = payload["matrix"][0]
    # One level, five dollars above the mid: 5 / 60 000 = 0.83 bps. The payload
    # rounds to three decimals, so compare at that resolution.
    assert row["slippage_bps"] == pytest.approx(5 / 60_000 * 10_000, abs=1e-3)
    assert row["total_cost_bps"] == pytest.approx(row["slippage_bps"] + 10.0)
    assert row["fee_usd"] == pytest.approx(row["filled_usd"] * 10 / 10_000, abs=0.01)


async def test_batch_averages_the_levels_it_ate():
    async with session() as client:
        payload = await call(client, "batch_slippage", symbols=["BTC/USDT"], sizes_usd=[130_000])
    row = payload["matrix"][0]
    quantity = 2.0 + (130_000 - 120_010) / 60_010.0
    assert row["vwap"] == pytest.approx(130_000 / quantity)
    assert row["levels_used"] == 2
    assert row["complete"] is True


async def test_batch_reports_a_book_too_small_for_the_size():
    async with session() as client:
        payload = await call(client, "batch_slippage", symbols=["TINY/USDT"], sizes_usd=[1_000])
    row = payload["matrix"][0]
    assert row["complete"] is False
    assert row["filled_usd"] == pytest.approx(100.0)
    assert row["filled_usd"] < row["requested_usd"]


async def test_batch_applies_lot_filters_per_row():
    async with session() as client:
        payload = await call(
            client, "batch_slippage", symbols=["BTC/USDT"], sizes_usd=[1, 4, 1_000]
        )
    too_small, too_cheap, fine = payload["matrix"]
    # One dollar is 0.000016 BTC, under the 0.000048 quantity floor; four dollars
    # clears that floor but is still short of the five dollar value floor.
    assert too_small["reject"] == "below_min_qty"
    assert too_cheap["reject"] == "below_min_amount"
    assert too_small["hint"] and too_cheap["hint"]
    assert fine["reject"] is None
    assert payload["summary"]["rejected_rows"] == 2


async def test_batch_accepts_a_comma_separated_string():
    async with session() as client:
        payload = await call(client, "batch_slippage", symbols="BTC/USDT, TINY/USDT", sizes_usd="1000, 5000")
    assert payload["pairs"] == 2
    assert payload["sizes_usd"] == [1_000.0, 5_000.0]


async def test_batch_accepts_one_bare_size():
    async with session() as client:
        payload = await call(client, "batch_slippage", symbols=["BTC/USDT"], sizes_usd=2_500)
    assert payload["sizes_usd"] == [2_500.0]


async def test_batch_defaults_to_one_row_at_ten_thousand():
    async with session() as client:
        payload = await call(client, "batch_slippage", symbols=["BTC/USDT"])
    assert payload["sizes_usd"] == [10_000.0]
    assert payload["rows"] == 1


async def test_batch_keeps_the_caller_order_and_drops_repeats():
    async with session() as client:
        payload = await call(
            client, "batch_slippage", symbols=["TINY/USDT", "BTC/USDT", "BTCUSDT"], sizes_usd=[100]
        )
    assert [row["symbol"] for row in payload["matrix"]] == ["TINY/USDT", "BTC/USDT"]


async def test_batch_reports_a_pair_without_a_book_as_unavailable():
    async with session() as client:
        payload = await call(
            client, "batch_slippage", symbols=["BTC/USDT", "QUIET/USDT"], sizes_usd=[1_000]
        )
    assert payload["pairs"] == 1
    assert "QUIET/USDT" in payload["unavailable"]
    assert payload["unavailable"]["QUIET/USDT"]["error"] == "unknown_symbol"
    assert "QUIET/USDT" in payload["partial_note"]


async def test_batch_survives_a_slow_pair():
    market = MarketData(
        {
            "bybit": FakeVenue(
                fail={"TINY/USDT": UpstreamError("timeout", "no answer in 6s")},
            )
        }
    )
    async with session(market=market) as client:
        payload = await call(client, "batch_slippage", symbols=["BTC/USDT", "TINY/USDT"], sizes_usd=[100])
    assert payload["pairs"] == 1
    assert payload["unavailable"]["TINY/USDT"]["error"] == "timeout"
    assert payload["rows"] == 1


async def test_batch_with_no_readable_pair_answers_no_data():
    market = MarketData({"bybit": FakeVenue(fail={"BTC/USDT": UpstreamError("timeout", "slow")})})
    async with session(market=market) as client:
        payload = await call(client, "batch_slippage", symbols=["BTC/USDT"], sizes_usd=[100])
    assert payload["error"] == "no_data"
    assert payload["unavailable"]["BTC/USDT"]["error"] == "timeout"


async def test_batch_with_every_pair_unlisted_answers_unknown_symbol():
    async with session() as client:
        payload = await call(client, "batch_slippage", symbols=["NOPE/USDT"], sizes_usd=[100])
    assert payload["error"] == "unknown_symbol"
    assert "NOPE/USDT" in payload["message"]


@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        ({"symbols": [], "sizes_usd": [100]}, "empty_symbols"),
        ({"symbols": ["not a pair at all"], "sizes_usd": [100]}, "invalid_symbol"),
        ({"symbols": ["BTC/USDT"], "sizes_usd": []}, "empty_sizes"),
        ({"symbols": ["BTC/USDT"], "sizes_usd": [0]}, "bad_size"),
        ({"symbols": ["BTC/USDT"], "sizes_usd": [-5]}, "invalid_limit"),
        ({"symbols": ["BTC/USDT"], "sizes_usd": ["abc"]}, "invalid_number"),
        ({"symbols": ["BTC/USDT"], "sizes_usd": [100], "side": "hold"}, "bad_side"),
        ({"symbols": ["BTC/USDT"], "sizes_usd": [100], "venue": "binance"}, "unknown_venue"),
        ({"symbols": ["BTC/USDT"], "sizes_usd": [100], "levels": 5}, "invalid_limit"),
        ({"symbols": ["BTC/USDT"], "sizes_usd": [100], "levels": 5_000}, "invalid_limit"),
        ({"symbols": ["BTC/USDT"], "sizes_usd": [100], "fee_bps": -1}, "invalid_limit"),
    ],
)
async def test_batch_rejects_a_bad_caller(arguments, code):
    async with session() as client:
        payload = await call(client, "batch_slippage", **arguments)
    assert payload["error"] == code
    assert payload["message"]


async def test_batch_limits_the_grid_size():
    async with session() as client:
        too_many_pairs = await call(
            client,
            "batch_slippage",
            symbols=[f"P{i}/USDT" for i in range(MAX_SYMBOLS + 1)],
            sizes_usd=[100],
        )
        too_many_sizes = await call(
            client,
            "batch_slippage",
            symbols=["BTC/USDT"],
            sizes_usd=list(range(1, MAX_SIZES + 2)),
        )
    assert too_many_pairs["error"] == "too_many_symbols"
    assert too_many_pairs["message"]
    assert too_many_sizes["error"] == "too_many_sizes"


async def test_batch_answers_in_the_callers_language():
    async with session("es") as client:
        payload = await call(client, "batch_slippage", symbols=["BTC/USDT"], sizes_usd=[1_000])
    assert "comision" in payload["fee_note"].lower()
    assert "ticker" in payload["warnings"][0].lower()


async def test_batch_works_against_the_recording():
    async with session(market=recorded_market()) as client:
        payload = await call(
            client, "batch_slippage", symbols=["BTC/USDT", "ETH/USDT"], sizes_usd=[1_000, 10_000]
        )
    assert payload["pairs"] == 2
    assert payload["rows"] == 4
    assert all(row["slippage_bps"] >= 0 for row in payload["matrix"])
    assert json_safe(payload)


# --------------------------------------------------------------------------- #
# plan_slices
# --------------------------------------------------------------------------- #


async def test_plan_covers_the_target_in_child_orders():
    async with session() as client:
        payload = await call(client, "plan_slices", symbol="BTC/USDT", target_usd=300_000, max_slices=3)
    assert payload["orders_planned"] == 3
    assert payload["covered_usd"] == pytest.approx(300_000)
    assert payload["truncated"] is False
    assert [item["size_usd"] for item in payload["slices"]] == [100_000.0, 100_000.0, 100_000.0]
    assert payload["notes"]


async def test_plan_children_continue_where_the_last_ended():
    async with session() as client:
        payload = await call(client, "plan_slices", symbol="BTC/USDT", target_usd=300_000, max_slices=3)
    slices = payload["slices"]
    assert slices[0]["start_usd"] == 0.0
    for previous, current in zip(slices, slices[1:]):
        assert current["start_usd"] == pytest.approx(previous["end_usd"])


async def test_plan_marks_the_child_that_leaves_the_budget():
    async with session() as client:
        payload = await call(
            client, "plan_slices", symbol="BTC/USDT", target_usd=600_000, max_slices=3, budget_bps=5
        )
    assert payload["slices"][0]["within_budget"] is True
    assert payload["slices"][-1]["within_budget"] is False
    assert any("budget" in warning for warning in payload["warnings"])


async def test_plan_says_when_the_book_runs_out():
    async with session() as client:
        payload = await call(client, "plan_slices", symbol="BTC/USDT", target_usd=5_000_000, max_slices=8)
    assert payload["truncated"] is True
    assert payload["covered_usd"] < payload["target_usd"]
    assert any("of 5,000,000" in warning for warning in payload["warnings"])


async def test_plan_reports_the_size_that_fits_the_budget():
    async with session() as client:
        payload = await call(client, "plan_slices", symbol="BTC/USDT", target_usd=100_000, budget_bps=1)
    assert payload["capacity_usd"] == pytest.approx(120_010.0)


async def test_plan_warns_when_nothing_fits_the_budget():
    async with session() as client:
        payload = await call(client, "plan_slices", symbol="BTC/USDT", target_usd=10_000, budget_bps=0.1)
    assert payload["capacity_usd"] == 0
    assert any("bps" in warning for warning in payload["warnings"])


async def test_plan_respects_an_explicit_child_size():
    async with session() as client:
        payload = await call(
            client, "plan_slices", symbol="BTC/USDT", target_usd=100_000, size_usd=25_000, max_slices=8
        )
    assert payload["orders_planned"] == 4
    assert [item["size_usd"] for item in payload["slices"]] == [25_000.0] * 4


async def test_plan_caps_a_child_at_the_market_ceiling():
    instruments = {
        "BTC/USDT": make_instrument(max_market_qty=0.001),
        "TINY/USDT": make_instrument("TINY/USDT"),
        "QUIET/USDT": make_instrument("QUIET/USDT"),
    }
    async with session(market=scenario_market(instruments=instruments)) as client:
        payload = await call(client, "plan_slices", symbol="BTC/USDT", target_usd=300_000, max_slices=2)
    assert payload["truncated"] is True
    assert all(item["size_usd"] <= 60.0 + 1e-6 for item in payload["slices"])
    assert any("market order" in warning for warning in payload["warnings"])


async def test_plan_rejects_a_bad_target():
    async with session() as client:
        zero = await call(client, "plan_slices", symbol="BTC/USDT", target_usd=0)
        negative = await call(client, "plan_slices", symbol="BTC/USDT", target_usd=-5)
    assert zero["error"] == "bad_size"
    assert negative["error"] == "invalid_limit"


async def test_plan_rejects_a_bad_slice_count():
    async with session() as client:
        low = await call(client, "plan_slices", symbol="BTC/USDT", max_slices=0)
        high = await call(client, "plan_slices", symbol="BTC/USDT", max_slices=99)
    assert low["error"] == "invalid_limit"
    assert high["error"] == "invalid_limit"


async def test_plan_of_an_unlisted_pair_answers_unknown_symbol():
    async with session() as client:
        payload = await call(client, "plan_slices", symbol="NOPE/USDT", target_usd=1_000)
    assert payload["error"] == "unknown_symbol"


async def test_plan_on_the_recording_is_json_safe():
    async with session(market=recorded_market()) as client:
        payload = await call(client, "plan_slices", symbol="BTC/USDT", target_usd=50_000, max_slices=4)
    assert payload["orders_planned"] >= 1
    assert json_safe(payload)


# --------------------------------------------------------------------------- #
# check_order
# --------------------------------------------------------------------------- #


async def test_check_accepts_a_normal_market_order():
    async with session() as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=0.01)
    assert payload["accepted"] is True
    assert payload["reject"] is None
    assert payload["price_source"] == "ask"
    assert payload["price"] == 60_005.0
    assert payload["notional_usd"] == pytest.approx(0.01 * 60_005.0)


async def test_check_uses_the_bid_for_a_sell():
    async with session() as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=0.01, side="sell")
    assert payload["price"] == 59_995.0
    assert payload["price_source"] == "bid"


async def test_check_uses_the_mid_for_a_limit_order():
    async with session() as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=0.01, order_type="limit")
    assert payload["price"] == 60_000.0
    assert payload["price_source"] == "mid"


async def test_check_honours_a_price_the_caller_supplied():
    async with session() as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=0.01, price=55_000)
    assert payload["price"] == 55_000.0
    assert payload["price_source"] == "caller"


async def test_check_rounds_down_to_the_lot_step():
    async with session() as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=0.0166659)
    assert payload["quantity"] == 0.016665
    assert payload["quantity_rounded"] is True
    assert payload["requested_quantity"] == 0.0166659
    assert any("lot step" in note for note in payload["notes"])


async def test_check_rejects_an_order_below_the_value_floor():
    async with session() as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=0.00007)
    assert payload["accepted"] is False
    assert payload["reject"] == "below_min_amount"
    assert "5 USDT" in payload["hint"]


async def test_check_rejects_an_order_above_the_market_ceiling():
    async with session() as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=125)
    assert payload["accepted"] is False
    assert payload["reject"] == "above_max_qty"
    assert "120" in payload["hint"]


async def test_check_allows_the_same_size_as_a_limit_order():
    async with session() as client:
        payload = await call(
            client, "check_order", symbol="BTC/USDT", quantity=125, order_type="limit"
        )
    assert payload["accepted"] is True


async def test_check_reports_the_smallest_order_the_venue_takes():
    async with session() as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=0.001)
    assert any("5 USDT" in note for note in payload["notes"])


async def test_check_rejects_a_zero_quantity():
    async with session() as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=0)
    assert payload["error"] == "bad_size"


async def test_check_rejects_an_unknown_order_type():
    async with session() as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=1, order_type="iceberg")
    assert payload["error"] == "invalid_order_type"
    assert "market" in payload["message"]


async def test_check_of_a_pair_without_filters():
    async with session() as client:
        payload = await call(client, "check_order", symbol="GHOST/USDT", quantity=1)
    assert payload["error"] in {"no_instrument", "unknown_symbol"}


async def test_check_answers_in_the_callers_language():
    async with session("ru") as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=0.00007)
    assert payload["accepted"] is False
    assert "USDT" in payload["hint"]
    assert "меньше" in payload["hint"]


async def test_check_works_against_the_recording():
    async with session(market=recorded_market()) as client:
        payload = await call(client, "check_order", symbol="BTC/USDT", quantity=0.05)
    assert payload["accepted"] is True
    assert payload["rules"]["min_amount"] > 0
    assert json_safe(payload)


# --------------------------------------------------------------------------- #
# list_instruments
# --------------------------------------------------------------------------- #


async def test_list_returns_the_pairs_with_their_filters():
    async with session() as client:
        payload = await call(client, "list_instruments")
    assert payload["total"] == 3
    assert payload["matched"] == 3
    assert {row["symbol"] for row in payload["instruments"]} == {"BTC/USDT", "TINY/USDT", "QUIET/USDT"}
    btc = next(row for row in payload["instruments"] if row["symbol"] == "BTC/USDT")
    assert btc["min_amount"] == 5.0
    assert btc["qty_step"] == 0.000001
    assert btc["turnover_24h"] == 1_500_000_000.0


async def test_list_sorts_by_turnover_by_default():
    async with session() as client:
        payload = await call(client, "list_instruments")
    assert [row["symbol"] for row in payload["instruments"]] == ["BTC/USDT", "TINY/USDT", "QUIET/USDT"]


async def test_list_can_sort_by_symbol():
    async with session() as client:
        payload = await call(client, "list_instruments", sort="symbol")
    assert [row["symbol"] for row in payload["instruments"]] == sorted(
        row["symbol"] for row in payload["instruments"]
    )


async def test_list_can_sort_by_spread():
    async with session() as client:
        payload = await call(client, "list_instruments", sort="slippage")
    spreads = [row["spread_bps"] for row in payload["instruments"]]
    assert spreads == sorted(spreads)
    assert payload["instruments"][0]["symbol"] == "BTC/USDT"


async def test_list_filters_by_name():
    async with session() as client:
        payload = await call(client, "list_instruments", search="tiny")
    assert [row["symbol"] for row in payload["instruments"]] == ["TINY/USDT"]


async def test_list_filters_by_turnover():
    async with session() as client:
        payload = await call(client, "list_instruments", min_turnover_24h=1_000_000)
    assert [row["symbol"] for row in payload["instruments"]] == ["BTC/USDT"]


async def test_list_limits_rows_without_hiding_the_total():
    async with session() as client:
        payload = await call(client, "list_instruments", limit=1)
    assert len(payload["instruments"]) == 1
    assert payload["matched"] == 3


async def test_list_says_so_when_nothing_matches():
    async with session() as client:
        payload = await call(client, "list_instruments", search="ZZZZ")
    assert payload["matched"] == 0
    assert payload["instruments"] == []
    assert payload["notes"]


@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        ({"limit": 0}, "invalid_limit"),
        ({"limit": 101}, "invalid_limit"),
        ({"sort": "junk"}, "invalid_sort"),
        ({"min_turnover_24h": -1}, "invalid_limit"),
        ({"min_turnover_24h": "lots"}, "invalid_number"),
    ],
)
async def test_list_rejects_a_bad_caller(arguments, code):
    async with session() as client:
        payload = await call(client, "list_instruments", **arguments)
    assert payload["error"] == code


async def test_list_still_answers_when_tickers_fail():
    market = MarketData(
        {"bybit": FakeVenue(fail={"tickers": UpstreamError("timeout", "slow tickers")})}
    )
    async with session(market=market) as client:
        payload = await call(client, "list_instruments")
    assert payload["matched"] == 1
    assert payload["instruments"][0]["turnover_24h"] is None
    assert payload["unavailable"]["tickers"]["error"] == "timeout"


async def test_list_works_against_the_recording():
    async with session(market=recorded_market()) as client:
        payload = await call(client, "list_instruments", limit=3)
    assert payload["total"] == 6
    assert len(payload["instruments"]) == 3
    assert all(row["qty_step"] > 0 for row in payload["instruments"])
    assert json_safe(payload)


# --------------------------------------------------------------------------- #
# list_venues
# --------------------------------------------------------------------------- #


async def test_list_venues_without_a_probe_is_offline():
    async with session() as client:
        payload = await call(client, "list_venues", probe=False)
    assert payload["count"] == 1
    assert payload["default"] == "bybit"
    row = payload["venues"][0]
    assert row["name"] == "bybit"
    assert row["whole_market_scan"] is True
    assert "probe" not in row


async def test_list_venues_probes_by_default():
    async with session() as client:
        payload = await call(client, "list_venues")
    probe = payload["venues"][0]["probe"]
    assert probe["ok"] is True
    assert probe["pairs"] == 3
    assert probe["instruments"] == 3
    assert probe["latency_ms"] >= 0


async def test_list_venues_reports_a_broken_venue_without_raising():
    market = MarketData(
        {"bybit": FakeVenue(fail={"tickers": UpstreamError("upstream_unavailable", "down")})}
    )
    async with session(market=market) as client:
        payload = await call(client, "list_venues")
    probe = payload["venues"][0]["probe"]
    assert probe["ok"] is False
    assert probe["error"] == "upstream_unavailable"


async def test_list_venues_rejects_a_junk_flag():
    async with session() as client:
        payload = await call(client, "list_venues", probe="maybe")
    assert payload["error"] == "invalid_number"


async def test_list_venues_works_against_the_recording():
    async with session(market=recorded_market()) as client:
        payload = await call(client, "list_venues")
    probe = payload["venues"][0]["probe"]
    assert probe["ok"] is True
    assert probe["pairs"] == 6


# --------------------------------------------------------------------------- #
# Concurrency
# --------------------------------------------------------------------------- #


async def test_a_batch_does_not_serialise_into_a_timeout():
    """Four pairs must not cost four times one pair: the façade gathers them."""
    import time

    class SlowVenue(FakeVenue):
        async def ladder(self, symbol: str, levels: int = 200):
            await asyncio.sleep(0.05)
            return scenario_ladder(symbol)

        async def instruments(self):
            return {
                symbol: make_instrument(symbol)
                for symbol in ("BTC/USDT", "TINY/USDT", "QUIET/USDT", "SLOW/USDT")
            }

    market = MarketData({"bybit": SlowVenue()})
    async with session(market=market) as client:
        started = time.perf_counter()
        await call(
            client,
            "batch_slippage",
            symbols=["BTC/USDT", "TINY/USDT", "QUIET/USDT", "SLOW/USDT"],
            sizes_usd=[100],
        )
        elapsed = time.perf_counter() - started
    assert elapsed < 0.2, f"four 50 ms books should overlap, took {elapsed:.3f}s"
