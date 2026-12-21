# AGENTS.md

Instructions for AI coding agents and automated contributors working in `PicadoLabs/ai-model-router`.

## Project Overview

AI Model Router is a self-hosted LLM request routing platform with:
- **Backend (`backend/app/`)**: FastAPI service, request analyzer, rules engine, multi-criteria scorer, Thompson Sampling bandit, provider adapters, SQLAlchemy async storage, Redis SSE event bus, Prometheus metrics, and Typer CLI.
- **Frontend (`frontend/src/`)**: React 19 + TypeScript + Vite dashboard ("Traffic Control Room").
- **SDKs (`sdk/python/`, `sdk/typescript/`)**: Lightweight clients for Python (`modelrouter-sdk`) and TypeScript (`@picadolabs/modelrouter-sdk`).
- **Migrations (`alembic/`)**: Alembic migration history.

## Repository Layout

- `backend/main.py` — Uvicorn entry point.
- `backend/app/server.py` — FastAPI app, `lifespan` (`init_db()`, `init_redis()`, `close_redis()`), CORS, static SPA serving.
- `backend/app/api/routes.py` — REST and SSE endpoints.
- `backend/app/analyzer/` — `heuristics.py`, `semantic_classifier.py`, `analyzer.py`.
- `backend/app/router/` — `engine.py`, `scoring.py`, `rules_engine.py`, `thompson_sampling.py`.
- `backend/app/providers/` — `base.py`, `registry.py`, vendor adapters, and `mock_provider.py`.
- `backend/app/fallback/` — `handler.py` and `circuit_breaker.py`.
- `backend/app/storage/` — `database.py`, `models.py`, `redis_client.py`, `events_channel.py`.
- `backend/app/auth/` — `security.py` and `rate_limiter.py`.
- `backend/app/budgets/` — `manager.py`.
- `backend/app/experiments/` — `benchmark.py` and `service.py`.
- `backend/app/observability/` — `events.py`, `metrics.py`, `tracing.py`.
- `backend/app/cli/main.py` — Typer CLI (`modelrouter`).
- `backend/tests/` — Pytest unit and integration tests.

## Commands

### Backend Tests
```bash
pytest -v
```
Targeted run:
```bash
pytest backend/tests/test_rules_engine.py -v
```

### Frontend Build & Type Check
```bash
cd frontend
npm ci
npm run build
```

### Local Development
```bash
# Terminal 1 (Backend)
cd backend
uvicorn app.server:app --port 8000

# Terminal 2 (Frontend)
cd frontend
npm run dev
```

## Coding Conventions & PR Rules

- Keep changes minimal, focused, and strictly scoped to the issue.
- Add or update unit tests in `backend/tests/` for backend behavior changes.
- Match existing Python style (type hints, async/await where appropriate, trailing newlines, PEP 8 spacing).
- Never commit `.env`, API keys, tokens, or local SQLite database files (`model_router.db`).
- Never make unverified performance, benchmark, or security claims in code comments, docs, or PR descriptions.
- Keep CI green: all backend matrix jobs (Python 3.10, 3.11, 3.12) and the frontend build check must pass.

## Known Boundaries & Honest Caveats

- `AUTH_REQUIRED` defaults to `false` for local development; do not assume admin endpoints are protected without auth enabled.
- `backend/app/experiments/benchmark.py` uses `exec()` for non-mock code evaluation (tracked in Issue #57).
- `backend/app/analyzer/semantic_classifier.py` uses sparse lexical + character 4-gram cosine similarity; the optional ONNX session loader is not used for inference in `classify()`.
- `ThompsonSamplingBandit` persists posteriors to SQLite/PostgreSQL on feedback, but startup cache hydration is not yet implemented (tracked in Issue #59).
- `CircuitBreakerManager` state is process-local (in-memory dictionary per worker).
- `backend/app/storage/database.py` seeds defaults only when tables are empty; existing SQLite DBs require explicit migration/updates.
