"""CLI: python -m stops.cli tickets/tickets_tt_20261108.csv

Reads tickets, loads 4h candles (live from the public Bitunix API, or offline
from --candles-dir/<SYMBOL>_4h.csv), writes <input>_stops.csv and prints a
Markdown summary. Never places orders.
"""
from __future__ import annotations

import argparse
import csv
import math
import sys
from pathlib import Path

from . import bitunix, sources
from .bitunix import Candle
from .calc import Params, Ticket, evaluate

REQUIRED = ["ticket_id", "symbol", "side", "limit1_price", "limit1_size_usdt",
            "limit2_price", "limit2_size_usdt", "take_100d_extreme"]
PRICE_COLS = {"avg_entry", "deep_limit", "swing_price", "stop_struct", "stop_3pct", "recommended_stop"}
PCT_COLS = {"stop_struct_dist_pct", "stop_3pct_dist_pct", "atr4h_pct"}
USD_COLS = {"risk_struct_usdt", "risk_struct_l1_usdt", "risk_3pct_usdt", "risk_3pct_l1_usdt"}
RR_COLS = {"rr_struct", "rr_3pct"}


def fmt_price(x: float | None) -> str:
    if x is None:
        return ""
    if x == 0:
        return "0"
    decimals = max(2, 5 - int(math.floor(math.log10(abs(x)))))
    return f"{x:.{decimals}f}".rstrip("0").rstrip(".")


def fmt(col: str, v) -> str:
    if v is None:
        return ""
    if col in PRICE_COLS:
        return fmt_price(v)
    if col in PCT_COLS or col in RR_COLS:
        return f"{v:.2f}"
    if col in USD_COLS:
        return f"{v:.2f}"
    return str(v)


LONG_FMT = ["ticket_id", "symbol", "side", "limit_no", "limit_price"]  # one row per limit (Hash Hedge / TT CLUB export)


TT_FMT = ["symbol", "side", "limit", "price", "qty", "take_100d_extreme"]  # tickets_tt_YYYYMMDD.csv (08.11 session)


def _tt_row(r: dict) -> dict:
    """Map a TT-club row (symbol,side,limit,price,qty,stop_3pct,...) onto the long format.

    The file has no ticket id: a ticket is symbol + side (e.g. RENDERUSDT has a LONG and a SHORT ticket).
    """
    return {**r, "ticket_id": f"{r['symbol'].strip().upper()}_{r['side'].strip().upper()}",
            "limit_no": r["limit"], "limit_price": r["price"], "stop": r.get("stop_3pct", ""),
            "note_in_ticket": r.get("note", "")}


def _f(v: str | None) -> float | None:
    v = (v or "").strip()
    return float(v) if v else None


def read_tickets(path: Path) -> tuple[list[Ticket], list[str]]:
    """Wide format (one row per ticket) or long format (one row per limit, grouped by ticket_id)."""
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        header = reader.fieldnames or []
        rows = list(reader)
    if all(c in header for c in LONG_FMT):
        return _read_long(rows, path)
    if all(c in header for c in TT_FMT):
        return _read_long([_tt_row(r) for r in rows], path)
    missing = [c for c in REQUIRED if c not in header]
    if missing:
        raise SystemExit(f"{path}: нет колонок {missing}")
    tickets = [Ticket(
        ticket_id=r["ticket_id"], symbol=r["symbol"].strip().upper(), side=r["side"].strip().lower(),
        limit1_price=float(r["limit1_price"]), limit1_size_usdt=float(r["limit1_size_usdt"]),
        limit2_price=float(r["limit2_price"]), limit2_size_usdt=float(r["limit2_size_usdt"]),
        take=float(r["take_100d_extreme"]), extra=r,
    ) for r in rows]
    return tickets, header


def _read_long(rows: list[dict], path: Path) -> tuple[list[Ticket], list[str]]:
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(r["ticket_id"], []).append(r)
    tickets = []
    for tid, legs in groups.items():
        legs.sort(key=lambda r: int(float(r["limit_no"])))
        if len(legs) != 2:
            raise SystemExit(f"{path}: тикет {tid}: ожидалось 2 лимитки, найдено {len(legs)}")
        sizes = []
        for r in legs:
            size = _f(r.get("notional_usd"))
            if size is None and _f(r.get("qty")) is not None:
                size = _f(r["qty"]) * float(r["limit_price"])
            if size is None:
                raise SystemExit(f"{path}: тикет {tid}: нет notional_usd/qty")
            sizes.append(size)
        take = _f(legs[0].get("take_100d_extreme")) or _f(legs[0].get("take_last"))
        if take is None:
            raise SystemExit(f"{path}: тикет {tid}: нет take_100d_extreme/take_last")
        a, b = legs
        extra = {"ticket_id": tid, "symbol": a["symbol"], "side": a["side"],
                 "limit1_price": a["limit_price"], "limit1_size_usdt": f"{sizes[0]:.2f}",
                 "limit2_price": b["limit_price"], "limit2_size_usdt": f"{sizes[1]:.2f}",
                 "take_100d_extreme": f"{take}", "stop_in_ticket": a.get("stop", ""),
                 "note_in_ticket": " | ".join(x for x in {r.get("note_in_ticket", "") for r in legs} if x)}
        tickets.append(Ticket(tid, a["symbol"].strip().upper(), a["side"].strip().lower(),
                              float(a["limit_price"]), sizes[0], float(b["limit_price"]), sizes[1], take, extra))
    return tickets, list(REQUIRED) + ["stop_in_ticket", "note_in_ticket"]


def _parse_time(v: str) -> int:
    """Unix seconds / milliseconds or ISO-8601 string -> ms UTC."""
    from datetime import datetime, timezone
    v = v.strip()
    try:
        x = float(v)
        return int(x if x > 1e11 else x * 1000)
    except ValueError:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)


