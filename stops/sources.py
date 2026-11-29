"""Switchable public candle sources (read-only, no API keys).

Prices differ slightly between venues, so the source used is written into
the output (`candles_source`). Ticket symbols are in Bitunix/Binance style
(e.g. LTCUSDT, 1000SHIBUSDT); each source maps them to its own naming.
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from typing import Callable

from . import bitunix
from .bitunix import Candle

UA = {"User-Agent": "csv-vibetr-stops/1.0"}


def _get(url: str, timeout: float = 15.0):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (fixed https hosts)
        return json.loads(resp.read().decode("utf-8"))


def split_1000(symbol: str) -> tuple[str, float]:
    """'1000SHIBUSDT' -> ('SHIBUSDT', 1000.0); 'LTCUSDT' -> ('LTCUSDT', 1.0)."""
    if symbol.startswith("1000") and len(symbol) > 8:
        return symbol[4:], 1000.0
    return symbol, 1.0


def scale(candles: list[Candle], k: float) -> list[Candle]:
    if k == 1.0:
        return candles
    return [Candle(c.time_ms, c.open * k, c.high * k, c.low * k, c.close * k) for c in candles]


# ---- parsers (pure, unit-tested) ----------------------------------------------------------

def parse_gate(rows: list[dict]) -> list[Candle]:
    out = [Candle(int(r["t"]) * 1000, float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"])) for r in rows]
    return sorted(out, key=lambda c: c.time_ms)


def parse_binance(rows: list[list]) -> list[Candle]:
    out = [Candle(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in rows]
    return sorted(out, key=lambda c: c.time_ms)


def parse_bybit(payload: dict) -> list[Candle]:
    if payload.get("retCode") not in (0, "0"):
        raise RuntimeError(f"Bybit error: {payload.get('retCode')} {payload.get('retMsg')}")
    rows = (payload.get("result") or {}).get("list") or []
    return parse_binance(rows)  # same column order, but returned newest first


# ---- fetchers -------------------------------------------------------------------------------

def fetch_bitunix(symbol: str, interval: str, limit: int) -> list[Candle]:
    return bitunix.fetch_klines(symbol, interval, limit)


def fetch_gate(symbol: str, interval: str, limit: int) -> list[Candle]:
    base, k = split_1000(symbol)
    contract = base[:-4] + "_USDT" if base.endswith("USDT") else base
    q = urllib.parse.urlencode({"contract": contract, "interval": interval, "limit": min(limit, 2000)})
    return scale(parse_gate(_get(f"https://api.gateio.ws/api/v4/futures/usdt/candlesticks?{q}")), k)


def fetch_binance(symbol: str, interval: str, limit: int) -> list[Candle]:
    q = urllib.parse.urlencode({"symbol": symbol, "interval": interval, "limit": min(limit, 1500)})
    return parse_binance(_get(f"https://fapi.binance.com/fapi/v1/klines?{q}"))


def fetch_bybit(symbol: str, interval: str, limit: int) -> list[Candle]:
    iv = {"1h": "60", "4h": "240", "1d": "D"}[interval]
    q = urllib.parse.urlencode({"category": "linear", "symbol": symbol, "interval": iv, "limit": min(limit, 1000)})
    return parse_bybit(_get(f"https://api.bybit.com/v5/market/kline?{q}"))


SOURCES: dict[str, Callable[[str, str, int], list[Candle]]] = {
    "bitunix": fetch_bitunix,
    "gate": fetch_gate,
    "binance": fetch_binance,
    "bybit": fetch_bybit,
}


def fetch(source: str, symbol: str, interval: str = "4h", limit: int = 200) -> list[Candle]:
    if source not in SOURCES:
        raise ValueError(f"unknown source {source!r}, choose from {sorted(SOURCES)}")
    return bitunix.drop_unclosed(SOURCES[source](symbol, interval, limit), interval)


def fetch_first_available(sources: list[str], symbol: str, interval: str = "4h",
                          limit: int = 200) -> tuple[list[Candle], str, list[str]]:
    """Try sources in order; return candles, the source that answered, and errors from the others."""
    errors = []
    for s in sources:
        try:
            c = fetch(s, symbol, interval, limit)
            if c:
                return c, s, errors
            errors.append(f"{s}: пусто")
        except Exception as e:  # network, unknown symbol, API error
            errors.append(f"{s}: {e}")
    return [], "", errors
