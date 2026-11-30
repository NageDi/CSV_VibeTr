"""Запуск Telegram-бота. Показ тикетов, статусы и правка уровней в CSV. Без биржи.

    python -m signal_bot.bot
"""
from __future__ import annotations

import logging

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from . import handlers
from . import tickets as tk
from .config import Config, ConfigError, load_config

log = logging.getLogger("signal_bot")

HELP = (
    "Бот тикетов. На биржу он ничего не отправляет: всё записывается только в CSV.\n\n"
    "/tickets — ожидающие тикеты\n"
    "/all — все тикеты\n"
    "/summary — сводка по статусам и риску\n"
    "/ticket <id> — один тикет, например /ticket PENGU-LONG\n"
    "/menu — кнопки списков\n"
    "/cancel — отменить ввод стопа или тейка\n\n"
    "Кнопки на карточке: подтвердить, отклонить, отложить, вернуть в ожидание, "
    "изменить стоп или тейк, обновить."
)


def _markup(kb: handlers.Keyboard | None) -> InlineKeyboardMarkup | None:
    if not kb:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in kb])


async def _send_card(bot, chat_id: int, t: tk.Ticket) -> None:
    await bot.send_message(chat_id, tk.format_ticket_message(t), reply_markup=_markup(handlers.ticket_keyboard(t)))


async def _send_list(bot, chat_id: int, cfg: Config, key: str) -> int:
    if key == "summary":
        await bot.send_message(chat_id, tk.format_summary(tk.load_tickets(cfg.tickets_csv)),
                               reply_markup=_markup(handlers.menu_keyboard()))
        return 0
    items = handlers.list_tickets(cfg.tickets_csv, key)
    for t in items:
        await _send_card(bot, chat_id, t)
    if not items:
        await bot.send_message(chat_id, f"{handlers.LIST_FILTERS[key][0]}: нет тикетов.",
                               reply_markup=_markup(handlers.menu_keyboard()))
    return len(items)


async def _send_tickets(bot, chat_id: int, cfg: Config, only_pending: bool = True) -> int:
    return await _send_list(bot, chat_id, cfg, "pending" if only_pending else "all")


def build_app(cfg: Config) -> Application:
    async def guard(update: Update) -> bool:
        user = update.effective_user
        if not handlers.is_allowed(user.id if user else None, cfg.allowed_user_ids):
            await update.effective_message.reply_text("Нет доступа.")
            return False
        return True

    async def safe(update: Update, coro) -> None:
        try:
            await coro
        except tk.TicketError as exc:
            await update.effective_message.reply_text(f"Ошибка чтения CSV: {exc}")

    async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        await update.effective_message.reply_text(HELP, reply_markup=_markup(handlers.menu_keyboard()))

    def list_cmd(key: str):
        async def cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if await guard(update):
                await safe(update, _send_list(context.bot, update.effective_chat.id, cfg, key))
        return cmd

    async def cmd_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        if not context.args:
            await update.effective_message.reply_text("Укажите id, например /ticket PENGU-LONG")
            return
        tid = context.args[0].strip().upper()
        try:
            t = tk.find_ticket(cfg.tickets_csv, tid)
        except tk.TicketError as exc:
            await update.effective_message.reply_text(f"Ошибка чтения CSV: {exc}")
            return
        if t is None:
            await update.effective_message.reply_text(f"Тикет {tid} не найден")
            return
        await _send_card(context.bot, update.effective_chat.id, t)

    async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not await guard(update):
            return
        had = context.user_data.pop("awaiting", None)
        await update.effective_message.reply_text("Ввод отменён." if had else "Нечего отменять.")

    async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        user = q.from_user
        out = handlers.handle_callback(cfg.tickets_csv, q.data, user.id if user else None,
                                       user.username if user else None, cfg.allowed_user_ids)
        await q.answer(out.answer[:190])
        log.info("callback user=%s data=%s -> %s", user.id if user else None, q.data, out.answer)
        if out.new_text is not None:
            try:
                await q.edit_message_text(out.new_text, reply_markup=_markup(out.keyboard))
            except BadRequest as exc:  # например, «message is not modified»
                log.warning("Не удалось обновить сообщение: %s", exc)
        if out.awaiting:
            context.user_data["awaiting"] = out.awaiting
            context.user_data["card"] = (q.message.chat_id, q.message.message_id) if q.message else None
        if out.prompt:
            await context.bot.send_message(q.message.chat_id, out.prompt)
        if out.send_list:
            try:
                await _send_list(context.bot, q.message.chat_id, cfg, out.send_list)
            except tk.TicketError as exc:
                await context.bot.send_message(q.message.chat_id, f"Ошибка чтения CSV: {exc}")

    async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        awaiting = context.user_data.get("awaiting")
        if not awaiting:
            if await guard(update):
                await update.effective_message.reply_text("Не понял. /help — список команд.")
            return
        user = update.effective_user
        out = handlers.handle_text(cfg.tickets_csv, awaiting, update.effective_message.text or "",
                                   user.id if user else None, user.username if user else None,
                                   cfg.allowed_user_ids)
        log.info("edit user=%s ticket=%s field=%s -> %s", user.id if user else None, *awaiting, out.reply)
        if out.done:
            context.user_data.pop("awaiting", None)
        await update.effective_message.reply_text(out.reply)
        if out.ticket is not None:
            card = context.user_data.pop("card", None)
            text, markup = tk.format_ticket_message(out.ticket), _markup(handlers.ticket_keyboard(out.ticket))
            try:
                if card:
                    await context.bot.edit_message_text(text, chat_id=card[0], message_id=card[1], reply_markup=markup)
                else:
                    raise BadRequest("no card")
            except BadRequest:
                await update.effective_message.reply_text(text, reply_markup=markup)

    async def post_init(app: Application) -> None:
        try:
            await app.bot.set_my_commands([
                BotCommand("tickets", "Ожидающие тикеты"), BotCommand("summary", "Сводка и риск"),
                BotCommand("all", "Все тикеты"), BotCommand("menu", "Кнопки списков"),
                BotCommand("ticket", "Один тикет по id"), BotCommand("cancel", "Отменить ввод"),
                BotCommand("help", "Справка"),
            ])
        except TelegramError as exc:
            log.warning("Не удалось установить меню команд: %s", exc)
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
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("menu", start))
    app.add_handler(CommandHandler("tickets", list_cmd("pending")))
    app.add_handler(CommandHandler("all", list_cmd("all")))
    app.add_handler(CommandHandler("summary", list_cmd("summary")))
    app.add_handler(CommandHandler("ticket", cmd_ticket))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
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
