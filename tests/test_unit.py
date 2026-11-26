"""Unit tests: the arithmetic, the venue adapter, and the catalogue.

Nothing here touches the network. The book arithmetic uses the hand-made ladder
whose mid is exactly 60 000, so every expected number below can be checked by
hand; the adapter tests replay the recording in ``tests/fixtures/venues.json``.
"""

from __future__ import annotations

import json

import httpx
import pytest

from mcp_batch_slippage import books
from mcp_batch_slippage.core import TTLCache, UpstreamError, clamp, fmt_pct, ms_to_iso, round_or_none
from mcp_batch_slippage.i18n import DEFAULT_LOCALE, MESSAGES, SUPPORTED_LOCALES, Locale, detect_locale
from mcp_batch_slippage.server import FAILURE_CODES, INPUT_CODES, build_server
from mcp_batch_slippage.venues import (
    DEPTH_LIMIT,
    VENUE_NAMES,
    BybitSpot,
    MarketData,
    build_venues,
)

from .helpers import (
    RECORDED_DEPTH,
    RECORDED_PAIRS,
    SCENARIO_BOOK_USD,
    SCENARIO_MID,
    FakeVenue,
    make_instrument,
    recorded,
    recorded_market,
    replay,
    scenario_ladder,
    scenario_market,
)

BPS = 10_000.0


