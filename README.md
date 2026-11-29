# BTCUSDT USD-M Futures dataset

- Venue: Binance USD-M Futures
- Instrument: BTCUSDT perpetual, USDT-margined
- OHLCV interval: 15 minutes
- Timezone: UTC
- OHLCV source: Binance Futures API / Binance Vision
- Funding interval: 8 hours
- Funding source: Binance Futures API
- OHLCV file: BTCUSDT_USDM_15m_2023-07-28_2026-06-30.csv
- Funding file: BTCUSDT_USDM_funding_2023-07-28_2026-06-30.csv

---

# Telegram-бот подтверждения тикетов (`signal_bot/`)

Бот присылает по каждому тикету из CSV сообщение с параметрами (вход, стоп, тейк, размер,
риск в % и R:R) и кнопкой **«Подтвердить»**. Кнопка только записывает в CSV
`confirmed=1`, `confirmed_at` (UTC) и `confirmed_by`. **На биржу бот ничего не отправляет**:
в пакете нет ни одного биржевого клиента (это проверяет тест `test_no_exchange_code_in_package`).

## Запуск

```bash
pip install -r requirements.txt
cp .env.example .env   # заполнить; .env в .gitignore
# переменные нужно экспортировать в окружение (бот сам .env не читает), например:
set -a; . ./.env; set +a          # Linux/macOS
python -m signal_bot.bot
```

Windows PowerShell: `$env:TELEGRAM_BOT_TOKEN="..."` и т. д., затем `python -m signal_bot.bot`.

| Переменная | Обязательна | Что это |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | да | токен от @BotFather, только из окружения |
| `TELEGRAM_ALLOWED_USER_IDS` | да | user id через запятую; остальным бот отвечает «Нет доступа» |
| `TICKETS_CSV` | да | путь к CSV с тикетами |
| `TELEGRAM_NOTIFY_CHAT_ID` | нет | куда при старте прислать все неподтверждённые тикеты |

Команды: `/tickets` — неподтверждённые тикеты, `/all` — все, `/start` — справка.

## Формат CSV

Разделитель `,` или `;` (определяется автоматически), кодировка UTF-8 (BOM допустим).
Названия колонок регистронезависимы, поддерживаются синонимы:

| Поле | Колонки |
|---|---|
| id | `ticket_id`, `id`, `ticket` |
| символ | `symbol`, `ticker`, `pair`, `coin` |
| сторона | `side`, `direction` (`long`/`short`) |
| вход 1 | `entry`, `limit1_price`, `limit_1`, … |
| вход 2 (необяз.) | `entry2`, `limit2_price`, `limit_2`, … |
| стоп | `stop`, `recommended_stop`, `stop_loss`, `sl` |
| тейк | `take`, `take_profit`, `tp`, `take_100d_extreme` |
| размер | `size`, `qty`, `size_usdt`; если нет — сумма `limit1_size_usdt + limit2_size_usdt` |

Формат совпадает с выходом скрипта расчёта стопов (`tickets_*_stops.csv`): там стоп берётся
из `recommended_stop`, вход для расчёта риска из `avg_entry` (если её нет, то среднее двух лимиток).
Пример: [`examples/tickets_example.csv`](examples/tickets_example.csv).

Поведение при подтверждении:
- остальные колонки и порядок строк сохраняются, статусные колонки добавляются в конец;
- запись атомарная (временный файл + `os.replace`), CSV не остаётся «наполовину записанным»;
- повторное нажатие ничего не меняет (первое подтверждение не перезаписывается);
- если вход/стоп/тейк не разбираются как числа, тикет не подтверждается;
- если стоп или тейк стоит не с той стороны входа, в сообщении будет предупреждение ⚠.

Ограничение: не держите CSV открытым в Excel во время работы бота. Excel блокирует файл
на Windows, и запись подтверждения упадёт с ошибкой (бот ответит «Ошибка CSV»).

## Тесты

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```
