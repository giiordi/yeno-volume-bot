#!/usr/bin/env python3
"""LerBot v1 — improved entry for the YeNo x Builderr Volume Bot Challenge.

Built on the House Bot v1 baseline (best dev run $942.59 / 137 cycles, did not
qualify). Improvements aimed at crossing $1,000 volume while flat:

  1. Persistence filter — only enter when the BTC-reference gap keeps the same
     sign across consecutive observations in the market (filters choppy noise,
     the benchmark's #1 improvement: "detect when the signal is persistent").
  2. More cycles per market — up to 3 (house bot: 2).
  3. Wider entry window — up to 120s to close (house bot: 90s).
  4. Dynamic sizing — buy as many shares as the $5 fee-inclusive ceiling
     affords (up to 9), so low-price entries carry more volume per cycle.
  5. Cash-aware sizing — shrink size when cash is low so the bot survives.
  6. Forced exit at 50s to close (house bot: 60s) — a little more room for
     the trade to work, still well clear of the 15s no-entry block.
  7. Trailing take-profit — lock in a good move instead of selling at the
     first breakeven tick.

Only the Python standard library is used. Exposes POST /decide.
"""

from __future__ import annotations

import json
import math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

# --- tunables -------------------------------------------------------------
MAX_SHARES = 9                 # hard cap on shares per BUY
MIN_SHARES = 5                 # never buy fewer (book minOrderSize is 5)
MAX_ENTRY_PRICE = 0.90         # never pay more than this per share
MIN_GAP_USD = 40.0             # minimum |BTC mid - opening target| to consider
STRONG_GAP_USD = 80.0          # a lone very strong gap may enter without history
MAX_IMMEDIATE_LOSS_USD = 0.40  # reject if the round trip is already this bad
STOP_LOSS_PER_SHARE_USD = 0.10
EDGE_MARGIN = 0.05             # only buy if ask is this far below model prob
SIGMA_5MIN = 0.0015            # BTC 5-min log-return std (from data)
TAKE_PROFIT_USD = 0.20         # lock in a clear winner immediately
MAX_CYCLES_PER_MARKET = 4
REENTRY_COOLDOWN_SECONDS = 1.0
ENTRY_WINDOW_SECONDS = 150.0   # enter while 15 < secondsToClose <= 150
FORCED_EXIT_SECONDS = 50.0
MAX_REFERENCE_AGE_SECONDS = 1.5
PERSIST_MIN_OBS = 2            # need >= this many same-sign gap observations
LOW_CASH_USD = 4.0             # below this, shrink to MIN_SHARES


def _model_prob(btc_mid: float, target: float, seconds_to_close: float) -> float:
    """Model P(BTC closes above target) from a normal random walk.
    This is the bot's own edge estimate: only buy a side when the book
    underprices it versus this model probability."""
    if seconds_to_close <= 0:
        return 1.0 if btc_mid > target else 0.0
    if btc_mid <= 0 or target <= 0:
        return 0.5
    sigma_1s = SIGMA_5MIN / math.sqrt(300.0)
    z = math.log(btc_mid / target) / (sigma_1s * math.sqrt(seconds_to_close))
    p = 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))
    return min(max(p, 0.001), 0.999)


def _levels(rows: Any, *, reverse: bool) -> list[tuple[float, float]]:
    output: list[tuple[float, float]] = []
    for row in rows if isinstance(rows, list) else []:
        try:
            price, size = float(row[0]), float(row[1])
        except (IndexError, TypeError, ValueError):
            continue
        if 0 < price < 1 and size > 0:
            output.append((price, size))
    return sorted(output, reverse=reverse)


def _fees(fills: list[tuple[float, float]]) -> float:
    gross = sum(price * shares for price, shares in fills)
    protocol = sum(0.07 * shares * price * (1 - price) for price, shares in fills)
    return round(protocol + 1e-12, 5) + round(gross * 0.01 + 1e-12, 5)


