"""
FastAPI Application Entry Point.

Configures:
  - FastAPI app with metadata
  - CORS middleware (using origins from settings)
  - Lifespan events (DB engine startup/shutdown)
  - Health check endpoint
  - API router mounting point (v1)
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings
from app.core.database import engine

# Import all models so SQLAlchemy metadata is fully populated.
# This is essential for Alembic migration auto-generation.
import app.models  # noqa: F401


# ---------------------------------------------------------------------------
# Lifespan — manages async resources (DB engine pool)
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Startup: Log connection info (engine is already created at import time).
    Shutdown: Dispose the connection pool cleanly.
    """
    print(f"[STARTUP] Starting {settings.APP_NAME} ({settings.APP_ENV})")
    yield
    # Shutdown — close all pooled connections
    await engine.dispose()
    print("[SHUTDOWN] Database connections closed. Goodbye!")


# ---------------------------------------------------------------------------
# FastAPI App Instance
# ---------------------------------------------------------------------------
app = FastAPI(
    title=settings.APP_NAME,
    description=(
        "Multi-Tenant AI Agent Platform for Service Management. "
        "Each service gets a dedicated RAG-based AI agent powered by "
        "Syragent Managed AI and ReAct Action Gateway."
    ),
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs" if settings.is_development else None,
    redoc_url="/redoc" if settings.is_development else None,
)


# ---------------------------------------------------------------------------
# CORS Middleware (Allow all origins for embeddable public widget)
# ---------------------------------------------------------------------------
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Health Check & Static Files
# ---------------------------------------------------------------------------
from pathlib import Path
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

STATIC_DIR = Path(__file__).parent / "static"
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", tags=["System"])
async def root():
    """Root endpoint for status check and deployment verification."""
    return {
        "status": "online",
        "app": settings.APP_NAME,
        "environment": settings.APP_ENV,
        "message": "Syragent Platform Backend is running successfully.",
    }


@app.get("/health", tags=["System"])
async def health_check():
    """Simple health check endpoint for load balancers and monitoring."""
    return {
        "status": "healthy",
        "app": settings.APP_NAME,
        "environment": settings.APP_ENV,
    }


@app.get("/widget.js", include_in_schema=False)
async def get_widget_js():
    """Direct URL to serve the embeddable chat widget script."""
    widget_path = STATIC_DIR / "widget.js"
    return FileResponse(widget_path, media_type="application/javascript")


# ---------------------------------------------------------------------------
# Public integration docs for humans & AI agents (llms.txt standard)
# ---------------------------------------------------------------------------
from fastapi import HTTPException as _HTTPException
from fastapi import Request as _Request
from fastapi.responses import PlainTextResponse

from app.services import integration_docs as _docs

_MD_TYPE = "text/markdown; charset=utf-8"


def _public_base(request: _Request) -> str:
    base = str(request.base_url).rstrip("/")
    if request.headers.get("x-forwarded-proto") == "https" and base.startswith("http://"):
        base = "https://" + base[len("http://"):]
    return base


@app.get("/llms.txt", include_in_schema=False)
async def llms_txt(request: _Request):
    return PlainTextResponse(_docs.render_llms_txt(_public_base(request)), media_type=_MD_TYPE)


@app.get("/llms-full.txt", include_in_schema=False)
async def llms_full_txt(request: _Request, service_code: str | None = None, level: int = 2):
    lvl = 1 if level == 1 else 2
    return PlainTextResponse(
        _docs.render_llms_full(_public_base(request), service_code=service_code, level=lvl),
        media_type=_MD_TYPE,
    )


@app.get("/README.md", include_in_schema=False)
async def integration_readme(
    request: _Request,
    service_code: str | None = None,
    level: int = 2,
    download: bool = False,
):
    lvl = 1 if level == 1 else 2
    safe_code = _docs.safe_service_code(service_code)
    content = _docs.render_readme(_public_base(request), service_code=service_code, level=lvl)
    headers: dict[str, str] = {}
    if download:
        fname = (
            f"SYRAGENT_README_{safe_code}.md"
            if safe_code != _docs.PLACEHOLDER_CODE
            else "SYRAGENT_INTEGRATION_README.md"
        )
        headers["Content-Disposition"] = f'attachment; filename="{fname}"'
    return PlainTextResponse(content, media_type=_MD_TYPE, headers=headers)


@app.get("/docs/{slug}.md", include_in_schema=False)
async def integration_doc(slug: str, request: _Request, service_code: str | None = None):
    if slug not in _docs.DOC_SLUGS:
        raise _HTTPException(status_code=404, detail="Doc not found")
    return PlainTextResponse(
        _docs.render_doc(slug, api_base=_public_base(request), service_code=service_code),
        media_type=_MD_TYPE,
    )


@app.get("/api/v1/public/docs", include_in_schema=False)
async def public_docs_catalog(request: _Request):
    base = _public_base(request)
    return {
        "api_base": base,
        "docs": _docs.get_doc_catalog(),
        "llms_txt": f"{base}/llms.txt",
        "llms_full_txt": f"{base}/llms-full.txt",
        "readme_md": f"{base}/README.md",
    }


from fastapi import Request
from fastapi.responses import JSONResponse


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Ensure unhandled exceptions return a JSON body without leaking internal errors in production."""
    import traceback
    traceback.print_exc()
    detail = f"Database / Server Error: {str(exc)}" if settings.is_development else "Internal Server Error"
    return JSONResponse(
        status_code=500,
        content={"detail": detail},
    )


# ---------------------------------------------------------------------------
# API Routers
# ---------------------------------------------------------------------------
from app.api.v1 import api_v1_router

app.include_router(api_v1_router, prefix="/api/v1")

