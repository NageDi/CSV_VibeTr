"""Экраны бота: одно «живое» сообщение, которое меняется на месте.

Модуль чистый (без Telegram): по состоянию строит текст в HTML и клавиатуру. Покрыт тестами.
Бот ничего не отправляет на биржу: действия только меняют статус и уровни тикета в CSV.

Схема callback_data (≤ 64 байт):
    h                       главная
    L:<list>:<page>         список
    T:<list>:<id>           карточка (list — откуда пришли, для «Пред./След.» и «К списку»)
    A:<act>:<list>:<id>     действие на карточке: c подтвердить, r отклонить, d отложить, p в ожидание
    E:<stop|take>:<list>:<id>  начать правку уровня
    S:<list>:<id>           сохранить правку из предпросмотра
    X:<list>:<id>           отменить правку и вернуться к карточке
    Z:<list>:<id>           сбросить ручные правки
    R                       риск и сводка
    n                       ничего (счётчик страниц)
Старые кнопки «confirm:<id>» и «c:<id>» тоже понимаются.
"""
from __future__ import annotations

import html
from dataclasses import dataclass
from decimal import Decimal

from . import tickets as tk

PAGE_SIZE = 8
Button = tuple[str, str]
Keyboard = list[list[Button]]

# Списки: ключ -> (название, иконка, фильтр)
LISTS: dict[str, tuple[str, str, object]] = {
    "p": ("Ожидают", "🟡", lambda t: t.status == tk.PENDING),
    "c": ("Подтверждённые", "✅", lambda t: t.status == tk.CONFIRMED),
    "f": ("В позиции", "📈", lambda t: t.status == tk.FILLED),
    "d": ("Отложенные", "⏸", lambda t: t.status == tk.DEFERRED),
    "r": ("Отклонённые", "❌", lambda t: t.status == tk.REJECTED),
    "w": ("Требуют внимания", "⚠", lambda t: bool(tk.validate_levels(t))),
    "a": ("Все тикеты", "📋", lambda t: True),
}
ACTIONS = {"c": tk.CONFIRMED, "f": tk.FILLED, "r": tk.REJECTED, "d": tk.DEFERRED, "p": tk.PENDING}
ACTION_DONE = {"c": "✅ Подтверждён", "f": "📈 Отмечен: в позиции", "r": "❌ Отклонён", "d": "⏸ Отложен",
               "p": "↩ Возвращён в ожидание"}

# Постоянная клавиатура внизу чата
REPLY_HOME, REPLY_PENDING, REPLY_RISK = "🏠 Меню", "🟡 Ожидают", "📊 Риск"
REPLY_KEYBOARD = [[REPLY_HOME, REPLY_PENDING, REPLY_RISK]]


@dataclass(frozen=True)
class Screen:
    text: str                 # HTML
    keyboard: Keyboard


def e(s: object) -> str:
    return html.escape(str(s), quote=False)


def _risk(t: tk.Ticket) -> Decimal:
    v = tk.position_risk_usd(t)
    return v if v is not None else Decimal(0)


def _short(t: tk.Ticket) -> str:
    base = t.ticket_id.rsplit("-", 1)[0]
    return base


def _dir(t: tk.Ticket) -> str:
    side = t.side.lower()
    if side in {"long", "buy", "лонг"}:
        return "🟢⬆"
    if side in {"short", "sell", "шорт"}:
        return "🔴⬇"
    return "⚪"


def _fmt_num(d: Decimal | None, places: str = "0.01") -> str:
    if d is None:
        return "—"
    return format(d.quantize(Decimal(places)), "f")


def _rr_short(t: tk.Ticket) -> str:
    m = tk.risk_metrics(t)
    if not m or "rr" not in m:
        return "—"
    rr = m["rr"]
    return format(rr.quantize(Decimal(1)) if rr >= 10 else rr.quantize(Decimal("0.1")), "f")


def ordered(tickets: list[tk.Ticket], key: str) -> list[tk.Ticket]:
    """Тикеты списка, самые рискованные сверху (при равенстве — по id)."""
    pred = LISTS[key][2]
    return sorted((t for t in tickets if pred(t)), key=lambda t: (-_risk(t), t.ticket_id))


