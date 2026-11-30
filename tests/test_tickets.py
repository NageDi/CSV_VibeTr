import csv
import shutil
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from signal_bot import handlers
from signal_bot import tickets as tk
from signal_bot.config import ConfigError, load_config

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "tickets_example.csv"
REAL = EXAMPLE.parent / "tickets_tt_stops_agreed_example.csv"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


def mk(side, prices, stop, take, sizes=None, unit="", avg=""):
    sizes = sizes or ["1"] * len(prices)
    legs = tuple(tk.Leg(p, s, str(i + 1)) for i, (p, s) in enumerate(zip(prices, sizes)))
    return tk.Ticket("1", "X", side, legs, stop, take, size_unit=unit, avg_entry=avg)


@pytest.fixture
def csv_path(tmp_path):
    p = tmp_path / "tickets.csv"
    shutil.copy(EXAMPLE, p)
    return p


def write(tmp_path, text, name="t.csv"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_load_example_maps_stops_thread_format(csv_path):
    ts = tk.load_tickets(csv_path)
    assert [t.ticket_id for t in ts] == ["TT-01", "TT-02", "TT-03"]
    t = ts[0]
    assert (t.symbol, t.side, t.entry, t.entry2, t.stop, t.take) == ("LTCUSDT", "long", "82.40", "80.10", "77.60", "104.90")
    assert t.size == "100 USDT"
    assert not t.confirmed


def test_plain_columns_and_semicolon_delimiter(tmp_path):
    p = write(tmp_path, "ID;Symbol;Side;Entry;SL;TP;Size\n1;BTCUSDT;long;100;95;120;0.01\n")
    t = tk.load_tickets(p)[0]
    assert (t.ticket_id, t.entry, t.stop, t.take, t.size) == ("1", "100", "95", "120", "0.01")


def test_missing_columns_error(tmp_path):
    p = write(tmp_path, "ticket_id,symbol,entry\n1,BTC,1\n")
    with pytest.raises(tk.TicketError, match="stop"):
        tk.load_tickets(p)


def test_duplicate_ids_error(tmp_path):
    p = write(tmp_path, "ticket_id,symbol,side,entry,stop,take,size\n1,A,long,1,0.9,2,1\n1,B,long,1,0.9,2,1\n")
    with pytest.raises(tk.TicketError, match="Повторяющиеся"):
        tk.load_tickets(p)


def test_missing_file_error(tmp_path):
    with pytest.raises(tk.TicketError, match="не найден"):
        tk.load_tickets(tmp_path / "nope.csv")


def test_risk_metrics_uses_average_of_two_limits():
    m = tk.risk_metrics(mk("long", ["100", "90"], "85", "125"))
    # средний вход (100+90)/2 = 95; риск 10 -> 10.53%; профит 30 -> 31.58%; R:R 3
    assert {k: m[k] for k in ("avg_entry", "stop_pct", "take_pct", "rr")} == {
        "avg_entry": Decimal(95), "stop_pct": Decimal("10.53"), "take_pct": Decimal("31.58"), "rr": Decimal("3.00")}
    # убыток при стопе: 1 монета × (100−85) + 1 × (90−85) = 20
    assert m["risk_usd"] == Decimal("20.00")


def test_effective_entry_usdt_sizes_is_coin_weighted():
    # 100 USDT по 100 = 1 монета, 90 USDT по 90 = 1 монета -> 190/2 = 95
    assert tk.effective_entry(mk("long", ["100", "90"], "80", "120", ["100", "90"], unit="USDT")) == Decimal(95)
    # qty в монетах: (1*100 + 3*90)/4 = 92.5
    assert tk.effective_entry(mk("long", ["100", "90"], "80", "120", ["1", "3"])) == Decimal("92.5")


def test_risk_metrics_prefers_avg_entry():
    t = mk("long", ["100", "90"], "90", "120", avg="100")
    assert tk.risk_metrics(t)["rr"] == Decimal("2.00")


@pytest.mark.parametrize("side,stop,take,expected", [
    ("long", "85", "120", []),
    ("long", "95", "120", ["Для лонга стоп не ниже входа"]),
    ("short", "115", "80", []),
    ("short", "105", "80", ["Для шорта стоп не выше входа"]),
    ("short", "115", "105", ["Для шорта тейк не ниже входа"]),
])
def test_validate_levels(side, stop, take, expected):
    t = mk(side, ["100", "110" if side == "short" else "90"], stop, take)
    assert tk.validate_levels(t) == expected


def test_format_message_has_all_params(csv_path):
    msg = tk.format_ticket_message(tk.load_tickets(csv_path)[0])
    for s in ("TT-01", "LTCUSDT", "LONG", "L1  82.40 × 50 USDT", "L2  80.10 × 50 USDT", "ожидает", "Стоп: 77.60", "Тейк: 104.90", "Объём к выставлению: 100 USDT", "ничего не отправляет"):
        assert s in msg


def test_callback_roundtrip_and_limit():
    assert tk.parse_callback_data(tk.make_callback_data("TT-01")) == "TT-01"
    assert tk.parse_callback_data("other:1") is None
    assert tk.parse_callback_data(None) is None
    with pytest.raises(tk.TicketError):
        tk.make_callback_data("x" * 63)


def test_confirm_writes_csv_and_keeps_columns(csv_path):
    before = csv_path.read_text(encoding="utf-8").splitlines()[0]
    res = tk.confirm_ticket(csv_path, "TT-02", "dima (42)", now=NOW)
    assert res.ok and not res.already
    with open(csv_path, encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    header = csv_path.read_text(encoding="utf-8").splitlines()[0]
    assert header == before + ",confirmed,confirmed_at,confirmed_by,status,status_at,status_by"
    assert [r["ticket_id"] for r in rows] == ["TT-01", "TT-02", "TT-03"]
    assert rows[1]["confirmed"] == "1"
    assert rows[1]["confirmed_at"] == "2026-11-29 12:00:00+00:00"
    assert rows[1]["confirmed_by"] == "dima (42)"
    assert rows[0]["confirmed"] == "" and rows[1]["stop_method"] == "3pct"
    assert [t.ticket_id for t in tk.pending_tickets(csv_path)] == ["TT-01", "TT-03"]
    assert not list(csv_path.parent.glob("*.tmp"))


def test_confirm_is_idempotent(csv_path):
    tk.confirm_ticket(csv_path, "TT-01", "a", now=NOW)
    res = tk.confirm_ticket(csv_path, "TT-01", "b", now=datetime(2027, 1, 1, tzinfo=timezone.utc))
    assert res.ok and res.already
    assert tk.find_ticket(csv_path, "TT-01").confirmed_by == "a"


def test_confirm_unknown_ticket(csv_path):
    res = tk.confirm_ticket(csv_path, "NOPE", "a")
    assert not res.ok
    assert csv_path.read_text(encoding="utf-8") == EXAMPLE.read_text(encoding="utf-8")


def test_confirm_refuses_unparseable_levels(tmp_path):
    p = write(tmp_path, "ticket_id,symbol,side,entry,stop,take,size\n1,A,long,1,,2,1\n")
    res = tk.confirm_ticket(p, "1", "a")
    assert not res.ok and "не подтверждён" in res.message


def test_confirm_keeps_semicolon_delimiter(tmp_path):
    p = write(tmp_path, "id;symbol;side;entry;stop;take;size\n1;A;long;1;0.9;2;1\n")
    tk.confirm_ticket(p, "1", "a", now=NOW)
    assert p.read_text(encoding="utf-8").splitlines()[0] == "id;symbol;side;entry;stop;take;size;confirmed;confirmed_at;confirmed_by;status;status_at;status_by"


def test_handler_rejects_foreign_user(csv_path):
    out = handlers.handle_confirm(str(csv_path), "confirm:TT-01", 999, "x", frozenset({42}))
    assert out.answer == "Нет прав на подтверждение" and out.new_text is None
    assert not tk.find_ticket(csv_path, "TT-01").confirmed


def test_handler_confirms_for_allowed_user(csv_path):
    out = handlers.handle_confirm(str(csv_path), "confirm:TT-01", 42, "dima", frozenset({42}))
    assert "подтверждён" in out.answer and not out.keep_button
    assert "· подтверждён" in out.new_text
    assert tk.find_ticket(csv_path, "TT-01").confirmed_by == "dima (42)"


def test_handler_bad_callback(csv_path):
    assert handlers.handle_confirm(str(csv_path), "garbage", 42, None, frozenset({42})).answer == "Неизвестная кнопка"


def test_no_exchange_code_in_package():
    src = "".join(p.read_text(encoding="utf-8") for p in (Path(tk.__file__).parent).glob("*.py")).lower()
    for word in ("bitunix", "binance", "place_order", "create_order", "requests.post"):
        assert word not in src


def test_config_requires_token_and_allowlist():
    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN"):
        load_config({"TICKETS_CSV": "a.csv", "TELEGRAM_ALLOWED_USER_IDS": "1"})
    with pytest.raises(ConfigError, match="ALLOWED"):
        load_config({"TELEGRAM_BOT_TOKEN": "t", "TICKETS_CSV": "a.csv"})
    cfg = load_config({"TELEGRAM_BOT_TOKEN": "secret123", "TICKETS_CSV": "a.csv",
                       "TELEGRAM_ALLOWED_USER_IDS": "1, 2", "TELEGRAM_NOTIFY_CHAT_ID": "-100"})
    assert cfg.allowed_user_ids == frozenset({1, 2}) and cfg.notify_chat_id == -100
    assert "secret123" not in repr(cfg)


def test_handler_reports_locked_file(csv_path, monkeypatch):
    def boom(*a, **k):
        raise PermissionError("locked")
    monkeypatch.setattr(tk.os, "replace", boom)
    out = handlers.handle_confirm(str(csv_path), "confirm:TT-01", 42, None, frozenset({42}))
    assert out.answer.startswith("Ошибка CSV") and out.new_text is None
    assert not tk.find_ticket(csv_path, "TT-01").confirmed
    assert not list(csv_path.parent.glob("*.tmp"))


# ---------- реальный формат: строка на лимитку, тикет = symbol+side ----------

def test_real_format_groups_by_symbol_side():
    ts = tk.load_tickets(REAL)
    assert [t.ticket_id for t in ts] == ["RENDER-LONG", "RENDER-SHORT", "PENGU-LONG"]
    r = ts[0]
    assert [l.price for l in r.legs] == ["3.20", "3.05"]
    assert r.stop == "3.02"          # stop_agreed, не stop_3pct (3.104)
    assert r.take == "4.80"
    assert r.size == "30"            # 15 + 15 qty
    assert r.risk_usd == "2.58"


def test_real_format_excludes_executed_leg():
    p = next(t for t in tk.load_tickets(REAL) if t.ticket_id == "PENGU-LONG")
    assert [l.limit_no for l in p.legs] == ["2"]
    assert [l.limit_no for l in p.excluded_legs] == ["1"]
    assert p.size == "1600"
    msg = tk.format_ticket_message(p)
    assert "Не выставлять" in msg and "L2  0.0285 × 1600" in msg


def test_real_format_confirm_marks_only_active_rows(tmp_path):
    p = tmp_path / "t.csv"
    shutil.copy(REAL, p)
    res = tk.confirm_ticket(p, "PENGU-LONG", "dima", now=NOW)
    assert res.ok and res.ticket.confirmed
    rows = list(csv.DictReader(open(p, encoding="utf-8", newline="")))
    pengu = [r for r in rows if r["symbol"] == "PENGUUSDT"]
    assert [r["confirmed"] for r in pengu] == ["", "1"]
    assert all(r["confirmed"] == "" for r in rows if r["symbol"] != "PENGUUSDT")
    tk.confirm_ticket(p, "RENDER-LONG", "dima", now=NOW)
    rows = list(csv.DictReader(open(p, encoding="utf-8", newline="")))
    assert [r["confirmed"] for r in rows[:4]] == ["1", "1", "", ""]
    assert [t.ticket_id for t in tk.pending_tickets(p)] == ["RENDER-SHORT"]


def test_real_format_without_agreed_stop_is_rejected(tmp_path):
    p = write(tmp_path, "symbol,side,limit,price,qty,stop_3pct,note,take_100d_extreme\nLTCUSDT,LONG,1,80,1,77.6,,100\n")
    with pytest.raises(tk.TicketError, match="stop_agreed"):
        tk.load_tickets(p)


def test_conflicting_stops_block_confirmation(tmp_path):
    p = write(tmp_path, "symbol,side,limit,price,qty,note,take_100d_extreme,stop_agreed\n"
                        "LTCUSDT,LONG,1,80,1,,100,75\nLTCUSDT,LONG,2,78,1,,100,74\n")
    t = tk.load_tickets(p)[0]
    assert tk.STOP_CONFLICT in tk.validate_levels(t)
    res = tk.confirm_ticket(p, "LTC-LONG", "a")
    assert not res.ok and "разные стопы" in res.message


def test_empty_agreed_stop_blocks_confirmation(tmp_path):
    p = write(tmp_path, "symbol,side,limit,price,qty,note,take_100d_extreme,stop_agreed\nLTCUSDT,LONG,1,80,1,,100,\n")
    res = tk.confirm_ticket(p, "LTC-LONG", "a")
    assert not res.ok and "нет стопа" in res.message


def test_duplicate_limit_number_error(tmp_path):
    p = write(tmp_path, "symbol,side,limit,price,qty,note,take_100d_extreme,stop_agreed\n"
                        "LTCUSDT,LONG,1,80,1,,100,75\nLTCUSDT,LONG,1,78,1,,100,75\n")
    with pytest.raises(tk.TicketError, match="повторяется"):
        tk.load_tickets(p)


def test_fully_excluded_ticket_is_hidden(tmp_path):
    p = write(tmp_path, "symbol,side,limit,price,qty,note,take_100d_extreme,stop_agreed\n"
                        "LTCUSDT,LONG,1,80,1,exclude,100,75\n")
    assert tk.load_tickets(p) == []
    assert not tk.confirm_ticket(p, "LTC-LONG", "a").ok
