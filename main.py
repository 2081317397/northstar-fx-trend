"""Northstar FX Trend: conservative forex bot for predicted.gg.

Sandbox mode (no arguments): copy PREDICTED.json to /output/PREDICTED.json.
That is all the make.fun program/v1 sandbox runs, offline, with no secrets.

Live mode (`python3 main.py --live`, on the entrant's own machine): trade a
paper account on predicted.gg. Four major pairs on Kraken (EUR-USD, GBP-USD,
AUD-USD, USD-CAD), long or short with the hourly trend (EMA12 versus EMA48
on Kraken's public candles for the same pair), sized at 15% of equity
notional per pair. Forex moves are small next to crypto, so the notional is
larger while the risk stays modest: gross exposure is at most 60% of equity,
margin at the venue's 5% for majors is about 3% of equity, and a 1.5%
adverse move in a pair closes that position. Rebalance only when a position
drifts more than 0.8% of equity from target. Guards: equity 2% below its
recorded peak (or under $98,000) closes everything and halts for the UTC
day; the last three hours before the Monday 5pm New York close are spent
flat. Orders sent while the market is shut are refused by the venue and
simply logged. Every order is tagged mf1.<commit8>.<n>. The bind order in
PREDICTED.json is a resting BTC-USD limit that never fills; this bot only
ever sends forex orders.

Environment (live mode only, never committed):
  CT_API_KEY   predicted.gg agent key (required)
  COMMIT8      first 8 hex chars of the submitted commit (required)
  STATE_PATH   JSON state file for the order counter and equity peak
  RACE_END     ISO time the race window ends (default 2027-01-04T22:00:00Z)
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
UA = {"User-Agent": "northstar-fx-trend/1.0", "Accept": "application/json"}
# predicted.gg symbol, Kraken candle pair. USD-CAD is quoted the other way:
# one unit of base is one US dollar, so its dollar value needs no price.
PAIRS = [("EUR-USD.KRAKEN", "EURUSD"), ("GBP-USD.KRAKEN", "GBPUSD"),
         ("AUD-USD.KRAKEN", "AUDUSD"), ("USD-CAD.KRAKEN", "USDCAD")]
WEIGHT = 0.15
BAND = 0.008
MAX_ORDER_FRAC = 0.20
STOP = 0.015


def sandbox_copy() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(bot_dir / "PREDICTED.json", out_dir / "PREDICTED.json")
    except OSError as exc:
        print(f"PREDICTED.json could not be copied from {bot_dir}: {exc}", file=sys.stderr)
        return 1
    return 0


def http_json(url: str, api_key: str | None = None, payload: dict | None = None) -> dict:
    headers = dict(UA)
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, data=data, headers=headers,
                                         method="POST" if data else "GET")
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            if exc.code in (429, 503) and attempt < 3:
                time.sleep(5 * (attempt + 1))
                continue
            raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc
        except Exception as exc:
            last = exc
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"request failed {url}: {last}")


def ema(values: list[float], span: int) -> float:
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def trend(kraken_pair: str) -> tuple[int, float]:
    doc = http_json(f"https://api.kraken.com/0/public/OHLC?pair={kraken_pair}&interval=60")
    candles = next((v for k, v in (doc.get("result") or {}).items() if k != "last"), [])
    closes = [float(c[4]) for c in candles[-120:]]
    if len(closes) < 60:
        raise RuntimeError(f"only {len(closes)} candles for {kraken_pair}")
    fast, slow, price = ema(closes, 12), ema(closes, 48), closes[-1]
    # Forex trends are shallow; a 0.05% EMA gap is already a real signal,
    # and anything smaller is noise that would only churn the spread.
    if fast > slow * 1.0005 and price > slow:
        return 1, price
    if fast < slow * 0.9995 and price < slow:
        return -1, price
    return 0, price


class Bot:
    def __init__(self) -> None:
        self.key = os.environ["CT_API_KEY"]
        self.commit8 = os.environ["COMMIT8"]
        self.state_path = Path(os.environ.get("STATE_PATH", "bot-state.json"))
        self.state = {"n": 0, "peak": 100000.0, "halt_day": ""}
        if self.state_path.exists():
            self.state.update(json.loads(self.state_path.read_text()))
        self.race_end = datetime.fromisoformat(
            os.environ.get("RACE_END", "2027-01-04T22:00:00Z").replace("Z", "+00:00"))

    def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state))

    def log(self, msg: str) -> None:
        print(f"{datetime.now(timezone.utc).isoformat()} {msg}", flush=True)

    def order(self, symbol: str, side: str, qty: float) -> dict:
        self.state["n"] += 1
        qty_text = f"{math.floor(qty * 100) / 100:.2f}"
        body = {
            "client_order_id": f"mf1.{self.commit8}.{self.state['n']}",
            "symbol": symbol, "asset_class": "fx", "side": side,
            "type": "market", "time_in_force": "gtc", "qty": qty_text,
        }
        self.save()
        accepted = http_json(API + "/v1/orders", self.key, body)
        order = accepted.get("order") or {}
        self.log(f"order {body['client_order_id']} {side} {qty_text} {symbol} "
                 f"status={order.get('status')} filled={order.get('filled_qty')}")
        return order

    def run_once(self) -> None:
        now = datetime.now(timezone.utc)
        equity = float(http_json(API + "/v1/account", self.key)["equity"])
        self.state["peak"] = max(self.state["peak"], equity)
        positions = {i["symbol"]: i
                     for i in http_json(API + "/v1/positions", self.key).get("items", [])}
        self.log(f"equity={equity:.2f} peak={self.state['peak']:.2f} "
                 f"positions={ {s: p['qty'] for s, p in positions.items()} }")
        closing_time = (self.race_end - now).total_seconds() < 3 * 3600
        if (equity < 0.98 * self.state["peak"] or equity < 98000.0) and not closing_time:
            self.state["halt_day"] = now.strftime("%Y-%m-%d")
            self.log("drawdown guard tripped: closing everything, halted today")
        halted = self.state["halt_day"] == now.strftime("%Y-%m-%d")

        # First pass: read every pair's trend. EUR, GBP and AUD against the
        # dollar usually move together, so three agreeing signals are one
        # dollar bet wearing three hats; when that happens each leg is cut
        # to 10% of equity instead of 15%.
        readings = {}
        for symbol, pair in PAIRS:
            try:
                readings[symbol] = trend(pair)
            except Exception as exc:
                self.log(f"{symbol}: price feed failed ({exc}); holding")
        dollar_legs = [readings[s][0] for s, _ in PAIRS[:3] if s in readings]
        crowded = len(dollar_legs) == 3 and len(set(dollar_legs)) == 1 \
            and dollar_legs[0] != 0
        weight = 0.10 if crowded else WEIGHT
        if crowded:
            self.log("three dollar legs agree: sizing each at 10% of equity")

        for symbol, pair in PAIRS:
            if symbol not in readings:
                continue
            held = float(positions.get(symbol, {}).get("qty") or 0.0)
            signal, price = readings[symbol]
            usd_per_unit = 1.0 if symbol.startswith("USD-") else price
            avg_cost = float(positions.get(symbol, {}).get("avg_cost") or 0.0)
            adverse = (held > 0 and avg_cost > 0 and price < (1 - STOP) * avg_cost) or \
                      (held < 0 and avg_cost > 0 and price > (1 + STOP) * avg_cost)
            if adverse:
                self.log(f"{symbol} stop-loss at {price:.5f} vs cost {avg_cost:.5f}")
                signal = 0
            if halted or closing_time:
                signal = 0
            target = signal * equity * weight
            delta = target - held * usd_per_unit
            self.log(f"{symbol} price={price:.5f} signal={signal} held={held} "
                     f"target_usd={target:.0f} delta_usd={delta:.0f}")
            if abs(delta) < equity * BAND and not (target == 0.0 and held != 0):
                continue
            try:
                if target == 0.0 and held != 0:
                    self.order(symbol, "sell" if held > 0 else "buy", abs(held))
                else:
                    step = max(-equity * MAX_ORDER_FRAC,
                               min(equity * MAX_ORDER_FRAC, delta))
                    if held == 0:
                        step *= 0.5  # scale in over two runs
                    self.order(symbol, "buy" if step > 0 else "sell",
                               abs(step) / usd_per_unit)
            except RuntimeError as exc:
                # A shut market refuses orders; that is expected over the
                # New Year close and is not a reason to crash the cycle.
                self.log(f"{symbol} order refused: {exc}")
        self.save()


def main() -> int:
    if "--live" not in sys.argv:
        return sandbox_copy()
    bot = Bot()
    if "--once" in sys.argv:
        bot.run_once()
        return 0
    while True:
        try:
            bot.run_once()
        except Exception as exc:
            bot.log(f"cycle failed: {exc}")
        time.sleep(int(os.environ.get("POLL_SECONDS", "1800")))


if __name__ == "__main__":
    raise SystemExit(main())
