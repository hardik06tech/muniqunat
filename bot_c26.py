"""muniQuant challenge of 26 Dec: 50% six-hour momentum ensemble + 50% two news short rules.

    python3 bot_c26.py https://qualifier.muniquant.org <bot key>        (Windows: py bot_c26.py ...)
Needs muniquant_client.py and THIS challenge's prices_hourly.csv in the same folder.
"""
from __future__ import annotations

import csv
import math
import statistics
import sys
import time
from pathlib import Path

HISTORY = Path(__file__).resolve().parent / "prices_hourly.csv"
HISTORY_END = "2026-12-25 19:00"
MOVE, VOL_N = 6, 500
MEMBERS = [(z, h) for z in (2.0, 2.5, 3.0) for h in (3, 6, 12, 24)]     # (threshold, holding bars)
SHORT_NEWS = {("PRODUCTION", "positive", "pre_open"), ("TRADE_POLICY", "positive", "after_close")}
COST = 2.5e-4


class Signal:
    """Fed once per bar, in order. want = exposure for the next bar, -1.0 ... +1.0."""
    def __init__(self, seed):
        self.closes, self.step, self.want, self.news_until = [], -1, 0.0, -10
        self.state = {m: (0, -10) for m in MEMBERS}          # direction, expiry step
        for x in seed:
            self.closes.append(float(x))

    def headline(self, n, step):
        if (n.get("category"), n.get("sentiment"), n.get("window")) in SHORT_NEWS:
            first = step + 1                                 # first bar it can be traded
            self.news_until = max(self.news_until, first + 11 - first % 12)   # until that day's close

    def feed(self, step: int, mid, news) -> bool:
        """Returns False for a duplicate bar."""
        if step <= self.step:
            return False
        self.step = step
        for n in news:
            self.headline(n, step)
        c = self.closes
        c.append(float(mid if mid is not None else c[-1]))
        del c[:-(VOL_N + 100)]
        vol = statistics.stdev([c[i] / c[i - 1] - 1 for i in range(len(c) - VOL_N, len(c))])
        move = math.log(c[-1] / c[-1 - MOVE]) / (vol * math.sqrt(MOVE)) if vol else 0.0
        total = 0
        for z, hold in MEMBERS:
            if abs(move) > z:
                self.state[(z, hold)] = (1 if move > 0 else -1, step + hold)
            side, until = self.state[(z, hold)]
            total += side if step < until else 0
        momentum = round(total / len(MEMBERS) * 4) / 4       # quarters, to avoid tiny orders
        self.want = 0.5 * momentum - 0.5 * (step < self.news_until)
        return True


def load_history():
    with HISTORY.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if rows[-1]["timestamp"] != HISTORY_END:
        sys.exit(f"WRONG HISTORY FILE: ends {rows[-1]['timestamp']}, this bot needs {HISTORY_END}")
    return [float(r["close"]) for r in rows][-1500:]


def lots_for(want: float, equity: float, mid: float) -> int:
    n = min(20, int(abs(want) * equity // (mid * (1 + COST) * 25)))
    return n if want > 0 else -n


class Trader:
    def __init__(self, client):
        self.c, self.want, self.target, self.seen_want = client, 0.0, 0, None

    def reconcile(self, want: float, mid: float, bar: str) -> None:
        """Compare the REAL position with the target on every live bar and trade the difference."""
        a = self.c.account()
        pos = a["bot"]["position"] if "bot" in a else a["position"]
        if want != self.seen_want:                       # size only when the signal changes
            self.target, self.seen_want = lots_for(want, a["equity"], mid), want
        if pos != self.target:
            after = self.c.target_position(self.target)
            refusal = getattr(self.c, "last_refusal", None)
            print(f"{bar} | signal {want:+.3f} | target {self.target:+d} | position {pos:+d} -> {after:+d} lots"
                  + (f" | REFUSED: {refusal}" if refusal else ""), flush=True)


def rebuild(client, seed) -> Signal:
    """Replay every bar of the running session, so a restart or a long outage loses no state."""
    sig = Signal(seed)
    for t in client.ticks(-1).get("ticks", []):
        if t.get("step") is not None:
            sig.feed(t["step"], t.get("mid"), t.get("news") or [])
    print(f"state rebuilt up to step {sig.step}", flush=True)
    return sig


def run(url: str, key: str) -> None:
    from muniquant_client import Client
    seed = load_history()
    with Client(url, key) as c:
        while True:                                       # restart the feed after any unexpected error
            try:
                sig, trader = Signal(seed), Trader(c)
                print("connecting ...", flush=True)
                for msg in c.stream(idle_timeout=120.0):
                    kind = msg.get("type")
                    if kind == "finished":
                        a = c.account()
                        print(f"SESSION OVER | equity {a['equity']:,.0f}", flush=True)
                        return
                    if kind == "snapshot":
                        if msg.get("state") == "ready":
                            sig = Signal(seed)
                            for n in msg.get("news", []):
                                if n.get("step") == -1:
                                    sig.headline(n, -1)
                            print("READY: connected, waiting for the session", flush=True)
                        else:
                            sig = rebuild(c, seed)
                        continue
                    if kind != "tick" or msg.get("step") is None:
                        continue
                    if not sig.feed(msg["step"], msg.get("mid"), msg.get("news") or []):
                        continue
                    if msg.get("recovered"):              # old bar: update state, never trade on it
                        continue
                    bar = (msg.get("qualifier") or {}).get("bar", f"step {sig.step}")
                    try:
                        trader.reconcile(sig.want, float(msg.get("mid") or sig.closes[-1]), bar)
                    except Exception as e:                # position is re-read on the next bar
                        print(f"{bar} | ORDER/ACCOUNT PROBLEM, retry next bar: {e}", flush=True)
                    if sig.step % 100 == 0:
                        print(f"alive | step {sig.step} | target {trader.target:+d} lots", flush=True)
                print("feed ended without 'finished', reconnecting", flush=True)
            except KeyboardInterrupt:
                print("STOPPED BY YOU. Check My bots and close any open position.")
                return
            except Exception as e:
                print(f"FEED PROBLEM: {e!r}; reconnecting in 1 s", flush=True)
            time.sleep(1)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: python3 bot_c26.py <server url> <bot key>")
    run(sys.argv[1], sys.argv[2])
