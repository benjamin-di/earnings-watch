# syntax=docker/dockerfile:1.7
FROM node:24-bookworm-slim AS clis
RUN --mount=type=cache,target=/root/.npm \
    npm install --prefix /opt/clis @anthropic-ai/claude-code@2.1.312 @openai/codex@0.164.0
FROM ghcr.io/astral-sh/uv:0.13.5 AS uv
FROM python:3.12-slim-bookworm AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/home/earnings EARNINGS_WATCH_DATA_DIR=/data PATH=/app/.venv/bin:$PATH
RUN useradd --uid 1000 --create-home earnings && mkdir /data && chown earnings /data
WORKDIR /app
FROM base AS dependencies
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
RUN --mount=type=cache,target=/home/earnings/.cache/uv \
    uv sync --locked --no-dev --extra filings --no-install-project
COPY src ./src
COPY scripts/stamp-build-identity.py scripts/check-build-identity.py /tmp/
ARG SOURCE_REVISION
ARG PRODUCT_VERSION
RUN --mount=type=cache,target=/home/earnings/.cache/uv \
    test -n "$SOURCE_REVISION" && test -n "$PRODUCT_VERSION" && \
    python /tmp/stamp-build-identity.py --revision "$SOURCE_REVISION" --version "$PRODUCT_VERSION" --root /app && \
    uv sync --locked --no-dev --extra filings --no-editable && \
    /app/.venv/bin/python -I /tmp/check-build-identity.py --revision "$SOURCE_REVISION" --version "$PRODUCT_VERSION"
FROM base AS serve
COPY --from=dependencies /app/.venv /app/.venv
COPY scripts/check-build-identity.py /usr/local/bin/check-build-identity.py
USER 1000:1000
VOLUME /data
HEALTHCHECK --interval=60s --timeout=10s CMD ["earnings-watch", "health", "--json"]
ENTRYPOINT ["earnings-watch"]
CMD ["serve", "--http", "--host", "0.0.0.0"]
FROM base AS worker-deps
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
RUN --mount=type=cache,target=/home/earnings/.cache/uv \
    uv sync --locked --no-dev --extra filings --extra market --no-install-project
COPY src ./src
COPY scripts/stamp-build-identity.py scripts/check-build-identity.py /tmp/
ARG SOURCE_REVISION
ARG PRODUCT_VERSION
RUN --mount=type=cache,target=/home/earnings/.cache/uv \
    test -n "$SOURCE_REVISION" && test -n "$PRODUCT_VERSION" && \
    python /tmp/stamp-build-identity.py --revision "$SOURCE_REVISION" --version "$PRODUCT_VERSION" --root /app && \
    uv sync --locked --no-dev --extra filings --extra market --no-editable && \
    /app/.venv/bin/python -I /tmp/check-build-identity.py --revision "$SOURCE_REVISION" --version "$PRODUCT_VERSION"
FROM base AS worker
USER root
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends libstdc++6 ca-certificates
COPY --from=worker-deps /app/.venv /app/.venv
COPY scripts/check-build-identity.py /usr/local/bin/check-build-identity.py
COPY --from=clis /usr/local/bin/node /usr/local/bin/node
COPY --from=clis /opt/clis /opt/clis
ENV PATH=/opt/clis/node_modules/.bin:$PATH
USER 1000:1000
VOLUME /data
HEALTHCHECK --interval=60s --timeout=10s CMD ["earnings-watch", "health", "--json"]
ENTRYPOINT ["earnings-watch"]
CMD ["worker"]
FROM base AS filings-deps
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
RUN --mount=type=cache,target=/home/earnings/.cache/uv \
    uv sync --locked --no-dev --extra filings --extra extractor --no-install-project
COPY src ./src
COPY scripts/stamp-build-identity.py scripts/check-build-identity.py /tmp/
ARG SOURCE_REVISION
ARG PRODUCT_VERSION
RUN --mount=type=cache,target=/home/earnings/.cache/uv \
    test -n "$SOURCE_REVISION" && test -n "$PRODUCT_VERSION" && \
    python /tmp/stamp-build-identity.py --revision "$SOURCE_REVISION" --version "$PRODUCT_VERSION" --root /app && \
    uv sync --locked --no-dev --extra filings --extra extractor --no-editable && \
    /app/.venv/bin/python -I /tmp/check-build-identity.py --revision "$SOURCE_REVISION" --version "$PRODUCT_VERSION"
FROM base AS filings
USER root
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    useradd --uid 1001 --create-home --shell /usr/sbin/nologin appuser && \
    apt-get update && apt-get install -y --no-install-recommends poppler-utils tesseract-ocr qpdf ffmpeg openssh-client ca-certificates
COPY --from=filings-deps /app/.venv /app/.venv
COPY scripts/check-build-identity.py /usr/local/bin/check-build-identity.py
ENV FILINGS_DATA_DIR=/data
USER 1000:1000
VOLUME /data
ENTRYPOINT ["filings-library"]
CMD ["serve"]
