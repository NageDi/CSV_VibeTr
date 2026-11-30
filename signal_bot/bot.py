"""Запуск Telegram-бота: экраны тикетов, статусы и правка уровней в CSV. Без биржи.

    python -m signal_bot.bot

Интерфейс — одно «живое» сообщение, которое меняется на месте (главная → список → карточка),
плюс постоянная клавиатура внизу чата и меню команд. Логика экранов — в screens.py и handlers.py.
"""
from __future__ import annotations

import asyncio
import logging

from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup,
                      Update)
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from . import handlers
from . import inbox
from . import screens as sc
from . import tickets as tk
from .config import Config, ConfigError, load_config

log = logging.getLogger("signal_bot")
SCREEN_KEY = "screen_msg"   # (chat_id, message_id) живого сообщения
INBOX_POLL_SEC = 3.0

HELP = (
    "<b>Бот тикетов</b>\n\n"
    "Всё управление кнопками: 🏠 Меню → список → карточка тикета.\n"
    "На карточке: ✅ подтвердить, ❌ отклонить, ⏸ отложить, ✏️ изменить стоп или тейк, "
    "◀ ▶ соседние тикеты.\n\n"
    "/start — меню\n/tickets — ожидающие\n/all — все\n/summary — риск\n"
    "/ticket PENGU-LONG — один тикет\n/cancel — отменить правку\n\n"
    "<i>На биржу бот ничего не отправляет: статусы пишутся только в CSV.</i>"
)


def _markup(kb: sc.Keyboard | None) -> InlineKeyboardMarkup | None:
    if not kb:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in kb])


REPLY_MARKUP = ReplyKeyboardMarkup(sc.REPLY_KEYBOARD, resize_keyboard=True, is_persistent=True)


async def _send_screen(bot, chat_id: int, screen: sc.Screen, user_data: dict | None) -> None:
    msg = await bot.send_message(chat_id, screen.text, parse_mode=ParseMode.HTML,
                                 reply_markup=_markup(screen.keyboard))
    if user_data is not None:
        user_data[SCREEN_KEY] = (chat_id, msg.message_id)


async def _edit_or_send(bot, chat_id: int, message_id: int | None, screen: sc.Screen, user_data: dict) -> None:
    if message_id is not None:
        try:
            await bot.edit_message_text(screen.text, chat_id=chat_id, message_id=message_id,
                                        parse_mode=ParseMode.HTML, reply_markup=_markup(screen.keyboard))
            user_data[SCREEN_KEY] = (chat_id, message_id)
            return
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return
            log.info("Сообщение не изменить (%s), присылаю новое", exc)
    await _send_screen(bot, chat_id, screen, user_data)


