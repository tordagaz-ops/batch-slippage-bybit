"""The arithmetic of filling an order against a book, and of planning a batch.

Everything here is pure: levels in, numbers out. Venue quirks live in
``bybit.py`` and are reduced to one object, ``Instrument``, before they reach
this module.

Three definitions decide whether the answers are honest:

``mid``
    The midpoint of the touch. Slippage is always measured against it, so a
    number on this server means "how much worse than the fair price did I do",
    not "how far from the last trade".

``slippage_bps``
    Adverse, in basis points of the mid. Buy: ``(vwap - mid) / mid * 10000``.
    Sell: ``(mid - vwap) / mid * 10000``. Positive is always a cost, so a row
    that reads 12.4 costs you 12.4 basis points whether you are buying or
    selling. Half the spread is already inside it, because the best ask is above
    the mid on every venue that has a spread at all.

``total_cost_bps``
    ``slippage_bps + fee_bps``. The fee is charged once per side, as the venue
    charges it. This is the number to compare against whatever edge you think
    you have.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Iterable, Sequence

BPS = 10_000.0
QUOTE = "USDT"

_SPLIT = re.compile(r"[\s/_\-]+")
_ALIASES = {"USDT": "USDT", "USDC": "USDC"}


# --------------------------------------------------------------------------- #
# Symbols
# --------------------------------------------------------------------------- #


def normalize_symbol(raw: object) -> str | None:
    """``btc-usdt``, ``BTCUSDT`` and `` btc/usdt `` all become ``BTC/USDT``."""
    if not isinstance(raw, str):
        return None
    text = raw.strip().upper()
    if not text:
        return None
    if "/" in text:
        base, _, quote = text.partition("/")
        base, quote = base.strip(), quote.strip()
    elif "-" in text:
        base, _, quote = text.partition("-")
        base, quote = base.strip(), quote.strip()
    elif "_" in text:
        base, _, quote = text.partition("_")
        base, quote = base.strip(), quote.strip()
    else:
        for suffix in ("USDT", "USDC", "USD", "BTC", "ETH"):
            if text.endswith(suffix) and len(text) > len(suffix):
                base, quote = text[: -len(suffix)], suffix
                break
        else:
            return None
    if not base or not quote:
        return None
    if not all(part.isalnum() for part in _SPLIT.split(f"{base}{quote}")):
        return None
    if not base.replace(".", "").isalnum():
        return None
    return f"{base}/{quote}"


def split_symbol(symbol: str) -> tuple[str, str]:
    base, _, quote = symbol.partition("/")
    return base, quote


def quote_symbol(symbol: str) -> str:
    return split_symbol(symbol)[1]


def venue_symbol(symbol: str) -> str:
    """Bybit spells a spot pair without punctuation: ``BTC/USDT`` → ``BTCUSDT``."""
    return symbol.replace("/", "")


def base_asset(symbol: str) -> str:
    return split_symbol(symbol)[0]


# --------------------------------------------------------------------------- #
# The book
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Ladder:
    """One side of the market, as the venue published it."""

    symbol: str
    bids: tuple[tuple[float, float], ...]
    asks: tuple[tuple[float, float], ...]
    fetched_at_ms: int = 0

    @property
    def best_bid(self) -> float | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self) -> float | None:
        bid, ask = self.best_bid, self.best_ask
        if bid is None or ask is None or bid <= 0 or ask <= 0:
            return None
        return (bid + ask) / 2.0

    @property
    def spread_bps(self) -> float | None:
        bid, ask, mid = self.best_bid, self.best_ask, self.mid
        if bid is None or ask is None or not mid:
            return None
        return (ask - bid) / mid * BPS

    def levels(self, side: str) -> tuple[tuple[float, float], ...]:
        """The levels a ``buy`` or ``sell`` would eat, best price first.

        An unknown side raises rather than falling back to one of them: silently
        pricing a sell out of the asks is exactly the kind of error this server
        exists to make impossible.
        """
        if side == "buy":
            return self.asks
        if side == "sell":
            return self.bids
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")

    def as_dict(self, levels: int = 5) -> dict:
        return {
            "symbol": self.symbol,
            "best_bid": round_price(self.best_bid),
            "best_ask": round_price(self.best_ask),
            "mid": round_price(self.mid),
            "spread_bps": _round(self.spread_bps, 3),
            "levels": {"bids": len(self.bids), "asks": len(self.asks)},
            "top_bids": [[round_price(p), _round(s)] for p, s in self.bids[:levels]],
            "top_asks": [[round_price(p), _round(s)] for p, s in self.asks[:levels]],
        }


@dataclass(frozen=True, slots=True)
class Fill:
    """What a notional actually bought or sold, walking the book."""

    requested_usd: float
    spent_usd: float
    quantity: float
    vwap: float | None
    levels_used: int
    complete: bool
    worst_price: float | None

    @property
    def shortfall_usd(self) -> float:
        return max(0.0, self.requested_usd - self.spent_usd)


def walk(levels: Sequence[tuple[float, float]], notional_usd: float) -> Fill:
    """Fill ``notional_usd`` by eating levels from the top, in order."""
    requested = max(0.0, float(notional_usd))
    remaining = requested
    spent = 0.0
    quantity = 0.0
    used = 0
    worst: float | None = None
    for price, size in levels:
        if remaining <= 1e-9 or price <= 0 or size <= 0:
            continue
        available = price * size
        take = min(available, remaining)
        if take <= 0:
            continue
        quantity += take / price
        spent += take
        remaining -= take
        used += 1
        worst = price
        if remaining <= 1e-9:
            break
    return Fill(
        requested_usd=requested,
        spent_usd=spent,
        quantity=quantity,
        vwap=(spent / quantity) if quantity else None,
        levels_used=used,
        complete=remaining <= max(1e-6, requested * 1e-9),
        worst_price=worst,
    )


def adverse_bps(price: float, mid: float, side: str) -> float:
    """How far ``price`` is from the mid, in the direction that hurts.

    Positive is a cost and negative is a gift, for both sides: a buy above the mid
    and a sell below it both cost the same number of basis points.
    """
    if mid <= 0:
        return 0.0
    if side == "buy":
        return (price - mid) / mid * BPS
    if side == "sell":
        return (mid - price) / mid * BPS
    raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")


def notional_within(levels: Sequence[tuple[float, float]], mid: float, side: str, budget_bps: float) -> float:
    """How many dollars this side can absorb without paying more than the budget.

    The budget applies to the *worst* price touched, not the average, because a
    level is filled whole or not at all in the plan.
    """
    total = 0.0
    for price, size in levels:
        if adverse_bps(price, mid, side) > budget_bps + 1e-9:
            break
        total += price * size
    return total


# --------------------------------------------------------------------------- #
# Instrument filters (Bybit publishes these per pair)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Instrument:
    """The trading rules of one pair, as the venue states them."""

    symbol: str
    venue_symbol: str
    status: str = "Trading"
    tick_size: float = 0.0
    qty_step: float = 0.0
    min_qty: float = 0.0
    max_qty: float = 0.0
    min_amount: float = 0.0
    max_amount: float = 0.0
    # Bybit publishes a tighter ceiling for market orders than for limit ones,
    # because a market order is not allowed to rest. A batch that "fits" the
    # limit ceiling can still be rejected, so both are kept and the tighter one
    # is the one enforced by default.
    max_market_qty: float = 0.0

    def round_qty(self, quantity: float) -> float:
        """Floor a quantity to the venue's step. Never round up: that oversells."""
        if quantity <= 0:
            return 0.0
        step = self.qty_step if self.qty_step > 0 else 0.0
        if not step:
            return quantity
        try:
            steps = (Decimal(str(quantity)) / Decimal(str(step))).to_integral_value(
                rounding=ROUND_DOWN
            )
            return float(steps * Decimal(str(step)))
        except (InvalidOperation, ValueError):
            return quantity

    def reject(self, quantity: float, price: float, market: bool = True) -> str | None:
        """The first venue rule this order would break, or ``None``."""
        if quantity <= 0:
            return "zero_qty"
        if self.min_qty and quantity < self.min_qty - 1e-12:
            return "below_min_qty"
        ceiling = self.max_qty
        if market and self.max_market_qty:
            ceiling = min(ceiling, self.max_market_qty) if ceiling else self.max_market_qty
        if ceiling and quantity > ceiling + 1e-12:
            return "above_max_qty"
        notional = quantity * price
        if self.min_amount and notional < self.min_amount - 1e-9:
            return "below_min_amount"
        if self.max_amount and notional > self.max_amount + 1e-9:
            return "above_max_amount"
        return None

    def as_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "venue_symbol": self.venue_symbol,
            "status": self.status,
            "tick_size": self.tick_size,
            "qty_step": self.qty_step,
            "min_qty": self.min_qty,
            "max_qty": self.max_qty,
            "max_market_qty": self.max_market_qty,
            "min_amount": self.min_amount,
            "max_amount": self.max_amount,
        }


