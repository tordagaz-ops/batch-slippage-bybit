"""Record live Bybit exchanges into ``tests/fixtures/venues.json``.

Run once, from the app directory, with the network available::

    .\\.venv\\Scripts\\python.exe _record.py

The recording is trimmed so the fixture stays small enough to live in the
repository while keeping the real payload shapes: tickers and instruments keep
only the pairs the tests use, and each order book keeps its first 40 levels per
side. Everything else (field names, string numbers, ``retCode`` envelopes) is
exactly what the venue sent.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx

from mcp_batch_slippage.venues import BybitSpot

OUT = Path("tests/fixtures/venues.json")

#: Pairs kept in the tickers and instruments tables.
KEEP = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "PEPEUSDT")
#: Pairs whose order book is recorded, with the depth limits used in tests.
BOOKS = (
    ("BTCUSDT", 200),
    ("BTCUSDT", 50),
    ("ETHUSDT", 200),
    ("SOLUSDT", 200),
    ("NOPEUSDT", 200),
)
LEVELS_KEPT = 40


def trim_tickers(body: dict) -> dict:
    rows = (body.get("result") or {}).get("list") or []
    kept = [row for row in rows if str(row.get("symbol")) in KEEP]
    body["result"]["list"] = kept
    return body


def trim_instruments(body: dict) -> dict:
    rows = (body.get("result") or {}).get("list") or []
    kept = [row for row in rows if str(row.get("symbol")) in KEEP]
    body["result"]["list"] = kept
    body["result"]["nextPageCursor"] = ""
    return body


def trim_book(body: dict) -> dict:
    result = body.get("result")
    if not isinstance(result, dict):
        return body
    for side in ("b", "a"):
        rows = result.get(side)
        if isinstance(rows, list):
            result[side] = rows[:LEVELS_KEPT]
    return body


class Recorder(httpx.AsyncBaseTransport):
    """Passes everything through to the network and keeps a trimmed copy."""

    def __init__(self) -> None:
        self.inner = httpx.AsyncHTTPTransport()
        self.calls: dict[str, dict[str, object]] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self.inner.handle_async_request(request)
        await response.aread()
        key = f"{request.url.path}?{request.url.query.decode()}"
        try:
            body = json.loads(response.content)
        except ValueError:
            body = None
        if isinstance(body, dict):
            if request.url.path.endswith("/tickers"):
                body = trim_tickers(body)
            elif request.url.path.endswith("/instruments-info"):
                body = trim_instruments(body)
            elif request.url.path.endswith("/orderbook"):
                body = trim_book(body)
        self.calls[key] = {
            "status": response.status_code,
            "url": str(request.url),
            "body": body,
        }
        return response

    async def aclose(self) -> None:
        await self.inner.aclose()


async def main() -> int:
    recorder = Recorder()
    venue = BybitSpot(transport=recorder)
    report: list[str] = []
    try:
        tickers = await venue.tickers()
        report.append(f"tickers ok ({len(tickers)} pairs kept)")
        instruments = await venue.instruments()
        report.append(f"instruments ok ({len(instruments)} pairs kept)")
        for symbol, limit in BOOKS:
            try:
                ladder = await venue.ladder(symbol, limit)
            except Exception as exc:  # noqa: BLE001 - an unlisted pair is expected here
                report.append(f"book {symbol}/{limit} -> {type(exc).__name__}: {exc}")
                continue
            report.append(
                f"book {symbol}/{limit} ok ({len(ladder.bids)} bids, {len(ladder.asks)} asks)"
            )
    finally:
        await venue.aclose()

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps(recorder.calls, ensure_ascii=False, indent=1, sort_keys=True),
        encoding="utf-8",
    )
    print(f"recorded {len(recorder.calls)} exchanges -> {OUT}")
    print(f"size {OUT.stat().st_size / 1024:.0f} KiB")
    for line in report:
        print("  ", line)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
