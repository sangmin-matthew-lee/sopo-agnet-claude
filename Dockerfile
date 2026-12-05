# Cloud Run image for SOPO Agent. Deploy with --max-instances=1 (one SQLite writer).
# Set LITESTREAM_BUCKET to persist the DB to GCS (see README); unset = DB is lost when the instance stops.
FROM python:3.12-slim

COPY --from=litestream/litestream:0.3.13 /usr/local/bin/litestream /usr/local/bin/litestream

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PORT=8080 \
    SOP_DB_PATH=/tmp/sop_demo.db

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY main.py pipeline.py ./
COPY core ./core
COPY sop_agents ./sop_agents
COPY live ./live
COPY static ./static
COPY litestream.yml ./
COPY scripts/start.sh ./scripts/start.sh

RUN useradd --create-home appuser
USER appuser

EXPOSE 8080
# --proxy-headers: trust Cloud Run's proxy for https URLs (e.g. dashboard links when PUBLIC_BASE_URL is unset).
CMD ["/app/scripts/start.sh"]
