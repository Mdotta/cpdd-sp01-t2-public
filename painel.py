#!/usr/bin/env python3
"""CPDD panel: build ONCE and freeze to painel.json.

Câmara: 20 proposals with tramitação in the 7 days before today, stratified by siglaTipo
(PL 12, PEC 3, PLP 3, MPV 1, PDL 1; shortfalls redistributed) and sampled at uniformly random
positions over ALL pages of the id-ascending list (itens=1 & pagina=<position>), so the old-id
bias of page 1 is avoided.
Senado: 5 distinct matérias from deliberative sessions on the plenary agenda of the current
week (Mon..Fri, extended to following days if the pool is too small), resolved to process ids
via /processo?codigoMateria=.

    python3 painel.py [--seed N] [--today YYYY-MM-DD] [--out painel.json] [--force]
"""
import argparse
import json
import random
import secrets
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import coleta
from coleta import SEN, TZ, Http, as_list, cam_url, parse_agenda, parse_processo

TARGETS = {"PL": 12, "PEC": 3, "PLP": 3, "MPV": 1, "PDL": 1}
N_SENADO = 5
SENADO_MAX_EXTRA_DAYS = 14
SPARE = 5  # extra positions drawn per type, used if a fetch fails
HERE = Path(__file__).resolve().parent

METHOD = (
    "Câmara: stratified random sample by siglaTipo (targets {targets}); per type, uniformly random "
    "positions over the whole list of proposals with tramitação (dataInicio/dataFim = {win}) sorted "
    "ordenarPor=id ASC, fetched with itens=1&pagina=<position>. Senado: random distinct matérias from "
    "deliberative sessions of the plenary agenda Mon..Fri of the build week (then following days if "
    "needed), codigoMateria -> process id via /processo?codigoMateria=. Seed fixed in `seed`."
)


def allocate(targets: dict, available: dict, total: int | None = None) -> dict:
    """Per-type counts: min(target, available); the shortfall is handed out one at a time,
    round-robin in target order, to types that still have spare proposals."""
    total = sum(targets.values()) if total is None else total
    got = {t: min(n, available.get(t, 0)) for t, n in targets.items()}
    left = total - sum(got.values())
    while left > 0:
        progressed = False
        for t in targets:
            if left > 0 and got[t] < available.get(t, 0):
                got[t] += 1
                left -= 1
                progressed = True
        if not progressed:
            break
    return got


def week_days(today: date) -> list[date]:
    monday = today - timedelta(days=today.weekday())
    return [monday + timedelta(days=i) for i in range(5)]


def _ymd(d: date) -> str:
    return d.strftime("%Y%m%d")


