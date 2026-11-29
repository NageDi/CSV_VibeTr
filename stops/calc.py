"""Two stop variants per ticket: structural (beyond a 4h swing) and fixed 3% from the limit.

Conventions
-----------
* A ticket has two limit orders. For a long the "deep" limit is the lower one,
  for a short the higher one. Both stops are placed beyond the deep limit.
* Sizes are USDT notional per limit, so qty_i = size_i / price_i.
* Risk and R:R are computed for the full fill (both limits) and for a fill of
  the first (nearest) limit only.
* Take = take_100d_extreme (already agreed, not recalculated here).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from .bitunix import Candle


@dataclass(frozen=True)
class Params:
    pivot_k: int = 3            # bars on each side that a swing must dominate
    buffer_pct: float = 0.3     # stop placed this % beyond the swing extreme
    min_gap_pct: float = 0.5    # swing must be at least this % beyond the deep limit
    pct_stop: float = 3.0       # fixed stop, % from the deep limit
    max_struct_dist_pct: float = 6.0  # structural stop wider than this (from avg entry) is rejected


@dataclass
class Ticket:
    ticket_id: str
    symbol: str
    side: str
    limit1_price: float
    limit1_size_usdt: float
    limit2_price: float
    limit2_size_usdt: float
    take: float
    extra: dict = field(default_factory=dict)

    @property
    def is_long(self) -> bool:
        return self.side.lower() in ("long", "buy")

    @property
    def deep_price(self) -> float:
        return min(self.limit1_price, self.limit2_price) if self.is_long else max(self.limit1_price, self.limit2_price)

    @property
    def near_price(self) -> float:
        return max(self.limit1_price, self.limit2_price) if self.is_long else min(self.limit1_price, self.limit2_price)

    def legs(self) -> list[tuple[float, float]]:
        return [(self.limit1_price, self.limit1_size_usdt), (self.limit2_price, self.limit2_size_usdt)]

    def near_leg(self) -> tuple[float, float]:
        return min(self.legs(), key=lambda leg: abs(leg[0] - self.near_price))

    def avg_entry(self) -> float:
        qty = sum(s / p for p, s in self.legs())
        return sum(s for _, s in self.legs()) / qty


def find_swings(candles: list[Candle], k: int, lows: bool) -> list[Candle]:
    """Confirmed pivot lows (lows=True) or pivot highs: extreme among k bars on each side."""
    out = []
    for i in range(k, len(candles) - k):
        window = candles[i - k:i + k + 1]
        if lows:
            v = candles[i].low
            if v == min(c.low for c in window) and all(c.low > v for c in candles[i - k:i]):
                out.append(candles[i])
        else:
            v = candles[i].high
            if v == max(c.high for c in window) and all(c.high < v for c in candles[i - k:i]):
                out.append(candles[i])
    return out


def structural_stop(t: Ticket, candles: list[Candle], p: Params) -> tuple[float | None, Candle | None]:
    """Nearest swing beyond the deep limit (by price), with min gap; stop = swing +- buffer."""
    swings = find_swings(candles, p.pivot_k, lows=t.is_long)
    deep = t.deep_price
    if t.is_long:
        level = deep * (1 - p.min_gap_pct / 100)
        cands = [c for c in swings if c.low < level]
        if not cands:
            return None, None
        sw = max(cands, key=lambda c: c.low)
        return sw.low * (1 - p.buffer_pct / 100), sw
    level = deep * (1 + p.min_gap_pct / 100)
    cands = [c for c in swings if c.high > level]
    if not cands:
        return None, None
    sw = min(cands, key=lambda c: c.high)
    return sw.high * (1 + p.buffer_pct / 100), sw


def pct_stop(t: Ticket, p: Params) -> float:
    k = p.pct_stop / 100
    return t.deep_price * (1 - k) if t.is_long else t.deep_price * (1 + k)


def risk_usdt(legs: list[tuple[float, float]], stop: float) -> float:
    return sum(size / price * abs(price - stop) for price, size in legs)


def metrics(t: Ticket, stop: float | None) -> dict:
    if stop is None:
        return {"dist_pct": None, "risk_usdt": None, "risk1_usdt": None, "rr": None}
    avg = t.avg_entry()
    dist = abs(avg - stop) / avg * 100
    reward = (t.take - avg) if t.is_long else (avg - t.take)
    rr = reward / abs(avg - stop) if avg != stop else None
    return {
        "dist_pct": dist,
        "risk_usdt": risk_usdt(t.legs(), stop),
        "risk1_usdt": risk_usdt([t.near_leg()], stop),
        "rr": rr,
    }


def evaluate(t: Ticket, candles: list[Candle] | None, p: Params = Params()) -> dict:
    notes = []
    avg = t.avg_entry()
    if (t.is_long and t.take <= avg) or (not t.is_long and t.take >= avg):
        notes.append("тейк не по ту сторону от входа")

    s_struct, swing = (None, None)
    if candles:
        s_struct, swing = structural_stop(t, candles, p)
        if s_struct is None:
            notes.append("нет свинга 4ч за лимиткой в окне свечей")
    else:
        notes.append("нет свечей")
    s_pct = pct_stop(t, p)
    m_s, m_p = metrics(t, s_struct), metrics(t, s_pct)

    if s_struct is not None and m_s["dist_pct"] <= p.max_struct_dist_pct:
        method, rec = "struct", s_struct
    else:
        method, rec = "3pct", s_pct
        if s_struct is not None:
            notes.append(f"стоп по структуре шире {p.max_struct_dist_pct:g}% от средней: взят 3%, он внутри структуры")

    if s_struct is not None:
        tighter = "struct" if m_s["dist_pct"] < m_p["dist_pct"] else "3pct"
    else:
        tighter = ""

    row = {
        "avg_entry": avg,
        "deep_limit": t.deep_price,
        "swing_price": (swing.low if t.is_long else swing.high) if swing else None,
        "swing_time_utc": datetime.fromtimestamp(swing.time_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M") if swing else "",
        "stop_struct": s_struct,
        "stop_struct_dist_pct": m_s["dist_pct"],
        "risk_struct_usdt": m_s["risk_usdt"],
        "risk_struct_l1_usdt": m_s["risk1_usdt"],
        "rr_struct": m_s["rr"],
        "stop_3pct": s_pct,
        "stop_3pct_dist_pct": m_p["dist_pct"],
        "risk_3pct_usdt": m_p["risk_usdt"],
        "risk_3pct_l1_usdt": m_p["risk1_usdt"],
        "rr_3pct": m_p["rr"],
        "tighter": tighter,
        "recommended_stop": rec,
        "stop_method": method,
        "note": "; ".join(notes),
    }
    return row
