import os
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

# Reject a wildcard or malformed CORS allow-list (and an empty list in
# production) before the framework, the database client or the routes are
# imported. Credentialed CORS with '*' would trust every site.
# cors_origins is not under utils: utils/__init__.py imports the auth stack.
from cors_origins import load_cors_origins  # noqa: E402

cors_origins = load_cors_origins()

from utils.env import get_database_url, get_env  # noqa: E402

# Refuse to start in production/staging when durable object storage is
# incomplete: an accepted upload must always have a stored, retrievable file.
from services.storage_service import validate_storage_config  # noqa: E402

validate_storage_config()

from fastapi import FastAPI, APIRouter, Request, Response  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from starlette.middleware.cors import CORSMiddleware  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402
import asyncio  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402

# Configure structured logging FIRST (before other imports that may log)
from utils.logging_config import (  # noqa: E402
    RequestLoggingMiddleware,
    get_logger,
    request_id_var,
    setup_logging,
)

setup_logging(
    level=get_env("LOG_LEVEL", "INFO"),
    json_format=get_env("LOG_JSON", "true").lower() == "true",
)
logger = get_logger("main")
from utils.logging_config import install_access_log_redaction  # noqa: E402

install_access_log_redaction()

# MongoDB connection.
#
# Pool and timeout options are set explicitly instead of relying on driver
# defaults because every worker holds its own pool:
#   * maxPoolSize=50 caps worst-case connections at (workers x 50); with the
#     default of 100 a handful of replicas can exhaust a standard Atlas tier.
#   * maxIdleTimeMS retires sockets before an idle-timeout proxy/LB closes them,
#     which avoids periodic "connection reset" spikes.
#   * connect=False keeps import side-effect free: `motor` connects lazily, so a
#     transient database outage at boot no longer crashes the process before it
#     can serve health checks.
#   * serverSelectionTimeoutMS bounds how long a request waits for a primary,
#     so a database outage fails fast instead of hanging every request.
#     /health and /ready wait at least this long (see _database_probe_timeout_seconds).
#     A shorter probe cancels selection and reports the database down before
#     the driver has a result.
mongo_url = get_database_url()
if not mongo_url:
    raise RuntimeError("DATABASE_URL (or MONGO_URL) must be set at runtime")

# Milliseconds. Kept in one place so the readiness probe cannot drift shorter
# than the timeout the shared client actually uses.
SERVER_SELECTION_TIMEOUT_MS = 5_000


def _resolve_db_name(url: str) -> str:
    name = get_env("DB_NAME")
    if name:
        return name
    try:
        from pymongo.uri_parser import parse_uri

        return parse_uri(url).get("database") or "lexisense"
    except Exception:
        return "lexisense"


DB_NAME = _resolve_db_name(mongo_url)
client = AsyncIOMotorClient(
    mongo_url,
    connect=False,
    maxPoolSize=int(os.environ.get("MONGO_MAX_POOL_SIZE", "50")),
    minPoolSize=0,
    maxIdleTimeMS=45_000,
    connectTimeoutMS=10_000,
    serverSelectionTimeoutMS=SERVER_SELECTION_TIMEOUT_MS,
    socketTimeoutMS=45_000,
    appname="lexisense-api",
)
db = client[DB_NAME]

# Initialize Sentry
sentry_dsn = get_env("SENTRY_DSN")
if sentry_dsn and not sentry_dsn.startswith("your-"):
    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration
    from sentry_sdk.integrations.starlette import StarletteIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration, ignore_logger
    from utils.sentry_scrub import logger as _sentry_scrub_logger, sentry_init_options

    # Scrubber diagnostics must never become Sentry events themselves.
    ignore_logger(_sentry_scrub_logger.name)

    sentry_logging = LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)

    sentry_sdk.init(
        dsn=sentry_dsn,
        integrations=[
            FastApiIntegration(transaction_style="endpoint"),
            StarletteIntegration(transaction_style="endpoint"),
            sentry_logging,
        ],
        traces_sample_rate=0.1,
        profiles_sample_rate=0.1,
        environment=get_env("ENVIRONMENT", "development"),
        release=os.environ.get("RELEASE_VERSION", "2.0.0"),
        # No frame locals, no default PII, and every event/breadcrumb scrubbed
        # of tokens, email addresses and query strings (utils/sentry_scrub.py).
        **sentry_init_options(),
    )
    logger.info(
        "Sentry initialized",
        extra={"environment": get_env("ENVIRONMENT", "development")},
    )