# ---------- главная ----------

def home(tickets: list[tk.Ticket]) -> Screen:
    s = tk.summarize(tickets)
    c = s["counts"]
    work = s["risk"][tk.PENDING] + s["risk"][tk.CONFIRMED] + s["risk"][tk.FILLED]
    warn = len(ordered(tickets, "w"))
    lines = [
        f"📋 <b>Тикеты</b> · всего {s['total']}",
        f"🟡 {c['pending']} ожидают · ✅ {c['confirmed']} · 📈 {c['filled']} · ⏸ {c['deferred']} · ❌ {c['rejected']}",
        "",
        f"Риск в работе: <b>{_fmt_num(work)} $</b>",
    ]
    if s["top"]:
        lines.append(f"Максимум: {e(s['top'][0])} — {_fmt_num(s['top'][1])} $")
    if warn:
        lines.append(f"⚠ Требуют внимания: {warn}")
    lines += ["", "<i>На биржу бот ничего не отправляет: статусы пишутся только в CSV.</i>"]
    # Число впереди, слова короткие: на узком экране Telegram обрезает конец подписи.
    kb: Keyboard = [
        [(f"🟡 {c['pending']} ждут", "L:p:0"), (f"✅ {c['confirmed']} подтв.", "L:c:0")],
        [(f"📈 {c['filled']} в поз.", "L:f:0"), (f"⏸ {c['deferred']} отлож.", "L:d:0")],
        [(f"❌ {c['rejected']} откл.", "L:r:0")],
    ]
    kb[-1].append(("📊 Риск", "R"))
    if warn:
        kb.append([(f"⚠ {warn} требуют внимания", "L:w:0")])
    kb.append([(f"📋 Все {s['total']}", "L:a:0"), ("🔄 Обновить", "h")])
    return Screen("\n".join(lines), kb)


# ---------- список ----------

def ticket_button_label(t: tk.Ticket, with_status: bool) -> str:
    st = f"{tk.STATUS_ICONS[t.status]} " if with_status else ""
    warn = " ⚠" if tk.validate_levels(t) else ""
    risk = _risk(t)
    risk_s = _fmt_num(risk, "1" if risk is not None and abs(risk) >= 100 else "0.01")
    return f"{st}{_dir(t)} {_short(t)} {_rr_short(t)}R · {risk_s}${warn}"


def list_screen(tickets: list[tk.Ticket], key: str, page: int = 0) -> Screen:
    name, icon, _ = LISTS[key]
    items = ordered(tickets, key)
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    chunk = items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    total_risk = sum((_risk(t) for t in items), Decimal(0))
    lines = [f"{icon} <b>{e(name)}</b> · {len(items)}"]
    if items:
        lines.append(f"Риск по списку: {_fmt_num(total_risk)} $ · сверху самые рискованные")
        lines.append("В кнопке: 7.6R = R:R, затем риск в $")
        lines.append("Нажмите на тикет, чтобы открыть карточку.")
    else:
        lines.append("Здесь пока пусто.")
    kb: Keyboard = [[(ticket_button_label(t, key in ("a", "w")), f"T:{key}:{t.ticket_id}")] for t in chunk]
    if pages > 1:
        kb.append([
            ("◀", f"L:{key}:{page - 1}") if page > 0 else (" ", "n"),
            (f"{page + 1}/{pages}", "n"),
            ("▶", f"L:{key}:{page + 1}") if page < pages - 1 else (" ", "n"),
        ])
    kb.append([("🏠 Меню", "h")])
    return Screen("\n".join(lines), kb)


# ---------- карточка ----------

def _neighbors(tickets: list[tk.Ticket], key: str, t: tk.Ticket) -> tuple[tk.Ticket | None, tk.Ticket | None, int, int]:
    """Соседи в списке. Если тикет ушёл из списка (например, подтверждён из «Ожидают»),
    он мысленно ставится на своё место по сортировке, чтобы «След.» вёл к следующему."""
    items = ordered(tickets, key)
    if all(x.ticket_id != t.ticket_id for x in items):
        items = sorted(items + [t], key=lambda x: (-_risk(x), x.ticket_id))
    i = next(n for n, x in enumerate(items) if x.ticket_id == t.ticket_id)
    prev = items[i - 1] if i > 0 else None
    nxt = items[i + 1] if i + 1 < len(items) else None
    return prev, nxt, i + 1, len(items)


