# syntax=docker/dockerfile:1.7
FROM node:22.23.4-bookworm-slim@sha256:5ec23b7c622b00547753bc6ffd78085dd868a68aeb41c8e0a1418f033e13d96d AS node
FROM python:3.12-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app
RUN apt-get update && apt-get install -y --no-install-recommends \
    bash bubblewrap ca-certificates curl git jq ripgrep build-essential \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
WORKDIR /app
ARG STLC_RUNTIME_DEPENDENCY_PROFILE=local
COPY src/requirements*.txt /app/
# pip.conf supplies the authenticated private package index through a BuildKit
# secret. It is not copied into an image layer.
RUN --mount=type=secret,id=pip_config,required=true \
    case "$STLC_RUNTIME_DEPENDENCY_PROFILE" in local) lock=requirements.txt ;; aws|azure) lock="requirements.${STLC_RUNTIME_DEPENDENCY_PROFILE}.txt" ;; *) exit 1 ;; esac && \
    PIP_CONFIG_FILE=/run/secrets/pip_config python -m pip install --no-cache-dir \
    -r "/app/$lock" --require-hashes
COPY src /app/src
RUN useradd --create-home --uid 10001 appuser && mkdir -p /app/workspace \
    && chown appuser:appuser /app/workspace
ENV ET_AI_STLC_WORKSPACE=/app/workspace
USER appuser
CMD ["python", "-m", "src.api"]

FROM runtime AS managed_runtime
CMD ["andromeda-runtime-server"]

# Plain docker build retains the local webhook default.
FROM runtime AS webhook
