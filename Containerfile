FROM python:3.15-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

# Install dependencies first for better layer caching
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Copy application code, templates, static assets, and .po translations
COPY app ./app

# Install the project and compile translation catalogs (.po -> .mo)
RUN uv sync --frozen --no-dev \
 && /app/.venv/bin/pybabel compile -d app/translations

ENV PATH="/app/.venv/bin:$PATH"
ENV DATA_DIR="/data"

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
