# Shark Exchange — SOL/INR Index Cross bot

An automated futures bot for **Shark Exchange** (`SOLINR`, INR-margined
perpetual) implementing the Index Cross strategy from
`copy stetegy/index-cross-bot-skill.md`, calibrated with the exported settings in
`copy stetegy/qwantonomous-index-cross-NIFTY-2026-11-25T11-52-38.073331.json`.

Paper trading is the default. Real orders require `--live`.

---

## 1. What the strategy does

A **Base Line** forms automatically from the price series. Price crossing
`base × (1 ± offset%)` opens a position; returning to the Base Line closes it.
While a position is open the line trails the favourable extreme, so the exit
ratchets with the market.

```
        base × (1 + offset%) ──break up──►  LONG  (CALL)
        ─────────  Base Line (trails)  ──return──►  EXIT
        base × (1 − offset%) ──break down──►  SHORT (PUT)
```

## 2. Layout

| File | Responsibility |
|---|---|
| `sharkbot/engine.py` | Pure strategy engine — `on_tick(price, now) -> Decision`. No I/O. |
| `sharkbot/signing.py` | HMAC-SHA256 signing (query string for GET, compact JSON for bodies). |
| `sharkbot/client.py` | Signed REST client, rate limiting, **exchange-clock correction**. |
| `sharkbot/broker.py` | Order routing, position handling, contract-rules sizing. |
| `sharkbot/paper.py` | Dry-run broker used by default. |
| `sharkbot/feed.py` | Last-price feed from `/v1/market/ticker24Hr/{pair}`. |
| `sharkbot/guards.py` | Safety layer: freeze watchdog, outage reconcile, adverse stop, target ladder, session window. |
| `sharkbot/orchestrator.py` | Wiring: feed → engine → guards → broker, plus state persistence. |
| `sharkbot/state.py` | Durable state (atomic write, corrupt file moved to `.bak`). |
| `tests/` | 111 unit tests, no network needed. |

## 3. Configuration

Copy `.env.example` to `.env` and fill in the real values:

```
EXCHANGE_URL=https://sharkexchange.in/
API_KEY=...
SECRET_KEY=...
```

Optional overrides (defaults shown):

```
SYMBOL=SOLINR                 MARGIN_ASSET=INR
LEVERAGE=20                   MARGIN_MODE=ISOLATED
MARGIN_PER_TRADE_INR=100      FIXED_QUANTITY=
POLL_INTERVAL_S=1.2           TRADING_WINDOW=09:15:00-15:30:00
INDEX_CROSS_OFFSET_PCT=0.005  INDEX_CROSS_TRAIL_PCT=0.05
INDEX_CROSS_BOTTOM_TRAIL_PCT=0.05
INDEX_CROSS_ENTRY_ZONE_PCT=0.01
INDEX_CROSS_ENTRY_ZONE_TIMEOUT_SECONDS=5
INDEX_CROSS_SEED_TICKS=1      INDEX_CROSS_SIDE_MODE=both
STRATEGY_DELAY_ICX_ENTRY_MS=100   STRATEGY_DELAY_ICX_EXIT_MS=100
INDEX_CROSS_TARGET_LADDER_ENABLED=true
INDEX_CROSS_TARGET_LADDER_STEP=200
INDEX_CROSS_TARGET_LADDER_MAX_GAP_ENABLED=true
INDEX_CROSS_TARGET_LADDER_MAX_GAP=400
INDEX_CROSS_TARGET_LADDER_SEED_TICKS=3
ADVERSE_STOP_ENABLED=false    ADVERSE_STOP_PCT=10
AUTO_ROUNDS_ENABLED=false     AUTO_ROUNDS_MODE=either
AUTO_ROUNDS_SECONDS=0         AUTO_ROUNDS_PROFIT_INR=0
AUTO_ROUNDS_PAUSE_SECONDS=0   AUTO_ROUNDS_START_AT=
LIVE=false
```

### Auto rounds — periodic start / stop

`AUTO_ROUNDS_ENABLED=true` makes the bot trade in **rounds**: one round runs
until the limit you set is reached, then every position is squared off, the bot
rests for the pause, and the next round starts again with a fresh Base Line.

