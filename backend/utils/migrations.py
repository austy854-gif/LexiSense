"""Lightweight MongoDB migration runner.

Runs idempotent, versioned migrations at startup. Each migration records
itself in the ``schema_migrations`` collection so it runs at most once per
database, regardless of how many app instances start up concurrently
(the record uses a unique index on ``version``).

Usage:
    from utils.migrations import run_migrations
    await run_migrations(db)

Add new migrations by appending to the ``MIGRATIONS`` list. Each entry is
a dict with keys ``version`` (int), ``name`` (str) and ``run`` (async
function that accepts the Motor db handle). Migrations MUST be idempotent
-- they may be re-executed against a partially applied database during
recovery.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Awaitable, Callable, List, TypedDict

logger = logging.getLogger(__name__)


class Migration(TypedDict):
    version: int
    name: str
    run: Callable[[object], Awaitable[None]]


# ---------------------------------------------------------------------------
# Migration bodies
# ---------------------------------------------------------------------------


async def _m001_backfill_billing_trial_limits(db) -> None:
    """Ensure every billing record has trialContractsLimit and trialContractsUsed.

    Older accounts created before Gate 4 may be missing these fields, which
    breaks the atomic-reservation ``$expr`` filter.
    """
    await db.organization_billing.update_many(
        {"trialContractsLimit": {"$exists": False}},
        {"$set": {"trialContractsLimit": 25}},
    )
    await db.organization_billing.update_many(
        {"trialContractsUsed": {"$exists": False}},
        {"$set": {"trialContractsUsed": 0}},
    )


async def _m002_add_ai_analysis_status(db) -> None:
    """Backfill aiAnalysisStatus on existing contracts.

    Contracts uploaded before Gate 1 had no explicit success/failure marker.
    Anything with a non-null aiAnalysis is marked ``success``, otherwise ``unknown``.
    """
    await db.contracts.update_many(
        {"aiAnalysisStatus": {"$exists": False}, "aiAnalysis": {"$ne": None}},
        {"$set": {"aiAnalysisStatus": "success"}},
    )
    await db.contracts.update_many(
        {"aiAnalysisStatus": {"$exists": False}},
        {"$set": {"aiAnalysisStatus": "unknown"}},
    )


async def _m003_hash_invitation_tokens(db) -> None:
    """Replace plaintext invitation tokens with their SHA-256 hash.

    Also drops the legacy unique index on ``token``: once new invitations stop
    carrying the field, a non-sparse unique index on it would reject every
    invite after the first (duplicate ``null``).
    """
    from utils.invite_tokens import hash_legacy_invite_tokens

    try:
        await db.invitations.drop_index("uq_invitations_token")
    except Exception:  # index absent (fresh DB / already dropped)
        pass
    migrated = await hash_legacy_invite_tokens(db.invitations)
    logger.info("Hashed %d legacy invitation token(s)", migrated)


async def _m004_raise_trial_contract_cap(db) -> None:
    """Raise the trial contract cap from 3 to 25 on existing trial records.

    Only touches billing records on the trial tier whose limit is still the
    old default of 3. Paid/cancelled records and any custom limit are left
    alone, so re-running is a no-op.
    """
    result = await db.organization_billing.update_many(
        {"subscriptionTier": "trial", "trialContractsLimit": 3},
        {"$set": {"trialContractsLimit": 25}},
    )
    logger.info(
        "Raised trial contract cap on %d billing record(s)", result.modified_count
    )


async def _m005_backfill_risk_assessment(db) -> None:
    """Score and flag contracts uploaded before clause scanning existed.

    Uses only the stored text and stored analysis (no AI calls). An existing
    level can go up but never down. One unreadable contract is logged and
    skipped, so it cannot block startup.
    """
    from services.clause_risk import assess_risk

    missing = {"riskAssessment": None, "originalText": {"$nin": [None, ""]}}
    done = 0
    async for doc in db.contracts.find(
        missing, {"id": 1, "originalText": 1, "aiAnalysis": 1, "riskLevel": 1}
    ):
        try:
            assessment = await asyncio.to_thread(
                assess_risk,
                doc["originalText"],
                doc.get("aiAnalysis"),
                doc.get("riskLevel"),
            )
        except Exception:
            logger.exception("Could not score contract %s", doc.get("id"))
            continue
        await db.contracts.update_one(
            {"_id": doc["_id"], "riskAssessment": None},
            {"$set": {"riskAssessment": assessment, "riskLevel": assessment["level"]}},
        )
        done += 1
    logger.info("Scored %d existing contract(s)", done)


# ---------------------------------------------------------------------------
# Migration registry -- append-only, numbered.
# ---------------------------------------------------------------------------

MIGRATIONS: List[Migration] = [
    {
        "version": 1,
        "name": "backfill_billing_trial_limits",
        "run": _m001_backfill_billing_trial_limits,
    },
    {
        "version": 2,
        "name": "add_ai_analysis_status",
        "run": _m002_add_ai_analysis_status,
    },
    {
        "version": 3,
        "name": "hash_invitation_tokens",
        "run": _m003_hash_invitation_tokens,
    },
    {
        "version": 4,
        "name": "raise_trial_contract_cap",
        "run": _m004_raise_trial_contract_cap,
    },
    {
        "version": 5,
        "name": "backfill_risk_assessment",
        "run": _m005_backfill_risk_assessment,
    },
]


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


async def run_migrations(db) -> None:
    """Apply any pending migrations. Idempotent and safe to run concurrently."""
    # Ensure the ledger collection has a unique index on version so parallel
    # workers cannot double-apply a migration.
    await db.schema_migrations.create_index(
        "version", unique=True, name="uq_migrations_version"
    )

    applied_versions = set()
    async for doc in db.schema_migrations.find({}, {"version": 1, "_id": 0}):
        applied_versions.add(doc["version"])

    for migration in sorted(MIGRATIONS, key=lambda m: m["version"]):
        version = migration["version"]
        name = migration["name"]
        if version in applied_versions:
            continue

        logger.info("Applying migration %03d: %s", version, name)
        try:
            await migration["run"](db)
        except Exception as exc:
            logger.exception("Migration %03d (%s) failed: %s", version, name, exc)
            # Do not record the migration -- next startup will retry.
            raise

        try:
            await db.schema_migrations.insert_one(
                {
                    "version": version,
                    "name": name,
                    "appliedAt": datetime.now(timezone.utc).isoformat(),
                }
            )
        except Exception:
            # Duplicate key means another worker beat us to it -- fine.
            logger.info("Migration %03d already recorded by another worker", version)

        logger.info("Migration %03d applied", version)