# --------------------------------------------------------------------------- #
# One row of a batch
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class SlippageRow:
    """The cost of pushing one notional through one side of one book."""

    symbol: str
    side: str
    requested_usd: float
    filled_usd: float
    quantity: float
    quantity_sent: float
    vwap: float | None
    mid: float | None
    spread_bps: float | None
    fee_bps: float
    fee_usd: float
    levels_used: int
    complete: bool
    worst_price: float | None
    reject: str | None

    @property
    def slippage_bps(self) -> float | None:
        if self.vwap is None or not self.mid:
            return None
        return adverse_bps(self.vwap, self.mid, self.side)

    @property
    def total_cost_bps(self) -> float | None:
        slip = self.slippage_bps
        return None if slip is None else slip + self.fee_bps

    @property
    def usable(self) -> bool:
        return self.complete and self.reject is None

    def as_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "requested_usd": _round(self.requested_usd, 2),
            "filled_usd": _round(self.filled_usd, 2),
            "quantity": _round(self.quantity),
            "quantity_sent": _round(self.quantity_sent),
            "vwap": round_price(self.vwap),
            "mid": round_price(self.mid),
            "spread_bps": _round(self.spread_bps, 3),
            "slippage_bps": _round(self.slippage_bps, 3),
            "fee_bps": self.fee_bps,
            "fee_usd": _round(self.fee_usd, 4),
            "total_cost_bps": _round(self.total_cost_bps, 3),
            "levels_used": self.levels_used,
            "complete": self.complete,
            "worst_price": round_price(self.worst_price),
            "reject": self.reject,
            "usable": self.usable,
        }


