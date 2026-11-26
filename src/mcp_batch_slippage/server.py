"""MCP server: batch order sizing and slippage for Bybit spot.

Rules for this module
---------------------
* It must **not** use ``from __future__ import annotations``. FastMCP reads the
  tool signatures through ``typing.get_type_hints`` when it registers them, and
  the annotations below reference objects that only exist while
  :func:`build_server` is running (``described`` closes over the locale).
  Postponed annotations would turn them into strings that cannot be resolved.
* Every tool answers with a dict. A failure is ``{"error": <code>, "message":
  <localized text>}``; no exception ever reaches the client. A *rejected order*
  is not a failure: ``check_order`` answers ``accepted: false`` with the rule it
  broke, because "the venue would say no" is a complete answer to the question.
* Partial results beat no results: a pair whose book timed out is listed under
  ``unavailable`` while the other pairs still answer.
* Numbers the caller typed are validated here and not by pydantic, so the payload
  explains what was wrong instead of the transport raising. That is why several
  parameters are annotated ``float | str`` or ``list[str | float | int] | str``.
"""

import asyncio
import os
import re
import time
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .books import (
    Instrument,
    SlippageRow,
    capacity,
    normalize_symbol,
    plan_slices as plan_slices_math,
    round_price,
    slippage_row,
)
from .core import UpstreamError, err, ms_to_iso, round_or_none
from .i18n import Locale
from .venues import (
    DEFAULT_VENUE,
    DEPTH_LIMIT,
    GATHER_TIMEOUT,
    LADDER_LEVELS,
    VENUE_NAMES,
    MarketData,
    build_venues,
)

__all__ = ["build_server", "main"]

SERVER_NAME = "batch-slippage-bybit"

DEFAULT_FEE_BPS = 10.0
MAX_FEE_BPS = 1_000.0

DEFAULT_LEVELS = LADDER_LEVELS
MIN_LEVELS = 10
MAX_LEVELS = DEPTH_LIMIT

MAX_SYMBOLS = 12
MAX_SIZES = 8

DEFAULT_USD = 10_000.0
MIN_USD = 1.0
MAX_USD = 50_000_000.0

DEFAULT_TARGET_USD = 100_000.0

DEFAULT_BUDGET_BPS = 10.0
MIN_BUDGET_BPS = 0.1
MAX_BUDGET_BPS = 5_000.0

DEFAULT_MAX_SLICES = 8
MIN_MAX_SLICES = 1
MAX_MAX_SLICES = 20

DEFAULT_LIMIT = 20
MIN_LIMIT = 1
MAX_LIMIT = 100

DEFAULT_MIN_TURNOVER = 0.0
MAX_TURNOVER = 1e12

SIDES = ("buy", "sell")
ORDER_TYPES = ("market", "limit")
SORTS = ("turnover", "slippage", "symbol")

#: Error codes a *venue* can produce. Kept explicit so a test can prove that the
#: catalogue holds no error key nothing can ever raise.
FAILURE_CODES = frozenset(
    {
        "bad_payload",
        "network_error",
        "no_data",
        "timeout",
        "upstream_rejected",
        "upstream_unavailable",
    }
)

#: Error codes the *caller* can trigger.
INPUT_CODES = frozenset(
    {
        "bad_side",
        "bad_size",
        "empty_sizes",
        "empty_symbol",
        "empty_symbols",
        "invalid_limit",
        "invalid_number",
        "invalid_order_type",
        "invalid_sort",
        "invalid_symbol",
        "no_book",
        "no_instrument",
        "too_many_sizes",
        "too_many_symbols",
        "unknown_symbol",
        "unknown_venue",
    }
)

_SPLIT = re.compile(r"[,;\s|]+")

#: The sizes argument accepts a number, a comma separated string or a list.
SizesArg = list[str | float | int] | str | float | int | None


# --------------------------------------------------------------------------- #
# Caller mistakes
# --------------------------------------------------------------------------- #


