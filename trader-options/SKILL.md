---
name: trader-options
description: >-
  Options Picker. Turns a stock setup into a call (the stock should go up)
  or a put (down) and sizes it by the premium, because the premium is the
  most a bought option can lose. Reads the option chain Claude saves from
  Alpaca's get_option_chain (read only), keeps contracts that pass your
  filters (no same-day expiry, delta 0.35 to 0.75, spread under 10%, open
  interest), picks the nearest expiry with the delta closest to 0.55,
  estimates the option's value at the stock's stop and target, then writes
  ONE limit order to trader/orders.json in the shape of Alpaca's
  place_option_order (buy to open). Buying calls and puts only: no selling
  to open, no spreads. Options are off until the user turns on
  "allow_options". Nothing is placed. Use when the user says "options",
  "buy a call", "buy a put", "calls on TSLA", "trade it with options",
  "which strike", "which expiry", "options chain", or after /trader-exit
  writes a plan and they want an option instead of shares.
argument-hint: "[SYMBOL] [--put --entry X --stop Y --target Z]"
---

# trader-options

The Options Picker swaps shares for a call or a put on the same setup. A
bought option has a hard floor: the most it can lose is what you paid for
it. So this skill sizes by that number, the whole premium, against your
`max_loss_per_trade_usd`. It writes a proposal only. trader-risk checks it,
trader-broker asks the user yes or no. Options can and often do go to zero,
and most day traders lose money with or without them. Education and
tooling, not financial advice.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/options.py" pick --write                 # a call for trader/plan.json
python3 "${CLAUDE_SKILL_DIR}/options.py" pick TSLA --put --entry 360 --stop 364 --target 352 --write
python3 "${CLAUDE_SKILL_DIR}/options.py" pick --limit mid --write     # limit at the mid instead of the ask
python3 "${CLAUDE_SKILL_DIR}/options.py" size --write                 # contracts -> trader/orders.json
```

`--now "2026-10-19 10:15"` pins the clock (New York time).

## Before the first options trade

Say this to the user in plain words, once, before turning anything on:

- One contract is 100 shares. A quote of 5.65 costs $565.
- The whole premium can be lost, and fast: an option loses value every day
  (time decay) and when the market calms down (implied volatility falls),
  even if the stock does not move.
- With the default `max_loss_per_trade_usd` of $50, most contracts on most
  stocks are too expensive: this skill will say no. That is the rule working.
- Only the user turns options on: `"allow_options": true` in
  `trader/config.json`. Never switch it yourself. Keep `"paper": true`.
- Alpaca: options need an options trading level on the account (paper
  accounts have one by default; check `get_account_info`, read only).

## What it reads and writes

| file | what |
| --- | --- |
| `trader/config.json` | `allow_options`, the `option_*` filters, the budget and max loss |
| `trader/plan.json` | the stock plan from trader-exit (calls) |
| `trader/options/chain-SYMBOL.json` | Alpaca's `get_option_chain` answer, saved as it is |
| `trader/options/plan.json` | the chosen contract, its quote, the estimates (`pick --write`) |
| `trader/portfolio.json` | optional: its cash caps the size |
| `trader/orders.json` | the one proposed option order (`size --write`) |

## Step 1: save the chain (read only)

Alpaca's MCP server (Setup A in trader-broker) has an `options-data`
toolset. Add it to `ALPACA_TOOLSETS` (`account,trading,stock-data,options-data,assets`).
Call `get_option_chain` for the stock, narrowed so the answer stays small:
`type` call (or put), `expiration_date_gte` today, `expiration_date_lte`
two weeks out, `strike_price_gte` / `strike_price_lte` about 5% either side
of the price. Save the answer, unchanged, to `trader/options/chain-TSLA.json`.
For open interest, also call `get_option_contracts` (same filters) and save it
under `"option_contracts"` in the same file, or pass it with `--contracts`.

Free Alpaca accounts get the `indicative` options feed: quotes are delayed
and modified. Say so, and check the live quote in the Alpaca app before the
user says yes.

## Step 2: pick the contract

```bash
python3 "${CLAUDE_SKILL_DIR}/options.py" pick --write
```

A long plan (stop under the entry) gets a call. A put needs a bearish plan
the user gives: `--put --entry X --stop Y --target Z` with the stop ABOVE the
entry and the target BELOW it (trader-exit plans longs only). It keeps the
contracts that pass every filter, then takes the nearest expiry (cheapest,
so the smallest loss, for a trade that is out by the close) and in it the
delta closest to `option_target_delta`.

| filter | default | why |
| --- | --- | --- |
| `option_min_dte` | 1 | no same-day (0DTE) options: they can go to zero in minutes |
| `option_max_dte` | 14 | a day trade does not need months of time value |
| `option_min_delta` / `option_max_delta` | 0.35 / 0.75 | under 0.35 is a lottery ticket |
| `option_target_delta` | 0.55 | about at the money: moves with the stock |
| `option_max_spread_pct` | 10 | a wide spread is a loss the moment you buy |
| `option_min_open_interest` | 100 | thin contracts are hard to sell |
| `option_min_bid` | 0.05 | no zero bids |

It shows the contract, the bid and ask, the cost of one contract, the
breakeven at expiry, and a rough value at the stock's stop and target (delta
and gamma only: time decay and a drop in implied volatility make both worse).
No contract passing is a plain "no plan": say why in one line.

## Step 3: size it

```bash
python3 "${CLAUDE_SKILL_DIR}/options.py" size --write
```

Whole contracts, the smallest of four limits, each in dollars of premium:
max loss (`max_loss_per_trade_usd`, because all of it can be lost), position
cap, max order, and cash after the buffer. The order is always a **limit**
order (the ask by default), `buy_to_open`, good for the day. It refuses when
options are off, one contract costs more than the max loss, the stock plan's
reward:risk is under `min_reward_risk`, or the plan is from another day.

## Step 4: the exit

The broker holds no stop or target for an option. The exit follows the
STOCK:

- Calls: `alerts.py add --from-plan` (trader-alerts) rings on the stock's stop,
  target and the flat-by time.
- Puts: `alerts.py add --symbol TSLA --above 364` (the stop) and
  `alerts.py add --symbol TSLA --below 352` (the target), plus
  `alerts.py add --at 15:55 --before-close`.
- When one rings: `ticket.py flatten --symbol TSLA261021C00365000` (add
  `--limit` at the bid if the spread is wide), then trader-risk and the
  user's yes, then `place_option_order`.

Be flat by `flat_by`. An option held overnight can open far lower, and one
held into expiry can be exercised or expire worthless.

## Example (synthetic quotes)

The reel's TSLA plan (entry 364.18, stop 358.32, target 370.04), with
`allow_options` true and a $600 max loss, on a made-up chain:

```
Best of 16: TSLA Oct 21 2026 365 call (TSLA261021C00365000)
  bid 5.48 / ask 5.65, spread 3.0%, delta 0.49, 2 days to expiry, IV 55%, open interest 1500
  limit 5.65 (ask): one contract costs $565, and that is the most it can lose
  if TSLA hits the stop 358.32: about 3.17 a share; at the target 370.04: about 8.89
  breakeven at expiry: TSLA above 370.65

Size: 1 contract = $565. Max loss: $565, the whole premium, if the option ends worthless.
Proposed order (place_option_order arguments, nothing has been placed):
  buy to open 1 TSLA261021C00365000, limit 5.65, day
```

## What it never does

- Never fetches data or places an order. It reads files and does arithmetic.
- Never sells an option to open, never writes a spread, never uses margin.
- Never writes a market order to open an option.
- Never turns on `allow_options` or turns off `paper`. The user does that.

## Safety

- Education and tooling, not financial advice. An option can lose 100% of what you pay.
- Paper trading by default (`"paper": true`). Options are off by default (`"allow_options": false`).
- Nothing in this pack places an order except trader-broker, and only when trader-risk passed that exact
  order today, the user typed an explicit yes for that one order in the chat, and the user clicked
  Allow once on Claude's own card for `place_option_order` (set it to "Needs approval", never "Always allow").
