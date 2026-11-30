"""Чтение тикетов из CSV и запись подтверждения.

Модуль не зависит от Telegram и покрыт тестами. Никаких обращений к бирже.

Поддерживаются два формата:
1. «Строка на тикет»: ticket_id + limit1_price/limit2_price (или entry/entry2) в одной строке.
2. «Строка на лимитку» (реальный tickets_tt_*.csv): symbol, side, limit (1/2), price, qty, ...
   Колонки ticket_id нет, тикет = пара symbol+side, id вида «RENDER-LONG».
   Стоп берётся из stop_agreed (файл *_stops_agreed.csv), а не из stop_3pct.
Лимитки с пометкой exclude в note не показываются как активные и не подтверждаются.
"""
from __future__ import annotations

import csv
import io
import logging
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

# Канонические поля -> допустимые названия колонок (без учёта регистра), по приоритету.
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "ticket_id": ("ticket_id", "id", "ticket"),
    "symbol": ("symbol", "ticker", "pair", "coin"),
    "side": ("side", "direction", "dir"),
    "limit_no": ("limit", "limit_no", "leg"),
    "entry": ("entry", "price", "entry_price", "limit_1", "limit1", "limit1_price", "entry1"),
    "entry2": ("entry2", "limit_2", "limit2", "limit2_price", "entry_2"),
    # stop_3pct намеренно НЕ входит: это кандидат, а не согласованный стоп.
    "stop": ("stop_agreed", "stop", "recommended_stop", "stop_loss", "sl", "stop_price"),
    "take": ("take", "take_profit", "tp", "take_100d_extreme"),
    "size": ("size", "qty", "quantity", "size_usdt", "position_size"),
    "size1": ("limit1_size_usdt", "limit1_size"),
    "size2": ("limit2_size_usdt", "limit2_size"),
    "avg_entry": ("avg_entry",),
    "risk_usd": ("risk_usd_position",),
    "rr": ("rr_to_take",),
    "note": ("note", "comment"),
    "stop_method": ("stop_method",),
    "margin": ("margin_20x", "margin"),
}
REQUIRED_FIELDS = ("symbol", "entry", "take")

# Статус тикета. confirmed/confirmed_at/confirmed_by оставлены для совместимости (их читает дашборд).
PENDING, CONFIRMED, REJECTED, DEFERRED = "pending", "confirmed", "rejected", "deferred"
FILLED = "filled"   # «В позиции»: лимитки исполнились. Отмечает пользователь, бот биржу не опрашивает.
STATUSES = (PENDING, CONFIRMED, FILLED, REJECTED, DEFERRED)
STATUS_LABELS = {PENDING: "ожидает", CONFIRMED: "подтверждён", FILLED: "в позиции",
                 REJECTED: "отклонён", DEFERRED: "отложен"}
STATUS_ICONS = {PENDING: "🟡", CONFIRMED: "✅", FILLED: "📈", REJECTED: "❌", DEFERRED: "⏸"}

# Журнал действий рядом с CSV: одна строка на каждое изменение статуса или уровня.
ACTION_LOG_NAME = "tickets_actions_log.csv"
ACTION_LOG_COLUMNS = ("ts", "ticket_id", "field", "old", "new", "by", "source")
SOURCES = ("telegram", "dashboard", "dashboard-link")
_log = logging.getLogger("signal_bot.tickets")
STATUS_COLUMNS = ("confirmed", "confirmed_at", "confirmed_by", "status", "status_at", "status_by")
OVERRIDE_COLUMNS = ("stop_override", "take_override", "override_at", "override_by")
CONFIRMED_VALUES = {"1", "true", "yes", "y", "да"}
EXCLUDE_MARKERS = ("exclude", "исключ")

CALLBACK_PREFIX = "confirm:"
MAX_CALLBACK_BYTES = 64  # лимит Telegram на callback_data

PARSE_ERROR = "Не удалось разобрать числа вход/стоп/тейк"
STOP_MISSING = "Нет стопа"
STOP_CONFLICT = "В строках тикета разные стопы"
TAKE_CONFLICT = "В строках тикета разные тейки"
BLOCKING = (PARSE_ERROR, STOP_MISSING, STOP_CONFLICT, TAKE_CONFLICT)

_write_lock = threading.Lock()

