"""Tests for painel.py (panel selection). Network is faked."""
import json
import random
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

import coleta
import painel
from conftest import TEST_UA, FakeTransport, load, ok

TOTALS = {"PL": 2700, "PEC": 40, "PLP": 26, "MPV": 21, "PDL": 4}
TODAY = date(2026, 11, 18)  # Wednesday


def test_allocate_default_targets_when_enough_available():
    assert painel.allocate(painel.TARGETS, TOTALS) == painel.TARGETS


def test_allocate_redistributes_shortfall_deterministically():
    avail = {"PL": 2700, "PEC": 40, "PLP": 26, "MPV": 0, "PDL": 0}
    got = painel.allocate(painel.TARGETS, avail)
    assert sum(got.values()) == 20
    assert got["MPV"] == 0 and got["PDL"] == 0
    assert got["PL"] >= 12 and all(got[t] <= avail[t] for t in got)
    assert painel.allocate(painel.TARGETS, avail) == got


def test_allocate_never_exceeds_availability_and_total_may_fall_short():
    avail = {"PL": 3, "PEC": 1, "PLP": 0, "MPV": 0, "PDL": 0}
    got = painel.allocate(painel.TARGETS, avail)
    assert got == {"PL": 3, "PEC": 1, "PLP": 0, "MPV": 0, "PDL": 0}


def test_week_days_monday_to_friday():
    assert painel.week_days(TODAY) == [date(2026, 11, d) for d in (16, 17, 18, 19, 20)]
    assert painel.week_days(date(2026, 11, 22))[0] == date(2026, 11, 16)  # Sunday -> same ISO week


def camara_routes():
    def listing(url):
        tipo = re.search(r"siglaTipo=(\w+)", url).group(1)
        pos = int(re.search(r"pagina=(\d+)", url).group(1)) if "pagina=" in url else 1
        return ok({"dados": [{"id": list(TOTALS).index(tipo) * 10**6 + pos, "siglaTipo": tipo,
                              "numero": pos, "ano": 2026, "dataApresentacao": "2026-11-12T10:00"}],
                   "links": []}, **{"x-total-count": str(TOTALS[tipo])})
    return [("/proposicoes?siglaTipo=", listing)]


def senado_routes():
    proc = load("sen_06_processo_por_codigomateria_176328.json")
    day18 = load("sen_03_agenda_dia_20261118_json.json")
    empty = load("sen_03_agenda_dia_20261120_json.json")
    return [
        ("/plenario/agenda/dia/20261118", ok(day18)),
        ("/plenario/agenda/dia/", ok(empty)),
        ("/processo?codigoMateria=", lambda url: ok(
            [dict(proc[0], codigoMateria=int(url.split("=")[-1]), id=int(url.split("=")[-1]) * 10)])),
    ]


def make_http(routes):
    return coleta.Http(user_agent=TEST_UA, transport=FakeTransport(routes), sleep=lambda s: None, max_retries=2)


def test_build_camara_stratified_distinct_and_window():
    t = FakeTransport(camara_routes())
    http = coleta.Http(user_agent=TEST_UA, transport=t, sleep=lambda s: None)
    cam = painel.build_camara(http, random.Random(1), TODAY)
    assert len(cam["items"]) == 20 and len({i["id"] for i in cam["items"]}) == 20
    counts = {}
    for i in cam["items"]:
        counts[i["siglaTipo"]] = counts.get(i["siglaTipo"], 0) + 1
    assert counts == painel.TARGETS
    assert cam["window"] == {"dataInicio": "2026-11-11", "dataFim": "2026-11-17"}
    assert cam["totals_by_type"] == TOTALS
    # positions are spread across the whole list, not only the first page (PL has 2700)
    pl_pos = [i["position"] for i in cam["items"] if i["siglaTipo"] == "PL"]
    assert len(set(pl_pos)) == 12 and max(pl_pos) > 100
    assert any("ordenarPor=id" in u for u in t.calls)


def test_build_camara_is_reproducible_for_a_seed():
    a = painel.build_camara(make_http(camara_routes()), random.Random(7), TODAY)
    b = painel.build_camara(make_http(camara_routes()), random.Random(7), TODAY)
    assert [i["position"] for i in a["items"]] == [i["position"] for i in b["items"]]


