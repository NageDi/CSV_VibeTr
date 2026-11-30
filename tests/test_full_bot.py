import csv
import shutil
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from signal_bot import tickets as tk

REAL = Path(__file__).resolve().parent.parent / "examples" / "tickets_tt_stops_agreed_example.csv"
NOW = datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc)
ME = frozenset({42})

# Строки PENGU из реального tickets_tt_20261108_stops_agreed.csv (L1 уже исполнена).
PENGU = (
    "symbol,side,limit,price,qty,stop_3pct,margin_20x,max_loss_at_stop,note,take_100d_extreme,"
    "stop_agreed,stop_method,stop_dist_pct_from_avg,risk_usd_position,rr_to_take\n"
    "PENGUUSDT,LONG,1,0.00638,3134,0.0061886,1.0,0.6,already executed by user; exclude,0.011171,0.00583245,struct,4.83,1.93,17.04\n"
    "PENGUUSDT,LONG,2,0.005896,3392,0.00571912,1.0,0.6,,0.011171,0.00583245,struct,4.83,1.93,17.04\n"
)


@pytest.fixture
def real(tmp_path):
    p = tmp_path / "t.csv"
    shutil.copy(REAL, p)
    return p


def rows(p):
    with open(p, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


# ---------- расчёт позиции с исполненной лимиткой ----------

def test_pengu_metrics_include_executed_leg(tmp_path):
    p = tmp_path / "p.csv"
    p.write_text(PENGU, encoding="utf-8")
    t = tk.load_tickets(p)[0]
    m = tk.risk_metrics(t)
    # средняя (3134·0.00638 + 3392·0.005896) / 6526 ≈ 0.006128 — как в расчёте стопов
    assert m["stop_pct"] == Decimal("4.83")
    assert m["rr"] == Decimal("17.04")
    assert m["risk_usd"] == Decimal("1.93")    # = risk_usd_position из CSV
    assert t.size == "3392"                    # выставлять только L2
    assert t.margin == "1"                     # маржа только активной лимитки


# ---------- статусы ----------

def test_reject_defer_and_undo(real):
    assert tk.set_status(real, "RENDER-SHORT", tk.REJECTED, "a", NOW).ok
    assert tk.set_status(real, "RENDER-LONG", tk.DEFERRED, "a", NOW).ok
    st = {t.ticket_id: t.status for t in tk.load_tickets(real)}
    assert st == {"RENDER-LONG": "deferred", "RENDER-SHORT": "rejected", "PENGU-LONG": "pending"}
    r = rows(real)
    assert [x["status"] for x in r[2:4]] == ["rejected", "rejected"] and r[2]["confirmed"] == ""
    assert tk.pending_tickets(real)[0].ticket_id == "PENGU-LONG"
    res = tk.set_status(real, "RENDER-SHORT", tk.PENDING, "a", NOW)
    assert res.ok and res.ticket.status == tk.PENDING and rows(real)[2]["status_by"] == ""


def test_confirm_then_undo_clears_confirmed_columns(real):
    tk.confirm_ticket(real, "RENDER-LONG", "a", NOW)
    assert rows(real)[0]["confirmed"] == "1"
    tk.set_status(real, "RENDER-LONG", tk.PENDING, "a", NOW)
    r = rows(real)[0]
    assert (r["confirmed"], r["confirmed_at"], r["status"]) == ("", "", "pending")


def test_old_bot_confirmed_file_is_read_as_confirmed(tmp_path):
    p = tmp_path / "o.csv"
    p.write_text("symbol,side,limit,price,qty,note,take_100d_extreme,stop_agreed,confirmed,confirmed_at,confirmed_by\n"
                 "LTCUSDT,LONG,1,80,1,,100,75,1,2026-11-29 10:00:00+00:00,a\n", encoding="utf-8")
    t = tk.load_tickets(p)[0]
    assert t.status == tk.CONFIRMED and t.confirmed


def test_unknown_status_rejected(real):
    with pytest.raises(tk.TicketError):
        tk.set_status(real, "RENDER-LONG", "exploded", "a")


# ---------- правка стопа и тейка ----------

def test_override_stop_keeps_agreed_and_resets_confirmation(real):
    tk.confirm_ticket(real, "RENDER-LONG", "a", NOW)
    res = tk.set_override(real, "RENDER-LONG", "stop", "2,95", "a", NOW)
    assert res.ok and "Подтверждение снято" in res.message
    t = res.ticket
    assert (t.stop, t.stop_agreed, t.stop_overridden, t.status) == ("2.95", "3.02", True, tk.PENDING)
    r = rows(real)
    assert r[0]["stop_agreed"] == "3.02" and r[0]["stop_override"] == "2.95" and r[1]["stop_override"] == "2.95"
    assert r[0]["confirmed"] == ""
    assert "✏️ вручную, согласовано 3.02" in tk.format_ticket_message(t)


def test_override_wrong_side_is_refused(real):
    res = tk.set_override(real, "RENDER-LONG", "stop", "3.10", "a")   # выше L2 = 3.05
    assert not res.ok and "стоп не ниже входа" in res.message
    assert "stop_override" not in rows(real)[0]


def test_override_not_a_number(real):
    assert not tk.set_override(real, "RENDER-LONG", "take", "abc", "a").ok
    assert not tk.set_override(real, "RENDER-LONG", "take", "-5", "a").ok


def test_override_reset(real):
    tk.set_override(real, "RENDER-SHORT", "take", "3.1", "a")
    res = tk.set_override(real, "RENDER-SHORT", "take", None, "a")
    assert res.ok and res.ticket.take == "2.90" and not res.ticket.take_overridden


def test_override_applies_to_excluded_leg_rows_too(real):
    tk.set_override(real, "PENGU-LONG", "stop", "0.027", "a")
    pengu = [r for r in rows(real) if r["symbol"] == "PENGUUSDT"]
    assert [r["stop_override"] for r in pengu] == ["0.027", "0.027"]


# ---------- сводка ----------

def test_summary(real):
    tk.confirm_ticket(real, "RENDER-LONG", "a", NOW)
    tk.set_status(real, "RENDER-SHORT", tk.REJECTED, "a", NOW)
    s = tk.summarize(tk.load_tickets(real))
    assert s["counts"] == {"pending": 1, "confirmed": 1, "rejected": 1, "deferred": 0, "filled": 0}
    # RENDER-LONG: 15·(3.20−3.02) + 15·(3.05−3.02) = 2.70 + 0.45 = 3.15
    assert s["risk"]["confirmed"] == Decimal("3.15")
    text = tk.format_summary(tk.load_tickets(real))
    assert "Подтверждён: 1" in text and "Отклонён: 1" in text




# ---------- «В позиции» и журнал действий ----------

def _log_rows(real):
    import csv as _csv
    with open(tk.action_log_path(real), encoding="utf-8-sig", newline="") as f:
        return list(_csv.DictReader(f))


def test_filled_keeps_confirmation_and_counts_in_work_risk(real):
    tk.set_status(real, "RENDER-LONG", tk.CONFIRMED, "dima")
    res = tk.set_status(real, "RENDER-LONG", tk.FILLED, "dima")
    assert res.ok
    t = next(t for t in tk.load_tickets(real) if t.ticket_id == "RENDER-LONG")
    assert t.status == tk.FILLED
    import csv as _csv
    with open(real, encoding="utf-8-sig", newline="") as f:
        rows = [r for r in _csv.DictReader(f) if r["symbol"] == "RENDERUSDT" and r["side"] == "LONG"]
    assert all(r["confirmed"] == "1" and r["confirmed_by"] == "dima" for r in rows)  # отметка подтверждения остаётся
    s = tk.summarize(tk.load_tickets(real))
    assert s["counts"]["filled"] == 1


def test_action_log_records_status_and_levels(real):
    assert not tk.action_log_path(real).exists()
    tk.set_status(real, "RENDER-LONG", tk.CONFIRMED, "dima")
    tk.set_status(real, "RENDER-LONG", tk.CONFIRMED, "dima")          # повтор — без записи
    tk.set_status(real, "RENDER-SHORT", tk.DEFERRED, "x", source="dashboard")
    tk.set_override(real, "RENDER-LONG", "stop", "3.00", "dima")      # снимает подтверждение
    rows = _log_rows(real)
    assert list(rows[0].keys()) == list(tk.ACTION_LOG_COLUMNS)
    got = [(r["ticket_id"], r["field"], r["old"], r["new"], r["by"], r["source"]) for r in rows]
    assert got == [
        ("RENDER-LONG", "status", "pending", "confirmed", "dima", "telegram"),
        ("RENDER-SHORT", "status", "pending", "deferred", "x", "dashboard"),
        ("RENDER-LONG", "stop", "3.02", "3.00", "dima", "telegram"),
        ("RENDER-LONG", "status", "confirmed", "pending", "dima", "telegram"),
    ]
    assert all(r["ts"] for r in rows)


def test_action_log_failure_does_not_block(real, monkeypatch):
    import builtins
    real_open = builtins.open

    def flaky(file, *a, **kw):
        if str(file).endswith(tk.ACTION_LOG_NAME):
            raise PermissionError("busy")
        return real_open(file, *a, **kw)
    monkeypatch.setattr(builtins, "open", flaky)
    assert tk.set_status(real, "RENDER-LONG", tk.REJECTED, "dima").ok
