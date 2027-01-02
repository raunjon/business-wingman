# Wingman: `wingman serve` on port 8000. Knowledge is read from /app/knowledge (the eventco example until a
# folder is mounted over it); SQLite data, when used, and the saved copy of API offerings live in /data.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY README.md LICENSE ./
COPY src ./src
RUN uv sync --locked --no-dev

RUN useradd --system --uid 10001 --home-dir /app wingman \
    && mkdir /data && chown wingman /data

# Owned by the app's user, so the dashboard editor can save into the example when no folder is mounted
# over it (BW-58/59). Saves there last only as long as the container: mount a folder to keep them.
COPY --chown=wingman examples/eventco ./knowledge
USER wingman

ENV PATH=/app/.venv/bin:$PATH \
    KNOWLEDGE_DIR=/app/knowledge \
    KNOWLEDGE_ROOT=/data/knowledge \
    DATABASE_URL=sqlite:////data/wingman.db \
    OFFERINGS_SAVED_COPY=/data/offerings.json

EXPOSE 8000
CMD ["wingman", "serve"]