def _leg_note(leg: tk.Leg) -> str:
    n = leg.note.lower()
    return "исполнена" if "execut" in n or "исполн" in n else f"исключена: {leg.note}"


def card_text(t: tk.Ticket, position: str = "", notice: str = "") -> str:
    st = t.status
    unit = f" {t.size_unit}" if t.size_unit else ""
    head = f"{_dir(t)} <b>{e(t.ticket_id)}</b> · {tk.STATUS_ICONS[st]} {tk.STATUS_LABELS[st]}"
    lines = [head, f"<code>{e(t.symbol)} · {e(t.side.upper())}</code>"]
    if t.status_at and st != tk.PENDING:
        lines.append(f"<i>{e(t.status_at)} · {e(t.status_by)}</i>")

    rows = []
    for n, leg in enumerate(t.legs, 1):
        rows.append(("Выставить", f"L{leg.limit_no or n}", leg.price, f"× {leg.size}{unit}" if leg.size else ""))
    for leg in t.excluded_legs:
        rows.append(("В позиции", f"L{leg.limit_no or '?'}", leg.price, f"× {leg.size}{unit}  {_leg_note(leg)}"))
    stop_tag = "✏️ было " + t.stop_agreed if t.stop_overridden else t.stop_method
    take_tag = "✏️ было " + t.take_agreed if t.take_overridden else ""
    rows.append(("Стоп", "", t.stop or "—", stop_tag))
    rows.append(("Тейк", "", t.take or "—", take_tag))
    w0 = max(len(r[0]) for r in rows)
    w1 = max(len(r[1]) for r in rows)
    w2 = max(len(r[2]) for r in rows)
    table = "\n".join(f"{a:<{w0}}  {b:<{w1}}  {c:<{w2}}  {d}".rstrip() for a, b, c, d in rows)
    lines += ["", f"<pre>{e(table)}</pre>"]

    m = tk.risk_metrics(t)
    if m:
        scope = "Позиция" if t.excluded_legs else "Средняя"
        lines.append(f"{scope} {e(_fmt_avg(m['avg_entry']))} · до стопа {m['stop_pct']}% · до тейка {m['take_pct']}%")
        parts = []
        if "rr" in m:
            parts.append(f"R:R <b>{m['rr']}</b>")
        if "risk_usd" in m:
            parts.append(f"убыток при стопе <b>{m['risk_usd']} $</b>")
        if t.margin:
            parts.append(f"маржа {e(t.margin)} $")
        lines.append(" · ".join(parts))
    lines.append(f"Объём к выставлению: {e(t.size or '—')}{e(unit)}")
    for w in tk.validate_levels(t):
        lines.append(f"⚠ {e(w)}")
    if notice:
        lines += ["", f"<b>{e(notice)}</b>"]
    foot = f"{position} · " if position else ""
    lines += ["", f"<i>{foot}на биржу ничего не отправляется</i>"]
    return "\n".join(lines)


def _fmt_avg(d: Decimal) -> str:
    if abs(d) >= 1000:
        return format(d.quantize(Decimal(1)), "f")
    return format(d.quantize(Decimal("0.000001")).normalize(), "f")