else:
    logger.info("Sentry not configured (SENTRY_DSN not set)")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifecycle.

    Replaces the deprecated ``@app.on_event`` handlers so startup/shutdown work
    participates in the lifespan protocol (and is exercised by the test client
    instead of being skipped).
    """
    logger.info("LexiSense API starting up...")
    # One clear line about where rate limits are counted (Redis is optional).
    from utils.rbac import log_rate_limit_backend

    log_rate_limit_backend()

    # Database/storage bootstrap runs in the background so the server starts
    # accepting requests (and passing liveness checks) immediately. It retries
    # with exponential backoff while the database is unreachable; readiness
    # (/api/v1/ready) reports 503 until it has completed.
    app.state.bootstrap_ok = False
    app.state.alerts_ready = False
    app.state.alert_index_task = None

    async def _bootstrap():
        """Retry database and storage bootstrap before marking the application ready."""
        delay = 2.0
        attempt = 0
        while True:
            attempt += 1
            try:
                await db.command("ping")
                # Canonical index specification (see utils/database.py).
                from utils.database import apply_indexes

                result = await apply_indexes(db)
                logger.info(
                    "Database indexes ensured",
                    extra={
                        "indexes_created": result["created"],
                        "indexes_failed": result["failed"],
                    },
                )

                if result["failed"] and get_env(
                    "ENVIRONMENT", "development"
                ).lower() in ("production", "prod", "staging"):
                    raise RuntimeError("Required database indexes could not be created")

                from services.storage_service import ensure_bucket_exists

                if await ensure_bucket_exists():
                    logger.info("S3 bucket verified")
                else:
                    logger.warning("S3 bucket not available (check AWS credentials)")

                # Celery is not initialized -- agentic subsystem is stripped for launch.

                from utils.migrations import run_migrations

                await run_migrations(db)

                # Opt-in (EXPIRE_LEGACY_INVITES_ON_STARTUP, OFF by default).
                from utils.invite_expiry import maybe_expire_on_startup

                try:
                    await maybe_expire_on_startup(db)
                except (
                    Exception
                ) as exc:  # optional maintenance must not block readiness
                    logger.error(
                        "Legacy invitation expiry failed (error_type=%s)",
                        type(exc).__name__,
                    )

                if AGENTIC_GROUPS:
                    from routes.agentic import _create_indexes as create_agentic_indexes

                    await create_agentic_indexes()

                # Alert delivery is only safe once the unique idempotency index
                # is built (it turns a duplicate upsert into DuplicateKeyError).
                # A listed index may still be building, so alerts are enabled
                # only after create_index returns successfully, retried in the
                # background on transient failure.
                from services.alert_service import ensure_alert_idempotency_index

                def _enable_alerts():
                    """Enable alert delivery after the unique idempotency index is verified."""
                    app.state.alerts_ready = True

                app.state.alert_index_task = asyncio.create_task(
                    ensure_alert_idempotency_index(db, _enable_alerts)
                )
                app.state.bootstrap_ok = True
                logger.info("Startup bootstrap complete", extra={"attempt": attempt})
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Startup bootstrap failed; retrying",
                    extra={"attempt": attempt, "retry_in_seconds": delay},
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)

    bootstrap_task = asyncio.create_task(_bootstrap())
    # Scheduled alert delivery runs as a separate cron job, not in-process,
    # so no scheduler starts on boot (or once per replica).

    yield

    logger.info("LexiSense API shutting down...")
    if not bootstrap_task.done():
        bootstrap_task.cancel()
    alert_index_task = getattr(app.state, "alert_index_task", None)
    if alert_index_task is not None and not alert_index_task.done():
        alert_index_task.cancel()
    client.close()


# Create the main app. Interactive docs stay off in production.
_environment = get_env("ENVIRONMENT", "development").lower()
_public_docs = _environment not in ("production", "prod")
app = FastAPI(
    title="LexiSense API",
    description="Enterprise AI-powered Contract Lifecycle Management",
    version="2.0.0",
    docs_url="/api/docs" if _public_docs else None,
    redoc_url="/api/redoc" if _public_docs else None,
    openapi_url="/api/openapi.json" if _public_docs else None,
    lifespan=lifespan,
)

# Expose the handles so the lifespan protocol / tests can re-point them.
app.state.mongo_client = client
app.state.db_name = DB_NAME

# Add request logging middleware
app.add_middleware(RequestLoggingMiddleware)
# Trust X-Forwarded-Proto from the proxy hop only (uvicorn no longer does, see Dockerfile).
from utils.proxy import ForwardedProtoMiddleware  # noqa: E402

app.add_middleware(ForwardedProtoMiddleware)
# Upload size cap (413 before the body is buffered). Added before CORS so the
# 413 still carries CORS headers for the browser.
from utils.upload_limits import UploadSizeLimitMiddleware  # noqa: E402

app.add_middleware(UploadSizeLimitMiddleware)

# Create a router with the /api/v1 prefix
api_router = APIRouter(prefix="/api/v1")

# Import and initialize routes
from routes.auth import router as auth_router, init_db as init_auth_db
from routes.contracts import router as contracts_router, init_db as init_contracts_db
from routes.team import router as team_router, init_db as init_team_db
from routes.dashboard import router as dashboard_router, init_db as init_dashboard_db
from routes.alerts import router as alerts_router, init_db as init_alerts_db
from routes.templates import router as templates_router, init_db as init_templates_db
from routes.export import router as export_router, init_db as init_export_db
from routes.analytics import router as analytics_router, init_db as init_analytics_db
from routes.audit import router as audit_router, init_db as init_audit_db
from routes.notifications import (
    router as notifications_router,
    init_db as init_notifications_db,
)
from routes.workflow import router as workflow_router, init_db as init_workflow_db
from routes.tags import router as tags_router, init_db as init_tags_db

# NOTE: Agentic subsystem is stripped from launch (see PRODUCT_SCOPE.md).
# Backend code kept for future re-enable, but router is NOT mounted and DB is NOT initialized here.
# Also requires Redis + Celery worker + beat which are not provisioned for launch.
from routes.agentic import (
    build_router as build_agentic_router,
    enabled_groups as agentic_enabled_groups,
    init_db as init_agentic_db,
)
from routes.billing import router as billing_router, init_db as init_billing_db
from services.audit_service import init_db as init_audit_service_db
from utils.feature_flags import approval_emails_enabled

# Initialize database for all route modules
init_auth_db(db)
init_contracts_db(db)
init_team_db(db)
init_dashboard_db(db)
init_alerts_db(db)
init_templates_db(db)
init_export_db(db)
init_analytics_db(db)
init_audit_db(db)
init_notifications_db(db)
init_workflow_db(db)
init_tags_db(db)
init_billing_db(db)
init_audit_service_db(db)

# Include all routers
api_router.include_router(auth_router)
api_router.include_router(contracts_router)
api_router.include_router(team_router)
api_router.include_router(dashboard_router)
api_router.include_router(alerts_router)
api_router.include_router(templates_router)
api_router.include_router(export_router)
api_router.include_router(analytics_router)
api_router.include_router(audit_router)
api_router.include_router(notifications_router)
api_router.include_router(workflow_router)
api_router.include_router(tags_router)
# Agentic routes are feature-flagged (all flags default to off):
#   AGENTIC_PHASE1_ENABLED  -> risk + obligations
#   AGENTIC_AGENTS_ENABLED / AGENTIC_INTAKE_ENABLED / AGENTIC_REDLINE_ENABLED
AGENTIC_GROUPS = agentic_enabled_groups()
# Only wire the agentic routes to the database when at least one group is enabled.
if AGENTIC_GROUPS:
    init_agentic_db(db)
    api_router.include_router(build_agentic_router(AGENTIC_GROUPS))
    logger.info("Agentic routes enabled", extra={"groups": sorted(AGENTIC_GROUPS)})
api_router.include_router(billing_router)

# Approval email links + Resend delivery webhook (APPROVAL_EMAILS_ENABLED, default off).
if approval_emails_enabled():
    from routes.approvals import (
        router as approvals_router,
        init_db as init_approvals_db,
    )

    init_approvals_db(db)
    api_router.include_router(approvals_router)
    logger.info("Approval email routes enabled")


@api_router.get("/")
async def root():
    return {"message": "LexiSense API", "version": "2.0.0", "docs": "/api/docs"}


# Timeout budget for a single dependency probe inside the health check.
# The database probe waits at least SERVER_SELECTION_TIMEOUT_MS; this value
# still bounds the storage probe and can raise the database budget further.
HEALTH_PROBE_TIMEOUT_SECONDS = float(
    os.environ.get("HEALTH_PROBE_TIMEOUT_SECONDS", "3")
)
# Extra wait so asyncio does not cancel a ping a few milliseconds before
# pymongo reports server selection itself.
_DB_PROBE_MARGIN_SECONDS = 0.25


def _database_probe_timeout_seconds() -> float:
    """How long /health and /ready wait for ``ping``.

    Must outlast the client's server-selection timeout. A shorter
    ``asyncio.wait_for`` cancels selection and reports the database down
    before pymongo has a result.
    """
    selection_s = SERVER_SELECTION_TIMEOUT_MS / 1000.0
    return max(HEALTH_PROBE_TIMEOUT_SECONDS, selection_s) + _DB_PROBE_MARGIN_SECONDS


async def _probe_database() -> str:
    """Ping MongoDB. Return ``ok``, ``timeout``, or ``error``.

    ``timeout`` means the driver (or this backstop) gave up waiting for a
    server. ``error`` is any other failure. The exception text stays out of
    the return value and the logs: this result is shown unauthenticated, and
    driver errors include hostnames and can include the connection target.
    """
    try:
        await asyncio.wait_for(
            db.command("ping"),
            timeout=_database_probe_timeout_seconds(),
        )
        return "ok"
    except TimeoutError:
        logger.warning("Health check database probe timed out")
        return "timeout"
    except Exception as exc:
        kind = type(exc).__name__
        # Server selection and socket deadlines surface under these names.
        # They are not an application-level rejection from MongoDB.
        if kind in {"ServerSelectionTimeoutError", "NetworkTimeout", "AutoReconnect"}:
            logger.warning("Health check database probe timed out (%s)", kind)
            return "timeout"
        logger.warning("Health check database probe failed: %s", kind)
        return "error"


async def _probe_storage() -> dict:
    """Probe S3 on a worker thread inside a bounded timeout.

    ``boto3`` is synchronous: calling it directly from the event loop blocked
    all concurrent requests for the duration of the network round trip, and an
    unresponsive S3 endpoint could hang the health check indefinitely.
    """
    try:
        from services.storage_service import get_bucket_name, get_s3_client

        bucket = get_bucket_name()
        if not bucket:
            return {"status": "degraded", "details": "S3 bucket not configured"}
        s3_client = get_s3_client()
        if not s3_client:
            return {"status": "degraded", "details": "Using mock storage"}

        await asyncio.wait_for(
            asyncio.to_thread(s3_client.head_bucket, Bucket=bucket),
            timeout=HEALTH_PROBE_TIMEOUT_SECONDS,
        )
        return {"status": "healthy", "details": "S3 accessible"}
    except asyncio.TimeoutError:
        return {"status": "unhealthy", "details": "Storage probe timed out"}
    except Exception as exc:
        logger.warning("Health check storage probe failed: %s", exc)
        return {"status": "unhealthy", "details": "Storage probe failed"}


def _probe_config(env_var: str) -> dict:
    """Report whether an optional integration is configured."""
    value = get_env(env_var)
    if value and not value.startswith("your-"):
        return {"status": "healthy", "details": "Configured"}
    return {"status": "degraded", "details": "Not configured"}


_COMMIT_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}")


def _commit_sha() -> str:
    """Short git SHA of the running build, from Railway's RAILWAY_GIT_COMMIT_SHA.

    Read at request time (like the config probes above), so it always reflects
    the process environment. Unset, empty or whitespace-only -> "unknown".
    Anything that is not 7-40 hex characters (malformed) also -> "unknown",
    and this never raises, so it cannot fail /health.
    """
    try:
        sha = get_env("RAILWAY_GIT_COMMIT_SHA")
        if sha and _COMMIT_SHA_RE.fullmatch(sha):
            return sha[:7].lower()
    except Exception:  # pragma: no cover - defensive; /health must not fail
        pass
    return "unknown"


# Health check endpoint with detailed checks. MUST be registered on
# `api_router` BEFORE `app.include_router(api_router)` -- otherwise the
# route is silently dropped (this is exactly the Gate 2 release-stopper
# from the pre-launch checklist).
@api_router.get("/health")
async def health_check():
    """Health check endpoint with detailed service status.

    Dependency failures are reported as a *status*, never as raw exception
    text. The database probe logs the exception type only: this endpoint is
    unauthenticated, and driver errors include hostnames and can include the
    connection target.
    """
    checks = {}
    overall_healthy = True

    # Database check. Same probe as /ready so the two endpoints cannot disagree
    # about a timeout versus a failed ping.
    db_status = await _probe_database()
    if db_status == "ok":
        checks["database"] = {"status": "healthy", "details": "Connected"}
    elif db_status == "timeout":
        checks["database"] = {
            "status": "unhealthy",
            "details": "Database probe timed out",
        }
        overall_healthy = False
    else:
        checks["database"] = {"status": "unhealthy", "details": "Database unreachable"}
        overall_healthy = False

    # S3 check (offloaded -- see _probe_storage)
    checks["storage"] = await _probe_storage()

    # AI + email configuration checks (no outbound calls, no secret values)
    checks["ai"] = _probe_config("OPENAI_API_KEY")
    checks["email"] = _probe_config("RESEND_API_KEY")

    return {
        "status": "healthy" if overall_healthy else "degraded",
        "version": "2.0.0",
        "checks": checks,
        "timestamp": time.time(),
        "commit": _commit_sha(),
    }


@api_router.get("/ready")
async def readiness_check():
    """Readiness probe: 503 until the DB answers a ping and bootstrap is done.

    ``database`` stays a boolean so existing callers keep working.
    ``database_status`` says whether that boolean is a successful ping
    (``ok``), a driver or probe timeout (``timeout``), or another failure
    (``error``). A timeout is not reported as a bare false with no reason:
    that was read as "the database is down" when the probe had not heard
    back yet.

    ``/api/v1/health`` stays a liveness probe (always 200 while the process is
    serving) so the platform does not restart the container during a DB outage.
    """
    db_status = await _probe_database()
    db_ok = db_status == "ok"
    bootstrap_ok = bool(getattr(app.state, "bootstrap_ok", False))
    redis_status = await _probe_redis()
    from services.malware_scan import scanner_ready, required as scanning_required

    secure_environment = get_env("ENVIRONMENT", "development").lower() in (
        "production",
        "prod",
        "staging",
    )
    scanner_ok = await scanner_ready()
    storage_ok = (
        not secure_environment or (await _probe_storage())["status"] == "healthy"
    )
    ready = (
        db_ok
        and bootstrap_ok
        and redis_status != "unhealthy"
        and scanner_ok
        and storage_ok
    )
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "ready" if ready else "not_ready",
            "checks": {
                "database": db_ok,
                "database_status": db_status,
                "bootstrap": bootstrap_ok,
                "redis": redis_status,
                "malware_scanner": scanner_ok if scanning_required() else "skipped",
                "storage": storage_ok if secure_environment else "skipped",
            },
        },
    )


REDIS_PROBE_TIMEOUT_SECONDS = 1.0


def _redis_url():
    """The broker URL Celery actually uses (see services/celery_app.py)."""
    return get_env("CELERY_BROKER_URL") or get_env("REDIS_URL")


async def _probe_redis() -> str:
    """ "skipped" when no Redis is configured, else "healthy"/"unhealthy".

    Uses the asyncio client with ~1s timeouts so the event loop never blocks.
    The URL is never logged (it carries credentials).
    """
    url = _redis_url()
    if not url:
        return "skipped"
    if not url.startswith(("redis://", "rediss://")):
        return "skipped"  # non-Redis broker: nothing to ping here
    client = None
    try:
        import redis.asyncio as aioredis

        client = aioredis.from_url(
            url,
            socket_timeout=REDIS_PROBE_TIMEOUT_SECONDS,
            socket_connect_timeout=REDIS_PROBE_TIMEOUT_SECONDS,
        )
        await asyncio.wait_for(client.ping(), timeout=REDIS_PROBE_TIMEOUT_SECONDS + 0.5)
        return "healthy"
    except Exception as exc:
        logger.warning("Readiness Redis ping failed: %s", type(exc).__name__)
        return "unhealthy"
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass


# Include the router in the main app
app.include_router(api_router)

# cors_origins was parsed and checked at import (see cors_origins). An empty
# list is allowed only outside production; browsers then block cross-origin calls.

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID", "X-Total-Count", "X-Page-Limit", "X-Page-Offset"],
)

# ---------------------------------------------------------------------------
# Correlation id propagation + uniform error envelope
# ---------------------------------------------------------------------------
_ALLOWED_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Honour an inbound ``X-Request-ID`` (or mint one) and echo it back.

    Without this the correlation id existed only inside log lines, so a client
    reporting a failure had nothing to quote and support could not tie a
    response back to its trace.
    """

    async def dispatch(self, request: Request, call_next):
        incoming = request.headers.get("X-Request-ID", "")
        request_id = (
            incoming if _ALLOWED_REQUEST_ID.match(incoming) else str(uuid.uuid4())
        )
        request_id_var.set(request_id)
        try:
            response = await call_next(request)
        finally:
            # Reset so an id can never leak into a later request's context.
            request_id_var.set("")
        response.headers["X-Request-ID"] = request_id
        if request.url.path.startswith("/api/v1/"):
            response.headers["Cache-Control"] = "no-store"
        return response


