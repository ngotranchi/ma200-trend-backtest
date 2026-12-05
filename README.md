# Automated MA200 trend backtest

A **research-only** daily backtest for QLD and SSO. It tests each ETF's own signal and its unleveraged proxy (QQQ for QLD, SPY for SSO). Entry and exit buffers are independent, each **0%–5% in 1% increments**: 36 combinations per ETF/signal pair.

It refreshes and validates full history, calculates trailing 1-year to 20-year windows (and any further complete years as history grows), full-history results, buy-and-hold and a five-year-training/next-year walk-forward test. It reports a continuously tracked fixed QLD 5% entry / 0% exit model. **It never places brokerage orders.**

## Setup: GitHub Actions

1. Create a GitHub repository (private is fine) and upload the contents of this folder, **including the hidden `.github` folder**, to its default branch. Do not upload only the zip file.
2. In the repository, open **Actions**. Enable workflows if prompted.
3. Select **Update trend backtests → Run workflow → Run workflow** to test immediately. An optional `as_of` date (`YYYY-MM-DD`) makes a historical run end at the last completed session on or before that date.
4. Open the completed run. Its **Summary** shows the fixed QLD model and latest signal. Under **Artifacts**, download the generated `trend-backtest-...` artifact. It contains:
   - `trend_backtest.xlsx`: all results, fixed QLD lookbacks, input price series, walk-forward choices and daily equity.
   - `summary.md` and `signal.json`: easy-to-read and machine-readable summaries.
   - `data/`: exact downloaded Yahoo JSON input snapshots; `manifest.json` records as-of date and SHA-256 hashes.

No credentials or GitHub write permissions are needed. Artifacts expire after **90 days**; download any results you want to keep longer. Reports are not committed to the repository, avoiding continuous binary-file history growth. GitHub Actions availability, quotas, scheduling delays and inactivity rules depend on your account and repository; check the Actions tab periodically. GitHub may disable scheduled workflows in inactive public repositories.

The schedule is 03:00 UTC Tuesday–Saturday, after Monday–Friday U.S. closes in both standard and daylight time. Holiday runs safely use the latest completed session. A manual run during a trading day also uses the last completed session until 30 minutes after the official exchange close, including early closes.

## Run locally

Requires Python 3.12. From this directory:

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
python main.py                     # latest completed US session
python main.py --as-of 2026-12-04  # historical end date, subject to revised data
python main.py --as-of 2026-12-04 --data-dir /path/to/saved/artifact/data
```

Outputs are written under `reports/`. To inspect a historical report precisely later, retain its raw JSON snapshots: data vendors can retroactively revise prices or adjustments. By default the script fetches fresh data on every run, so an `--as-of` date alone does not freeze the vendor's history. Use `--data-dir` to replay the raw snapshots from a retained artifact, together with the matching code version. Historical `--as-of` dates must resolve to 2013-01-02 or later, to include at least one walk-forward year.

## Definitions and assumptions

- **Signals:** arithmetic 200-trading-day average of the signal's adjusted close. When in cash, a close strictly above `MA200 × (1 + entry)` signals a buy at the next trading session's open. When invested, a close strictly below `MA200 × (1 − exit)` signals a sale at the next open. Otherwise keep the prior position. Initial state is cash; an unavailable MA produces no signal.
- **Execution:** 100% invested or 100% cash. To approximate total return with dividends reinvested, adjusted open = Yahoo's split-adjusted open × (adjusted close / split-adjusted close). Ex-dividend execution is approximate; the model does not simulate distribution payment timing, order fills, spread or market impact. No forced last-day liquidation. ETF fees are reflected in market prices.
- **Windows:** each lookback starts flat at its first open, but its MA uses earlier data where available. Buy-and-hold buys at the first open. The model status in `signal.json` instead carries its continuous position from the common ETF data start. Starting conditions affect comparisons; QLD/SSO own-price MAs need 200 days after launch, while QQQ/SPY MAs have earlier history.
- **Costs and cash:** report runs 0% and 0.10% per trade side; cash earns 0%; taxes and additional spreads/slippage are excluded. Walk-forward uses 0.10% per side. A cash-interest model can change results.
- **Risk:** CAGR annualized by actual calendar days/365.25. Maximum drawdown is measured on closing portfolio equity, including initial capital; intraday drawdowns may be worse. Calmar = CAGR / absolute drawdown. Sharpe = 252 × arithmetic mean daily return / (sample standard deviation × √252), with 0% risk-free. Sortino uses 0% target and √(252 × mean(min(daily return, 0)²)), over all days.
- **Walk-forward:** every January, evaluate all 36 combinations on the preceding five calendar years (starting training in cash), select the highest training Calmar including 0.10% per side, and apply that pair for the next calendar year. At year boundaries the actual portfolio position carries over; the final prior-year close is evaluated against the newly selected thresholds for the first open. Exact ties resolve to lowest entry then lowest exit. The first OOS year is 2012. This is one hypothetical research design, not a guarantee or independent proof.
- **Data source:** Yahoo Finance's unofficial chart endpoint. It may rate-limit, revise data or stop working, particularly from hosted runners. The script retries and then fails rather than silently publishing stale results. Calendar validation requires all four series to match NYSE sessions since the later ETF inception and to include the expected latest completed session. If a market-calendar or provider error occurs, investigate rather than bypassing validation. Check data rights before distributing snapshots.

This is not investment advice. Leveraged ETFs reset their exposure daily; losses, gaps, slippage and taxes can make live results materially different. No backtest prevents a future drawdown. Trailing windows overlap substantially; optimizing many buffers creates selection bias.