- `AUTO_ROUNDS_MODE` — `time` (only the clock ends a round), `profit` (only the
  profit target does), or `either` (whichever comes first, the default).
- `AUTO_ROUNDS_SECONDS` — how long one round may trade.
- `AUTO_ROUNDS_PROFIT_INR` — how much money the round must GAIN to end. It is
  measured from the money in hand when the round started, so an earlier loss
  never makes the target unreachable and banked profit is never counted twice.
- `AUTO_ROUNDS_PAUSE_SECONDS` — how long to stay flat between rounds.
- `AUTO_ROUNDS_START_AT` — `HH:MM` the **very first** round waits for, so a
  session can be scheduled to begin at a particular time. Leave it empty to
  start as soon as the bot does. A time that has already passed today starts
  the first round immediately (it never idles for a whole day), and later
  rounds are chained by the pause above — this is a start gate, not a daily
  timer.

Switching it on needs at least one usable limit; a round with no limit would
never stop, so that combination is refused. The dashboard's **Auto rounds**
panel edits all five values live, and the current round, its time left and this
round's profit are shown on the main page.

`EXCHANGE_URL` points at the website; the bot uses
`https://api.sharkexchange.in` for the API unless `API_BASE_URL` is set.

### Target ladder and max gap

The ladder rules are the reference Index Cross implementation's, rule for rule:

- **Next rung = money in hand + step.** Every rung is armed from the PnL
  actually banked (realised + unrealised), so each rung has to earn a fresh
  step and a rung can never already be beaten. A losing cycle is armed the same
  way — the old "recover the whole loss first" rung is gone.
- **Max gap is a CEILING measured from the money in hand**, not an absolute
  number: the rung is pulled down to at most `money in hand + max gap`, and it
  is re-checked on every price poll before the trigger is compared. It only
  ever moves the rung DOWN, so it shortens a runaway target and can never make
  one fire earlier than the step alone would. A blank or `0` amount is
  "not configured" (a no-op), and the switch is independent of the ladder's own.

Example: PnL `-266.50` with a `500` max gap gives `Next 233.50` — not `500`
(an absolute cap) and not `1491` (a rung frozen at an old high).

The dashboard's **Target ladder settings** panel edits all five values live
(`enabled`, `step`, `max_gap_enabled`, `max_gap`, `seed_ticks`) and persists
them to the state file, so the next start keeps them.

The dashboard Settings can also change the traded pair (`symbol`) from the
listed contracts — it binds at the next start, so pick it while the bot is
stopped.

## 4. Commands

```
python -m sharkbot check        # read-only pre-flight: rules, price, sizing, wallet
python -m sharkbot run          # PAPER trading (no orders are sent)
python -m sharkbot run --live   # REAL orders
python -m sharkbot ui           # web dashboard at http://127.0.0.1:8777/
python -m sharkbot status       # saved state + open position
python -m sharkbot close-all    # square off (asks y/N)
python -m unittest discover -s tests -t .   # the test suite
```

Hold `Ctrl+C` once to stop: state is saved, the exit is graceful, and an open
position is reported rather than silently abandoned.

The dashboard's **Stop** button is the one that closes the book first: it squares
off **every** open position (all pairs, including legs the bot did not open),
waits for the account to read flat, and only then stops the bot. If a close is
rejected it retries a few times and then says plainly that a position is still
open — it never reports a clean square-off it could not achieve. `Ctrl+C` keeps
the older behaviour (stop and report), so an interrupt can never surprise-close
a live leg.

## 4a. Web dashboard

```
python -m sharkbot ui                # open the page, press Start (never auto-runs)
python -m sharkbot ui --port 9000    # another port
python -m sharkbot ui --live         # start in LIVE mode (real orders)
```

Then open **http://127.0.0.1:8777/**. The page shows the live price, the
Base Line with both breakout levels, the open position, realised/unrealised
P&L, the target-ladder rung, guard flags and the activity log, refreshing every
1.5 s. Buttons: **Start** (asks paper or live), **Stop**, **Square off**.

How it is wired, and why it is safe:

