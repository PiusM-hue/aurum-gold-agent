# Project AURUM — Hybrid AI Gold (`XAUUSD`) Trading System

**AURUM** is a disciplined, hybrid algorithmic trading system for Gold (`XAUUSD`) combining deterministic execution & strict risk guardrails with a focused AI Regime Advisor.

## Architecture (3 Core Modules)

| Module | Type | Role |
|---|---|---|
| **MIDAS** (`mql5/Midas_XAUUSD.mq5`) | Deterministic MQL5 EA | Runs inside MetaTrader 5 on `XAUUSD`. Detects A+ technical entries, enforces hard Stop-Loss & Take-Profit, auto-breakeven lock, spread guard, post-loss cooldown, daily max drawdown kill-switch, and renders an on-chart AI status panel. |
| **AURELIUS** (`aurum/aurelius/`) | Focused LLM Regime Advisor + News Guard | Runs locally (`http://127.0.0.1:8787`) or via GitHub Actions/cloud. Evaluates multi-timeframe Gold structure (`H4/H1/M15/M5`), volatility, session context, and Red-Folder USD economic news. Outputs strict `temperature=0` JSON (`LONG_ONLY` / `SHORT_ONLY` / `BOTH` / `PAUSE`, `risk_multiplier`, `reason`) and logs every decision to SQLite. Supports **Gemini**, **Claude**, and **OpenAI**. |
| **ALCHEMIST** (`aurum/alchemist/`) | Research Lab & Daily Auditor | Pulls historical `XAUUSD` data from MT5 (or CSV), backtests A+ Gold strategies with realistic spreads/commissions/slippage/auto-breakeven, runs A/B evaluation (*Base EA vs. Base EA + Aurelius*), and sends optional Telegram/Discord daily audit digests. |

## Core Trading Philosophy

* **Uncapped upside, capped downside:** No artificial daily trade cap — take every A+ setup that passes all confluence gates, halt new entries only if the daily drawdown kill-switch trips.
* **No blow-up averaging or martingale:** 100% of trades have a hard Stop-Loss, fixed % equity risk, and automatic Breakeven lock once price moves cleanly in profit.
* **AI advises, deterministic code protects:** The AI Advisor can filter regimes or scale risk down, never widen a stop-loss or override risk limits.
* **Demo & A/B proven first:** Never trade live capital until proven over historical out-of-sample data and forward MT5 Demo A/B runs.

## Quick Start

1. **Copy environment template** (never commit `.env`):
   ```powershell
   Copy-Item .env.example .env
   ```
2. **Fill in `.env`** with your chosen LLM API key (`GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, or `OPENAI_API_KEY`) and optional MT5 Demo / Telegram settings.
3. **Run the Alchemist Strategy Benchmark** (tests 3 A+ Gold engines side-by-side):
   ```powershell
   python -m aurum.alchemist.run_lab --demo-synthetic
   ```
   Once MT5 Demo is connected (after installing `pip install -r requirements.txt`), pull real broker candles:
   ```powershell
   python -m aurum.alchemist.mt5_export --symbol XAUUSD --timeframe M15 --bars 10000
   python -m aurum.alchemist.run_lab --csv data/XAUUSD_M15.csv
   ```
4. **Start the Aurelius AI Regime Advisor Server** (for MT5 `WebRequest`):
   ```powershell
   python -m aurum.aurelius.server
   ```
5. **Attach MIDAS EA in MetaTrader 5**:
   * Copy `mql5/Midas_XAUUSD.mq5` into your MT5 `MQL5/Experts/` folder and compile in MetaEditor.
   * In MT5: `Tools -> Options -> Expert Advisors` -> enable **Allow WebRequest for listed URL** and add `http://127.0.0.1:8787`.
   * Attach `Midas_XAUUSD` to a `XAUUSD` M15 (or M5) **Demo** chart.
6. **Run the Daily Auditor**:
   ```powershell
   python -m aurum.alchemist.auditor --days 7
   ```

## 24/7 Free Cloud Mode (GitHub Actions + Deriv — \$0 on Demo & Live)

Run **AURUM** automatically with your PC completely off via `.github/workflows/aurum_deriv_cloud.yml`:

1. Add these **GitHub Repository Secrets** (`Settings -> Secrets and variables -> Actions`):
   * `GEMINI_API_KEY` — your Google AI Studio Gemini API key
   * `DERIV_API_TOKEN` — your Deriv **Demo** API token (scopes: `Read` + `Trade` + `Trading information`)
   * `DERIV_ALLOW_LIVE` — keep `false` on Demo; flip to `true` **only** when swapping in a Live Deriv token!
   * *(Optional)* `TELEGRAM_BOT_TOKEN` & `TELEGRAM_CHAT_ID` (or `DISCORD_WEBHOOK_URL`) for instant phone alerts.
2. GitHub Actions automatically runs every **15 minutes** (Mon–Fri `07:00–19:00 UTC`), staying well inside GitHub's 2,000 free minutes/month.

## Security Notice

* Never commit `.env`, MT5 `.set` files containing API keys, or SQLite logs containing account details to GitHub.
* Always validate on an **MT5 Demo Account** first.
