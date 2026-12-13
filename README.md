# CPDD open-data collector

A measurement spike for the Jabuti project at CPDD: how often should we collect Brazilian Congress
open data? One **round** is one pass of the collector over the Câmara and Senado open-data APIs.
Rounds run on weekdays at 8h, 12h, 16h and 20h BRT (America/Sao_Paulo); the analysis script then
shows how much changes between rounds.

## Requirements

- Python 3.12, standard library only (no `pip install`).
- Docker with Compose (optional, to run the collector as a container).

## Setup

The APIs ask clients to identify themselves, so every entry point needs your e-mail in
`USER_AGENT_EMAIL` (sent as `User-Agent: CPDD (<email>)`). Without it, the scripts print one line
and exit with code 2 before making any request.

    cp .env.example .env        # then edit .env and set your e-mail
    set -a; . ./.env; set +a    # load it for local runs (compose reads .env by itself)

## Usage

Build the fixed panel of 20 Câmara and 5 Senado proposals (once; writes `painel.json`):

    python3 painel.py

Run one round without writing anything, or for real:

    python3 coleta.py --dry-run
    python3 coleta.py                      # nearest 8/12/16/20h slot
    python3 round_runner.py                # applies the window, weekday and missed-slot rules

Run the container (it runs `serve.py`, which starts a round whenever a slot is due; needs
`painel.json` next to `compose.yaml`):

    docker compose up -d --build
    docker compose logs -f
    docker compose down                    # stop

`FIRST_SLOT` and `LAST_SLOT` (`YYYY-MM-DDTHH:MM`, BRT) select the collection window. When unset or
empty, the defaults in `round_runner.py` apply: the original window, 2026-12-02 to 2026-12-15.
Set them in `.env` (or the environment) to collect in another period.

## What is written to `data/`

- `rounds.csv`: one row per slot (status `ok`, `partial`, `error` or `missed`, call counts, timings, signals).
- `panel_long.csv`: one row per panel item per round (last movement stamp, situation, sequence).
- `ids/<slot>.json`: the ids seen in that round (proposals presented, agenda entries).
- `logs/heartbeat`: written every tick by `serve.py`; the container health check reads it.

## Analysis

    python3 analysis/analyze.py --data data --out analysis

Reads a `data/` folder with the layout above (read-only) and writes `results.md`, `results.json`
and `rounds_sheet.csv` into `--out`.

## Tests

    python3 -m pytest -q

The tests use recorded API responses (`tests/fixtures`) and a fake transport; they never touch the
network and set `USER_AGENT_EMAIL` themselves.

## API courtesy

At most one request per second (enforced by the HTTP client) and an identified User-Agent.

## Limits

Weekdays only: weekends and holidays are not collected. A computer that sleeps during a slot
degrades that round (late start or a `missed` row); run the container on an always-on host.
