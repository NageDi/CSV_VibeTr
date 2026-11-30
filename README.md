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

Бот присылает по каждому тикету из CSV карточку: лимитки к выставлению и уже исполненные, стоп, тейк,
объём, маржу, расстояния в %, R:R и убыток в $ при срабатывании стопа. Все действия записываются только
в CSV. **На биржу бот ничего не отправляет**: в пакете нет ни одного биржевого клиента
(это проверяет тест `test_no_exchange_code_in_package`).

Кнопки на карточке:

| Кнопка | Что делает |
|---|---|
| ✅ Подтвердить | `status=confirmed`, `confirmed=1` (запрещено без стопа или при несогласованных уровнях) |
| ❌ Отклонить / ⏸ Отложить | `status=rejected` / `deferred` |
| ↩ Вернуть в ожидание | `status=pending`, отметки подтверждения стираются |
| ✏️ Стоп / ✏️ Тейк | бот просит прислать число; новый уровень проверяется (стоп лонга ниже всех лимиток и т. п.) и пишется в `stop_override` / `take_override`. Исходные `stop_agreed` и `take_100d_extreme` не меняются. Правка снимает подтверждение |
| ↺ Сбросить правки | возвращает согласованные стоп и тейк |
| 🔄 Обновить | перечитывает CSV и перерисовывает карточку |

Команды: `/tickets` (ожидающие), `/all`, `/summary` (число тикетов и риск в $ по статусам, самый
рискованный тикет), `/ticket PENGU-LONG`, `/menu` (кнопки списков: подтверждённые, отложенные,
отклонённые, с предупреждениями), `/cancel` (отменить ввод числа), `/help`.

**Расчёт позиции.** Лимитка с `exclude` в `note` (например, PENGU L1 «already executed») не выставляется,
но её объём уже в позиции и закрывается тем же стопом. Поэтому средняя цена, % до стопа, R:R и убыток
при стопе считаются по всем лимиткам позиции, а «объём к выставлению» и маржа только по активным.
Так цифры бота совпадают с `stop_dist_pct_from_avg`, `rr_to_take` и `risk_usd_position` из расчёта стопов.

Колонки, которые бот дописывает в CSV: `status`, `status_at`, `status_by` (`pending|confirmed|rejected|deferred`),
`confirmed`, `confirmed_at`, `confirmed_by` (для совместимости), а после первой правки уровней
`stop_override`, `take_override`, `override_at`, `override_by`.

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
| `TELEGRAM_NOTIFY_CHAT_ID` | нет | куда при старте прислать все неподтверждённые тикеты. Сначала нажмите /start у бота: Telegram не даёт боту писать первым. Если рассылка не удалась, бот пишет предупреждение в лог и продолжает работать |

Команды: `/tickets` — неподтверждённые тикеты, `/all` — все, `/start` — справка.

## Формат CSV

Разделитель `,` или `;` (определяется автоматически), кодировка UTF-8 (BOM допустим).
Названия колонок регистронезависимы. Поддерживаются два формата.

**1. Строка на лимитку: реальный `tickets_tt_*.csv`** (основной). Колонки `symbol, side, limit (1/2),
price, qty, …, note, take_100d_extreme`. Колонки `ticket_id` нет, поэтому тикет определяется парой
symbol+side, а id получается вида `RENDER-LONG` (у RENDER и NEAR есть и LONG, и SHORT).
Бота нужно запускать на файле **`tickets_tt_*_stops_agreed.csv`**: стоп берётся только из
`stop_agreed`. Если в файле есть только `stop_3pct`, бот откажется его читать и подскажет,
что нужен файл согласованных стопов. Пример: [`examples/tickets_tt_stops_agreed_example.csv`](examples/tickets_tt_stops_agreed_example.csv)
(цены вымышленные).

- Лимитка, у которой в `note` есть `exclude` (например, PENGU limit 1 «already executed by user; exclude»),
  показывается как «ИСКЛЮЧЕНА». Она не входит в размер и среднюю цену и не подтверждается.
  Если исключены все лимитки тикета, тикет не показывается.
- Размер = сумма `qty` активных лимиток. Средняя цена взвешивается по `qty`.
- Если в строках одного тикета разные `stop_agreed` или тейки, бот покажет ⚠ и не даст подтвердить.
- Если указан `risk_usd_position`, он выводится как «Риск по расчёту стопов».

**2. Строка на тикет** (`ticket_id`, `limit1_price`, `limit2_price`, `limit*_size_usdt`, `recommended_stop`,
`take_100d_extreme`, `avg_entry`), пример: [`examples/tickets_example.csv`](examples/tickets_example.csv).

| Поле | Колонки (по приоритету) |
|---|---|
| id | `ticket_id`, `id`, `ticket`; если нет, то symbol+side |
| символ / сторона | `symbol`, `ticker`, `pair` / `side`, `direction` |
| номер лимитки | `limit`, `limit_no`, `leg` |
| цена | `entry`, `price`, `limit1_price`, …; вторая: `entry2`, `limit2_price` |
| стоп | `stop_agreed`, `stop`, `recommended_stop`, `stop_loss`, `sl` (**не** `stop_3pct`) |
| тейк | `take`, `take_profit`, `tp`, `take_100d_extreme` |
| размер | `size`, `qty`, `size_usdt`, `limit1_size_usdt` + `limit2_size_usdt` |

Поведение при подтверждении:
- `confirmed=1` ставится во все активные строки тикета, исключённые строки не трогаются;
- остальные колонки и порядок строк сохраняются, статусные колонки добавляются в конец;
- запись атомарная (временный файл + `os.replace`), CSV не остаётся «наполовину записанным»;
- повторное нажатие ничего не меняет (первое подтверждение не перезаписывается);
- если стопа нет, он не разбирается как число или различается между лимитками, тикет не подтверждается;
- если стоп или тейк стоит не с той стороны входа, в сообщении будет предупреждение ⚠.

Ограничение: не держите CSV открытым в Excel во время работы бота. Excel блокирует файл
на Windows, и запись подтверждения упадёт с ошибкой (бот ответит «Ошибка CSV»).

## Тесты

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```
