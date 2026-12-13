"""serve.py: the container's wall-clock poll loop. Injected clock/sleep/runner; no network."""
import csv
import json
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import coleta
import round_runner
import serve
from conftest import TEST_EMAIL, FakeTransport

TZ = ZoneInfo("America/Sao_Paulo")
PANEL = {
    "camara": {"items": [{"id": 1000 + i, "siglaTipo": "PL"} for i in range(2)]},
    "senado": {"items": [{"codigoMateria": 176328, "processo_id": 9127383, "identificacao": "PLP 1/2026"}]},
}


def at(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=TZ)


class Clock:
    def __init__(self, now: str):
        self.now = at(now)

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


def write_row(root, slot, status="ok"):
    row = {c: "" for c in coleta.ROUNDS_COLUMNS}
    row.update(slot=slot, status=status)
    coleta._append_csv(root / "data" / "rounds.csv", coleta.ROUNDS_COLUMNS, [row])


class FakeRunner:
    """Stands in for round_runner: records a call and (optionally) writes the slot's real row."""

    def __init__(self, root, clock, writes=True, exc=None):
        self.root, self.clock, self.writes, self.exc = root, clock, writes, exc
        self.calls = []

    def __call__(self):
        self.calls.append(self.clock())
        if self.exc:
            raise self.exc
        if self.writes:
            write_row(self.root, round_runner.slot_for(self.clock()))
        return 0


@pytest.fixture
def root(tmp_path):
    (tmp_path / "painel.json").write_text(json.dumps(PANEL))
    return tmp_path


def make(root, now, **kw):
    clock = Clock(now)
    runner = kw.pop("runner", None) or FakeRunner(root, clock, **kw)
    srv = serve.Server(root=root, env={}, clock=clock, runner=runner, sleep=lambda s: None)
    return srv, clock, runner


def rows(root):
    with open(root / "data" / "rounds.csv", newline="") as f:
        return [(r["slot"], r["status"]) for r in csv.DictReader(f)]


# ------------------------------------------------------------------ idling
def test_before_first_slot_idles_and_waits_for_first_slot(root, capsys):
    srv, clock, runner = make(root, "2026-12-01T20:13:00")
    assert srv.tick() == "idle:before-window"
    assert runner.calls == []
    assert "waiting for 2026-12-02T08:00" in capsys.readouterr().out


@pytest.mark.parametrize("now", ["2026-12-05T12:07:00", "2026-12-06T23:30:00", "2026-12-06T08:00:01"])
def test_weekend_idles(root, now):
    srv, clock, runner = make(root, now)
    assert srv.tick() == "idle:weekend"
    assert runner.calls == []


def test_after_window_idles(root):
    write_row(root, "2026-12-15T20:00")
    srv, clock, runner = make(root, "2026-12-16T09:00:00")
    assert srv.tick() in ("complete", "idle:after-window")
    assert runner.calls == []


# ------------------------------------------------------------------ due slot
def test_due_slot_runs_exactly_once(root):
    srv, clock, runner = make(root, "2026-12-02T08:00:20")
    assert srv.tick() == "ran"
    for _ in range(200):
        clock.advance(seconds=30)
        if clock().hour >= 12:
            break
        assert srv.tick() == "idle:done"
    assert len(runner.calls) == 1
    assert rows(root) == [("2026-12-02T08:00", "ok")]


def test_slot_with_a_real_row_is_not_rerun(root):
    write_row(root, "2026-12-02T08:00", "partial")
    srv, clock, runner = make(root, "2026-12-02T08:30:00")
    assert srv.tick() == "idle:done"
    assert runner.calls == []


def test_missed_row_does_not_count_as_done(root):
    write_row(root, "2026-12-02T08:00", "missed")
    srv, clock, runner = make(root, "2026-12-02T08:30:00")
    assert srv.tick() == "ran"
    assert len(runner.calls) == 1


def test_next_slot_runs_when_its_time_comes(root):
    srv, clock, runner = make(root, "2026-12-02T11:59:30")
    assert srv.tick() == "ran"            # 08:00 slot still has no row (late start)
    clock.now = at("2026-12-02T12:00:10")
    assert srv.tick() == "ran"            # 12:00 is due now
    assert [r[0] for r in rows(root)] == ["2026-12-02T08:00", "2026-12-02T12:00"]


# ------------------------------------------------------------------ clock jump
def test_clock_jump_runs_the_latest_slot_once_and_runner_backfills(root, capsys):
    clock = Clock("2026-12-02T08:10:00")
    transport = FakeTransport([("", ConnectionError("down"))])

    def runner():  # the real runner, in-process, clocked by the fake clock
        return round_runner.main([], env={"USER_AGENT_EMAIL": TEST_EMAIL}, now=clock(), transport=transport,
                                 sleep=lambda s: None, root=root)

    srv = serve.Server(root=root, env={}, clock=clock, runner=runner, sleep=lambda s: None)
    assert srv.tick() == "ran"
    clock.now = at("2026-12-02T16:05:00")   # host slept 8 h
    assert srv.tick() == "ran"
    assert srv.tick() == "idle:done"
    assert rows(root) == [("2026-12-02T08:00", "error"), ("2026-12-02T12:00", "missed"),
                          ("2026-12-02T16:00", "error")]
    assert "clock jumped" in capsys.readouterr().out


def test_serve_never_marks_missed_itself(root):
    srv, clock, runner = make(root, "2026-12-02T08:10:00")
    srv.tick()
    clock.now = at("2026-12-02T16:05:00")
    srv.tick()
    assert rows(root) == [("2026-12-02T08:00", "ok"), ("2026-12-02T16:00", "ok")]


