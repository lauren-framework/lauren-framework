---
name: docker-compose-setup
description: Shows a production-ready multi-stage Dockerfile and docker-compose stack for a Lauren application with PostgreSQL and Redis. Use when containerising a Lauren service for local development, CI, or production deployment.
---

> Use `codemap find "LaurenFactory"` to verify the application entrypoint before adjusting the Dockerfile CMD.

# Docker Multi-Stage Build & docker-compose Stack

## Dockerfile (multi-stage)

```dockerfile
# syntax=docker/dockerfile:1
# Stage 1: dependency builder — installs packages into an isolated venv
FROM python:3.11-slim AS builder
WORKDIR /app

# Install uv for fast dependency resolution
COPY requirements.txt ./
RUN pip install --no-cache-dir uv \
    && uv venv .venv \
    && uv pip install --no-cache -r requirements.txt

# Stage 2: lean runtime image
FROM python:3.11-slim AS runtime
WORKDIR /app

# Copy the pre-built venv from the builder stage
COPY --from=builder /app/.venv ./.venv

# Copy application source
COPY ./app ./app
COPY ./main.py .

# Activate the venv
ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

EXPOSE 8000

# Use uvicorn with the ASGI lifespan protocol enabled so @pre_destruct fires on SIGTERM
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--lifespan", "on"]
```

## main.py

```python
from lauren import LaurenFactory, ProxyConfig
from app.module import AppModule

# Only the network between Compose's reverse proxy and the app may supply
# forwarding headers; replace the CIDR with your actual proxy subnet. Add
# trust_host=True / trust_prefix=True only if the proxy always overwrites
# X-Forwarded-Host / X-Forwarded-Prefix: otherwise clients can write them.
app = LaurenFactory.create(
    AppModule,
    proxy=ProxyConfig(trusted=["172.16.0.0/12"]),
    public_base_url="https://api.example.com",
)
```

## docker-compose.yml

```yaml
version: "3.9"

services:
  api:
    build:
      context: .
      target: runtime
    ports:
      - "8000:8000"
    environment:
      DATABASE_URL: postgresql://app:secret@db:5432/appdb
      REDIS_URL: redis://redis:6379/0
    depends_on:
      db:
        condition: service_healthy
      redis:
        condition: service_healthy
    restart: unless-stopped

  db:
    image: postgres:16-alpine
    environment:
      POSTGRES_USER: app
      POSTGRES_PASSWORD: secret
      POSTGRES_DB: appdb
    volumes:
      - postgres_data:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U app -d appdb"]
      interval: 5s
      timeout: 5s
      retries: 5

  redis:
    image: redis:7-alpine
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 5s
      timeout: 3s
      retries: 5
    volumes:
      - redis_data:/data

volumes:
  postgres_data:
  redis_data:
```

## Development overrides (docker-compose.override.yml)

```yaml
version: "3.9"

services:
  api:
    build:
      target: builder   # use the builder stage to include dev tools
    volumes:
      - ./app:/app/app   # live-reload without rebuilding
      - ./main.py:/app/main.py
    command: >
      uvicorn main:app
        --host 0.0.0.0
        --port 8000
        --reload
        --lifespan on
    environment:
      DEBUG: "true"
```

## Environment variable injection via pydantic-settings

```python
from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    database_url: str = "sqlite:///./dev.db"
    redis_url: str = "redis://localhost:6379/0"
    debug: bool = False

    class Config:
        env_file = ".env"

settings = Settings()
```

## Health check endpoint (required by depends_on)

Add a `/health/live` endpoint (see the `health-check-probes` skill) so Docker can verify the API is up before routing traffic:

```yaml
api:
  healthcheck:
    test: ["CMD-SHELL", "curl -f http://localhost:8000/health/live || exit 1"]
    interval: 10s
    timeout: 5s
    retries: 3
    start_period: 15s
```

## Trusted proxy and URL generation

Do **not** enable `uvicorn --proxy-headers` together with Lauren's default
`ProxyConfig` client/scheme rewriting. When uvicorn has already applied proxy
headers, leave `ProxyConfig` out (or see `server_applied=True`) and configure one
layer only; see [URLs, Proxies & Signed Links](../../docs/guides/urls-and-proxies.md).
Forwarding headers from direct peers outside `trusted` are ignored. Ensure the
app port is not exposed to untrusted clients when a proxy is intended, and
set `public_base_url` to the externally accessible URL for emails/webhooks.

## Tips

- Always use `--lifespan on` with uvicorn so ASGI lifespan events fire and `@post_construct` / `@pre_destruct` hooks run on container start/stop.
- Pin image tags (`python:3.11-slim`, `postgres:16-alpine`) in production to avoid surprise upgrades.
- Store secrets in Docker secrets or a secrets manager — never in `docker-compose.yml`.
- The multi-stage build keeps the runtime image small (~120 MB vs ~600 MB for a full builder image) by leaving build tools and the pip cache in the `builder` stage.
