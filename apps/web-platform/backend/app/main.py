"""FastAPI entry point for the Personal Local Edition.

Legacy enterprise routes remain in the repository but are intentionally not loaded
by this runtime until their deferred ORM/model stack is restored.
"""
import os
import shutil
import time
from contextlib import asynccontextmanager

try:
    import psutil
except ImportError:  # pragma: no cover - optional when minimal runtime omits psutil
    psutil = None
from datetime import datetime, timezone
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse

from app.api.routes import (
    ai_consent,
    local_auth,
    workspace,
    workspace_files,
    telegram,
    templates,
    rules,
    permissions,
    audit,
    brain_soul,
    smart_receipt,
)
from app.core.config import settings
from app.core.logging import get_logger
from app.core.observability import init_observability
from app.core.rate_limiter import rate_limit_middleware
from app.services.telegram_webhook_setup import configure_telegram_webhook

logger = get_logger(__name__)


def parse_cors_origins(raw_origins: str) -> list[str]:
    """Parse an explicit allowlist of browser origins; never allow wildcard credentials."""
    origins = [value.strip() for value in raw_origins.split(",") if value.strip()]
    if not origins:
        raise ValueError("CORS_ORIGINS must contain at least one explicit origin.")

    normalized: list[str] = []
    for origin in origins:
        if origin == "*":
            raise ValueError("CORS_ORIGINS cannot contain '*' when authenticated APIs use credentials.")
        try:
            parsed = urlsplit(origin)
            # Accessing .port also validates malformed/out-of-range port values.
            _ = parsed.port
        except ValueError as exc:
            raise ValueError(f"Invalid CORS origin: {origin}") from exc
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(f"CORS entry must be an origin only (scheme + host + optional port): {origin}")
        canonical = f"{parsed.scheme}://{parsed.netloc}"
        if canonical not in normalized:
            normalized.append(canonical)
    return normalized


@asynccontextmanager
async def lifespan(_: "FastAPI"):
    """Modern lifespan context manager — replaces deprecated @app.on_event('startup')."""
    logger.info("Doka Personal Local Edition starting")
    init_observability()
    await configure_telegram_webhook()
    # Startup Telegram notification (production only — never spam during local dev/tests)
    if (
        settings.ENVIRONMENT == "production"
        and not os.getenv("PYTEST_CURRENT_TEST")
    ):
        try:
            from app.services.telegram import send_telegram_message
            import os as _os
            _topic = int(_os.getenv("TELEGRAM_TOPIC_ID", "0")) or None
            if _topic:
                await send_telegram_message(
                    "🟢 <b>Doka AI DMS Backend</b> is now online and ready!",
                    topic_id=_topic,
                )
        except Exception:
            logger.debug("Suppressed non-critical exception", exc_info=True)
    yield