# --------------------------------------------------------------------------- #
# Symbols
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("BTC/USDT", "BTC/USDT"),
        ("btc/usdt", "BTC/USDT"),
        ("BTCUSDT", "BTC/USDT"),
        ("btc-usdt", "BTC/USDT"),
        ("BTC_USDT", "BTC/USDT"),
        (" btc/usdt ", "BTC/USDT"),
        ("ETH/USDT", "ETH/USDT"),
        ("PEPE1000/USDT", "PEPE1000/USDT"),
    ],
)
def test_normalize_symbol_accepts_every_spelling(raw, expected):
    assert books.normalize_symbol(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", None, 123, "BTC", "USDT", None])
def test_normalize_symbol_rejects_nonsense(raw):
    assert books.normalize_symbol(raw) is None


def test_symbol_parts():
    assert books.split_symbol("BTC/USDT") == ("BTC", "USDT")
    assert books.venue_symbol("BTC/USDT") == "BTCUSDT"
    assert books.quote_symbol("BTC/USDT") == "USDT"
    assert books.base_asset("BTC/USDT") == "BTC"


# --------------------------------------------------------------------------- #
# Ladder
# --------------------------------------------------------------------------- #


def test_ladder_mid_and_spread_are_exact():
    ladder = scenario_ladder()
    assert ladder.best_bid == 59_995.0
    assert ladder.best_ask == 60_005.0
    assert ladder.mid == SCENARIO_MID
    # 10 USD wide on a 60 000 mid: 10 / 60 000 * 10 000 = 1.6666… bps
    assert ladder.spread_bps == pytest.approx(10 / 60_000 * BPS)


def test_ladder_levels_follow_the_side():
    ladder = scenario_ladder()
    assert ladder.levels("buy") == list(books.Ladder(symbol="BTC/USDT", bids=[], asks=list(ladder.asks)).asks)
    assert ladder.levels("buy")[0] == (60_005.0, 2.0)
    assert ladder.levels("sell")[0] == (59_995.0, 2.0)


@pytest.mark.parametrize("side", ["", "BUY", "selll", None, "both"])
def test_ladder_refuses_an_unknown_side(side):
    with pytest.raises(ValueError):
        scenario_ladder().levels(side)


def test_ladder_as_dict_is_json_safe():
    payload = scenario_ladder().as_dict(1)
    assert payload["symbol"] == "BTC/USDT"
    assert payload["levels"] == {"bids": 3, "asks": 3}
    assert payload["top_bids"] == [[59_995.0, 2.0]]
    assert payload["top_asks"] == [[60_005.0, 2.0]]
    json.dumps(payload)


def test_ladder_without_depth_has_no_mid():
    empty = books.Ladder(symbol="X/USDT", bids=[], asks=[])
    assert empty.best_bid is None
    assert empty.best_ask is None
    assert empty.mid is None
    assert empty.spread_bps is None


def test_one_sided_book_has_no_mid():
    # Without both sides there is no mid to measure slippage against, so the
    # server reports the pair as having no usable book rather than inventing one.
    ladder = books.Ladder(symbol="X/USDT", bids=[], asks=[(2.0, 1.0)])
    assert ladder.best_ask == 2.0
    assert ladder.best_bid is None
    assert ladder.mid is None
    assert ladder.spread_bps is None


# --------------------------------------------------------------------------- #
# Walking the book
# --------------------------------------------------------------------------- #


def test_walk_one_level_is_exact():
    fill = books.walk(scenario_ladder().asks, 1_000.0)
    assert fill.spent_usd == 1_000.0
    assert fill.vwap == 60_005.0
    assert fill.quantity == pytest.approx(1_000 / 60_005)
    assert fill.levels_used == 1
    assert fill.complete is True
    assert fill.worst_price == 60_005.0
    assert fill.shortfall_usd == 0.0


def test_walk_two_levels_averages_them():
    fill = books.walk(scenario_ladder().asks, 130_000.0)
    first, second = 120_010.0, 130_000.0 - 120_010.0
    quantity = 2.0 + second / 60_010.0
    assert fill.spent_usd == 130_000.0
    assert fill.quantity == pytest.approx(quantity)
    assert fill.vwap == pytest.approx(130_000.0 / quantity)
    assert fill.levels_used == 2
    assert fill.worst_price == 60_010.0


def test_walk_past_the_book_is_incomplete():
    fill = books.walk(scenario_ladder().asks, 1e9)
    assert fill.spent_usd == pytest.approx(SCENARIO_BOOK_USD)
    assert fill.quantity == pytest.approx(10.0)
    assert fill.complete is False
    assert fill.shortfall_usd == pytest.approx(1e9 - SCENARIO_BOOK_USD)
    assert fill.levels_used == 3


def test_walk_sell_eats_bids_front_to_back():
    fill = books.walk(scenario_ladder().bids, 1_000.0)
    assert fill.vwap == 59_995.0
    assert fill.worst_price == 59_995.0


def test_walk_of_nothing_is_empty():
    fill = books.walk(scenario_ladder().asks, 0.0)
    assert fill.spent_usd == 0.0
    assert fill.vwap is None
    assert fill.levels_used == 0
    # Nothing was asked for and nothing was left unfilled.
    assert fill.complete is True


def test_walk_segment_skips_what_came_before():
    fill = books.walk_segment(scenario_ladder().asks, 120_010.0, 1_000.0)
    assert fill.vwap == 60_010.0
    assert fill.complete is True


def test_walk_segment_offset_beyond_first_level():
    fill = books.walk_segment(scenario_ladder().asks, 0.0, 100_000.0)
    assert fill.vwap == 60_005.0
    fill = books.walk_segment(scenario_ladder().asks, 100_000.0, 100_000.0)
    # 20 010 USD left on the first level, the rest on the second.
    expected_qty = 20_010 / 60_005.0 + 79_990 / 60_010.0
    assert fill.quantity == pytest.approx(expected_qty)
    assert fill.vwap == pytest.approx(100_000.0 / expected_qty)


def test_walk_segment_past_the_end_is_incomplete():
    fill = books.walk_segment(scenario_ladder().asks, SCENARIO_BOOK_USD, 1_000.0)
    assert fill.spent_usd == 0.0
    assert fill.complete is False


# --------------------------------------------------------------------------- #
# Cost in basis points
# --------------------------------------------------------------------------- #


def test_adverse_bps_is_positive_on_both_sides():
    assert books.adverse_bps(60_120.0, SCENARIO_MID, "buy") == pytest.approx(20.0)
    assert books.adverse_bps(59_880.0, SCENARIO_MID, "sell") == pytest.approx(20.0)


def test_adverse_bps_is_negative_when_the_price_helps():
    assert books.adverse_bps(59_880.0, SCENARIO_MID, "buy") == pytest.approx(-20.0)
    assert books.adverse_bps(60_120.0, SCENARIO_MID, "sell") == pytest.approx(-20.0)


def test_adverse_bps_at_the_mid_is_zero():
    assert books.adverse_bps(SCENARIO_MID, SCENARIO_MID, "buy") == 0.0


def test_adverse_bps_without_a_mid_is_zero():
    assert books.adverse_bps(1.0, 0.0, "buy") == 0.0


def test_adverse_bps_refuses_an_unknown_side():
    with pytest.raises(ValueError):
        books.adverse_bps(1.0, 1.0, "hold")


def test_notional_within_stops_at_the_budget():
    ladder = scenario_ladder()
    # First level is 0.83 bps away, second 1.67, third 20 bps.
    assert books.notional_within(ladder.asks, SCENARIO_MID, "buy", 1.0) == pytest.approx(120_010.0)
    assert books.notional_within(ladder.asks, SCENARIO_MID, "buy", 5.0) == pytest.approx(300_040.0)
    assert books.notional_within(ladder.asks, SCENARIO_MID, "buy", 0.1) == 0.0
    assert books.notional_within(ladder.bids, SCENARIO_MID, "sell", 1.0) == pytest.approx(119_990.0)


def test_capacity_matches_notional_within():
    ladder = scenario_ladder()
    for budget in (1.0, 5.0, 20.0):
        assert books.capacity(ladder, "buy", budget) == pytest.approx(
            books.notional_within(ladder.asks, SCENARIO_MID, "buy", budget)
        )


# --------------------------------------------------------------------------- #
# Venue lot filters
# --------------------------------------------------------------------------- #


def test_round_qty_always_rounds_down():
    instrument = make_instrument()
    assert instrument.round_qty(0.0166659) == 0.016665
    assert instrument.round_qty(0.0000009) == 0.0
    assert instrument.round_qty(2.0) == 2.0


def test_round_qty_without_a_step_leaves_the_number_alone():
    instrument = make_instrument(qty_step=0.0)
    assert instrument.round_qty(0.123456789) == 0.123456789


@pytest.mark.parametrize(
    ("quantity", "price", "market", "expected"),
    [
        (0.0, 60_000.0, True, "zero_qty"),
        (-1.0, 60_000.0, True, "zero_qty"),
        (0.00001, 60_000.0, True, "below_min_qty"),
        (121.0, 60_000.0, True, "above_max_qty"),
        (121.0, 60_000.0, False, None),
        (231.0, 60_000.0, False, "above_max_qty"),
        (0.00005, 60_000.0, True, "below_min_amount"),
        (1.0, 9_000_000.0, True, "above_max_amount"),
        (0.002, 60_000.0, True, None),
    ],
)
def test_reject_reports_the_first_broken_rule(quantity, price, market, expected):
    assert make_instrument().reject(quantity, price, market) == expected


def test_market_ceiling_is_tighter_than_the_limit_ceiling():
    instrument = make_instrument(max_qty=230.0, max_market_qty=120.0)
    # 150 BTC at 10 000 is 1.5 M USD, inside the 8 M value ceiling, so only the
    # quantity rule can fire.
    assert instrument.reject(150.0, 10_000.0, market=True) == "above_max_qty"
    assert instrument.reject(150.0, 10_000.0, market=False) is None


def test_instrument_as_dict_is_json_safe():
    payload = make_instrument().as_dict()
    assert payload["symbol"] == "BTC/USDT"
    assert payload["max_market_qty"] == 120.0
    assert payload["min_amount"] == 5.0
    json.dumps(payload)


# --------------------------------------------------------------------------- #
# One row of the batch table
# --------------------------------------------------------------------------- #


def test_slippage_row_prices_one_side():
    row = books.slippage_row(scenario_ladder(), "buy", 1_000.0, 10.0, make_instrument())
    assert row.vwap == 60_005.0
    assert row.slippage_bps == pytest.approx(5 / 60_000 * BPS)
    assert row.total_cost_bps == pytest.approx(row.slippage_bps + 10.0)
    assert row.complete is True
    assert row.usable is True
    assert row.reject is None


def test_slippage_row_rounds_the_quantity_and_shrinks_the_dollars():
    row = books.slippage_row(scenario_ladder(), "buy", 1_000.0, 10.0, make_instrument())
    assert row.quantity == 0.016665
    assert row.quantity_sent == pytest.approx(1_000 / 60_005)
    # The price stays what the book quoted; the order is worth slightly less.
    assert row.filled_usd == pytest.approx(0.016665 * 60_005.0)
    assert row.filled_usd < 1_000.0


def test_slippage_row_charges_the_fee_on_the_dollars_actually_spent():
    row = books.slippage_row(scenario_ladder(), "buy", 1_000.0, 10.0, make_instrument())
    assert row.fee_usd == pytest.approx(row.filled_usd * 10.0 / BPS)


def test_slippage_row_without_an_instrument_keeps_the_raw_quantity():
    row = books.slippage_row(scenario_ladder(), "buy", 1_000.0, 10.0, None)
    assert row.quantity == pytest.approx(1_000 / 60_005)
    assert row.reject is None
    assert row.filled_usd == pytest.approx(1_000.0)


def test_slippage_row_flags_an_incomplete_fill():
    ladder = books.Ladder(symbol="TINY/USDT", bids=[(0.99, 100.0)], asks=[(1.0, 100.0)])
    row = books.slippage_row(ladder, "buy", 1_000.0, 10.0, make_instrument("TINY/USDT", qty_step=0.0))
    assert row.complete is False
    assert row.filled_usd == pytest.approx(100.0)
    assert row.usable is False


def test_slippage_row_marks_a_rejected_size_unusable():
    # 4 USD of BTC is 0.000066 BTC: enough for the quantity floor, not for the
    # 5 USD value floor.
    row = books.slippage_row(scenario_ladder(), "buy", 4.0, 10.0, make_instrument(min_amount=5.0))
    assert row.reject == "below_min_amount"
    assert row.usable is False


def test_slippage_row_marks_a_zero_quantity_unusable():
    # 0.01 USD is 1.7e-7 BTC, below one 1e-6 lot step: it rounds to nothing.
    row = books.slippage_row(scenario_ladder(), "buy", 0.01, 10.0, make_instrument())
    assert row.reject == "zero_qty"
    assert row.quantity == 0.0
    assert row.usable is False


def test_slippage_row_as_dict_rounds_for_json():
    payload = books.slippage_row(scenario_ladder(), "buy", 1_000.0, 10.0, make_instrument()).as_dict()
    assert payload["symbol"] == "BTC/USDT"
    assert payload["slippage_bps"] == pytest.approx(0.833, abs=1e-3)
    json.dumps(payload)


def test_cost_grows_with_size():
    ladder = scenario_ladder()
    small = books.slippage_row(ladder, "buy", 100_000.0, 10.0, None)
    large = books.slippage_row(ladder, "buy", 500_000.0, 10.0, None)
    assert large.slippage_bps > small.slippage_bps


# --------------------------------------------------------------------------- #
# Slicing one order into children
# --------------------------------------------------------------------------- #


def test_plan_slices_splits_evenly_by_default():
    slices, truncated = books.plan_slices(scenario_ladder(), "buy", 300_000.0, 5.0, max_slices=3)
    assert [round(item.size_usd, 2) for item in slices] == [100_000.0, 100_000.0, 100_000.0]
    assert truncated is False


def test_plan_slices_children_start_where_the_last_one_ended():
    slices, _ = books.plan_slices(scenario_ladder(), "buy", 300_000.0, 5.0, max_slices=3)
    assert slices[0].start_usd == 0.0
    for previous, current in zip(slices, slices[1:]):
        assert current.start_usd == pytest.approx(previous.end_usd)


def test_plan_slices_cumulative_cost_only_grows():
    slices, _ = books.plan_slices(scenario_ladder(), "buy", 500_000.0, 5.0, max_slices=5)
    values = [item.cumulative_bps for item in slices]
    assert values == sorted(values)


def test_plan_slices_marks_the_slice_that_leaves_the_budget():
    slices, _ = books.plan_slices(scenario_ladder(), "buy", 600_000.0, 5.0, max_slices=3)
    assert slices[0].within_budget is True
    assert slices[-1].within_budget is False
    assert slices[-1].cumulative_bps > 5.0


def test_plan_slices_stops_at_the_end_of_the_book():
    slices, truncated = books.plan_slices(scenario_ladder(), "sell", 1e9, 5.0, max_slices=10)
    covered = sum(item.size_usd for item in slices)
    assert truncated is True
    assert covered == pytest.approx(119_990.0 + 179_970.0 + 299_400.0)
    assert slices[-1].complete is False


def test_plan_slices_respects_the_market_ceiling():
    instrument = make_instrument(max_market_qty=0.001)
    slices, truncated = books.plan_slices(
        scenario_ladder(), "buy", 300_000.0, 5.0, max_slices=4, instrument=instrument
    )
    assert truncated is True
    # 0.001 BTC is 60 USD, so a 300 000 USD target cannot be met in four children.
    assert all(item.size_usd <= 60.0 + 1e-6 for item in slices)


def test_plan_slices_honours_an_explicit_child_size():
    slices, _ = books.plan_slices(scenario_ladder(), "buy", 100_000.0, 5.0, max_slices=8, size_usd=25_000.0)
    assert [round(item.size_usd, 2) for item in slices] == [25_000.0] * 4


def test_plan_slices_reports_a_rejected_child():
    instrument = make_instrument(min_amount=100_000.0)
    slices, _ = books.plan_slices(scenario_ladder(), "buy", 100_000.0, 5.0, max_slices=2, instrument=instrument)
    assert slices and slices[0].reject == "below_min_amount"


def test_plan_slices_of_a_book_without_depth_is_empty():
    slices, truncated = books.plan_slices(books.Ladder(symbol="X/USDT", bids=[], asks=[]), "buy", 1e6, 5.0)
    assert slices == []
    assert truncated is True


def test_plan_slices_of_a_zero_target_is_empty():
    slices, truncated = books.plan_slices(scenario_ladder(), "buy", 0.0, 5.0)
    assert slices == []
    assert truncated is False


def test_slice_as_dict_is_json_safe():
    slices, _ = books.plan_slices(scenario_ladder(), "buy", 200_000.0, 5.0, max_slices=2)
    payload = slices[0].as_dict()
    assert payload["slice"] == 1
    assert payload["side"] == "buy"
    json.dumps([item.as_dict() for item in slices])


def test_dedupe_keeps_the_first_spelling():
    assert books.dedupe(["BTC/USDT", "BTC/USDT", "ETH/USDT"]) == ["BTC/USDT", "ETH/USDT"]


# --------------------------------------------------------------------------- #
# Catalogue
# --------------------------------------------------------------------------- #


def test_the_three_tables_hold_the_same_keys():
    english = set(MESSAGES["en"])
    for code in SUPPORTED_LOCALES:
        assert set(MESSAGES[code]) == english, f"{code} drifts from en"
    assert set(MESSAGES) == set(SUPPORTED_LOCALES)


def test_every_message_is_non_empty():
    for code, table in MESSAGES.items():
        for key, value in table.items():
            assert value.strip(), f"{code}:{key} is empty"


def test_every_error_key_has_a_code():
    catalogue = {key.split(".", 1)[1] for key in MESSAGES["en"] if key.startswith("err.")}
    raised = FAILURE_CODES | INPUT_CODES
    assert catalogue == raised, f"unmatched: {catalogue ^ raised}"


def test_every_tool_has_a_title_and_a_description():
    for tool in ("batch_slippage", "plan_slices", "check_order", "list_instruments", "list_venues"):
        assert MESSAGES["en"][f"tool.{tool}.title"]
        assert MESSAGES["en"][f"tool.{tool}.description"]
        for code in SUPPORTED_LOCALES:
            assert f"tool.{tool}.title" in MESSAGES[code]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ru", "ru"),
        ("RU_ru.UTF-8", "ru"),
        ("es-419", "es"),
        ("en_US", "en"),
        ("de", DEFAULT_LOCALE),
        ("", DEFAULT_LOCALE),
        (None, DEFAULT_LOCALE),
    ],
)
def test_detect_locale_reduces_to_a_supported_code(raw, expected):
    assert detect_locale([raw]) == expected