- The dashboard never calls the exchange for display. Every read comes from a
  snapshot of the bot's own memory, so refreshing the page cannot race a trade,
  and no API rate limit is consumed by the UI.
- Start/stop/square-off are **queued onto the bot's own thread** and picked up
  on the next tick. All order traffic stays on one thread.
- The server binds to **127.0.0.1 only** — the process can place real orders, so
  it is not reachable from your network.
- Actions must carry an `X-Sharkbot: 1` header. A browser will not attach a
  custom header to a cross-site form post, so another web page open in your
  browser cannot start or stop the bot.

Stopping the dashboard (Ctrl+C) stops the bot thread too and saves state.

### Strategy inputs (editable from the page)

The **Strategy inputs** panel lets you change the values that decide where the
line sits and how it trails, without editing `.env` or restarting:

- **Breakout distance** (`offset_pct`) — how far price must move past the Base
  Line to enter. Upper level = `base × (1 + d)`, lower = `base × (1 − d)`.
- **Trailing distance** (`trail_pct`) — how far the Base Line follows the best
  price while in a trade. The line sits `breakout + trailing` away from it.
- **Bottom trail** (`bottom_trail_pct`) — how close the line may sit to the
  adverse extreme while a position is open: never more than this far from the
  lowest (LONG) / highest (SHORT) price of the trade. When flat the line
  freezes. `0` switches it off.
- **Seed ticks** (`seed_ticks`) — distinct prices needed before the line forms.

Type a value and press **Apply inputs**; the live line uses the new numbers from
the next tick. Each field shows its allowed range, and a value outside it is
refused with a plain message (for example "Breakout distance must be at least
0.0001 %, got -5") while the engine keeps running on the old value — the
replacement parameter set is validated in full before it is swapped in, so a bad
entry can never leave the bot half-tuned.

Applied values are written to the state file, so a restart keeps them. The
process environment (`.env`) remains the starting default; a saved value wins
over it.


## 5. Exchange facts this bot is built on

Verified against the live API and `docs/shark-api.md`:

- Base URL `https://api.sharkexchange.in`; `SOLINR` is a PERPETUAL contract
  quoted in INR, `pricePrecision=0`, `quantityPrecision=2`, market
  `minQty=0.01`, `maxQty=1500`, `MIN_NOTIONAL=554.9325 INR`, `maxLeverage=100`.
- Auth headers are `api-key` + `signature`; the signature is HMAC-SHA256 hex of
  the query string (GET) or the compact JSON body (POST/PATCH/PUT/DELETE).
- `/v1/exchange/exchangeInfo` is public and **rejects** a `timestamp` parameter.
- The API validates the request `timestamp` against **its own** clock (error
  4008 "Timestamp older than 5 seconds"). This bot measures the offset from the
  HTTP `Date` header and corrects every timestamp, so a drifting machine clock
  cannot silently block trading.
- The exchange refuses a second position on the same pair (3014) and a second
  open order (3013), so the bot closes before it opens.
- Rate limits honoured: 20/s for place-order, 30/min for deletes, 60/min otherwise.

## 6. Safety behaviour

- **Outage:** a feed gap ≥ 3 s arms an outage; after 15 s without a price the bot
  halts decisions and leaves the position untouched. When the feed returns it
  reads the broker position book and only resets the engine if the book is
  readable (`null` is unknown, never flat).
- **Frozen price:** no change for `PRICE_FREEZE_S` (default 60 s) squares off.
- **Suppression:** while a square-off is in flight the engine banks no watermark,
  so the line cannot drift down under a live leg.
- **Exits always fire.** The session window gates entries only.
- **Sizing** never exceeds the wallet: if the configured margin is larger than
  the available balance, the order is sized down and the reason is logged; if it
  would fall under the exchange's minimum notional, the order is refused with
  the exact margin required.

## 7. Before going live

1. Run `python -m sharkbot check` and confirm the sizing and wallet lines.
2. Run `python -m sharkbot run` (paper) for a while and read `state/bot.log`.
3. Fund the futures wallet above the minimum margin shown by `check`.
4. Only then `python -m sharkbot run --live`.

Futures trading with leverage can lose more than the margin posted. This bot
implements a documented strategy; it is not financial advice.
