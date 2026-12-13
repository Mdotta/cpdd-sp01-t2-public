"""Tests for round_runner.py (one scheduled round). No network: fake transport, injected clock."""
import csv
import json
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import round_runner
import coleta
from conftest import TEST_EMAIL, FakeTransport, ok

TZ = ZoneInfo("America/Sao_Paulo")
PANEL = {
    "camara": {"items": [{"id": 1000 + i, "siglaTipo": "PL"} for i in range(3)]},
    "senado": {"items": [{"codigoMateria": 176328 + i, "processo_id": 9127383 + i,
                          "identificacao": f"PLP {i}/2026"} for i in range(2)]},
}


def down():
    """Every API call fails: coleta records a status=error row (exit 0)."""
    return FakeTransport([("", ConnectionError("down"))])


@pytest.fixture
def root(tmp_path):
    (tmp_path / "painel.json").write_text(json.dumps(PANEL))
    return tmp_path


def run(root, *args, now=None, env=None, transport=None, **kw):
    t = transport or down()
    rc = round_runner.main(list(args), env={"USER_AGENT_EMAIL": TEST_EMAIL, **(env or {})}, transport=t, sleep=lambda s: None,
                       root=root, **({"now": now} if now else {}), **kw)
    return rc, t


def rows(root, d="data"):
    p = root / d / "rounds.csv"
    if not p.exists():
        return []
    with open(p, newline="") as f:
        return list(csv.DictReader(f))


def slots_status(root, d="data"):
    return [(r["slot"], r["status"]) for r in rows(root, d)]


# ------------------------------------------------------------------ slot mapping
@pytest.mark.parametrize("now, slot", [
    ("2026-12-02T11:07:00+00:00", "2026-12-02T08:00"),   # 08:07 BRT
    ("2026-12-02T15:07:00+00:00", "2026-12-02T12:00"),
    ("2026-12-02T19:07:00+00:00", "2026-12-02T16:00"),
    ("2026-12-02T23:07:00+00:00", "2026-12-02T20:00"),
    ("2026-12-03T02:07:00+00:00", "2026-12-02T20:00"),   # 23:07 BRT, still previous day's 20h
    ("2026-12-03T10:59:59+00:00", "2026-12-02T20:00"),   # 07:59:59 BRT
    ("2026-12-03T11:00:00+00:00", "2026-12-03T08:00"),   # exactly on the slot
    ("2026-12-02T08:07", "2026-12-02T08:00"),            # naive = BRT wall clock
])
def test_slot_for_maps_utc_clock_to_brt_slots(now, slot):
    assert round_runner.slot_for(round_runner.parse_now(now)) == slot