def test_detect_locale_reads_a_bare_string():
    # A bare string is one candidate, not a sequence of characters.
    assert detect_locale("ru_RU.UTF-8") == "ru"


def test_detect_locale_falls_back_to_english(monkeypatch):
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    monkeypatch.delenv("MCP_LOCALE", raising=False)
    monkeypatch.delenv("LANGUAGE", raising=False)
    assert detect_locale() == "en"


def test_locale_looks_up_and_interpolates():
    spanish = Locale("es")
    assert "libro real" in spanish.t("msg.ticker_lag")
    assert spanish.t("msg.ticker_lag") != MESSAGES["en"]["msg.ticker_lag"]
    assert spanish.t("err.bad_side", value="hold").endswith("'hold'.")


def test_locale_survives_a_missing_key():
    assert Locale("en").t("nope.nothing") == "nope.nothing"


def test_locale_survives_a_broken_template():
    loc = Locale("en")
    MESSAGES["en"]["tmp.broken"] = "{missing}"
    try:
        assert loc.t("tmp.broken") == "{missing}"
    finally:
        MESSAGES["en"].pop("tmp.broken", None)


def test_locale_falls_back_to_english_for_a_missing_translation():
    loc = Locale("ru")
    MESSAGES["ru"].pop("tmp.only_en", None)
    MESSAGES["en"]["tmp.only_en"] = "only english"
    try:
        assert loc.t("tmp.only_en") == "only english"
    finally:
        MESSAGES["en"].pop("tmp.only_en", None)


