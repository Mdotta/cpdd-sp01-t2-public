"""Tests for analysis/analyze.py: pure functions on tiny hand-made rounds, no network."""
import csv
import json
from datetime import datetime

import pytest

from analysis import analyze as an

COLS = ["slot", "started_at", "finished_at", "duration_s", "status", "n_calls", "n_errors", "n_retries",
        "notes"]


def row(slot, started, finished=None, **kw):
    r = {"slot": slot, "started_at": started, "finished_at": finished or started,
         "duration_s": "40", "status": "ok", "n_calls": "30", "n_errors": "0", "n_retries": "0",
         "notes": ""}
    r.update(kw)
    return r


def rnd(slot, started, apresentadas=(), agenda=None, finished=None, **kw):
    """Round with a Câmara presented list [(id, dataApresentacao)] and optional Senado agenda."""
    ids = {"slot": slot, "today": started[:10],
           "camara_apresentadas": [{"id": i, "dataApresentacao": d} for i, d in apresentadas],
           "senado_agenda": agenda or {}}
    return an.Round.from_row(row(slot, started + "-03:00", finished and finished + "-03:00", **kw), ids)


def write_rounds(tmp_path, rows):
    d = tmp_path / "data"
    (d / "ids").mkdir(parents=True)
    with open(d / "rounds.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in COLS})
    return d


# ---------------------------------------------------------------- degraded rounds
def test_degraded_detection_from_csv(tmp_path):
    d = write_rounds(tmp_path, [
        row("2026-12-02T08:00", "2026-12-02T08:00:30-03:00", "2026-12-02T08:01:10-03:00"),
        row("2026-12-02T12:00", "2026-12-02T12:00:00-03:00", "2026-12-02T12:05:00-03:00"),      # span 300 s
        row("2026-12-02T16:00", "2026-12-02T16:02:00-03:00", "2026-12-02T16:02:40-03:00"),      # 2 min late
        row("2026-12-02T20:00", "2026-12-02T20:01:00-03:00", "2026-12-02T20:02:30-03:00"),      # 60 s late, span 90
        row("2026-12-03T08:00", "2026-12-03T08:00:00-03:00", "2026-12-03T08:00:00-03:00", status="missed"),
        row("2026-12-03T12:00", "2026-12-03T12:30:00-03:00", "2026-12-03T12:31:00-03:00"),      # first row, late
        row("2026-12-03T12:00", "2026-12-03T12:00:10-03:00", "2026-12-03T12:00:50-03:00"),      # last row wins
    ])
    rounds = an.load_rounds(d)
    by = {r.slot: r for r in rounds}
    assert len(rounds) == 5                                  # missed row dropped, duplicate collapsed
    assert [r.degraded for r in rounds] == [False, True, True, False, False]
    assert by["2026-12-02T12:00"].span_s == 300
    assert "wall span" in by["2026-12-02T12:00"].degraded_reasons[0]
    assert "after slot" in by["2026-12-02T16:00"].degraded_reasons[0]
    assert by["2026-12-03T12:00"].started.minute == 0         # the last duplicate was kept
    assert by["2026-12-02T08:00"].started.utcoffset().total_seconds() == -3 * 3600


def test_degraded_uses_span_limit_exactly():
    ok = rnd("2026-12-02T08:00", "2026-12-02T08:00:00", finished="2026-12-02T08:02:30")
    bad = rnd("2026-12-02T12:00", "2026-12-02T12:00:00", finished="2026-12-02T12:02:31")
    assert not ok.degraded and bad.degraded


# --------------------------------------------------------------------- statistics
def test_percentile_and_describe():
    assert an.percentile([1, 2, 3, 4], 50) == 2.5
    assert an.percentile([0, 10], 90) == 9
    assert an.percentile([5], 90) == 5
    d = an.describe([1, 2, 3, 10])
    assert (d["n"], d["min"], d["max"], d["median"], d["mean"]) == (4, 1, 10, 2.5, 4)
    assert an.describe([])["n"] == 0 and an.describe([])["median"] is None


def test_parse_stamp_resolutions():
    dt, date_only = an.parse_stamp("2026-12-02T18:02:58.14")
    assert (dt.hour, dt.minute, date_only) == (18, 2, False)
    assert an.parse_stamp("2026-12-03T00:00")[1] is True
    assert an.parse_stamp("2026-12-03T10:05")[1] is False
    assert an.parse_stamp("") == (None, False)
    assert an.parse_stamp("2026-12-03T10:05")[0].utcoffset().total_seconds() == -3 * 3600


# ------------------------------------------------------- real-change classification
P0 = datetime.fromisoformat("2026-12-04T12:00:00-03:00")
P1 = datetime.fromisoformat("2026-12-04T16:00:10-03:00")


def cls(house, prev, cur):
    base = {"last_movement_at": "", "sequencia": "", "situacao": ""}
    return an.classify_change(house, "1", {**base, **prev}, {**base, **cur}, P0, P1)


def test_situacao_change_is_real_with_fresh_stamp():
    c = cls("camara", {"situacao": "A", "sequencia": "5", "last_movement_at": "2026-11-25T10:00"},
            {"situacao": "B", "sequencia": "5", "last_movement_at": "2026-12-04T12:32"})
    assert c.real and c.situacao_changed and not c.seq_increased
    assert c.stamp_class == "fresh"


def test_sequencia_increase_is_real_even_without_situacao_change():
    c = cls("camara", {"situacao": "A", "sequencia": "5", "last_movement_at": "2026-11-25T10:00"},
            {"situacao": "A", "sequencia": "6", "last_movement_at": "2026-12-04T15:00"})
    assert c.real and c.seq_increased and not c.situacao_changed
    assert c.stamp_class == "fresh"


def test_sequencia_decrease_or_equal_is_not_real():
    c = cls("camara", {"situacao": "A", "sequencia": "6"}, {"situacao": "A", "sequencia": "5"})
    assert not c.real
    assert not cls("camara", {"situacao": "A", "sequencia": "6"}, {"situacao": "A", "sequencia": "6"}).real


def test_empty_situacao_is_its_own_type_not_a_real_change():
    c = cls("camara", {"situacao": "", "sequencia": "7", "last_movement_at": "2026-11-25T17:52"},
            {"situacao": "Aguardando", "sequencia": "7", "last_movement_at": "2026-11-25T17:52"})
    assert c.empty_to_filled and not c.situacao_changed and not c.real and c.any_change
    c2 = cls("camara", {"situacao": "A"}, {"situacao": ""})
    assert c2.filled_to_empty and not c2.real


def test_empty_to_filled_with_sequencia_increase_is_real_but_date_only():
    c = cls("camara", {"situacao": "", "sequencia": "7", "last_movement_at": "2026-12-01T14:49"},
            {"situacao": "X", "sequencia": "12", "last_movement_at": "2026-12-04T00:00"})
    assert c.real and c.empty_to_filled and c.stamp_class == "date_only"


def test_silent_change_with_old_stamp_is_real_but_silent():
    c = cls("camara", {"situacao": "A", "sequencia": "5", "last_movement_at": "2026-12-01T15:04"},
            {"situacao": "B", "sequencia": "5", "last_movement_at": "2026-12-01T15:04"})
    assert c.real and c.stamp_class == "silent"


def test_moved_stamp_older_than_previous_round_is_lagged_not_silent():
    c = cls("camara", {"situacao": "A", "sequencia": "5", "last_movement_at": "2026-12-01T15:04"},
            {"situacao": "A", "sequencia": "6", "last_movement_at": "2026-12-04T11:30"})
    assert c.real and c.stamp_class == "lagged"


def test_stamp_after_round_start_and_missing_stamp():
    fut = cls("camara", {"situacao": "A"}, {"situacao": "B", "last_movement_at": "2026-12-04T17:00"})
    assert fut.stamp_class == "future"
    assert cls("camara", {"situacao": "A"}, {"situacao": "B"}).stamp_class == "missing"


def test_senado_touch_vs_situacao_change():
    touch = cls("senado", {"situacao": "X", "last_movement_at": "2026-12-04T10:00:01.5"},
                {"situacao": "X", "last_movement_at": "2026-12-04T14:41:32.123"})
    assert touch.touch and not touch.real and touch.any_change
    real = cls("senado", {"situacao": "X", "last_movement_at": "2026-12-04T10:00:01.5"},
               {"situacao": "Y", "last_movement_at": "2026-12-04T14:41:32.123"})
    assert real.real and not real.touch and real.stamp_class == "fresh"
    quiet = cls("senado", {"situacao": "X", "last_movement_at": "2026-12-04T10:00:01.5"},
                {"situacao": "X", "last_movement_at": "2026-12-04T10:00:01.5"})
    assert not quiet.any_change


# --------------------------------------------------------------------- interval types
def test_interval_types():
    r = lambda slot: rnd(slot, slot + ":05")  # noqa: E731
    f = an.interval_type
    assert f(r("2026-12-02T08:00"), r("2026-12-02T12:00")) == "08->12"
    assert f(r("2026-12-02T12:00"), r("2026-12-02T16:00")) == "12->16"
    assert f(r("2026-12-02T16:00"), r("2026-12-02T20:00")) == "16->20"
    assert f(r("2026-12-03T20:00"), r("2026-12-04T08:00")) == "20->08"
    assert f(r("2026-12-04T20:00"), r("2026-12-07T08:00")) == "Fri20->Mon08"
    assert f(r("2026-12-02T08:00"), r("2026-12-02T16:00")) == "other"
    assert f(r("2026-12-03T16:00"), r("2026-12-04T08:00")) == "other"


# ------------------------------------------------------------- new proposals: delay
def _day(d, hh, mm, ap, **kw):
    s = f"2026-12-{d:02d}T{hh:02d}:00"
    return rnd(s, f"2026-12-{d:02d}T{hh:02d}:{mm:02d}:00", ap, **kw)


def test_first_seen_delay_and_subset_simulation():
    pres = ("100", "2026-12-03T10:30")
    rounds = [
        _day(3, 8, 0, []),
        _day(3, 12, 0, [pres]),                # first seen 1.5 h after presentation
        _day(3, 16, 0, [pres]),
        _day(3, 20, 0, [pres]),
        _day(4, 8, 0, [pres]),
    ]
    res = an.new_proposals(rounds, ref_round=rounds[0], universe=rounds)
    assert res["n_analysed"] == 1
    assert res["delay_h"]["median"] == 1.5
    sim = res["simulation"]
    assert sim["4/day (08,12,16,20)"]["median"] == 1.5
    assert sim["2/day (08,16)"]["median"] == 5.5                         # next 08/16 round is 16:00
    assert sim["2/day (08,20)"]["median"] == 9.5
    assert sim["1/day (08)"]["median"] == 21.5                           # next day 08:00
    assert sim["1/day (08)"]["n_unresolved"] == 0


def test_subset_simulation_counts_ids_that_left_the_window_as_unseen():
    pres = ("100", "2026-12-03T10:30")
    rounds = [
        _day(3, 8, 0, []),
        _day(3, 12, 0, [pres]),
        _day(4, 8, 0, [pres]),
        _day(5, 8, 0, []),                    # window is yesterday..today: Dec 3 is gone
    ]
    sim = an.new_proposals(rounds, ref_round=rounds[0], universe=rounds)["simulation"]
    assert sim["1/day (08)"]["n"] == 1 and sim["1/day (08)"]["median"] == 21.5
    rounds2 = [_day(3, 8, 0, []), _day(3, 12, 0, [pres]), _day(5, 8, 0, [])]
    sim2 = an.new_proposals(rounds2, ref_round=rounds2[0], universe=rounds2)["simulation"]
    assert sim2["1/day (08)"]["n"] == 0 and sim2["1/day (08)"]["n_unresolved"] == 1


def test_new_proposal_exclusions():
    pre = ("1", "2026-12-04T09:00")           # present in the first round: pre-existing
    sat = ("2", "2026-12-05T10:00")
    sun = ("3", "2026-12-06T10:00")
    dateonly = ("4", "2026-12-07T00:00")
    good = ("5", "2026-12-07T07:30")
    rounds = [
        rnd("2026-12-04T12:00", "2026-12-04T12:00:10", [pre]),
        rnd("2026-12-07T08:00", "2026-12-07T08:00:10", [pre, sat, sun, dateonly, good]),
        rnd("2026-12-07T12:00", "2026-12-07T12:00:10", [pre, sat, sun, dateonly, good]),
    ]
    res = an.new_proposals(rounds, ref_round=rounds[0], universe=rounds)
    ex = res["exclusions"]
    assert (ex["pre_existing"], ex["presented_saturday"], ex["presented_sunday"], ex["date_only"]) == (1, 1, 1, 1)
    assert res["n_seen"] == 5 and res["n_analysed"] == 1
    assert res["delay_h"]["n"] == 1
    assert res["delay_h"]["median"] == pytest.approx(0.503, abs=0.001)      # 07:30 -> 08:00:10


def test_new_proposal_delay_is_measured_from_started_at_and_split_by_hour():
    day = ("1", "2026-12-08T10:00")
    night = ("2", "2026-12-08T22:30")
    rounds = [
        rnd("2026-12-08T08:00", "2026-12-08T08:00:00", []),
        rnd("2026-12-08T12:00", "2026-12-08T12:30:00", [day]),                 # 2.5 h, started late
        rnd("2026-12-08T20:00", "2026-12-08T20:00:00", [day]),
        rnd("2026-12-09T08:00", "2026-12-09T08:00:00", [day, night]),          # 9.5 h overnight
    ]
    res = an.new_proposals(rounds, ref_round=rounds[0], universe=rounds)
    assert sorted(res["delays_h_list"]) == [2.5, 9.5]
    assert res["by_window"]["08-20h"]["median"] == 2.5
    assert res["by_window"]["20-08h"]["median"] == 9.5
    assert res["share_le_4h"] == 0.5
    assert res["by_hour"]["22"]["n"] == 1


# ---------------------------------------------------------------- detection delay
def _panel_item(slot_vals):
    return {s: {"house": "camara", "id": "9", "last_movement_at": ts, "sequencia": str(seq),
                "situacao": sit, "fetch_ok": "1"} for s, (ts, seq, sit) in slot_vals.items()}


def _events_fixture():
    rounds = [rnd(f"2026-12-02T{h:02d}:00", f"2026-12-02T{h:02d}:00:05") for h in (8, 12, 16, 20)]
    rounds.append(rnd("2026-12-03T08:00", "2026-12-03T08:00:05"))
    vals = {
        "2026-12-02T08:00": ("2026-11-20T10:00", 1, "A"),
        "2026-12-02T12:00": ("2026-11-20T10:00", 1, "A"),
        "2026-12-02T16:00": ("2026-12-02T13:00", 2, "A"),            # event 13:00, first visible 16:00
        "2026-12-02T20:00": ("2026-12-02T13:00", 2, "A"),
        "2026-12-03T08:00": ("2026-12-02T21:00", 3, "B"),            # event 21:00, first visible next 08:00
    }
    panel = {s: {("camara", "9"): v} for s, v in _panel_item(vals).items()}
    return rounds, panel


def test_real_events_and_subset_detection_delay():
    rounds, panel = _events_fixture()
    intervals = an.build_intervals(rounds, panel)
    events = an.real_events(intervals)
    assert [e.change.stamp_class for e in events] == ["fresh", "fresh"]
    assert [e.round.slot for e in events] == ["2026-12-02T16:00", "2026-12-03T08:00"]
    delays, unresolved = an.simulate_delays(events, rounds, (8, 12, 16, 20))
    assert unresolved == 0
    assert [round(x, 3) for x in delays] == [3.001, 11.001]
    # 2/day (08,16): event 1 seen at its own round 16:00; event 2 at 08:00 next day (unchanged)
    d2, _ = an.simulate_delays(events, rounds, (8, 16))
    assert [round(x, 3) for x in d2] == [3.001, 11.001]
    # 1/day (20): event 1 waits for 20:00 (7 h), event 2 has no 20:00 round afterwards -> unresolved
    d3, un3 = an.simulate_delays(events, rounds, (20,))
    assert [round(x, 3) for x in d3] == [7.001] and un3 == 1


def test_extra_wait_for_all_real_changes_needs_no_stamp():
    rounds, panel = _events_fixture()
    events = an.real_events(an.build_intervals(rounds, panel))
    extra, unresolved = an.simulate_extra_wait(events, rounds, (8, 20))
    # event 1: first visible 16:00 -> sim 20:00 (+4 h); event 2: 08:00 round exists (+0)
    assert [round(x, 3) for x in extra] == [4.0, 0.0] and unresolved == 0


def test_clean_variant_drops_degraded_rounds_from_intervals():
    rounds, panel = _events_fixture()
    late = rnd("2026-12-02T12:00", "2026-12-02T12:10:00")
    rounds[1] = late
    assert late.degraded
    clean = [r for r in rounds if not r.degraded]
    intervals = an.build_intervals(clean, panel)
    assert [i.kind for i in intervals] == ["other", "16->20", "20->08"]


# ------------------------------------------------------------ Senado ahead vs added
def _agenda(date, hora, materias, sessao="S1"):
    return {date: {"versao": "x", "sessoes": [{
        "codigo_sessao": sessao, "hora": hora, "situacao": "", "pauta_confirmada": "Sim",
        "materias": [{"codigo": m, "sigla": "PL", "numero": m, "ano": "2026"} for m in materias]}]}}


def test_senado_entries_ahead_vs_added_and_schedule_effect():
    d = "2026-12-03"
    rounds = [
        rnd("2026-12-02T08:00", "2026-12-02T08:00:05", agenda=_agenda(d, "14:00", [1])),            # pre-existing
        rnd("2026-12-02T12:00", "2026-12-02T12:00:05", agenda=_agenda(d, "14:00", [1, 2])),        # 2 ahead 26 h
        rnd("2026-12-02T16:00", "2026-12-02T16:00:05", agenda=_agenda(d, "14:00", [1, 2])),
        rnd("2026-12-02T20:00", "2026-12-02T20:00:05", agenda=_agenda(d, "14:00", [1, 2, 3])),     # 3 ahead 17.99 h
        rnd("2026-12-03T08:00", "2026-12-03T08:00:05", agenda=_agenda(d, "14:00", [1, 2, 3])),
        rnd("2026-12-03T16:00", "2026-12-03T16:00:05", agenda=_agenda(d, "14:00", [1, 2, 3, 4])),  # 4 added
    ]
    entries = an.agenda_entries(rounds, ref_round=rounds[0])
    by = {e.codigo: e for e in entries}
    assert set(by) == {2, 3, 4}                     # 1 was present at the first round
    assert by[2].ahead and by[3].ahead and not by[4].ahead
    assert by[2].lead_h == pytest.approx(26.0, abs=0.01)
    assert by[3].lead_h == pytest.approx(18.0, abs=0.01)
    assert by[4].lead_h < 0
    # 1/day (08): 2 and 3 first seen by the 08:00 round of Dec 3 (before 14:00): still ahead; 4 never
    assert an.ahead_under_schedule(entries, rounds, (8,)) == 2
    # 1/day (16): the 16:00 round on Dec 2 sees 2 (ahead) but 3 only at 16:00 on Dec 3 (after 14:00)
    assert an.ahead_under_schedule(entries, rounds, (16,)) == 1


def test_senado_agenda_key_includes_session_and_ignores_null_agenda():
    d = "2026-12-03"
    a1 = _agenda(d, "10:00", [7], sessao="A")
    a2 = _agenda(d, "15:00", [7], sessao="B")
    both = {d: {"versao": "x", "sessoes": a1[d]["sessoes"] + a2[d]["sessoes"]}}
    rounds = [
        rnd("2026-12-02T08:00", "2026-12-02T08:00:05", agenda={d: None}),
        rnd("2026-12-02T12:00", "2026-12-02T12:00:05", agenda=a1),
        rnd("2026-12-02T16:00", "2026-12-02T16:00:05", agenda=both),
    ]
    entries = an.agenda_entries(rounds, ref_round=rounds[0])
    assert sorted((e.sessao, e.first_round.slot[11:13]) for e in entries) == [("A", "12"), ("B", "16")]


def test_agenda_first_appearance_per_date():
    rounds = [
        rnd("2026-12-02T08:00", "2026-12-02T08:00:05", agenda={"2026-12-04": {"versao": "", "sessoes": []}}),
        rnd("2026-12-02T20:00", "2026-12-02T20:00:05", agenda=_agenda("2026-12-04", "10:00", [1, 2])),
        rnd("2026-12-03T08:00", "2026-12-03T08:00:05", agenda=_agenda("2026-12-04", "10:00", [1, 2, 3])),
    ]
    res = an.agenda_first_appearance(rounds, ref_round=rounds[0])
    assert res["dates"]["2026-12-04"]["round"] == "2026-12-02T20:00"
    assert res["dates"]["2026-12-04"]["days_ahead"] == 2
    assert res["dates"]["2026-12-04"]["n_materias"] == 2


# ------------------------------------------------------------------ pauta Câmara
def test_camara_deliberative_pauta_lead_and_schedule():
    def ev(n, start="2026-12-08T14:00"):
        return [{"id": 9, "dataHoraInicio": start, "descricaoTipo": "Sessão Deliberativa Extraordinária",
                 "n_itens": n},
                {"id": 8, "dataHoraInicio": start, "descricaoTipo": "Sessão Não Deliberativa Solene",
                 "n_itens": 5}]
    def r(slot, started, n):
        x = rnd(slot, started)
        x.ids["camara_plenario_eventos"] = ev(n)
        return x
    rounds = [r("2026-12-08T08:00", "2026-12-08T08:00:05", 0), r("2026-12-08T12:00", "2026-12-08T12:00:05", 7),
              r("2026-12-08T16:00", "2026-12-08T16:00:05", 20), r("2026-12-08T20:00", "2026-12-08T20:00:05", 48)]
    res = an.camara_pauta(rounds, ref_round=rounds[0])
    assert res["n_events"] == 1                      # only the deliberative one
    e = res["events"][0]
    assert e["max_items"] == 48 and e["first_items_round"] == "2026-12-08T12:00"
    assert e["lead_h"] == pytest.approx(2.0, abs=0.01)
    assert res["schedules"]["4/day (08,12,16,20)"]["n_before_start"] == 1
    assert res["schedules"]["2/day (08,16)"]["n_before_start"] == 0     # first sees it at 16:00, after 14:00
    assert res["schedules"]["3/day (08,12,16)"]["n_before_start"] == 1


# ------------------------------------------------------------------ rounds sheet
def test_rounds_sheet_row_has_panel_columns_and_agenda_list():
    r = an.Round.from_row(row("2026-12-02T08:00", "2026-12-02T08:46:00-03:00", "2026-12-02T08:47:00-03:00",
                              camara_apresentadas_count="3", camara_tramitacao_count="9"),
                          {"today": "2026-12-02", "senado_agenda": {
                              "2026-12-02": {"sessoes": [{"materias": [
                                  {"codigo": 1, "sigla": "PL", "numero": 10, "ano": "2026"},
                                  {"codigo": 1, "sigla": "PL", "numero": 10, "ano": "2026"},
                                  {"codigo": 2, "sigla": "PEC", "numero": 1, "ano": "2025"}]}]}}})
    panel = {r.slot: {("camara", "11"): {"last_movement_at": "2026-12-01T10:00"},
                      ("senado", "22"): {"last_movement_at": "2026-12-02T01:02:03.4"}}}
    cols = an.sheet_columns([("camara", "11"), ("senado", "22")])
    assert cols[:7] == ["slot", "started_at", "finished_at", "duration_s", "n_calls",
                        "camara_apresentadas_count", "camara_tramitacao_count"]
    assert cols[7:9] == ["camara_11", "senado_22"] and cols[-4:] == ["senado_materias_hoje", "n_errors", "degraded", "notes"]
    out = an.sheet_row(r, panel[r.slot], [("camara", "11"), ("senado", "22")])
    assert out["camara_11"] == "2026-12-01T10:00" and out["senado_22"] == "2026-12-02T01:02:03.4"
    assert out["senado_materias_hoje"] == "PL 10/2026;PEC 1/2025"
    assert out["degraded"] == 1 and "after slot" in out["notes"]
    assert out["camara_apresentadas_count"] == "3"


def test_camara_pauta_start_comes_from_the_universe_not_the_subset():
    def r(slot, started, n, start):
        x = rnd(slot, started)
        x.ids["camara_plenario_eventos"] = [{"id": 9, "dataHoraInicio": start, "n_itens": n,
                                             "descricaoTipo": "Sessão Deliberativa"}]
        return x
    full = [r("2026-12-08T08:00", "2026-12-08T08:00:05", 0, "2026-12-08T14:00"),
            r("2026-12-08T12:00", "2026-12-08T12:00:05", 5, "2026-12-08T14:00"),
            r("2026-12-08T16:00", "2026-12-08T16:00:05", 9, "2026-12-08T15:30")]    # start moved later
    subset = [full[0], full[1]]
    res = an.camara_pauta(subset, ref_round=full[0], universe=full)
    assert res["events"][0]["start_last_published"] == "2026-12-08T15:30"
    assert res["events"][0]["lead_h"] == pytest.approx(3.5, abs=0.01)
