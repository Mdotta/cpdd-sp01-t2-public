#!/usr/bin/env python3
"""CPDD collection round (measurement spike, not a production collector).

One invocation = one round. Fetches Câmara/Senado signals, appends one row to
data/rounds.csv, 25 rows to data/panel_long.csv and writes data/ids/<slot>.json.
Exits 0 even when API calls fail (status recorded in the row); non-zero only on bugs
or a missing painel.json. Needs env USER_AGENT_EMAIL (see .env.example); without it: one-line
message, exit 2, no request. The e-mail goes into the User-Agent `CPDD (<email>)`.

    python3 coleta.py --slot 2026-11-19T08:00
    python3 coleta.py                       # nearest of 08/12/16/20h
    python3 coleta.py --mark-missed SLOT    # gap row (idempotent)
    python3 coleta.py --dry-run             # fetch + print, write nothing
"""
import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

USER_AGENT_ENV = "USER_AGENT_EMAIL"
MISSING_UA_MSG = (f"{USER_AGENT_ENV} is not set: copy .env.example to .env, set your e-mail there "
                  f"and load it (see .env.example)")
CAM = "https://dadosabertos.camara.leg.br/api/v2"
SEN = "https://legis.senado.leg.br/dadosabertos"
TIPOS = "PL,PLP,PEC,MPV,PDL"
TZ = ZoneInfo("America/Sao_Paulo")
SLOT_HOURS = (8, 12, 16, 20)
ID_PLENARIO = 180
MAX_PAGES = 30
HERE = Path(__file__).resolve().parent

ROUNDS_COLUMNS = [
    "slot", "started_at", "finished_at", "duration_s", "status",
    "n_calls", "n_errors", "n_retries",
    "camara_apresentadas_count", "camara_tramitacao_count", "camara_server_date",
    "senado_agenda_versao", "senado_sessoes_count", "senado_materias_hoje_count",
    "senado_materias_hoje", "senado_materias_prox2d_count",
    "camara_plenario_eventos_count", "camara_plenario_pauta_itens_count",
    "camara_apresentadas_janela_count", "notes",
]
PANEL_COLUMNS = [
    "slot", "house", "id", "codigo_materia",
    "last_movement_at", "sequencia", "situacao", "situacao_data", "fetch_ok",
]


# ------------------------------------------------------------------------ HTTP
def user_agent(env=None) -> str | None:
    """`CPDD (<email>)` from env USER_AGENT_EMAIL (default: the process environment).

    None when the variable is missing or blank: callers must refuse to start (see require_user_agent).
    """
    email = (os.environ if env is None else env).get(USER_AGENT_ENV, "").strip()
    return f"CPDD ({email})" if email else None


def require_user_agent(env=None) -> str | None:
    """user_agent(), or print the one-line refusal to stderr and return None (entry points exit 2)."""
    ua = user_agent(env)
    if ua is None:
        print(MISSING_UA_MSG, file=sys.stderr)
    return ua


