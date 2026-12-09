FROM ghcr.io/astral-sh/uv:0.11.7 AS uv
FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/cxo/.venv/bin:$PATH"

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libpango-1.0-0 \
        libpangoft2-1.0-0 \
        libharfbuzz-subset0 \
        libgdk-pixbuf-2.0-0 \
        shared-mime-info \
        fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/cxo
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache
COPY app ./app
COPY alembic.ini ./
COPY migrations ./migrations

USER 1000:1000

FROM golang:1.27.4-bookworm AS age-build
WORKDIR /build
COPY maintenance-age/ ./
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -o /age-stream .

# Use the same PostgreSQL major and Debian release as the deployment.
FROM pgvector/pgvector:0.8.7-pg17-bookworm AS maintenance
COPY --from=runtime /usr/local/ /usr/local/
COPY --from=runtime /opt/cxo/ /opt/cxo/
COPY --from=age-build /age-stream /usr/local/bin/age-stream
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/cxo/.venv/bin:$PATH"
WORKDIR /opt/cxo
USER 1000:1000
ENTRYPOINT ["python", "-m", "app.modules.operations.cxo_maint"]

FROM runtime AS app
