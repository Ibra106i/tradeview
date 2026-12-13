# Tradeview: one always-on container.
#
# The app is stateful (SQLite, a parquet candle cache, a background alert
# poller), so this image expects a persistent volume at /data and exactly one
# machine. The Rust crates are development-only; nothing imports them at runtime.

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Source is needed before install: the project build reads pyproject + README
# and packages app/ and scripts/.
COPY pyproject.toml README.md ./
COPY app ./app
COPY scripts ./scripts
RUN pip install --no-cache-dir ".[mcp]"

ENV HOST=0.0.0.0 \
    PORT=8080 \
    DATA_DIR=/data

# The volume is mounted here by fly.toml. The image runs as root because a Fly
# volume arrives root-owned; the container is the security boundary and no shell
# is exposed.
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8080

# scripts.serve refuses a non-loopback bind without TRADEVIEW_ACCESS_TOKEN, so a
# misconfigured deploy fails loudly instead of publishing an open terminal.
CMD ["python", "-m", "scripts.serve"]
