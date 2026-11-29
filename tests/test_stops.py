import csv
import json

import pytest

from stops import bitunix
from stops.bitunix import Candle
from stops.calc import Params, Ticket, evaluate, find_swings, structural_stop, pct_stop, metrics
from stops.cli import fmt_price, run

H4 = 14_400_000


def mk(lows_highs, t0=1_700_000_000_000):
    """Build candles from (low, high) pairs."""
    return [Candle(t0 + i * H4, (l + h) / 2, h, l, (l + h) / 2) for i, (l, h) in enumerate(lows_highs)]


def long_ticket(**kw):
    d = dict(ticket_id="T", symbol="LTCUSDT", side="long", limit1_price=100.0, limit1_size_usdt=50,
             limit2_price=96.0, limit2_size_usdt=50, take=130.0)
    d.update(kw)
    return Ticket(**d)


# Price path with pivot lows at 94 (index 5) and 90 (index 12), pivot high 112 (index 18), minor pivot high 103 (index 8)
PATH = [(100, 104), (99, 103), (98, 102), (97, 101), (96, 100), (94, 98), (96, 100), (97, 101),
        (98, 103), (97, 102), (95, 100), (93, 98), (90, 95), (92, 97), (95, 100), (99, 104),
        (102, 107), (105, 110), (107, 112), (104, 109), (101, 106), (100, 105), (99, 104)]


def test_find_swings_lows_and_highs():
    c = mk(PATH)
    assert [s.low for s in find_swings(c, 3, lows=True)] == [94, 90]
    assert [s.high for s in find_swings(c, 3, lows=False)] == [103, 112]


def test_structural_stop_long_picks_nearest_swing_beyond_deep_limit():
    t = long_ticket()  # deep = 96, min gap 0.5% -> level 95.52 -> swing 94
    stop, sw = structural_stop(t, mk(PATH), Params())
    assert sw.low == 94
    assert stop == pytest.approx(94 * 0.997)


def test_structural_stop_skips_swing_too_close_to_limit():
    t = long_ticket(limit2_price=94.3)  # 94 is within 0.5% of 94.3 -> use 90
    stop, sw = structural_stop(t, mk(PATH), Params())
    assert sw.low == 90


def test_structural_stop_short():
    t = long_ticket(side="short", limit1_price=106.0, limit2_price=109.0, take=80.0)
    stop, sw = structural_stop(t, mk(PATH), Params())
    assert sw.high == 112
    assert stop == pytest.approx(112 * 1.003)


def test_pct_stop_from_deep_limit():
    assert pct_stop(long_ticket(), Params()) == pytest.approx(96 * 0.97)
    s = long_ticket(side="short", limit1_price=100.0, limit2_price=104.0, take=80.0)
    assert pct_stop(s, Params()) == pytest.approx(104 * 1.03)


def test_metrics_risk_and_rr_step_by_step():
    t = long_ticket()
    # qty: 50/100 = 0.5, 50/96 = 0.520833 ; avg = 100 / 1.020833 = 97.959184
    assert t.avg_entry() == pytest.approx(100 / (0.5 + 50 / 96))
    m = metrics(t, 93.12)
    # risk = 0.5*(100-93.12) + 0.520833*(96-93.12) = 3.44 + 1.5 = 4.94
    assert m["risk_usdt"] == pytest.approx(0.5 * 6.88 + 50 / 96 * 2.88)
    assert m["risk1_usdt"] == pytest.approx(0.5 * 6.88)
    avg = t.avg_entry()
    assert m["rr"] == pytest.approx((130 - avg) / (avg - 93.12))


def test_evaluate_prefers_struct_within_limit():
    r = evaluate(long_ticket(), mk(PATH))
    assert r["stop_method"] == "struct"
    assert r["recommended_stop"] == pytest.approx(94 * 0.997)
    assert r["tighter"] == "struct"  # 93.72 is above 93.12


def test_evaluate_falls_back_to_3pct_when_struct_too_wide():
    r = evaluate(long_ticket(), mk(PATH), Params(max_struct_dist_pct=2.0))
    assert r["stop_method"] == "3pct"
    assert "шире" in r["note"]


def test_evaluate_without_candles():
    r = evaluate(long_ticket(), None)
    assert r["stop_method"] == "3pct" and r["stop_struct"] is None
    assert "нет свечей" in r["note"]


def test_evaluate_flags_take_on_wrong_side():
    r = evaluate(long_ticket(take=90.0), mk(PATH))
    assert "тейк" in r["note"]


