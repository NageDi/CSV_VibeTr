"""Входящие действия из дашборда.

CSV пишет только бот. Дашборд дописывает намерения в файл рядом с CSV
(по умолчанию dashboard_actions.jsonl), по одной JSON-строке на действие:

    {"id": "<uuid>", "ts": "2026-11-30T01:40:00Z", "symbol": "NEARUSDT", "side": "SHORT",
     "status": "confirmed|rejected|deferred|pending", "source": "dashboard"}

Бот раз в несколько секунд читает новые строки, применяет статус той же функцией, что и кнопки
в Telegram (tickets.set_status), и записывает id обработанных строк в dashboard_actions.done.
Незаконченная последняя строка (без перевода строки) ждёт следующего прохода.
На биржу ничего не отправляется.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from . import tickets as tk

log = logging.getLogger("signal_bot.inbox")

INBOX_NAME = "dashboard_actions.jsonl"
DONE_NAME = "dashboard_actions.done"


@dataclass(frozen=True)
class Applied:
    action_id: str
    ticket_id: str
    status: str
    ok: bool
    message: str
    changed: bool


def default_paths(csv_path: str | os.PathLike) -> tuple[Path, Path]:
    d = Path(csv_path).parent
    return d / INBOX_NAME, d / DONE_NAME


def _read_done(done: Path) -> set[str]:
    try:
        return {line.strip() for line in done.read_text(encoding="utf-8").splitlines() if line.strip()}
    except FileNotFoundError:
        return set()


def _mark_done(done: Path, ids: list[str]) -> None:
    if ids:
        with open(done, "a", encoding="utf-8") as fh:
            fh.write("".join(i + "\n" for i in ids))


def process_inbox(csv_path: str | os.PathLike, inbox: Path | None = None, done: Path | None = None) -> list[Applied]:
    d_inbox, d_done = default_paths(csv_path)
    inbox, done = inbox or d_inbox, done or d_done
    try:
        raw = inbox.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return []
    complete = raw if raw.endswith("\n") else raw[: raw.rfind("\n") + 1]
    seen = _read_done(done)
    results: list[Applied] = []
    new_done: list[str] = []
    for n, line in enumerate(complete.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            a = json.loads(line)
            aid = str(a["id"])
        except (ValueError, KeyError, TypeError):
            aid = f"line-{n}-invalid"
            if aid not in seen:
                log.warning("Строка %d в %s не разобрана, пропускаю: %.80s", n, inbox.name, line)
                new_done.append(aid)
                seen.add(aid)
            continue
        if aid in seen:
            continue
        status = str(a.get("status", "")).lower()
        tid = tk.ticket_id_for(str(a.get("symbol", "")), str(a.get("side", "")))
        if status not in tk.STATUSES or not tid:
            results.append(Applied(aid, tid, status, False, "Неизвестный статус или тикет", False))
        else:
            try:
                res = tk.set_status(csv_path, tid, status, str(a.get("source") or "dashboard"), source="dashboard")
            except tk.TicketError as exc:
                if "другая программа" in str(exc):
                    break  # CSV занят: попробуем на следующем проходе, id не помечаем
                res = tk.ConfirmResult(False, False, str(exc))
            except OSError as exc:
                log.warning("CSV занят (%s), действие %s применю позже", exc, aid)
                break
            results.append(Applied(aid, tid, status, res.ok, res.message, res.ok and not res.already))
        new_done.append(aid)
        seen.add(aid)
    _mark_done(done, new_done)
    for r in results:
        log.info("dashboard action=%s ticket=%s status=%s ok=%s: %s", r.action_id, r.ticket_id, r.status, r.ok, r.message)
    return results


def notice_text(r: Applied) -> str:
    icon = tk.STATUS_ICONS.get(r.status, "•")
    label = tk.STATUS_LABELS.get(r.status, r.status)
    if r.ok:
        return f"🖥 Из дашборда: {icon} {r.ticket_id} — {label}"
    return f"🖥 Из дашборда не применено ({r.ticket_id or '?'}): {r.message}"
