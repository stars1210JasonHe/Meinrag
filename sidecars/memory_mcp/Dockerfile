# syntax=docker/dockerfile:1.6
# MEINRAG client-memory MCP sidecar. Build context = this directory.
# Holds no secret: callers' bearer tokens are passed through to the backend.

# ── build: resolve the locked deps into /app/.venv with uv ──
FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.7.21 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

# ── runtime: the venv only; no uv, no compiler, non-root ──
FROM python:3.13-slim
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin mcp \
    && mkdir /data && chown mcp:mcp /data
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    MEINRAG_BACKEND_URL=http://backend:8000 \
    MEINRAG_MCP_HOST=0.0.0.0 MEINRAG_MCP_PORT=8770 \
    MEINRAG_AUDIT_LOG=/data/meinrag_mcp_memory_audit.log
USER mcp
EXPOSE 8770
CMD ["meinrag-memory-mcp"]
