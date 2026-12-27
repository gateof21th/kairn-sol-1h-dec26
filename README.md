[![make.fun · u-bryanphan-solana-1h-bar-paper-00ada55c](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-00ada55c)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/gateof21th/kairn-sol-1h-dec26/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-00ada55c)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/gateof21th/kairn-sol-1h-dec26/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-00ada55c?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-00ada55c)

# kairn-sol-1h-dec26

A defensive paper-trading bot for make.fun's Solana 1H Bar Paper Sprint
(`bars-replay/v1`, 72 hourly bars, long-only, ranked by net PnL against a
buy-and-hold baseline). Cash is the default state; a symbol has to earn
its way into the portfolio.

## Strategy

Every six bars the bot ranks the seven-symbol universe (FARTCOIN,
JITOSOL, POPCAT, RAY, SOL, WETH, WIF) by risk-adjusted relative strength:
12-hour return versus the universe median, plus half the 6-hour return,
divided by realised hourly volatility. Three gates then decide whether
anything is bought at all:

- **Trend gate** — the close must sit at or above its EMA and the price
  path must be reasonably efficient (Kaufman efficiency ratio at least
  0.35), so one vertical spike in a choppy tape is not chased.
- **Regime gate** — if the median symbol and SOL are both falling hard,
  exposure is cut to a quarter or to zero. In a broad Solana sell-off the
  best long-only trade is usually no trade.
- **Volatility gate** — total exposure scales down as median volatility
  rises, and each name is sized inversely to its own volatility.

Hard caps: at most three names, at most 22% of equity in one name, at
most 45% invested overall, a 7% per-position stop (with a two-rebalance
cooldown before a stopped-out name can return), and an equity drawdown
brake that halves exposure at −8% from peak and goes to cash at −12% —
well inside the competition's 25% maximum-drawdown guardrail. Weights
only trade when they drift more than 5% of equity from target, keeping
the 15 bps per-side friction from eating the edge. If the gates keep the
bot in cash deep into the window, a small fallback takes two 8% positions
in the strongest names so the minimum-trades guardrail is still met.

The bot is deterministic (no clock, randomness, network, or environment
reads) and implements the `agent-fun/bars-replay/v1` line protocol
directly in a single dependency-free Python file: hello / batch / done
in on stdin, one reply line per batch out on stdout.

On the kit's frozen dev window (136 hourly bars) this bot finished at
−468.22 USDC net PnL with 32 trades and 5.1% maximum drawdown, versus
−869.34 USDC and 10.9% drawdown for the kit's buy-and-hold baseline on
the same window — the defence, not raw exposure, is the point.

## Run it

```sh
python3 main.py        # speaks bars-replay/v1 on stdin/stdout
python3 test_main.py   # synthetic-bar tests: flat, gap, first bars, crash, stops
```

With the competition kit, grade it on the dev window:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver process
```
