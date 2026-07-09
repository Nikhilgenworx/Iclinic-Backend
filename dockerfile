# ─── iClinic Backend (AI Agent Service) ──────────────────────────────────────────
# Multi-stage build for smaller production image
#
# Build context: project root (ICLINIC/)
# Usage: docker build -f Backend/dockerfile -t iclinic-backend .

# Stage 1: Install dependencies
FROM python:3.12-slim AS builder

WORKDIR /build

# Copy dependency file and install
COPY pyproject.toml /build/pyproject.toml

# Create a minimal package structure so pip install -e . works
RUN mkdir -p /build/Backend/src && \
    touch /build/Backend/src/__init__.py

# psycopg2-binary ships pre-compiled — no gcc/libpq-dev needed
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -e . && \
    pip install --no-cache-dir langgraph-checkpoint-redis

# Stage 2: Production image
FROM python:3.12-slim

WORKDIR /app

# Copy installed packages from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Copy Backend application code
COPY Backend/ /app/

# Copy Auth-Backend models (needed by alembic/env.py for shared migrations)
COPY Auth-Backend/src/data/models /Auth-Backend/src/data/models

# Add src to PYTHONPATH so both `src.*` and `control.*` imports resolve
ENV PYTHONPATH="/app:/app/src"

EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" || exit 1

# Run with uvicorn (single worker — LangGraph uses in-memory state)
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
