"""Контроллер бота без зависимости от Telegram (для тестов).

По нажатию или тексту возвращает, какой экран показать. Состояние пользователя (идёт ли правка
уровня) хранится в обычном dict, в боте это context.user_data.
Бот ничего не отправляет на биржу.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import screens as sc
from . import tickets as tk

EDIT_KEY = "edit"   # {"tid", "field", "list", "value"?}


@dataclass(frozen=True)
class Reply:
    answer: str = ""              # всплывающая подсказка на нажатие (callback)
    screen: sc.Screen | None = None
    new_message: bool = False     # True — прислать новым сообщением, иначе изменить текущее


def is_allowed(user_id: int | None, allowed: frozenset[int]) -> bool:
    return user_id is not None and user_id in allowed


def who(user_id: int | None, username: str | None) -> str:
    return f"{username} ({user_id})" if username else str(user_id)


def _load(csv_path: str) -> list[tk.Ticket]:
    return tk.load_tickets(csv_path)


def _error_screen(exc: Exception) -> sc.Screen:
    msg = str(exc)
    if isinstance(exc, PermissionError):
        msg = "CSV занят другой программой (например, открыт в Excel). Закройте файл и повторите."
    return sc.Screen(f"⚠ Ошибка CSV: {sc.e(msg)[:400]}", [[("🔄 Повторить", "h"), ("🏠 Меню", "h")]])


def home(csv_path: str) -> Reply:
    try:
        return Reply(screen=sc.home(_load(csv_path)), new_message=True)
    except (tk.TicketError, OSError) as exc:
        return Reply(screen=_error_screen(exc), new_message=True)


def open_list(csv_path: str, key: str = "p") -> Reply:
    try:
        return Reply(screen=sc.list_screen(_load(csv_path), key, 0), new_message=True)
    except (tk.TicketError, OSError) as exc:
        return Reply(screen=_error_screen(exc), new_message=True)


def open_risk(csv_path: str) -> Reply:
    try:
        return Reply(screen=sc.risk_screen(_load(csv_path)), new_message=True)
    except (tk.TicketError, OSError) as exc:
        return Reply(screen=_error_screen(exc), new_message=True)


def open_card(csv_path: str, ticket_id: str) -> Reply:
    try:
        ts = _load(csv_path)
    except (tk.TicketError, OSError) as exc:
        return Reply(screen=_error_screen(exc), new_message=True)
    tid = ticket_id.strip().upper()
    if all(t.ticket_id != tid for t in ts):
        ids = ", ".join(t.ticket_id for t in ts[:6])
        return Reply(screen=sc.Screen(f"Тикет {sc.e(tid)} не найден. Например: {sc.e(ids)}…", [[("🏠 Меню", "h")]]), new_message=True)
    return Reply(screen=sc.card(ts, "a", tid), new_message=True)


DEEP_LINK_STATUSES = {tk.CONFIRMED, tk.REJECTED, tk.DEFERRED, tk.PENDING}
DEEP_LINK_BY = "dashboard-link"


def parse_start_payload(payload: str | None) -> tuple[str, str] | None:
    """`dash_<status>_<SYMBOL>_<SIDE>` -> (status, ticket_id). Остальное -> None.

    Пример: dash_confirmed_NEARUSDT_SHORT -> ("confirmed", "NEAR-SHORT").
    """
    if not payload or not payload.startswith("dash_") or len(payload) > 64:
        return None
    rest = payload[5:]
    status, _, rest = rest.partition("_")
    symbol, _, side = rest.rpartition("_")
    if status not in DEEP_LINK_STATUSES or not symbol or not side:
        return None
    if not all(ch.isalnum() and ch.isascii() for ch in symbol + side):
        return None
    tid = tk.ticket_id_for(symbol, side)
    return (status, tid) if tid else None


def handle_start_payload(csv_path: str, payload: str | None, user_id: int | None,
                         allowed: frozenset[int]) -> Reply | None:
    """Ссылка из дашборда t.me/<бот>?start=dash_... Применяет статус и показывает карточку.

    None — payload не из дашборда (обычный /start).
    """
    parsed = parse_start_payload(payload)
    if parsed is None:
        return None
    if not is_allowed(user_id, allowed):
        return Reply("Нет доступа")
    status, tid = parsed
    try:
        res = tk.set_status(csv_path, tid, status, DEEP_LINK_BY)
        ts = _load(csv_path)
    except (tk.TicketError, OSError) as exc:
        return Reply(f"🖥 Из дашборда не применено ({tid}): {exc}", _error_screen(exc), True)
    label = tk.STATUS_LABELS[status]
    if res.ok:
        text = f"🖥 Из дашборда: {tk.STATUS_ICONS[status]} {tid} — {label}"
        if res.already:
            text += " (уже был)"
    else:
        text = f"🖥 Из дашборда не применено ({tid}): {res.message}"
    if all(t.ticket_id != tid for t in ts):
        return Reply(text, sc.home(ts), new_message=True)
    return Reply(text, sc.card(ts, "a", tid, notice=text), new_message=True)


def handle_callback(csv_path: str, data: str | None, user_id: int | None, username: str | None,
                    allowed: frozenset[int], state: dict) -> Reply:
    if not is_allowed(user_id, allowed):
        return Reply("Нет доступа")
    r = sc.parse(data)
    if r.kind == "noop":
        return Reply()
    if r.kind == "unknown":
        return Reply("Кнопка устарела, открываю меню", home(csv_path).screen)
    if r.kind not in ("save", "edit"):
        state.pop(EDIT_KEY, None)  # любая навигация отменяет начатую правку
    by = who(user_id, username)
    try:
        if r.kind == "home":
            return Reply("", sc.home(_load(csv_path)))
        if r.kind == "risk":
            return Reply("", sc.risk_screen(_load(csv_path)))
        if r.kind == "list":
            return Reply("", sc.list_screen(_load(csv_path), r.key, r.page))
        if r.kind in ("card", "cancel"):
            return Reply("Отменено" if r.kind == "cancel" else "", sc.card(_load(csv_path), r.key, r.ticket_id))
        if r.kind == "action":
            res = tk.set_status(csv_path, r.ticket_id, sc.ACTIONS[r.action], by)
            ts = _load(csv_path)
            if not res.ok:
                return Reply(res.message[:190], sc.card(ts, r.key, r.ticket_id, notice=res.message))
            note = "" if res.already else sc.ACTION_DONE[r.action]
            if r.action == "c" and not res.already:
                note += ". На биржу ничего не отправлено"
            return Reply(res.message[:190], sc.card(ts, r.key, r.ticket_id, notice=note))
        if r.kind == "reset":
            res = tk.set_override(csv_path, r.ticket_id, "stop", None, by)
            if res.ok:
                res = tk.set_override(csv_path, r.ticket_id, "take", None, by)
            return Reply(res.message[:190], sc.card(_load(csv_path), r.key, r.ticket_id,
                                                    notice="↺ Уровни возвращены к согласованным" if res.ok else res.message))
        if r.kind == "edit":
            t = tk.find_ticket(csv_path, r.ticket_id)
            if t is None:
                return Reply("Тикет не найден", sc.home(_load(csv_path)))
            state[EDIT_KEY] = {"tid": t.ticket_id, "field": r.field, "list": r.key}
            return Reply("Пришлите число в чат", sc.edit_prompt(t, r.field, r.key))
        if r.kind == "save":
            ed = state.get(EDIT_KEY)
            if not ed or ed.get("tid") != r.ticket_id or "value" not in ed:
                return Reply("Нечего сохранять", sc.card(_load(csv_path), r.key, r.ticket_id))
            state.pop(EDIT_KEY, None)
            res = tk.set_override(csv_path, r.ticket_id, ed["field"], ed["value"], by)
            return Reply(res.message[:190], sc.card(_load(csv_path), r.key, r.ticket_id,
                                                    notice=("💾 " + res.message) if res.ok else res.message))
    except (tk.TicketError, OSError) as exc:  # OSError: файл занят (например, открыт в Excel)
        return Reply("Ошибка CSV", _error_screen(exc))
    return Reply("Неизвестная кнопка")


def handle_text(csv_path: str, text: str, user_id: int | None, username: str | None,
                allowed: frozenset[int], state: dict) -> Reply:
    """Текст в чате: кнопки постоянной клавиатуры или число при правке уровня."""
    if not is_allowed(user_id, allowed):
        return Reply(screen=sc.Screen("Нет доступа.", []), new_message=True)
    raw = (text or "").strip()
    if raw in (sc.REPLY_HOME, sc.REPLY_PENDING, sc.REPLY_RISK):
        state.pop(EDIT_KEY, None)
        return {sc.REPLY_HOME: home, sc.REPLY_PENDING: open_list, sc.REPLY_RISK: open_risk}[raw](csv_path)
    ed = state.get(EDIT_KEY)
    if not ed:
        return Reply(screen=sc.Screen("Откройте меню кнопкой «🏠 Меню» внизу или командой /start.",
                                      [[("🏠 Меню", "h")]]), new_message=True)
    value = None if raw in {"-", "—", "сброс", "reset"} else raw
    try:
        before, after, err = tk.preview_override(csv_path, ed["tid"], ed["field"], value)
        if err:
            t = before or tk.find_ticket(csv_path, ed["tid"])
            if t is None:
                state.pop(EDIT_KEY, None)
                return Reply(screen=sc.home(_load(csv_path)), new_message=True)
            return Reply(screen=sc.edit_prompt(t, ed["field"], ed["list"], error=err + ". Попробуйте ещё раз."))
    except (tk.TicketError, OSError) as exc:
        return Reply(screen=_error_screen(exc))
    ed["value"] = value
    return Reply(screen=sc.edit_preview(before, after, ed["field"], ed["list"]))