def test_parse_klines_sorts_and_checks_code():
    payload = {"code": 0, "data": [
        {"time": 2, "open": "1", "high": "2", "low": "0.5", "close": "1.5"},
        {"time": 1, "open": "1", "high": "3", "low": "0.4", "close": "1.1"},
    ]}
    c = bitunix.parse_klines(payload)
    assert [x.time_ms for x in c] == [1, 2] and c[0].high == 3.0
    with pytest.raises(RuntimeError):
        bitunix.parse_klines({"code": 2, "msg": "bad symbol"})


def test_drop_unclosed():
    c = mk([(1, 2), (1, 2)], t0=0)
    assert len(bitunix.drop_unclosed(c, "4h", now_ms=2 * H4)) == 2
    assert len(bitunix.drop_unclosed(c, "4h", now_ms=2 * H4 - 1)) == 1


def test_fmt_price_small_and_large():
    assert fmt_price(0.0000123456) == "0.0000123456"
    assert fmt_price(2950.123456) == "2950.12"


def test_cli_offline(tmp_path, capsys):
    tickets = tmp_path / "t.csv"
    tickets.write_text(
        "ticket_id,symbol,side,limit1_price,limit1_size_usdt,limit2_price,limit2_size_usdt,take_100d_extreme\n"
        "A,LTCUSDT,long,100,50,96,50,130\n"
        "B,NOPEUSDT,long,100,50,96,50,130\n", encoding="utf-8")
    cdir = tmp_path / "c"
    cdir.mkdir()
    with (cdir / "LTCUSDT_4h.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time_ms", "open", "high", "low", "close"])
        for c in mk(PATH):
            w.writerow([c.time_ms, c.open, c.high, c.low, c.close])
    assert run([str(tickets), "--candles-dir", str(cdir), "--min-atr-mult", "0", "--max-swing-age-days", "0"]) == 0
    rows = list(csv.DictReader((tmp_path / "t_stops.csv").open(encoding="utf-8")))
    assert rows[0]["stop_method"] == "struct" and rows[0]["recommended_stop"] == "93.718"
    assert rows[1]["stop_method"] == "3pct" and "нет файла" in rows[1]["note"]
    assert "| A | LTCUSDT |" in capsys.readouterr().out


def test_example_file_has_20_tickets_and_required_columns():
    from pathlib import Path
    from stops.cli import read_tickets
    t, _ = read_tickets(Path(__file__).parent.parent / "tickets" / "tickets_tt_example.csv")
    assert len(t) == 20
    assert [x.symbol for x in t[:5]] == ["1000SHIBUSDT", "LTCUSDT", "BCHUSDT", "DOGEUSDT", "ADAUSDT"]


def test_read_long_format_one_row_per_limit(tmp_path):
    from stops.cli import read_tickets
    p = tmp_path / "long.csv"
    p.write_text(
        "﻿tier,symbol,side,limit_no,limit_price,qty,stop,take_last,margin_usd,notional_usd,"
        "risk_usd_if_stop,risk_pct_deposit,ticket_id,status,created_utc,post_url,note,tp1,tp2,tp3\n"
        "A,LTCUSDT,long,2,96,13.0208,90,130,250,1250,,,X1,new,,,,,,130\n"
        "A,LTCUSDT,long,1,100,12.5,90,130,250,1250,,,X1,new,,,,,,130\n", encoding="utf-8")
    t, header = read_tickets(p)
    assert len(t) == 1 and t[0].limit1_price == 100 and t[0].limit2_price == 96
    assert t[0].limit1_size_usdt == 1250 and t[0].take == 130
    assert t[0].extra["stop_in_ticket"] == "90" and "stop_in_ticket" in header


def test_read_long_format_empty_file(tmp_path):
    from stops.cli import read_tickets
    p = tmp_path / "empty.csv"
    p.write_text("tier,symbol,side,limit_no,limit_price,qty,stop,take_last,notional_usd,ticket_id\n", encoding="utf-8")
    assert read_tickets(p)[0] == []


def test_source_parsers_and_1000_scaling():
    from stops import sources
    g = sources.parse_gate([{"t": 20, "o": "1", "h": "2", "l": "0.5", "c": "1.5"},
                            {"t": 10, "o": "1", "h": "3", "l": "0.4", "c": "1.1"}])
    assert [c.time_ms for c in g] == [10_000, 20_000]
    b = sources.parse_bybit({"retCode": 0, "result": {"list": [["2", "1", "2", "0.5", "1.5", "9"],
                                                                ["1", "1", "3", "0.4", "1.1", "9"]]}})
    assert [c.time_ms for c in b] == [1, 2] and b[0].high == 3.0
    assert sources.split_1000("1000SHIBUSDT") == ("SHIBUSDT", 1000.0)
    assert sources.split_1000("LTCUSDT") == ("LTCUSDT", 1.0)
    assert sources.scale(g, 1000)[0].low == pytest.approx(400)


