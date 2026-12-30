import os
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

# Reject a wildcard or malformed CORS allow-list before the framework, the
# database client or the routes are imported. Credentialed CORS with '*'
# would trust every site. An empty list is allowed for same-origin serving.
# cors_origins is not under utils: utils/__init__.py imports the auth stack.
from cors_origins import load_cors_origins  # noqa: E402

cors_origins = load_cors_origins()

from utils.env import get_database_url, get_env  # noqa: E402

# Refuse to start in production/staging when durable object storage is
# incomplete: an accepted upload must always have a stored, retrievable file.
from services.storage_service import validate_storage_config  # noqa: E402

validate_storage_config()

from fastapi import FastAPI, APIRouter  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from starlette.middleware.cors import CORSMiddleware  # noqa: E402
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
import time  # noqa: E402

# Configure structured logging FIRST (before other imports that may log)
from utils.logging_config import (  # noqa: E402
    RequestLoggingMiddleware,
    get_logger,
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

# Initialize Sentry (optional; no DSN means skipped).
from utils.sentry_setup import init_sentry  # noqa: E402

init_sentry(logger)

# Application startup bootstrap and shutdown cleanup live in utils/app_lifespan.
from utils.app_lifespan import make_lifespan  # noqa: E402

# AGENTIC_GROUPS is resolved when the app starts (defined with the routers below).
lifespan = make_lifespan(db, client, lambda: AGENTIC_GROUPS)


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


# Dependency probes and build metadata live in utils/health_probes.
from utils.health_probes import (  # noqa: E402
    HEALTH_PROBE_TIMEOUT_SECONDS,
    _COMMIT_SHA_RE,
    _DB_PROBE_MARGIN_SECONDS,
    commit_sha,
    probe_config,
    probe_database,
    probe_redis,
    probe_storage,
)


# The database probe waits at least SERVER_SELECTION_TIMEOUT_MS; this value
# still bounds the storage probe and can raise the database budget further.
def _database_probe_timeout_seconds() -> float:
    """How long /health and /ready wait for ``ping``.

    Must outlast the client's server-selection timeout. A shorter
    ``asyncio.wait_for`` cancels selection and reports the database down
    before pymongo has a result.
    """
    selection_s = SERVER_SELECTION_TIMEOUT_MS / 1000.0
    return max(HEALTH_PROBE_TIMEOUT_SECONDS, selection_s) + _DB_PROBE_MARGIN_SECONDS


async def _probe_database() -> str:
    """Ping MongoDB using the shared client and probe timeout."""
    return await probe_database(db, _database_probe_timeout_seconds())


def _commit_sha() -> str:
    """Short git SHA, using the module-level pattern tests can patch."""
    return commit_sha(_COMMIT_SHA_RE)


# Keep the names that callers, tests and patches use on the server module.
_probe_storage = probe_storage
_probe_config = probe_config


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
    ready = db_ok and bootstrap_ok and redis_status != "unhealthy"
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "ready" if ready else "not_ready",
            "checks": {
                "database": db_ok,
                "database_status": db_status,
                "bootstrap": bootstrap_ok,
                "redis": redis_status,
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
    return await probe_redis(url, REDIS_PROBE_TIMEOUT_SECONDS)


# Include the router in the main app
app.include_router(api_router)

# cors_origins was parsed and checked at import (see cors_origins). An empty
# list is allowed in every environment for same-origin serving; browsers then
# block cross-origin calls.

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
from utils.request_context import RequestIDMiddleware  # noqa: E402

app.add_middleware(RequestIDMiddleware)

# Every error -- HTTPException, validation failure or unhandled exception --
# returns one machine-readable envelope: {"error": {...}, "requestId", "status"}.
from utils.errors import register_exception_handlers  # noqa: E402

register_exception_handlers(app)


# ---------------------------------------------------------------------------
# Serve the built frontend (single-container deploy). Registered last so all
# /api routes take precedence; unknown non-API paths fall back to index.html.
# ---------------------------------------------------------------------------
from utils.spa import mount_spa  # noqa: E402

FRONTEND_BUILD_DIR = mount_spa(app, ROOT_DIR, logger)
