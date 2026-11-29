"""Логика обработки команд и нажатий без зависимости от Telegram (для тестов)."""
from __future__ import annotations

from dataclasses import dataclass

from . import tickets as tk


@dataclass(frozen=True)
class CallbackOutcome:
    answer: str            # всплывающий ответ на нажатие
    new_text: str | None   # новый текст сообщения (None — не менять)
    keep_button: bool      # оставить кнопку «Подтвердить»


def is_allowed(user_id: int | None, allowed: frozenset[int]) -> bool:
    return user_id is not None and user_id in allowed


def handle_confirm(csv_path: str, data: str | None, user_id: int | None,
                   username: str | None, allowed: frozenset[int]) -> CallbackOutcome:
    if not is_allowed(user_id, allowed):
        return CallbackOutcome("Нет прав на подтверждение", None, True)
    ticket_id = tk.parse_callback_data(data)
    if ticket_id is None:
        return CallbackOutcome("Неизвестная кнопка", None, True)
    who = f"{username} ({user_id})" if username else str(user_id)
    try:
        res = tk.confirm_ticket(csv_path, ticket_id, who)
    except (tk.TicketError, OSError) as exc:  # OSError: файл занят (например, открыт в Excel)
        return CallbackOutcome(f"Ошибка CSV: {exc}"[:200], None, True)
    if not res.ok:
        return CallbackOutcome(res.message[:200], None, True)
    return CallbackOutcome(res.message[:200], tk.format_ticket_message(res.ticket), False)
