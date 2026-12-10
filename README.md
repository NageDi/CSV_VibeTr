# BTCUSDT USD-M Futures dataset

- Venue: Binance USD-M Futures
- Instrument: BTCUSDT perpetual, USDT-margined
- OHLCV interval: 15 minutes
- Timezone: UTC
- OHLCV source: 2023-07-28 .. 2026-06-30 from the earlier pull (Binance Futures API / Binance Vision); 2026-07 .. 2026-11 from Binance Vision monthly files (`data.binance.vision`, `futures/um`); 2026-12-01 .. 2026-12-09 from Binance Vision daily files. The 2026-06 month was cross-checked against Vision (no differences).
- Funding interval: 8 hours
- Funding source: Binance Vision (`futures/um/monthly/fundingRate`) for 2026-07 .. 2026-11; earlier rows from Binance Futures API
- OHLCV file: BTCUSDT_USDM_15m_2023-07-28_2026-12-09.csv
- Funding file: BTCUSDT_USDM_funding_2023-07-28_2026-11-30.csv

## Coverage

- OHLCV: 2023-07-28 00:00 .. 2026-12-09 23:45 UTC, 118 176 data rows. Every 15 minutes, no gaps across the whole file.
- Funding: 2023-07-28 00:00 .. 2026-11-30 16:00 UTC, 3 666 data rows. Gap: 2026-12-01 .. 2026-12-09 is not in this file. Binance Vision publishes no December funding file until the month is complete, and the futures API was not reachable from the working environment (HTTP 451), so these settlements must be pulled from `fapi/v1/fundingRate` on the owner's machine.

## Format

- OHLCV columns: `timestamp,open,high,low,close,volume`; timestamps `YYYY-MM-DD HH:MM:SS+00:00` (UTC); prices as in the source with trailing zeros dropped.
- Funding columns: `timestamp,funding_rate`; rate as a decimal fraction (`4.373e-05` = 0.004373 % per 8 h). Some timestamps carry millisecond offsets (`...:00.005000`), as in the source.

## Checks

- 2026-06 OHLCV: 2 880 rows from the older file compared with the Vision archive for the same month: 0 differences.
- 2026-06 funding: 90 rows compared: 0 differences.
- New OHLCV rows (2026-07-01 .. 2026-12-09): 15 552, equal to the expected count, 0 gaps.
- New funding rows (2026-07-01 .. 2026-11-30): 459, 0 gaps beyond the 8 h spacing (1 s tolerance for millisecond offsets).

## Previous files

`BTCUSDT_USDM_15m_2023-07-28_2026-06-30.csv` and `BTCUSDT_USDM_funding_2023-07-28_2026-06-30.csv` remain in git history.
