import os
import shutil
import threading
import time
from pathlib import Path

import pytest

from signal_bot import tickets as tk

REAL = Path(__file__).resolve().parent.parent / "examples" / "tickets_tt_stops_agreed_example.csv"


@pytest.fixture
def real(tmp_path):
    p = tmp_path / "t.csv"
    shutil.copy(REAL, p)
    return p


def test_lock_is_released(real):
    tk.set_status(real, "RENDER-LONG", tk.CONFIRMED, "a")
    assert not tk.lock_path(real).exists()


def test_waits_for_foreign_lock(real, monkeypatch):
    lp = tk.lock_path(real)
    lp.write_text("dashboard", encoding="utf-8")
    threading.Timer(0.3, lp.unlink).start()           # «дашборд» дописал и снял замок
    t0 = time.monotonic()
    assert tk.set_status(real, "RENDER-LONG", tk.CONFIRMED, "a").ok
    assert time.monotonic() - t0 >= 0.25


def test_times_out_on_held_lock(real, monkeypatch):
    monkeypatch.setattr(tk, "LOCK_TIMEOUT_SEC", 0.3)
    tk.lock_path(real).write_text("dashboard", encoding="utf-8")
    with pytest.raises(tk.TicketError, match="другая программа"):
        with tk.csv_lock(real, timeout=0.3):
            pass
    assert tk.find_ticket(real, "RENDER-LONG").status == tk.PENDING


def test_stale_lock_is_removed(real):
    lp = tk.lock_path(real)
    lp.write_text("old", encoding="utf-8")
    old = time.time() - 120
    os.utime(lp, (old, old))
    assert tk.set_status(real, "RENDER-LONG", tk.REJECTED, "a").ok
    assert not lp.exists()


def test_rereads_changes_made_by_other_writer(real):
    """Дашборд поменял статус в файле — бот видит это при следующем действии и не затирает."""
    text = real.read_text(encoding="utf-8").splitlines()
    text[0] += ",status"
    text = [text[0]] + [line + ("," + ("deferred" if line.startswith("RENDERUSDT,SHORT") else "")) for line in text[1:]]
    real.write_text("\n".join(text) + "\n", encoding="utf-8")
    assert tk.find_ticket(real, "RENDER-SHORT").status == tk.DEFERRED
    tk.set_status(real, "RENDER-LONG", tk.CONFIRMED, "a")
    assert tk.find_ticket(real, "RENDER-SHORT").status == tk.DEFERRED


def test_replace_retries_on_windows_sharing_violation(real, monkeypatch):
    calls = {"n": 0}
    orig = os.replace

    def flaky(a, b):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("in use")
        return orig(a, b)

    monkeypatch.setattr(tk.os, "replace", flaky)
    monkeypatch.setattr(tk.time, "sleep", lambda s: None)
    assert tk.set_status(real, "RENDER-LONG", tk.CONFIRMED, "a").ok and calls["n"] == 3
