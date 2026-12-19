# syntax=docker/dockerfile:1
# Collab Board — single-container image.
# The app is single-process by design (in-memory rooms + SQLite), so
# one service is the whole stack; scaling past one replica would need
# Redis pub/sub for rooms (see README "Scaling").
#
# Two stages: dependencies are installed into a virtualenv in `build`
# and only that venv + the app package are copied into `runtime`, so
# pip's caches and the build-time manifest never reach the final image.
# The base is pinned by digest (tags move); Dependabot's docker
# ecosystem bumps the digest.

FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS build

ENV PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Bind-mount the manifest (pip only reads it) and keep pip's download
# cache in a BuildKit cache mount, outside every layer.
RUN --mount=type=bind,source=requirements.txt,target=/tmp/requirements.txt \
    --mount=type=cache,target=/root/.cache/pip \
    pip install -r /tmp/requirements.txt


FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    COLLAB_DB_PATH=/data/collab.db

WORKDIR /app

# Non-root runtime user (fixed ids, so volume ownership is predictable)
# + the data directory it owns. The code stays root-owned: the app user
# can read it but not change it.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home app \
    && mkdir -p /data && chown app:app /data

COPY --from=build /opt/venv /opt/venv
COPY --link app ./app

USER app
EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