def slippage_row(
    ladder: Ladder,
    side: str,
    notional_usd: float,
    fee_bps: float,
    instrument: Instrument | None = None,
) -> SlippageRow:
    """Price one notional through one side, applying the venue's lot rules.

    Rounding the base quantity *down* to the lot step shrinks the order slightly,
    so the dollars actually spent are ``quantity × vwap`` — not the requested
    notional at a worse price. Recomputing the average price after rounding would
    invent slippage the book never charged; the row keeps the price the book
    quoted and reports the smaller size instead.
    """
    fill = walk(ladder.levels(side), notional_usd)
    mid = ladder.mid
    quantity = fill.quantity
    spent = fill.spent_usd
    reject = None
    if instrument is not None:
        quantity = instrument.round_qty(quantity)
        reject = instrument.reject(quantity, fill.vwap or mid or 0.0)
        if quantity <= 0:
            spent = 0.0
            fill = Fill(fill.requested_usd, 0.0, 0.0, None, fill.levels_used, False, fill.worst_price)
        else:
            spent = quantity * (fill.vwap or 0.0)
    return SlippageRow(
        symbol=ladder.symbol,
        side=side,
        requested_usd=float(notional_usd),
        filled_usd=spent,
        quantity=quantity,
        quantity_sent=fill.quantity,
        vwap=fill.vwap,
        mid=mid,
        spread_bps=ladder.spread_bps,
        fee_bps=fee_bps,
        fee_usd=(spent * fee_bps / BPS) if spent else 0.0,
        levels_used=fill.levels_used,
        complete=fill.complete,
        worst_price=fill.worst_price,
        reject=reject,
    )


# --------------------------------------------------------------------------- #
# Planning a large order as a sequence of child orders
# --------------------------------------------------------------------------- #


def walk_segment(
    levels: Sequence[tuple[float, float]], offset_usd: float, notional_usd: float
) -> Fill:
    """Take ``notional_usd`` from ``levels`` after ``offset_usd`` is already gone.

    A sequence of market orders consumes one book in order: the second child sees
    only what the first left behind. The offset is what makes each child honest
    about its own slice of the depth instead of re-pricing the whole ladder.
    """
    if notional_usd <= 0:
        return Fill(0.0, 0.0, 0.0, None, 0, False, None)
    skip = max(0.0, float(offset_usd))
    remaining = float(notional_usd)
    spent = quantity = 0.0
    used = 0
    worst: float | None = None
    for price, size in levels:
        if price <= 0 or size <= 0:
            continue
        level_usd = price * size
        if skip >= level_usd:
            skip -= level_usd
            continue
        available = level_usd - skip
        skip = 0.0
        take = min(available, remaining)
        if take <= 0:
            continue
        spent += take
        quantity += take / price
        remaining -= take
        used += 1
        worst = price
        if remaining <= 1e-9:
            break
    complete = remaining <= max(1e-9, notional_usd * 1e-9)
    vwap = (spent / quantity) if quantity > 0 else None
    return Fill(float(notional_usd), spent, quantity, vwap, used, complete, worst)