app.add_middleware(RequestIDMiddleware)

# Every error -- HTTPException, validation failure or unhandled exception --
# returns one machine-readable envelope: {"error": {...}, "requestId", "status"}.
from utils.errors import register_exception_handlers  # noqa: E402

register_exception_handlers(app)


# ---------------------------------------------------------------------------
# Serve the built frontend (single-container deploy). Registered last so all
# /api routes take precedence; unknown non-API paths fall back to index.html.
# ---------------------------------------------------------------------------
from fastapi.responses import FileResponse  # noqa: E402

FRONTEND_BUILD_DIR = Path(get_env("FRONTEND_BUILD_DIR", str(ROOT_DIR / "static")))

if (FRONTEND_BUILD_DIR / "index.html").is_file():
    _frontend_root = FRONTEND_BUILD_DIR.resolve()

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        candidate = (_frontend_root / full_path).resolve()
        if full_path and candidate.is_file() and _frontend_root in candidate.parents:
            return FileResponse(candidate)
        # Missing assets (anything with a file extension, or under /static/)
        # get a real 404 instead of index.html; only route-like paths fall
        # back to the SPA shell.
        last = full_path.rsplit("/", 1)[-1]
        if full_path.startswith("static/") or "." in last:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        return FileResponse(_frontend_root / "index.html")

else:
    logger.info(
        "Frontend build not found; serving API only",
        extra={"dir": str(FRONTEND_BUILD_DIR)},
    )