def test_build_camara_small_type_is_redistributed():
    totals = dict(TOTALS, MPV=0, PDL=0)

    def listing(url):
        tipo = re.search(r"siglaTipo=(\w+)", url).group(1)
        pos = int(re.search(r"pagina=(\d+)", url).group(1)) if "pagina=" in url else 1
        if totals[tipo] == 0:
            return ok({"dados": [], "links": []}, **{"x-total-count": "0"})
        return ok({"dados": [{"id": pos + 10**6 * list(totals).index(tipo), "siglaTipo": tipo,
                              "numero": pos, "ano": 2026}], "links": []},
                  **{"x-total-count": str(totals[tipo])})

    cam = painel.build_camara(make_http([("/proposicoes?siglaTipo=", listing)]), random.Random(3), TODAY)
    assert len(cam["items"]) == 20
    assert cam["allocation"]["MPV"] == 0 and cam["allocation"]["PL"] > 12


def test_build_senado_five_distinct_materias_from_deliberative_sessions():
    sen = painel.build_senado(make_http(senado_routes()), random.Random(1), TODAY)
    items = sen["items"]
    assert len(items) == 5 and len({i["codigoMateria"] for i in items}) == 5
    assert all(i["processo_id"] == i["codigoMateria"] * 10 for i in items)
    assert all("DELIBERATIVA" in i["sessao_tipo"] for i in items)
    assert sen["days_checked"][:5] == ["2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20"]


def test_build_senado_extends_to_next_days_when_pool_too_small():
    agenda_pool_small = load("sen_03_agenda_dia_20261118_json.json")
    ses = agenda_pool_small["AgendaPlenario"]["Sessoes"]["Sessao"][1]
    ses["Materias"]["Materia"] = ses["Materias"]["Materia"][:2]
    next_week = {"AgendaPlenario": {"Metadados": {"Versao": "v"}, "Sessoes": {"Sessao": {
        "Data": "2026-11-23", "TipoSessao": "SESSÃO DELIBERATIVA ORDINÁRIA ", "CodigoSessao": "9",
        "Materias": {"Materia": [{"CodigoMateria": str(900 + i)} for i in range(4)]}}}}}
    proc = load("sen_06_processo_por_codigomateria_176328.json")
    routes = [
        ("/plenario/agenda/dia/20261118", ok(agenda_pool_small)),
        ("/plenario/agenda/dia/20261123", ok(next_week)),
        ("/plenario/agenda/dia/", ok(load("sen_03_agenda_dia_20261120_json.json"))),
        ("/processo?codigoMateria=", lambda url: ok([dict(proc[0], codigoMateria=int(url.split("=")[-1]))])),
    ]
    sen = painel.build_senado(make_http(routes), random.Random(2), TODAY)
    assert len(sen["items"]) == 5
    assert "2026-11-23" in sen["days_checked"]


def test_build_senado_skips_materias_without_a_processo():
    proc = load("sen_06_processo_por_codigomateria_176328.json")

    def processo(url):
        cod = int(url.split("=")[-1])
        return ok([]) if cod == 176328 else ok([dict(proc[0], codigoMateria=cod, id=cod * 10)])

    routes = [r for r in senado_routes() if "processo" not in r[0]] + [("/processo?codigoMateria=", processo)]
    sen = painel.build_senado(make_http(routes), random.Random(1), TODAY)
    assert 176328 not in {i["codigoMateria"] for i in sen["items"]}
    assert len(sen["items"]) == 5


def test_build_panel_records_seed_date_and_method():
    routes = camara_routes() + senado_routes()
    p = painel.build_panel(make_http(routes), seed=42, today=TODAY,
                           now=datetime(2026, 11, 18, 19, 0, tzinfo=ZoneInfo("America/Sao_Paulo")))
    assert p["seed"] == 42 and p["build_date"] == "2026-11-18"
    assert p["built_at"].startswith("2026-11-18T19:00")
    assert "stratified" in p["method"].lower()
    assert len(p["camara"]["items"]) == 20 and len(p["senado"]["items"]) == 5
    json.dumps(p)


def test_main_refuses_to_overwrite_without_force(tmp_path, capsys):
    out = tmp_path / "painel.json"
    out.write_text("{}")
    rc = painel.main(["--out", str(out)], transport=FakeTransport(), sleep=lambda s: None)
    assert rc != 0 and out.read_text() == "{}"


def test_main_writes_painel_json(tmp_path):
    out = tmp_path / "painel.json"
    rc = painel.main(["--out", str(out), "--seed", "5", "--today", "2026-11-18"],
                     transport=FakeTransport(camara_routes() + senado_routes()), sleep=lambda s: None)
    assert rc == 0
    p = json.loads(out.read_text())
    assert p["seed"] == 5 and len(p["camara"]["items"]) == 20 and len(p["senado"]["items"]) == 5
    # coleta can consume it
    assert all("id" in i for i in p["camara"]["items"])
    assert all({"codigoMateria", "processo_id"} <= set(i) for i in p["senado"]["items"])
