# foodies-agent: FastAPI + Google ADK service.
# Build:  docker build -t foodies-agent .
# Run:    docker run --rm -p 8080:8080 --env-file .env foodies-agent
# Configuration comes only from runtime environment variables (see README, "Run with Docker").

# ---- build: resolve the locked dependencies (incl. foodies-core from its git tag) into /app/.venv
FROM python:3.12.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.9.26 /uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY README.md ./
COPY foodies_agent ./foodies_agent
RUN uv sync --frozen --no-dev --no-editable

# ---- runtime: only the virtualenv, as a non-root user
FROM python:3.12.12-slim-bookworm
RUN useradd --create-home --uid 10001 app
COPY --from=build --chown=app:app /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    MALLOC_ARENA_MAX=2 \
    LITELLM_LOCAL_MODEL_COST_MAP=True
USER app
WORKDIR /home/app
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8080\")}/health', timeout=4)"
CMD ["sh", "-c", "exec uvicorn foodies_agent.server:app --host 0.0.0.0 --port ${PORT}"]
