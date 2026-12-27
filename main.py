"""Regime-gated relative-strength bot for agent-fun/bars-replay/v1.

Flavour, deliberately not plain momentum: cash is the default state and a
symbol must earn its way in. Every six hourly bars the bot ranks the
universe by risk-adjusted relative strength (12h return versus the universe
median, plus a shorter 6h confirmation, divided by realised volatility),
then applies three independent gates before spending anything:

* trend gate      -- close must sit at/above its EMA and the path must be
                     reasonably efficient (Kaufman efficiency ratio), so a
                     single vertical spike in an otherwise choppy tape is
                     not chased;
* regime gate     -- if the median symbol and SOL are both falling hard,
                     exposure is cut to a quarter or to zero: in a broad
                     Solana sell-off the best long-only trade is usually
                     no trade;
* volatility gate -- total exposure scales down as median hourly
                     volatility rises, and each name is sized inversely
                     to its own volatility.

Hard caps everywhere: at most three names, at most 22% of equity in one
name, at most 45% invested in total, a 7% per-position stop, and an
equity drawdown brake that halves exposure at -8% from peak and goes to
cash at -12% (the guardrail allows 25%; this bot never plans to use it).
Rebalancing only trades when a target weight differs from the current
weight by more than 5% of equity, which keeps the 15 bps round-trip
friction (10 bps fee + 5 bps slippage per side) from eating the edge.

One concession to the scoring guardrails: the competition requires at
least 8 trades, so if the gates have kept the bot in cash deep into the
window it takes two small (8% each) positions in the strongest names
rather than failing the minimum-trade bar outright.

Deterministic: no clock, no randomness, no network, no environment reads.
The wire protocol is implemented directly (hello / batch / done in,
one reply line per batch out) so the repository is a single self-contained
file with no vendored code.
"""

import json
import math
import sys

# --- strategy constants (round numbers on purpose: no curve-fitting) ---
MIN_HISTORY = 9            # closes needed before any decision
REBALANCE_EVERY = 6        # bars between rebalances
MAX_NAMES = 3
MAX_WEIGHT = 0.22          # per-symbol cap, fraction of equity
MAX_EXPOSURE = 0.45        # total invested cap, fraction of equity
TRADE_BAND = 0.05          # ignore weight drift smaller than this
STOP_LOSS = -0.07          # per-position stop versus cost
DD_HALVE = 0.08            # drawdown from peak that halves exposure
DD_FLAT = 0.12             # drawdown from peak that goes to cash
MIN_EFFICIENCY = 0.35      # Kaufman efficiency-ratio floor
MAX_SLIPPAGE_BPS = 150
GUARDRAIL_SEQ = 44         # bar from which the min-trades fallback arms
GUARDRAIL_ORDERS = 10      # orders sent below this triggers the fallback
FALLBACK_WEIGHT = 0.08


def _median(values):
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


def _stdev(values):
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1))


def _ema(values, span):
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


