import json
import shutil
from pathlib import Path

import pytest

from signal_bot import inbox
from signal_bot import tickets as tk

REAL = Path(__file__).resolve().parent.parent / "examples" / "tickets_tt_stops_agreed_example.csv"


@pytest.fixture
def real(tmp_path):
    p = tmp_path / "t.csv"
    shutil.copy(REAL, p)
    return p


def add(p, **a):
    box, _ = inbox.default_paths(p)
    with open(box, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(a) + "\n")


def test_applies_dashboard_action_once(real):
    add(real, id="1", symbol="RENDERUSDT", side="SHORT", status="confirmed", source="dashboard")
    res = inbox.process_inbox(real)
    assert [(r.ticket_id, r.ok, r.changed) for r in res] == [("RENDER-SHORT", True, True)]
    t = tk.find_ticket(real, "RENDER-SHORT")
    assert t.status == tk.CONFIRMED and t.confirmed_by == "dashboard"
    assert inbox.process_inbox(real) == []                         # уже обработано
    assert "🖥 Из дашборда: ✅ RENDER-SHORT" in inbox.notice_text(res[0])


def test_back_to_pending_and_order(real):
    add(real, id="a", symbol="PENGUUSDT", side="LONG", status="deferred")
    add(real, id="b", symbol="PENGUUSDT", side="LONG", status="pending")
    inbox.process_inbox(real)
    assert tk.find_ticket(real, "PENGU-LONG").status == tk.PENDING
    rows = real.read_text(encoding="utf-8").splitlines()
    assert rows[5].split(",")[-6:] == ["", "", "", "", "", ""]      # исключённая L1 не тронута


def test_partial_line_waits(real):
    box, _ = inbox.default_paths(real)
    box.write_text('{"id":"x","symbol":"RENDERUSDT","side":"LONG","status":"rejected"', encoding="utf-8")
    assert inbox.process_inbox(real) == []
    with open(box, "a", encoding="utf-8") as fh:
        fh.write("}\n")
    assert inbox.process_inbox(real)[0].ok
    assert tk.find_ticket(real, "RENDER-LONG").status == tk.REJECTED


def test_bad_lines_are_skipped(real):
    box, done = inbox.default_paths(real)
    box.write_text("not json\n" + json.dumps({"id": "2", "symbol": "XUSDT", "side": "LONG", "status": "confirmed"}) + "\n"
                   + json.dumps({"id": "3", "symbol": "RENDERUSDT", "side": "LONG", "status": "exploded"}) + "\n",
                   encoding="utf-8")
    res = inbox.process_inbox(real)
    assert [r.ok for r in res] == [False, False]
    assert "не найден" in res[0].message
    assert set(done.read_text(encoding="utf-8").split()) == {"line-1-invalid", "2", "3"}


def test_locked_csv_retries_later(real, monkeypatch):
    add(real, id="9", symbol="RENDERUSDT", side="LONG", status="confirmed")
    monkeypatch.setattr(tk, "LOCK_TIMEOUT_SEC", 0.1)
    tk.lock_path(real).write_text("busy", encoding="utf-8")
    orig = tk.csv_lock
    monkeypatch.setattr(tk, "csv_lock", lambda p, timeout=0.1, stale=30: orig(p, timeout=0.1, stale=stale))
    assert inbox.process_inbox(real) == []
    tk.lock_path(real).unlink()
    assert inbox.process_inbox(real)[0].ok


def test_ticket_id_for():
    assert tk.ticket_id_for("nearusdt", "short") == "NEAR-SHORT"
    assert tk.ticket_id_for("", "LONG") == ""
