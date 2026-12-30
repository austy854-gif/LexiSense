"""Dependency probes and build metadata for ``/health`` and ``/ready``."""

import asyncio
import os
import re

from utils.env import get_env
from utils.logging_config import get_logger

logger = get_logger("main")

# Timeout budget for a single dependency probe inside the health check.
HEALTH_PROBE_TIMEOUT_SECONDS = float(
    os.environ.get("HEALTH_PROBE_TIMEOUT_SECONDS", "3")
)
# Extra wait so asyncio does not cancel a ping a few milliseconds before
# pymongo reports server selection itself.
_DB_PROBE_MARGIN_SECONDS = 0.25

_COMMIT_SHA_RE = re.compile(r"[0-9a-fA-F]{7,40}")


async def probe_database(db, timeout_s: float) -> str:
    """Ping MongoDB. Return ``ok``, ``timeout``, or ``error``.

    ``timeout`` means the driver (or this backstop) gave up waiting for a
    server. ``error`` is any other failure. The exception text stays out of
    the return value and the logs: this result is shown unauthenticated, and
    driver errors include hostnames and can include the connection target.
    """
    try:
        await asyncio.wait_for(db.command("ping"), timeout=timeout_s)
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


async def probe_storage() -> dict:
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


def probe_config(env_var: str) -> dict:
    """Report whether an optional integration is configured."""
    value = get_env(env_var)
    if value and not value.startswith("your-"):
        return {"status": "healthy", "details": "Configured"}
    return {"status": "degraded", "details": "Not configured"}


def commit_sha(pattern=_COMMIT_SHA_RE) -> str:
    """Short git SHA of the running build.

    Reads RAILWAY_GIT_COMMIT_SHA first, then Render's RENDER_GIT_COMMIT.
    Read at request time (like the config probes above), so it always reflects
    the process environment. Unset, empty or whitespace-only -> "unknown".
    Anything that is not 7-40 hex characters (malformed) is skipped, and this
    never raises, so it cannot fail /health.
    """
    try:
        for env_var in ("RAILWAY_GIT_COMMIT_SHA", "RENDER_GIT_COMMIT"):
            sha = get_env(env_var)
            if sha and pattern.fullmatch(sha):
                return sha[:7].lower()
    except Exception:  # pragma: no cover - defensive; /health must not fail
        pass
    return "unknown"


async def probe_redis(url: str, timeout_s: float) -> str:
    """Ping Redis with an asyncio client. Return ``healthy`` or ``unhealthy``.

    The URL is never logged (it carries credentials).
    """
    client = None
    try:
        import redis.asyncio as aioredis

        client = aioredis.from_url(
            url,
            socket_timeout=timeout_s,
            socket_connect_timeout=timeout_s,
        )
        await asyncio.wait_for(client.ping(), timeout=timeout_s + 0.5)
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
