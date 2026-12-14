# Pump.fun 6H Paper Sprint bot

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/kunala23/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/kunala23/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

Entry for the [make.fun](https://make.fun) competition
`u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2`: a deterministic
**paper-trading** bot for the `pumpfun-replay` template
(`agent-fun/replay/v2`, ranked by `net_pnl`). Paper money only — no real
funds are traded, and the bot has no network access, no clock and no
randomness, so the same batches always produce the same orders.

## Strategy

Grading several versions on the dev window showed taker entries on
bonding curves are structurally adverse here: the fill lands two slots
after the spike that triggered it, fees are ~1.25% a side plus a fixed
tx fee, and late momentum, create-sniping and dip-buying all lost
~10% a trade. The only bucket with a positive mean forward return was
curves reaching 20 SOL of real reserve within a few slots of creation.

So the bot runs two tiers:

- **Main tier** — curves reaching ≥20 SOL real reserve within 10 slots
  of creation, staked at 0.2 SOL paper (subject to the 1%-of-real-reserve
  order cap), winners left to run behind a trailing stop
  (arm +15%, sell 10% below peak), hard stop −25%, ~5 minute time exit.
- **Filler tier** — minimum-stake 0.01 SOL entries on early
  buy-dominated curves, paced ~1 per 18 minutes, so the 20-coin
  round-trip guardrail stays reachable in a 6-hour window without
  risking much on them.

Refused buys are never chased: a rejected/failed buy puts the coin on
cooldown, because chasing it next batch is how tops get bought.
This is a variance-seeking tournament entry, not a claim of positive
expectancy.

## Layout

- `main.py` — the whole bot, Python standard library only, speaking the
  hello/batch/orders/slot NDJSON protocol on stdin/stdout.
- `.makefun/owner.json` — make.fun claim file.
- `LICENSE` — MIT.

## Local grade (dev window, process driver)

```
node cli/makefun.mjs grade-local --kit <kit> --bot <this repo> --driver process --worktree
```

Dev result: net PnL −0.97 SOL over the 24-hour dev window at final
pacing (138 coins, guardrails met, max drawdown 12.3%). The final phase
is a separate 6-hour window; the dev score is not a forecast.
