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
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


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
    t = tk.Ticket("1", "X", "long", entry="100", entry2="90", stop="85", take="125", size="1")
    m = tk.risk_metrics(t)
    # средний вход 95; риск 10 -> 10.53%; профит 30 -> 31.58%; R:R 3
    assert m == {"stop_pct": Decimal("10.53"), "take_pct": Decimal("31.58"), "rr": Decimal("3.00")}


def test_risk_metrics_prefers_avg_entry():
    t = tk.Ticket("1", "X", "long", entry="100", entry2="90", stop="90", take="120", size="1", avg_entry="100")
    assert tk.risk_metrics(t)["rr"] == Decimal("2.00")


@pytest.mark.parametrize("side,stop,take,expected", [
    ("long", "85", "120", []),
    ("long", "95", "120", ["Для лонга стоп не ниже входа"]),
    ("short", "115", "80", []),
    ("short", "105", "80", ["Для шорта стоп не выше входа"]),
    ("short", "115", "105", ["Для шорта тейк не ниже входа"]),
])
def test_validate_levels(side, stop, take, expected):
    t = tk.Ticket("1", "X", side, entry="100", entry2="110" if side == "short" else "90", stop=stop, take=take, size="1")
    assert tk.validate_levels(t) == expected


def test_format_message_has_all_params(csv_path):
    msg = tk.format_ticket_message(tk.load_tickets(csv_path)[0])
    for s in ("TT-01", "LTCUSDT", "LONG", "82.40 / 80.10", "Стоп: 77.60", "Тейк: 104.90", "Размер: 100 USDT", "НЕ отправляется"):
        assert s in msg


def test_callback_roundtrip_and_limit():
    assert tk.parse_callback_data(tk.make_callback_data("TT-01")) == "TT-01"
    assert tk.parse_callback_data("other:1") is None
    assert tk.parse_callback_data(None) is None
    with pytest.raises(tk.TicketError):
        tk.make_callback_data("x" * 60)


def test_confirm_writes_csv_and_keeps_columns(csv_path):
    before = csv_path.read_text(encoding="utf-8").splitlines()[0]
    res = tk.confirm_ticket(csv_path, "TT-02", "dima (42)", now=NOW)
    assert res.ok and not res.already
    with open(csv_path, encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    header = csv_path.read_text(encoding="utf-8").splitlines()[0]
    assert header == before + ",confirmed,confirmed_at,confirmed_by"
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
    assert p.read_text(encoding="utf-8").splitlines()[0] == "id;symbol;side;entry;stop;take;size;confirmed;confirmed_at;confirmed_by"


def test_handler_rejects_foreign_user(csv_path):
    out = handlers.handle_confirm(str(csv_path), "confirm:TT-01", 999, "x", frozenset({42}))
    assert out.answer == "Нет прав на подтверждение" and out.new_text is None
    assert not tk.find_ticket(csv_path, "TT-01").confirmed


def test_handler_confirms_for_allowed_user(csv_path):
    out = handlers.handle_confirm(str(csv_path), "confirm:TT-01", 42, "dima", frozenset({42}))
    assert "подтверждён" in out.answer and not out.keep_button
    assert "✅ Подтверждён" in out.new_text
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
