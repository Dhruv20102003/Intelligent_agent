FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PORT=10000

WORKDIR /app

# Create non-root user up front and prepare shared Playwright directory
RUN useradd --create-home --uid 1000 appuser \
    && mkdir -p /ms-playwright \
    && chown appuser:appuser /ms-playwright

# Install Python dependencies and Chromium headless shell in a cacheable layer.
# Using --only-shell avoids bundling full Chromium, Firefox, and WebKit on Render's free tier.
COPY pyproject.toml ./
RUN mkdir -p app && touch app/__init__.py \
    && pip install --no-cache-dir . \
    && python -m playwright install --with-deps chromium --only-shell \
    && chmod -R a+rX /ms-playwright \
    && rm -rf app

# Copy application code and install the package metadata without re-downloading deps
COPY alembic.ini ./
COPY migrations ./migrations
COPY config ./config
COPY app ./app
COPY scripts ./scripts
RUN pip install --no-cache-dir --no-deps . \
    && chown -R appuser:appuser /app

USER appuser
ENV HOME=/home/appuser

EXPOSE 10000

# Use exec so uvicorn receives SIGTERM directly for graceful shutdown
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-10000}"]
