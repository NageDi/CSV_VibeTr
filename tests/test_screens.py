import shutil
from pathlib import Path

import pytest

from signal_bot import handlers
from signal_bot import screens as sc
from signal_bot import tickets as tk

REAL = Path(__file__).resolve().parent.parent / "examples" / "tickets_tt_stops_agreed_example.csv"
ME = frozenset({42})


@pytest.fixture
def real(tmp_path):
    p = tmp_path / "t.csv"
    shutil.copy(REAL, p)
    return str(p)


def cb(path, data, state=None, user=42):
    return handlers.handle_callback(path, data, user, "dima", ME, {} if state is None else state)


def buttons(screen):
    return [b for row in screen.keyboard for b in row]


def labels(screen):
    return [t for t, _ in buttons(screen)]


def datas(screen):
    return [d for _, d in buttons(screen)]


# ---------- экраны ----------

def test_home_counts_and_navigation(real):
    s = sc.home(tk.load_tickets(real))
    assert "🟡 3 ожидают" in s.text and "Риск в работе" in s.text and "ничего не отправляет" in s.text
    assert {"L:p:0", "L:c:0", "L:d:0", "L:r:0", "R", "L:a:0", "h"} <= set(datas(s))


def test_list_sorted_by_risk_and_paged(tmp_path):
    rows = ["symbol,side,limit,price,qty,note,take_100d_extreme,stop_agreed"]
    for i in range(1, 12):
        rows.append(f"C{i:02d}USDT,LONG,1,100,{i},,200,90")   # риск = qty × 10
    p = tmp_path / "many.csv"
    p.write_text("\n".join(rows) + "\n", encoding="utf-8")
    ts = tk.load_tickets(p)
    s0 = sc.list_screen(ts, "p", 0)
    tickets0 = [d for d in datas(s0) if d.startswith("T:")]
    assert len(tickets0) == sc.PAGE_SIZE and tickets0[0] == "T:p:C11-LONG"   # самый рискованный сверху
    assert "1/2" in labels(s0) and "L:p:1" in datas(s0)
    s1 = sc.list_screen(ts, "p", 1)
    assert len([d for d in datas(s1) if d.startswith("T:")]) == 3 and "L:p:0" in datas(s1)
    assert sc.list_screen(ts, "p", 99).text == s1.text                       # страница за краем


def test_empty_list(real):
    s = sc.list_screen(tk.load_tickets(real), "c", 0)
    assert "пусто" in s.text and datas(s) == ["h"]


def test_card_has_levels_actions_and_neighbors(real):
    ts = tk.load_tickets(real)
    s = sc.card(ts, "p", "PENGU-LONG")
    assert "<pre>" in s.text and "В позиции" in s.text and "исполнена" in s.text
    assert "R:R <b>" in s.text and "убыток при стопе" in s.text
    assert {"A:c:p:PENGU-LONG", "A:r:p:PENGU-LONG", "A:d:p:PENGU-LONG",
            "E:stop:p:PENGU-LONG", "E:take:p:PENGU-LONG"} <= set(datas(s))
    assert any(d.startswith("T:p:") for d in datas(s))                       # пред./след.
    assert sc.check_callback_sizes(s)


def test_card_escapes_html(tmp_path):
    p = tmp_path / "x.csv"
    p.write_text("symbol,side,limit,price,qty,note,take_100d_extreme,stop_agreed\n"
                 "A<b>USDT,LONG,1,100,1,,200,90\n", encoding="utf-8")
    s = sc.card(tk.load_tickets(p), "a", "A<B>-LONG")
    assert "A&lt;B&gt;" in s.text and "<b>USDT" not in s.text


def test_parse_routes():
    assert sc.parse("h").kind == "home" and sc.parse("R").kind == "risk" and sc.parse("n").kind == "noop"
    assert sc.parse("L:d:2") == sc.Route("list", "d", page=2)
    assert sc.parse("T:p:NEAR-SHORT").ticket_id == "NEAR-SHORT"
    assert sc.parse("A:r:w:NEAR-SHORT") == sc.Route("action", "w", ticket_id="NEAR-SHORT", action="r")
    assert sc.parse("E:take:p:X-LONG").field == "take"
    assert sc.parse("confirm:X-LONG") == sc.Route("action", "p", ticket_id="X-LONG", action="c")
    assert sc.parse("c:X-LONG").action == "c"
    for bad in (None, "", "L:z:0", "L:p:x", "A:q:p:X", "zzz"):
        assert sc.parse(bad).kind == "unknown"


# ---------- контроллер ----------

def test_access_denied(real):
    r = cb(real, "A:c:p:RENDER-LONG", user=7)
    assert r.answer == "Нет доступа" and r.screen is None
    assert tk.find_ticket(real, "RENDER-LONG").status == tk.PENDING
    t = handlers.handle_text(real, "2.9", 7, None, ME, {"edit": {"tid": "RENDER-LONG", "field": "stop", "list": "p"}})
    assert "Нет доступа" in t.screen.text