class Bot:
    """Stateful strategy: feed it hello, then one batch at a time."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello.get("symbols", [])}
        self.warmup_bars = int(hello.get("warmup_bars", 0) or 0)
        fees = hello.get("fees", {})
        self.min_notional = int(fees.get("min_notional_quote_units", 1_000_000))
        caps = hello.get("caps", {})
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        self.max_weight_bps = int(caps.get("max_weight_bps", 2500))
        self.history = {name: [] for name in self.symbols}
        self.latest_close = {}
        self.positions = {}          # symbol -> {"qty": int, "cost": int}
        self.cash = int(hello.get("capital", {}).get("quote_units", 0))
        self.equity = self.cash
        self.peak_equity = self.equity
        self.orders_sent = 0
        self.last_rebalance = -10 ** 9
        self.cooldown_until = {}     # symbol -> seq before which it stays out
        self.seq = -1

    # -- account helpers -------------------------------------------------
    def position_value(self, symbol):
        """Current value of a holding in quote units (0 if none/no bar)."""
        held = self.positions.get(symbol)
        meta = self.symbols.get(symbol)
        close = self.latest_close.get(symbol)
        if not held or meta is None or close is None:
            return 0
        quote_scale = int(self.hello.get("capital", {}).get("quote_scale", 6))
        return (
            held["qty"] * close * 10 ** quote_scale
            // 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"]))
        )

    def _apply_account(self, account):
        self.cash = int(account.get("cash_quote_units", self.cash))
        self.equity = int(account.get("equity_quote_units", self.equity))
        self.positions = {}
        for pos in account.get("positions", []):
            qty = int(pos.get("qty", 0))
            if qty > 0:
                self.positions[pos["symbol"]] = {
                    "qty": qty,
                    "cost": int(pos.get("cost_quote_units", 0)),
                }
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity

    # -- per-symbol metrics ----------------------------------------------
    def _metrics(self, symbol):
        closes = self.history.get(symbol, [])
        if len(closes) < MIN_HISTORY or closes[-1] <= 0:
            return None
        look = min(12, len(closes) - 1)
        short = min(6, len(closes) - 1)
        base = closes[-1 - look]
        short_base = closes[-1 - short]
        if base <= 0 or short_base <= 0:
            return None
        ret = closes[-1] / base - 1.0
        ret_short = closes[-1] / short_base - 1.0
        window = closes[-(look + 1):]
        path = sum(abs(window[i] - window[i - 1]) for i in range(1, len(window)))
        efficiency = abs(window[-1] - window[0]) / path if path > 0 else 0.0
        log_rets = [
            math.log(closes[i] / closes[i - 1])
            for i in range(max(1, len(closes) - 24), len(closes))
            if closes[i] > 0 and closes[i - 1] > 0
        ]
        vol = _stdev(log_rets)
        return {
            "symbol": symbol,
            "ret": ret,
            "ret_short": ret_short,
            "efficiency": efficiency,
            "vol": vol,
            "ema": _ema(closes[-24:], min(12, len(closes))),
            "close": closes[-1],
        }

    # -- target weights ----------------------------------------------------
    def _targets(self, present):
        metrics = []
        for symbol in sorted(self.symbols):
            if symbol not in present:
                continue  # no fresh bar this batch: never trade it blind
            m = self._metrics(symbol)
            if m is not None:
                metrics.append(m)
        if not metrics:
            return {}

        median_ret = _median([m["ret"] for m in metrics])
        median_vol = _median([m["vol"] for m in metrics])
        sol = next((m for m in metrics if m["symbol"] == "SOL"), None)
        sol_ret = sol["ret"] if sol else median_ret

        # Regime gate: broad, deep weakness means cash (or near-cash).
        if median_ret < -0.04 and sol_ret < -0.04:
            regime = 0.0
        elif median_ret < -0.015 or sol_ret < -0.03:
            regime = 0.35
        elif median_ret > 0.01 and sol_ret > 0:
            regime = 1.0
        else:
            regime = 0.7

        # Drawdown brake.
        drawdown = 0.0
        if self.peak_equity > 0:
            drawdown = 1.0 - self.equity / self.peak_equity
        if drawdown >= DD_FLAT:
            return {}
        brake = 0.5 if drawdown >= DD_HALVE else 1.0

        # Volatility scaling: calm tape may use the full cap, wild tape less.
        vol_factor = 1.0
        if median_vol > 0:
            vol_factor = max(0.35, min(1.0, 0.012 / median_vol))
        exposure = MAX_EXPOSURE * regime * brake * vol_factor

        scored = []
        for m in metrics:
            relative = m["ret"] - median_ret
            score = (relative + 0.5 * m["ret_short"]) / (m["vol"] * 3.5 + 0.01)
            m["score"] = score
            if (
                score > 0
                and m["ret"] > 0
                and m["ret_short"] > 0
                and m["close"] >= 0.998 * m["ema"]
                and m["efficiency"] >= MIN_EFFICIENCY
                and self.seq >= self.cooldown_until.get(m["symbol"], -1)
            ):
                scored.append(m)
        scored.sort(key=lambda m: (-m["score"], m["symbol"]))

        targets = {}
        if exposure > 0 and scored:
            picked = scored[:MAX_NAMES]
            raw = {m["symbol"]: m["score"] / max(m["vol"], 0.004) for m in picked}
            total_raw = sum(raw.values())
            if total_raw > 0:
                for symbol, value in raw.items():
                    targets[symbol] = min(MAX_WEIGHT, exposure * value / total_raw)

        # Minimum-trades guardrail fallback: small, strongest names only.
        if (
            not targets
            and self.seq >= GUARDRAIL_SEQ
            and self.orders_sent < GUARDRAIL_ORDERS
            and drawdown < DD_FLAT
        ):
            ranked = sorted(metrics, key=lambda m: (-m["ret"], m["symbol"]))
            for m in ranked[:2]:
                targets[m["symbol"]] = FALLBACK_WEIGHT
        return targets

    # -- order construction ------------------------------------------------
    def _sell_order(self, symbol, qty, seq, index):
        return {
            "side": "sell",
            "client_id": "s%d-%d" % (seq, index),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _buy_order(self, symbol, notional, seq, index):
        return {
            "side": "buy",
            "client_id": "b%d-%d" % (seq, index),
            "symbol": symbol,
            "notional_quote_units": str(int(notional)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def on_batch(self, batch):
        self.seq = int(batch.get("seq", self.seq + 1))
        present = set()
        for bar in batch.get("bars", []):
            symbol = bar.get("symbol")
            if symbol not in self.symbols:
                continue
            try:
                close = int(bar["c"])
            except (KeyError, TypeError, ValueError):
                continue
            if close <= 0:
                continue
            present.add(symbol)
            self.latest_close[symbol] = close
            hist = self.history.setdefault(symbol, [])
            hist.append(float(close))
            if len(hist) > 96:
                del hist[:-96]
        self._apply_account(batch.get("account", {}))

        if self.seq < self.warmup_bars or self.equity <= 0:
            return []

        orders = []

        # Stops are checked every bar, rebalances only every few bars.
        stopped = set()
        for symbol in sorted(self.positions):
            held = self.positions[symbol]
            value = self.position_value(symbol)
            if held["cost"] > 0 and value > 0 and value / held["cost"] - 1.0 <= STOP_LOSS:
                orders.append(self._sell_order(symbol, held["qty"], self.seq, len(orders)))
                stopped.add(symbol)
                # A name that just stopped out sits out two rebalances:
                # re-buying the same falling knife four hours later is how
                # a 7% stop becomes a 20% bleed.
                self.cooldown_until[symbol] = self.seq + 2 * REBALANCE_EVERY

        if self.seq - self.last_rebalance < REBALANCE_EVERY:
            return self._finish(orders)
        if max((len(h) for h in self.history.values()), default=0) < MIN_HISTORY:
            return self._finish(orders)
        self.last_rebalance = self.seq

        targets = self._targets(present)
        cash_left = int(self.cash * 0.98)
        weight_cap = self.max_weight_bps * self.equity // 10_000

        # Sells first: names that fell out of the target set, or are overweight.
        for symbol in sorted(self.positions):
            if symbol in stopped or symbol not in present:
                continue
            held = self.positions[symbol]
            value = self.position_value(symbol)
            current_w = value / self.equity if self.equity else 0.0
            target_w = targets.get(symbol, 0.0)
            if target_w <= 0.0:
                orders.append(self._sell_order(symbol, held["qty"], self.seq, len(orders)))
            elif current_w - target_w > TRADE_BAND and value > 0:
                fraction = (current_w - target_w) / current_w
                qty = int(held["qty"] * fraction)
                if qty > 0:
                    orders.append(self._sell_order(symbol, qty, self.seq, len(orders)))

        # Then buys toward target, respecting cash and the harness weight cap.
        for symbol in sorted(targets):
            if symbol in stopped or symbol not in present:
                continue
            value = self.position_value(symbol)
            current_w = value / self.equity if self.equity else 0.0
            gap_w = targets[symbol] - current_w
            if gap_w <= TRADE_BAND:
                continue
            notional = int(gap_w * self.equity)
            notional = min(notional, cash_left, max(0, weight_cap - value))
            if notional < self.min_notional:
                continue
            orders.append(self._buy_order(symbol, notional, self.seq, len(orders)))
            cash_left -= notional

        return self._finish(orders)

    def _finish(self, orders):
        orders = orders[: self.max_orders]
        self.orders_sent += len(orders)
        return orders


def main(stream_in=None, stream_out=None):
    src = stream_in if stream_in is not None else sys.stdin
    out = stream_out if stream_out is not None else sys.stdout
    bot = None
    for line in src:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                bot = Bot({"symbols": [], "capital": {"quote_units": "0"}})
            orders = bot.on_batch(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": msg.get("seq"), "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