def test_small_forward_steps_do_not_warn(root, capsys):
    srv, clock, runner = make(root, "2026-12-02T08:00:00")
    for _ in range(5):
        srv.tick()
        clock.advance(seconds=30)
    assert "clock jumped" not in capsys.readouterr().out


# ------------------------------------------------------------------ failures / backoff
def test_runner_that_writes_no_row_backs_off_five_minutes(root):
    srv, clock, runner = make(root, "2026-12-02T08:00:20", writes=False)
    assert srv.tick() == "ran"
    assert len(runner.calls) == 1
    for _ in range(9):                      # +30 s .. +4.5 min: no hot loop
        clock.advance(seconds=30)
        assert srv.tick() == "backoff"
    assert len(runner.calls) == 1
    clock.advance(seconds=31)               # > 5 min since the failed round
    assert srv.tick() == "ran"
    assert len(runner.calls) == 2


def test_backoff_does_not_block_a_new_slot(root):
    srv, clock, runner = make(root, "2026-12-02T11:50:00", writes=False)
    srv.tick()
    clock.now = at("2026-12-02T12:00:05")   # new slot, still inside the 5 min window
    assert srv.tick() == "ran"
    assert len(runner.calls) == 2


def test_runner_exception_is_contained_and_backs_off(root, capsys):
    srv, clock, runner = make(root, "2026-12-02T08:00:20", exc=RuntimeError("boom"))
    assert srv.tick() == "ran"
    assert "boom" in capsys.readouterr().out
    clock.advance(seconds=30)
    assert srv.tick() == "backoff"


# ------------------------------------------------------------------ window complete
def test_last_slot_done_logs_window_complete_once_and_idles(root, capsys):
    write_row(root, "2026-12-15T20:00")
    srv, clock, runner = make(root, "2026-12-15T20:05:00")
    assert srv.tick() == "complete"
    for day in ("2026-12-16T09:00:00", "2026-12-17T20:00:00", "2026-12-21T08:00:00"):
        clock.now = at(day)
        assert srv.tick() == "complete"
    assert runner.calls == []
    assert capsys.readouterr().out.count("window complete") == 1
    assert (root / "data" / "logs" / "heartbeat").exists()


def test_last_slot_not_done_still_runs(root):
    srv, clock, runner = make(root, "2026-12-15T20:02:00")
    assert srv.tick() == "ran"
    assert srv.tick() == "complete"


# ------------------------------------------------------------------ logging / heartbeat
def test_waiting_line_at_most_every_30_minutes(root, capsys):
    srv, clock, runner = make(root, "2026-12-01T20:00:00")
    for _ in range(121):                    # 1 h in 30 s ticks
        srv.tick()
        clock.advance(seconds=30)
    n = capsys.readouterr().out.count("waiting for 2026-12-02T08:00")
    assert 2 <= n <= 3


def test_heartbeat_written_every_tick_with_time_slot_and_result(root):
    srv, clock, runner = make(root, "2026-12-05T12:07:00")
    hb = root / "data" / "logs" / "heartbeat"
    srv.tick()
    first = hb.read_text()
    assert first.startswith("2026-12-05T12:07:00-03:00")
    assert "slot=2026-12-05T12:00" in first and "result=idle:weekend" in first
    clock.advance(seconds=30)
    srv.tick()
    assert hb.read_text().startswith("2026-12-05T12:07:30-03:00")


def test_round_start_and_end_are_logged(root, capsys):
    srv, clock, runner = make(root, "2026-12-02T08:00:20")
    srv.tick()
    out = capsys.readouterr().out
    assert "round start slot=2026-12-02T08:00" in out
    assert "round end slot=2026-12-02T08:00" in out and "row=yes" in out


# ------------------------------------------------------------------ loop / signals
def test_run_loop_ticks_until_stop_and_sleeps_between_ticks(root):
    clock = Clock("2026-12-05T12:00:00")
    runner = FakeRunner(root, clock)
    sleeps = []

    def sleep(sec):
        sleeps.append(sec)
        clock.advance(seconds=sec)
        if len(sleeps) == 3:
            srv.stop()

    srv = serve.Server(root=root, env={"SERVE_TICK": "45"}, clock=clock, runner=runner, sleep=sleep)
    srv.run()
    assert sleeps == [45, 45, 45]
    assert runner.calls == []


def test_stop_during_a_round_lets_it_finish_then_exits(root):
    clock = Clock("2026-12-02T08:00:20")
    calls = []

    def runner():
        calls.append(1)
        srv.stop()                           # SIGTERM arrives mid-round
        write_row(root, "2026-12-02T08:00")
        return 0

    srv = serve.Server(root=root, env={}, clock=clock, runner=runner, sleep=lambda s: None)
    srv.run()
    assert calls == [1]
    assert rows(root) == [("2026-12-02T08:00", "ok")]


def test_default_tick_is_30_seconds_and_env_overrides(root):
    assert serve.Server(root=root, env={}, clock=Clock("2026-12-02T08:00:00")).tick_s == 30
    assert serve.Server(root=root, env={"SERVE_TICK": "5"}, clock=Clock("2026-12-02T08:00:00")).tick_s == 5


def test_stop_event_wakes_default_sleep(root):
    srv = serve.Server(root=root, env={}, clock=Clock("2026-12-05T12:00:00"))
    t = threading.Timer(0.05, srv.stop)
    t.start()
    srv.run()                                # would block 30 s if stop did not interrupt the wait
    t.join()