# Межпроцессная блокировка: CSV пишут бот и дашборд. Протокол для любого писателя:
#   1) создать <csv>.lock атомарно (O_CREAT|O_EXCL), записать в него pid и время;
#   2) перечитать CSV, изменить, записать во временный файл рядом и os.replace;
#   3) удалить <csv>.lock.
# Замок старше LOCK_STALE_SEC считается брошенным и снимается.
LOCK_TIMEOUT_SEC = 10.0
LOCK_STALE_SEC = 30.0


def lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


@contextmanager
def csv_lock(path: Path, timeout: float = LOCK_TIMEOUT_SEC, stale: float = LOCK_STALE_SEC):
    lp = lock_path(path)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(lp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"signal_bot pid={os.getpid()} at={time.time():.0f}\n")
            break
        except FileExistsError:
            try:
                if time.time() - lp.stat().st_mtime > stale:
                    lp.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() >= deadline:
                raise TicketError("CSV сейчас записывает другая программа (дашборд?). Повторите через пару секунд.")
            time.sleep(0.1)
    try:
        yield
    finally:
        try:
            lp.unlink()
        except FileNotFoundError:
            pass


@contextmanager
def _locked(path: Path):
    with _write_lock, csv_lock(path):
        yield


def _replace_with_retry(src: str, dst: Path, attempts: int = 10) -> None:
    """На Windows os.replace падает, пока файл открыт на чтение другим процессом: пробуем ещё."""
    for n in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if n == attempts - 1:
                raise
            time.sleep(0.2)


class TicketError(Exception):
    """Ошибка формата CSV или данных тикета."""


@dataclass(frozen=True)
class Leg:
    price: str
    size: str = ""
    limit_no: str = ""
    note: str = ""
    excluded: bool = False


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    symbol: str
    side: str
    legs: tuple[Leg, ...]
    stop: str
    take: str
    size_unit: str = ""
    avg_entry: str = ""
    risk_usd: str = ""
    rr: str = ""
    excluded_legs: tuple[Leg, ...] = ()
    confirmed: bool = False
    confirmed_at: str = ""
    confirmed_by: str = ""
    conflicts: tuple[str, ...] = ()
    row_indices: tuple[int, ...] = field(default=(), compare=False, repr=False)
    all_row_indices: tuple[int, ...] = field(default=(), compare=False, repr=False)
    status: str = PENDING
    status_at: str = ""
    status_by: str = ""
    stop_agreed: str = ""      # стоп из CSV (до ручной правки)
    take_agreed: str = ""
    stop_method: str = ""
    margin: str = ""

    @property
    def stop_overridden(self) -> bool:
        return bool(self.stop_agreed) and self.stop != self.stop_agreed

    @property
    def take_overridden(self) -> bool:
        return bool(self.take_agreed) and self.take != self.take_agreed

    @property
    def position_legs(self) -> tuple[Leg, ...]:
        """Все лимитки позиции: к выставлению и уже исполненные/исключённые.

        Исключённая лимитка (например, «already executed») не выставляется, но её объём уже
        в позиции и закрывается тем же стопом, поэтому риск и R:R считаются по всем.
        """
        return self.legs + self.excluded_legs

    # Совместимость/удобство
    @property
    def entry(self) -> str:
        return self.legs[0].price if self.legs else ""

    @property
    def entry2(self) -> str:
        return self.legs[1].price if len(self.legs) > 1 else ""

    @property
    def size(self) -> str:
        sizes = [_dec(l.size) for l in self.legs if l.size]
        unit = f" {self.size_unit}" if self.size_unit else ""
        if sizes and all(s is not None for s in sizes):
            return f"{_fmt(sum(sizes, Decimal(0)))}{unit}"
        return " + ".join(l.size for l in self.legs if l.size)


@dataclass(frozen=True)
class ConfirmResult:
    ok: bool
    already: bool
    message: str
    ticket: Ticket | None = None


# ---------- разбор ----------

