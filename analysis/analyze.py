#!/usr/bin/env python3
"""Collection frequency analysis: how often does Câmara/Senado data change, and what would other schedules cost?

Reads data/rounds.csv, data/panel_long.csv and data/ids/<slot>.json (read-only) and writes
results.md, results.json and rounds_sheet.csv. Stdlib only. Definitions: a "real" change is a
`situacao` change (both values non-empty) or a Câmara `sequencia` increase; a Senado "touch" is a
moved stamp without a `situacao` change; "silent" and "empty/filled" changes are described below.

    python3 analysis/analyze.py [--data data] [--out analysis]

Every figure is computed for two sets of rounds: "all" (every round, degraded ones included) and
"clean" (degraded rounds removed; they are treated as unavailable, so intervals that span one are
longer and a schedule simulation cannot use them).
"""
from __future__ import annotations

import argparse
import csv
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Sao_Paulo")
SPAN_LIMIT_S = 150      # wall span (finished - started) above this: degraded
LATE_LIMIT_S = 60       # started later than this after the nominal slot: degraded
SCHEDULES = {
    "4/day (08,12,16,20)": (8, 12, 16, 20),
    "3/day (08,12,16)": (8, 12, 16),
    "3/day (08,16,20)": (8, 16, 20),
    "3/day (08,12,20)": (8, 12, 20),
    "2/day (08,16)": (8, 16),
    "2/day (12,20)": (12, 20),
    "2/day (08,20)": (8, 20),
    "1/day (08)": (8,),
    "1/day (20)": (20,),
}
INTERVAL_KINDS = ["08->12", "12->16", "16->20", "20->08", "Fri20->Mon08", "other"]
INTRADAY = ("08->12", "12->16", "16->20")
VARIANTS = ("all", "clean")
STAMP_CLASSES = ("fresh", "date_only", "silent", "lagged", "future", "missing")
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


# ------------------------------------------------------------------------ statistics
def percentile(values, q: float) -> float:
    """Linear-interpolation percentile (the numpy default), q in 0..100."""
    v = sorted(values)
    if len(v) == 1:
        return v[0]
    pos = (len(v) - 1) * q / 100
    lo = int(pos)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (pos - lo)


def describe(values) -> dict:
    v = list(values)
    if not v:
        return {"n": 0, "mean": None, "median": None, "p90": None, "min": None, "max": None}
    return {"n": len(v), "mean": round(sum(v) / len(v), 3), "median": round(percentile(v, 50), 3),
            "p90": round(percentile(v, 90), 3), "min": round(min(v), 3), "max": round(max(v), 3)}


def share(values, pred) -> float | None:
    v = list(values)
    return round(sum(1 for x in v if pred(x)) / len(v), 4) if v else None


def delay_stats(delays, n_unresolved: int = 0) -> dict:
    d = describe(delays)
    d.update(share_le_4h=share(delays, lambda x: x <= 4), share_gt_8h=share(delays, lambda x: x > 8),
             n_unresolved=n_unresolved)
    return d


# --------------------------------------------------------------------------- rounds
@dataclass
class Round:
    slot: str
    started: datetime
    finished: datetime
    row: dict
    ids: dict
    degraded_reasons: list = field(default_factory=list)

    @classmethod
    def from_row(cls, row: dict, ids: dict) -> "Round":
        r = cls(row["slot"], datetime.fromisoformat(row["started_at"]),
                datetime.fromisoformat(row["finished_at"]), row, ids)
        if r.span_s > SPAN_LIMIT_S:
            r.degraded_reasons.append(f"wall span {r.span_s:.0f} s > {SPAN_LIMIT_S} s")
        if r.late_s > LATE_LIMIT_S:
            r.degraded_reasons.append(f"started {r.late_s / 60:.1f} min after slot")
        return r

    @property
    def degraded(self) -> bool:
        return bool(self.degraded_reasons)

    @property
    def span_s(self) -> float:
        return (self.finished - self.started).total_seconds()

    @property
    def late_s(self) -> float:
        return (self.started - datetime.fromisoformat(self.slot).replace(tzinfo=TZ)).total_seconds()

    @property
    def slot_hour(self) -> int:
        return int(self.slot[11:13])

    def num(self, key: str) -> float:
        v = self.row.get(key, "")
        return float(v) if v not in ("", None) else 0.0


def load_rounds(data_dir) -> list[Round]:
    """One Round per slot (last real row wins, `missed` rows dropped), sorted by started_at."""
    data_dir = Path(data_dir)
    last: dict[str, dict] = {}
    with open(data_dir / "rounds.csv", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r.get("status") == "missed" or not r.get("started_at"):
                continue
            last[r["slot"]] = r
    out = []
    for slot, r in last.items():
        p = data_dir / "ids" / f"{slot}.json"
        out.append(Round.from_row(r, json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}))
    return sorted(out, key=lambda x: x.started)


