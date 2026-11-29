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

# Стопы для тикетов лимитных ордеров (`stops/`)

Скрипт считает для каждого тикета (две лимитки, тейк = экстремум 100 дней) два варианта стопа и сравнивает их. **Только чтение:** публичный kline API Bitunix без ключей, ордера не выставляются.

## Запуск

```bash
python -m stops.cli tickets/tickets_tt_20261108.csv          # свечи 4ч из Bitunix
python -m stops.cli tickets/tickets_tt_example.csv --candles-dir data/candles   # офлайн: <SYMBOL>_4h.csv
python -m pytest -q tests
```

Источник свечей переключается: `--source bitunix,gate,binance,bybit` (берётся первый ответивший). Использованная биржа пишется в колонку `candles_source` и в шапку отчёта: цены на разных биржах немного расходятся, поэтому свинг и стоп тоже могут отличаться на доли процента. Для Gate тикер `1000SHIBUSDT` берётся как `SHIB_USDT`, и цены умножаются на 1000.

### Свечи из TradingView (ручной импорт)

У TradingView нет публичного API, поэтому свечи выгружаются вручную: график монеты, таймфрейм **4h** (240), меню графика → «Экспорт данных графика» → время в формате UNIX или ISO. Сохраните файлы в одну папку (имена вида `BITUNIX_LTCUSDT.P, 240_xxxx.csv` распознаются сами, либо переименуйте в `LTCUSDT_4h.csv`) и запустите:

```bash
python -m stops.cli tickets/tickets_tt_20261108.csv --candles-dir путь/к/папке
```

Источник в отчёте будет `file:<имя файла>`. Берите тот же рынок, что и в тикетах (Bitunix perpetual, если есть, иначе Binance perpetual), и не меньше ~200 свечей.

Результат: `<имя>_stops.csv` рядом со входом (исходные колонки + расчёт) и Markdown-таблица в stdout. Зависимостей нет, только стандартная библиотека Python 3.10+.

## Вход

`ticket_id, symbol, side, limit1_price, limit1_size_usdt, limit2_price, limit2_size_usdt, take_100d_extreme`

* `symbol` в написании Bitunix (например, `1000SHIBUSDT`, если SHIB торгуется в лотах по 1000; проверьте у себя).
* `size_*_usdt` — номинал лимитки в USDT, количество = size / price.
* Также читается «длинный» формат выгрузки Hash Hedge (`tickets/latest.csv`: строка на лимитку, колонки `ticket_id, symbol, side, limit_no, limit_price, notional_usd|qty, stop, take_last`). Строки группируются по `ticket_id`, размер = `notional_usd` (или `qty × limit_price`), тейк = `take_100d_extreme`, если есть, иначе `take_last`; стоп из поста сохраняется в `stop_in_ticket` для сравнения.
* Формат TT-клуба от 08.11 (`tickets_tt_20261108.csv`: `symbol, side, limit, price, qty, stop_3pct, …, note, take_100d_extreme`). Тикет = `symbol + side` (у RENDER и NEAR по два тикета: long и short), размер = `qty × price`, `stop_3pct` и `note` переносятся в `stop_in_ticket` / `note_in_ticket`. В файле `stop_3pct` считан от **каждой** лимитки, а скрипт ставит один стоп на позицию: 3% от дальней лимитки.
* `tickets/tickets_tt_example.csv` — **пример структуры с условными ценами**, не реальные тикеты от 08.11.

## Методика

| | Стоп по структуре | Стоп 3% |
|---|---|---|
| База | ближайший по цене подтверждённый свинг 4ч за дальней лимиткой (лонг: pivot low ниже нижней лимитки) | дальняя лимитка |
| Формула (лонг) | `swing_low × (1 − 0.3%)` | `limit_deep × 0.97` |
| Окно | 200 закрытых свечей 4ч ≈ 33 дня (лимит API на запрос) | — |

* Свинг: экстремум, который строго ниже 3 свечей слева и не выше 3 свечей справа (`--pivot-k 3`). Незакрытая текущая свеча отбрасывается.
* Свинг должен быть дальше лимитки минимум на 0.5% (`--min-gap-pct`), иначе берётся следующий.
* Шорт зеркально: pivot high выше верхней лимитки, `+0.3%` / `+3%`.
* Риск считается для полного исполнения (обе лимитки) и только первой: `risk = Σ size_i/price_i × |price_i − stop|`. R:R = `|take − avg_entry| / |avg_entry − stop|`.

Пример (из тестов): лимитки 100 и 96 по 50 USDT, свинг 94, тейк 130.
1. Кол-во: 50/100 = 0.5; 50/96 = 0.5208; средняя = 100 / 1.0208 = 97.96.
2. Стоп по структуре = 94 × 0.997 = 93.72; стоп 3% = 96 × 0.97 = 93.12.
3. Риск 3% = 0.5 × (100 − 93.12) + 0.5208 × (96 − 93.12) = 3.44 + 1.50 = 4.94 USDT.

### Фильтры структуры (опционально)

* `--min-atr-mult 1.5`: стоп по структуре должен быть не ближе 1.5 × ATR(14, 4h) от средней цены входа. Если ближайший свинг даёт более тесный стоп, берётся следующий, более дальний. ATR пишется в колонку `atr4h_pct`.
* `--max-swing-age-days 90`: свинги старше 90 дней не учитываются.
* `--bars 1500`: длинное окно (Gate отдаёт до 2000 свечей). С окном в 200 свечей (≈33 дня) до дальних лимиток часто не доходит ни один свинг.

**Согласовано 29.11:** по умолчанию `--bars 1500 --min-atr-mult 1.5 --max-swing-age-days 90`, источник `gate,bitunix,binance,bybit` (с ПК пользователя отвечает только Gate). Отключить фильтр: передать `0`.

### Правило выбора (`stop_method`)

Берётся **стоп по структуре**, если он найден и не дальше 6% от средней входа (`--max-struct-dist-pct`). Иначе **3%**, с пометкой в `note`: такой стоп стоит внутри структуры, и его выбьет обычный откат до свинга.

## Выходные колонки

`avg_entry, deep_limit, swing_price, swing_time_utc, stop_struct, stop_struct_dist_pct, risk_struct_usdt, risk_struct_l1_usdt, rr_struct, stop_3pct, stop_3pct_dist_pct, risk_3pct_usdt, risk_3pct_l1_usdt, rr_3pct, tighter, recommended_stop, stop_method, note, candles_source`

Для Telegram-бота: entry = `limit1_price`/`limit2_price`, stop = `recommended_stop`, take = `take_100d_extreme`, size = сумма `size_*_usdt`.

## Ограничения и риски

* 200 свечей 4ч ≈ 33 дня. Если ниже лимитки свинга за это время нет, структурного стопа не будет (`note`), и выбран 3%.
* 3% одинаковы для всех монет, а волатильность у них разная: для DOGE/SHIB 3% часто меньше дневного шума, для BCH/LTC это нормально. Структурный стоп учитывает это лучше.
* Буфер 0.3% и порог 6% подобраны эвристически, не по бэктесту. Их стоит проверить на истории перед реальной торговлей.
* Результат зависит от момента запуска: свечи берутся на текущий момент, а не на 08.11.
