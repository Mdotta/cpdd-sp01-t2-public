"""Tests for coleta.py. Fixtures in tests/fixtures are real (recorded) API responses."""
import csv
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import coleta
from conftest import TEST_UA, FakeTransport, body, load, ok

TZ = ZoneInfo("America/Sao_Paulo")


# ---------------------------------------------------------------- pure parsing
def test_as_list_normalises_none_dict_list():
    assert coleta.as_list(None) == []
    assert coleta.as_list({"a": 1}) == [{"a": 1}]
    assert coleta.as_list([{"a": 1}, {"a": 2}]) == [{"a": 1}, {"a": 2}]
    assert coleta.as_list("") == []


def test_parse_agenda_empty_day_has_no_sessoes_key():
    """2026-11-20 (holiday): AgendaPlenario with only Metadados."""
    ag = coleta.parse_agenda(load("sen_03_agenda_dia_20261120_json.json"))
    assert ag["versao"] == "18/11/2026 17:47:44"
    assert ag["n_sessoes"] == 0
    assert ag["materias"] == []


def test_parse_agenda_real_day_with_materias_only_on_deliberative_session():
    ag = coleta.parse_agenda(load("sen_03_agenda_dia_20261118_json.json"))
    assert ag["versao"] == "18/11/2026 17:41:48"
    assert ag["n_sessoes"] == 2  # CN solemn (no Materias) + SF deliberative
    codigos = [m["codigo"] for m in ag["materias"]]
    assert 176328 in codigos
    assert len(codigos) == len(set(codigos)) == 6
    m = next(m for m in ag["materias"] if m["codigo"] == 176328)
    assert m["identificacao"] == "PLP 299/2026"
    assert "DELIBERATIVA" in m["sessao_tipo"]
    assert m["sessao_data"] == "2026-11-18"


def test_parse_agenda_session_without_materias_is_not_an_error():
    ag = coleta.parse_agenda(load("sen_03_agenda_dia_20261119_json.json"))
    assert ag["n_sessoes"] == 1
    assert ag["materias"] == []


def test_parse_agenda_single_object_collapse():
    """XML->JSON conversion collapses single children: Sessao and Materia become dicts."""
    data = {
        "AgendaPlenario": {
            "Metadados": {"Versao": "19/11/2026 08:00:00"},
            "Sessoes": {
                "Sessao": {
                    "Data": "2026-11-19",
                    "TipoSessao": "SESSÃO DELIBERATIVA ORDINÁRIA ",
                    "CodigoSessao": "1",
                    "Materias": {
                        "Materia": {
                            "CodigoMateria": "555",
                            "DescricaoIdentificacaoMateria": "PL 1/2026",
                        }
                    },
                }
            },
        }
    }
    ag = coleta.parse_agenda(data)
    assert ag["n_sessoes"] == 1
    assert [m["codigo"] for m in ag["materias"]] == [555]


def test_parse_agenda_dedupes_same_materia_in_two_sessions():
    mat = {"CodigoMateria": "7", "DescricaoIdentificacaoMateria": "PL 7/2026"}
    data = {
        "AgendaPlenario": {
            "Metadados": {"Versao": "v"},
            "Sessoes": {"Sessao": [
                {"TipoSessao": "SESSÃO DELIBERATIVA", "Materias": {"Materia": [mat]}},
                {"TipoSessao": "SESSÃO DELIBERATIVA", "Materias": {"Materia": mat}},
            ]},
        }
    }
    assert [m["codigo"] for m in coleta.parse_agenda(data)["materias"]] == [7]


def test_parse_agenda_rejects_payload_without_agendaplenario():
    with pytest.raises(ValueError):
        coleta.parse_agenda({"erro": "x"})


def test_parse_pauta_empty_for_solemn_session():
    assert coleta.parse_pauta(load("cam_10_pauta_evento_83088.json")) == []