def card(tickets: list[tk.Ticket], key: str, ticket_id: str, notice: str = "") -> Screen:
    t = next((x for x in tickets if x.ticket_id == ticket_id), None)
    if t is None:
        return Screen(f"Тикет {e(ticket_id)} не найден в CSV.", [[("📋 К списку", f"L:{key}:0"), ("🏠 Меню", "h")]])
    prev, nxt, pos, total = _neighbors(tickets, key, t)
    name = LISTS[key][0]
    text = card_text(t, f"{pos} из {total} в «{name}»", notice)
    tid = t.ticket_id
    kb: Keyboard = []
    if t.status in (tk.PENDING, tk.DEFERRED):
        kb.append([("✅ Подтвердить", f"A:c:{key}:{tid}"), ("❌ Отклонить", f"A:r:{key}:{tid}")])
        kb.append([("⏸ Отложить", f"A:d:{key}:{tid}")] if t.status == tk.PENDING
                  else [("↩ В ожидание", f"A:p:{key}:{tid}")])
    elif t.status == tk.CONFIRMED:
        kb.append([("📈 В позиции", f"A:f:{key}:{tid}"), ("↩ В ожидание", f"A:p:{key}:{tid}")])
    else:
        kb.append([("↩ В ожидание", f"A:p:{key}:{tid}")])
    kb.append([("✏️ Стоп", f"E:stop:{key}:{tid}"), ("✏️ Тейк", f"E:take:{key}:{tid}")])
    if t.stop_overridden or t.take_overridden:
        kb.append([("↺ Вернуть согласованные уровни", f"Z:{key}:{tid}")])
    kb.append([
        ("◀", f"T:{key}:{prev.ticket_id}") if prev else (" ", "n"),
        ("📋 Список", f"L:{key}:{_page_of(tickets, key, tid)}"),
        ("▶", f"T:{key}:{nxt.ticket_id}") if nxt else (" ", "n"),
    ])
    kb.append([("🏠 Меню", "h")])
    return Screen(text, kb)


def _page_of(tickets: list[tk.Ticket], key: str, ticket_id: str) -> int:
    items = ordered(tickets, key)
    i = next((n for n, x in enumerate(items) if x.ticket_id == ticket_id), 0)
    return i // PAGE_SIZE


# ---------- правка уровня ----------

def edit_prompt(t: tk.Ticket, fld: str, key: str, error: str = "") -> Screen:
    name = "стоп" if fld == "stop" else "тейк"
    cur = t.stop if fld == "stop" else t.take
    agreed = t.stop_agreed if fld == "stop" else t.take_agreed
    long_ = t.side.lower() in {"long", "buy", "лонг"}
    where = "ниже всех лимиток" if long_ == (fld == "stop") else "выше всех лимиток"
    lines = [f"✏️ <b>Новый {name}</b> для {e(t.ticket_id)}",
             f"Сейчас: <code>{e(cur)}</code> · согласовано: <code>{e(agreed)}</code>",
             "", f"Пришлите число в чат. Для {e(t.side.lower())} {name} должен быть {where}.",
             "Отправьте «-», чтобы вернуть согласованный."]
    if error:
        lines += ["", f"⚠ {e(error)}"]
    return Screen("\n".join(lines), [[("✖ Отмена", f"X:{key}:{t.ticket_id}")]])


def edit_preview(before: tk.Ticket, after: tk.Ticket, fld: str, key: str) -> Screen:
    name = "Стоп" if fld == "stop" else "Тейк"
    b, a = tk.risk_metrics(before) or {}, tk.risk_metrics(after) or {}
    old = before.stop if fld == "stop" else before.take
    new = after.stop if fld == "stop" else after.take

    def pair(k, suffix=""):
        return f"{b.get(k, '—')}{suffix} → <b>{a.get(k, '—')}{suffix}</b>"

    lines = [f"✏️ <b>Предпросмотр · {e(before.ticket_id)}</b>", "",
             f"{name}: <code>{e(old)}</code> → <b><code>{e(new)}</code></b>",
             f"До стопа: {pair('stop_pct', '%')}",
             f"R:R: {pair('rr')}",
             f"Убыток при стопе: {pair('risk_usd', ' $')}"]
    if before.status == tk.CONFIRMED:
        lines += ["", "Подтверждение будет снято: оно относилось к старым уровням."]
    lines += ["", "<i>Запишется только в CSV, исходный расчёт стопов не меняется.</i>"]
    return Screen("\n".join(lines), [[("💾 Сохранить", f"S:{key}:{before.ticket_id}"), ("✖ Отмена", f"X:{key}:{before.ticket_id}")]])


# ---------- риск ----------

