"""Запуск Telegram-бота. Только показ тикетов и ручное подтверждение, без биржи.

    python -m signal_bot.bot
"""
from __future__ import annotations

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

from . import handlers
from . import tickets as tk
from .config import Config, ConfigError, load_config

log = logging.getLogger("signal_bot")


def _keyboard(ticket: tk.Ticket) -> InlineKeyboardMarkup | None:
    if ticket.confirmed:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton("Подтвердить", callback_data=tk.make_callback_data(ticket.ticket_id))]])


async def _send_tickets(bot, chat_id: int, cfg: Config, only_pending: bool = True) -> int:
    items = tk.pending_tickets(cfg.tickets_csv) if only_pending else tk.load_tickets(cfg.tickets_csv)
    for t in items:
        await bot.send_message(chat_id, tk.format_ticket_message(t), reply_markup=_keyboard(t))
    return len(items)


def build_app(cfg: Config) -> Application:
    async def guard(update: Update) -> bool:
        user = update.effective_user
        if not handlers.is_allowed(user.id if user else None, cfg.allowed_user_ids):
            await update.effective_message.reply_text("Нет доступа.")
            return False
        return True

    async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        await update.effective_message.reply_text(
            "Бот тикетов. /tickets — неподтверждённые тикеты, /all — все.\n"
            "Кнопка «Подтвердить» только отмечает тикет в CSV, на биржу ничего не уходит."
        )

    async def cmd_tickets(update: Update, context: ContextTypes.DEFAULT_TYPE, only_pending: bool = True) -> None:
        if not await guard(update):
            return
        try:
            n = await _send_tickets(context.bot, update.effective_chat.id, cfg, only_pending)
        except tk.TicketError as exc:
            await update.effective_message.reply_text(f"Ошибка чтения CSV: {exc}")
            return
        if n == 0:
            await update.effective_message.reply_text("Неподтверждённых тикетов нет." if only_pending else "Тикетов нет.")

    async def cmd_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await cmd_tickets(update, context, only_pending=False)

    async def on_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        user = q.from_user
        out = handlers.handle_confirm(cfg.tickets_csv, q.data, user.id if user else None,
                                      user.username if user else None, cfg.allowed_user_ids)
        await q.answer(out.answer)
        if out.new_text is not None:
            try:
                await q.edit_message_text(out.new_text, reply_markup=None)
            except BadRequest as exc:  # например, «message is not modified»
                log.warning("Не удалось обновить сообщение: %s", exc)
        log.info("callback user=%s data=%s -> %s", user.id if user else None, q.data, out.answer)

    async def post_init(app: Application) -> None:
        if cfg.notify_chat_id is not None:
            try:
                n = await _send_tickets(app.bot, cfg.notify_chat_id, cfg)
                log.info("Отправлено тикетов при старте: %d", n)
            except tk.TicketError as exc:
                log.error("Ошибка чтения CSV при старте: %s", exc)
            except TelegramError as exc:
                # Например, «Chat not found»: пользователь ещё не нажал /start у бота.
                # Бот продолжает работать, тикеты можно запросить командой /tickets.
                log.warning("Не удалось разослать тикеты при старте в чат %s: %s. "
                            "Нажмите /start у бота и отправьте /tickets.", cfg.notify_chat_id, exc)

    app = Application.builder().token(cfg.token).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("tickets", cmd_tickets))
    app.add_handler(CommandHandler("all", cmd_all))
    app.add_handler(CallbackQueryHandler(on_confirm, pattern=f"^{tk.CALLBACK_PREFIX}"))
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx логирует URL запросов, а в URL Telegram API есть токен — глушим.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        cfg = load_config()
    except ConfigError as exc:
        raise SystemExit(f"Ошибка настройки: {exc}")
    log.info("Старт: %r", cfg)
    build_app(cfg).run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