def test_parse_pauta_items_and_ids():
    items = coleta.parse_pauta(load("cam_10_pauta_evento_83382.json"))
    assert len(items) == 11
    assert items[0] == {"ordem": 1, "proposicao_id": 344542}
    # a pauta item may have no proposicao_ (e.g. requirement): kept as item, id None
    d = {"dados": [{"ordem": 1, "proposicao_": None}]}
    assert coleta.parse_pauta(d) == [{"ordem": 1, "proposicao_id": None}]


def test_parse_camara_status_and_processo():
    st = coleta.parse_camara_status(load("cam_07_proposicao_110593.json"))
    assert st == {
        "last_movement_at": "2026-11-18T13:55",
        "situacao": "Aguardando Deliberação",
        "sequencia": 104,
    }
    pr = coleta.parse_processo(load("sen_06_processo_por_codigomateria_176328.json"), 176328)
    assert pr["id"] == 9127383
    assert pr["last_movement_at"] == "2026-11-18T16:45:06.246"
    assert pr["situacao"] == "INCLUÍDA EM ORDEM DO DIA"
    assert pr["situacao_data"] == "2026-11-17"
    assert coleta.parse_processo([], 1) is None


def test_parse_presented_keeps_id_and_dataapresentacao():
    rows = coleta.parse_presented(load("cam_01_apresentadas_dia.json"))
    assert len(rows) == 17
    assert rows[0] == {"id": rows[0]["id"], "dataApresentacao": rows[0]["dataApresentacao"]}
    assert "T" in rows[0]["dataApresentacao"]


# ---------------------------------------------------------------------- slots
def test_nearest_slot():
    assert coleta.nearest_slot(datetime(2026, 11, 19, 8, 7, tzinfo=TZ)) == "2026-11-19T08:00"
    assert coleta.nearest_slot(datetime(2026, 11, 19, 13, 59, tzinfo=TZ)) == "2026-11-19T12:00"
    assert coleta.nearest_slot(datetime(2026, 11, 19, 22, 30, tzinfo=TZ)) == "2026-11-19T20:00"
    # after midnight the previous evening is nearer than the morning
    assert coleta.nearest_slot(datetime(2026, 11, 20, 1, 0, tzinfo=TZ)) == "2026-11-19T20:00"


def test_normalize_slot_accepts_space_and_seconds():
    assert coleta.normalize_slot("2026-11-19 08:00") == "2026-11-19T08:00"
    assert coleta.normalize_slot("2026-11-19T08:00:00") == "2026-11-19T08:00"
    with pytest.raises(ValueError):
        coleta.normalize_slot("tomorrow")


# ----------------------------------------------------------------------- HTTP
class Clock:
    def __init__(self):
        self.t = 100.0
        self.sleeps = []

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def make_http(transport, clock=None, **kw):
    clock = clock or Clock()
    return coleta.Http(user_agent=TEST_UA, transport=transport, sleep=clock.sleep, monotonic=clock.monotonic, **kw), clock


def test_http_rate_limits_to_one_request_per_second():
    starts = []
    clock = Clock()

    def transport(url, headers, timeout):
        starts.append(clock.t)
        clock.t += 0.2  # request takes 200 ms
        return ok({"a": 1})

    http, _ = make_http(transport, clock)
    for _ in range(3):
        http.get_json("http://x/a")
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert all(g >= 1.0 for g in gaps), gaps
    assert http.n_calls == 3 and http.n_errors == 0


def test_http_sends_user_agent_and_accept():
    seen = {}

    def transport(url, headers, timeout):
        seen.update(headers)
        seen["timeout"] = timeout
        return ok({})

    http, _ = make_http(transport, timeout=7)
    http.get_json("http://x/a", accept="application/json")
    assert seen["User-Agent"] == TEST_UA
    assert seen["Accept"] == "application/json"
    assert seen["timeout"] == 7