def risk_screen(tickets: list[tk.Ticket]) -> Screen:
    s = tk.summarize(tickets)
    c, r = s["counts"], s["risk"]
    lines = ["📊 <b>Риск по статусам</b>", ""]
    for st in tk.STATUSES:
        lines.append(f"{tk.STATUS_ICONS[st]} {tk.STATUS_LABELS[st].capitalize()}: {c[st]} · {_fmt_num(r[st])} $")
    work = r[tk.PENDING] + r[tk.CONFIRMED]
    lines += ["", f"Если все ожидающие и подтверждённые уйдут в стоп: <b>{_fmt_num(work)} $</b>", "", "Самые рискованные:"]
    top = ordered([t for t in tickets if t.status in (tk.PENDING, tk.CONFIRMED)], "a")[:5]
    for t in top:
        lines.append(f"{tk.STATUS_ICONS[t.status]} {_dir(t)} {e(t.ticket_id)} — {_fmt_num(_risk(t))} $ · R:R {_rr_short(t)}")
    kb: Keyboard = [[(f"{_dir(t)} {_short(t)} {_fmt_num(_risk(t))} $", f"T:a:{t.ticket_id}")] for t in top[:3]]
    kb.append([("🏠 Меню", "h")])
    return Screen("\n".join(lines), kb)


# ---------- разбор нажатий ----------

@dataclass(frozen=True)
class Route:
    kind: str                     # home|list|card|action|edit|save|cancel|reset|risk|noop|unknown
    key: str = "p"
    page: int = 0
    ticket_id: str = ""
    action: str = ""
    field: str = ""


def parse(data: str | None) -> Route:
    if not data:
        return Route("unknown")
    if data == "h":
        return Route("home")
    if data == "R":
        return Route("risk")
    if data == "n":
        return Route("noop")
    if data.startswith("confirm:") and len(data) > 8:          # кнопки старой версии
        return Route("action", "p", ticket_id=data[8:], action="c")
    parts = data.split(":")
    head = parts[0]
    try:
        if head == "L" and len(parts) == 3 and parts[1] in LISTS:
            return Route("list", parts[1], page=int(parts[2]))
        if head == "T" and len(parts) >= 3 and parts[1] in LISTS:
            return Route("card", parts[1], ticket_id=":".join(parts[2:]))
        if head == "A" and len(parts) >= 4 and parts[1] in ACTIONS and parts[2] in LISTS:
            return Route("action", parts[2], ticket_id=":".join(parts[3:]), action=parts[1])
        if head == "E" and len(parts) >= 4 and parts[1] in ("stop", "take") and parts[2] in LISTS:
            return Route("edit", parts[2], ticket_id=":".join(parts[3:]), field=parts[1])
        if head in ("S", "X", "Z") and len(parts) >= 3 and parts[1] in LISTS:
            kind = {"S": "save", "X": "cancel", "Z": "reset"}[head]
            return Route(kind, parts[1], ticket_id=":".join(parts[2:]))
        if head in ACTIONS and len(parts) == 2 and parts[1]:     # c:<id> из предыдущей версии
            return Route("action", "p", ticket_id=parts[1], action=head)
    except ValueError:
        pass
    return Route("unknown")


# Сколько символов помещается в кнопку без обрезки на узком окне Telegram
# (десктоп ~ 300px, телефон ~ 360px), в зависимости от числа кнопок в ряду. Эмодзи считается за 2.
MAX_LABEL = {1: 34, 2: 15, 3: 10, 4: 7}


def label_width(text: str) -> int:
    return sum(2 if ord(ch) > 0x2000 and ch not in "·—→" else (0 if ord(ch) in (0xFE0F, 0x200D) else 1) for ch in text)


def labels_fit(screen: Screen) -> list[str]:
    """Подписи, которые на узком экране будут обрезаны (пустой список — всё помещается)."""
    bad = []
    for row in screen.keyboard:
        limit = MAX_LABEL.get(len(row), 6)
        bad += [t for t, _ in row if label_width(t) > limit]
    return bad


def check_callback_sizes(screen: Screen) -> bool:
    return all(len(d.encode("utf-8")) <= 64 for row in screen.keyboard for _, d in row)