@dataclass(frozen=True, slots=True)
class Slice:
    """One child order of a larger parent order.

    Children run in sequence, so ``slippage_bps`` is what *this* child costs
    against the mid and ``cumulative_bps`` is what everything placed so far
    costs. The second number is the one that decides whether the plan still
    makes sense after the third child.
    """

    index: int
    side: str
    start_usd: float
    end_usd: float
    quantity: float
    quantity_sent: float
    avg_price: float
    slippage_bps: float
    cumulative_bps: float
    levels: int
    within_budget: bool
    complete: bool
    reject: str | None = None

    @property
    def size_usd(self) -> float:
        return self.end_usd - self.start_usd

    def as_dict(self) -> dict:
        return {
            "slice": self.index,
            "side": self.side,
            "size_usd": _round(self.size_usd, 2),
            "start_usd": _round(self.start_usd, 2),
            "end_usd": _round(self.end_usd, 2),
            "quantity": _round(self.quantity),
            "quantity_sent": _round(self.quantity_sent),
            "avg_price": round_price(self.avg_price),
            "slippage_bps": _round(self.slippage_bps, 3),
            "cumulative_bps": _round(self.cumulative_bps, 3),
            "levels": self.levels,
            "within_budget": self.within_budget,
            "complete": self.complete,
            "reject": self.reject,
        }


def plan_slices(
    ladder: Ladder,
    side: str,
    target_usd: float,
    budget_bps: float,
    *,
    max_slices: int = 8,
    instrument: Instrument | None = None,
    size_usd: float | None = None,
) -> tuple[list[Slice], bool]:
    """Cut ``target_usd`` into child orders that respect the venue's ceilings.

    :param size_usd: notional per child; defaults to ``target_usd / max_slices``.
        The venue's market ceiling shrinks it further, because a child larger
        than that would simply be rejected.
    :returns: the children, and whether the target could not be covered.
    """
    mid = ladder.mid
    if mid is None:
        return [], target_usd > 0
    if target_usd <= 0:
        return [], False
    levels = ladder.levels(side)
    cap = max(1, int(max_slices))
    step = float(size_usd) if size_usd else target_usd / cap
    if instrument is not None and instrument.max_market_qty:
        step = min(step, instrument.max_market_qty * mid)
    if step <= 0:
        return [], True

    slices: list[Slice] = []
    offset = spent_total = quantity_total = 0.0
    for index in range(1, cap + 1):
        want = min(step, target_usd - offset)
        if want <= 1e-9:
            break
        fill = walk_segment(levels, offset, want)
        if fill.spent_usd <= 0 or fill.quantity <= 0:
            break
        quantity = fill.quantity
        reject: str | None = None
        if instrument is not None:
            quantity = instrument.round_qty(quantity)
            if quantity <= 0:
                break
            reject = instrument.reject(quantity, fill.vwap or mid)
        offset += fill.spent_usd
        spent_total += fill.spent_usd
        quantity_total += quantity
        cumulative = (
            adverse_bps(spent_total / quantity_total, mid, side) if quantity_total > 0 else 0.0
        )
        slices.append(
            Slice(
                index=index,
                side=side,
                start_usd=offset - fill.spent_usd,
                end_usd=offset,
                quantity=quantity,
                quantity_sent=fill.quantity,
                avg_price=fill.vwap or mid,
                slippage_bps=adverse_bps(fill.vwap or mid, mid, side),
                cumulative_bps=cumulative,
                levels=fill.levels_used,
                within_budget=cumulative <= budget_bps + 1e-9,
                complete=fill.complete,
                reject=reject,
            )
        )
        if not fill.complete:
            break
    return slices, offset < target_usd - 1e-6


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def _round(value: float | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def round_price(value: float | None) -> float | None:
    """Round a price to ten significant digits, not to six decimals.

    PEPE trades near 0.0000041, so rounding to six decimals would turn its price
    into 0.000004 — a 3 % error in the one number the caller came for. Significant
    digits keep a cheap pair's price as exact as an expensive one's.
    """
    if value is None:
        return None
    value = float(value)
    if value == 0.0 or value != value:
        return value
    return float(f"{value:.10g}")


def capacity(ladder: Ladder, side: str, budget_bps: float) -> float:
    """Dollars this side absorbs before the worst price breaks the budget."""
    mid = ladder.mid
    if mid is None:
        return 0.0
    return notional_within(ladder.levels(side), mid, side, budget_bps)


def dedupe(values: Iterable[str]) -> list[str]:
    seen: list[str] = []
    for value in values:
        if value not in seen:
            seen.append(value)
    return seen