def test_http_retries_once_on_5xx_then_succeeds():
    calls = []

    def transport(url, headers, timeout):
        calls.append(url)
        return (503, {}, b"") if len(calls) == 1 else ok({"a": 1})

    http, _ = make_http(transport)
    r = http.get_json("http://x/a")
    assert r.ok and r.data == {"a": 1}
    assert http.n_calls == 1 and http.n_errors == 0 and http.n_retries == 1
    assert len(calls) == 2


def test_http_gives_up_after_one_retry_and_counts_error():
    t = FakeTransport([("/a", (504, {}, b""))])
    http, _ = make_http(t)
    r = http.get_json("http://x/a")
    assert not r.ok and "504" in r.error
    assert len(t.calls) == 2  # 1 retry max
    assert http.n_calls == 1 and http.n_errors == 1 and http.n_retries == 1
    assert http.failures and "504" in http.failures[0]


def test_http_retries_timeouts_but_not_4xx():
    t = FakeTransport([("/slow", TimeoutError("timed out")), ("/nf", (404, {}, b"{}"))])
    http, _ = make_http(t)
    assert not http.get_json("http://x/slow").ok
    assert len(t.calls) == 2
    assert not http.get_json("http://x/nf").ok
    assert len(t.calls) == 3  # no retry on 404
    assert http.n_errors == 2


def test_http_bad_json_is_a_failure_not_an_exception():
    t = FakeTransport([("/a", (200, {}, b"<html>oops</html>"))])
    http, _ = make_http(t)
    r = http.get_json("http://x/a")
    assert not r.ok and "json" in r.error.lower()


# ---------------------------------------------------------------------- round
PANEL = {
    "camara": {"items": [{"id": 1000 + i, "siglaTipo": "PL"} for i in range(20)]},
    "senado": {"items": [
        {"codigoMateria": 176328 + i, "processo_id": 9127383 + i, "identificacao": f"PLP {i}/2026"}
        for i in range(5)
    ]},
}
NOW = datetime(2026, 11, 19, 8, 3, 10, tzinfo=TZ)


def now_fn():
    return NOW


SINGLE_OBJECT_AGENDA = {
    "AgendaPlenario": {
        "Metadados": {"Versao": "19/11/2026 07:59:00"},
        "Sessoes": {"Sessao": {
            "Data": "2026-11-21", "Hora": "09:00", "Casa": "SF",
            "TipoSessao": "SESSÃO DELIBERATIVA EXTRAORDINÁRIA ", "CodigoSessao": "600",
            "SituacaoSessao": "Convocada", "PautaConfirmada": "Sim",
            "Materias": {"Materia": {
                "CodigoMateria": "555", "SiglaMateria": "PL", "NumeroMateria": "00001",
                "AnoMateria": "2026", "DescricaoIdentificacaoMateria": "PL 1/2026"}},
        }},
    }
}


def full_routes(extra=None):
    detail = load("cam_07_proposicao_110593.json")
    processo = load("sen_06_processo_por_codigomateria_176328.json")
    routes = list(extra or [])
    routes += [
        ("/proposicoes?siglaTipo=PL,PLP,PEC,MPV,PDL&dataApresentacaoInicio=2026-11-19&dataApresentacaoFim=2026-11-19&itens=1",
         ok(load("cam_02_apresentadas_dia_itens1.json"), **{"x-total-count": "5", "date": "Thu, 19 Nov 2026 11:03:12 GMT"})),
        ("dataInicio=2026-11-19&dataFim=2026-11-19&itens=1",
         ok(load("cam_02_apresentadas_dia_itens1.json"), **{"x-total-count": "400", "date": "Thu, 19 Nov 2026 11:03:13 GMT"})),
        ("dataApresentacaoInicio=2026-11-18&dataApresentacaoFim=2026-11-19&itens=100",
         ok(load("cam_01_apresentadas_dia.json"), **{"x-total-count": "17"})),
        ("/eventos?idOrgao=180", ok(load("cam_09_eventos_plenario_semana.json"))),
        ("/eventos/83088/pauta", ok(load("cam_10_pauta_evento_83088.json"))),
        ("/eventos/", ok(load("cam_10_pauta_evento_83382.json"))),
        # today: real day with matérias; +1: empty (no Sessoes key); +2: single-object collapse
        ("/plenario/agenda/dia/20261119", ok(load("sen_03_agenda_dia_20261118_json.json"))),
        ("/plenario/agenda/dia/20261120", ok(load("sen_03_agenda_dia_20261120_json.json"))),
        ("/plenario/agenda/dia/20261121", ok(SINGLE_OBJECT_AGENDA)),
        ("/proposicoes/", ok(detail)),
        ("/processo?codigoMateria=", lambda url: ok(
            [dict(processo[0], codigoMateria=int(url.split("=")[-1]))])),
    ]
    return routes


