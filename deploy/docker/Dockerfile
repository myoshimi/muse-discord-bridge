# Container image for muse-discord-bridge.
#
# Build from the repository root (compose.yaml next to this file does it):
#   docker build -f deploy/docker/Dockerfile -t muse-discord-bridge:local .
#
# No settings or secrets go into the image: they come from the env file at run
# time. README.md ("Docker で動かす") describes how to run it.

# Pinned by tag; both stages must use the same one, because the virtualenv made
# in the build stage points at this image's /usr/local/bin/python3.
ARG PYTHON_IMAGE=python:3.13.18-slim-trixie
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.12.3

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
# Use the image's Python, never a downloaded one; install real files (not an
# editable link to /src), so the runtime stage needs only the virtualenv.
ENV UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_EDITABLE=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
# Dependencies first, so editing the code doesn't refetch them.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project
COPY README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev

FROM ${PYTHON_IMAGE} AS runtime
# A dedicated account without a login shell. The socket's group is added at
# run time (compose.yaml: group_add), because its GID differs from host to host.
RUN groupadd --system --gid 10001 muse-bridge \
    && useradd --system --uid 10001 --gid muse-bridge --no-create-home \
        --home-dir /nonexistent --shell /usr/sbin/nologin muse-bridge \
    && install -d -m 0700 -o muse-bridge -g muse-bridge /data
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    BRIDGE_DB_PATH=/data/bridge.sqlite3
# The database lives in a volume mounted here; a new named volume takes this
# directory's owner and mode (muse-bridge, 0700).
WORKDIR /data
USER 10001:10001
ENTRYPOINT ["muse-discord-bridge"]
