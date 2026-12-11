# Build context is the repository root, not deploy/:
#   docker build -f deploy/Dockerfile -t voice-booking-agent .
FROM python:3.15-slim AS build
WORKDIR /app
ARG UV_VERSION=0.13.13
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
RUN pip install "uv==${UV_VERSION}"
COPY backend/pyproject.toml backend/uv.lock ./
COPY backend/src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.15-slim
# Runtime user is fixed at uid/gid 10001; bind-mounted secrets must be group-readable by it.
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --create-home --shell /usr/sbin/nologin app
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/app
COPY --from=build /app/.venv /app/.venv
# Code stays root-owned and read-only for the runtime user.
COPY backend/alembic.ini ./
COPY backend/alembic ./alembic
COPY backend/src ./src
USER 10001:10001
EXPOSE 8000
ENTRYPOINT ["uvicorn", "voice_booking.main:app", "--host", "0.0.0.0", "--port", "8000"]