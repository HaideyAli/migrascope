FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-default-groups --group service --no-install-project
COPY src src
RUN uv sync --locked --no-default-groups --group service --no-editable

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --create-home migrascope \
    && install -d -o migrascope /var/lib/migrascope
WORKDIR /app
COPY --from=build /app/.venv .venv
COPY service service
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER migrascope
EXPOSE 8000
CMD ["uvicorn", "service.app:create_app", "--factory", "--host", "0.0.0.0", "--no-access-log"]
