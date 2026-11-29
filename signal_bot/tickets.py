"""Чтение тикетов из CSV и запись подтверждения.

Модуль не зависит от Telegram и покрыт тестами. Никаких обращений к бирже.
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

# Канонические поля -> допустимые названия колонок в CSV (без учёта регистра).
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "ticket_id": ("ticket_id", "id", "ticket"),
    "symbol": ("symbol", "ticker", "pair", "coin"),
    "side": ("side", "direction", "dir"),
    "entry": ("entry", "entry_price", "limit_1", "limit1", "limit1_price", "entry1"),
    "entry2": ("entry2", "limit_2", "limit2", "limit2_price", "entry_2"),
    "stop": ("stop", "recommended_stop", "stop_loss", "sl", "stop_price"),
    "take": ("take", "take_profit", "tp", "take_100d_extreme"),
    "size": ("size", "qty", "quantity", "size_usdt", "position_size"),
    "size1": ("limit1_size_usdt", "limit1_size"),
    "size2": ("limit2_size_usdt", "limit2_size"),
    "avg_entry": ("avg_entry",),
}
REQUIRED_FIELDS = ("ticket_id", "symbol", "entry", "stop", "take")

# Колонки статуса, которые бот добавляет/обновляет.
STATUS_COLUMNS = ("confirmed", "confirmed_at", "confirmed_by")
CONFIRMED_VALUES = {"1", "true", "yes", "y", "да"}

# Telegram ограничивает callback_data 64 байтами.
CALLBACK_PREFIX = "confirm:"
MAX_CALLBACK_BYTES = 64

PARSE_ERROR = "Не удалось разобрать числа вход/стоп/тейк"

_write_lock = threading.Lock()


class TicketError(Exception):
    """Ошибка формата CSV или данных тикета."""


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    symbol: str
    side: str
    entry: str
    stop: str
    take: str
    size: str
    entry2: str = ""
    avg_entry: str = ""
    confirmed: bool = False
    confirmed_at: str = ""
    confirmed_by: str = ""
    raw: dict[str, str] = field(default_factory=dict, compare=False, repr=False)


@dataclass(frozen=True)
class ConfirmResult:
    ok: bool
    already: bool
    message: str
    ticket: Ticket | None = None


def _resolve_columns(header: list[str]) -> dict[str, str]:
    lower = {h.strip().lower(): h for h in header}
    mapping: dict[str, str] = {}
    for canon, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in lower:
                mapping[canon] = lower[alias]
                break
    missing = [f for f in REQUIRED_FIELDS if f not in mapping]
    if "size" not in mapping and "size1" not in mapping:
        missing.append("size (или limit1_size_usdt)")
    if missing:
        raise TicketError(
            "В CSV нет обязательных колонок: " + ", ".join(missing)
            + ". Найдены: " + ", ".join(header)
        )
    return mapping


def _detect_delimiter(text: str) -> str:
    first_line = text.splitlines()[0] if text else ""
    return ";" if first_line.count(";") > first_line.count(",") else ","


def _read(path: Path) -> tuple[list[str], list[dict[str, str]], str]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError as exc:
        raise TicketError(f"Файл тикетов не найден: {path}") from exc
    if not text.strip():
        raise TicketError(f"Файл тикетов пуст: {path}")
    delimiter = _detect_delimiter(text)
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    header = list(reader.fieldnames or [])
    rows = [dict(r) for r in reader]
    return header, rows, delimiter


def _is_confirmed(value: str | None) -> bool:
    return (value or "").strip().lower() in CONFIRMED_VALUES


def _row_to_ticket(row: dict[str, str], mapping: dict[str, str]) -> Ticket:
    def get(canon: str) -> str:
        col = mapping.get(canon)
        return (row.get(col) or "").strip() if col else ""

    size = get("size")
    if not size:
        parts = [_dec(get(c)) for c in ("size1", "size2") if get(c)]
        if parts and all(p is not None for p in parts):
            size = f"{sum(parts, Decimal(0))} USDT"
        else:
            size = " + ".join(get(c) for c in ("size1", "size2") if get(c))

    tid = get("ticket_id")
    if not tid:
        raise TicketError(f"Пустой ticket_id в строке: {row}")
    return Ticket(
        ticket_id=tid,
        symbol=get("symbol"),
        side=get("side"),
        entry=get("entry"),
        entry2=get("entry2"),
        stop=get("stop"),
        take=get("take"),
        size=size,
        avg_entry=get("avg_entry"),
        confirmed=_is_confirmed(row.get("confirmed")),
        confirmed_at=(row.get("confirmed_at") or "").strip(),
        confirmed_by=(row.get("confirmed_by") or "").strip(),
        raw=row,
    )


def load_tickets(path: str | os.PathLike) -> list[Ticket]:
    header, rows, _ = _read(Path(path))
    mapping = _resolve_columns(header)
    tickets = [_row_to_ticket(r, mapping) for r in rows if any((v or "").strip() for v in r.values())]
    ids = [t.ticket_id for t in tickets]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise TicketError("Повторяющиеся ticket_id: " + ", ".join(dupes))
    return tickets


def pending_tickets(path: str | os.PathLike) -> list[Ticket]:
    return [t for t in load_tickets(path) if not t.confirmed]


def find_ticket(path: str | os.PathLike, ticket_id: str) -> Ticket | None:
    return next((t for t in load_tickets(path) if t.ticket_id == ticket_id), None)


def _dec(value: str) -> Decimal | None:
    try:
        return Decimal(value.replace(",", ".").replace(" ", ""))
    except (InvalidOperation, AttributeError):
        return None


def effective_entry(ticket: Ticket) -> Decimal | None:
    avg = _dec(ticket.avg_entry) if ticket.avg_entry else None
    if avg:
        return avg
    e1 = _dec(ticket.entry)
    e2 = _dec(ticket.entry2) if ticket.entry2 else None
    if e1 is not None and e2 is not None:
        return (e1 + e2) / 2
    return e1


def risk_metrics(ticket: Ticket) -> dict[str, Decimal] | None:
    """Расстояние до стопа и тейка в % от входа и R:R.

    Вход берётся как avg_entry (если есть), иначе среднее двух лимиток, иначе первая лимитка.
    """
    entry, stop, take = effective_entry(ticket), _dec(ticket.stop), _dec(ticket.take)
    if not entry or stop is None or take is None or entry == 0:
        return None
    risk = abs(entry - stop)
    reward = abs(take - entry)
    out = {
        "stop_pct": (risk / entry * 100).quantize(Decimal("0.01")),
        "take_pct": (reward / entry * 100).quantize(Decimal("0.01")),
    }
    if risk:
        out["rr"] = (reward / risk).quantize(Decimal("0.01"))
    return out


def validate_levels(ticket: Ticket) -> list[str]:
    """Предупреждения о несогласованных уровнях (стоп/тейк не с той стороны входа)."""
    warnings: list[str] = []
    entries = [_dec(ticket.entry)] + ([_dec(ticket.entry2)] if ticket.entry2 else [])
    stop, take = _dec(ticket.stop), _dec(ticket.take)
    side = ticket.side.strip().lower()
    if any(e is None for e in entries) or stop is None or take is None:
        return [PARSE_ERROR]
    lo, hi = min(entries), max(entries)
    if side in {"long", "buy", "лонг"}:
        if stop >= lo:
            warnings.append("Для лонга стоп не ниже входа")
        if take <= hi:
            warnings.append("Для лонга тейк не выше входа")
    elif side in {"short", "sell", "шорт"}:
        if stop <= hi:
            warnings.append("Для шорта стоп не выше входа")
        if take >= lo:
            warnings.append("Для шорта тейк не ниже входа")
    return warnings


def format_ticket_message(ticket: Ticket) -> str:
    """Текст сообщения по тикету (plain text, без разметки)."""
    side = ticket.side.upper() if ticket.side else "—"
    lines = [
        f"Тикет {ticket.ticket_id}: {ticket.symbol} {side}",
        f"Вход: {ticket.entry}" + (f" / {ticket.entry2}" if ticket.entry2 else ""),
        f"Стоп: {ticket.stop}",
        f"Тейк: {ticket.take}",
        f"Размер: {ticket.size or '—'}",
    ]
    m = risk_metrics(ticket)
    if m:
        rr = f", R:R {m['rr']}" if "rr" in m else ""
        lines.append(f"Риск до стопа {m['stop_pct']}%, до тейка {m['take_pct']}%{rr}")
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
    tid = data[len(CALLBACK_PREFIX):]
    return tid or None


def confirm_ticket(
    path: str | os.PathLike,
    ticket_id: str,
    confirmed_by: str,
    now: datetime | None = None,
) -> ConfirmResult:
    """Помечает тикет подтверждённым в CSV. Повторное подтверждение ничего не меняет.

    Запись атомарная: новый файл пишется рядом и заменяет старый через os.replace,
    остальные колонки и порядок строк сохраняются.
    """
    path = Path(path)
    with _write_lock:
        header, rows, delimiter = _read(path)
        mapping = _resolve_columns(header)
        id_col = mapping["ticket_id"]
        idx = next((i for i, r in enumerate(rows) if (r.get(id_col) or "").strip() == ticket_id), None)
        if idx is None:
            return ConfirmResult(False, False, f"Тикет {ticket_id} не найден в CSV")
        row = rows[idx]
        if _is_confirmed(row.get("confirmed")):
            t = _row_to_ticket(row, mapping)
            return ConfirmResult(True, True, f"Тикет {ticket_id} уже подтверждён {t.confirmed_at}", t)

        candidate = _row_to_ticket(row, mapping)
        if PARSE_ERROR in validate_levels(candidate):
            return ConfirmResult(False, False, f"Тикет {ticket_id} не подтверждён: {PARSE_ERROR.lower()}", candidate)

        ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
        row["confirmed"] = "1"
        row["confirmed_at"] = ts
        row["confirmed_by"] = confirmed_by
        new_header = header + [c for c in STATUS_COLUMNS if c not in header]

        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=new_header, delimiter=delimiter, extrasaction="ignore")
                writer.writeheader()
                for r in rows:
                    writer.writerow({k: (r.get(k) or "") for k in new_header})
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        t = _row_to_ticket(row, mapping)
        return ConfirmResult(True, False, f"Тикет {ticket_id} подтверждён {ts}. На биржу ничего не отправлено.", t)
