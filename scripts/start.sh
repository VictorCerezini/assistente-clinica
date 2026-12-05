#!/bin/sh
# Container start-up (see Dockerfile): with SEED_DEMO=true, a fresh database
# gets the example chats first, so the panel isn't empty. Then the app runs.
# One uvicorn process only: the per-chat locks live in its memory.
set -e
if [ "$SEED_DEMO" = "true" ]; then
  python scripts/seed_demo.py --if-empty || echo "Example chats not added (see above); starting anyway."
fi
exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port "${PORT:-8000}"