class _BadInput(Exception):
    """A caller mistake that becomes an ``{"error": ...}`` payload."""

    def __init__(
        self,
        code: str,
        params: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.params = params or {}
        self.context = context or {}

    def payload(self, loc: Locale) -> dict[str, Any]:
        return err(
            self.code,
            loc.t(f"err.{self.code}", **self.params),
            **self.context,
        )


def _symbol_arg(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise _BadInput("empty_symbol")
    symbol = normalize_symbol(raw)
    if not symbol:
        raise _BadInput("invalid_symbol", {"value": str(raw)})
    return symbol


def _symbols_arg(raw: Any) -> list[str]:
    """A list or a comma separated string; duplicates collapse, order is kept."""
    if raw is None:
        raise _BadInput("empty_symbols")
    if isinstance(raw, (str, bytes)):
        text = raw.decode() if isinstance(raw, bytes) else raw
        items = [part for part in _SPLIT.split(text) if part]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = [str(part) for part in raw if part not in (None, "")]
    else:
        raise _BadInput("invalid_symbol", {"value": str(raw)})
    symbols: list[str] = []
    for item in items:
        symbol = normalize_symbol(item)
        if not symbol:
            raise _BadInput("invalid_symbol", {"value": str(item)})
        if symbol not in symbols:
            symbols.append(symbol)
    if not symbols:
        raise _BadInput("empty_symbols")
    if len(symbols) > MAX_SYMBOLS:
        raise _BadInput("too_many_symbols", {"maximum": MAX_SYMBOLS, "count": len(symbols)})
    return symbols


def _sizes_arg(raw: Any) -> list[float]:
    """One size or many, in USD. Order is kept, duplicates collapse."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise _BadInput("empty_sizes")
    if isinstance(raw, (str, bytes)):
        text = raw.decode() if isinstance(raw, bytes) else raw
        items: list[Any] = [part for part in _SPLIT.split(text) if part]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = [part for part in raw if part not in (None, "")]
    else:
        items = [raw]
    sizes: list[float] = []
    for item in items:
        value = _number_arg(item, "sizes_usd", 0.0, MAX_USD)
        if value <= 0:
            raise _BadInput("bad_size", {"name": "sizes_usd", "value": str(item)})
        if value < MIN_USD:
            raise _BadInput(
                "invalid_limit",
                {"name": "sizes_usd", "minimum": MIN_USD, "maximum": MAX_USD},
            )
        if value not in sizes:
            sizes.append(value)
    if not sizes:
        raise _BadInput("empty_sizes")
    if len(sizes) > MAX_SIZES:
        raise _BadInput("too_many_sizes", {"maximum": MAX_SIZES, "count": len(sizes)})
    return sizes


def _venue_arg(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_VENUE
    name = str(raw).strip().lower()
    if name not in VENUE_NAMES:
        raise _BadInput("unknown_venue", {"value": str(raw), "supported": ", ".join(VENUE_NAMES)})
    return name


def _side_arg(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return SIDES[0]
    value = str(raw).strip().lower()
    if value not in SIDES:
        raise _BadInput("bad_side", {"value": str(raw)})
    return value


def _order_type_arg(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return ORDER_TYPES[0]
    value = str(raw).strip().lower()
    if value not in ORDER_TYPES:
        raise _BadInput(
            "invalid_order_type",
            {"value": str(raw), "options": ", ".join(ORDER_TYPES)},
        )
    return value


def _number_arg(raw: Any, name: str, low: float, high: float) -> float:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise _BadInput("invalid_number", {"name": name, "value": str(raw)})
    if isinstance(raw, bool):
        raise _BadInput("invalid_number", {"name": name, "value": str(raw)})
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise _BadInput("invalid_number", {"name": name, "value": str(raw)}) from None
    if value != value or value in (float("inf"), float("-inf")):
        raise _BadInput("invalid_number", {"name": name, "value": str(raw)})
    if value < low or value > high:
        raise _BadInput("invalid_limit", {"name": name, "minimum": low, "maximum": high})
    return value


def _count_arg(raw: Any, name: str, low: int, high: int) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise _BadInput("invalid_number", {"name": name, "value": str(raw)})
    if isinstance(raw, bool):
        raise _BadInput("invalid_number", {"name": name, "value": str(raw)})
    try:
        number = float(raw)
    except (TypeError, ValueError):
        raise _BadInput("invalid_number", {"name": name, "value": str(raw)}) from None
    if number != number or number != int(number):
        raise _BadInput("invalid_number", {"name": name, "value": str(raw)})
    value = int(number)
    if value < low or value > high:
        raise _BadInput("invalid_limit", {"name": name, "minimum": low, "maximum": high})
    return value


def _sort_arg(raw: Any) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return SORTS[0]
    value = str(raw).strip().lower().replace("-", "_")
    if value not in SORTS:
        raise _BadInput("invalid_sort", {"options": ", ".join(SORTS)})
    return value


def _flag_arg(raw: Any, name: str, default: bool = True) -> bool:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if isinstance(raw, bool):
        return raw
    value = str(raw).strip().lower()
    if value in ("1", "true", "yes", "y", "on"):
        return True
    if value in ("0", "false", "no", "n", "off"):
        return False
    raise _BadInput("invalid_number", {"name": name, "value": str(raw)})


# --------------------------------------------------------------------------- #
# Payload helpers
# --------------------------------------------------------------------------- #


def _num(value: float) -> str:
    """A number a human can read inside a sentence, e.g. ``10`` not ``10.0``."""
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text or "0"


def _money(value: float) -> str:
    return f"{value:,.2f}"


def _failure_map(loc: Locale, failures: dict[str, tuple[str, str]]) -> dict[str, dict[str, Any]]:
    """Pair -> what went wrong, with the code kept for machine use."""
    report: dict[str, dict[str, Any]] = {}
    for symbol, (code, detail) in sorted(failures.items()):
        key = code if code in FAILURE_CODES else "no_data"
        entry: dict[str, Any] = {"error": code, "message": loc.t(f"err.{key}")}
        if detail:
            entry["detail"] = detail[:300]
        report[symbol] = entry
    return report


def _partial_note(loc: Locale, failures: dict[str, tuple[str, str]]) -> str:
    return loc.t(
        "msg.partial",
        count=len(failures),
        symbols=", ".join(sorted(failures)),
    )


def _reject_hint(loc: Locale, code: str | None, instrument: Instrument | None) -> str | None:
    """The sentence that explains a venue rule, in the caller's language."""
    if not code:
        return None
    params: dict[str, Any] = {}
    if instrument is not None:
        if code == "below_min_qty":
            params["minimum"] = _num(instrument.min_qty)
        elif code == "above_max_qty":
            ceiling = instrument.max_qty
            if instrument.max_market_qty:
                ceiling = min(ceiling, instrument.max_market_qty) if ceiling else instrument.max_market_qty
            params["maximum"] = _num(ceiling)
        elif code == "below_min_amount":
            params["minimum"] = _num(instrument.min_amount)
        elif code == "above_max_amount":
            params["maximum"] = _num(instrument.max_amount)
    return loc.t(f"msg.reject_{code}", **params)


def _row_payload(row: SlippageRow) -> dict[str, Any]:
    payload = row.as_dict()
    payload["requested_usd"] = round_or_none(row.requested_usd, 2)
    return payload


def _upstream(loc: Locale, exc: UpstreamError, **extra: Any) -> dict[str, Any]:
    """Map an exception that escaped the venue layer onto the catalogue."""
    code = exc.code if exc.code in FAILURE_CODES else "upstream_unavailable"
    payload = err(code, loc.t(f"err.{code}"), **extra)
    if exc.detail:
        payload["detail"] = exc.detail[:300]
    return payload


# --------------------------------------------------------------------------- #
# Server factory
# --------------------------------------------------------------------------- #


def build_server(
    locale: Locale | None = None,
    data: MarketData | None = None,
) -> FastMCP:
    """Build the five tools around one locale and one market-data façade.

    ``data`` is injectable so tests can serve recorded venue payloads through
    ``httpx.MockTransport`` instead of touching the network.
    """
    loc = locale or Locale()
    market = data if data is not None else MarketData(build_venues())

    def described(key: str) -> Any:
        return Field(description=loc.t(key))

    server = FastMCP(SERVER_NAME, instructions=loc.t("server.instructions"))

    # ---------------------------------------------------------------- batch #
    @server.tool(
        name="batch_slippage",
        title=loc.t("tool.batch_slippage.title"),
        description=loc.t("tool.batch_slippage.description"),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
    )
    async def batch_slippage(
        symbols: Annotated[list[str] | str, described("param.symbols")],
        sizes_usd: Annotated[SizesArg, described("param.sizes_usd")] = None,
        side: Annotated[str, described("param.side")] = SIDES[0],
        fee_bps: Annotated[float | str, described("param.fee_bps")] = DEFAULT_FEE_BPS,
        levels: Annotated[int | str, described("param.levels")] = DEFAULT_LEVELS,
        venue: Annotated[str | None, described("param.venue")] = DEFAULT_VENUE,
    ) -> dict[str, Any]:
        """Price every pair against every size by walking the live book."""
        try:
            wanted = _symbols_arg(symbols)
            sizes = _sizes_arg(sizes_usd if sizes_usd is not None else [DEFAULT_USD])
            order_side = _side_arg(side)
            fee = _number_arg(fee_bps, "fee_bps", 0.0, MAX_FEE_BPS)
            depth = _count_arg(levels, "levels", MIN_LEVELS, MAX_LEVELS)
            _venue_arg(venue)
        except _BadInput as bad:
            return bad.payload(loc)

        try:
            ladders, failures = await market.ladders(wanted, depth)
            instruments, missing = await market.instrument_map(wanted)
        except UpstreamError as exc:
            return _upstream(loc, exc)
        # A pair whose lot filters are missing but whose book answered still gets
        # rows: only pairs with no book at all are reported as unavailable, and a
        # real book failure is never overwritten by a missing instrument.
        for key, value in missing.items():
            if key not in ladders and key not in failures:
                failures[key] = value

        if not ladders:
            codes = {code for code, _detail in failures.values()}
            if codes == {"unknown_symbol"}:
                return err(
                    "unknown_symbol",
                    loc.t("err.unknown_symbol", symbol=wanted[0], venue=market.venue_name),
                    symbol=wanted[0],
                    venue=market.venue_name,
                    unavailable=_failure_map(loc, failures),
                )
            return err(
                "no_data",
                loc.t("err.no_data"),
                venue=market.venue_name,
                unavailable=_failure_map(loc, failures),
            )

        rows: list[dict[str, Any]] = []
        complete = rejected = 0
        worst: float | None = None
        for symbol in wanted:
            ladder = ladders.get(symbol)
            if ladder is None:
                continue
            instrument = instruments.get(symbol)
            for size in sizes:
                row = slippage_row(ladder, order_side, size, fee, instrument)
                payload = _row_payload(row)
                payload["symbol"] = symbol
                if instrument is not None:
                    payload["qty_step"] = instrument.qty_step
                    payload["min_qty"] = instrument.min_qty
                    payload["min_amount"] = instrument.min_amount
                if row.complete and row.reject is None:
                    complete += 1
                if row.reject is not None:
                    rejected += 1
                    payload["hint"] = _reject_hint(loc, row.reject, instrument)
                cost = row.total_cost_bps
                if cost is not None and (worst is None or cost > worst):
                    worst = cost
                rows.append(payload)

        payload_result: dict[str, Any] = {
            "venue": market.venue_name,
            "side": order_side,
            "fee_bps": fee,
            "fee_bps_round_trip": round(2 * fee, 3),
            "sizes_usd": sizes,
            "pairs": len(ladders),
            "pairs_requested": len(wanted),
            "rows": len(rows),
            "summary": {
                "complete_rows": complete,
                "rejected_rows": rejected,
                "max_total_cost_bps": round_or_none(worst, 3),
            },
            "matrix": rows,
            "fee_note": loc.t("msg.fee_hint", fee_bps=_num(fee)),
            "warnings": [loc.t("msg.ticker_lag")],
        }
        if failures:
            payload_result["unavailable"] = _failure_map(loc, failures)
            payload_result["partial_note"] = _partial_note(loc, failures)
        return payload_result

    # ------------------------------------------------------------- planning #
    @server.tool(
        name="plan_slices",
        title=loc.t("tool.plan_slices.title"),
        description=loc.t("tool.plan_slices.description"),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
    )
    async def plan_slices(
        symbol: Annotated[str, described("param.symbol")],
        target_usd: Annotated[float | str, described("param.target_usd")] = DEFAULT_TARGET_USD,
        side: Annotated[str, described("param.side")] = SIDES[0],
        budget_bps: Annotated[float | str, described("param.budget_bps")] = DEFAULT_BUDGET_BPS,
        fee_bps: Annotated[float | str, described("param.fee_bps")] = DEFAULT_FEE_BPS,
        max_slices: Annotated[int | str, described("param.max_slices")] = DEFAULT_MAX_SLICES,
        size_usd: Annotated[float | str | None, described("param.size_usd")] = None,
        levels: Annotated[int | str, described("param.levels")] = DEFAULT_LEVELS,
        venue: Annotated[str | None, described("param.venue")] = DEFAULT_VENUE,
    ) -> dict[str, Any]:
        """Cut one order into child orders inside the budget and the venue ceiling."""
        try:
            wanted = _symbol_arg(symbol)
            order_side = _side_arg(side)
            target = _number_arg(target_usd, "target_usd", 0.0, MAX_USD)
            budget = _number_arg(budget_bps, "budget_bps", MIN_BUDGET_BPS, MAX_BUDGET_BPS)
            fee = _number_arg(fee_bps, "fee_bps", 0.0, MAX_FEE_BPS)
            cap = _count_arg(max_slices, "max_slices", MIN_MAX_SLICES, MAX_MAX_SLICES)
            child = (
                None
                if size_usd is None or (isinstance(size_usd, str) and not size_usd.strip())
                else _number_arg(size_usd, "size_usd", 0.0, MAX_USD)
            )
            depth = _count_arg(levels, "levels", MIN_LEVELS, MAX_LEVELS)
            _venue_arg(venue)
        except _BadInput as bad:
            return bad.payload(loc)

        if target <= 0:
            return _BadInput("bad_size", {"name": "target_usd", "value": str(target_usd)}).payload(loc)
        if child is not None and child <= 0:
            return _BadInput("bad_size", {"name": "size_usd", "value": str(size_usd)}).payload(loc)

        try:
            ladders, failures = await market.ladders([wanted], depth)
            instruments, missing = await market.instrument_map([wanted])
        except UpstreamError as exc:
            return _upstream(loc, exc, symbol=wanted)
        for key, value in missing.items():
            failures.setdefault(key, value)
        ladder = ladders.get(wanted)
        if ladder is None:
            code, detail = failures.get(wanted, ("no_data", ""))
            if code not in FAILURE_CODES and code not in INPUT_CODES:
                code = "no_data"
            payload = err(
                code,
                loc.t(f"err.{code}", symbol=wanted, venue=market.venue_name),
                symbol=wanted,
                venue=market.venue_name,
            )
            if detail:
                payload["detail"] = detail[:300]
            return payload
        instrument = instruments.get(wanted)

        slices, truncated = plan_slices_math(
            ladder,
            order_side,
            target,
            budget,
            max_slices=cap,
            instrument=instrument,
            size_usd=child,
        )
        covered = sum(item.size_usd for item in slices)
        headroom = capacity(ladder, order_side, budget)

        warnings: list[str] = []
        if truncated:
            warnings.append(
                loc.t(
                    "msg.slices_truncated",
                    covered_usd=_money(covered),
                    target_usd=_money(target),
                )
            )
        over = next((item for item in slices if not item.within_budget), None)
        if over is not None:
            warnings.append(
                loc.t(
                    "msg.slices_over_budget",
                    first_over=over.index,
                    budget_bps=_num(budget),
                    cumulative_bps=_num(over.cumulative_bps),
                )
            )
        if instrument is not None and instrument.max_market_qty:
            ceiling_usd = instrument.max_market_qty * (ladder.mid or 0.0)
            if child is None and covered and ceiling_usd and (target / cap) > ceiling_usd:
                warnings.append(
                    loc.t("msg.market_ceiling", max_market_qty=_num(instrument.max_market_qty))
                )
        if headroom <= 0:
            warnings.append(
                loc.t(
                    "msg.capacity_zero",
                    budget_bps=_num(budget),
                    spread_bps=_num(ladder.spread_bps or 0.0),
                )
            )

        last = slices[-1] if slices else None
        notes: list[str] = []
        if not truncated and last is not None:
            notes.append(
                loc.t(
                    "msg.plan_fits",
                    count=len(slices),
                    cumulative_bps=_num(last.cumulative_bps),
                )
            )

        return {
            "symbol": wanted,
            "venue": market.venue_name,
            "side": order_side,
            "mid": round_price(ladder.mid),
            "spread_bps": round_or_none(ladder.spread_bps, 3),
            "fetched_at": ms_to_iso(ladder.fetched_at_ms),
            "depth_levels": {"bids": len(ladder.bids), "asks": len(ladder.asks)},
            "target_usd": target,
            "budget_bps": budget,
            "fee_bps": fee,
            "fee_bps_round_trip": round(2 * fee, 3),
            "capacity_usd": round_or_none(headroom, 2),
            "covered_usd": round(covered, 2),
            "slices": [item.as_dict() for item in slices],
            "orders_planned": len(slices),
            "truncated": truncated,
            "instrument": instrument.as_dict() if instrument else None,
            "warnings": warnings,
            "notes": notes,
        }

    # ---------------------------------------------------------------- check #
    @server.tool(
        name="check_order",
        title=loc.t("tool.check_order.title"),
        description=loc.t("tool.check_order.description"),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
    )
    async def check_order(
        symbol: Annotated[str, described("param.symbol")],
        quantity: Annotated[float | str, described("param.quantity")],
        side: Annotated[str, described("param.side")] = SIDES[0],
        price: Annotated[float | str | None, described("param.price")] = None,
        order_type: Annotated[str, described("param.order_type")] = ORDER_TYPES[0],
        venue: Annotated[str | None, described("param.venue")] = DEFAULT_VENUE,
    ) -> dict[str, Any]:
        """Apply the venue's lot rules to one quantity and answer yes or no."""
        try:
            wanted = _symbol_arg(symbol)
            order_side = _side_arg(side)
            amount = _number_arg(quantity, "quantity", 0.0, 1e15)
            kind = _order_type_arg(order_type)
            _venue_arg(venue)
            given = (
                None
                if price is None or (isinstance(price, str) and not price.strip())
                else _number_arg(price, "price", 0.0, 1e12)
            )
        except _BadInput as bad:
            return bad.payload(loc)

        if amount <= 0:
            return _BadInput("bad_size", {"name": "quantity", "value": str(quantity)}).payload(loc)
        if given is not None and given <= 0:
            return _BadInput("bad_size", {"name": "price", "value": str(price)}).payload(loc)

        try:
            instruments, failures = await market.instrument_map([wanted])
        except UpstreamError as exc:
            return _upstream(loc, exc, symbol=wanted)
        instrument = instruments.get(wanted)
        if instrument is None:
            code, detail = failures.get(wanted, ("no_instrument", ""))
            key = code if code in FAILURE_CODES or code in INPUT_CODES else "no_instrument"
            payload = err(
                key,
                loc.t(f"err.{key}", symbol=wanted, venue=market.venue_name),
                symbol=wanted,
                venue=market.venue_name,
            )
            if detail:
                payload["detail"] = detail[:300]
            return payload

        price_source = "caller"
        reference = given
        spread_bps: float | None = None
        mid: float | None = None
        if reference is None:
            try:
                ladders, _unused = await market.ladders([wanted], LADDER_LEVELS)
            except UpstreamError as exc:
                return _upstream(loc, exc, symbol=wanted)
            ladder = ladders.get(wanted)
            if ladder is None or not ladder.mid:
                return err("no_book", loc.t("err.no_book", symbol=wanted), symbol=wanted)
            mid = ladder.mid
            spread_bps = ladder.spread_bps
            # A market order pays the touch, not the mid: it buys at the ask and
            # sells at the bid. Valuing it at the mid would understate its size by
            # half a spread, which is the exact error this server exists to avoid.
            # A limit order may rest, so the mid is the fair reference for it.
            touch: float | None = None
            if kind == "market":
                touch = ladder.best_ask if order_side == "buy" else ladder.best_bid
                price_source = "ask" if order_side == "buy" else "bid"
            else:
                price_source = "mid"
            reference = touch or mid
            if not touch:
                price_source = "mid"
        assert reference is not None

        rounded = instrument.round_qty(amount)
        reject = instrument.reject(rounded, reference, market=(kind == "market"))
        notional = rounded * reference
        hint = _reject_hint(loc, reject, instrument)
        notes: list[str] = []
        if rounded != amount:
            notes.append(
                loc.t(
                    "msg.rounded_qty",
                    qty_step=_num(instrument.qty_step),
                    requested=_num(amount),
                    quantity=_num(rounded),
                )
            )
        if instrument.min_amount and reference > 0:
            min_qty_for_amount = instrument.min_amount / reference
            if instrument.qty_step:
                min_qty_for_amount = (
                    (int(min_qty_for_amount / instrument.qty_step) + 1) * instrument.qty_step
                )
            notes.append(
                loc.t(
                    "msg.min_order_hint",
                    min_amount=_num(instrument.min_amount),
                    min_qty=_num(min_qty_for_amount),
                )
            )

        payload: dict[str, Any] = {
            "symbol": wanted,
            "venue": market.venue_name,
            "side": order_side,
            "order_type": kind,
            "requested_quantity": round(amount, 12),
            "quantity": round(rounded, 12),
            "quantity_rounded": rounded != amount,
            "price": round_price(reference),
            "price_source": price_source,
            "mid": round_price(mid),
            "spread_bps": round_or_none(spread_bps, 3),
            "notional_usd": round(notional, 4),
            "accepted": reject is None,
            "reject": reject,
            "hint": hint,
            "rules": instrument.as_dict(),
            "notes": notes,
        }
        payload["message"] = (
            loc.t("msg.order_ok", quantity=_num(rounded), price=_num(reference))
            if reject is None
            else (hint or "")
        )
        return payload

    # ---------------------------------------------------------- discovery #
    @server.tool(
        name="list_instruments",
        title=loc.t("tool.list_instruments.title"),
        description=loc.t("tool.list_instruments.description"),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
    )
    async def list_instruments(
        search: Annotated[str | None, described("param.search")] = None,
        min_turnover_24h: Annotated[
            float | str, described("param.min_turnover_24h")
        ] = DEFAULT_MIN_TURNOVER,
        limit: Annotated[int | str, described("param.limit")] = DEFAULT_LIMIT,
        sort: Annotated[str, described("param.sort")] = SORTS[0],
        venue: Annotated[str | None, described("param.venue")] = DEFAULT_VENUE,
    ) -> dict[str, Any]:
        """List pairs with their lot filters and 24-hour turnover."""
        try:
            needle = "" if search is None else str(search).strip().upper()
            floor = _number_arg(min_turnover_24h, "min_turnover_24h", 0.0, MAX_TURNOVER)
            count = _count_arg(limit, "limit", MIN_LIMIT, MAX_LIMIT)
            order = _sort_arg(sort)
            _venue_arg(venue)
        except _BadInput as bad:
            return bad.payload(loc)

        try:
            table = await market.instruments()
        except UpstreamError as exc:
            return _upstream(loc, exc)

        tickers: dict[str, Any] = {}
        ticker_error: str | None = None
        try:
            tickers = await market.tickers()
        except UpstreamError as exc:  # turnover is a nicety, not the answer
            ticker_error = exc.code if exc.code in FAILURE_CODES else "upstream_unavailable"

        matched: list[dict[str, Any]] = []
        for symbol, instrument in table.items():
            if needle and needle not in symbol.upper():
                continue
            ticker = tickers.get(symbol)
            turnover = getattr(ticker, "turnover_24h", None) if ticker else None
            if floor and (turnover or 0.0) < floor:
                continue
            entry = instrument.as_dict()
            entry["turnover_24h"] = round_or_none(turnover, 2)
            entry["bid"] = getattr(ticker, "bid", None) if ticker else None
            entry["ask"] = getattr(ticker, "ask", None) if ticker else None
            spread = getattr(ticker, "spread_bps", None) if ticker else None
            entry["spread_bps"] = round_or_none(spread, 3)
            matched.append(entry)

        if order == "symbol":
            matched.sort(key=lambda row: row["symbol"])
        elif order == "slippage":
            matched.sort(key=lambda row: (row["spread_bps"] is None, row["spread_bps"] or 0.0))
        else:
            matched.sort(key=lambda row: (row["turnover_24h"] or 0.0), reverse=True)

        payload: dict[str, Any] = {
            "venue": market.venue_name,
            "total": len(table),
            "matched": len(matched),
            "sort": order,
            "instruments": matched[:count],
        }
        if not matched:
            payload["notes"] = [loc.t("msg.no_instruments")]
        if ticker_error:
            payload["unavailable"] = {"tickers": {"error": ticker_error, "message": loc.t(f"err.{ticker_error}")}}
            payload["partial_note"] = loc.t(
                "msg.partial", count=1, symbols="24h turnover"
            )
        return payload

    # ------------------------------------------------------------- venues #
    @server.tool(
        name="list_venues",
        title=loc.t("tool.list_venues.title"),
        description=loc.t("tool.list_venues.description"),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
    )
    async def list_venues(
        probe: Annotated[bool | str, described("param.probe")] = True,
    ) -> dict[str, Any]:
        """The venues this server can read, with health when asked."""
        try:
            live = _flag_arg(probe, "probe", default=True)
        except _BadInput as bad:
            return bad.payload(loc)

        rows: list[dict[str, Any]] = []
        for name, venue in market.registered().items():
            row: dict[str, Any] = {
                "name": name,
                "docs": getattr(venue, "docs", ""),
                "whole_market_scan": bool(getattr(venue, "market_scan", True)),
                "assumed_fee_bps": DEFAULT_FEE_BPS,
                "depth_limit": DEPTH_LIMIT,
            }
            rows.append(row)
            if live:
                await _probe(venue, row)

        return {
            "default": market.venue_name,
            "count": len(rows),
            "venues": rows,
            "note": loc.t("msg.fee_hint", fee_bps=_num(DEFAULT_FEE_BPS)),
        }

    return server


async def _probe(venue: Any, row: dict[str, Any]) -> None:
    """Ask one venue for its whole market and its pair table; never raise."""
    started = time.perf_counter()
    try:
        tickers = await asyncio.wait_for(venue.tickers(), timeout=GATHER_TIMEOUT)
        instruments = await asyncio.wait_for(venue.instruments(), timeout=GATHER_TIMEOUT)
        row["probe"] = {
            "ok": True,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "pairs": len(tickers),
            "instruments": len(instruments),
        }
    except asyncio.TimeoutError:
        row["probe"] = {
            "ok": False,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "error": "timeout",
        }
    except UpstreamError as exc:
        code = exc.code if exc.code in FAILURE_CODES else "upstream_unavailable"
        row["probe"] = {
            "ok": False,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "error": code,
        }
    except Exception as exc:  # pragma: no cover - a probe must never kill the call
        row["probe"] = {
            "ok": False,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "error": "internal",
            "detail": str(exc)[:200],
        }


def main() -> None:
    transport = os.environ.get("MCP_TRANSPORT", "stdio").strip().lower() or "stdio"
    if transport in ("http", "streamable_http"):
        transport = "streamable-http"
    if transport not in ("stdio", "sse", "streamable-http"):
        transport = "stdio"
    build_server().run(transport=transport)


if __name__ == "__main__":  # pragma: no cover
    main()