def create_app() -> FastAPI:
    app = FastAPI(
        title="Doka AI DMS",
        description="Safe document workspace with AI and automation.",
        version="2.0.0-personal-local",
        docs_url="/api/docs" if settings.DEBUG else None,
        lifespan=lifespan,
    )
    cors_origins = parse_cors_origins(os.getenv(
        "CORS_ORIGINS",
        "http://localhost:3000,http://localhost:5173,http://localhost:8000",
    ))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    app.middleware("http")(rate_limit_middleware)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        start = time.time()
        request_id = request.headers.get("X-Request-ID", f"req_{time.time():.6f}")
        request.state.request_id = request_id
        try:
            response = await call_next(request)
        except Exception as exc:
            logger.error("Unhandled request error type={} request_id={}", type(exc).__name__, request_id)
            return JSONResponse(
                status_code=500,
                content={"error": "Internal Server Error", "request_id": request_id},
            )
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Response-Time"] = f"{time.time() - start:.3f}s"
        # Security headers
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = "default-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        if os.getenv("ENVIRONMENT", "development").lower() in {"production", "prod"}:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    # Trusted hosts: reject forged Host headers in production
    _trusted_hosts = [h.strip() for h in os.getenv("TRUSTED_HOSTS", "*").split(",") if h.strip()]
    if os.getenv("ENVIRONMENT", "development").lower() in {"production", "prod"} and _trusted_hosts == ["*"]:
        raise ValueError("TRUSTED_HOSTS must be an explicit allowlist in production.")
    if _trusted_hosts != ["*"]:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=_trusted_hosts)

    app.include_router(local_auth.router, prefix="/api/auth", tags=["Authentication"])
    app.include_router(ai_consent.router)
    app.include_router(workspace.router)
    app.include_router(workspace_files.router)
    app.include_router(telegram.router)
    app.include_router(templates.router, prefix="/api/templates", tags=["Templates"])
    app.include_router(rules.router, prefix="/api/rules", tags=["Rules Engine"])
    app.include_router(permissions.router, prefix="/api/permissions", tags=["Permissions"])
    app.include_router(audit.router, prefix="/api/audit", tags=["Audit Trail"])
    app.include_router(brain_soul.router, prefix="/api/brain-soul", tags=["Brain Soul"])
    app.include_router(smart_receipt.router, prefix="/api/documents", tags=["Smart Receipt Vision"])

    @app.get("/health", tags=["System"])
    async def health_check():
        """Enhanced health check with disk, memory, and service monitoring."""
        start_time = time.time()

        # Disk monitoring via psutil
        if psutil is not None:
            disk_usage = psutil.disk_usage("/")
            disk_info = {
                "disk_total_gb": round(disk_usage.total / (1024 ** 3), 2),
                "disk_used_gb": round(disk_usage.used / (1024 ** 3), 2),
                "disk_free_gb": round(disk_usage.free / (1024 ** 3), 2),
                "disk_percent": disk_usage.percent,
            }
            virtual_memory = psutil.virtual_memory()
            memory_info = {
                "memory_total_mb": round(virtual_memory.total / (1024 ** 2), 1),
                "memory_used_mb": round(virtual_memory.used / (1024 ** 2), 1),
                "memory_available_mb": round(virtual_memory.available / (1024 ** 2), 1),
                "memory_percent": virtual_memory.percent,
            }
        else:
            disk_usage = shutil.disk_usage("/")
            disk_info = {
                "disk_total_gb": round(disk_usage.total / (1024 ** 3), 2),
                "disk_used_gb": round(disk_usage.used / (1024 ** 3), 2),
                "disk_free_gb": round(disk_usage.free / (1024 ** 3), 2),
                "disk_percent": round((disk_usage.used / disk_usage.total) * 100, 1) if disk_usage.total else 0.0,
            }
            memory_info = {
                "memory_total_mb": 0.0,
                "memory_used_mb": 0.0,
                "memory_available_mb": 0.0,
                "memory_percent": 0.0,
            }

        # Service status checks (database, redis, celery, storage)
        services = {
            "database": "sqlite_local",   # Personal Local Edition uses SQLite
            "redis": "not_required",       # Redis not used in Personal Local Edition
            "celery": "not_required",      # Celery not used in Personal Local Edition
            "storage": "local_filesystem", # Local storage backend
        }

        response_time = time.time() - start_time

        return {
            "status": "healthy",
            "edition": "personal-local",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "response_time_ms": round(response_time * 1000, 2),
            "ai_enabled": bool(settings.AI_ENABLED),
            "ai_external_processing_consent": bool(settings.AI_EXTERNAL_PROCESSING_CONSENT),
            "source_read_only": bool(settings.ORIGINAL_READ_ONLY and not settings.ALLOW_SOURCE_WRITE),
            "disk": disk_info,
            "memory": memory_info,
            "services": services,
        }

    @app.get("/health/quick", tags=["System"])
    async def health_quick():
        """Lightweight liveness probe — no psutil or service checks."""
        return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}

    @app.get("/api/config", tags=["System"])
    async def public_config():
        return {
            "edition": "personal-local",
            "ai_enabled": bool(settings.AI_ENABLED),
            "source_read_only": bool(settings.ORIGINAL_READ_ONLY and not settings.ALLOW_SOURCE_WRITE),
            "workspace_root_configured": bool(settings.WORKING_ROOT),
        }

    @app.get("/api/ai/usage", tags=["System"])
    async def ai_usage():
        """Consolidated endpoint for AI key usage, status, and active provider chains."""
        from app.services.ai_usage_tracker import get_ai_usage_summary
        return get_ai_usage_summary("Doka-AI-DMS")

    return app


app = create_app()


# =============================================================================
# Global Error Handler → Telegram Alert
# =============================================================================
@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    import logging
    _logger = logging.getLogger("doka.error")
    path = str(request.url.path)[:200] if hasattr(request, "url") else "unknown"
    error_type = type(exc).__name__
    _logger.error("Unhandled error: %s %s — %s", path, error_type, str(exc)[:500])
    try:
        import asyncio
        async def _alert():
            try:
                from app.services.telegram import send_telegram_message
                import os
                topic_id = int(os.getenv("TELEGRAM_TOPIC_ID", "0")) or None
                alert = (
                    "🚨 <b>Doka AI DMS Error</b>\n\n"
                    f"📍 Path: <code>{path[:100]}</code>\n"
                    f"❌ Error: <code>{error_type}</code>\n"
                    f"📝 {str(exc)[:300]}"
                )
                await send_telegram_message(alert, topic_id=topic_id)
            except Exception:
                logger.debug("Suppressed non-critical exception", exc_info=True)
        asyncio.ensure_future(_alert())
    except Exception:
        logger.debug("Suppressed non-critical exception", exc_info=True)
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})
