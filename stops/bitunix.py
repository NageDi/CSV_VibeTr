"""Minimal read-only client for the public Bitunix futures market API.

Only the public kline endpoint is used: no API keys, no signed requests,
no order placement.
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

BASE_URL = "https://fapi.bitunix.com"
KLINE_PATH = "/api/v1/futures/market/kline"
INTERVAL_MS = {"1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}
MAX_LIMIT = 200


@dataclass(frozen=True)
class Candle:
    time_ms: int  # candle open time, UTC, milliseconds
    open: float
    high: float
    low: float
    close: float


def parse_klines(payload: dict) -> list[Candle]:
    """Parse a Bitunix kline response into candles sorted by time (oldest first)."""
    if payload.get("code") not in (0, "0"):
        raise RuntimeError(f"Bitunix error: code={payload.get('code')} msg={payload.get('msg')}")
    rows = payload.get("data") or []
    candles = [
        Candle(
            time_ms=int(r["time"]),
            open=float(r["open"]),
            high=float(r["high"]),
            low=float(r["low"]),
            close=float(r["close"]),
        )
        for r in rows
    ]
    candles.sort(key=lambda c: c.time_ms)
    return candles


def drop_unclosed(candles: list[Candle], interval: str, now_ms: int | None = None) -> list[Candle]:
    """Remove the candle that is still forming: swings must be built on closed bars only."""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    step = INTERVAL_MS[interval]
    return [c for c in candles if c.time_ms + step <= now_ms]


def fetch_klines(symbol: str, interval: str = "4h", limit: int = MAX_LIMIT,
                 end_time_ms: int | None = None, timeout: float = 15.0) -> list[Candle]:
    params = {"symbol": symbol, "interval": interval, "limit": min(limit, MAX_LIMIT)}
    if end_time_ms is not None:
        params["endTime"] = end_time_ms
    url = f"{BASE_URL}{KLINE_PATH}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "csv-vibetr-stops/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (fixed https host)
        payload = json.loads(resp.read().decode("utf-8"))
    return parse_klines(payload)
