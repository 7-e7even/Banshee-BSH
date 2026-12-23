FROM python:3.12-slim

ARG BUILD_WITH_CLAMAV=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BNS_STORAGE_ROOT=/var/lib/banshee/storage \
    BNS_COLD_STORAGE_ROOT=/var/lib/banshee/cold-masters \
    BNS_QUARANTINE_ROOT=/var/lib/banshee/quarantine \
    BNS_JOB_WORKDIR_ROOT=/tmp/bns_jobs

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    $(if [ "$BUILD_WITH_CLAMAV" = "true" ]; then echo "clamav clamav-daemon"; fi) \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 10001 -s /usr/sbin/nologin bnsuser
WORKDIR /app

COPY requirements.lock requirements.txt ./
RUN pip install --no-cache-dir -r requirements.lock && pip install --no-cache-dir yt-dlp

COPY alembic.ini ./alembic.ini
COPY alembic ./alembic
COPY scripts/docker_entrypoint.sh /usr/local/bin/bsh-entrypoint
COPY app ./app

RUN chmod 0755 /usr/local/bin/bsh-entrypoint \
    && mkdir -p /var/lib/banshee/storage /var/lib/banshee/cold-masters /var/lib/banshee/quarantine /var/lib/banshee/deezer /tmp/bns_jobs \
    && chown -R 10001:10001 /app /var/lib/banshee /tmp/bns_jobs \
    && chmod 0750 /var/lib/banshee/storage \
    && chmod 0700 /var/lib/banshee/cold-masters /var/lib/banshee/quarantine /tmp/bns_jobs

USER 10001:10001
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/healthz || exit 1

ENTRYPOINT ["/usr/local/bin/bsh-entrypoint"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2", "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1,172.16.0.0/12,10.0.0.0/8"]