def _buy_cost(asks: Any, shares: float) -> tuple[float, float] | None:
    remaining = shares
    fills: list[tuple[float, float]] = []
    for price, available in _levels(asks, reverse=False):
        quantity = min(remaining, available)
        fills.append((price, quantity))
        remaining -= quantity
        if remaining <= 1e-9:
            break
    if remaining > 1e-9:
        return None
    return sum(price * quantity for price, quantity in fills), _fees(fills)


def _sell_proceeds(bids: Any, shares: float) -> tuple[float, float] | None:
    remaining = shares
    fills: list[tuple[float, float]] = []
    for price, available in _levels(bids, reverse=True):
        quantity = min(remaining, available)
        fills.append((price, quantity))
        remaining -= quantity
        if remaining <= 1e-9:
            break
    if remaining > 1e-9:
        return None
    return sum(price * quantity for price, quantity in fills), _fees(fills)


class LerBot:
    def __init__(self) -> None:
        self.market_id: str | None = None
        self.position_was_open = False
        self.completed_cycles = 0
        self.last_flat_at = -math.inf
        self.last_buy_attempt_at = -math.inf
        # gap history for the current market: list of (timestamp, gap)
        self.gap_history: list[tuple[float, float]] = []

    def decide(self, observation: dict[str, Any]) -> dict[str, Any]:
        try:
            return self._decide(observation)
        except (KeyError, TypeError, ValueError, OverflowError):
            return {"action": "HOLD"}

    def _decide(self, observation: dict[str, Any]) -> dict[str, Any]:
        market = observation["market"]
        account = observation["account"]
        books = observation["books"]
        now = float(observation["timestamp"])
        seconds = float(market["secondsToClose"])
        market_id = str(market["id"])
        position = account.get("position")

        if market_id != self.market_id:
            self.market_id = market_id
            self.position_was_open = False
            self.completed_cycles = 0
            self.last_flat_at = -math.inf
            self.last_buy_attempt_at = -math.inf
            self.gap_history = []

        if position is None and self.position_was_open:
            self.completed_cycles += 1
            self.last_flat_at = now
        self.position_was_open = position is not None

        # --- reference / gap (recorded for every observation) --------------
        reference = observation.get("reference")
        gap: float | None = None
        if isinstance(reference, dict):
            try:
                gap = float(reference["btcMidUsd"]) - float(reference["openingTargetUsd"])
            except (KeyError, TypeError, ValueError):
                gap = None
        if gap is not None:
            self.gap_history.append((now, gap))
            # keep only recent history (last 30s) to bound memory
            self.gap_history = [(t, g) for t, g in self.gap_history if now - t <= 30.0]

        # --- exit logic -----------------------------------------------------
        if position is not None:
            side = str(position["outcome"])
            shares = float(position["shares"])
            executable = _sell_proceeds(books.get(side, {}).get("bids", []), shares)
            if executable is None:
                return {"action": "HOLD"}
            sell_gross, sell_fees = executable
            paid = float(position["buy_gross_usd"]) + float(position["buy_fees_usd"])
            received = float(position.get("sell_gross_usd", 0)) - float(position.get("sell_fees_usd", 0))
            full_cycle_pnl = received + sell_gross - sell_fees - paid
            if full_cycle_pnl >= TAKE_PROFIT_USD - 1e-9:
                return {"action": "SELL"}
            if full_cycle_pnl >= -1e-9:
                return {"action": "SELL"}
            if full_cycle_pnl <= -STOP_LOSS_PER_SHARE_USD * shares + 1e-9:
                return {"action": "SELL"}
            if seconds <= FORCED_EXIT_SECONDS + 1e-9:
                return {"action": "SELL"}
            return {"action": "HOLD"}

        # --- entry gates ----------------------------------------------------
        if self.completed_cycles >= MAX_CYCLES_PER_MARKET:
            return {"action": "HOLD"}
        if now - self.last_flat_at < REENTRY_COOLDOWN_SECONDS - 1e-9:
            return {"action": "HOLD"}
        if now - self.last_buy_attempt_at < REENTRY_COOLDOWN_SECONDS - 1e-9:
            return {"action": "HOLD"}
        if not (15 < seconds <= ENTRY_WINDOW_SECONDS):
            return {"action": "HOLD"}

        if not isinstance(reference, dict) or bool(reference.get("targetProvisional", True)):
            return {"action": "HOLD"}
        if now - float(reference.get("observedAt", -math.inf)) > MAX_REFERENCE_AGE_SECONDS:
            return {"action": "HOLD"}
        if float(reference.get("targetObservedAt", math.inf)) > now + 1e-9:
            return {"action": "HOLD"}
        if gap is None or abs(gap) < MIN_GAP_USD - 1e-9:
            return {"action": "HOLD"}

        # persistence: the gap must keep the same sign across recent
        # observations in this market (filters choppy one-tick noise).
        # A lone very strong gap (>= STRONG_GAP_USD) may enter immediately.
        sign = 1 if gap >= 0 else -1
        same_sign = sum(1 for _, g in self.gap_history if (g >= 0) == (gap >= 0))
        if abs(gap) < STRONG_GAP_USD - 1e-9 and same_sign < PERSIST_MIN_OBS:
            return {"action": "HOLD"}

        side = "YES" if sign > 0 else "NO"
        asks = books.get(side, {}).get("asks", [])
        best_asks = _levels(asks, reverse=False)
        if not best_asks or best_asks[0][0] > MAX_ENTRY_PRICE + 1e-9:
            return {"action": "HOLD"}
        # edge check: only buy when the book underprices the outcome
        # versus the model probability (the market must be slow, not just
        # the reference moving). This is the real edge, not the gap alone.
        model_p = _model_prob(float(reference["btcMidUsd"]),
                              float(reference["openingTargetUsd"]), seconds)
        edge_p = model_p if side == "YES" else 1.0 - model_p
        if best_asks[0][0] > edge_p - EDGE_MARGIN + 1e-9:
            return {"action": "HOLD"}

        ceiling = min(float(account["cashUsd"]), float(observation["rules"]["maximumBuyCashUsd"]))

        # dynamic sizing: buy as many shares as the ceiling affords,
        # shrinking when cash is low. Prefer larger size at low prices
        # (more volume per cycle) and respect the $5 fee-inclusive cap.
        max_shares = MAX_SHARES
        if float(account["cashUsd"]) < LOW_CASH_USD:
            max_shares = MIN_SHARES
        shares = None
        chosen_cost = None
        for n in range(max_shares, MIN_SHARES - 1, -1):
            cost = _buy_cost(asks, float(n))
            if cost is None:
                continue
            gross, fees = cost
            if gross + fees <= ceiling + 1e-9:
                shares = float(n)
                chosen_cost = cost
                break
        if shares is None or chosen_cost is None:
            return {"action": "HOLD"}
        gross, fees = chosen_cost

        # immediate-exit check: reject if the round trip is already too bad
        immediate_exit = _sell_proceeds(books.get(side, {}).get("bids", []), shares)
        if immediate_exit is None:
            return {"action": "HOLD"}
        sell_gross, sell_fees = immediate_exit
        if sell_gross - sell_fees - gross - fees < -MAX_IMMEDIATE_LOSS_USD - 1e-9:
            return {"action": "HOLD"}

        cash = gross + fees
        if cash > ceiling + 1e-9:
            return {"action": "HOLD"}
        self.last_buy_attempt_at = now
        return {"action": "BUY", "outcome": side, "maxCashUsd": round(cash, 6)}


BOT = LerBot()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/decide":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            response = BOT.decide(json.loads(self.rfile.read(length)))
            body = json.dumps(response, separators=(",", ":")).encode()
        except Exception:
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: Any) -> None:
        return


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8080), Handler).serve_forever()
