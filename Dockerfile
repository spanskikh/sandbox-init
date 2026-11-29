FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/src \
    AUDIT_DB_PATH=/app/data/audit.duckdb \
    CLUSTER_TOPOLOGY=container

RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid appuser --create-home --shell /bin/bash appuser

WORKDIR /app

COPY pyproject.toml README.md CHANGELOG.md ./
COPY src/ ./src/
COPY tests/ ./tests/
COPY docs/ ./docs/
COPY scripts/ ./scripts/
COPY .github/ ./.github/

RUN pip install --upgrade pip \
    && pip install --no-cache-dir ".[dev]" \
    && mkdir -p /app/data /app/logs \
    && chown -R appuser:appuser /app

USER appuser

CMD ["python", "-m", "sandbox_init.server"]
