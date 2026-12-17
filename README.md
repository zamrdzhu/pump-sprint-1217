# Pump Sprint 1217 — selective momentum paper bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/zamrdzhu/pump-sprint-1217/rank.svg)](https://make.fun)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/zamrdzhu/pump-sprint-1217/reward.svg)](https://make.fun)

A deterministic paper-trading bot for make.fun's `pumpfun-replay` template
(`pumpfun-forward-6h`, ranked by `net_pnl`). Paper money only; no real funds.

## Strategy

- **Selective momentum entries.** Every bonding curve's recent tape is tracked.
  A curve is bought only after it has survived its launch minutes and then
  shows broad, accelerating buy pressure: net SOL inflow over a short window,
  several distinct buyers, price rising but not vertical, still near its
  window high, and no single wallet dominating the buys.
- **Pyramid into strength.** The first buy is small; size is added only while
  price rises and net inflow continues, up to a per-position cap and a total
  exposure cap. False starts stay cheap, runners get real size.
- **Layered exits.** Hard stop-loss, a trailing stop once in profit, a
  take-profit cap, a flow-fade exit when heavy net outflow starts, and a time
  limit so capital recycles into fresh setups.
- **Guardrail probes.** Tiny round trips on liquid curves keep the entry above
  the minimum bar (round trips of at least 0.01 SOL on at least 20 coins)
  without putting meaningful capital at risk.

Deterministic by construction: no clock, no randomness, no network, no I/O
beyond the harness protocol on stdin/stdout.

## Layout

- `main.py` — the bot (Python 3, standard library only).
- `vendor/makefun_bot.py` — vendored copy of the kit's Python SDK shim
  (`sdk/python/makefun_bot.py`), unmodified.
