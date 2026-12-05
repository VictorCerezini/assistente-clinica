# Image for hosting the app (Render, Koyeb, Fly.io, Cloud Run, a VPS...).
#   docker build -t assistente-clinica .
#   docker run -p 8000:8000 --env-file .env assistente-clinica
FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:0.11.18 /uv /usr/local/bin/uv

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY app ./app
COPY data/knowledge.json ./data/knowledge.json
COPY scripts/seed_demo.py scripts/start.sh ./scripts/

# Run as a normal user that can write only the data folder.
RUN useradd --create-home --uid 1000 app && chown -R app /app/data
USER app
ENV PATH="/app/.venv/bin:$PATH"

EXPOSE 8000
CMD ["sh", "scripts/start.sh"]