def run(transport, **kw):
    http, _ = make_http(transport)
    return coleta.run_round(http, PANEL, "2026-11-19T08:00", now_fn, **kw), http


def test_round_ok_collects_everything():
    out, http = run(FakeTransport(full_routes()))
    row = out["row"]
    assert row["slot"] == "2026-11-19T08:00"
    assert row["status"] == "ok", row["notes"]
    assert row["n_errors"] == 0
    assert row["camara_apresentadas_count"] == 5
    assert row["camara_tramitacao_count"] == 400
    assert row["camara_server_date"] == "Thu, 19 Nov 2026 11:03:12 GMT"
    assert row["senado_agenda_versao"] == "18/11/2026 17:41:48"
    assert row["senado_materias_hoje_count"] == 6
    hoje = row["senado_materias_hoje"].split(";")
    assert len(hoje) == 6 and "PLP 299/2026" in hoje
    assert row["senado_materias_prox2d_count"] == 1  # +1 empty, +2 has matéria 555
    assert row["senado_sessoes_count"] == 2
    # 2 solemn/deliberative events with pauta: 83088 (0 items), 83102/83363/83382 (11 each)
    assert row["camara_plenario_pauta_itens_count"] == 33
    assert row["n_calls"] == http.n_calls
    assert 20 + 5 <= row["n_calls"] <= 45
    assert len(out["panel_rows"]) == 25
    assert [r["house"] for r in out["panel_rows"]].count("camara") == 20
    cam = out["panel_rows"][0]
    assert cam["last_movement_at"] == "2026-11-18T13:55"
    assert cam["situacao"] == "Aguardando Deliberação"
    assert cam["fetch_ok"] == 1
    sen = out["panel_rows"][-1]
    assert sen["house"] == "senado" and sen["id"] == 9127383 + 4
    assert sen["codigo_materia"] == 176328 + 4
    assert sen["last_movement_at"] == "2026-11-18T16:45:06.246"


def test_round_ids_record_shape_supports_first_seen_and_delay():
    out, _ = run(FakeTransport(full_routes()))
    ids = out["ids"]
    assert ids["slot"] == "2026-11-19T08:00"
    assert ids["window"] == ["2026-11-18", "2026-11-19"]
    assert ids["camara_apresentadas_complete"] is True
    assert len(ids["camara_apresentadas"]) == 17
    assert set(ids["camara_apresentadas"][0]) == {"id", "dataApresentacao"}
    ag = ids["senado_agenda"]
    assert list(ag) == ["2026-11-19", "2026-11-20", "2026-11-21"]
    delib = [s for s in ag["2026-11-19"]["sessoes"] if s["materias"]][0]
    assert delib["codigo_sessao"] == "594179" and delib["hora"] == "14:00"
    assert delib["situacao"] == "Em andamento" and delib["pauta_confirmada"] == "Sim"
    m = next(m for m in delib["materias"] if m["codigo"] == 176328)
    assert (m["sigla"], m["numero"], m["ano"]) == ("PLP", 299, "2026")
    assert ag["2026-11-20"] == {"versao": "18/11/2026 17:47:44", "sessoes": []}
    day2 = ag["2026-11-21"]["sessoes"][0]
    assert day2["hora"] == "09:00" and [m["codigo"] for m in day2["materias"]] == [555]
    assert 344542 in ids["camara_plenario_pauta"]
    json.dumps(ids)  # serialisable


