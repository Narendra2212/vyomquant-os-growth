# VyomQuant product (from the vyomquant-saas code, December 2026)

## What VyomQuant is
tags: vyomquant, product, overview, terminal, platform, what, about, algo, saas
always: true
VyomQuant (vyomquant.in) is an algorithmic trading terminal for crypto. The workflow is: build a
strategy visually, backtest it honestly, paper-trade it on live prices, then automate it on your
own exchange account. Positioning: "Prove it before you deploy it." Hero line on the site:
"Build it. Trade it. Earn from it." Audience: retail and semi-pro crypto traders who want to be
systematic, quants who do not want to run their own infrastructure, and strategy creators who
want to earn from what they build. It is software: VyomQuant never holds user funds, and orders
go to the user's own exchange account through their own API keys.

## Visual strategy builder
tags: builder, no-code, node, canvas, dag, blocks, strategy, drag, indicators, logic
No code needed. A strategy is a graph of typed blocks: market feeds, indicators, logic gates,
risk rules and order actions. Ports are typed, so the builder refuses an invalid connection as
you draw it. No Python environment is involved. Pro Quant adds the advanced builder, ML nodes,
strategy versioning and side-by-side strategy comparison.

## Indicators available as blocks
tags: indicators, rsi, macd, ema, sma, bollinger, atr, supertrend, ichimoku, adx, stochastic, vwap, technical analysis
29 built-in indicators: ADX, ATR, Awesome Oscillator, Bollinger Bands, CCI, Choppiness Index,
Chaikin Money Flow, Donchian Channel, rolling Fibonacci levels, Fisher Transform, historical
volatility, Ichimoku Cloud, Keltner Channels, MACD, MFI, Momentum, OBV, Camarilla and standard
pivots, Parabolic SAR, ROC, rolling VWAP, rolling z-score, RSI, Stochastic, Supertrend, TRIX,
Vortex, Williams %R, plus moving averages (SMA/EMA/HMA). Custom indicators: 3 on Free, 10 on
Trader, 30 on Pro Quant, 75 on Business.

## Machine learning nodes
tags: ml, machine learning, ai, xgboost, lstm, deep learning, model, training, transformer, prediction
Pro Quant and above can train and use models inside strategies: XGBoost, LightGBM, CatBoost,
Random Forest, LSTM, GRU, Transformer and Autoencoder. Training is governed (models must pass
readiness checks before they can drive a strategy). Quotas: Pro Quant 3 models / 6 training runs
a month, Business 10 / 10. How to talk about it: models find patterns in past data and feed a
signal or a filter into the strategy; they do not predict prices, and their output must be
backtested like any other rule.

## Backtesting and research engine
tags: backtest, backtesting, vectorbt, monte carlo, walk-forward, overfitting, slippage, fees, research, reproducible
Backtests run on VectorBT with fees and slippage modelled. Because one backtest is easy to
overfit, the research engine also runs Monte Carlo (100 to 1,000 re-runs with randomised
slippage and latency), walk-forward splits and a parameter-sensitivity sweep. Every run is stored
with the strategy's graph hash, the dataset checksum and the engine version, so it can be
reproduced. Tick data and historical data are available on every plan. Monthly backtest
allowance: Free 10, Trader 100, Pro Quant 300, Business 1,000 (a run counts whether it succeeds
or fails). Parameter optimisation from Trader (3 runs/month), Pro Quant and Business (20).

## Paper trading
tags: paper trading, simulation, practice, demo, risk-free, live prices
Paper trading uses real market prices with simulated capital and never touches an exchange
balance. It is the default deployment mode on every plan, including Free. You cannot lose money
paper trading. A strategy has to be explicitly promoted before it can place a real order.

## Live trading and exchanges
tags: live trading, exchange, binance, bybit, okx, coinbase, kraken, kucoin, ccxt, automate, bot, deploy, api key
Live trading (automating a strategy on your own exchange account) is included from the Trader
plan up. Orders route to six exchanges: Binance, Bybit, Coinbase, Kraken, OKX and KuCoin.
Connectivity and market data run through CCXT; the Exchange Manager shows each venue's real
certification level before anything is routed, and Binance, Bybit and OKX have sandboxes to
practise against. Capacity: Free 1 exchange connection, Trader 2 connections / 1 bot, Pro Quant
5 / 3 bots, Business 8 / 10 bots. Do NOT say "110+ exchanges" or "any exchange" when talking
about trading.

## Risk controls
tags: risk, stop loss, take profit, position sizing, leverage, drawdown, limits, safety
Risk limits are checked before a new entry is sent, so a breach refuses the order instead of
showing up in a report: order size per strategy, plus total exposure, daily loss and the share in
one asset across all running strategies. They are off until the user sets them, they never block
an exit, and they do not close a position that is already open. Stop-loss and take-profit apply in
backtests only: never say they protect a running strategy, paper or live. Trader adds advanced risk; Pro Quant adds portfolio
risk; Business adds advanced portfolio risk, operational monitoring and audit history. Do not
claim account drawdown stops protect live accounts.

## Signal Trace
tags: signal trace, explain, transparency, why, trade, audit, debugging
Signal Trace shows exactly why a strategy took, or skipped, each trade: which blocks fired, with
which values. It turns a black-box bot into something you can audit and debug. Good content
angle: a "why did my bot do that?" walkthrough.

## Strategy Marketplace and creator earnings
tags: marketplace, creator, earn, publish, subscribe, revenue share, income, strategies
Every plan can browse the marketplace. Trader can subscribe to strategies (3 at a time; Pro
Quant 10, Business 25). Pro Quant and Business can publish (5 and 15 listings): a completed
backtest and a real order block are required, and submissions are moderated before going live.
Creators keep 90% of the marketplace subscription revenue their strategies generate; VyomQuant
takes 10%, calculated after payment, refund and chargeback handling. Never promise creators an
income figure.

## Plans and pricing
tags: pricing, price, plans, cost, free, trial, subscription, trader, pro quant, business, enterprise, rupees
- Free (Explore): Rs 0. Builder, backtesting, paper trading, 1 strategy, no card.
- Trader (Automate): Rs 499/month, Rs 4,990/year (USD 6/month). Live trading and automation.
- Pro Quant (Quantify, "most popular"): Rs 999/month, Rs 9,990/year (USD 12/month). ML, publish
  to the marketplace.
- Business (Operate): Rs 2,499/month, Rs 24,990/year (USD 30/month). Larger capacity, audit
  history, dedicated execution.
- Enterprise (Scale): custom, quoted.
Trader, Pro Quant and Business start with a 10-day trial that costs one unit of the payment
currency (e.g. Rs 1); autopay charges the full price on day 10 unless cancelled; one trial per
account. Downgrading never deletes strategies. Prices are in rupees first; other currencies are
published figures or FX conversions shown on the pricing page.

## Security and keys
tags: security, api keys, encryption, safe, 2fa, mfa, withdrawal, trust
Exchange API keys are encrypted before storage with an integrity check, never sent to the
browser, and injected only at runtime; database row-level security scopes them to the account.
Users should create trading-only keys: VyomQuant never needs withdrawal permission. Two-factor
authentication with backup codes is available. Security logs record logins, key actions and
deployments. VyomQuant holds no third-party security certification yet and says so plainly.

## Alerts, Copilot and apps
tags: alerts, telegram, discord, notifications, copilot, assistant, desktop, app
Alerts can go to Telegram and Discord. The AI Copilot is a quant-assistant chat inside the
terminal. The web terminal is built for desktop-width screens; a desktop app is in beta (0.1.x).
There is no mobile app and no customer-facing API plan.
