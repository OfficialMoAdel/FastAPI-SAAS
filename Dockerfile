# --------- Builder Stage ---------
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS builder

# Set environment variables for uv
ENV UV_COMPILE_BYTECODE=1
ENV UV_LINK_MODE=copy

WORKDIR /app

# Install dependencies first (for better layer caching)
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev

# Copy the project source code
COPY . .

# Install the project in non-editable mode (P2-8)
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# --------- Final Runtime Stage ---------
FROM python:3.13-slim-bookworm AS runtime

# System dependencies for runtime (curl for HEALTHCHECK; asyncpg is pure-Python, no libpq-dev needed)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Create a non-root user for security
RUN useradd -m -s /bin/bash app

# Set the working directory
WORKDIR /code

# Copy the virtual environment from the builder stage
COPY --from=builder --chown=app:app /app/.venv /app/.venv
# Copy application source code (required for standalone docker build)
COPY --from=builder --chown=app:app /app/src /code/src

# Set PATH to use the virtual environment
ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONPATH="/code"

# The app writes rotating file logs to <repo-root>/logs, which resolves to
# /code/logs given WORKDIR /code and PYTHONPATH=/code (AppSettings.LOG_DIR,
# core/config/app.py). Owned by app BEFORE dropping privileges.
RUN mkdir -p /code/logs && chown -R app:app /code/logs

# Switch to the non-root user
USER app

# Expose port
EXPOSE 8000

# P0-D (41.1): Container liveness check against /api/v1/health
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/v1/health || exit 1

# -------- replace with comment to run with gunicorn --------
# Use graceful wrapper with bounded Uvicorn shutdown timeout (30s).
CMD ["python", "-m", "src.app.server", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "30"]
# Alternative multi-worker Gunicorn command:
# NOTE: Gunicorn does NOT run GracefulUvicornServer, so SHUTDOWN_DRAIN_DELAY_SECONDS
# is not active under Gunicorn (mark_draining() fires on ASGI lifespan shutdown).
# Multi-worker Gunicorn deployments must use Kubernetes preStop or external LB deregistration.
# CMD ["gunicorn", "src.app.main:app", "-w", "4", "-k", "uvicorn.workers.UvicornWorker", "-b", "0.0.0.0:8000", "--graceful-timeout", "30"]

# --------- Explicit Perf Target (P2-C 41.4) ---------
FROM runtime AS perf
COPY --from=builder --chown=app:app /app/scripts /code/scripts