def test_first_seen_helper_input_shape():
    recs = {
        "2026-11-19T08:00": {"camara_apresentadas": [{"id": 1, "dataApresentacao": "2026-11-18T21:00"}]},
        "2026-11-19T12:00": {"camara_apresentadas": [
            {"id": 1, "dataApresentacao": "2026-11-18T21:00"},
            {"id": 2, "dataApresentacao": "2026-11-19T09:30"},
        ]},
        "2026-11-19T16:00": {"camara_apresentadas": None},  # failed section: ignored
    }
    fs = coleta.first_seen(recs, "camara_apresentadas")
    assert fs == {1: "2026-11-19T08:00", 2: "2026-11-19T12:00"}
    recs2 = {"a": {"camara_plenario_pauta": [5, 6]}, "b": {"camara_plenario_pauta": [6, 7]}}
    assert coleta.first_seen(recs2, "camara_plenario_pauta") == {5: "a", 6: "a", 7: "b"}


def test_first_seen_senado_keys_by_agenda_date_and_codigo():
    def day(*cods):
        return {"versao": "v", "sessoes": [{"materias": [{"codigo": c} for c in cods]}]}

    recs = {
        "2026-11-17T20:00": {"senado_agenda": {"2026-11-19": None, "2026-11-18": day(1)}},
        "2026-11-18T08:00": {"senado_agenda": {"2026-11-19": day(1, 2), "2026-11-18": day(1)}},
    }
    assert coleta.first_seen_senado(recs) == {
        ("2026-11-18", 1): "2026-11-17T20:00",
        ("2026-11-19", 1): "2026-11-18T08:00",
        ("2026-11-19", 2): "2026-11-18T08:00",
    }


def test_round_empty_senado_agenda_and_empty_pauta_is_ok():
    routes = full_routes([
        ("/plenario/agenda/dia/20261119", ok(load("sen_03_agenda_dia_20261120_json.json"))),
        ("/eventos?idOrgao=180", ok({"dados": [], "links": []})),
    ])
    out, _ = run(FakeTransport(routes))
    row = out["row"]
    assert row["status"] == "ok", row["notes"]
    assert row["senado_materias_hoje_count"] == 0
    assert row["senado_agenda_versao"] == "18/11/2026 17:47:44"
    assert row["camara_plenario_pauta_itens_count"] == 0
    assert row["senado_materias_hoje"] == "" and row["senado_sessoes_count"] == 0
    assert out["ids"]["senado_agenda"]["2026-11-19"] == {"versao": "18/11/2026 17:47:44", "sessoes": []}
    assert out["ids"]["camara_plenario_pauta"] == []


def test_round_http_failure_yields_partial_row_with_empty_cells():
    routes = full_routes([
        ("/plenario/agenda/dia/20261120", (500, {}, b"boom")),
        ("dataInicio=2026-11-19&dataFim=2026-11-19&itens=1", (503, {}, b"")),
        ("/proposicoes/1003", TimeoutError("timed out")),
    ])
    out, http = run(FakeTransport(routes))
    row = out["row"]
    assert row["status"] == "partial"
    assert row["camara_tramitacao_count"] == ""
    assert row["senado_materias_prox2d_count"] == ""  # +1 agenda failed
    assert row["senado_materias_hoje_count"] == 6  # today's agenda unaffected
    assert row["camara_apresentadas_count"] == 5  # unaffected calls still recorded
    assert row["n_errors"] == 3 == http.n_errors
    assert row["notes"]  # says what failed
    assert out["ids"]["senado_agenda"]["2026-11-20"] is None
    assert out["ids"]["senado_agenda"]["2026-11-19"] is not None
    failed = [r for r in out["panel_rows"] if r["id"] == 1003][0]
    assert failed["fetch_ok"] == 0 and failed["last_movement_at"] == ""
    assert len(out["panel_rows"]) == 25


