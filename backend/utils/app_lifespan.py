"""Application startup bootstrap and shutdown cleanup.

``server.py`` builds the FastAPI app and passes the database handles here. The
background bootstrap retries until MongoDB and object storage are ready, then
marks the app ready for ``/api/v1/ready``.
"""

import asyncio
from contextlib import asynccontextmanager

from utils.logging_config import get_logger

logger = get_logger("main")


def make_lifespan(db, client, agentic_groups):
    """Return the FastAPI lifespan for ``app``.

    ``agentic_groups`` is a callable so the feature flags can be resolved when
    the server starts, after ``server.py`` has imported every route module.
    """

    @asynccontextmanager
    async def lifespan(app):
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

                    if agentic_groups():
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

    return lifespan