def load_candles_csv(path: Path) -> list[Candle]:
    """CSV with a time column (time_ms | timestamp | time | date) and open, high, low, close.

    Covers the repo's own format and TradingView "Export chart data" (time as unix
    seconds or ISO, column names case-insensitive).
    """
    out = []
    with path.open(newline="", encoding="utf-8-sig") as f:
        for raw in csv.DictReader(f):
            r = {(k or "").strip().lower(): v for k, v in raw.items()}
            tcol = next((c for c in ("time_ms", "timestamp", "time", "date", "datetime") if r.get(c)), None)
            if tcol is None:
                raise SystemExit(f"{path}: нет колонки времени")
            out.append(Candle(_parse_time(r[tcol]), float(r["open"]), float(r["high"]),
                              float(r["low"]), float(r["close"])))
    out.sort(key=lambda c: c.time_ms)
    return out


def find_candles_file(d: Path, symbol: str) -> Path | None:
    """<SYMBOL>_4h.csv, or a TradingView export like 'BITUNIX_LTCUSDT.P, 240_ab12c.csv'."""
    exact = d / f"{symbol}_4h.csv"
    if exact.exists():
        return exact
    for p in sorted(d.glob("*.csv")):
        name = p.name.upper()
        tv_sym = name.split(",")[0].split("_", 1)[-1].split(".")[0]
        if tv_sym == symbol and ", 240" in name:
            return p
    return None


def get_candles(symbol: str, args) -> tuple[list[Candle] | None, str, str]:
    """Return candles, the source label, and an error note."""
    if args.candles_dir:
        p = find_candles_file(Path(args.candles_dir), symbol)
        if p is None:
            return None, "", f"нет файла {symbol}_4h.csv"
        return load_candles_csv(p), f"file:{p.name}", ""
    order = [x.strip() for x in args.source.split(",") if x.strip()]
    candles, used, errors = sources.fetch_first_available(order, symbol, "4h", args.bars)
    if not candles:
        return None, "", "; ".join(errors)
    return candles, used, ""


def run(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("tickets", type=Path)
    ap.add_argument("-o", "--out", type=Path)
    ap.add_argument("--candles-dir", help="offline: <dir>/<SYMBOL>_4h.csv instead of the API")
    ap.add_argument("--source", default="gate,bitunix,binance,bybit",
                    help="candle sources in order of preference, comma-separated: " + ",".join(sources.SOURCES))
    ap.add_argument("--bars", type=int, default=1500,
                    help="4h bars to load (1500 = ~250 days; Bitunix returns at most 200 per request)")
    ap.add_argument("--pivot-k", type=int, default=Params.pivot_k)
    ap.add_argument("--buffer-pct", type=float, default=Params.buffer_pct)
    ap.add_argument("--min-gap-pct", type=float, default=Params.min_gap_pct)
    ap.add_argument("--pct-stop", type=float, default=Params.pct_stop)
    ap.add_argument("--max-struct-dist-pct", type=float, default=Params.max_struct_dist_pct)
    ap.add_argument("--min-atr-mult", type=float, default=1.5,
                    help="structural stop at least N x ATR(14,4h) from avg entry (0 = off; agreed 29.11: 1.5)")
    ap.add_argument("--max-swing-age-days", type=float, default=90.0,
                    help="ignore swings older than N days (0 = off; agreed 29.11: 90)")
    args = ap.parse_args(argv)
    params = Params(args.pivot_k, args.buffer_pct, args.min_gap_pct, args.pct_stop, args.max_struct_dist_pct,
                    args.min_atr_mult, args.max_swing_age_days)

    tickets, header = read_tickets(args.tickets)
    out_path = args.out or args.tickets.with_name(args.tickets.stem + "_stops.csv")
    cache: dict[str, tuple[list[Candle] | None, str, str]] = {}
    rows = []
    for t in tickets:
        if t.symbol not in cache:
            cache[t.symbol] = get_candles(t.symbol, args)
        candles, used, err = cache[t.symbol]
        res = evaluate(t, candles, params)
        res["candles_source"] = used
        if err:
            res["note"] = "; ".join(x for x in (err, res["note"]) if x)
        rows.append((t, res))

    new_cols = list(rows[0][1].keys()) if rows else []
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header + [c for c in new_cols if c not in header])
        for t, res in rows:
            w.writerow([t.extra[c] for c in header] + [fmt(c, res[c]) for c in new_cols if c not in header])

    used = sorted({r["candles_source"] for _, r in rows if r["candles_source"]})
    print(f"Источник свечей 4ч: {', '.join(used) or 'нет'}\n")
    print(summary_markdown(rows))
    print(f"\nЗаписано: {out_path}", file=sys.stderr)
    return 0


def summary_markdown(rows) -> str:
    lines = ["| ticket | symbol | side | стоп структура | % | риск $ | R:R | стоп 3% | % | риск $ | R:R | выбран | заметка |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for t, r in rows:
        lines.append("| " + " | ".join([
            t.ticket_id, t.symbol, t.side,
            fmt("stop_struct", r["stop_struct"]), fmt("stop_struct_dist_pct", r["stop_struct_dist_pct"]),
            fmt("risk_struct_usdt", r["risk_struct_usdt"]), fmt("rr_struct", r["rr_struct"]),
            fmt("stop_3pct", r["stop_3pct"]), fmt("stop_3pct_dist_pct", r["stop_3pct_dist_pct"]),
            fmt("risk_3pct_usdt", r["risk_3pct_usdt"]), fmt("rr_3pct", r["rr_3pct"]),
            r["stop_method"], r["note"],
        ]) + " |")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(run())