def test_round_total_outage_is_status_error_not_exception():
    out, _ = run(FakeTransport([("", ConnectionError("down"))]))
    row = out["row"]
    assert row["status"] == "error"
    assert row["camara_apresentadas_count"] == ""
    assert set(out["ids"]["senado_agenda"].values()) == {None}
    assert row["n_errors"] == row["n_calls"] > 0
    assert len(out["panel_rows"]) == 25  # placeholders keep the panel rectangular
    assert all(r["fetch_ok"] == 0 for r in out["panel_rows"])


def test_round_unexpected_payload_shape_is_recorded_not_raised():
    routes = full_routes([("/eventos?idOrgao=180", ok({"unexpected": True}))])
    out, _ = run(FakeTransport(routes))
    assert out["row"]["status"] == "partial"
    assert out["row"]["camara_plenario_pauta_itens_count"] == ""
    assert out["ids"]["camara_plenario_pauta"] is None


def test_presented_list_paginates_until_total(monkeypatch):
    page1 = {"dados": [{"id": i, "dataApresentacao": "2026-11-19T01:00"} for i in range(100)],
             "links": [{"rel": "next", "href": "https://dadosabertos.camara.leg.br/api/v2/proposicoes?siglaTipo=PL&dataApresentacaoInicio=2026-11-18&dataApresentacaoFim=2026-11-19&itens=100&pagina=2"}]}
    page2 = {"dados": [{"id": 100 + i, "dataApresentacao": "2026-11-19T02:00"} for i in range(5)],
             "links": []}

    def list_resp(url):
        return ok(page2 if "pagina=2" in url else page1, **{"x-total-count": "105"})

    routes = full_routes([("dataApresentacaoInicio=2026-11-18&dataApresentacaoFim=2026-11-19&itens=100", list_resp)])
    out, _ = run(FakeTransport(routes))
    assert len(out["ids"]["camara_apresentadas"]) == 105
    assert out["ids"]["camara_apresentadas_complete"] is True


