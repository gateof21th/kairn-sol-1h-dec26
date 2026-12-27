"""Synthetic-bar tests for main.py (no kit data needed).

Run: python3 test_main.py
"""

import io
import json

from main import Bot, main

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
CAPITAL = 10_000_000_000  # 10,000 USDC in micro-units


def hello(warmup=0):
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "1",
        "symbols": [
            {"symbol": s, "mint": "x", "price_scale": 6, "qty_scale": 6}
            for s in SYMBOLS
        ],
        "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": str(CAPITAL)},
        "bar_interval": "1h",
        "first_close_ms": 0,
        "caps": {
            "max_open_positions": 10,
            "max_orders_per_bar": 16,
            "max_weight_bps": 2500,
            "shorts": False,
            "leverage": False,
        },
        "fees": {"fee_bps": 10, "slippage_bps": 5, "min_notional_quote_units": "1000000"},
        "latency_bars": 1,
        "warmup_bars": warmup,
    }


def batch(seq, prices, positions=None, cash=CAPITAL, equity=None):
    return {
        "type": "batch",
        "seq": seq,
        "t": seq * 3_600_000,
        "bars": [
            {
                "symbol": s,
                "t": seq * 3_600_000,
                "o": str(p), "h": str(p), "l": str(p), "c": str(p),
                "o_depth": ["1000000000000"], "c_depth": ["1000000000000"],
            }
            for s, p in prices.items()
        ],
        "fills": [],
        "account": {
            "cash_quote_units": str(cash),
            "positions": positions or [],
            "equity_quote_units": str(equity if equity is not None else cash),
        },
    }


def run_series(bot, series):
    """series: list of dict symbol->price (micro-USDC). Returns all orders."""
    all_orders = []
    for seq, prices in enumerate(series):
        all_orders.extend(bot.on_batch(batch(seq, prices)))
    return all_orders


def test_first_bars_no_orders():
    bot = Bot(hello())
    orders = run_series(bot, [{s: 100_000_000 for s in SYMBOLS}] * 5)
    assert orders == [], orders


def test_flat_tape_stays_cash_early():
    bot = Bot(hello())
    orders = run_series(bot, [{s: 100_000_000 for s in SYMBOLS}] * 30)
    assert orders == [], orders


def test_uptrend_buys_strongest_within_caps():
    bot = Bot(hello())
    series = []
    for i in range(30):
        prices = {s: 100_000_000 for s in SYMBOLS}
        prices["SOL"] = int(100_000_000 * (1.008 ** i))   # steady climb
        prices["WIF"] = int(100_000_000 * (1.005 ** i))
        prices["RAY"] = int(100_000_000 * (0.997 ** i))   # falling: excluded
        series.append(prices)
    orders = run_series(bot, series)
    buys = [o for o in orders if o["side"] == "buy"]
    assert buys, "expected at least one buy in a clean uptrend"
    assert all(o["symbol"] != "RAY" for o in buys), buys
    for o in buys:
        assert int(o["notional_quote_units"]) <= 0.23 * CAPITAL, o
        assert int(o["notional_quote_units"]) >= 1_000_000, o


def test_crash_goes_to_cash():
    bot = Bot(hello())
    series = []
    for i in range(30):
        prices = {s: int(100_000_000 * (0.99 ** i)) for s in SYMBOLS}
        series.append(prices)
    orders = run_series(bot, series)
    assert [o for o in orders if o["side"] == "buy"] == [], orders


def test_gap_missing_symbol_not_traded():
    bot = Bot(hello())
    series = []
    for i in range(20):
        prices = {s: int(100_000_000 * (1.006 ** i)) for s in SYMBOLS}
        if i >= 12:
            del prices["SOL"]  # SOL bars stop arriving
        series.append(prices)
    orders = run_series(bot, series)
    late_sol = [o for o in orders if o["symbol"] == "SOL"
                and int(o["client_id"][1:].split("-")[0]) >= 12]
    assert late_sol == [], late_sol


def test_stop_loss_sells():
    bot = Bot(hello())
    for seq in range(12):
        bot.on_batch(batch(seq, {s: 100_000_000 for s in SYMBOLS}))
    # Hold SOL bought at 100, now marked at 90: -10% trips the -7% stop.
    pos = [{"symbol": "SOL", "qty": "10000000", "cost_quote_units": "1000000000"}]
    prices = {s: 100_000_000 for s in SYMBOLS}
    prices["SOL"] = 90_000_000
    orders = bot.on_batch(batch(12, prices, positions=pos,
                                 cash=CAPITAL - 1_000_000_000,
                                 equity=CAPITAL - 100_000_000))
    sells = [o for o in orders if o["side"] == "sell" and o["symbol"] == "SOL"]
    assert sells and sells[0]["qty"] == "10000000", orders


def test_warmup_never_trades():
    bot = Bot(hello(warmup=20))
    series = [{s: int(100_000_000 * (1.01 ** i)) for s in SYMBOLS} for i in range(20)]
    assert run_series(bot, series) == []


def test_protocol_roundtrip_deterministic():
    lines = [json.dumps(hello())]
    for seq in range(20):
        prices = {s: int(100_000_000 * (1.006 ** seq)) for s in SYMBOLS}
        lines.append(json.dumps(batch(seq, prices)))
    lines.append(json.dumps({
        "type": "done", "seq": 20, "reason": "end",
        "account": {"cash_quote_units": str(CAPITAL), "positions": [],
                    "equity_quote_units": str(CAPITAL)},
    }))
    outputs = []
    for _ in range(2):
        out = io.StringIO()
        assert main(io.StringIO("\n".join(lines) + "\n"), out) == 0
        outputs.append(out.getvalue())
    assert outputs[0] == outputs[1], "two runs must be byte-identical"
    replies = [json.loads(x) for x in outputs[0].strip().split("\n")]
    assert [r["seq"] for r in replies] == list(range(20))
    assert all(r["type"] == "reply" for r in replies)


if __name__ == "__main__":
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    for name, fn in tests:
        fn()
        print("ok", name)
    print("%d tests passed" % len(tests))