def test_locale_accepts_a_full_tag():
    assert Locale("es-AR").code == "es"


# --------------------------------------------------------------------------- #
# Core helpers
# --------------------------------------------------------------------------- #


def test_ms_to_iso_of_zero_is_the_epoch():
    assert ms_to_iso(0) == "1970-01-01T00:00:00Z"


def test_round_or_none():
    assert round_or_none(None) is None
    assert round_or_none(1.23456, 2) == 1.23


def test_clamp():
    assert clamp(5, 0, 10) == 5
    assert clamp(-1, 0, 10) == 0
    assert clamp(11, 0, 10) == 10


def test_fmt_pct():
    # fmt_pct returns the percentage as a number: a fraction of 0.1 is ten percent.
    assert fmt_pct(0.1) == pytest.approx(10.0)
    assert fmt_pct(-0.1) == pytest.approx(-10.0)


async def test_ttl_cache_calls_the_factory_once():
    calls = []

    async def factory():
        calls.append(1)
        return "value"

    cache = TTLCache(max_entries=8)
    assert await cache.get_or_set("key", 60.0, factory) == "value"
    assert await cache.get_or_set("key", 60.0, factory) == "value"
    assert calls == [1]


# --------------------------------------------------------------------------- #
# The recorded venue
# --------------------------------------------------------------------------- #