def urllib_transport(url, headers, timeout):
    """Real transport: returns (status, lowercased headers, body). Network errors raise."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


@dataclass
class Result:
    ok: bool
    status: int | None = None
    headers: dict = field(default_factory=dict)
    data: object = None
    error: str = ""


def short_url(url: str) -> str:
    return url.replace(CAM, "cam").replace(SEN, "sen")


class Http:
    """GET-JSON client: 1 req/s globally, per-call timeout, 1 retry on 5xx/network error.

    n_calls = logical calls; n_errors = logical calls that failed after retry (plus
    payload-shape errors reported through `fail`); n_retries = extra attempts.
    """

    def __init__(self, *, user_agent: str, transport=urllib_transport, sleep=time.sleep,
                 monotonic=time.monotonic, min_interval=1.0, timeout=30.0, max_retries=1):
        self.user_agent = user_agent
        self.transport = transport
        self.sleep = sleep
        self.monotonic = monotonic
        self.min_interval = min_interval
        self.timeout = timeout
        self.max_retries = max_retries
        self._last = None
        self.n_calls = self.n_errors = self.n_retries = 0
        self.failures: list[str] = []

    def _pace(self):
        if self._last is not None:
            gap = self.min_interval - (self.monotonic() - self._last)
            if gap > 0:
                self.sleep(gap)

    def fail(self, label: str, error: str):
        self.n_errors += 1
        self.failures.append(f"{label}: {error}")

    def get_json(self, url: str, accept: str | None = None) -> Result:
        self.n_calls += 1
        headers = {"User-Agent": self.user_agent}
        if accept:
            headers["Accept"] = accept
        err = ""
        for attempt in range(self.max_retries + 1):
            if attempt:
                self.n_retries += 1
            self._pace()
            retry = False
            try:
                status, hdrs, raw = self.transport(url, headers, self.timeout)
            except Exception as e:  # timeout / DNS / connection reset
                err, retry = f"{type(e).__name__}: {e}", True
            else:
                hdrs = {k.lower(): v for k, v in hdrs.items()}
                if 200 <= status < 300:
                    try:
                        return Result(True, status, hdrs, json.loads(raw))
                    except ValueError:
                        err = "bad json"
                else:
                    err, retry = f"HTTP {status}", status >= 500
            finally:
                self._last = self.monotonic()
            if not retry:
                break
        self.fail(short_url(url), err)
        return Result(False, error=err)


# --------------------------------------------------------------------- parsing
def as_list(x) -> list:
    """XML->JSON collapses single children into objects and empty ones into ''/missing."""
    if x is None or x == "":
        return []
    return x if isinstance(x, list) else [x]


def _dict(x) -> dict:
    return x if isinstance(x, dict) else {}


def parse_agenda(data) -> dict:
    """Senado /plenario/agenda/dia/{ymd}. Tolerates missing Sessoes (holiday), single-object
    Sessao/Materia, and sessions without Materias (non-deliberative).

    Returns {versao, n_sessoes, sessoes: [{codigo_sessao, tipo, casa, data, hora, situacao,
    pauta_confirmada, materias: [...]}], materias: [distinct matérias of the day]}.
    """
    ag = _dict(data).get("AgendaPlenario")
    if not isinstance(ag, dict):
        raise ValueError("no AgendaPlenario in payload")
    sessoes = as_list(_dict(ag.get("Sessoes")).get("Sessao"))
    sessoes_out, materias, seen = [], [], set()
    for s in sessoes:
        s = _dict(s)
        s_mats = []
        for m in as_list(_dict(s.get("Materias")).get("Materia")):
            m = _dict(m)
            try:
                cod = int(m["CodigoMateria"])
            except (KeyError, TypeError, ValueError):
                continue
            num = str(m.get("NumeroMateria", "")).strip()
            sigla, ano = m.get("SiglaMateria", ""), m.get("AnoMateria", "")
            numero = int(num) if num.isdigit() else num
            ident = m.get("DescricaoIdentificacaoMateria") or (
                f"{sigla} {numero}/{ano}" if sigla else "")
            entry = {"codigo": cod, "sigla": sigla, "numero": numero, "ano": ano,
                     "identificacao": ident}
            s_mats.append(entry)
            if cod not in seen:
                seen.add(cod)
                materias.append({**entry, "sessao_tipo": s.get("TipoSessao", ""),
                                 "sessao_data": s.get("Data", ""),
                                 "sessao_codigo": s.get("CodigoSessao", "")})
        sessoes_out.append({
            "codigo_sessao": s.get("CodigoSessao", ""),
            "tipo": s.get("TipoSessao", ""),
            "casa": s.get("Casa", ""),
            "data": s.get("Data", ""),
            "hora": s.get("Hora", ""),
            "situacao": s.get("SituacaoSessao", ""),
            "pauta_confirmada": s.get("PautaConfirmada", ""),
            "materias": s_mats,
        })
    return {
        "versao": _dict(ag.get("Metadados")).get("Versao", ""),
        "n_sessoes": len(sessoes),
        "sessoes": sessoes_out,
        "materias": materias,
    }


def parse_pauta(data) -> list[dict]:
    """Câmara /eventos/{id}/pauta -> [{ordem, proposicao_id|None}]. Empty for solemn sessions."""
    return [
        {"ordem": i.get("ordem"), "proposicao_id": _dict(i.get("proposicao_")).get("id")}
        for i in as_list(_dict(data)["dados"])
    ]


def parse_presented(data) -> list[dict]:
    return [{"id": p["id"], "dataApresentacao": p.get("dataApresentacao", "")}
            for p in as_list(_dict(data)["dados"])]


def parse_camara_status(data) -> dict:
    st = _dict(_dict(data)["dados"])["statusProposicao"]
    return {
        "last_movement_at": st["dataHora"],
        "situacao": st.get("descricaoSituacao", ""),
        "sequencia": st.get("sequencia", ""),
    }


def parse_processo(data, codigo: int) -> dict | None:
    """Senado /processo?codigoMateria= returns a list; None if the matéria isn't found."""
    items = [p for p in as_list(data) if isinstance(p, dict)]
    item = next((p for p in items if p.get("codigoMateria") == codigo), items[0] if items else None)
    if item is None:
        return None
    return {
        "id": item.get("id"),
        "last_movement_at": item.get("dataUltimaAtualizacao", ""),
        "situacao": item.get("situacaoAtual", ""),
        "situacao_data": item.get("dataSituacaoAtual", ""),
    }