def test_slot_is_correct_when_system_tz_is_utc(root, monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        rc, _ = run(root, "--now", "2026-12-02T23:07:00+00:00")  # 20:07 BRT
        assert rc == 0
        assert slots_status(root)[-1] == ("2026-12-02T20:00", "error")
    finally:
        monkeypatch.undo()
        time.tzset()


# ------------------------------------------------------------------ rounds
def test_first_run_backfills_missed_from_first_slot(root):
    rc, t = run(root, now="2026-12-02T12:10:00-03:00")
    assert rc == 0
    assert slots_status(root) == [("2026-12-02T08:00", "missed"), ("2026-12-02T12:00", "error")]
    assert t.calls  # the real round did hit the (fake) network


def dates(root, d="data"):
    return [datetime.fromisoformat(r["slot"]).date() for r in rows(root, d)]


def test_friday_evening_then_monday_morning_leaves_no_weekend_rows(root):
    run(root, now="2026-12-04T20:07:00-03:00")   # Friday; first run backfills Thu..Fri
    assert datetime(2026, 12, 4).weekday() == 4
    n = len(rows(root))
    rc, _ = run(root, now="2026-12-07T08:07:00-03:00")   # Monday
    assert rc == 0
    got = slots_status(root)
    assert got[n:] == [("2026-12-07T08:00", "error")]   # one new row, no Sat/Sun gaps
    assert all(d.weekday() < 5 for d in dates(root))
    assert got[n - 1] == ("2026-12-04T20:00", "error")


def test_monday_first_run_after_friday_row_has_zero_gaps(root):
    env = {"FIRST_SLOT": "2026-12-04T20:00"}
    run(root, now="2026-12-04T20:07:00-03:00", env=env)
    assert slots_status(root) == [("2026-12-04T20:00", "error")]
    run(root, now="2026-12-07T08:07:00-03:00", env=env)
    assert slots_status(root) == [("2026-12-04T20:00", "error"), ("2026-12-07T08:00", "error")]


@pytest.mark.parametrize("kw", [
    dict(now="2026-12-05T12:07:00-03:00"),                                   # Saturday
    dict(now="2026-12-06T23:07:00-03:00"),                                   # Sunday
    dict(now="2026-12-05T15:07:00+00:00"),                                   # Saturday, UTC clock
    dict(now="2026-12-07T08:07:00-03:00", env={"ROUND_SLOT": "2026-12-05T12:00"}),  # dispatch
    dict(now="2026-12-07T02:07:00+00:00"),                                   # Sun 23:07 BRT: slot Sun 20:00
])
def test_weekend_slot_is_a_noop(root, kw, capsys):
    rc, t = run(root, **kw)
    assert rc == 0
    assert not (root / "data").exists()
    assert t.calls == []
    assert "weekend" in capsys.readouterr().out


def test_dropped_wednesday_20h_is_marked_missed_by_thursday_run(root):
    run(root, now="2026-12-02T16:07:00-03:00")   # backfills 08, 12; real 16
    n = len(rows(root))
    rc, _ = run(root, now="2026-12-03T08:07:00-03:00")
    assert rc == 0
    assert slots_status(root)[n:] == [("2026-12-02T20:00", "missed"), ("2026-12-03T08:00", "error")]


def test_test_mode_still_runs_on_a_weekend(root):
    rc, _ = run(root, "--test", now="2026-12-05T12:07:00-03:00")
    assert rc == 0
    assert slots_status(root, "data_test") == [("2026-12-05T12:00", "error")]


def test_second_run_same_slot_is_idempotent(root):
    run(root, now="2026-12-02T08:07:00-03:00")
    before = (root / "data" / "rounds.csv").read_text()
    rc, t = run(root, now="2026-12-02T08:40:00-03:00")
    assert rc == 0
    assert (root / "data" / "rounds.csv").read_text() == before
    assert t.calls == []


def test_missed_rows_are_not_duplicated_and_existing_rows_kept(root):
    run(root, now="2026-12-02T08:07:00-03:00")                      # 08 real
    run(root, now="2026-12-02T20:07:00-03:00")                      # 12, 16 missed, 20 real
    assert slots_status(root) == [
        ("2026-12-02T08:00", "error"), ("2026-12-02T12:00", "missed"),
        ("2026-12-02T16:00", "missed"), ("2026-12-02T20:00", "error")]
    run(root, now="2026-12-02T20:30:00-03:00")
    assert len(rows(root)) == 4


def test_missed_row_does_not_block_a_late_real_round(root):
    coleta.mark_missed(root / "data", "2026-12-02T16:00")
    rc, _ = run(root, now="2026-12-02T16:20:00-03:00")
    assert rc == 0
    assert slots_status(root) == [
        ("2026-12-02T16:00", "missed"),  # seeded
        ("2026-12-02T08:00", "missed"), ("2026-12-02T12:00", "missed"),  # backfill
        ("2026-12-02T16:00", "error")]  # the real round was still run


def test_late_run_uses_slot_that_was_due_and_logs_lateness(root, capsys):
    rc, _ = run(root, now="2026-12-02T12:40:30-03:00")
    assert rc == 0
    out = capsys.readouterr().out
    assert "slot=2026-12-02T12:00" in out
    assert "late=2430s" in out
    assert "start=2026-12-02T12:40:30-03:00" in out


# ------------------------------------------------------------------ window guards
@pytest.mark.parametrize("now", [
    "2026-12-02T07:30:00-03:00",   # slot = 12-01 20:00 < FIRST_SLOT
    "2026-12-01T11:07:00+00:00",   # Tue 08:07 BRT
    "2026-12-16T08:07:00-03:00",   # slot = 12-16 08:00 > LAST_SLOT
    "2026-12-16T11:07:00+00:00",
])
def test_slot_outside_window_exits_0_and_writes_nothing(root, now, capsys):
    rc, t = run(root, now=now)
    assert rc == 0
    assert not (root / "data").exists()
    assert t.calls == []
    assert "outside" in capsys.readouterr().out


def test_last_slot_itself_is_inside_the_window(root):
    rc, _ = run(root, now="2026-12-15T23:07:00+00:00")  # 20:07 BRT on the last day
    assert rc == 0
    assert slots_status(root)[-1] == ("2026-12-15T20:00", "error")


def test_default_window_is_2_to_15_dec_ten_weekdays_forty_slots():
    assert round_runner.FIRST_SLOT == "2026-12-02T08:00"
    assert round_runner.LAST_SLOT == "2026-12-15T20:00"
    slots = round_runner.slots_before(round_runner.FIRST_SLOT, "2026-12-16T00:00")
    assert len(slots) == 40
    assert sorted({s[:10] for s in slots}) == [
        "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08",
        "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15"]


def test_first_and_last_slot_come_from_env(root):
    env = {"FIRST_SLOT": "2026-12-07T12:00", "LAST_SLOT": "2026-12-07T16:00"}
    rc, _ = run(root, now="2026-12-07T16:07:00-03:00", env=env)
    assert rc == 0
    assert slots_status(root) == [("2026-12-07T12:00", "missed"), ("2026-12-07T16:00", "error")]
    rc, t = run(root, now="2026-12-07T20:07:00-03:00", env=env)
    assert rc == 0 and t.calls == [] and len(rows(root)) == 2


def test_now_and_slot_override_via_env(root):
    env = {"ROUND_NOW": "2026-12-02T08:07:00-03:00"}
    rc, _ = run(root, env=env)
    assert slots_status(root) == [("2026-12-02T08:00", "error")]
    env = {"ROUND_NOW": "2026-12-02T12:30:00-03:00", "ROUND_SLOT": "2026-12-02T12:00"}
    run(root, env=env)
    assert slots_status(root)[-1] == ("2026-12-02T12:00", "error")


# ------------------------------------------------------------------ --test
def test_test_mode_writes_only_data_test_and_ignores_guards_and_missed(root):
    rc, _ = run(root, "--test", "--force", now="2026-12-26T09:00:00-03:00")  # far outside window
    assert rc == 0
    assert not (root / "data").exists()
    assert slots_status(root, "data_test") == [("2026-12-26T08:00", "error")]
    assert (root / "data_test" / "ids" / "2026-12-26T08:00.json").exists()
    # repeated with --force: a second row, still only in data_test, still no missed rows
    run(root, "--test", "--force", now="2026-12-26T09:05:00-03:00")
    assert slots_status(root, "data_test") == [("2026-12-26T08:00", "error")] * 2
    assert not (root / "data").exists()


def test_force_requires_test_mode(root):
    with pytest.raises(SystemExit) as e:
        run(root, "--force", now="2026-12-02T08:07:00-03:00")
    assert e.value.code != 0
    assert not (root / "data").exists()


# ------------------------------------------------------------------ exit codes
def test_coleta_exit_code_is_propagated_after_marking_missed(root):
    (root / "painel.json").unlink()  # coleta returns 2 (bug-class failure)
    rc, _ = run(root, now="2026-12-02T12:10:00-03:00")
    assert rc == 2
    assert slots_status(root) == [("2026-12-02T08:00", "missed")]  # gap rows still written


def test_partial_api_failure_exits_0(root):
    rc, _ = run(root, now="2026-12-02T08:07:00-03:00")
    assert rc == 0
    assert rows(root)[0]["status"] == "error"
