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

# Bitunix read-only client (`bitunix_readonly`)

Модуль только для чтения Bitunix Futures API: баланс счёта, открытые позиции,
открытые лимитные ордера. Методов создания/изменения/отмены ордеров, смены
плеча и переводов **нет**: клиент шлёт только `GET` и только на три пути из
белого списка. Зависимостей нет, нужен Python 3.9+.

## Ключи

Ключи читаются **только** из переменных окружения и не пишутся в логи,
тексты ошибок и `repr`:

| Переменная | Обязательна | Назначение |
|---|---|---|
| `BITUNIX_API_KEY` | да | API key |
| `BITUNIX_API_SECRET` | да | Secret key |
| `BITUNIX_BASE_URL` | нет | по умолчанию `https://fapi.bitunix.com` |

Рекомендуется создать на бирже ключ **только с правом чтения** и привязать его к IP.

```bash
cp .env.example .env        # заполнить локально, .env в .gitignore
set -a; source .env; set +a # загрузить в окружение текущей оболочки
```

## Использование

```bash
python -m bitunix_readonly            # всё по счёту
python -m bitunix_readonly BTCUSDT    # позиции и ордера по символу
```

```python
from bitunix_readonly import BitunixReadOnlyClient

client = BitunixReadOnlyClient.from_env()
client.get_account("USDT")              # GET /api/v1/futures/account
client.get_pending_positions("BTCUSDT") # GET /api/v1/futures/position/get_pending_positions
client.get_pending_orders("BTCUSDT")    # GET /api/v1/futures/trade/get_pending_orders (только LIMIT)
```

Подпись: `digest = SHA256(nonce + timestamp + apiKey + queryParams + body)`,
`sign = SHA256(digest + secretKey)`; `queryParams` — параметры, отсортированные
по ключу и склеенные как `key+value` без разделителей; для GET `body` пустой.

## Тесты

```bash
python -m unittest discover -s tests -t .
```

Тесты не ходят в сеть: ответы биржи подменяются.