def test_confirm_from_list_then_next(real):
    r = cb(real, "A:c:p:RENDER-LONG")
    assert tk.find_ticket(real, "RENDER-LONG").status == tk.CONFIRMED
    assert "✅ Подтверждён" in r.screen.text and "ничего не отправлено" in r.screen.text.lower()
    assert "A:p:p:RENDER-LONG" in datas(r.screen)                           # можно вернуть
    assert "A:c:p:RENDER-LONG" not in datas(r.screen)
    assert any(d.startswith("T:p:") and d != "T:p:RENDER-LONG" for d in datas(r.screen))  # «След.» ведёт дальше


def test_reject_defer_undo(real):
    cb(real, "A:r:p:RENDER-SHORT")
    cb(real, "A:d:p:PENGU-LONG")
    assert {t.ticket_id: t.status for t in tk.load_tickets(real)} == {
        "RENDER-LONG": "pending", "RENDER-SHORT": "rejected", "PENGU-LONG": "deferred"}
    r = cb(real, "A:p:r:RENDER-SHORT")
    assert tk.find_ticket(real, "RENDER-SHORT").status == tk.PENDING and "Возвращён" in r.screen.text


def test_edit_flow_with_preview_and_save(real):
    state = {}
    r = cb(real, "E:stop:p:RENDER-LONG", state)
    assert "Новый стоп" in r.screen.text and "ниже всех лимиток" in r.screen.text
    bad = handlers.handle_text(real, "3.1", 42, "dima", ME, state)        # выше L2 = 3.05
    assert "стоп не ниже входа" in bad.screen.text and not bad.new_message
    nan = handlers.handle_text(real, "abc", 42, "dima", ME, state)
    assert "не похоже на цену" in nan.screen.text
    prev = handlers.handle_text(real, "2,95", 42, "dima", ME, state)
    assert "Предпросмотр" in prev.screen.text and "2.95" in prev.screen.text
    assert tk.find_ticket(real, "RENDER-LONG").stop == "3.02"              # ещё не записано
    saved = cb(real, "S:p:RENDER-LONG", state)
    t = tk.find_ticket(real, "RENDER-LONG")
    assert t.stop == "2.95" and t.stop_agreed == "3.02" and "💾" in saved.screen.text
    assert "Z:p:RENDER-LONG" in datas(saved.screen)                        # кнопка сброса правок
    reset = cb(real, "Z:p:RENDER-LONG", state)
    assert tk.find_ticket(real, "RENDER-LONG").stop == "3.02" and "согласованным" in reset.screen.text


def test_edit_cancel_and_save_without_value(real):
    state = {}
    cb(real, "E:take:p:RENDER-SHORT", state)
    assert cb(real, "S:p:RENDER-SHORT", state).answer == "Нечего сохранять"
    cb(real, "E:take:p:RENDER-SHORT", state)
    r = cb(real, "X:p:RENDER-SHORT", state)
    assert r.answer == "Отменено" and "edit" not in state


def test_edit_preview_warns_confirmation_reset(real):
    state = {}
    cb(real, "A:c:p:RENDER-LONG", state)
    cb(real, "E:stop:p:RENDER-LONG", state)
    prev = handlers.handle_text(real, "2.9", 42, None, ME, state)
    assert "Подтверждение будет снято" in prev.screen.text


def test_reply_keyboard_buttons(real):
    state = {"edit": {"tid": "RENDER-LONG", "field": "stop", "list": "p"}}
    r = handlers.handle_text(real, sc.REPLY_PENDING, 42, None, ME, state)
    assert r.new_message and "Ожидают" in r.screen.text and "edit" not in state
    assert "Риск по статусам" in handlers.handle_text(real, sc.REPLY_RISK, 42, None, ME, {}).screen.text
    assert "Тикеты" in handlers.handle_text(real, sc.REPLY_HOME, 42, None, ME, {}).screen.text
    assert "🏠 Меню" in handlers.handle_text(real, "привет", 42, None, ME, {}).screen.text


def test_old_buttons_and_unknown(real):
    cb(real, "confirm:RENDER-LONG")
    assert tk.find_ticket(real, "RENDER-LONG").status == tk.CONFIRMED
    r = cb(real, "garbage")
    assert "устарела" in r.answer and "Тикеты" in r.screen.text


def test_open_card_by_command(real):
    assert "PENGU-LONG" in handlers.open_card(real, "pengu-long").screen.text
    assert "не найден" in handlers.open_card(real, "NOPE").screen.text


def test_locked_file_shows_error_screen(real, monkeypatch):
    def boom(*a, **k):
        raise PermissionError("locked")
    monkeypatch.setattr(tk.os, "replace", boom)
    monkeypatch.setattr(tk.time, "sleep", lambda s: None)
    r = cb(real, "A:c:p:RENDER-LONG")
    assert "Excel" in r.screen.text
    assert tk.find_ticket(real, "RENDER-LONG").status == tk.PENDING