def _dec(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(value.strip().replace(",", ".").replace(" ", ""))
    except (InvalidOperation, AttributeError):
        return None


def _fmt(d: Decimal) -> str:
    s = format(d.normalize(), "f")
    return s


def _resolve_columns(header: list[str]) -> dict[str, str]:
    lower = {h.strip().lower(): h for h in header}
    mapping: dict[str, str] = {}
    for canon, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in lower:
                mapping[canon] = lower[alias]
                break
    missing = [f for f in REQUIRED_FIELDS if f not in mapping]
    if "ticket_id" not in mapping and "side" not in mapping:
        missing.append("ticket_id (или side: тикет = symbol+side)")
    if "stop" not in mapping:
        hint = " (есть только stop_3pct: нужен файл с согласованными стопами, колонка stop_agreed)" \
            if "stop_3pct" in lower else ""
        missing.append("stop" + hint)
    if "size" not in mapping and "size1" not in mapping:
        missing.append("size/qty (или limit1_size_usdt)")
    if missing:
        raise TicketError("В CSV нет обязательных колонок: " + "; ".join(missing)
                          + ". Найдены: " + ", ".join(header))
    return mapping


def _detect_delimiter(text: str) -> str:
    first = text.splitlines()[0] if text else ""
    return ";" if first.count(";") > first.count(",") else ","


def _read(path: Path) -> tuple[list[str], list[dict[str, str]], str]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError as exc:
        raise TicketError(f"Файл тикетов не найден: {path}") from exc
    if not text.strip():
        raise TicketError(f"Файл тикетов пуст: {path}")
    delimiter = _detect_delimiter(text)
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    header = [h for h in (reader.fieldnames or [])]
    rows = [dict(r) for r in reader]
    return header, rows, delimiter


def _is_confirmed(value: str | None) -> bool:
    return (value or "").strip().lower() in CONFIRMED_VALUES


def _is_excluded(note: str) -> bool:
    n = note.lower()
    return any(m in n for m in EXCLUDE_MARKERS)


def ticket_id_for(symbol: str, side: str) -> str:
    """Id тикета из пары symbol+side: ('NEARUSDT', 'short') -> 'NEAR-SHORT'."""
    sym, side = symbol.strip().upper(), side.strip().upper()
    if not sym or not side:
        return ""
    if sym.endswith("USDT") and len(sym) > 4:
        sym = sym[:-4]
    return f"{sym}-{side}"


def _ticket_key(row: dict[str, str], mapping: dict[str, str]) -> str:
    get = lambda c: (row.get(mapping[c]) or "").strip() if c in mapping else ""
    tid = get("ticket_id")
    if tid:
        return tid
    key = ticket_id_for(get("symbol"), get("side"))
    if not key:
        raise TicketError(f"Строка без ticket_id и без пары symbol+side: {row}")
    return key


def _row_legs(row: dict[str, str], mapping: dict[str, str]) -> list[Leg]:
    get = lambda c: (row.get(mapping[c]) or "").strip() if c in mapping else ""
    note = get("note")
    excluded = _is_excluded(note)
    legs = [Leg(get("entry"), get("size") or get("size1"), get("limit_no") or ("1" if get("entry2") else ""), note, excluded)]
    if get("entry2"):
        legs.append(Leg(get("entry2"), get("size2"), "2", note, excluded))
    return legs


def _group(rows: list[dict[str, str]], mapping: dict[str, str]) -> list[Ticket]:
    order: list[str] = []
    groups: dict[str, list[int]] = {}
    for i, r in enumerate(rows):
        if not any((v or "").strip() for v in r.values() if isinstance(v, str)):
            continue
        key = _ticket_key(r, mapping)
        if key not in groups:
            order.append(key)
            groups[key] = []
        groups[key].append(i)

    size_col = mapping.get("size") or mapping.get("size1") or ""
    unit = "USDT" if "usdt" in size_col.lower() else ""
    tickets: list[Ticket] = []
    for key in order:
        idxs = groups[key]
        if len(idxs) > 1 and "limit_no" not in mapping:
            raise TicketError(f"Повторяющиеся ticket_id: {key} (нет колонки limit, чтобы различить лимитки)")
        get = lambda r, c: (r.get(mapping[c]) or "").strip() if c in mapping else ""
        legs: list[Leg] = []
        for i in idxs:
            legs.extend(_row_legs(rows[i], mapping))
        seen_limits = [l.limit_no for l in legs if l.limit_no]
        dup = sorted({n for n in seen_limits if seen_limits.count(n) > 1})
        if dup:
            raise TicketError(f"Тикет {key}: лимитка {', '.join(dup)} повторяется")
        active_idx = [i for i in idxs if not _is_excluded(get(rows[i], "note"))]
        active_rows = [rows[i] for i in active_idx] or [rows[i] for i in idxs]

        def uniq(c: str) -> tuple[str, bool]:
            vals = [get(r, c) for r in active_rows if get(r, c)]
            nums = {(_dec(v) if _dec(v) is not None else v) for v in vals}
            return (vals[0] if vals else ""), len(nums) > 1

        stop_agreed, stop_conf = uniq("stop")
        take_agreed, take_conf = uniq("take")
        all_rows = [rows[i] for i in idxs]
        stop_ov = next(((r.get("stop_override") or "").strip() for r in all_rows if (r.get("stop_override") or "").strip()), "")
        take_ov = next(((r.get("take_override") or "").strip() for r in all_rows if (r.get("take_override") or "").strip()), "")
        stop = stop_ov or stop_agreed
        take = take_ov or take_agreed
        if stop_ov:
            stop_conf = False  # ручной стоп один на весь тикет
        if take_ov:
            take_conf = False
        conflicts = tuple(m for m, bad in ((STOP_CONFLICT, stop_conf), (TAKE_CONFLICT, take_conf)) if bad)
        first = rows[idxs[0]]
        status_rows = [rows[i] for i in active_idx]
        status, status_at, status_by = _group_status(status_rows)
        confirmed = status == CONFIRMED
        margins = [_dec(get(rows[i], "margin")) for i in active_idx if get(rows[i], "margin")]
        margin = _fmt(sum(margins, Decimal(0))) if margins and all(m is not None for m in margins) else ""
        tickets.append(Ticket(
            ticket_id=key,
            symbol=get(first, "symbol"),
            side=get(first, "side"),
            legs=tuple(l for l in legs if not l.excluded),
            excluded_legs=tuple(l for l in legs if l.excluded),
            stop=stop,
            take=take,
            size_unit=unit,
            avg_entry=get(first, "avg_entry") if len(idxs) == 1 else "",
            risk_usd=uniq("risk_usd")[0],
            rr=uniq("rr")[0],
            confirmed=confirmed,
            confirmed_at=status_at if confirmed else "",
            confirmed_by=status_by if confirmed else "",
            conflicts=conflicts,
            row_indices=tuple(active_idx),
            all_row_indices=tuple(idxs),
            status=status,
            status_at=status_at,
            status_by=status_by,
            stop_agreed=stop_agreed,
            take_agreed=take_agreed,
            stop_method=get(first, "stop_method"),
            margin=margin,
        ))
    return tickets


def _row_status(r: dict[str, str]) -> tuple[str, str, str]:
    st = (r.get("status") or "").strip().lower()
    if st in STATUSES:
        return st, (r.get("status_at") or "").strip(), (r.get("status_by") or "").strip()
    if _is_confirmed(r.get("confirmed")):  # файл, подтверждённый старой версией бота
        return CONFIRMED, (r.get("confirmed_at") or "").strip(), (r.get("confirmed_by") or "").strip()
    return PENDING, "", ""


def _group_status(rows: list[dict[str, str]]) -> tuple[str, str, str]:
    if not rows:
        return PENDING, "", ""
    states = [_row_status(r) for r in rows]
    if len({s[0] for s in states}) > 1:
        return PENDING, "", ""  # строки разошлись (правка руками) — считаем ожидающим
    return states[0]


def load_tickets(path: str | os.PathLike, include_fully_excluded: bool = False) -> list[Ticket]:
    header, rows, _ = _read(Path(path))
    mapping = _resolve_columns(header)
    tickets = _group(rows, mapping)
    return [t for t in tickets if t.legs or include_fully_excluded]


def pending_tickets(path: str | os.PathLike) -> list[Ticket]:
    return [t for t in load_tickets(path) if t.status == PENDING]


def find_ticket(path: str | os.PathLike, ticket_id: str) -> Ticket | None:
    return next((t for t in load_tickets(path) if t.ticket_id == ticket_id), None)


# ---------- расчёты ----------

def effective_entry(ticket: Ticket) -> Decimal | None:
    """avg_entry, иначе средневзвешенная по размеру цена активных лимиток, иначе простое среднее."""
    avg = _dec(ticket.avg_entry) if ticket.avg_entry else None
    if avg:
        return avg
    legs = ticket.position_legs
    prices = [_dec(l.price) for l in legs]
    if not prices or any(p is None for p in prices):
        return None
    sizes = [_dec(l.size) for l in legs]
    if all(s is not None and s > 0 for s in sizes):
        if ticket.size_unit == "USDT":
            # размер в USDT: средняя = сумма USDT / сумма монет
            coins = sum((s / p for s, p in zip(sizes, prices)), Decimal(0))
            return sum(sizes, Decimal(0)) / coins
        return sum((s * p for s, p in zip(sizes, prices)), Decimal(0)) / sum(sizes, Decimal(0))
    return sum(prices, Decimal(0)) / len(prices)


def risk_metrics(ticket: Ticket) -> dict[str, Decimal] | None:
    """Расстояние до стопа/тейка в % от средней цены входа и R:R."""
    entry, stop, take = effective_entry(ticket), _dec(ticket.stop), _dec(ticket.take)
    if not entry or stop is None or take is None:
        return None
    risk, reward = abs(entry - stop), abs(take - entry)
    out = {
        "avg_entry": entry,
        "stop_pct": (risk / entry * 100).quantize(Decimal("0.01")),
        "take_pct": (reward / entry * 100).quantize(Decimal("0.01")),
    }
    if risk:
        out["rr"] = (reward / risk).quantize(Decimal("0.01"))
    usd = position_risk_usd(ticket)
    if usd is not None:
        out["risk_usd"] = usd
    return out


def position_risk_usd(ticket: Ticket) -> Decimal | None:
    """Убыток в USDT, если сработает стоп: сумма по всем лимиткам позиции qty × |цена − стоп|."""
    stop = _dec(ticket.stop)
    if stop is None:
        return None
    total = Decimal(0)
    for leg in ticket.position_legs:
        p, q = _dec(leg.price), _dec(leg.size)
        if p is None or q is None or p == 0:
            return None
        coins = q / p if ticket.size_unit == "USDT" else q
        total += coins * abs(p - stop)
    return total.quantize(Decimal("0.01"))


def validate_levels(ticket: Ticket) -> list[str]:
    """Проблемы тикета. Пункты из BLOCKING запрещают подтверждение, остальные только предупреждают."""
    problems = list(ticket.conflicts)
    if not ticket.stop:
        return problems + [STOP_MISSING]
    entries = [_dec(l.price) for l in ticket.legs]
    stop, take = _dec(ticket.stop), _dec(ticket.take)
    if not entries or any(e is None for e in entries) or stop is None or take is None:
        return problems + [PARSE_ERROR]
    lo, hi = min(entries), max(entries)
    side = ticket.side.strip().lower()
    if side in {"long", "buy", "лонг"}:
        if stop >= lo:
            problems.append("Для лонга стоп не ниже входа")
        if take <= hi:
            problems.append("Для лонга тейк не выше входа")
    elif side in {"short", "sell", "шорт"}:
        if stop <= hi:
            problems.append("Для шорта стоп не выше входа")
        if take >= lo:
            problems.append("Для шорта тейк не ниже входа")
    return problems


def _short_price(d: Decimal) -> str:
    return _fmt(d.quantize(Decimal(1)) if abs(d) >= 1000 else d.quantize(Decimal("0.000001")).normalize())


def format_ticket_message(ticket: Ticket) -> str:
    side = ticket.side.upper() if ticket.side else "—"
    unit = f" {ticket.size_unit}" if ticket.size_unit else ""
    st = ticket.status
    lines = [f"{STATUS_ICONS[st]} {ticket.ticket_id} · {ticket.symbol} {side} · {STATUS_LABELS[st]}"]
    if ticket.status_at and st != PENDING:
        lines.append(f"   {ticket.status_at} ({ticket.status_by})")
    lines.append("")
    lines.append("К выставлению:")
    for n, leg in enumerate(ticket.legs, 1):
        size = f" × {leg.size}{unit}" if leg.size else ""
        lines.append(f"  • L{leg.limit_no or n}  {leg.price}{size}")
    if ticket.excluded_legs:
        lines.append("Не выставлять (уже в позиции / исключено):")
        for leg in ticket.excluded_legs:
            size = f" × {leg.size}{unit}" if leg.size else ""
            lines.append(f"  • L{leg.limit_no or '?'}  {leg.price}{size} — {leg.note}")
    method = f" ({ticket.stop_method})" if ticket.stop_method and not ticket.stop_overridden else ""
    stop_line = f"Стоп: {ticket.stop or '—'}{method}"
    if ticket.stop_overridden:
        stop_line += f"  ✏️ вручную, согласовано {ticket.stop_agreed}"
    take_line = f"Тейк: {ticket.take or '—'}"
    if ticket.take_overridden:
        take_line += f"  ✏️ вручную, было {ticket.take_agreed}"
    lines += ["", stop_line, take_line, f"Объём к выставлению: {ticket.size or '—'}{unit}"]
    if ticket.margin:
        lines.append(f"Маржа (20x): {ticket.margin} $")
    m = risk_metrics(ticket)
    if m:
        rr = f", R:R {m['rr']}" if "rr" in m else ""
        scope = "Позиция целиком" if ticket.excluded_legs else "Средняя"
        lines.append(f"{scope}: {_short_price(m['avg_entry'])}, до стопа {m['stop_pct']}%, до тейка {m['take_pct']}%{rr}")
        if "risk_usd" in m:
            ref = f" (по расчёту стопов {ticket.risk_usd} $)" if ticket.risk_usd and not ticket.stop_overridden else ""
            lines.append(f"Убыток при стопе: {m['risk_usd']} ${ref}")
    elif ticket.risk_usd:
        lines.append(f"Риск по расчёту стопов: {ticket.risk_usd} $")
    for w in validate_levels(ticket):
        lines.append(f"⚠ {w}")
    lines.append("")
    lines.append("На биржу бот ничего не отправляет: статус только записывается в CSV.")
    return "\n".join(lines)


def summarize(tickets: list[Ticket]) -> dict:
    """Сводка для /summary: число тикетов по статусам и риск в USDT."""
    by = {s: [] for s in STATUSES}
    for t in tickets:
        by[t.status].append(t)

    def risk_sum(ts):
        vals = [position_risk_usd(t) for t in ts]
        return sum((v for v in vals if v is not None), Decimal(0)).quantize(Decimal("0.01"))

    risky = [(position_risk_usd(t), t) for t in tickets if t.status in (PENDING, CONFIRMED, FILLED)]
    risky = [x for x in risky if x[0] is not None]
    top = max(risky, key=lambda x: x[0]) if risky else None
    return {
        "total": len(tickets),
        "counts": {s: len(v) for s, v in by.items()},
        "risk": {s: risk_sum(v) for s, v in by.items()},
        "warnings": sum(1 for t in tickets if validate_levels(t)),
        "top": (top[1].ticket_id, top[0]) if top else None,
    }


def format_summary(tickets: list[Ticket]) -> str:
    s = summarize(tickets)
    c, r = s["counts"], s["risk"]
    lines = [f"Сводка: {s['total']} тикетов", ""]
    for st in STATUSES:
        lines.append(f"{STATUS_ICONS[st]} {STATUS_LABELS[st].capitalize()}: {c[st]}  · риск {r[st]} $")
    lines.append("")
    lines.append(f"Риск, если все в позиции, подтверждённые и ожидающие уйдут в стоп: "
                 f"{r[FILLED] + r[CONFIRMED] + r[PENDING]} $")
    if s["top"]:
        lines.append(f"Самый большой риск: {s['top'][0]} — {s['top'][1]} $")
    if s["warnings"]:
        lines.append(f"⚠ Тикетов с предупреждениями: {s['warnings']}")
    return "\n".join(lines)


ACTIONS = {"c": CONFIRMED, "r": REJECTED, "d": DEFERRED, "p": PENDING}
UI_ACTIONS = {"s": "edit_stop", "t": "edit_take", "u": "refresh", "x": "clear_overrides"}


def make_callback_data(ticket_id: str, action: str = "c") -> str:
    data = f"{action}:{ticket_id}"
    if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise TicketError(f"ticket_id слишком длинный для кнопки Telegram: {ticket_id}")
    return data


def parse_action(data: str | None) -> tuple[str, str] | None:
    """'c:PENGU-LONG' -> ('c', 'PENGU-LONG'). Старый формат 'confirm:<id>' тоже понимается."""
    if not data:
        return None
    if data.startswith(CALLBACK_PREFIX):
        tid = data[len(CALLBACK_PREFIX):]
        return ("c", tid) if tid else None
    action, sep, tid = data.partition(":")
    if not sep or not tid or action not in {**ACTIONS, **UI_ACTIONS}:
        return None
    return action, tid


def parse_callback_data(data: str | None) -> str | None:
    parsed = parse_action(data)
    return parsed[1] if parsed and parsed[0] == "c" else None


# ---------- запись ----------

def _now_str(now: datetime | None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")


def _write_rows(path: Path, header: list[str], rows: list[dict[str, str]], delimiter: str, extra: tuple[str, ...]) -> None:
    new_header = header + [c for c in extra if c not in header]
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=new_header, delimiter=delimiter, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                w.writerow({k: (r.get(k) or "") for k in new_header})
        _replace_with_retry(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _extra_columns(header: list[str]) -> tuple[str, ...]:
    """Статусные колонки всегда; колонки правок — только если они уже есть."""
    return STATUS_COLUMNS + tuple(c for c in OVERRIDE_COLUMNS if c in header)


def action_log_path(path: str | os.PathLike) -> Path:
    return Path(path).with_name(ACTION_LOG_NAME)


def _append_action_log(path: Path, entries: list[tuple[str, str, str, str, str, str, str]]) -> None:
    """Дописывает строки в журнал. Вызывается под блокировкой CSV. Ошибка журнала не отменяет действие."""
    if not entries:
        return
    log_path = action_log_path(path)
    try:
        new = not log_path.exists() or log_path.stat().st_size == 0
        with open(log_path, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(ACTION_LOG_COLUMNS)
            w.writerows(entries)
    except OSError as exc:
        _log.warning("Журнал действий %s не записан: %s", log_path.name, exc)


def set_status(path: str | os.PathLike, ticket_id: str, status: str, by: str,
               now: datetime | None = None, source: str = "telegram") -> ConfirmResult:
    """Меняет статус тикета во всех его активных строках. Исключённые строки не трогаются.

    Подтверждение запрещено, если у тикета нет стопа или уровни не разбираются.
    Запись атомарная (временный файл + os.replace); остальные колонки и порядок строк сохраняются.
    """
    if status not in STATUSES:
        raise TicketError(f"Неизвестный статус: {status}")
    path = Path(path)
    with _locked(path):
        header, rows, delimiter = _read(path)
        mapping = _resolve_columns(header)
        ticket = next((t for t in _group(rows, mapping) if t.ticket_id == ticket_id), None)
        if ticket is None:
            return ConfirmResult(False, False, f"Тикет {ticket_id} не найден в CSV")
        if not ticket.legs:
            return ConfirmResult(False, False, f"Тикет {ticket_id}: все лимитки исключены", ticket)
        label = STATUS_LABELS[status]
        if ticket.status == status:
            return ConfirmResult(True, True, f"Тикет {ticket_id} уже {label}", ticket)
        if status == CONFIRMED:
            blocking = [p for p in validate_levels(ticket) if p in BLOCKING]
            if blocking:
                return ConfirmResult(False, False, f"Тикет {ticket_id} не подтверждён: {'; '.join(blocking).lower()}", ticket)

        ts = _now_str(now)
        for i in ticket.row_indices:
            r = rows[i]
            r["status"] = status
            r["status_at"] = ts if status != PENDING else ""
            r["status_by"] = by if status != PENDING else ""
            if status != FILLED:   # «в позиции» сохраняет отметку о том, кто и когда подтвердил
                r["confirmed"] = "1" if status == CONFIRMED else ""
                r["confirmed_at"] = ts if status == CONFIRMED else ""
                r["confirmed_by"] = by if status == CONFIRMED else ""
        _write_rows(path, header, rows, delimiter, _extra_columns(header))
        _append_action_log(path, [(ts, ticket_id, "status", ticket.status, status, by, source)])
        updated = next(t for t in _group(rows, mapping) if t.ticket_id == ticket_id)
        tail = " На биржу ничего не отправлено." if status == CONFIRMED else ""
        return ConfirmResult(True, False, f"Тикет {ticket_id}: {label}.{tail}", updated)


def confirm_ticket(path: str | os.PathLike, ticket_id: str, confirmed_by: str,
                   now: datetime | None = None) -> ConfirmResult:
    res = set_status(path, ticket_id, CONFIRMED, confirmed_by, now)
    if res.ok and not res.already:
        ts = res.ticket.status_at
        return ConfirmResult(True, False, f"Тикет {ticket_id} подтверждён {ts}. На биржу ничего не отправлено.", res.ticket)
    if res.already:
        return ConfirmResult(True, True, f"Тикет {ticket_id} уже подтверждён {res.ticket.status_at}", res.ticket)
    return res


def _override_candidate(rows, mapping, ticket_id, field_name, value):
    ticket = next((t for t in _group(rows, mapping) if t.ticket_id == ticket_id), None)
    if ticket is None:
        return None, None, None, f"Тикет {ticket_id} не найден в CSV"
    col = f"{field_name}_override"
    trial = [dict(r) for r in rows]
    for i in ticket.all_row_indices:
        trial[i][col] = value or ""
    candidate = next(t for t in _group(trial, mapping) if t.ticket_id == ticket_id)
    problems = validate_levels(candidate)
    if problems:
        return ticket, candidate, trial, f"Не сохранено: {'; '.join(problems).lower()}"
    return ticket, candidate, trial, None


def _clean_value(value: str | None) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    d = _dec(value)
    if d is None or d <= 0:
        return None, f"«{value}» не похоже на цену. Пришлите число, например 0.00575"
    return value.strip().replace(",", ".").replace(" ", ""), None


def preview_override(path: str | os.PathLike, ticket_id: str, field_name: str,
                     value: str | None) -> tuple[Ticket | None, Ticket | None, str | None]:
    """(было, станет, ошибка) без записи в файл."""
    if field_name not in ("stop", "take"):
        raise TicketError(f"Править можно только stop или take, а не {field_name}")
    value, err = _clean_value(value)
    if err:
        return None, None, err
    header, rows, _ = _read(Path(path))
    mapping = _resolve_columns(header)
    before, after, _, err = _override_candidate(rows, mapping, ticket_id, field_name, value)
    return before, after, err


def set_override(path: str | os.PathLike, ticket_id: str, field_name: str, value: str | None,
                 by: str, now: datetime | None = None, source: str = "telegram") -> ConfirmResult:
    """Ручная правка стопа или тейка. value=None сбрасывает правку к согласованному значению.

    Исходные stop_agreed/take_100d_extreme не меняются: правка пишется в stop_override/take_override.
    Новый уровень должен быть по правильную сторону от входа. Если тикет был подтверждён,
    он возвращается в «ожидает»: подтверждение относилось к старым параметрам.
    """
    if field_name not in ("stop", "take"):
        raise TicketError(f"Править можно только stop или take, а не {field_name}")
    value, err = _clean_value(value)
    if err:
        return ConfirmResult(False, False, err)
    path = Path(path)
    with _locked(path):
        header, rows, delimiter = _read(path)
        mapping = _resolve_columns(header)
        ticket, _, trial, err = _override_candidate(rows, mapping, ticket_id, field_name, value)
        if ticket is None:
            return ConfirmResult(False, False, err)
        if err:
            return ConfirmResult(False, False, err, ticket)
        ts = _now_str(now)
        for i in ticket.all_row_indices:
            trial[i]["override_at"] = ts
            trial[i]["override_by"] = by
        reset = ticket.status == CONFIRMED
        if reset:
            for i in ticket.row_indices:
                r = trial[i]
                r["status"], r["status_at"], r["status_by"] = PENDING, "", ""
                r["confirmed"] = r["confirmed_at"] = r["confirmed_by"] = ""
        _write_rows(path, header, trial, delimiter, STATUS_COLUMNS + OVERRIDE_COLUMNS)
        updated = next(t for t in _group(trial, mapping) if t.ticket_id == ticket_id)
        old_v, new_v = (ticket.stop, updated.stop) if field_name == "stop" else (ticket.take, updated.take)
        entries = [(ts, ticket_id, field_name, old_v or "", new_v or "", by, source)]
        if reset:
            entries.append((ts, ticket_id, "status", CONFIRMED, PENDING, by, source))
        _append_action_log(path, entries)
        what = "Стоп" if field_name == "stop" else "Тейк"
        msg = f"{what} {ticket_id}: {value}" if value else f"{what} {ticket_id} возвращён к согласованному"
        if reset:
            msg += ". Подтверждение снято, подтвердите заново"
        return ConfirmResult(True, False, msg, updated)