# ------------------------------------------------------------ files / CLI
def read_rows(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def test_write_round_appends_rows_header_once(tmp_path):
    out, _ = run(FakeTransport(full_routes()))
    coleta.write_round(tmp_path, out)
    out2, _ = run(FakeTransport(full_routes()), )
    out2["row"]["slot"] = "2026-11-19T12:00"
    out2["ids"]["slot"] = "2026-11-19T12:00"
    coleta.write_round(tmp_path, out2)
    text = (tmp_path / "rounds.csv").read_text().splitlines()
    assert text[0].split(",") == coleta.ROUNDS_COLUMNS
    assert sum(1 for l in text if l.startswith("slot,")) == 1
    rows = read_rows(tmp_path / "rounds.csv")
    assert [r["slot"] for r in rows] == ["2026-11-19T08:00", "2026-11-19T12:00"]
    panel = read_rows(tmp_path / "panel_long.csv")
    assert len(panel) == 50 and set(panel[0]) == set(coleta.PANEL_COLUMNS)
    assert (tmp_path / "ids" / "2026-11-19T08:00.json").exists()
    assert (tmp_path / "ids" / "2026-11-19T12:00.json").exists()


def test_required_columns_present():
    required = ["slot", "started_at", "finished_at", "duration_s", "status", "n_calls", "n_errors",
                "camara_apresentadas_count", "camara_tramitacao_count", "camara_server_date",
                "senado_agenda_versao", "senado_materias_hoje_count", "senado_materias_hoje",
                "senado_materias_prox2d_count",
                "camara_plenario_pauta_itens_count", "notes"]
    assert all(c in coleta.ROUNDS_COLUMNS for c in required)


def test_mark_missed_writes_gap_row_and_is_idempotent(tmp_path):
    assert coleta.mark_missed(tmp_path, "2026-11-19T12:00", "host asleep") is True
    assert coleta.mark_missed(tmp_path, "2026-11-19T12:00", "again") is False
    rows = read_rows(tmp_path / "rounds.csv")
    assert len(rows) == 1
    r = rows[0]
    assert r["slot"] == "2026-11-19T12:00" and r["status"] == "missed" and r["notes"] == "host asleep"
    assert r["n_calls"] == "" and r["started_at"] == ""
    assert not (tmp_path / "ids").exists() or not list((tmp_path / "ids").iterdir())


def test_mark_missed_noop_when_slot_already_has_a_real_round(tmp_path):
    out, _ = run(FakeTransport(full_routes()))
    coleta.write_round(tmp_path, out)
    assert coleta.mark_missed(tmp_path, "2026-11-19T08:00", "x") is False
    assert len(read_rows(tmp_path / "rounds.csv")) == 1


def test_cli_dry_run_writes_nothing(tmp_path, capsys):
    painel = tmp_path / "painel.json"
    painel.write_text(json.dumps(PANEL))
    data = tmp_path / "data"
    rc = coleta.main(["--slot", "2026-11-19T08:00", "--dry-run", "--data-dir", str(data),
                      "--painel", str(painel)],
                     transport=FakeTransport(full_routes()), now_fn=now_fn,
                     sleep=lambda s: None)
    assert rc == 0
    assert not data.exists()
    assert "2026-11-19T08:00" in capsys.readouterr().out


def test_cli_round_exit_0_even_when_everything_fails(tmp_path):
    painel = tmp_path / "painel.json"
    painel.write_text(json.dumps(PANEL))
    data = tmp_path / "data"
    rc = coleta.main(["--slot", "2026-11-19T08:00", "--data-dir", str(data), "--painel", str(painel)],
                     transport=FakeTransport([("", ConnectionError("down"))]), now_fn=now_fn,
                     sleep=lambda s: None)
    assert rc == 0
    rows = read_rows(data / "rounds.csv")
    assert rows[0]["status"] == "error"


def test_cli_skips_slot_already_collected_unless_force(tmp_path):
    painel = tmp_path / "painel.json"
    painel.write_text(json.dumps(PANEL))
    data = tmp_path / "data"
    args = ["--slot", "2026-11-19T08:00", "--data-dir", str(data), "--painel", str(painel)]
    kw = dict(transport=FakeTransport(full_routes()), now_fn=now_fn, sleep=lambda s: None)
    assert coleta.main(args, **kw) == 0
    assert coleta.main(args, **kw) == 0
    assert len(read_rows(data / "rounds.csv")) == 1
    assert coleta.main(args + ["--force"], **kw) == 0
    assert len(read_rows(data / "rounds.csv")) == 2


def test_cli_mark_missed(tmp_path):
    data = tmp_path / "data"
    assert coleta.main(["--mark-missed", "2026-11-19T16:00", "--data-dir", str(data)]) == 0
    assert coleta.main(["--mark-missed", "2026-11-19T16:00", "--data-dir", str(data)]) == 0
    assert len(read_rows(data / "rounds.csv")) == 1


def test_cli_missing_painel_is_unrecoverable(tmp_path):
    rc = coleta.main(["--slot", "2026-11-19T08:00", "--data-dir", str(tmp_path / "d"),
                      "--painel", str(tmp_path / "nope.json")],
                     transport=FakeTransport(), now_fn=now_fn, sleep=lambda s: None)
    assert rc != 0
