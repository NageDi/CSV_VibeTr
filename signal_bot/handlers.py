"""Логика команд и кнопок без зависимости от Telegram (для тестов).

Бот ничего не отправляет на биржу: все действия только меняют статус или параметры тикета в CSV.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import tickets as tk

# Кнопка: (текст, callback_data). Клавиатура: ряды кнопок.
Button = tuple[str, str]
Keyboard = list[list[Button]]

LIST_FILTERS = {
    "pending": ("Ожидают", lambda t: t.status == tk.PENDING),
    "confirmed": ("Подтверждённые", lambda t: t.status == tk.CONFIRMED),
    "deferred": ("Отложенные", lambda t: t.status == tk.DEFERRED),
    "rejected": ("Отклонённые", lambda t: t.status == tk.REJECTED),
    "warn": ("С предупреждениями", lambda t: bool(tk.validate_levels(t))),
    "all": ("Все", lambda t: True),
}


@dataclass(frozen=True)
class CallbackOutcome:
    answer: str                         # всплывающий ответ на нажатие
    new_text: str | None = None         # новый текст карточки (None — не менять)
    keyboard: Keyboard | None = None    # новая клавиатура карточки
    keep_button: bool = True            # совместимость: True, если карточка не изменилась
    prompt: str | None = None           # вопрос, который бот отправит отдельным сообщением
    awaiting: tuple[str, str] | None = None  # (ticket_id, "stop"|"take") — ждём ввод числа
    send_list: str | None = None        # ключ из LIST_FILTERS — прислать список тикетов


@dataclass(frozen=True)
class TextOutcome:
    reply: str
    ticket: tk.Ticket | None = None
    done: bool = True  # False — продолжаем ждать ввод


def is_allowed(user_id: int | None, allowed: frozenset[int]) -> bool:
    return user_id is not None and user_id in allowed


def who(user_id: int | None, username: str | None) -> str:
    return f"{username} ({user_id})" if username else str(user_id)


def ticket_keyboard(t: tk.Ticket) -> Keyboard:
    cb = lambda a: tk.make_callback_data(t.ticket_id, a)  # noqa: E731
    rows: Keyboard = []
    if t.status == tk.PENDING:
        rows.append([("✅ Подтвердить", cb("c")), ("❌ Отклонить", cb("r"))])
        rows.append([("⏸ Отложить", cb("d"))])
    elif t.status == tk.DEFERRED:
        rows.append([("✅ Подтвердить", cb("c")), ("❌ Отклонить", cb("r"))])
        rows.append([("↩ В ожидание", cb("p"))])
    else:  # подтверждён или отклонён
        rows.append([("↩ Вернуть в ожидание", cb("p"))])
    edit = [("✏️ Стоп", cb("s")), ("✏️ Тейк", cb("t"))]
    if t.stop_overridden or t.take_overridden:
        edit.append(("↺ Сбросить правки", cb("x")))
    rows.append(edit)
    rows.append([("🔄 Обновить", cb("u"))])
    return rows


def menu_keyboard() -> Keyboard:
    return [
        [("🟡 Ожидают", "l:pending"), ("📊 Сводка", "m:summary")],
        [("✅ Подтверждённые", "l:confirmed"), ("⏸ Отложенные", "l:deferred")],
        [("❌ Отклонённые", "l:rejected"), ("⚠ С предупреждениями", "l:warn")],
        [("📋 Все тикеты", "l:all")],
    ]


def list_tickets(csv_path: str, key: str) -> list[tk.Ticket]:
    _, pred = LIST_FILTERS[key]
    return [t for t in tk.load_tickets(csv_path) if pred(t)]


def _card(res: tk.ConfirmResult) -> tuple[str, Keyboard]:
    return tk.format_ticket_message(res.ticket), ticket_keyboard(res.ticket)


def handle_callback(csv_path: str, data: str | None, user_id: int | None,
                    username: str | None, allowed: frozenset[int]) -> CallbackOutcome:
    if not is_allowed(user_id, allowed):
        return CallbackOutcome("Нет доступа")
    if data and data.startswith("l:") and data[2:] in LIST_FILTERS:
        return CallbackOutcome(LIST_FILTERS[data[2:]][0], send_list=data[2:])
    if data == "m:summary":
        return CallbackOutcome("Сводка", send_list="summary")
    parsed = tk.parse_action(data)
    if parsed is None:
        return CallbackOutcome("Неизвестная кнопка")
    action, ticket_id = parsed
    by = who(user_id, username)
    try:
        if action in tk.ACTIONS:
            res = tk.set_status(csv_path, ticket_id, tk.ACTIONS[action], by)
            if action == "c" and res.ok and not res.already:
                res = tk.ConfirmResult(True, False, f"Тикет {ticket_id} подтверждён. На биржу ничего не отправлено.", res.ticket)
        elif action == "x":
            res = tk.set_override(csv_path, ticket_id, "stop", None, by)
            if res.ok:
                res2 = tk.set_override(csv_path, ticket_id, "take", None, by)
                res = res2 if res2.ok else res
        elif action in ("s", "t"):
            t = tk.find_ticket(csv_path, ticket_id)
            if t is None:
                return CallbackOutcome(f"Тикет {ticket_id} не найден в CSV")
            fld = "stop" if action == "s" else "take"
            cur = t.stop if fld == "stop" else t.take
            name = "стоп" if fld == "stop" else "тейк"
            hint = "ниже входа" if (t.side.lower() in {"long", "buy"}) == (fld == "stop") else "выше входа"
            return CallbackOutcome(
                f"Жду новый {name}",
                prompt=(f"Новый {name} для {ticket_id} (сейчас {cur}). Пришлите число, {hint}.\n"
                        f"«-» — вернуть согласованный, /cancel — отмена."),
                awaiting=(ticket_id, fld),
            )
        else:  # "u" — обновить карточку
            t = tk.find_ticket(csv_path, ticket_id)
            if t is None:
                return CallbackOutcome(f"Тикет {ticket_id} не найден в CSV")
            return CallbackOutcome("Обновлено", tk.format_ticket_message(t), ticket_keyboard(t), keep_button=False)
    except (tk.TicketError, OSError) as exc:  # OSError: файл занят (например, открыт в Excel)
        return CallbackOutcome(f"Ошибка CSV: {exc}"[:200])
    if not res.ok:
        return CallbackOutcome(res.message[:200])
    text, kb = _card(res)
    return CallbackOutcome(res.message[:200], text, kb, keep_button=False)


def handle_text(csv_path: str, awaiting: tuple[str, str], text: str, user_id: int | None,
                username: str | None, allowed: frozenset[int]) -> TextOutcome:
    """Ответ на вопрос «новый стоп/тейк». done=False — ввод неверный, ждём ещё."""
    if not is_allowed(user_id, allowed):
        return TextOutcome("Нет доступа")
    ticket_id, fld = awaiting
    raw = text.strip()
    value = None if raw in {"-", "—", "сброс", "reset"} else raw
    try:
        res = tk.set_override(csv_path, ticket_id, fld, value, who(user_id, username))
    except (tk.TicketError, OSError) as exc:
        return TextOutcome(f"Ошибка CSV: {exc}"[:300])
    if not res.ok:
        return TextOutcome(res.message + "\nПопробуйте ещё раз или /cancel.", done=False)
    return TextOutcome(res.message, res.ticket)


def handle_confirm(csv_path: str, data: str | None, user_id: int | None,
                   username: str | None, allowed: frozenset[int]) -> CallbackOutcome:
    """Совместимость со старыми кнопками «confirm:<id>»."""
    out = handle_callback(csv_path, data, user_id, username, allowed)
    if out.answer == "Нет доступа":
        return CallbackOutcome("Нет прав на подтверждение")
    return out
