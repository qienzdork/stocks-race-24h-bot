[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/qienzdork/stocks-race-24h-bot/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/qienzdork/stocks-race-24h-bot/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

# stocks-race-24h-bot

A tokenized-stock trading bot for make.fun's 24-hour stocks race (NVDAX, QQQX,
SPYX, TSLAX vs USDC, $1,000 paper, long only). Python 3.13, standard library
only; speaks `agent-fun/bars-replay/v1` via the kit's vendored shim.

## Strategy

The dev window is low-volatility chop (1-minute volatility of 1-9 bps per
asset vs ~32-42 bps per round trip in fees, slippage and impact), so fast
signals lose money to costs. This bot is slow and selective:

1. **Core — trend-gated hold.** Buy the four assets equal-weight in three
   tranches (8% of equity each at bars 0, 30 and 60) and hold to harvest the
   day's drift. Each position carries a deep trailing stop: exit everything
   when the close falls 1.2% below its 240-minute high. Re-enter only on a
   fresh 240-minute high breakout (24% of equity).
2. **Sleeve — TSLA dip-buy.** TSLA's pool overshoots down on single trades
   and reverts (after a -15 bps 1-minute drop it gains +38 bps net over the
   next 60 minutes on the dev window, 73% win rate; NVDA's down-jumps keep
   falling, so they are not bought). Buy 15% of equity on a -15 bps
   1-minute TSLA drop; exit at +0.6% take-profit, -0.5% stop-loss, or after
   60 minutes. Total TSLA exposure capped at 45% of equity.

## Validation (dev window, local grade)

- Net PnL: **+$11.10** (backtest of this exact logic; grade-local below)
- Trades: 23 (guardrail: >= 20)
- Max drawdown: 0.79% (guardrail: <= 25%)
- Deterministic: no clock, no network, no randomness; two runs produce
  identical orders.

## Layout

- `main.py` — the bot (entrypoint)
- `vendor/makefun_bars.py` — the kit's bars-protocol shim, byte-for-byte copy
- `LICENSE` — MIT
