import asyncio
import json
import os
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from sse_starlette.sse import EventSourceResponse
from sqlalchemy import select, desc

from typing import List, Optional

from app.config.settings import get_settings
from app.storage.database import init_db, AsyncSessionLocal
from app.storage.models import RequestRecord
from app.api.routes import router as api_router
from app.api.openai_routes import router as openai_router, drain_background_tasks

import logging
from app.storage.redis_client import init_redis, close_redis
from app.router.thompson_sampling import thompson_bandit

logger = logging.getLogger("model_router.server")
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize SQLite database and seed defaults
    await init_db()
    # Hydrate Thompson Sampling Bayesian posteriors from database
    try:
        async with AsyncSessionLocal() as session:
            hydrated_count = await thompson_bandit.hydrate(session)
            logger.info(f"Hydrated {hydrated_count} Thompson Sampling posterior(s) from database")
    except Exception as e:
        logger.warning(f"Failed to hydrate Thompson Sampling posteriors during startup: {e}")
    # Initialize Redis Pub/Sub client if configured (falls back gracefully if unavailable)
    try:
        await init_redis()
    except Exception as e:
        logger.warning(f"Failed to initialize Redis during startup: {e}")
    yield
    # Drain pending streamed telemetry/budget tasks before teardown
    try:
        await drain_background_tasks(timeout=5.0)
    except Exception:
        pass
    # Clean teardown on shutdown
    try:
        await close_redis()
    except Exception:
        pass


app = FastAPI(
    title="Model Router",
    description="Intelligent LLM Request Routing Platform — AI Traffic Control Room",
    version="1.0.0",
    lifespan=lifespan,
)

def setup_cors(app: FastAPI, allowed_origins: Optional[List[str]] = None) -> None:
    """
    Configure CORS middleware on the FastAPI application with credentialed support.
    Permits specified allowed_origins as well as local development origins via regex.
    """
    origins = allowed_origins if allowed_origins is not None else settings.ALLOWED_ORIGINS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


# CORS configuration (compliant with credentials)
setup_cors(app)

app.include_router(api_router)
app.include_router(openai_router)


@app.exception_handler(StarletteHTTPException)
async def openai_v1_http_exception_handler(request: Request, exc: StarletteHTTPException):
    """
    Return OpenAI-compatible `{"error": {...}}` envelopes at the response root for `/v1/*`
    routes (covering both FastAPI HTTPExceptions and router-level 404/405 responses)
    instead of FastAPI's default `{"detail": ...}` wrapper.
    """
    if request.url.path == "/v1" or request.url.path.startswith("/v1/"):
        if isinstance(exc.detail, dict) and "error" in exc.detail:
            payload = exc.detail
        else:
            error_type = (
                "authentication_error"
                if exc.status_code == 401
                else ("rate_limit_error" if exc.status_code == 429 else "invalid_request_error")
            )
            payload = {
                "error": {
                    "message": str(exc.detail),
                    "type": error_type,
                    "param": None,
                    "code": None,
                }
            }
        return JSONResponse(status_code=exc.status_code, content=payload, headers=exc.headers)
    return await http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def openai_v1_validation_exception_handler(request: Request, exc: RequestValidationError):
    """Return OpenAI-compatible `{"error": {...}}` envelopes for `/v1/*` schema validation errors."""
    if request.url.path == "/v1" or request.url.path.startswith("/v1/"):
        errors = exc.errors()
        message = "; ".join(
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}" for err in errors
        )
        first_param = None
        if errors and errors[0].get("loc"):
            loc = [str(part) for part in errors[0]["loc"] if part != "body"]
            first_param = ".".join(loc) if loc else None
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "message": message,
                    "type": "invalid_request_error",
                    "param": first_param,
                    "code": None,
                }
            },
        )
    return await request_validation_exception_handler(request, exc)


# The live traffic SSE stream endpoint is provided by api_router (/api/traffic/stream).
# Re-export stream_live_traffic for backward compatibility if imported directly.
from app.api.routes import traffic_stream as stream_live_traffic


# Serve Bundled Frontend (SPA) if static directory exists
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


def resolve_static_asset(static_dir: str, full_path: str) -> str:
    """Resolve an SPA asset without following paths or symlinks outside its root."""
    root = Path(static_dir).resolve()
    target = (root / full_path).resolve()
    if not target.is_relative_to(root):
        raise HTTPException(status_code=403, detail="Access denied")
    return str(target)


if os.path.exists(STATIC_DIR):
    assets_dir = os.path.join(STATIC_DIR, "assets")
    if os.path.exists(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        if (
            full_path.startswith("api/")
            or full_path == "v1"
            or full_path.startswith("v1/")
            or full_path.startswith("docs")
            or full_path.startswith("openapi.json")
        ):
            raise HTTPException(status_code=404, detail="Not Found")
        
        target_file = resolve_static_asset(STATIC_DIR, full_path)
        if os.path.exists(target_file) and os.path.isfile(target_file):
            return FileResponse(target_file)
        return FileResponse(resolve_static_asset(STATIC_DIR, "index.html"))
else:
    @app.get("/")
    async def root():
        return {
            "message": "Model Router AI Control Room Backend is active.",
            "docs": "/docs",
            "health": "/api/health",
        }

