#!/usr/bin/env python3
"""CPDD round runner: one invocation = one round (stdlib only, Python 3.12).

    python round_runner.py              # slot = latest 08/12/16/20h BRT slot <= now
    python round_runner.py --test       # same, but writes data_test/, no window guards/backfill

All slot, window, weekday and missed-slot logic lives here (serve.py only decides when to call
it). Steps of a normal run:
 1. SLOT = latest slot at or before "now" (America/Sao_Paulo wall clock, whatever the system TZ).
    After a sleep, the first run records the slot that was due.
 2. SLOT outside [FIRST_SLOT, LAST_SLOT], or on a Saturday/Sunday (BRT) -> log, exit 0, write
    nothing. Collection is weekdays only; weekend slots never get rows, not even `missed`.
 3. Every weekday slot in [FIRST_SLOT, SLOT) with no row at all gets a `missed` gap row
    (idempotent; on the first run this backfills from FIRST_SLOT).
 4. SLOT already has a real (non-missed) row -> log, skip.
 5. Otherwise `coleta.main(--slot SLOT)`; its exit code is returned (0 on partial API failure).

Env / flags: USER_AGENT_EMAIL (required: exit 2 before any request when missing or blank), FIRST_SLOT,
LAST_SLOT (defaults below; empty = default), ROUND_NOW or --now (fake clock, ISO;
naive = BRT), ROUND_SLOT or --slot (override the computed slot).
"""
import argparse
import os
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import coleta

TZ = ZoneInfo("America/Sao_Paulo")
HOURS = coleta.SLOT_HOURS
FIRST_SLOT = "2026-12-02T08:00"
LAST_SLOT = "2026-12-15T20:00"
HERE = Path(__file__).resolve().parent


def log(msg: str):
    print(f"[round_runner] {msg}", flush=True)


# ----------------------------------------------------------------------- slots
def parse_now(value) -> datetime:
    """ISO string or datetime -> aware datetime in BRT. Naive input is read as BRT wall clock."""
    d = datetime.fromisoformat(value) if isinstance(value, str) else value
    return d.replace(tzinfo=TZ) if d.tzinfo is None else d.astimezone(TZ)


def fmt(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M")


def slot_for(now: datetime) -> str:
    """Latest 08/12/16/20h BRT slot at or before `now` (independent of the system TZ)."""
    now = now.astimezone(TZ)
    for back in (0, 1):
        day = (now - timedelta(days=back)).date()
        for h in reversed(HOURS):
            s = datetime(day.year, day.month, day.day, h, tzinfo=TZ)
            if s <= now:
                return fmt(s)
    raise AssertionError("unreachable: a slot exists in every 24 h")


def is_weekend(slot: str) -> bool:
    """Slots are BRT wall-clock strings, so the weekday is that of the slot's own date."""
    return datetime.fromisoformat(slot).weekday() >= 5


def slots_before(first: str, end: str) -> list[str]:
    """Weekday grid slots s with first <= s < end (both 'YYYY-MM-DDTHH:MM')."""
    day = datetime.fromisoformat(first).replace(hour=0, minute=0)
    out = []
    while day.date().isoformat() <= end[:10]:
        if day.weekday() >= 5:
            day += timedelta(days=1)
            continue
        for h in HOURS:
            s = fmt(day.replace(hour=h))
            if first <= s < end:
                out.append(s)
        day += timedelta(days=1)
    return out


def final_status(data_dir, slot: str) -> str:
    rows = coleta.read_slot_rows(data_dir, slot)
    return rows[-1]["status"] if rows else "norow"


# ------------------------------------------------------------------------ main
def main(argv=None, env=None, now=None, transport=None, sleep=None, root=None) -> int:
    env = os.environ if env is None else env
    root = Path(root) if root else HERE
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--now", help="fake clock, ISO (naive = BRT); env ROUND_NOW")
    ap.add_argument("--slot", help="override the computed slot; env ROUND_SLOT")
    ap.add_argument("--first-slot", help=f"window start (env FIRST_SLOT, default {FIRST_SLOT})")
    ap.add_argument("--last-slot", help=f"window end (env LAST_SLOT, default {LAST_SLOT})")
    ap.add_argument("--test", action="store_true",
                    help="write to data_test/; ignore window guards and missed-marking")
    ap.add_argument("--force", action="store_true", help="(--test only) re-run a slot that has a row")
    args = ap.parse_args(argv)
    if args.force and not args.test:
        ap.error("--force is only allowed together with --test")
    if coleta.require_user_agent(env) is None:
        return 2

    fake_now = now or args.now or env.get("ROUND_NOW") or None
    clock = parse_now(fake_now) if fake_now else None
    now_fn = (lambda: clock) if clock else (lambda: datetime.now(TZ))
    sleep = sleep or time.sleep
    transport = transport or coleta.urllib_transport

    first = coleta.normalize_slot(args.first_slot or env.get("FIRST_SLOT") or FIRST_SLOT)
    last = coleta.normalize_slot(args.last_slot or env.get("LAST_SLOT") or LAST_SLOT)
    override = args.slot or env.get("ROUND_SLOT") or None
    start = now_fn()
    slot = coleta.normalize_slot(override) if override else slot_for(start)
    late = int((start - datetime.fromisoformat(slot).replace(tzinfo=TZ)).total_seconds())
    data_dir = root / ("data_test" if args.test else "data")
    log(f"slot={slot} start={start.isoformat(timespec='seconds')} late={late}s "
        f"mode={'test' if args.test else 'round'} window={first}..{last}")

    if not args.test:
        if not first <= slot <= last:
            log(f"slot {slot} is outside the collection window {first}..{last}; nothing to do")
            return 0
        if is_weekend(slot):
            log(f"slot {slot} is on a weekend; collection is weekdays only, nothing to do")
            return 0
        for missed in slots_before(first, slot):
            if coleta.mark_missed(data_dir, missed, f"no round recorded before slot {slot}"):
                log(f"slot {missed} has no row -> marked missed")

    if not args.force and any(r["status"] != "missed" for r in coleta.read_slot_rows(data_dir, slot)):
        log(f"slot {slot} already has a real row; skipping")
        return 0

    # coleta.py has no way to put lateness into a row's notes (--notes is --mark-missed only);
    # it is logged here and derivable as started_at - slot.
    cargs = ["--slot", slot, "--data-dir", str(data_dir), "--painel", str(root / "painel.json")]
    if args.force:
        cargs.append("--force")
    try:
        rc = coleta.main(cargs, transport=transport, now_fn=now_fn if clock else None, sleep=sleep, env=env)
    except Exception:
        traceback.print_exc()
        rc = 1
    status = final_status(data_dir, slot)
    log(f"coleta exit={rc} slot={slot} status={status}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
