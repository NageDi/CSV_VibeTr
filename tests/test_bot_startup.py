import asyncio
from pathlib import Path

import pytest

pytest.importorskip("telegram")

from telegram.error import BadRequest  # noqa: E402

from signal_bot import bot  # noqa: E402
from signal_bot.config import load_config  # noqa: E402


def test_startup_broadcast_failure_does_not_crash(monkeypatch, caplog):
    csv_path = str(Path(__file__).resolve().parent.parent / "examples" / "tickets_tt_stops_agreed_example.csv")
    cfg = load_config({"TELEGRAM_BOT_TOKEN": "1:abc", "TICKETS_CSV": csv_path,
                       "TELEGRAM_ALLOWED_USER_IDS": "1", "TELEGRAM_NOTIFY_CHAT_ID": "1"})
    app = bot.build_app(cfg)

    async def boom(*a, **k):
        raise BadRequest("Chat not found")

    monkeypatch.setattr(bot, "_send_screen", boom)
    monkeypatch.setattr(app.bot.__class__, "set_my_commands", boom)
    asyncio.run(app.post_init(app))  # не должно бросить исключение
    assert "Chat not found" in caplog.text
