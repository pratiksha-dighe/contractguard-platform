"""App factory: wiring, middleware (correlation id, body limit, logging) and error format."""

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api import ApiError, router
from app.config import Settings, get_settings
from app.db import create_pool, run_migrations
from app.notify import EmailSender, SmtpEmailSender
from app.rag.answer import AnswerGenerator, ClaudeAnswerGenerator
from app.rag.embeddings import Embedder, FastEmbedEmbedder
from app.service import AlertSettings, ContractService, NotFoundError
from app.specs import SpecError

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
STATIC = Path(__file__).resolve().parent / "static"
log = structlog.get_logger()


def configure_logging(level: str) -> None:
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelNamesMapping()[level.upper()]),
    )


def error_body(code: str, message: str, details: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        err["details"] = details
    err["correlationId"] = structlog.contextvars.get_contextvars().get("correlation_id")
    return {"error": err}


class BodyLimitMiddleware:
    """Rejects bodies over max_bytes, whether or not Content-Length is sent (chunked uploads)."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        length = dict(scope["headers"]).get(b"content-length")
        if length is not None and length.isdigit() and int(length) > self.max_bytes:
            await self._reject(scope, receive, send)
            return
        seen = 0

        async def limited() -> Message:
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > self.max_bytes:
                    raise _TooLarge
            return message

        try:
            await self.app(scope, limited, send)
        except _TooLarge:
            await self._reject(scope, receive, send)

    async def _reject(self, scope: Scope, receive: Receive, send: Send) -> None:
        body = error_body("PAYLOAD_TOO_LARGE", f"Request body exceeds {self.max_bytes} bytes")
        await JSONResponse(body, status_code=413)(scope, receive, send)


class _TooLarge(Exception):
    pass


def create_app(
    settings: Settings | None = None,
    *,
    embedder: Embedder | None = None,
    answers: AnswerGenerator | None = None,
    email: EmailSender | None = None,
    migrate: bool = True,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    if email is None and settings.smtp_host:
        email = SmtpEmailSender(
            settings.smtp_host,
            settings.smtp_port,
            settings.smtp_from or settings.smtp_username or "contractguard@localhost",
            settings.smtp_username,
            settings.smtp_password,
            settings.smtp_starttls,
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if migrate:
            applied = await run_migrations(
                settings.database_url_unpooled or settings.database_url, MIGRATIONS
            )
            log.info("migrations checked", applied=applied)
        pool = create_pool(settings.database_url)
        await pool.open(wait=True, timeout=30)
        emb = embedder or FastEmbedEmbedder(settings.embedding_model, settings.embedding_threads or None)
        if isinstance(emb, FastEmbedEmbedder):
            await emb.warm_up()
        app.state.pool = pool
        app.state.service = ContractService(
            pool,
            emb,
            answers or ClaudeAnswerGenerator(settings.anthropic_model),
            email,
            AlertSettings(default_email=settings.alert_default_email),
        )
        await app.state.service.reindex_interrupted()
        log.info("contractguard-platform started", email_alerts=email is not None)
        try:
            yield
        finally:
            try:
                async with asyncio.timeout(20):
                    await app.state.service.wait_for_indexing()
            except TimeoutError:
                log.warning("shutdown before indexing finished; it will be redone at next startup")
            await pool.close()

    app = FastAPI(
        title="ContractGuard Platform",
        version="0.1.0",
        description="API contract registry: breaking-change detection, consumer alerts and RAG Q&A.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.include_router(router)

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def ui() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/health", include_in_schema=False)
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready", include_in_schema=False)
    async def ready(request: Request) -> JSONResponse:
        try:
            async with request.app.state.pool.connection() as conn:
                await conn.execute("SELECT 1")
        except Exception as exc:  # noqa: BLE001
            log.warning("readiness check failed", error=str(exc))
            return JSONResponse(error_body("NOT_READY", "Database unavailable"), status_code=503)
        return JSONResponse({"status": "ready"})

    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(error_body(exc.code, exc.message, exc.details), status_code=exc.status)

    @app.exception_handler(SpecError)
    async def spec_error(_: Request, exc: SpecError) -> JSONResponse:
        return JSONResponse(error_body("INVALID_SPEC", str(exc)), status_code=422)

    @app.exception_handler(NotFoundError)
    async def not_found(_: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(error_body("NOT_FOUND", str(exc)), status_code=404)

    @app.exception_handler(RequestValidationError)
    async def validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        return JSONResponse(error_body("VALIDATION_ERROR", "Invalid request", details), status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(exc.status_code, "HTTP_ERROR")
        return JSONResponse(error_body(code, str(exc.detail)), status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error")
        return JSONResponse(error_body("INTERNAL", "Internal server error"), status_code=500)

    @app.middleware("http")
    async def correlation(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        cid = request.headers.get("x-correlation-id") or str(uuid.uuid4())
        cid = cid[:100]
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(correlation_id=cid)
        start = time.perf_counter()
        response = await call_next(request)
        response.headers["x-correlation-id"] = cid
        response.headers["x-content-type-options"] = "nosniff"
        if request.url.path == "/":
            response.headers["content-security-policy"] = (
                "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
            )
            response.headers["referrer-policy"] = "no-referrer"
        if request.url.path not in ("/health", "/ready"):
            log.info(
                "request",
                method=request.method,
                path=request.url.path,
                status=response.status_code,
                ms=round((time.perf_counter() - start) * 1000, 1),
            )
        return response

    app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_body_bytes)
    return app


def app_factory() -> FastAPI:
    """`uvicorn app.main:app_factory --factory`"""
    return create_app()
