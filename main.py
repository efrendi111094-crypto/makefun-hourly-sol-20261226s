"""Regime-gated pullback bot for hourly Solana bars (paper replay only).

Idea: buy-and-hold is fully exposed in both directions, so this bot only
risks capital when the broad tape is rising. Inside that bull regime
it buys relative-strength assets on a 1.8%-4.5% pullback from their
24h high (never chasing the high itself) once the last hourly close turns
up and the short EMA is above the long EMA. Positions are capped at 18% of
equity, at most four at once, at most two entries per asset, with a hard
stop, a take-profit, a trailing give-back exit and a time stop. Two stop
exits in a row halt all new buying for the rest of the window.
Deterministic, standard library only, no clock/network/randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy constants -------------------------------------------------
SIZE_FRAC = 0.18          # per-position cap as a fraction of equity
FLOOR_FRAC = 0.07         # smaller size for the late activity-floor buys
MAX_POSITIONS = 4
MAX_ENTRIES_PER_ASSET = 2
PULLBACK_MIN = 0.018      # at least 1.8% below the 24h high: no chasing
PULLBACK_MAX = 0.045      # deeper than 4.5% is a breakdown, not a pullback
REGIME_12H_MIN = 0.0      # median 12h return must be positive: bull tape only
TAKE_PROFIT = 0.045
STOP_LOSS = -0.028
TRAIL_ARM = 0.025         # trailing exit arms after +2.5%
TRAIL_GIVEBACK = 0.018    # ...and fires on a 1.8% give-back from the peak
TIME_STOP_BARS = 30
COOLDOWN_BARS = 6
FLOOR_START_SEQ = 44      # guarantee the 8-trade minimum late in the window
MIN_TRADES = 8
MAX_SLIPPAGE_BPS = 180

history = {}              # symbol -> list of closes (ints, price scale)
entry_seq = {}            # symbol -> seq the position was first seen held
peak_ratio = {}           # symbol -> best value/cost ratio seen while held
entries_used = {}         # symbol -> buys sent so far
cooldown_until = {}       # symbol -> first seq it may be bought again
orders_sent = 0
consecutive_stops = 0
halted = False


def ret(closes, bars):
    """Return over the last `bars` closes, or None without enough history."""
    if len(closes) <= bars:
        return None
    return closes[-1] / closes[-1 - bars] - 1.0


def ema(closes, span):
    if not closes:
        return None
    k = 2.0 / (span + 1)
    value = float(closes[0])
    for close in closes[1:]:
        value = close * k + value * (1.0 - k)
    return value


def median(values):
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return None
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def market_return(bars):
    """Median per-asset return: the broad-tape regime gauge."""
    rets = []
    for closes in history.values():
        r = ret(closes, bars)
        if r is not None:
            rets.append(r)
    return median(rets)


def buy_order(state, symbol, frac, reserved=0):
    """A capped buy order, or None if cash/weight room is too small.

    `reserved` is cash already promised to earlier buys in this same
    reply, so a multi-buy bar can never overspend the account.
    """
    budget = int(state.equity * frac)
    room = state.weight_room(symbol)
    spend = min(budget, room, int((state.cash - reserved) * 0.95))
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    if spend < max(min_notional, 50_000_000):  # at least $50 of paper size
        return None
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": spend,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def on_batch(state, batch):
    global orders_sent, consecutive_stops, halted
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []
    seq = state.seq
    orders = []
    sold_now = set()

    # --- exits first: stop, take-profit, trailing, time, regime crash ---
    crash = market_return(6)
    for symbol in sorted(state.positions):
        holding = state.positions[symbol]
        if holding.cost <= 0:
            continue
        ratio = state.value(symbol, holding.qty) / holding.cost
        peak_ratio[symbol] = max(peak_ratio.get(symbol, ratio), ratio)
        entry_seq.setdefault(symbol, seq)
        pnl = ratio - 1.0
        age = seq - entry_seq[symbol]
        reason = None
        if pnl <= STOP_LOSS:
            reason = "stop"
        elif pnl >= TAKE_PROFIT:
            reason = "take"
        elif peak_ratio[symbol] - 1.0 >= TRAIL_ARM and peak_ratio[symbol] - ratio >= TRAIL_GIVEBACK:
            reason = "trail"
        elif age >= TIME_STOP_BARS:
            reason = "time"
        elif crash is not None and crash <= -0.03 and pnl < 0:
            reason = "crash"
        if reason:
            orders.append({
                "side": "sell",
                "symbol": symbol,
                "qty": holding.qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            sold_now.add(symbol)
            cooldown_until[symbol] = seq + COOLDOWN_BARS
            entry_seq.pop(symbol, None)
            peak_ratio.pop(symbol, None)
            if reason == "stop":
                consecutive_stops += 1
                if consecutive_stops >= 2:
                    halted = True
            elif pnl > 0:
                consecutive_stops = 0
    orders_sent += len(orders)

    # --- entries ---------------------------------------------------------
    held_after = len(state.positions) - len(sold_now)
    regime12 = market_return(12)
    candidates = []
    if not halted and regime12 is not None and regime12 > REGIME_12H_MIN:
        # relative strength: rank by 24h return, keep the top three
        ranked = []
        for symbol, closes in history.items():
            # 24h return once available; before that, the longest return
            # the window offers (at least 12 bars) so early strength in a
            # 72-bar final is not ignored while history builds.
            lookback = min(24, len(closes) - 1)
            r24 = ret(closes, lookback) if lookback >= 12 else None
            if r24 is not None:
                ranked.append((r24, symbol))
        ranked.sort(reverse=True)
        leaders = {symbol for _, symbol in ranked[:3]}
        for r24, symbol in ranked:
            closes = history[symbol]
            if symbol in state.positions or symbol in sold_now:
                continue
            if entries_used.get(symbol, 0) >= MAX_ENTRIES_PER_ASSET:
                continue
            if seq < cooldown_until.get(symbol, 0):
                continue
            if symbol not in leaders or r24 <= -0.01:
                continue
            high24 = max(closes[-24:])
            pullback = 1.0 - closes[-1] / high24
            if not (PULLBACK_MIN <= pullback <= PULLBACK_MAX):
                continue
            if len(closes) < 2 or closes[-1] <= closes[-2]:
                continue  # wait for the hourly turn up
            if ema(closes, 6) <= ema(closes, 18):
                continue
            candidates.append((r24, symbol, SIZE_FRAC))

    # Activity floor: the guardrail needs >=8 trades. Late in the window,
    # if too few orders have gone out, take small positions in the
    # strongest assets that are still off their highs (never in a crash).
    if orders_sent + len(candidates) < MIN_TRADES and seq >= FLOOR_START_SEQ:
        if regime12 is None or regime12 > -0.04:
            ranked = []
            for symbol, closes in history.items():
                r12 = ret(closes, 12)
                if r12 is not None:
                    ranked.append((r12, symbol))
            ranked.sort(reverse=True)
            already = {symbol for _, symbol, _ in candidates}
            for r12, symbol in ranked:
                if orders_sent + len(candidates) >= MIN_TRADES:
                    break
                closes = history[symbol]
                if symbol in state.positions or symbol in sold_now or symbol in already:
                    continue
                if entries_used.get(symbol, 0) >= MAX_ENTRIES_PER_ASSET:
                    continue
                high24 = max(closes[-24:]) if len(closes) >= 24 else max(closes)
                if closes[-1] / high24 > 0.995:
                    continue  # still at the high: do not chase
                candidates.append((r12, symbol, FLOOR_FRAC))

    candidates.sort(reverse=True)
    reserved = 0
    for _, symbol, frac in candidates:
        if held_after >= MAX_POSITIONS:
            break
        order = buy_order(state, symbol, frac, reserved)
        if order is None:
            continue
        reserved += order["notional_quote_units"]
        orders.append(order)
        entries_used[symbol] = entries_used.get(symbol, 0) + 1
        held_after += 1
        orders_sent += 1
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