def test_the_recording_holds_what_the_tests_expect():
    table = recorded()
    assert "/v5/market/tickers?category=spot" in table
    assert "/v5/market/instruments-info?category=spot&limit=1000" in table
    assert "/v5/market/orderbook?category=spot&symbol=BTCUSDT&limit=200" in table
    assert table["/v5/market/orderbook?category=spot&symbol=NOPEUSDT&limit=200"]["body"]["retCode"] != 0


async def test_adapter_reads_the_recorded_tickers():
    market = recorded_market()
    try:
        tickers = await market.tickers()
    finally:
        await market.aclose()
    assert set(tickers) == set(RECORDED_PAIRS)
    btc = tickers["BTC/USDT"]
    assert btc.venue_symbol == "BTCUSDT"
    assert btc.bid and btc.ask and btc.ask > btc.bid
    assert btc.turnover_24h and btc.turnover_24h > 0
    assert btc.spread_bps is not None and btc.spread_bps >= 0


async def test_adapter_reads_the_recorded_instruments():
    market = recorded_market()
    try:
        table = await market.instruments()
    finally:
        await market.aclose()
    assert set(table) == set(RECORDED_PAIRS)
    btc = table["BTC/USDT"]
    assert btc.status == "Trading"
    assert btc.tick_size > 0
    assert btc.qty_step > 0
    assert btc.min_amount == 5.0
    assert btc.max_qty > 0
    assert btc.max_market_qty > 0


