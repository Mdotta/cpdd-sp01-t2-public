#!/usr/bin/env python3
"""CPDD container scheduler: a wall-clock poll loop around round_runner (stdlib only).

    python serve.py          # needs USER_AGENT_EMAIL; without it: one-line message, exit 2

Every TICK seconds (env SERVE_TICK, default 30) it computes the latest 08/12/16/20h BRT slot at
or before the wall clock. If that slot is a weekday inside [FIRST_SLOT, LAST_SLOT] and has no real
(non-missed) row in data/rounds.csv, it runs ONE round through round_runner (which also backfills
`missed` rows for earlier weekday slots; this file never writes rows). Because it only compares the
wall clock with the CSV, it survives host/VM sleep and clock corrections: after a jump the latest
slot is simply the due one. If a round leaves no row (runner bug), it backs off 5 minutes for that
slot. After LAST_SLOT has a row it logs `window complete` and idles forever (so a restart policy
does not hot-loop), still writing data/logs/heartbeat every tick.

SIGTERM/SIGINT: a round in progress finishes, then the loop exits between ticks.
"""
import os
import signal
import sys
import threading
import traceback
from datetime import datetime, timedelta
from pathlib import Path

import coleta
import round_runner

TZ = round_runner.TZ
TICK_DEFAULT = 30
BACKOFF_S = 300
JUMP_S = 300
WAIT_LOG_EVERY_S = 1800


class Server:
    def __init__(self, root=None, env=None, clock=None, runner=None, sleep=None, out=None):
        self.root = Path(root) if root else round_runner.HERE
        self.env = os.environ if env is None else env
        self.clock = clock or (lambda: datetime.now(TZ))
        self.runner = runner or self._run_round
        self._stop = threading.Event()
        self.sleep = sleep or self._stop.wait
        self.out = out or (lambda line: print(line, flush=True))
        self.tick_s = int(self.env.get("SERVE_TICK") or TICK_DEFAULT)
        self.first = coleta.normalize_slot(self.env.get("FIRST_SLOT") or round_runner.FIRST_SLOT)
        self.last = coleta.normalize_slot(self.env.get("LAST_SLOT") or round_runner.LAST_SLOT)
        end = round_runner.fmt(datetime.fromisoformat(self.last) + timedelta(minutes=1))
        self.grid = round_runner.slots_before(self.first, end)   # weekday slots of the window
        self.data_dir = self.root / "data"
        self._prev: datetime | None = None
        self._backoff: tuple[str, datetime] | None = None
        self._last_wait_log: datetime | None = None
        self._complete_logged = False
        self._last_round = "none"

    # ------------------------------------------------------------------ helpers
    def log(self, msg: str, now: datetime | None = None):
        self.out(f"{(now or self.clock()).isoformat(timespec='seconds')} [serve] {msg}")

    def stop(self, *_):
        self._stop.set()

    def _run_round(self) -> int:
        return round_runner.main([], env=self.env, root=self.root)

    def has_real_row(self, slot: str) -> bool:
        return any(r["status"] != "missed" for r in coleta.read_slot_rows(self.data_dir, slot))

    def _heartbeat(self, now: datetime, slot: str, result: str):
        path = self.data_dir / "logs" / "heartbeat"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(".heartbeat.tmp")
            tmp.write_text(f"{now.isoformat(timespec='seconds')} slot={slot} result={result} "
                           f"last_round={self._last_round}\n")
            os.replace(tmp, path)
        except OSError as e:
            self.log(f"WARNING cannot write heartbeat {path}: {e}", now)

    def _check_jump(self, now: datetime):
        if self._prev is not None:
            gap = (now - self._prev).total_seconds()
            if gap > JUMP_S:
                self.log(f"WARNING clock jumped forward {int(gap)}s between ticks "
                         f"(host/VM sleep or clock correction)", now)
            elif gap < -5:
                self.log(f"WARNING clock moved backward {int(-gap)}s between ticks", now)
        self._prev = now

    def _waiting(self, now: datetime):
        nxt = next((s for s in self.grid if s > round_runner.fmt(now)), None)
        if nxt is None:
            return
        last = self._last_wait_log
        if last is None or not (0 <= (now - last).total_seconds() < WAIT_LOG_EVERY_S):
            self.log(f"waiting for {nxt}", now)
            self._last_wait_log = now

    # ------------------------------------------------------------------ one tick
    def tick(self) -> str:
        now = self.clock()
        self._check_jump(now)
        slot = round_runner.slot_for(now)
        result = self._decide(now, slot)
        self._heartbeat(self.clock(), slot, result)
        return result

    def _decide(self, now: datetime, slot: str) -> str:
        if self.has_real_row(self.last):
            if not self._complete_logged:
                self.log(f"window complete: {self.last} has a row; idling (heartbeat continues)", now)
                self._complete_logged = True
            return "complete"
        if slot < self.first:
            self._waiting(now)
            return "idle:before-window"
        if slot > self.last:
            return "idle:after-window"
        if round_runner.is_weekend(slot):
            self._waiting(now)
            return "idle:weekend"
        if self.has_real_row(slot):
            self._waiting(now)
            return "idle:done"
        if self._backoff and self._backoff[0] == slot:
            until = self._backoff[1]
            if now < until <= now + timedelta(seconds=BACKOFF_S):
                return "backoff"
        self._round(now, slot)
        return "ran"

    def _round(self, now: datetime, slot: str):
        late = int((now - datetime.fromisoformat(slot).replace(tzinfo=TZ)).total_seconds())
        self.log(f"round start slot={slot} late={late}s", now)
        self._heartbeat(now, slot, "running")
        rc = None
        try:
            rc = self.runner()
        except Exception:
            traceback.print_exc()
            self.log(f"round raised: {sys.exc_info()[1]!r}")
        done = self.has_real_row(slot)
        end = self.clock()
        self._last_round = f"{slot} rc={rc} row={'yes' if done else 'NO'}"
        self.log(f"round end slot={slot} rc={rc} row={'yes' if done else 'NO'}", end)
        if done:
            self._backoff = None
        else:
            self._backoff = (slot, end + timedelta(seconds=BACKOFF_S))
            self.log(f"slot {slot} still has no real row; retry in {BACKOFF_S // 60} min", end)

    # ------------------------------------------------------------------ loop
    def run(self):
        self.log(f"serving: window {self.first}..{self.last} ({len(self.grid)} weekday slots), "
                 f"tick={self.tick_s}s, data={self.data_dir}")
        while not self._stop.is_set():
            self.tick()
            if self._stop.is_set():
                break
            self.sleep(self.tick_s)
        self.log("stopping (signal)")


def main(env=None) -> int:
    if coleta.require_user_agent(env) is None:
        return 2
    srv = Server(env=env)
    signal.signal(signal.SIGTERM, srv.stop)
    signal.signal(signal.SIGINT, srv.stop)
    srv.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