def build_camara(http: Http, rng: random.Random, today: date) -> dict:
    win = {"dataInicio": (today - timedelta(days=7)).isoformat(),
           "dataFim": (today - timedelta(days=1)).isoformat()}

    def url(tipo, **extra):
        return cam_url("/proposicoes", siglaTipo=tipo, **win, **extra)

    totals = {}
    for tipo in TARGETS:
        r = http.get_json(url(tipo, itens=1))
        if not r.ok:
            raise RuntimeError(f"cannot count {tipo}: {r.error}")
        totals[tipo] = int(r.headers["x-total-count"])
    allocation = allocate(TARGETS, totals)
    items, skipped = [], []
    for tipo, k in allocation.items():
        if k == 0:
            continue
        positions = rng.sample(range(1, totals[tipo] + 1), min(totals[tipo], k + SPARE))
        got = 0
        for pos in positions:
            if got == k:
                break
            r = http.get_json(url(tipo, ordenarPor="id", ordem="ASC", itens=1, pagina=pos))
            rows = as_list(r.data.get("dados")) if r.ok else []
            if not rows:
                skipped.append({"siglaTipo": tipo, "position": pos})
                continue
            p = rows[0]
            items.append({"id": p["id"], "siglaTipo": p["siglaTipo"], "numero": p.get("numero"),
                          "ano": p.get("ano"), "dataApresentacao": p.get("dataApresentacao", ""),
                          "position": pos, "page_of_100": (pos - 1) // 100 + 1})
            got += 1
        if got < k:
            raise RuntimeError(f"only {got}/{k} {tipo} fetched")
    if len({i["id"] for i in items}) != len(items):
        raise RuntimeError("duplicate ids in sample")
    return {"window": win, "totals_by_type": totals, "targets": TARGETS, "allocation": allocation,
            "skipped_positions": skipped, "items": items}


def _is_deliberative(tipo: str) -> bool:
    t = tipo.upper()
    return "DELIBERATIVA" in t and "NÃO DELIBERATIVA" not in t and "NAO DELIBERATIVA" not in t


def build_senado(http: Http, rng: random.Random, today: date) -> dict:
    days = week_days(today)
    pool: dict[int, dict] = {}
    checked = []

    def scan(d: date):
        checked.append(d.isoformat())
        r = http.get_json(f"{SEN}/plenario/agenda/dia/{_ymd(d)}", accept="application/json")
        if not r.ok:
            return
        for s in parse_agenda(r.data)["sessoes"]:
            if _is_deliberative(s["tipo"]):
                for m in s["materias"]:
                    pool.setdefault(m["codigo"], {**m, "sessao_data": s["data"] or d.isoformat(),
                                                  "sessao_tipo": s["tipo"],
                                                  "sessao_codigo": s["codigo_sessao"]})

    for d in days:
        scan(d)
    nxt = days[-1]
    while len(pool) < N_SENADO and (nxt - days[-1]).days < SENADO_MAX_EXTRA_DAYS:
        nxt += timedelta(days=1)
        scan(nxt)
    if len(pool) < N_SENADO:
        raise RuntimeError(f"only {len(pool)} deliberative matérias found on the agenda")

    candidates = list(pool.values())
    rng.shuffle(candidates)
    items, skipped = [], []
    for m in candidates:
        if len(items) == N_SENADO:
            break
        r = http.get_json(f"{SEN}/processo?codigoMateria={m['codigo']}", accept="application/json")
        p = parse_processo(r.data, m["codigo"]) if r.ok else None
        if not p or not p["id"]:
            skipped.append(m["codigo"])
            continue
        items.append({"codigoMateria": m["codigo"], "processo_id": p["id"],
                      "identificacao": m["identificacao"], "sessao_data": m["sessao_data"],
                      "sessao_tipo": m["sessao_tipo"], "sessao_codigo": m["sessao_codigo"]})
    if len(items) < N_SENADO:
        raise RuntimeError(f"only {len(items)} matérias resolved to a process id")
    return {"days_checked": checked, "pool_size": len(pool), "skipped_codigos": skipped, "items": items}


def build_panel(http: Http, seed: int, today: date, now: datetime) -> dict:
    rng = random.Random(seed)
    camara = build_camara(http, rng, today)
    senado = build_senado(http, rng, today)
    return {
        "built_at": now.isoformat(timespec="seconds"),
        "build_date": today.isoformat(),
        "seed": seed,
        "method": METHOD.format(targets=TARGETS, win=f"{camara['window']['dataInicio']}..{camara['window']['dataFim']}"),
        "camara": camara,
        "senado": senado,
    }


def main(argv=None, transport=None, sleep=None, now_fn=None, env=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seed", type=int, help="RNG seed (default: random, recorded in the file)")
    ap.add_argument("--today", help="build date YYYY-MM-DD (default: today in America/Sao_Paulo)")
    ap.add_argument("--out", default=str(HERE / "painel.json"))
    ap.add_argument("--force", action="store_true", help="overwrite an existing painel.json")
    args = ap.parse_args(argv)
    ua = coleta.require_user_agent(env)
    if ua is None:
        return 2
    out = Path(args.out)
    if out.exists() and not args.force:
        print(f"{out} already exists: the panel is built once. Use --force to rebuild.", file=sys.stderr)
        return 1
    now = (now_fn or (lambda: datetime.now(TZ)))()
    today = date.fromisoformat(args.today) if args.today else now.date()
    seed = args.seed if args.seed is not None else secrets.randbelow(2**31)
    http_kw = {"sleep": sleep} if sleep else {}
    http = Http(user_agent=ua, transport=transport or coleta.urllib_transport, max_retries=3, **http_kw)
    p = build_panel(http, seed, today, now)
    out.write_text(json.dumps(p, ensure_ascii=False, indent=1))
    c = {}
    for i in p["camara"]["items"]:
        c[i["siglaTipo"]] = c.get(i["siglaTipo"], 0) + 1
    print(f"wrote {out}: {len(p['camara']['items'])} Câmara ids {c}, "
          f"{len(p['senado']['items'])} Senado entries, seed={seed}, calls={http.n_calls}, errors={http.n_errors}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