def first_seen(records: dict, key: str) -> dict:
    """{id: first slot in which it appeared} from {slot: ids-record}; failed (None) sections
    are skipped. Items may be plain ids or {"id": ...} dicts."""
    out: dict = {}
    for slot in sorted(records):
        for item in records[slot].get(key) or []:
            out.setdefault(item["id"] if isinstance(item, dict) else item, slot)
    return out


def first_seen_senado(records: dict) -> dict:
    """{(agenda_date, codigoMateria): first slot} from {slot: ids-record}. Compare the slot
    with the session datetime (agenda date + hora) to get the notice lead time."""
    out: dict = {}
    for slot in sorted(records):
        for date, day in (records[slot].get("senado_agenda") or {}).items():
            for sessao in (day or {}).get("sessoes", []):
                for m in sessao["materias"]:
                    out.setdefault((date, m["codigo"]), slot)
    return out


# ----------------------------------------------------------------------- slots
def normalize_slot(s: str) -> str:
    return datetime.fromisoformat(s).strftime("%Y-%m-%dT%H:%M")


def nearest_slot(now: datetime) -> str:
    cands = [
        datetime(d.year, d.month, d.day, h, tzinfo=now.tzinfo)
        for d in (now.date() + timedelta(days=k) for k in (-1, 0, 1))
        for h in SLOT_HOURS
    ]
    return min(cands, key=lambda c: abs(c - now)).strftime("%Y-%m-%dT%H:%M")


# ----------------------------------------------------------------------- round
def cam_url(path: str, **params) -> str:
    q = urllib.parse.urlencode(params, safe=",")
    return f"{CAM}{path}?{q}" if q else f"{CAM}{path}"


def _count(res: Result) -> int:
    return int(res.headers["x-total-count"])


