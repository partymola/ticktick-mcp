# Named stage rather than a bare `COPY --from=<image>`: Dependabot reads FROM
# instructions, so this is what keeps the uv pin under automated updates.
FROM ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f AS uv

# Build stage: uv installs from uv.lock, so the image is built from the exact
# resolved set rather than whatever a fresh resolve would pick today.
# git is needed because the ticktick-py fork is a git-source dependency.
#
# The patch tag, not `3.14-slim`, and that is what keeps digest updates coming.
# Dependabot treats the tag as the version and will not open a pull request for
# a version one already exists for, and a closed one still counts. So once a
# floating tag's pull request is closed, no later rebuild of it is offered. Both
# stages must move together, or the build and runtime images diverge.
FROM python:3.15.2-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS build

COPY --from=uv /uv /bin/uv

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ ./src/

RUN uv sync --frozen --no-dev

# Runtime stage: no git, just the built virtualenv and source. Patch tag for
# the reason given on the build stage, and it must match it.
FROM python:3.15.2-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

WORKDIR /app

COPY --from=build /app /app

# Must be set in this stage: an ENV above a later FROM belongs to that stage and
# never reaches the image. The default resolves under the container's own HOME,
# which nothing is told to mount - so the cached OAuth token and v2 session
# token go with the container and a password signon runs on every start, which
# TickTick throttles.
ENV TICKTICK_MCP_DOTENV_DIR=/data
VOLUME ["/data"]

# Ownership proof for the MCP registry (must match server.json name).
LABEL io.modelcontextprotocol.server.name="io.github.partymola/ticktick-mcp"

ENTRYPOINT ["/app/.venv/bin/ticktick-mcp"]
