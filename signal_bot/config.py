"""Настройки бота из переменных окружения. Токен в коде и в логах не хранится."""
from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    token: str
    tickets_csv: str
    allowed_user_ids: frozenset[int]
    notify_chat_id: int | None

    def __repr__(self) -> str:  # не светим токен при печати
        return (f"Config(token=***, tickets_csv={self.tickets_csv!r}, "
                f"allowed_user_ids={sorted(self.allowed_user_ids)}, notify_chat_id={self.notify_chat_id})")


def _parse_ids(raw: str) -> frozenset[int]:
    ids = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError as exc:
            raise ConfigError(f"TELEGRAM_ALLOWED_USER_IDS: не число: {part!r}") from exc
    return frozenset(ids)


def load_config(env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise ConfigError("Не задан TELEGRAM_BOT_TOKEN в окружении")
    tickets_csv = env.get("TICKETS_CSV", "").strip()
    if not tickets_csv:
        raise ConfigError("Не задан TICKETS_CSV (путь к CSV с тикетами)")
    allowed = _parse_ids(env.get("TELEGRAM_ALLOWED_USER_IDS", ""))
    if not allowed:
        raise ConfigError("Не задан TELEGRAM_ALLOWED_USER_IDS: без него подтверждать мог бы кто угодно")
    chat_raw = env.get("TELEGRAM_NOTIFY_CHAT_ID", "").strip()
    try:
        chat_id = int(chat_raw) if chat_raw else None
    except ValueError as exc:
        raise ConfigError("TELEGRAM_NOTIFY_CHAT_ID должен быть числом") from exc
    return Config(token, tickets_csv, allowed, chat_id)