def build_app(cfg: Config) -> Application:
    def allowed(update: Update) -> bool:
        u = update.effective_user
        return handlers.is_allowed(u.id if u else None, cfg.allowed_user_ids)

    async def deny(update: Update) -> None:
        await update.effective_message.reply_text("Нет доступа.")

    async def show(update: Update, context: ContextTypes.DEFAULT_TYPE, reply: handlers.Reply) -> None:
        if reply.screen is not None:
            await _send_screen(context.bot, update.effective_chat.id, reply.screen, context.user_data)

    async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not allowed(update):
            return await deny(update)
        context.user_data.pop(handlers.EDIT_KEY, None)
        payload = context.args[0] if context.args else None
        link = handlers.handle_start_payload(cfg.tickets_csv, payload, update.effective_user.id,
                                             cfg.allowed_user_ids)
        if link is not None:
            log.info("dashboard-link payload=%s -> %s", payload, link.answer)
            await update.effective_message.reply_text(link.answer, reply_markup=REPLY_MARKUP)
            return await show(update, context, link)
        await update.effective_message.reply_text("Клавиатура внизу: 🏠 Меню, 🟡 Ожидают, 📊 Риск.",
                                                  reply_markup=REPLY_MARKUP)
        await show(update, context, handlers.home(cfg.tickets_csv))

    async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not allowed(update):
            return await deny(update)
        await update.effective_message.reply_text(HELP, parse_mode=ParseMode.HTML, reply_markup=REPLY_MARKUP)

    def list_cmd(key: str):
        async def cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not allowed(update):
                return await deny(update)
            context.user_data.pop(handlers.EDIT_KEY, None)
            await show(update, context, handlers.open_list(cfg.tickets_csv, key))
        return cmd

    async def cmd_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not allowed(update):
            return await deny(update)
        await show(update, context, handlers.open_risk(cfg.tickets_csv))

    async def cmd_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not allowed(update):
            return await deny(update)
        if not context.args:
            await update.effective_message.reply_text("Укажите id, например /ticket PENGU-LONG")
            return
        await show(update, context, handlers.open_card(cfg.tickets_csv, context.args[0]))

    async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not allowed(update):
            return await deny(update)
        had = context.user_data.pop(handlers.EDIT_KEY, None)
        await update.effective_message.reply_text("Правка отменена." if had else "Нечего отменять.")

    async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        user = q.from_user
        reply = handlers.handle_callback(cfg.tickets_csv, q.data, user.id if user else None,
                                         user.username if user else None, cfg.allowed_user_ids,
                                         context.user_data)
        try:
            await q.answer(reply.answer[:190] or None)
        except TelegramError:
            pass
        if q.data and q.data.startswith(("A:", "S", "Z", "confirm:", "c:", "r:", "d:", "p:")):
            log.info("callback user=%s data=%s -> %s", user.id if user else None, q.data, reply.answer)
        if reply.screen is not None and q.message is not None:
            await _edit_or_send(context.bot, q.message.chat_id, q.message.message_id, reply.screen, context.user_data)

    async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        reply = handlers.handle_text(cfg.tickets_csv, update.effective_message.text or "",
                                     user.id if user else None, user.username if user else None,
                                     cfg.allowed_user_ids, context.user_data)
        if reply.screen is None:
            return
        chat_id = update.effective_chat.id
        if reply.new_message:
            await _send_screen(context.bot, chat_id, reply.screen, context.user_data)
            return
        # число при правке: убираем его из чата и показываем предпросмотр на месте живого сообщения
        try:
            await update.effective_message.delete()
        except TelegramError:
            pass
        live = context.user_data.get(SCREEN_KEY)
        await _edit_or_send(context.bot, chat_id, live[1] if live and live[0] == chat_id else None,
                            reply.screen, context.user_data)

    async def post_init(app: Application) -> None:
        try:
            name = app.bot.username
            log.info("Бот: @%s (ссылки дашборда: https://t.me/%s?start=dash_<status>_<SYMBOL>_<SIDE>)",
                     name, name)
        except (RuntimeError, TelegramError):
            log.info("Имя бота пока неизвестно")
        try:
            await app.bot.set_my_commands([
                BotCommand("start", "Меню"), BotCommand("tickets", "Ожидающие тикеты"),
                BotCommand("summary", "Риск по статусам"), BotCommand("all", "Все тикеты"),
                BotCommand("ticket", "Один тикет по id"), BotCommand("cancel", "Отменить правку"),
                BotCommand("help", "Справка"),
            ])
        except TelegramError as exc:
            log.warning("Не удалось установить меню команд: %s", exc)
        if cfg.notify_chat_id is not None:
            try:
                ts = tk.load_tickets(cfg.tickets_csv)
                await _send_screen(app.bot, cfg.notify_chat_id, sc.home(ts), None)
                log.info("Отправлено тикетов при старте: %d", len(tk.pending_tickets(cfg.tickets_csv)))
            except tk.TicketError as exc:
                log.error("Ошибка чтения CSV при старте: %s", exc)
            except TelegramError as exc:
                # Например, «Chat not found»: пользователь ещё не нажал /start у бота.
                log.warning("Не удалось разослать тикеты при старте в чат %s: %s. "
                            "Нажмите /start у бота и отправьте /tickets.", cfg.notify_chat_id, exc)

    async def inbox_loop(app: Application) -> None:
        """Раз в INBOX_POLL_SEC применяет действия из дашборда (dashboard_actions.jsonl)."""
        while True:
            try:
                applied = await asyncio.to_thread(inbox.process_inbox, cfg.tickets_csv)
                if cfg.notify_chat_id is not None:
                    for r in applied:
                        if r.changed or not r.ok:
                            try:
                                await app.bot.send_message(cfg.notify_chat_id, inbox.notice_text(r))
                            except TelegramError as exc:
                                log.warning("Уведомление о действии из дашборда не отправлено: %s", exc)
            except asyncio.CancelledError:
                raise
            except Exception:  # цикл не должен умирать из-за одной ошибки
                log.exception("Ошибка обработки действий из дашборда")
            await asyncio.sleep(INBOX_POLL_SEC)

    tasks: list[asyncio.Task] = []

    async def start_inbox(app: Application) -> None:
        await post_init(app)
        tasks.append(asyncio.get_running_loop().create_task(inbox_loop(app), name="dashboard-inbox"))
        log.info("Слежу за действиями дашборда: %s", inbox.default_paths(cfg.tickets_csv)[0])

    async def stop_inbox(app: Application) -> None:
        for t in tasks:
            t.cancel()

    app = (Application.builder().token(cfg.token)
           .post_init(start_inbox).post_stop(stop_inbox).build())
    app.add_handler(CommandHandler(["start", "menu"], cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("tickets", list_cmd("p")))
    app.add_handler(CommandHandler("all", list_cmd("a")))
    app.add_handler(CommandHandler("summary", cmd_summary))
    app.add_handler(CommandHandler("ticket", cmd_ticket))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    return app


async def _send_tickets(bot, chat_id: int, cfg: Config, only_pending: bool = True) -> int:
    """Совместимость: присылает главный экран вместо пачки карточек."""
    await _send_screen(bot, chat_id, sc.home(tk.load_tickets(cfg.tickets_csv)), None)
    return len(tk.pending_tickets(cfg.tickets_csv))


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
