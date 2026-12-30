"""Optional Sentry setup for the API process.

Kept out of ``server.py`` so the entrypoint stays a thin composition root.
"""

import logging
import os

from utils.env import get_env
from utils.sentry_scrub import (
    logger as _sentry_scrub_logger,
    sentry_init_options,
)


def init_sentry(logger):
    """Initialise Sentry when a real DSN is configured.

    Returns True when Sentry is active, False when it is skipped.
    """
    sentry_dsn = get_env("SENTRY_DSN")
    if not (sentry_dsn and not sentry_dsn.startswith("your-")):
        logger.info("Sentry not configured (SENTRY_DSN not set)")
        return False

    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration
    from sentry_sdk.integrations.starlette import StarletteIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration, ignore_logger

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
    return True
