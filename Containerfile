# --- Stage 1: Build virtualenv ---
FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS builder

COPY --from=ghcr.io/astral-sh/uv:latest@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /uvx /bin/

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY app ./app
RUN uv sync --frozen --no-dev \
 && /app/.venv/bin/pybabel compile -d app/translations

# --- Stage 2: Final minimal runtime ---
FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d

# Upgrade base OS packages and remove system pip/setuptools build metadata
RUN apt-get update \
 && apt-get upgrade -y \
 && apt-get autoremove -y \
 && apt-get clean \
 && rm -rf /var/lib/apt/lists/* \
 && rm -rf /usr/local/lib/python3.*/site-packages/pip* \
 && rm -rf /usr/local/lib/python3.*/site-packages/setuptools* \
 && rm -rf /usr/local/bin/pip*

RUN groupadd --gid 10001 app \
 && useradd --uid 10001 --gid app --shell /usr/sbin/nologin --create-home app

WORKDIR /app

# Copy the prepared application and venv from builder (zero build tools in runtime)
COPY --from=builder --chown=10001:10001 /app /app

RUN mkdir -p /data \
 && chown -R 10001:10001 /data

ENV PATH="/app/.venv/bin:$PATH"
ENV DATA_DIR="/data"

USER 10001:10001

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
