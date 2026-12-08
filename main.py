import time
import uuid
from contextlib import asynccontextmanager

import psycopg
import structlog
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field

from config import settings
from logging_config import configure_logging
from metrics import ALERTS_RECEIVED, REQUEST_COUNT, REQUEST_LATENCY

configure_logging()
log = structlog.get_logger("guestbook")


def connect(timeout: float | None = None):
    timeout_seconds = max(1, round(timeout or settings.db_connect_timeout_seconds))
    return psycopg.connect(
        settings.database_url,
        connect_timeout=timeout_seconds,
        options=f"-c statement_timeout={timeout_seconds * 1000}",
    )


def _safe_error(exc: Exception) -> str:
    return str(exc).replace(settings.database_url, "<database_url>")[:300]


def ensure_schema() -> None:
    with connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS messages ("
            "id SERIAL PRIMARY KEY, author TEXT, text TEXT)"
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        ensure_schema()
        log.info("schema_ready")
    except psycopg.Error as exc:
        log.warning(
            "schema_init_failed",
            error=type(exc).__name__,
            detail=_safe_error(exc),
        )
    yield
    log.info("shutdown")


app = FastAPI(lifespan=lifespan)


class Message(BaseModel):
    author: str
    text: str


class Alert(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str = "unknown"
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str | None = None
    endsAt: str | None = None
    generatorURL: str | None = None
    fingerprint: str | None = None


class AlertmanagerWebhook(BaseModel):
    model_config = ConfigDict(extra="allow")

    version: str | None = None
    status: str | None = None
    receiver: str | None = None
    groupKey: str | None = None
    commonLabels: dict[str, str] = Field(default_factory=dict)
    commonAnnotations: dict[str, str] = Field(default_factory=dict)
    alerts: list[Alert] = Field(default_factory=list)


def _path_template(request: Request) -> str:
    route = request.scope.get("route")
    return getattr(route, "path", None) or "unmatched"


def _record_request(request: Request, status_code: int, duration: float) -> None:
    path = _path_template(request)
    REQUEST_COUNT.labels(
        method=request.method, path=path, status=str(status_code)
    ).inc()
    REQUEST_LATENCY.labels(method=request.method, path=path).observe(duration)


@app.middleware("http")
async def observability_middleware(request: Request, call_next):
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id=request_id)

    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        duration = time.perf_counter() - started
        _record_request(request, 500, duration)
        log.exception(
            "http_request_failed",
            method=request.method,
            path=_path_template(request),
            status_code=500,
            duration_ms=round(duration * 1000, 2),
        )
        raise

    duration = time.perf_counter() - started
    response.headers["X-Request-ID"] = request_id
    _record_request(request, response.status_code, duration)
    log.info(
        "http_request",
        method=request.method,
        path=_path_template(request),
        status_code=response.status_code,
        duration_ms=round(duration * 1000, 2),
        client=request.client.host if request.client else None,
    )
    return response


@app.get("/")
def index():
    return {"message": settings.greeting}


@app.get("/health")
def health():
    return {"status": "ok", "service": settings.service_name}


@app.get("/ready")
def ready():
    try:
        with connect(settings.ready_db_timeout_seconds) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error as exc:
        log.warning(
            "readiness_check_failed",
            error=type(exc).__name__,
            detail=_safe_error(exc),
        )
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "database": "unavailable"},
        )
    return {"status": "ready", "database": "ok"}


@app.get("/metrics", include_in_schema=False)
def metrics():
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/messages")
def list_messages():
    with connect() as conn:
        rows = conn.execute(
            "SELECT author, text FROM messages ORDER BY id DESC"
        ).fetchall()
    return [{"author": author, "text": text} for author, text in rows]


@app.post("/messages")
def add_message(message: Message):
    with connect() as conn:
        conn.execute(
            "INSERT INTO messages (author, text) VALUES (%s, %s)",
            (message.author, message.text),
        )
    return {"ok": True}


@app.post("/alerts/webhook")
def alerts_webhook(payload: AlertmanagerWebhook):
    for alert in payload.alerts:
        ALERTS_RECEIVED.labels(status=alert.status).inc()

    log.info(
        "alert_received",
        alert_status=payload.status,
        receiver=payload.receiver,
        alert_count=len(payload.alerts),
        payload=payload.model_dump(),
    )
    return {
        "ok": True,
        "received": len(payload.alerts),
        "status": payload.status,
    }
