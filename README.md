# GRK SNIPER V10 — Quant Options Terminal (Paper Only)

This is a modular rebuild of the GRK Sniper project. It retains the useful V8/V9 ideas—Angel One SmartAPI data, option-chain/OI analysis, multi-timeframe indicators, an explainable score, an optional Gemini risk veto, persistent virtual trades, trailing stop and a trade ledger—while removing misleading estimates and fragile trade assumptions.

## Core protections

- **Paper-only:** this project contains no `placeOrder`, `modifyOrder` or `cancelOrder` call. It does not send real broker orders.
- One open virtual position per index; duplicate entry tags are rejected.
- Entries are gated by completed candles, data freshness, quant score, daily loss lock, available contract lot size, quote spread and a risk-budget calculation.
- Entry fills use the best available ask; virtual exits use the best available bid. If depth is missing the UI clearly marks an LTP fallback.
- Lot size is read from the current Angel One contract master. The app does not assume old fixed lot sizes.
- OI/volume change is calculated only from locally observed snapshots separated by at least 2 minutes. It is blank until enough observations exist.
- The quant layer combines completed 1m/5m/15m candles, EMA, RSI, ATR, ADX/DI, MACD, Supertrend, relative volume (where supplied), regime filter, basic BOS/liquidity-sweep and option OI context.
- Angel One Greeks are used when its API returns them for NSE options. Otherwise Black–Scholes IV/Greeks are explicitly labelled **model estimates**.
- Bulk FULL-quote calls are paced at just over one request per second, with up to 50 symbols per request, to respect Angel One’s published quote-endpoint rate limit.
- GEX is labelled an estimated proxy, not exchange-published dealer exposure.
- No fake options backtest: spot-only movement is not presented as historical option premium/P&L.

## Files

- `app.py` — Streamlit dashboard and manual/optional automatic paper entries.
- `worker.py` — optional independent paper-position monitor for a separate always-on machine/VPS.
- `core/data.py` — SmartAPI wrapper, request pacing, instrument master, full option chain quotes.
- `core/indicators.py` — EMA, RSI, ATR, ADX/DI, MACD, Bollinger Bands, Supertrend and volume-aware VWAP.
- `core/options.py` — option Greeks, IV, PCR, OI walls, max pain and estimated GEX proxy.
- `core/strategy.py` — transparent multi-timeframe score, BOS/liquidity-sweep checks and strict WAIT behaviour.
- `core/paper.py` — risk-based virtual sizing, entry/exit fill assumptions, SL/target/trailing management.
- `core/store.py` — SQLite or PostgreSQL trade ledger and observed option snapshots.
- `tests/` — offline unit tests; no broker login required.

## Local setup (Windows)

1. Install Python 3.11 or 3.12 (recommended).
2. Extract the ZIP and open the folder in VS Code or a terminal.
3. Create and activate a virtual environment:

   ```powershell
   py -3.12 -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```
4. Copy `.streamlit/secrets.example.toml` to `.streamlit/secrets.toml` and fill your Angel One **Client ID, API Key and TOTP Secret**. Enter MPIN in the app sidebar. Do not paste credentials in chat or commit them to GitHub.
5. Run:

   ```powershell
   streamlit run app.py
   ```

## GitHub / Streamlit Cloud deployment

1. Push the project folder to a **private** GitHub repository. `.gitignore` excludes local secrets/database.
2. Create a Streamlit Community Cloud app with `app.py` as the main file.
3. In the app's Secrets settings, add `ANGEL_CLIENT_ID`, `ANGEL_API_KEY`, `ANGEL_TOTP_SECRET`; optionally add `DATABASE_URL`, `GEMINI_API_KEY`, `GEMINI_MODEL`.
4. Do not place MPIN, API key, TOTP seed or database password in source code or GitHub.

### Persistence and always-on monitoring

- Without `DATABASE_URL`, the app stores history in local SQLite. That is suitable for local testing, **not durable cloud storage**.
- For cloud history that survives app rebuilds/restarts, configure a managed PostgreSQL connection string in `DATABASE_URL`.
- The dashboard's in-app monitor runs only while its process is awake and refreshing. A free host may sleep; a database does not keep a Python worker alive.
- For continuous SL/target checks while the dashboard is closed, run `python worker.py` on a separate always-on machine/VPS with the same `DATABASE_URL`, and set `ANGEL_MPIN` in that worker's private environment. The worker monitors virtual positions only and never sends orders. When the worker is running, leave dashboard auto-refresh OFF or reduce simultaneous market-data polling to avoid unnecessary concurrent API requests.
- A laptop-based worker stops when the laptop sleeps or loses internet. Continuous uptime cannot be guaranteed by a free Streamlit web app.

## Important limitations

- This is a **research/paper-trading tool**, not a production-certified execution system or investment advice.
- The chain view is one nearest expiry. “Full selected-expiry chain” means all contracts for that expiry returned by the current master; it is not every expiry. The app refuses to fetch more than 600 tokens in one refresh.
- SmartAPI quote depth may be blank for a contract. Missing bid/ask is not converted to zero spread.
- SENSEX uses the BSE/BFO route with index token `99919000`; verify a live spot quote and current BFO contracts before relying on it. Angel's documented Option Greeks API is NSE-only, so SENSEX Greeks are model estimates.
- VWAP is blank when the index feed has no traded volume. An index volume of zero is not fabricated into a VWAP.
- Max pain and GEX depend on available contract/quote coverage. GEX is only a simplified signed gamma proxy.
- True historical options backtesting requires historical option contract prices for the matching strike/expiry. This project does not synthesize option premiums from index spot movement.
- No code can promise zero defects or profitable signals. Run the included tests and paper-trade across different market regimes before considering any other use.

## Run offline tests

```bash
python -m pip install pytest
pytest -q
```
