# Trading knowledge for educational content

## Backtesting pitfalls
tags: backtest, backtesting, overfitting, curve fitting, look-ahead, survivorship, data snooping
The classic ways a backtest lies: overfitting (too many parameters tuned to past noise),
look-ahead bias (using information not available at the time, e.g. the candle's close to decide
an entry inside that candle), survivorship bias (testing only on coins that still exist),
ignoring fees, slippage and funding, unrealistic fills on illiquid pairs, and data snooping
(testing hundreds of ideas and keeping the best). Defences: out-of-sample and walk-forward
testing, Monte Carlo on fills and trade order, parameter sensitivity (a good strategy works on a
range of parameters, not one magic value), realistic costs, and paper trading before real money.

## Walk-forward and Monte Carlo
tags: walk-forward, monte carlo, robustness, validation, out of sample
Walk-forward: optimise on one window, test on the next unseen window, roll forward and repeat;
the stitched out-of-sample results are a fairer estimate than one in-sample run. Monte Carlo:
re-run the strategy many times with randomised slippage, latency or trade order to see the
spread of possible outcomes, especially worst-case drawdown. A strategy that only works in one
lucky path is fragile.

## Fees, slippage and funding in crypto
tags: fees, slippage, funding rate, maker, taker, costs, perpetual, spread
Taker fees on major exchanges are typically around 0.04-0.1% per side and maker fees lower;
round-trip costs compound quickly for high-frequency strategies. Slippage grows with order size
relative to order-book depth and in volatile moments. Perpetual futures charge or pay a funding
rate (often every 8 hours) that can dominate the P&L of a held position. In India add 1% TDS on
transfers, which hits frequent spot trading hard.

## Position sizing and risk management
tags: position sizing, risk, kelly, fixed fractional, drawdown, stop loss, risk of ruin, leverage
Risk a fixed small fraction of capital per trade (commonly 0.5-2%), size the position from the
distance to the stop, and cap total exposure. Leverage magnifies losses and liquidation risk;
on perpetuals a move of 1/leverage against you can liquidate the position. Drawdown recovery is
asymmetric: a 50% loss needs a 100% gain to recover. Kelly sizing is theoretically optimal but
far too aggressive with estimated edges; practitioners use a fraction of it.

## Crypto market structure
tags: crypto, spot, futures, perpetual, derivatives, liquidation, order book, exchange, volatility, 24/7
Crypto trades 24/7 across many venues with fragmented liquidity. Spot buys the asset;
perpetual futures track it with funding payments and allow leverage and shorting. Liquidation
cascades and thin weekend books cause sharp wicks. Exchange risk (hacks, insolvency, withdrawal
freezes) is a real risk separate from price risk. Prices can differ between exchanges and
between India-registered and offshore venues.

## Stocks and algo trading in India
tags: stocks, equity, nse, bse, india, algo, broker, f&o, options
Indian equity algo trading runs through SEBI-registered brokers; since April 2026 every retail
algo order carries an exchange Algo ID. SEBI studies found most individual F&O traders lose
money (around 9 in 10 in FY22-FY24). VyomQuant does not trade Indian stocks; content about stocks
is education only (concepts, risk, the rules), never tips.

## Forex basics
tags: forex, fx, currency, pip, leverage, pairs, cfd
Forex trades currency pairs (EUR/USD etc.), priced in pips, usually with high leverage via
brokers or CFDs, around the clock on weekdays. Leverage makes retail losses common: EU/UK brokers
must disclose the share of retail CFD accounts that lose money, typically 70-80%. For India,
only exchange-traded currency derivatives in permitted pairs are legal for residents. VyomQuant
does not trade forex.

## Indicators explained simply
tags: indicators, rsi, macd, moving average, bollinger, atr, supertrend, vwap, technical analysis
RSI measures recent gains vs losses (0-100); readings above 70 / below 30 are "stretched", not
reversal signals on their own. MACD compares two EMAs to show momentum shifts. Moving-average
crossovers follow trends but lag and whipsaw in ranges. Bollinger Bands show volatility around a
mean. ATR measures typical range and is useful for stop distance and position size. Supertrend is
an ATR-based trend filter. VWAP is the volume-weighted average price. No indicator is a signal
by itself: combine, test and include costs.

## Machine learning in trading, honestly
tags: ml, machine learning, ai, prediction, xgboost, lstm, overfitting, features
Markets are noisy and non-stationary, so ML models overfit easily and their edges decay.
Useful practice: predict something modest (regime, volatility, direction probability) rather than
price, engineer features without look-ahead, validate walk-forward, compare against a simple
baseline, and treat the model as one filter inside a rule-based strategy with risk controls.
"AI trading bot that makes money" claims are a red flag for scams.

## Scams to warn about
tags: scam, fraud, pump, signals, guaranteed, fake, ponzi, rug pull, phishing
Common traps: "guaranteed returns" bots, paid signal groups, pump-and-dumps, fake exchange or
support accounts, Ponzi-style "AI arbitrage" platforms, recovery scams targeting victims, and
requests for API keys with withdrawal rights. Teaching people to spot these builds trust:
legitimate tools never ask for withdrawal permission or promise returns.
