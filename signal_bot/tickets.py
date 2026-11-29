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
import os
import tempfile
import threading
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
}
REQUIRED_FIELDS = ("symbol", "entry", "take")

STATUS_COLUMNS = ("confirmed", "confirmed_at", "confirmed_by")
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


def _ticket_key(row: dict[str, str], mapping: dict[str, str]) -> str:
    get = lambda c: (row.get(mapping[c]) or "").strip() if c in mapping else ""
    tid = get("ticket_id")
    if tid:
        return tid
    sym, side = get("symbol"), get("side")
    if not sym or not side:
        raise TicketError(f"Строка без ticket_id и без пары symbol+side: {row}")
    base = sym.upper()
    if base.endswith("USDT") and len(base) > 4:
        base = base[:-4]
    return f"{base}-{side.upper()}"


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

        stop, stop_conf = uniq("stop")
        take, take_conf = uniq("take")
        conflicts = tuple(m for m, bad in ((STOP_CONFLICT, stop_conf), (TAKE_CONFLICT, take_conf)) if bad)
        first = rows[idxs[0]]
        status_rows = [rows[i] for i in active_idx]
        confirmed = bool(status_rows) and all(_is_confirmed(r.get("confirmed")) for r in status_rows)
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
            confirmed_at=(status_rows[0].get("confirmed_at") or "").strip() if confirmed else "",
            confirmed_by=(status_rows[0].get("confirmed_by") or "").strip() if confirmed else "",
            conflicts=conflicts,
            row_indices=tuple(active_idx),
        ))
    return tickets


def load_tickets(path: str | os.PathLike, include_fully_excluded: bool = False) -> list[Ticket]:
    header, rows, _ = _read(Path(path))
    mapping = _resolve_columns(header)
    tickets = _group(rows, mapping)
    return [t for t in tickets if t.legs or include_fully_excluded]


def pending_tickets(path: str | os.PathLike) -> list[Ticket]:
    return [t for t in load_tickets(path) if not t.confirmed]


def find_ticket(path: str | os.PathLike, ticket_id: str) -> Ticket | None:
    return next((t for t in load_tickets(path) if t.ticket_id == ticket_id), None)


# ---------- расчёты ----------

def effective_entry(ticket: Ticket) -> Decimal | None:
    """avg_entry, иначе средневзвешенная по размеру цена активных лимиток, иначе простое среднее."""
    avg = _dec(ticket.avg_entry) if ticket.avg_entry else None
    if avg:
        return avg
    prices = [_dec(l.price) for l in ticket.legs]
    if not prices or any(p is None for p in prices):
        return None
    sizes = [_dec(l.size) for l in ticket.legs]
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
    return out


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
    lines = [f"Тикет {ticket.ticket_id}: {ticket.symbol} {side}"]
    for n, leg in enumerate(ticket.legs, 1):
        size = f", размер {leg.size}{unit}" if leg.size else ""
        lines.append(f"Лимитка {leg.limit_no or n}: {leg.price}{size}")
    for leg in ticket.excluded_legs:
        lines.append(f"Лимитка {leg.limit_no or '?'}: {leg.price} — ИСКЛЮЧЕНА ({leg.note})")
    lines += [f"Стоп: {ticket.stop or '—'}", f"Тейк: {ticket.take or '—'}", f"Размер: {ticket.size or '—'}"]
    m = risk_metrics(ticket)
    if m:
        rr = f", R:R {m['rr']}" if "rr" in m else ""
        lines.append(f"Средняя {_short_price(m['avg_entry'])}: до стопа {m['stop_pct']}%, до тейка {m['take_pct']}%{rr}")
    if ticket.risk_usd:
        lines.append(f"Риск по расчёту стопов: {ticket.risk_usd} $")
    for w in validate_levels(ticket):
        lines.append(f"⚠ {w}")
    if ticket.confirmed:
        lines.append(f"✅ Подтверждён {ticket.confirmed_at} ({ticket.confirmed_by})")
    else:
        lines.append("Ордер на биржу НЕ отправляется. Подтверждение только отмечает тикет в CSV.")
    return "\n".join(lines)


def make_callback_data(ticket_id: str) -> str:
    data = CALLBACK_PREFIX + ticket_id
    if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise TicketError(f"ticket_id слишком длинный для кнопки Telegram: {ticket_id}")
    return data


def parse_callback_data(data: str | None) -> str | None:
    if not data or not data.startswith(CALLBACK_PREFIX):
        return None
    return data[len(CALLBACK_PREFIX):] or None


# ---------- запись ----------

def confirm_ticket(path: str | os.PathLike, ticket_id: str, confirmed_by: str,
                   now: datetime | None = None) -> ConfirmResult:
    """Помечает подтверждёнными все активные строки тикета. Повтор ничего не меняет.

    Запись атомарная (временный файл + os.replace); остальные колонки и порядок строк сохраняются.
    Исключённые лимитки (exclude в note) не трогаются.
    """
    path = Path(path)
    with _write_lock:
        header, rows, delimiter = _read(path)
        mapping = _resolve_columns(header)
        ticket = next((t for t in _group(rows, mapping) if t.ticket_id == ticket_id), None)
        if ticket is None:
            return ConfirmResult(False, False, f"Тикет {ticket_id} не найден в CSV")
        if not ticket.legs:
            return ConfirmResult(False, False, f"Тикет {ticket_id}: все лимитки исключены", ticket)
        if ticket.confirmed:
            return ConfirmResult(True, True, f"Тикет {ticket_id} уже подтверждён {ticket.confirmed_at}", ticket)
        blocking = [p for p in validate_levels(ticket) if p in BLOCKING]
        if blocking:
            return ConfirmResult(False, False, f"Тикет {ticket_id} не подтверждён: {'; '.join(blocking).lower()}", ticket)

        ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
        for i in ticket.row_indices:
            rows[i]["confirmed"], rows[i]["confirmed_at"], rows[i]["confirmed_by"] = "1", ts, confirmed_by
        new_header = header + [c for c in STATUS_COLUMNS if c not in header]

        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=new_header, delimiter=delimiter, extrasaction="ignore")
                w.writeheader()
                for r in rows:
                    w.writerow({k: (r.get(k) or "") for k in new_header})
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        updated = next(t for t in _group(rows, mapping) if t.ticket_id == ticket_id)
        return ConfirmResult(True, False, f"Тикет {ticket_id} подтверждён {ts}. На биржу ничего не отправлено.", updated)