def test_all_screens_fit_callback_limit(real):
    ts = tk.load_tickets(real)
    screens = [sc.home(ts), sc.risk_screen(ts)] + [sc.list_screen(ts, k, 0) for k in sc.LISTS]
    screens += [sc.card(ts, k, t.ticket_id) for k in sc.LISTS for t in ts]
    assert all(sc.check_callback_sizes(s) for s in screens)


def test_labels_fit_narrow_screen(real):
    ts = tk.load_tickets(real)
    # много тикетов в каждом статусе, чтобы числа были двузначными
    screens = [sc.home(ts), sc.risk_screen(ts)] + [sc.list_screen(ts, k, 0) for k in sc.LISTS]
    screens += [sc.card(ts, k, t.ticket_id) for k in sc.LISTS for t in ts]
    for s in screens:
        assert sc.labels_fit(s) == [], s.keyboard


def test_home_labels_number_first(real):
    labels = [t for row in sc.home(tk.load_tickets(real)).keyboard for t, _ in row]
    assert "✅ 0 подтв." in labels and "🟡 3 ждут" in labels


def test_long_symbol_list_button_fits(tmp_path):
    p = tmp_path / "x.csv"
    p.write_text("symbol,side,limit,price,qty,note,take_100d_extreme,stop_agreed\n"
                 "1000FARTCOINUSDT,SHORT,1,0.2477,8070,,0.1091,0.266049\n", encoding="utf-8")
    s = sc.list_screen(tk.load_tickets(p), "p", 0)
    assert sc.labels_fit(s) == []


# ---------- ссылки из дашборда: t.me/<бот>?start=dash_<status>_<SYMBOL>_<SIDE> ----------

@pytest.mark.parametrize("payload,expected", [
    ("dash_confirmed_NEARUSDT_SHORT", ("confirmed", "NEAR-SHORT")),
    ("dash_pending_1000FARTCOINUSDT_SHORT", ("pending", "1000FARTCOIN-SHORT")),
    ("dash_deferred_RENDERUSDT_LONG", ("deferred", "RENDER-LONG")),
    ("dash_rejected_ADAUSDT_LONG", ("rejected", "ADA-LONG")),
])
def test_parse_start_payload(payload, expected):
    assert handlers.parse_start_payload(payload) == expected


@pytest.mark.parametrize("payload", [None, "", "hello", "dash_buy_NEARUSDT_SHORT", "dash_confirmed_NEARUSDT",
                                     "dash_confirmed__SHORT", "dash_confirmed_NE-AR_SHORT", "dash_" + "A" * 70])
def test_parse_start_payload_rejects(payload):
    assert handlers.parse_start_payload(payload) is None


def test_deep_link_applies_status(real):
    r = handlers.handle_start_payload(real, "dash_confirmed_RENDERUSDT_LONG", 42, ME)
    assert r.answer == "🖥 Из дашборда: ✅ RENDER-LONG — подтверждён"
    t = next(t for t in tk.load_tickets(real) if t.ticket_id == "RENDER-LONG")
    assert t.status == tk.CONFIRMED and t.status_by == handlers.DEEP_LINK_BY
    assert r.new_message and r.screen is not None
    again = handlers.handle_start_payload(real, "dash_confirmed_RENDERUSDT_LONG", 42, ME)
    assert "уже был" in again.answer


def test_deep_link_denied_and_unknown(real):
    assert handlers.handle_start_payload(real, "dash_rejected_RENDERUSDT_LONG", 7, ME).answer == "Нет доступа"
    assert all(t.status == tk.PENDING for t in tk.load_tickets(real))
    r = handlers.handle_start_payload(real, "dash_rejected_NEARUSDT_SHORT", 42, ME)
    assert "не применено" in r.answer and "не найден" in r.answer
    assert handlers.handle_start_payload(real, None, 42, ME) is None


def test_filled_flow_in_ui(real):
    cb(real, "A:c:a:RENDER-LONG")
    s = sc.card(tk.load_tickets(real), "a", "RENDER-LONG")
    datas = [d for row in s.keyboard for _, d in row]
    assert "A:f:a:RENDER-LONG" in datas
    r = cb(real, "A:f:a:RENDER-LONG")
    assert "в позиции" in r.screen.text
    h = sc.home(tk.load_tickets(real))
    assert ("📈 1 в поз.", "L:f:0") in [b for row in h.keyboard for b in row]
    assert sc.labels_fit(h) == [] and sc.labels_fit(sc.list_screen(tk.load_tickets(real), "f")) == []
    link = handlers.handle_start_payload(real, "dash_filled_RENDERUSDT_SHORT", 42, ME)
    assert link.answer == "🖥 Из дашборда: 📈 RENDER-SHORT — в позиции"