async def test_adapter_parses_the_recorded_book():
    market = recorded_market()
    try:
        ladders, failures = await market.ladders(["BTC/USDT"], 200)
    finally:
        await market.aclose()
    assert failures == {}
    ladder = ladders["BTC/USDT"]
    assert len(ladder.bids) == RECORDED_DEPTH
    assert len(ladder.asks) == RECORDED_DEPTH
    assert ladder.best_bid < ladder.best_ask
    assert ladder.mid > 0
    # Bids descend, asks ascend: the book is sorted the way a walk needs it.
    assert ladder.bids == sorted(ladder.bids, key=lambda level: level[0], reverse=True)
    assert ladder.asks == sorted(ladder.asks, key=lambda level: level[0])
    assert ladder.fetched_at_ms > 0


async def test_adapter_maps_an_unlisted_pair_to_unknown_symbol():
    market = recorded_market()
    try:
        ladders, failures = await market.ladders(["NOPE/USDT"], 200)
    finally:
        await market.aclose()
    assert ladders == {}
    code, detail = failures["NOPE/USDT"]
    assert code == "unknown_symbol"
    assert "10001" in detail


async def test_adapter_asks_for_a_depth_the_venue_will_take():
    venue = BybitSpot(transport=replay())
    try:
        # 5 000 levels is more than Bybit spot publishes; the adapter trims it.
        ladder = await venue.ladder("BTC/USDT", 5_000)
    finally:
        await venue.aclose()
    assert len(ladder.asks) == RECORDED_DEPTH
    assert DEPTH_LIMIT == 200


