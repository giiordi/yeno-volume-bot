# LerBot v1 — YeNo x Builderr Volume Bot Challenge

A Python paper trading bot for the YeNo x Builderr Volume Bot Challenge.
It exposes `POST /decide` and returns `HOLD`, `BUY`, or `SELL`.

## Strategy

Built on the House Bot v1 baseline. Improvements:

1. **Model-probability edge check** — the bot estimates P(BTC closes above
   the opening target) from a normal random-walk model (BTC 5-min
   log-return sigma = 0.15%) and only buys a side when the book's ask is
   at least 5 cents below that model probability. This is the real edge:
   it buys only when the market underprices the outcome, not merely when
   the BTC reference moved.
2. **Persistence filter** — the BTC-reference gap must keep the same sign
   across consecutive observations in the market (filters choppy noise).
   A lone very strong gap (>= $80) may enter immediately.
3. **More cycles per market** — up to 4 (house bot: 2).
4. **Wider entry window** — up to 150 s to close (house bot: 90 s).
5. **Dynamic sizing** — buys as many shares as the $5 fee-inclusive
   ceiling affords (up to 9), shrinking when cash is low.
6. **Trailing take-profit** — locks in a clear winner (+$0.20) immediately.

## Rules honoured

- Starts with $10; never spends more than $5 cash on any BUY (fees included).
- At most one position or pending BUY at a time.
- BTC five-minute Up/Down markets only.
- New entries blocked inside the final 15 s; forced exit at 50 s to close.
- Deterministic and reproducible from this commit.

## Run

```bash
python3 yeno-lerbot-v1.py        # listens on http://127.0.0.1:8080/decide
python3 yeno-smoke-test.py       # expect {"contractSmokePassed": true}
```

Only the Python standard library is used.

## Local backtest (own harness, real BTC 1-min data)

A replay harness (`backtest.py`, not submitted) simulated the evaluator on
30 h of real BTC 1-minute data (Coinbase) with a slow-updating order book,
the published fee model (0.07 x shares x price x (1-price) + 1% overlay),
and 250 ms execution latency. Results over two independent 24 h windows:

| window | volume | ending cash | cycles | qualified |
|--------|--------|-------------|--------|-----------|
| 1      | $901   | $3.97       | 115    | no        |
| 2      | $1,007 | $4.43       | 127    | **yes** (crossed at 21.7 h) |

For comparison, the House Bot v1 scored $369 / $329 on the same harness.
The backtest is an approximation, not the official score.