def load_panel(data_dir) -> dict:
    """{slot: {(house, id): row}} in file order (last row wins for a repeated slot/item)."""
    panel: dict = {}
    with open(Path(data_dir) / "panel_long.csv", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            panel.setdefault(r["slot"], {})[(r["house"], r["id"])] = r
    return panel


# ------------------------------------------------------------------ change detection
def parse_stamp(s: str):
    """(aware datetime in BRT or None, date_only). A 00:00:00 time means day resolution only."""
    if not s:
        return None, False
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt, (dt.hour, dt.minute, dt.second, dt.microsecond) == (0, 0, 0, 0)


@dataclass(frozen=True)
class Change:
    house: str
    id: str
    situacao_changed: bool      # real: both non-empty and different
    empty_to_filled: bool       # empty -> filled situacao
    filled_to_empty: bool       # filled -> empty situacao
    seq_increased: bool         # Câmara sequencia increased
    stamp_moved: bool
    stamp: datetime | None
    stamp_class: str            # fresh | date_only | silent | lagged | future | missing

    @property
    def real(self) -> bool:
        return self.situacao_changed or self.seq_increased

    @property
    def touch(self) -> bool:    # Senado stamp moved, situacao did not
        return self.house == "senado" and self.stamp_moved and not self.situacao_changed

    @property
    def any_change(self) -> bool:
        return self.real or self.touch or self.empty_to_filled or self.filled_to_empty

    @property
    def label(self) -> str:
        parts = []
        if self.situacao_changed:
            parts.append("situacao")
        if self.seq_increased:
            parts.append("sequencia")
        if not parts and self.touch:
            parts.append("senado_touch")
        if not self.real:
            if self.empty_to_filled:
                parts.append("empty_to_filled")
            if self.filled_to_empty:
                parts.append("filled_to_empty")
        return "+".join(parts)


def _int(s):
    try:
        return int(s)
    except (TypeError, ValueError):
        return None


def classify_change(house: str, item_id, prev: dict, cur: dict, prev_started: datetime,
                    cur_started: datetime) -> Change:
    ps, cs = prev.get("situacao", ""), cur.get("situacao", "")
    a, b = _int(prev.get("sequencia")), _int(cur.get("sequencia"))
    stamp, date_only = parse_stamp(cur.get("last_movement_at", ""))
    if stamp is None:
        sclass = "missing"
    elif date_only:
        sclass = "date_only"
    elif stamp <= prev_started:
        # silent: the stamp did not move; lagged: it moved but to a time before the previous round
        sclass = "lagged" if prev.get("last_movement_at", "") != cur.get("last_movement_at", "") else "silent"
    elif stamp > cur_started:
        sclass = "future"
    else:
        sclass = "fresh"
    return Change(
        house=house, id=str(item_id),
        situacao_changed=bool(ps and cs and ps != cs),
        empty_to_filled=not ps and bool(cs), filled_to_empty=bool(ps) and not cs,
        seq_increased=a is not None and b is not None and b > a,
        stamp_moved=prev.get("last_movement_at", "") != cur.get("last_movement_at", ""),
        stamp=stamp, stamp_class=sclass)


def interval_type(a: Round, b: Round) -> str:
    da, db = date.fromisoformat(a.slot[:10]), date.fromisoformat(b.slot[:10])
    gap = (db - da).days
    ha, hb = a.slot_hour, b.slot_hour
    if gap == 0 and (ha, hb) in ((8, 12), (12, 16), (16, 20)):
        return f"{ha:02d}->{hb:02d}"
    if ha == 20 and hb == 8:
        if gap == 1:
            return "20->08"
        if gap == 3 and da.weekday() == 4:
            return "Fri20->Mon08"
    return "other"


@dataclass
class Interval:
    a: Round
    b: Round
    kind: str
    n_items: dict           # {"camara": n, "senado": n} item pairs with both fetches ok
    changes: list           # Change objects with any_change

    @property
    def hours(self) -> float:
        return (self.b.started - self.a.started).total_seconds() / 3600


def build_intervals(rounds: list[Round], panel: dict) -> list[Interval]:
    out = []
    for a, b in zip(rounds, rounds[1:]):
        pa, pb = panel.get(a.slot, {}), panel.get(b.slot, {})
        n_items = {"camara": 0, "senado": 0}
        changes = []
        for key, ra in pa.items():
            rb = pb.get(key)
            if rb is None or str(ra.get("fetch_ok", "1")) == "0" or str(rb.get("fetch_ok", "1")) == "0":
                continue
            n_items[key[0]] += 1
            c = classify_change(key[0], key[1], ra, rb, a.started, b.started)
            if c.any_change:
                changes.append(c)
        out.append(Interval(a, b, interval_type(a, b), n_items, changes))
    return out


@dataclass
class Event:
    change: Change
    prev_round: Round
    round: Round        # first round (of the set) in which the change is visible
    kind: str


def real_events(intervals: list[Interval]) -> list[Event]:
    return [Event(c, iv.a, iv.b, iv.kind) for iv in intervals for c in iv.changes if c.real]


# ------------------------------------------------------------------------ simulation
def first_round_at_or_after(rounds, hours, t: datetime, pred=None):
    for r in rounds:
        if r.started >= t and r.slot_hour in hours and (pred is None or pred(r)):
            return r
    return None


def simulate_delays(events: list[Event], rounds: list[Round], hours) -> tuple[list[float], int]:
    """Hours from the event stamp to the first schedule round at or after the actual first-visible
    round, for events with a fresh minute stamp. Second value: events no schedule round reaches."""
    delays, unresolved = [], 0
    for e in events:
        if e.change.stamp_class != "fresh":
            continue
        r = first_round_at_or_after(rounds, hours, e.round.started)
        if r is None:
            unresolved += 1
        else:
            delays.append((r.started - e.change.stamp).total_seconds() / 3600)
    return delays, unresolved


def simulate_extra_wait(events: list[Event], rounds: list[Round], hours) -> tuple[list[float], int]:
    """Hours between the actual first-visible round and the schedule round, for every real change."""
    extra, unresolved = [], 0
    for e in events:
        r = first_round_at_or_after(rounds, hours, e.round.started)
        if r is None:
            unresolved += 1
        else:
            extra.append((r.started - e.round.started).total_seconds() / 3600)
    return extra, unresolved


# --------------------------------------------------------------- 1. cost per round
def cost(rounds: list[Round]) -> dict:
    by_hour = {}
    for h in sorted({r.slot_hour for r in rounds}):
        rs = [r for r in rounds if r.slot_hour == h]
        by_hour[f"{h:02d}"] = {
            "n": len(rs), "mean_n_calls": round(sum(r.num("n_calls") for r in rs) / len(rs), 2),
            "mean_duration_s": round(sum(r.num("duration_s") for r in rs) / len(rs), 2),
            "mean_wall_span_s": round(sum(r.span_s for r in rs) / len(rs), 2)}
    return {"n_rounds": len(rounds),
            "n_calls": describe(r.num("n_calls") for r in rounds),
            "duration_s": describe(r.num("duration_s") for r in rounds),
            "wall_span_s": describe(r.span_s for r in rounds),
            "errors_total": int(sum(r.num("n_errors") for r in rounds)),
            "retries_total": int(sum(r.num("n_retries") for r in rounds)),
            "calls_total": int(sum(r.num("n_calls") for r in rounds)),
            "by_slot_hour": by_hour}


# ------------------------------------------------------------ 2. new Câmara proposals
def _camara_ids(r: Round) -> list:
    return r.ids.get("camara_apresentadas") or []


def new_proposals(rounds: list[Round], ref_round: Round, universe: list[Round]) -> dict:
    """First round in which each presented id shows up vs its dataApresentacao.

    `ref_round` is the first round of the whole collection: ids already in it are pre-existing.
    `universe` (all rounds) fixes the set of ids; ids a variant never sees are counted apart.
    """
    pres: dict = {}
    for r in universe:
        for p in _camara_ids(r):
            pres.setdefault(p["id"], p["dataApresentacao"])
    ref_ids = {p["id"] for p in _camara_ids(ref_round)}
    presence = {r.slot: {p["id"] for p in _camara_ids(r)} for r in rounds}
    first: dict = {}
    for r in rounds:
        for i in presence[r.slot]:
            first.setdefault(i, r)
    ex = {"pre_existing": 0, "presented_saturday": 0, "presented_sunday": 0, "date_only": 0,
          "not_seen_in_set": 0}
    recs = []
    for i, ds in pres.items():
        dt, date_only = parse_stamp(ds)
        if i in ref_ids:
            ex["pre_existing"] += 1
        elif dt.weekday() == 5:
            ex["presented_saturday"] += 1
        elif dt.weekday() == 6:
            ex["presented_sunday"] += 1
        elif date_only:
            ex["date_only"] += 1
        elif i not in first:
            ex["not_seen_in_set"] += 1
        else:
            recs.append({"id": i, "presented": ds, "hour": dt.hour, "first": first[i],
                         "delay_h": (first[i].started - dt).total_seconds() / 3600})
    delays = [x["delay_h"] for x in recs]

    def block(vals):
        d = describe(vals)
        d.update(share_le_1h=share(vals, lambda x: x <= 1), share_le_4h=share(vals, lambda x: x <= 4),
                 share_gt_8h=share(vals, lambda x: x > 8))
        return d

    by_hour = {}
    for h in sorted({x["hour"] for x in recs}):
        v = [x["delay_h"] for x in recs if x["hour"] == h]
        by_hour[f"{h:02d}"] = {"n": len(v), "median_h": describe(v)["median"], "max_h": describe(v)["max"]}
    sim = {}
    for name, hours in SCHEDULES.items():
        d, un = [], 0
        for x in recs:
            r = first_round_at_or_after(rounds, hours, x["first"].started,
                                        pred=lambda rr, i=x["id"]: i in presence[rr.slot])
            if r is None:
                un += 1
            else:
                d.append((r.started - parse_stamp(x["presented"])[0]).total_seconds() / 3600)
        sim[name] = delay_stats(d, un)
    top = block(delays)
    return {
        "n_seen": len(pres), "n_analysed": len(recs), "exclusions": ex,
        "delay_h": describe(delays), "delays_h_list": [round(x, 4) for x in delays],
        "share_le_1h": top["share_le_1h"], "share_le_4h": top["share_le_4h"],
        "share_gt_8h": top["share_gt_8h"], "by_hour": by_hour,
        "by_window": {"08-20h": block([x["delay_h"] for x in recs if 8 <= x["hour"] < 20]),
                      "20-08h": block([x["delay_h"] for x in recs if not 8 <= x["hour"] < 20])},
        "simulation": sim}


# ------------------------------------------------------------------ 3. real changes
def changes_section(intervals: list[Interval]) -> dict:
    events = real_events(intervals)
    allc = [c for iv in intervals for c in iv.changes]
    quality = {k: 0 for k in STAMP_CLASSES}
    quality_house = {"camara": dict.fromkeys(STAMP_CLASSES, 0), "senado": dict.fromkeys(STAMP_CLASSES, 0)}
    hist = {f"{h:02d}": {"camara": 0, "senado": 0, "total": 0} for h in range(24)}
    for e in events:
        quality[e.change.stamp_class] += 1
        quality_house[e.change.house][e.change.stamp_class] += 1
        if e.change.stamp_class == "fresh":
            h = hist[f"{e.change.stamp.hour:02d}"]
            h[e.change.house] += 1
            h["total"] += 1
    by_kind = {}
    for kind in INTERVAL_KINDS:
        ivs = [iv for iv in intervals if iv.kind == kind]
        if not ivs and kind == "other":
            continue
        by_kind[kind] = _interval_block(ivs)
    intraday = [iv for iv in intervals if iv.kind in INTRADAY]
    cam_real = sum(1 for iv in intraday for c in iv.changes if c.real and c.house == "camara")
    cam_pairs = sum(iv.n_items["camara"] for iv in intraday)
    return {
        "n_intervals": len(intervals),
        "item_intervals": sum(sum(iv.n_items.values()) for iv in intervals),
        "real_total": len(events),
        "real_camara": sum(1 for e in events if e.change.house == "camara"),
        "real_senado": sum(1 for e in events if e.change.house == "senado"),
        "real_camara_situacao": sum(1 for e in events if e.change.house == "camara" and e.change.situacao_changed),
        "real_camara_sequencia": sum(1 for e in events if e.change.house == "camara" and e.change.seq_increased),
        "senado_touches": sum(1 for c in allc if c.touch),
        "empty_filled_transitions": sum(1 for c in allc if not c.real and (c.empty_to_filled or c.filled_to_empty)),
        "stamp_quality": quality, "stamp_quality_by_house": quality_house,
        "hist_by_stamp_hour": hist,
        "by_interval_type": by_kind, "all_intervals": _interval_block(intervals),
        "camara_intraday": {"real_changes": cam_real, "item_intervals": cam_pairs,
                            "share": round(cam_real / cam_pairs, 4) if cam_pairs else None},
        "events": [{"house": e.change.house, "id": e.change.id, "kind": e.change.label,
                    "interval": e.kind, "from_round": e.prev_round.slot, "to_round": e.round.slot,
                    "first_visible_started_at": e.round.started.isoformat(timespec="seconds"),
                    "stamp": e.change.stamp.isoformat(timespec="seconds") if e.change.stamp else None,
                    "stamp_class": e.change.stamp_class} for e in events],
    }


def _interval_block(ivs: list[Interval]) -> dict:
    n_real = [sum(1 for c in iv.changes if c.real) for iv in ivs]
    n_touch = [sum(1 for c in iv.changes if c.touch) for iv in ivs]
    n_other = [sum(1 for c in iv.changes if not c.real and not c.touch) for iv in ivs]
    n_any = [len(iv.changes) for iv in ivs]
    items = [sum(iv.n_items.values()) for iv in ivs]
    pct = lambda num: describe(100 * x / n for x, n in zip(num, items) if n)  # noqa: E731
    return {
        "n_intervals": len(ivs), "mean_wall_h": describe(iv.hours for iv in ivs)["mean"],
        "real_total": sum(n_real),
        "real_camara": sum(1 for iv in ivs for c in iv.changes if c.real and c.house == "camara"),
        "real_senado": sum(1 for iv in ivs for c in iv.changes if c.real and c.house == "senado"),
        "touch_total": sum(n_touch), "other_total": sum(n_other),
        "real_per_interval": describe(n_real), "touch_per_interval": describe(n_touch),
        "share_real_pct": pct(n_real), "share_any_pct": pct(n_any)}


# --------------------------------------------------------- 4. schedule simulation
def simulation_section(events: list[Event], rounds: list[Round]) -> dict:
    fresh = [e for e in events if e.change.stamp_class == "fresh"]
    stamped, allch = {}, {}
    for name, hours in SCHEDULES.items():
        d, un = simulate_delays(events, rounds, hours)
        stamped[name] = delay_stats(d, un)
        extra, un2 = simulate_extra_wait(events, rounds, hours)
        allch[name] = {
            "n": len(extra), "n_unresolved": un2,
            "share_later_than_actual": share(extra, lambda x: x > 0),
            "extra_wait_h": describe(extra)}
    return {"n_events_fresh_stamp": len(fresh), "n_events_all": len(events),
            "stamped": stamped, "all_changes": allch}


# --------------------------------------------------------------- 5. pauta
def camara_pauta(rounds: list[Round], ref_round: Round, universe: list[Round] | None = None) -> dict:
    """Deliberative Plenário sessions: when does the pauta first have items vs the session start.

    The session start is the last published `dataHoraInicio` in `universe` (default: `rounds`), so
    the "all" and "clean" sets are judged against the same start; only what they see differs.
    """
    obs: dict = {}
    for r in rounds:
        for e in r.ids.get("camara_plenario_eventos") or []:
            if e.get("descricaoTipo", "").startswith("Sessão Deliberativa"):
                obs.setdefault(e["id"], []).append((r, e["dataHoraInicio"], e["n_itens"]))
    published: dict = {}
    for r in universe or rounds:
        for e in r.ids.get("camara_plenario_eventos") or []:
            published.setdefault(e["id"], []).append(e["dataHoraInicio"])
    ref_items = {e["id"] for e in ref_round.ids.get("camara_plenario_eventos") or [] if e["n_itens"] > 0}
    events, leads = [], []
    sched = {n: {"n_events": 0, "n_before_start": 0} for n in SCHEDULES}
    for eid, rows in sorted(obs.items()):
        start_last, start_first = published[eid][-1], published[eid][0]
        first_items = next(((r, n) for r, _, n in rows if n > 0), None)
        rec = {"id": eid, "start_first_published": start_first, "start_last_published": start_last,
               "first_seen_round": rows[0][0].slot, "max_items": max(n for _, _, n in rows),
               "first_items_round": None, "lead_h": None, "pre_existing": eid in ref_items}
        if first_items is not None:
            fr = first_items[0]
            start = parse_stamp(start_last)[0]
            rec.update(first_items_round=fr.slot, first_items_started_at=fr.started.isoformat(timespec="seconds"),
                       lead_h=round((start - fr.started).total_seconds() / 3600, 3),
                       lead_vs_first_start_h=round((parse_stamp(start_first)[0] - fr.started).total_seconds() / 3600, 3))
            if not rec["pre_existing"]:
                leads.append(rec["lead_h"])
                for name, hours in SCHEDULES.items():
                    has_items = {r.slot for r, _, n in rows if n > 0}
                    sr = first_round_at_or_after(rounds, hours, fr.started, pred=lambda rr: rr.slot in has_items)
                    sched[name]["n_events"] += 1
                    sched[name]["n_before_start"] += int(sr is not None and sr.started < start)
        events.append(rec)
    return {"n_events": len(events),
            "n_with_pauta": sum(1 for e in events if e["first_items_round"] and not e["pre_existing"]),
            "n_pre_existing": sum(1 for e in events if e["pre_existing"]),
            "n_no_pauta": sum(1 for e in events if not e["first_items_round"]),
            "events": events, "lead_h": describe(leads),
            "n_ahead": sum(1 for x in leads if x > 0), "schedules": sched}


@dataclass
class AgendaEntry:
    date: str
    sessao: str
    codigo: int
    identificacao: str
    session_start: datetime
    first_round: Round

    @property
    def lead_h(self) -> float:
        """Hours the entry was visible before the session start (negative: added after)."""
        return (self.session_start - self.first_round.started).total_seconds() / 3600

    @property
    def ahead(self) -> bool:
        return self.lead_h > 0


def _session_start(day: str, hora: str):
    try:
        hh, mm = hora.strip().split(":")
        return datetime.fromisoformat(day).replace(hour=int(hh), minute=int(mm), tzinfo=TZ)
    except (ValueError, AttributeError):
        return None


def _agenda_items(r: Round):
    """Yield ((date, session code, matéria code), (matéria, session start or None)) for a round."""
    for day, ag in (r.ids.get("senado_agenda") or {}).items():
        if ag is None:
            continue
        for s in ag.get("sessoes", []):
            start = _session_start(day, s.get("hora", ""))
            for m in s.get("materias", []):
                ident = m.get("identificacao") or f"{m.get('sigla', '')} {m.get('numero', '')}/{m.get('ano', '')}"
                yield (day, str(s.get("codigo_sessao")), m["codigo"]), (ident, start)


def agenda_entries(rounds: list[Round], ref_round: Round) -> list[AgendaEntry]:
    ref_keys = {k for k, _ in _agenda_items(ref_round)}
    seen: dict = {}
    for r in rounds:
        for key, (ident, start) in _agenda_items(r):
            if key not in seen and key not in ref_keys and start is not None:
                seen[key] = AgendaEntry(key[0], key[1], key[2], ident, start, r)
    return list(seen.values())


def ahead_under_schedule(entries: list[AgendaEntry], rounds: list[Round], hours) -> int:
    """Of the entries first seen before their session, how many the schedule still sees before it."""
    keys = {r.slot: {k for k, _ in _agenda_items(r)} for r in rounds}
    n = 0
    for e in entries:
        if not e.ahead:
            continue
        key = (e.date, e.sessao, e.codigo)
        r = first_round_at_or_after(rounds, hours, e.first_round.started, pred=lambda rr: key in keys[rr.slot])
        n += int(r is not None and r.started < e.session_start)
    return n


def senado_pauta(rounds: list[Round], ref_round: Round) -> dict:
    entries = agenda_entries(rounds, ref_round)
    ahead = [e for e in entries if e.ahead]
    added = [e for e in entries if not e.ahead]
    ref_n = len({k for k, _ in _agenda_items(ref_round)})
    sched = {}
    for name, hours in SCHEDULES.items():
        n = ahead_under_schedule(entries, rounds, hours)
        sched[name] = {"n_ahead_actual": len(ahead), "n_still_ahead": n,
                       "share_still_ahead": round(n / len(ahead), 4) if ahead else None}
    return {"n_entries": len(entries), "n_present_at_first_round": ref_n,
            "n_ahead": len(ahead), "n_added_during_or_after": len(added),
            "ahead_lead_h": describe(e.lead_h for e in ahead),
            "added_lateness_h": describe(-e.lead_h for e in added),
            "added_by_slot_hour": _count_by(f"{e.first_round.slot_hour:02d}" for e in added),
            "ahead_by_slot_hour": _count_by(f"{e.first_round.slot_hour:02d}" for e in ahead),
            "schedules": sched,
            "entries": [{"date": e.date, "session": e.sessao, "materia": e.codigo, "id": e.identificacao,
                         "session_start": e.session_start.isoformat(timespec="minutes"),
                         "first_round": e.first_round.slot, "lead_h": round(e.lead_h, 3),
                         "class": "ahead" if e.ahead else "added"} for e in entries]}


def _count_by(keys) -> dict:
    out: dict = {}
    for k in keys:
        out[k] = out.get(k, 0) + 1
    return dict(sorted(out.items()))


def agenda_first_appearance(rounds: list[Round], ref_round: Round) -> dict:
    """Per agenda date: first round with a non-empty agenda (at least one matéria)."""
    def n_materias(r, day):
        ag = (r.ids.get("senado_agenda") or {}).get(day)
        return sum(len(s.get("materias", [])) for s in ag["sessoes"]) if ag else 0

    days = sorted({d for r in rounds for d in (r.ids.get("senado_agenda") or {})})
    out, pre, never = {}, [], []
    for day in days:
        if n_materias(ref_round, day):
            pre.append(day)
            continue
        r = next((r for r in rounds if n_materias(r, day)), None)
        if r is None:
            never.append(day)
            continue
        out[day] = {"round": r.slot, "started_at": r.started.isoformat(timespec="seconds"),
                    "time": r.started.strftime("%H:%M"), "slot_hour": f"{r.slot_hour:02d}",
                    "days_ahead": (date.fromisoformat(day) - r.started.date()).days,
                    "n_materias": n_materias(r, day)}
    by_ahead: dict = {}
    for v in out.values():
        h = by_ahead.setdefault(str(v["days_ahead"]), {})
        h[v["slot_hour"]] = h.get(v["slot_hour"], 0) + 1
    return {"dates": out, "present_at_first_round": pre, "never_non_empty": never,
            "by_days_ahead_and_slot_hour": {k: dict(sorted(v.items())) for k, v in sorted(by_ahead.items())}}


# ------------------------------------------------------------- 6. weekend / Monday
def weekend_section(intervals: list[Interval], proposals: dict) -> dict:
    gap = [iv for iv in intervals if iv.kind == "Fri20->Mon08"]
    night = [iv for iv in intervals if iv.kind == "20->08"]
    chs = [c for iv in gap for c in iv.changes]
    items = [{"house": c.house, "id": c.id, "type": c.label, "stamp_class": c.stamp_class,
              "stamp": c.stamp.isoformat(timespec="seconds") if c.stamp else None,
              "weekday": WEEKDAYS[c.stamp.weekday()] if c.stamp else None} for c in chs]
    touches = [i for i, c in zip(items, chs) if c.touch]
    ex = proposals["exclusions"]

    def per_interval(ivs, pred):
        return round(sum(1 for iv in ivs for c in iv.changes if pred(c)) / len(ivs), 3) if ivs else None

    return {
        "n_gap_intervals": len(gap),
        "gap_hours_mean": describe(iv.hours for iv in gap)["mean"],
        "real_total": sum(1 for c in chs if c.real),
        "real_camara": sum(1 for c in chs if c.real and c.house == "camara"),
        "real_senado": sum(1 for c in chs if c.real and c.house == "senado"),
        "silent_or_date_only": sum(1 for c in chs if c.real and c.stamp_class != "fresh"),
        "empty_filled": sum(1 for c in chs if not c.real and (c.empty_to_filled or c.filled_to_empty)),
        "senado_touches": len(touches),
        "touches_on_weekend_days": sum(1 for i in touches if i["weekday"] in ("Sat", "Sun")),
        "touch_stamps_by_weekday": _count_by(i["weekday"] for i in touches),
        "normal_overnight_intervals": len(night),
        "normal_overnight_real_per_interval": per_interval(night, lambda c: c.real),
        "normal_overnight_touch_per_interval": per_interval(night, lambda c: c.touch),
        "gap_real_per_interval": per_interval(gap, lambda c: c.real),
        "gap_touch_per_interval": per_interval(gap, lambda c: c.touch),
        "camara_proposals_presented_sat_sun_seen": ex["presented_saturday"] + ex["presented_sunday"],
        "changes": items}


# ----------------------------------------------------------------- orchestration
def analyze_set(rounds: list[Round], ref_round: Round, universe: list[Round], panel: dict) -> dict:
    intervals = build_intervals(rounds, panel)
    events = real_events(intervals)
    props = new_proposals(rounds, ref_round, universe)
    return {
        "n_rounds": len(rounds),
        "cost": cost(rounds),
        "new_proposals": props,
        "changes": changes_section(intervals),
        "simulation": simulation_section(events, rounds),
        "pauta": {"camara": camara_pauta(rounds, ref_round, universe), "senado": senado_pauta(rounds, ref_round),
                  "senado_agenda_first_appearance": agenda_first_appearance(rounds, ref_round)},
        "weekend": weekend_section(intervals, props),
    }


def analyze(rounds: list[Round], panel: dict) -> dict:
    ref = rounds[0]
    sets = {"all": rounds, "clean": [r for r in rounds if not r.degraded]}
    return {
        "meta": {
            "n_rounds_all": len(sets["all"]), "n_rounds_clean": len(sets["clean"]),
            "first_round": ref.slot, "last_round": rounds[-1].slot,
            "n_weekdays": len({r.slot[:10] for r in rounds}), "n_panel_items": len(panel.get(ref.slot, {})),
            "degraded": [{"slot": r.slot, "started_at": r.started.isoformat(timespec="seconds"),
                          "span_s": r.span_s, "reasons": r.degraded_reasons} for r in rounds if r.degraded],
            "schedules": {k: list(v) for k, v in SCHEDULES.items()},
            "method": {"degraded_rule": f"wall span > {SPAN_LIMIT_S} s or started > {LATE_LIMIT_S} s after the slot",
                       "percentile": "linear interpolation",
                       "round_time": "started_at",
                       "pre_existing": "ids and agenda entries already present in the first round are excluded"},
        },
        **{name: analyze_set(rs, ref, rounds, panel) for name, rs in sets.items()},
    }


# --------------------------------------------------------------------- rounds sheet
def sheet_columns(panel_keys) -> list[str]:
    return (["slot", "started_at", "finished_at", "duration_s", "n_calls",
             "camara_apresentadas_count", "camara_tramitacao_count"]
            + [f"{h}_{i}" for h, i in panel_keys]
            + ["senado_materias_hoje", "n_errors", "degraded", "notes"])


def senado_hoje(r: Round) -> str:
    today = r.ids.get("today") or r.started.date().isoformat()
    seen: dict = {}
    for (day, _, codigo), (ident, _) in _agenda_items(r):
        if day == today:
            seen.setdefault(codigo, ident)
    return ";".join(seen.values())


def sheet_row(r: Round, panel_round: dict, panel_keys) -> dict:
    out = {"slot": r.slot, "started_at": r.row["started_at"], "finished_at": r.row["finished_at"],
           "duration_s": r.row.get("duration_s", ""), "n_calls": r.row.get("n_calls", ""),
           "camara_apresentadas_count": r.row.get("camara_apresentadas_count", ""),
           "camara_tramitacao_count": r.row.get("camara_tramitacao_count", "")}
    for h, i in panel_keys:
        out[f"{h}_{i}"] = panel_round.get((h, i), {}).get("last_movement_at", "")
    notes = [("DEGRADED: " + "; ".join(r.degraded_reasons)) if r.degraded else "", r.row.get("notes", "")]
    out.update(senado_materias_hoje=senado_hoje(r), n_errors=r.row.get("n_errors", ""),
               degraded=int(r.degraded), notes=" | ".join(n for n in notes if n))
    return out


def write_sheet(path: Path, rounds: list[Round], panel: dict):
    keys = list(panel[rounds[0].slot].keys()) if rounds and rounds[0].slot in panel else []
    cols = sheet_columns(keys)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rounds:
            w.writerow(sheet_row(r, panel.get(r.slot, {}), keys))


# ------------------------------------------------------------------------- markdown
def fmt(x, nd: int = 1) -> str:
    if x is None:
        return "-"
    if isinstance(x, bool):
        return "yes" if x else "no"
    if isinstance(x, float):
        return f"{x:.{nd}f}"
    return str(x)


def pct(x) -> str:
    return "-" if x is None else f"{100 * x:.0f}"


def md_table(headers: list[str], rows: list[list]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(lines)


def render_markdown(res: dict) -> str:
    m = res["meta"]
    lab = {"all": f"all {m['n_rounds_all']}", "clean": f"clean {m['n_rounds_clean']}"}
    out: list[str] = []
    w = out.append

    def each(fn):
        rows = []
        for v in VARIANTS:
            rows += [[lab[v]] + r for r in fn(res[v])]
        return rows

    w("# Collection frequency analysis\n")
    w(f"Rounds {m['first_round']} to {m['last_round']} (BRT), {m['n_weekdays']} weekdays x 4 slots, weekdays only. "
      f"Two sets are reported for every number: **all {m['n_rounds_all']}** rounds and "
      f"**clean {m['n_rounds_clean']}** rounds, where the {len(m['degraded'])} degraded rounds "
      f"(wall span > {SPAN_LIMIT_S} s or started > {LATE_LIMIT_S} s after the slot) are treated as unavailable. "
      "The time of a round is always its `started_at`. Column suffixes: `_h` hours, `_s` seconds, `_pct` percent.\n")
    w(md_table(["degraded round", "started_at", "wall_span_s", "reason"],
               [[d["slot"], d["started_at"], fmt(d["span_s"], 0), "; ".join(d["reasons"])] for d in m["degraded"]]))
    w("\nMethod: a round is degraded when the host slept during or before it (long wall span or late start).\n")

    # 1 ------------------------------------------------------------------ cost
    w("## 1. Cost per round\n")
    rows = []
    for v in VARIANTS:
        c = res[v]["cost"]
        for key, name in (("n_calls", "n_calls"), ("duration_s", "duration_s"), ("wall_span_s", "wall_span_s")):
            d = c[key]
            rows.append([lab[v], name, fmt(d["mean"]), fmt(d["median"]), fmt(d["min"]), fmt(d["max"])])
    w(md_table(["set", "metric", "mean", "median", "min", "max"], rows))
    w("\nMethod: `duration_s` is the collector's own monotonic timer (excludes sleep); `wall_span_s` is "
      "finished_at minus started_at.\n")
    w(md_table(["set", "rounds", "calls_total", "errors_total", "retries_total"],
               each(lambda s: [[s["cost"]["n_rounds"], s["cost"]["calls_total"], s["cost"]["errors_total"],
                                s["cost"]["retries_total"]]])))
    w("\nMethod: sums over the rounds of the set.\n")
    w(md_table(["set", "slot_hour", "rounds", "mean_n_calls", "mean_duration_s", "mean_wall_span_s"],
               each(lambda s: [[h, d["n"], fmt(d["mean_n_calls"]), fmt(d["mean_duration_s"]), fmt(d["mean_wall_span_s"])]
                               for h, d in s["cost"]["by_slot_hour"].items()])))
    w("\nMethod: mean per nominal slot hour.\n")

    # 2 ------------------------------------------------------ new proposals
    w("## 2. New Câmara proposals (card step 4)\n")
    w(md_table(["set", "ids_seen", "pre_existing", "presented_Sat", "presented_Sun", "date_only_stamp",
                "not_seen_in_set", "analysed"],
               each(lambda s: [[s["new_proposals"]["n_seen"], *[s["new_proposals"]["exclusions"][k] for k in
                    ("pre_existing", "presented_saturday", "presented_sunday", "date_only", "not_seen_in_set")],
                    s["new_proposals"]["n_analysed"]]])))
    w("\nMethod: ids in the first round (pre-existing), presented on Sat/Sun (the yesterday..today window "
      "never reaches Saturday, and Friday after 20:00 is also missed), or with a date-only `dataApresentacao` "
      "(T00:00) are excluded; the rest are timed from `dataApresentacao` to the `started_at` of the first round listing them.\n")
    w(md_table(["set", "n", "median_h", "mean_h", "p90_h", "max_h", "within_1h_pct", "within_4h_pct", "over_8h_pct"],
               each(lambda s: [[s["new_proposals"]["delay_h"]["n"], fmt(s["new_proposals"]["delay_h"]["median"]),
                                fmt(s["new_proposals"]["delay_h"]["mean"]), fmt(s["new_proposals"]["delay_h"]["p90"]),
                                fmt(s["new_proposals"]["delay_h"]["max"]), pct(s["new_proposals"]["share_le_1h"]),
                                pct(s["new_proposals"]["share_le_4h"]), pct(s["new_proposals"]["share_gt_8h"])]])))
    w("\nMethod: delay = first-seen round start minus presentation time, per proposal.\n")
    w(md_table(["set", "presented", "n", "median_h", "p90_h", "max_h", "within_4h_pct", "over_8h_pct"],
               each(lambda s: [[k, d["n"], fmt(d["median"]), fmt(d["p90"]), fmt(d["max"]), pct(d["share_le_4h"]),
                                pct(d["share_gt_8h"])] for k, d in s["new_proposals"]["by_window"].items()])))
    w("\nMethod: same delays split by presentation time, 08:00-19:59 vs 20:00-07:59.\n")
    w(md_table(["set", "presented_hour", "n", "median_h", "max_h"],
               each(lambda s: [[h, d["n"], fmt(d["median_h"]), fmt(d["max_h"])]
                               for h, d in s["new_proposals"]["by_hour"].items()])))
    w("\nMethod: same delays grouped by hour of presentation.\n")
    w(md_table(["set", "schedule", "n", "unresolved", "median_h", "mean_h", "p90_h", "max_h", "within_4h_pct", "over_8h_pct"],
               each(lambda s: [[k, d["n"], d["n_unresolved"], fmt(d["median"]), fmt(d["mean"]), fmt(d["p90"]),
                                fmt(d["max"]), pct(d["share_le_4h"]), pct(d["share_gt_8h"])]
                               for k, d in s["new_proposals"]["simulation"].items()])))
    w("\nMethod: delay to the first round of the schedule at or after the actual first-seen round that still lists "
      "the id (the window is yesterday..today); `unresolved` = no such round in the collection.\n")

    # 3 ------------------------------------------------------- changes
    w("## 3. When changes appear\n")
    w(md_table(["set", "intervals", "item_intervals", "real_changes", "camara", "senado", "fresh_stamp",
                "date_only_stamp", "silent_stamp", "lagged_stamp", "other_stamp", "empty_filled", "senado_touches"],
               each(lambda s: [[(c := s["changes"])["n_intervals"], c["item_intervals"], c["real_total"],
                                c["real_camara"], c["real_senado"], c["stamp_quality"]["fresh"],
                                c["stamp_quality"]["date_only"], c["stamp_quality"]["silent"],
                                c["stamp_quality"]["lagged"],
                                c["stamp_quality"]["future"] + c["stamp_quality"]["missing"],
                                c["empty_filled_transitions"], c["senado_touches"]]])))
    w("\nMethod: real change = `situacao` differs with both non-empty or Câmara `sequencia` increased, "
      "counted once per item and interval. `fresh_stamp` = minute-resolution stamp newer than the previous round start. "
      "Not usable for timing: `date_only_stamp` (T00:00), `silent_stamp` (status changed, stamp did not) and "
      "`lagged_stamp` (stamp moved, but to a time before the previous round started, so the change was published late). "
      "`empty_filled` = empty to filled `situacao` without a real change; `senado_touches` = stamp moved, situação did not.\n")
    cc = res["all"]["changes"]["camara_intraday"], res["clean"]["changes"]["camara_intraday"]
    w(f"Câmara intraday check (08->12, 12->16, 16->20): all {cc[0]['real_changes']} real changes in "
      f"{cc[0]['item_intervals']} item-intervals; clean {cc[1]['real_changes']} in {cc[1]['item_intervals']}.\n")
    hh = []
    for h in range(24):
        k = f"{h:02d}"
        a, c = res["all"]["changes"]["hist_by_stamp_hour"][k], res["clean"]["changes"]["hist_by_stamp_hour"][k]
        if a["total"] or c["total"]:
            hh.append([k, a["camara"], a["senado"], a["total"], c["camara"], c["senado"], c["total"]])
    w(md_table(["stamp_hour", "all_camara", "all_senado", "all_total", "clean_camara", "clean_senado", "clean_total"], hh))
    w("\nMethod: hour (BRT) of the event stamp, only real changes with a fresh minute-resolution stamp.\n")
    w(md_table(["set", "interval", "n_intervals", "mean_wall_h", "real_changes", "camara", "senado", "senado_touches",
                "empty_filled"],
               each(lambda s: [[k, b["n_intervals"], fmt(b["mean_wall_h"]), b["real_total"], b["real_camara"],
                                b["real_senado"], b["touch_total"], b["other_total"]]
                               for k, b in {**s["changes"]["by_interval_type"], "ALL": s["changes"]["all_intervals"]}.items()])))
    w("\nMethod: changes assigned to the interval between two consecutive rounds of the set; `other` = an interval "
      "that spans an excluded round (clean set only). `empty_filled` counts empty-to-filled `situacao` transitions.\n")
    mm = lambda d: f"{fmt(d['mean'], 2)} / {fmt(d['median'], 2)} / {fmt(d['max'], 1)}"  # noqa: E731
    w(md_table(["set", "interval", "real_per_interval mean/median/max", "touches_per_interval mean/median/max",
                "items_with_real_change_pct mean/median/max", "items_with_any_change_pct mean/median/max"],
               each(lambda s: [[k, mm(b["real_per_interval"]), mm(b["touch_per_interval"]),
                                mm(b["share_real_pct"]), mm(b["share_any_pct"])]
                               for k, b in {**s["changes"]["by_interval_type"], "ALL": s["changes"]["all_intervals"]}.items()])))
    w(f"\nMethod: per interval, count of real changes and Senado touches, and share of the {m['n_panel_items']} panel items with a real "
      "change or with any change (real, touch or empty/filled).\n")

    # 4 ------------------------------------------------------- simulation
    w("## 4. Detection delay by schedule\n")
    w(md_table(["set", "schedule", "n", "unresolved", "median_h", "mean_h", "p90_h", "max_h", "within_4h_pct", "over_8h_pct"],
               each(lambda s: [[k, d["n"], d["n_unresolved"], fmt(d["median"]), fmt(d["mean"]), fmt(d["p90"]),
                                fmt(d["max"]), pct(d["share_le_4h"]), pct(d["share_gt_8h"])]
                               for k, d in s["simulation"]["stamped"].items()])))
    w("\nMethod: real changes with a fresh minute stamp; delay = start of the first schedule round at or after the "
      "actual first-visible round minus the event stamp. `unresolved` = no later schedule round in the collection.\n")
    w(md_table(["set", "schedule", "n", "unresolved", "later_than_actual_pct", "mean_extra_wait_h", "median_extra_wait_h",
                "max_extra_wait_h"],
               each(lambda s: [[k, d["n"], d["n_unresolved"], pct(d["share_later_than_actual"]),
                                fmt(d["extra_wait_h"]["mean"]), fmt(d["extra_wait_h"]["median"]),
                                fmt(d["extra_wait_h"]["max"])] for k, d in s["simulation"]["all_changes"].items()])))
    w("\nMethod: all real changes, no stamp needed; extra wait = schedule round start minus the first-visible round "
      "start (the 4/day schedule of the set is the baseline, so it is always 0).\n")

    # 5 ------------------------------------------------------------ pauta
    w("## 5. Pauta (card step 5)\n")
    w("### 5a. Câmara Plenário deliberative sessions\n")
    w(md_table(["set", "event", "start_first_published", "start_last_published", "first_items_round", "lead_h",
                "max_items", "pre_existing"],
               each(lambda s: [[e["id"], e["start_first_published"], e["start_last_published"], e["first_items_round"] or "-",
                                fmt(e["lead_h"]), e["max_items"], fmt(e["pre_existing"])]
                               for e in s["pauta"]["camara"]["events"]])))
    w("\nMethod: `lead_h` = last published session start minus start of the first round whose pauta has items "
      "(negative = the pauta was first seen after the session began). `Sessão Deliberativa*` events only; "
      "start times move when sessions are rescheduled.\n")
    w(md_table(["set", "schedule", "events", "pauta_seen_before_start"],
               each(lambda s: [[k, d["n_events"], d["n_before_start"]]
                               for k, d in s["pauta"]["camara"]["schedules"].items()])))
    w("\nMethod: first schedule round at or after the actual first-items round; counted when it starts before the session. "
      "Pre-existing events (items at the first round) are excluded.\n")
    w("### 5b. Senado agenda entries\n")
    w(md_table(["set", "entries", "ahead", "added_during_or_after", "ahead_lead_median_h", "ahead_lead_p90_h",
                "ahead_lead_max_h", "added_lateness_median_h", "added_lateness_max_h"],
               each(lambda s: [[(p := s["pauta"]["senado"])["n_entries"], p["n_ahead"], p["n_added_during_or_after"],
                                fmt(p["ahead_lead_h"]["median"]), fmt(p["ahead_lead_h"]["p90"]), fmt(p["ahead_lead_h"]["max"]),
                                fmt(p["added_lateness_h"]["median"]), fmt(p["added_lateness_h"]["max"])]])))
    w("\nMethod: one entry per (agenda date, session, matéria), first round listing it vs the session `hora`; "
      "'ahead' = first seen before the session start. Entries already present at the first round are excluded. "
      "Lateness is an upper bound: the entry appeared at some point between the previous round and the one that showed it.\n")
    w(md_table(["set", "first_seen_slot_hour", "ahead", "added_during_or_after"],
               each(lambda s: [[h, s["pauta"]["senado"]["ahead_by_slot_hour"].get(h, 0),
                                s["pauta"]["senado"]["added_by_slot_hour"].get(h, 0)]
                               for h in sorted(set(s["pauta"]["senado"]["ahead_by_slot_hour"]) |
                                               set(s["pauta"]["senado"]["added_by_slot_hour"]))])))
    w("\nMethod: slot hour of the round that first showed each entry.\n")
    w(md_table(["set", "schedule", "ahead_actual", "still_ahead", "still_ahead_pct"],
               each(lambda s: [[k, d["n_ahead_actual"], d["n_still_ahead"], pct(d["share_still_ahead"])]
                               for k, d in s["pauta"]["senado"]["schedules"].items()])))
    w("\nMethod: of the entries first seen ahead of their session, how many the schedule's rounds still see before it.\n")
    w("### 5c. When the agenda for the next days first appears\n")
    w(md_table(["set", "agenda_date", "first_round", "days_ahead", "time", "n_materias"],
               each(lambda s: [[d, v["round"], v["days_ahead"], v["time"], v["n_materias"]]
                               for d, v in s["pauta"]["senado_agenda_first_appearance"]["dates"].items()])))
    w("\nMethod: per agenda date, first round with at least one matéria listed; dates already listed at the first round "
      "are excluded; the collector looks ahead only two days.\n")
    w(md_table(["set", "days_ahead", "slot_hour", "dates"],
               each(lambda s: [[k, h, n] for k, hs in s["pauta"]["senado_agenda_first_appearance"]
                               ["by_days_ahead_and_slot_hour"].items() for h, n in hs.items()])))
    w("\nMethod: counts of the dates above by days ahead and slot hour of the first round.\n")

    # 6 ------------------------------------------------------ weekend
    w("## 6. Weekend and Monday 08:00\n")
    w(md_table(["set", "gap_intervals", "gap_h", "real_changes", "camara", "senado", "silent_or_date_only",
                "empty_filled", "senado_touches", "touches_stamped_Sat_Sun", "camara_presented_Sat_Sun_seen"],
               each(lambda s: [[(x := s["weekend"])["n_gap_intervals"], fmt(x["gap_hours_mean"]), x["real_total"],
                                x["real_camara"], x["real_senado"], x["silent_or_date_only"], x["empty_filled"],
                                x["senado_touches"], x["touches_on_weekend_days"],
                                x["camara_proposals_presented_sat_sun_seen"]]])))
    w("\nMethod: the single Friday 20:00 to Monday 08:00 interval (60 h wall time, unobserved).\n")
    w(md_table(["set", "interval", "real_per_interval", "touches_per_interval"],
               each(lambda s: [["20->08 weekday night", fmt(s["weekend"]["normal_overnight_real_per_interval"], 2),
                                fmt(s["weekend"]["normal_overnight_touch_per_interval"], 2)],
                               ["Fri20->Mon08", fmt(s["weekend"]["gap_real_per_interval"], 2),
                                fmt(s["weekend"]["gap_touch_per_interval"], 2)]])))
    w("\nMethod: mean count per interval, weekday overnight (12 h) vs the weekend gap (60 h).\n")
    w(md_table(["set", "house", "id", "type", "stamp", "weekday", "stamp_class"],
               each(lambda s: [[i["house"], i["id"], i["type"], i["stamp"] or "-", i["weekday"] or "-", i["stamp_class"]]
                               for i in s["weekend"]["changes"]])))
    w("\nMethod: every change visible at Monday 08:00 that happened in the gap, with its stamp weekday.\n")

    w("## Caveats that apply\n")
    for c in (
        f"Small fixed panel ({m['n_panel_items']} proposals, chosen once before collection): changes per interval are low counts.",
        f"Degraded rounds: {len(m['degraded'])} of {m['n_rounds_all']} rounds ran late or slept; the clean set "
        "drops them, which lengthens some intervals but removes timing noise.",
        "No weekends or holidays: Friday 20:00 to Monday 08:00 is an unobserved 60 h gap; Saturday and Friday-evening Câmara "
        "presentations are never seen.",
        "Resolution is 4 h: a change is only known to lie between two rounds, so delays are lower bounds and 4/day cannot "
        "show whether hourly rounds would pay off.",
        "An event stamp is not the publication time: a change can be stamped before the round that first sees it.",
        "Silent status changes, lagged stamps and date-only stamps (T00:00) cannot be timed; they count as "
        "real changes but not in the delay tables.",
        f"Only {m['n_weekdays']} weekdays and, for pauta, only Plenário sessions; commission pautas are not collected.",
    ):
        w(f"- {c}")
    return "\n".join(out) + "\n"


# -------------------------------------------------------------------------- CLI
def main(argv=None) -> int:
    root = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default=str(root / "data"))
    ap.add_argument("--out", default=str(root / "analysis"))
    args = ap.parse_args(argv)
    rounds = load_rounds(args.data)
    panel = load_panel(args.data)
    res = analyze(rounds, panel)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(res, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (out / "results.md").write_text(render_markdown(res), encoding="utf-8")
    write_sheet(out / "rounds_sheet.csv", rounds, panel)
    print(f"{len(rounds)} rounds ({res['meta']['n_rounds_clean']} clean) -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