async def test_adapter_maps_a_missing_recording_to_an_error():
    market = MarketData(build_venues(["bybit"], transport=replay()))
    try:
        ladders, failures = await market.ladders(["DOGE/USDT"], 200)
    finally:
        await market.aclose()
    assert ladders == {}
    assert failures["DOGE/USDT"][0] in {"upstream_rejected", "bad_payload", "no_data"}


async def test_adapter_maps_a_429_to_upstream_unavailable():
    key = "/v5/market/tickers?category=spot"
    market = MarketData(build_venues(["bybit"], transport=replay({key: 429})))
    try:
        with pytest.raises(UpstreamError) as caught:
            await market.tickers()
    finally:
        await market.aclose()
    assert caught.value.code == "upstream_unavailable"


async def test_tickers_are_cached_for_the_second_call():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        entry = recorded()[f"{request.url.path}?{request.url.query.decode()}"]
        return httpx.Response(200, json=entry["body"])

    venue = BybitSpot(transport=httpx.MockTransport(handler))
    try:
        first = await venue.tickers()
        second = await venue.tickers()
    finally:
        await venue.aclose()
    assert len(calls) == 1
    assert first.keys() == second.keys()


async def test_venue_probe_reports_a_latency():
    venue = BybitSpot(transport=replay())
    try:
        assert await venue.probe() >= 0
    finally:
        await venue.aclose()


def test_build_venues_returns_the_default_venue():
    venues = build_venues()
    try:
        assert list(venues) == ["bybit"]
        assert venues["bybit"].name == "bybit"
        assert venues["bybit"].docs.startswith("https://")
    finally:
        asyncio_run(venues["bybit"].aclose())


def test_venue_names_match_the_registry():
    assert VENUE_NAMES == ("bybit",)


def asyncio_run(coroutine):
    import asyncio

    return asyncio.run(coroutine)
