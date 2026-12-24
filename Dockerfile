FROM python:3.12-alpine3.20 AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apk add --no-cache \
    build-base \
    python3-dev \
    linux-headers \
    libffi-dev \
    openssl-dev \
    postgresql-dev \
    zlib-dev \
    jpeg-dev \
    libwebp-dev

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /build
COPY requirements.lock requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip wheel \
    && pip install --no-cache-dir -r requirements.lock \
    && pip install --no-cache-dir yt-dlp


FROM python:3.12-alpine3.20 AS runtime

ARG BUILD_WITH_CLAMAV=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    BNS_STORAGE_ROOT=/var/lib/banshee/storage \
    BNS_COLD_STORAGE_ROOT=/var/lib/banshee/cold-masters \
    BNS_QUARANTINE_ROOT=/var/lib/banshee/quarantine \
    BNS_JOB_WORKDIR_ROOT=/tmp/bns_jobs

RUN apk add --no-cache \
    ffmpeg \
    curl \
    tzdata \
    ca-certificates \
    openssl \
    libffi \
    libpq \
    libstdc++ \
    libgomp \
    libjpeg-turbo \
    libwebp \
    zlib \
    && if [ "$BUILD_WITH_CLAMAV" = "true" ]; then apk add --no-cache clamav clamav-daemon; fi

RUN addgroup -g 10001 -S bnsuser \
    && adduser -u 10001 -S -D -G bnsuser -s /sbin/nologin bnsuser

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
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