def run_round(http: Http, painel: dict, slot: str, now_fn) -> dict:
    """Run one round. Never raises on API trouble; returns {"row", "panel_rows", "ids"}.

    Counts in the row are for TODAY only; the yesterday..today window is used only for the
    presented-ids list (proposals presented 20h-midnight must show up next morning).
    """
    t0 = http.monotonic()
    started = now_fn()
    day = started.date()
    today, yesterday = day.isoformat(), (day - timedelta(days=1)).isoformat()
    agenda_dates = [(day + timedelta(days=k)).isoformat() for k in range(3)]
    row = {c: "" for c in ROUNDS_COLUMNS}
    row.update(slot=slot, started_at=started.isoformat(timespec="seconds"))
    ids = {
        "slot": slot, "today": today, "window": [yesterday, today],
        "camara_apresentadas": None, "camara_apresentadas_complete": None,
        "senado_agenda": {d: None for d in agenda_dates},
        "camara_plenario_pauta": None, "camara_plenario_eventos": None,
    }
    extra_notes = []
    if slot[:10] != today:
        extra_notes.append(f"slot date {slot[:10]} != today {today} (queries use today)")

    def section(name, fn):
        try:
            fn()
        except Exception as e:  # unexpected payload shape: record, keep the round going
            http.fail(name, f"unexpected payload: {type(e).__name__}: {e}")

    def server_date(res):
        if res.ok and not row["camara_server_date"]:
            row["camara_server_date"] = res.headers.get("date", "")

    # --- Câmara counts (today only): itens=1 + x-total-count
    def count_apresentadas():
        r = http.get_json(cam_url("/proposicoes", siglaTipo=TIPOS, dataApresentacaoInicio=today,
                                  dataApresentacaoFim=today, itens=1))
        server_date(r)
        if r.ok:
            row["camara_apresentadas_count"] = _count(r)

    def count_tramitacao():
        r = http.get_json(cam_url("/proposicoes", siglaTipo=TIPOS, dataInicio=today,
                                  dataFim=today, itens=1))
        server_date(r)
        if r.ok:
            row["camara_tramitacao_count"] = _count(r)

    section("cam apresentadas count", count_apresentadas)
    section("cam tramitacao count", count_tramitacao)

    # --- Câmara presented list, window yesterday..today (ids only)
    def list_apresentadas():
        url = cam_url("/proposicoes", siglaTipo=TIPOS, dataApresentacaoInicio=yesterday,
                      dataApresentacaoFim=today, itens=100)
        seen: dict = {}
        total, complete = None, False
        for _ in range(MAX_PAGES):
            r = http.get_json(url)
            if not r.ok:
                break
            if total is None and "x-total-count" in r.headers:
                total = _count(r)
            for p in parse_presented(r.data):
                seen.setdefault(p["id"], p)
            url = next((l["href"] for l in as_list(_dict(r.data).get("links"))
                        if l.get("rel") == "next"), None)
            if url is None:
                complete = total is None or len(seen) >= total
                break
        else:
            http.fail("cam apresentadas list", f"more than {MAX_PAGES} pages")
        if seen or complete:
            ids["camara_apresentadas"] = list(seen.values())
            ids["camara_apresentadas_complete"] = complete
            row["camara_apresentadas_janela_count"] = len(seen) if complete else ""

    section("cam apresentadas list", list_apresentadas)

    # --- Câmara Plenário pauta: events today..today+2d, then /eventos/{id}/pauta
    def plenario():
        r = http.get_json(cam_url("/eventos", idOrgao=ID_PLENARIO, dataInicio=today,
                                  dataFim=agenda_dates[2], itens=100))
        if not r.ok:
            return
        eventos = as_list(_dict(r.data)["dados"])
        row["camara_plenario_eventos_count"] = len(eventos)
        failed_before = http.n_errors
        evs, total_items, pauta_ids = [], 0, []
        for ev in eventos:
            pr = http.get_json(cam_url(f"/eventos/{ev['id']}/pauta"))
            if not pr.ok:
                continue
            items = parse_pauta(pr.data)
            total_items += len(items)
            pauta_ids += [i["proposicao_id"] for i in items if i["proposicao_id"] is not None]
            evs.append({"id": ev["id"], "dataHoraInicio": ev.get("dataHoraInicio", ""),
                        "descricaoTipo": ev.get("descricaoTipo", ""), "n_itens": len(items)})
        ids["camara_plenario_eventos"] = evs
        if http.n_errors == failed_before:  # complete only if every pauta call worked
            row["camara_plenario_pauta_itens_count"] = total_items
            ids["camara_plenario_pauta"] = list(dict.fromkeys(pauta_ids))

    section("cam plenario pauta", plenario)

    # --- Senado agenda: today, today+1, today+2 (lookahead for notice lead time)
    agendas: dict = {}
    for d in agenda_dates:
        def agenda(d=d):
            r = http.get_json(f"{SEN}/plenario/agenda/dia/{d.replace('-', '')}",
                              accept="application/json")
            if not r.ok:
                return
            ag = parse_agenda(r.data)
            agendas[d] = ag
            ids["senado_agenda"][d] = {"versao": ag["versao"], "sessoes": ag["sessoes"]}

        section(f"sen agenda {d}", agenda)
    if today in agendas:
        ag = agendas[today]
        row["senado_agenda_versao"] = ag["versao"]
        row["senado_sessoes_count"] = ag["n_sessoes"]
        row["senado_materias_hoje_count"] = len(ag["materias"])
        row["senado_materias_hoje"] = ";".join(m["identificacao"] for m in ag["materias"])
    if agenda_dates[1] in agendas and agenda_dates[2] in agendas:
        row["senado_materias_prox2d_count"] = len(
            {m["codigo"] for d in agenda_dates[1:] for m in agendas[d]["materias"]})

    # --- panel: last movement
    panel_rows = []
    for it in painel["camara"]["items"]:
        pr = {c: "" for c in PANEL_COLUMNS}
        pr.update(slot=slot, house="camara", id=it["id"], fetch_ok=0)
        panel_rows.append(pr)

        def camara_detail(it=it, pr=pr):
            r = http.get_json(cam_url(f"/proposicoes/{it['id']}"))
            if r.ok:
                pr.update(parse_camara_status(r.data), fetch_ok=1)

        section(f"cam detail {it['id']}", camara_detail)
    for it in painel["senado"]["items"]:
        pr = {c: "" for c in PANEL_COLUMNS}
        pr.update(slot=slot, house="senado", id=it["processo_id"], codigo_materia=it["codigoMateria"],
                  fetch_ok=0)
        panel_rows.append(pr)

        def senado_processo(it=it, pr=pr):
            r = http.get_json(f"{SEN}/processo?codigoMateria={it['codigoMateria']}",
                              accept="application/json")
            if not r.ok:
                return
            p = parse_processo(r.data, it["codigoMateria"])
            if p is None:
                http.fail(f"sen processo {it['codigoMateria']}", "matéria not found")
                return
            pr.update(last_movement_at=p["last_movement_at"], situacao=p["situacao"],
                      situacao_data=p["situacao_data"], fetch_ok=1)

        section(f"sen processo {it['codigoMateria']}", senado_processo)

    finished = now_fn()
    row.update(
        finished_at=finished.isoformat(timespec="seconds"),
        duration_s=round(http.monotonic() - t0, 1),
        n_calls=http.n_calls, n_errors=http.n_errors, n_retries=http.n_retries,
        status="ok" if http.n_errors == 0 else ("error" if http.n_errors >= http.n_calls else "partial"),
        notes=" | ".join(extra_notes + http.failures),
    )
    return {"row": row, "panel_rows": panel_rows, "ids": ids}


