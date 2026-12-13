FROM python:3.12-slim

ENV TZ=America/Sao_Paulo \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# zoneinfo needs the system tz database; fail the build if it is missing.
RUN (python -c "from zoneinfo import ZoneInfo; ZoneInfo('America/Sao_Paulo')" 2>/dev/null) \
    || (apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*) \
    && python -c "from zoneinfo import ZoneInfo; print('tz ok:', ZoneInfo('America/Sao_Paulo'))"

RUN useradd --create-home --uid 1000 app \
    && mkdir -p /app/data \
    && chown -R app:app /app
WORKDIR /app
COPY --chown=app:app coleta.py round_runner.py serve.py ./
USER app

# Unhealthy if serve.py has not written its heartbeat for 5 minutes.
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=2 \
    CMD python -c "import os,sys,time; sys.exit(0 if time.time()-os.path.getmtime('data/logs/heartbeat') < 300 else 1)"

CMD ["python", "serve.py"]
