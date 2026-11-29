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

from . import bitunix
from .bitunix import Candle
from .calc import Params, Ticket, evaluate

REQUIRED = ["ticket_id", "symbol", "side", "limit1_price", "limit1_size_usdt",
            "limit2_price", "limit2_size_usdt", "take_100d_extreme"]
PRICE_COLS = {"avg_entry", "deep_limit", "swing_price", "stop_struct", "stop_3pct", "recommended_stop"}
PCT_COLS = {"stop_struct_dist_pct", "stop_3pct_dist_pct"}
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


def read_tickets(path: Path) -> tuple[list[Ticket], list[str]]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        header = reader.fieldnames or []
        missing = [c for c in REQUIRED if c not in header]
        if missing:
            raise SystemExit(f"{path}: нет колонок {missing}")
        tickets = []
        for r in reader:
            tickets.append(Ticket(
                ticket_id=r["ticket_id"], symbol=r["symbol"].strip().upper(), side=r["side"].strip().lower(),
                limit1_price=float(r["limit1_price"]), limit1_size_usdt=float(r["limit1_size_usdt"]),
                limit2_price=float(r["limit2_price"]), limit2_size_usdt=float(r["limit2_size_usdt"]),
                take=float(r["take_100d_extreme"]), extra=r,
            ))
    return tickets, header


def load_candles_csv(path: Path) -> list[Candle]:
    """CSV with columns time_ms (or timestamp ISO), open, high, low, close."""
    from datetime import datetime
    out = []
    with path.open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if "time_ms" in r:
                t = int(r["time_ms"])
            else:
                t = int(datetime.fromisoformat(r["timestamp"]).timestamp() * 1000)
            out.append(Candle(t, float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])))
    out.sort(key=lambda c: c.time_ms)
    return out


def get_candles(symbol: str, args) -> tuple[list[Candle] | None, str]:
    if args.candles_dir:
        p = Path(args.candles_dir) / f"{symbol}_4h.csv"
        if not p.exists():
            return None, f"нет файла {p.name}"
        return load_candles_csv(p), ""
    try:
        c = bitunix.fetch_klines(symbol, "4h", args.bars)
        return bitunix.drop_unclosed(c, "4h"), ""
    except Exception as e:  # network, unknown symbol, API error
        return None, f"Bitunix: {e}"


def run(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("tickets", type=Path)
    ap.add_argument("-o", "--out", type=Path)
    ap.add_argument("--candles-dir", help="offline: <dir>/<SYMBOL>_4h.csv instead of the API")
    ap.add_argument("--bars", type=int, default=200, help="4h bars to load (API max 200 = ~33 days)")
    ap.add_argument("--pivot-k", type=int, default=Params.pivot_k)
    ap.add_argument("--buffer-pct", type=float, default=Params.buffer_pct)
    ap.add_argument("--min-gap-pct", type=float, default=Params.min_gap_pct)
    ap.add_argument("--pct-stop", type=float, default=Params.pct_stop)
    ap.add_argument("--max-struct-dist-pct", type=float, default=Params.max_struct_dist_pct)
    args = ap.parse_args(argv)
    params = Params(args.pivot_k, args.buffer_pct, args.min_gap_pct, args.pct_stop, args.max_struct_dist_pct)

    tickets, header = read_tickets(args.tickets)
    out_path = args.out or args.tickets.with_name(args.tickets.stem + "_stops.csv")
    cache: dict[str, tuple[list[Candle] | None, str]] = {}
    rows = []
    for t in tickets:
        if t.symbol not in cache:
            cache[t.symbol] = get_candles(t.symbol, args)
        candles, err = cache[t.symbol]
        res = evaluate(t, candles, params)
        if err:
            res["note"] = "; ".join(x for x in (err, res["note"]) if x)
        rows.append((t, res))

    new_cols = list(rows[0][1].keys()) if rows else []
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header + [c for c in new_cols if c not in header])
        for t, res in rows:
            w.writerow([t.extra[c] for c in header] + [fmt(c, res[c]) for c in new_cols if c not in header])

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