def test_fetch_first_available_falls_back(monkeypatch):
    from stops import sources
    c = mk(PATH, t0=0)

    def boom(*a):
        raise OSError("blocked")
    monkeypatch.setitem(sources.SOURCES, "bitunix", boom)
    monkeypatch.setitem(sources.SOURCES, "gate", lambda *a: c)
    got, used, errs = sources.fetch_first_available(["bitunix", "gate"], "LTCUSDT")
    assert used == "gate" and len(got) == len(c) and "bitunix: blocked" in errs[0]


def test_tradingview_export_import(tmp_path):
    from stops.cli import find_candles_file, load_candles_csv
    p = tmp_path / "BITUNIX_LTCUSDT.P, 240_ab12c.csv"
    p.write_text("time,open,high,low,close,Volume\n1700014400,2,3,1,2.5,10\n1700000000,1,2,0.5,1.5,10\n",
                 encoding="utf-8")
    (tmp_path / "BITUNIX_LTCUSDT.P, 1D_zz.csv").write_text("time,open,high,low,close\n", encoding="utf-8")
    assert find_candles_file(tmp_path, "LTCUSDT") == p
    assert find_candles_file(tmp_path, "BCHUSDT") is None
    c = load_candles_csv(p)
    assert [x.time_ms for x in c] == [1_700_000_000_000, 1_700_014_400_000] and c[1].low == 1.0
    iso = tmp_path / "iso.csv"
    iso.write_text("time,open,high,low,close\n2026-11-08T04:00:00Z,1,2,0.5,1.5\n", encoding="utf-8")
    assert load_candles_csv(iso)[0].time_ms == 1_794_110_400_000


TT_HEADER = "symbol,side,limit,price,qty,stop_3pct,margin_20x,max_loss_at_stop,note,take_100d_extreme\n"


def test_read_tt_club_format(tmp_path):
    from stops.cli import read_tickets
    p = tmp_path / "tickets_tt.csv"
    p.write_text(TT_HEADER +
                 "LTCUSDT,LONG,1,46.25,0.432,44.8625,1.0,0.6,,74.98\n"
                 "LTCUSDT,LONG,2,43.59,0.458,42.2823,1.0,0.6,,74.98\n"
                 "RENDERUSDT,SHORT,1,1.905,10.4,1.96215,0.99,0.59,,1.226\n"
                 "RENDERUSDT,SHORT,2,1.93,10.3,1.9879,0.99,0.6,,1.226\n"
                 "RENDERUSDT,LONG,1,1.022,19.5,0.99134,1.0,0.6,already executed,2.227\n"
                 "RENDERUSDT,LONG,2,0.987,20.2,0.95739,1.0,0.6,,2.227\n", encoding="utf-8")
    t, header = read_tickets(p)
    assert [x.ticket_id for x in t] == ["LTCUSDT_LONG", "RENDERUSDT_SHORT", "RENDERUSDT_LONG"]
    ltc = t[0]
    # size = qty * price: 0.432*46.25 = 19.98 ; 0.458*43.59 = 19.96
    assert ltc.limit1_size_usdt == pytest.approx(19.98) and ltc.limit2_size_usdt == pytest.approx(19.96422)
    assert ltc.deep_price == 43.59 and ltc.take == 74.98
    short = t[1]
    assert not short.is_long and short.deep_price == 1.93
    assert t[2].extra["note_in_ticket"] == "already executed"


def test_atr_pct_step_by_step():
    from stops.calc import atr_pct
    # 3 bars: closes 10, 11, 12 ; TR2 = max(12-10, |12-10|, |10-10|) = 2 ; TR3 = max(13-11, 2, 0) = 2
    c = [Candle(0, 10, 11, 9, 10), Candle(1, 10, 12, 10, 11), Candle(2, 11, 13, 11, 12)]
    assert atr_pct(c, 2) == pytest.approx(2 / 12 * 100)
    assert atr_pct(c, 5) is None


def test_min_atr_mult_skips_tight_swing():
    # deep 96, avg 97.96 ; swing 94 -> stop 93.718 = 4.33% ; swing 90 -> 89.73 = 8.4%
    t = long_ticket()
    from stops.calc import atr_pct
    atr = atr_pct(mk(PATH))
    mult = 4.4 / atr  # require 4.4% -> 94 rejected, 90 accepted
    stop, sw = structural_stop(t, mk(PATH), Params(min_atr_mult=mult))
    assert sw.low == 90


def test_max_swing_age_drops_old_swings():
    t = long_ticket()
    c = mk(PATH)
    # last candle index 22; swing 94 at index 5 is 17 bars = 2.83 days old, swing 90 at index 12 = 1.67 days
    stop, sw = structural_stop(t, c, Params(max_swing_age_days=2.0))
    assert sw.low == 90
    stop, sw = structural_stop(t, c, Params(max_swing_age_days=1.0))
    assert sw is None