# ----------------------------------------------------------------------- files
def _append_csv(path: Path, columns: list[str], rows: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def read_slot_rows(data_dir, slot: str) -> list[dict]:
    path = Path(data_dir) / "rounds.csv"
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if r["slot"] == slot]


def write_round(data_dir, out: dict):
    """ids first, panel next, rounds row last: a row in rounds.csv means the round completed."""
    data_dir = Path(data_dir)
    ids_path = data_dir / "ids" / f"{out['row']['slot']}.json"
    ids_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = ids_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out["ids"], ensure_ascii=False, indent=1))
    os.replace(tmp, ids_path)
    _append_csv(data_dir / "panel_long.csv", PANEL_COLUMNS, out["panel_rows"])
    _append_csv(data_dir / "rounds.csv", ROUNDS_COLUMNS, [out["row"]])


def mark_missed(data_dir, slot: str, notes: str = "round did not run") -> bool:
    """Append a gap row unless the slot already has any row. Returns True if written."""
    if read_slot_rows(data_dir, slot):
        return False
    row = {c: "" for c in ROUNDS_COLUMNS}
    row.update(slot=slot, status="missed", notes=notes)
    _append_csv(Path(data_dir) / "rounds.csv", ROUNDS_COLUMNS, [row])
    return True


# ------------------------------------------------------------------------- CLI
def main(argv=None, transport=None, now_fn=None, sleep=None, env=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--slot", help="e.g. 2026-11-19T08:00 (default: nearest of 08/12/16/20h)")
    ap.add_argument("--mark-missed", metavar="SLOT", help="write a status=missed gap row (no-op if slot has a row)")
    ap.add_argument("--notes", default="round did not run", help="notes for --mark-missed")
    ap.add_argument("--dry-run", action="store_true", help="fetch and print the row, write no files")
    ap.add_argument("--force", action="store_true", help="run even if the slot already has a real round")
    ap.add_argument("--data-dir", default=str(HERE / "data"))
    ap.add_argument("--painel", default=str(HERE / "painel.json"))
    args = ap.parse_args(argv)
    now_fn = now_fn or (lambda: datetime.now(TZ))

    if args.mark_missed:
        slot = normalize_slot(args.mark_missed)
        wrote = mark_missed(args.data_dir, slot, args.notes)
        print(f"{slot}: {'missed row written' if wrote else 'slot already has a row, nothing written'}")
        return 0

    ua = require_user_agent(env)
    if ua is None:
        return 2
    painel_path = Path(args.painel)
    if not painel_path.exists():
        print(f"painel.json not found at {painel_path}; run painel.py first", file=sys.stderr)
        return 2
    painel = json.loads(painel_path.read_text())

    slot = normalize_slot(args.slot) if args.slot else nearest_slot(now_fn())
    if not args.force and not args.dry_run:
        if any(r["status"] != "missed" for r in read_slot_rows(args.data_dir, slot)):
            print(f"{slot}: already collected, skipping (use --force)", file=sys.stderr)
            return 0

    http_kw = {"sleep": sleep} if sleep else {}
    http = Http(user_agent=ua, transport=transport or urllib_transport, **http_kw)
    out = run_round(http, painel, slot, now_fn)
    row = out["row"]
    if args.dry_run:
        print(json.dumps(row, ensure_ascii=False, indent=1))
        print("dry-run: nothing written")
    else:
        write_round(args.data_dir, out)
    print(f"{slot}: status={row['status']} calls={row['n_calls']} errors={row['n_errors']} "
          f"duration={row['duration_s']}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
