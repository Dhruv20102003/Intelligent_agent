FROM mcr.microsoft.com/playwright/python:v1.66.1-noble

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_BREAK_SYSTEM_PACKAGES=1 PORT=10000

WORKDIR /app

COPY pyproject.toml ./
RUN mkdir -p app && touch app/__init__.py && pip install . "playwright==1.66.1" && rm -rf app

COPY alembic.ini ./
COPY migrations ./migrations
COPY config ./config
COPY app ./app
COPY scripts ./scripts
RUN pip install --no-deps . && chown -R pwuser:pwuser /app

USER pwuser
EXPOSE 10000
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-10000}"]
