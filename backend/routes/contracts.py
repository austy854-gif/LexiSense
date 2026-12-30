from fastapi import (
    APIRouter,
    HTTPException,
    status,
    Depends,
    UploadFile,
    File,
    Form,
    Response,
)
from typing import List, Optional
from datetime import datetime, timezone
import asyncio
import logging
import re
import uuid

from models.contract import (
    MAX_TITLE_CHARS,
    MAX_TYPE_CHARS,
    Contract,
    ContractCreate,
    ContractResponse,
    ContractUpdate,
    ChatMessage,
    ChatResponse,
)
from models.contract_version import ContractVersion, ContractVersionResponse
from utils.auth import get_current_user
from utils.pagination import normalize_date_bound, resolve_pagination
from utils.rbac import (
    RateLimiterUnavailable,
    make_org_limiter,
)
from utils.policy import (
    require_capability,
    require_contract_write,
    require_org_capability,
)
from utils.env import get_env
from services.ai_service import analyze_contract, get_chat_response
from services.clause_risk import assess_risk
from services.storage_service import (
    StorageUnavailableError,
    upload_file_to_s3,
    delete_file_from_s3,
    generate_presigned_url,
    purge_uploaded_object,
)
from services.pdf_service import FileRejected, extract_text_from_file
from services.audit_service import log_action
from utils.contract_fields import RISK_RANK, fields_from_analysis
from utils.uploads import UploadRejected, attachment_filename, validate_upload
from utils.upload_limits import (
    BULK_MAX_FILES,
    ensure_text_fits,
    ensure_within_upload_limit,
    max_upload_bytes,
    too_large,
    too_large_message,
)
from services.workflow_service import (
    PRIVILEGED_TRANSITION_ROLES,
    TRANSITION_ROLES,
    VALID_STATUSES,
    record_transition_audit,
    status_update_fields,
    validate_transition,
)
from routes.billing import (
    assert_org_writable,
    ensure_ai_access,
    reserve_trial_upload_atomic,
    release_trial_upload,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/contracts", tags=["Contracts"])


def _env_int(name: str, default: int) -> int:
    try:
        value = int(get_env(name) or default)
    except (TypeError, ValueError):
        logger.error("%s is not an integer; using default %s", name, default)
        return default
    return value if value > 0 else default


#: Contract chat spends AI credits on every call: rate-limited per user and per
#: org (per minute). Redis-backed when configured; falls back to the in-process
#: window if Redis is down (fail open, like the other single-request limiters).
CHAT_USER_LIMITER = make_org_limiter(
    _env_int("CHAT_RATE_LIMIT_PER_USER_PER_MINUTE", 10), 60.0, prefix="rl"
)
CHAT_ORG_LIMITER = make_org_limiter(
    _env_int("CHAT_RATE_LIMIT_PER_ORG_PER_MINUTE", 60), 60.0, prefix="rl"
)


async def _chat_rate_limited_user(
    current_user: dict = Depends(get_current_user),
) -> dict:
    """Auth first (anonymous callers can't burn a budget), then both limits."""
    org = current_user.get("organizationId") or "unknown"
    user = current_user.get("sub") or current_user.get("id") or "unknown"
    for limiter, key, scope in (
        (CHAT_USER_LIMITER, f"contracts:chat:user:{org}:{user}", "your account"),
        (CHAT_ORG_LIMITER, f"contracts:chat:org:{org}", "your organization"),
    ):
        try:
            allowed, retry_after = await limiter.acheck(key)
        except RateLimiterUnavailable:
            allowed, retry_after = True, 0.0
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many contract questions for {scope}. Please wait a moment and try again.",
                headers={"Retry-After": str(int(retry_after) + 1)},
            )
    return current_user


db = None
DOWNLOAD_URL_TTL_SECONDS = 300


def _analysis_columns(ai_analysis):
    """Persisted date/value/risk columns. Invalid model output becomes None."""
    if isinstance(ai_analysis, dict) and ai_analysis.get("error"):
        return {
            "riskLevel": None,
            "effectiveDate": None,
            "expiryDate": None,
            "value": None,
        }
    return fields_from_analysis(ai_analysis)


async def _assess_risk(text, ai_analysis, known_level=None):
    """``(riskLevel, riskAssessment)`` for a contract. Never fails an upload.

    Runs in a worker thread: a very long document takes seconds to scan and
    must not block other requests.
    """
    try:
        assessment = await asyncio.to_thread(
            assess_risk, text, ai_analysis, known_level
        )
        return assessment["level"], assessment
    except Exception:
        logger.exception("Clause risk scan failed")
        return known_level or _analysis_columns(ai_analysis)["riskLevel"], None
    finally:
        # The model's raw list is unchecked. Only flags whose quote was found in
        # the document (riskAssessment.flags) are stored or returned.
        if isinstance(ai_analysis, dict):
            ai_analysis.pop("highLiabilityClauses", None)


async def _read_contract_file(filename: str, file_content: bytes):
    """Validate bytes, then extract text. Raises HTTPException with user-facing copy."""
    try:
        content_type, extension = validate_upload(filename or "", file_content)
    except UploadRejected as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    from services.malware_scan import MalwareDetected, ScannerUnavailable, scan_upload

    try:
        await scan_upload(file_content)
    except MalwareDetected:
        raise HTTPException(
            status_code=400, detail="This file failed the malware scan."
        )
    except ScannerUnavailable:
        raise HTTPException(
            status_code=503, detail="File scanning is temporarily unavailable."
        )
    try:
        extracted = await extract_text_from_file(file_content, content_type)
    except FileRejected as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if not extracted or not extracted.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Could not extract text from file. The file may be empty or corrupted.",
        )
    # Before any quota or storage: the text must fit in one Mongo document.
    ensure_text_fits(extracted)
    return content_type, extension, extracted


# User-facing analysis outcomes. These strings are stored on the contract and
# shown verbatim in the UI, so they must never carry exception text; the
# technical detail goes to the server log only.
ANALYSIS_UNAVAILABLE_MESSAGE = (
    "The analysis didn't run this time. Re-upload the contract to try again."
)
ANALYSIS_FAILED_MESSAGE = (
    "The analysis didn't finish. Re-upload the contract to try again."
)
BULK_FILE_FAILED_MESSAGE = "We couldn't add this file. Please try again."
STORAGE_UNAVAILABLE_MESSAGE = (
    "File storage is unavailable right now. Nothing was saved. Please try again later."
)
UPLOAD_UNCONFIRMED_MESSAGE = (
    "We couldn't confirm whether this upload was saved. "
    "Check your contracts list before uploading it again."
)


def _public_analysis_error(stored: Optional[str]) -> Optional[str]:
    """Return the analysis error safe to show users.

    Contracts saved before the friendly copy existed may hold raw exception
    text ("AI analysis failed: <exception>") or provider strings; replace
    anything that is not one of our own messages.
    """
    if not stored:
        return stored
    if stored in (ANALYSIS_UNAVAILABLE_MESSAGE, ANALYSIS_FAILED_MESSAGE):
        return stored
    if stored.startswith("AI analysis unavailable"):
        return ANALYSIS_UNAVAILABLE_MESSAGE
    return ANALYSIS_FAILED_MESSAGE


#: 1 (low) to 4 (critical), 0 when the contract was never assessed.
_RISK_RANK_EXPR: dict = {
    "$switch": {
        "branches": [
            {"case": {"$eq": ["$riskLevel", level]}, "then": rank}
            for level, rank in RISK_RANK.items()
        ],
        "default": 0,
    }
}


def _escape_regex(value: str) -> str:
    """Escape user input before embedding it in a MongoDB ``$regex``.

    Without this, a crafted ``search``/``counterparty`` value is interpreted as
    a regular expression (regex injection / ReDoS) instead of a literal string.
    """
    return re.escape(value)


def init_db(database):
    global db
    db = database


@router.get("", response_model=List[ContractResponse])
async def list_contracts(
    response: Response,
    status_filter: Optional[str] = None,
    contract_type: Optional[str] = None,
    risk_level: Optional[str] = None,
    search: Optional[str] = None,
    counterparty: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    expiring_within: Optional[int] = None,
    tags: Optional[str] = None,
    sort_by: Optional[str] = "createdAt",
    sort_order: Optional[str] = "desc",
    pagination: tuple = Depends(resolve_pagination),
    current_user: dict = Depends(get_current_user),
):
    """List all contracts with advanced filtering options.

    Results are paginated (``limit``/``offset``, both bounded server-side) and
    the total number of matching records is returned in the ``X-Total-Count``
    response header, so a client can render pagination controls without a
    second round trip and without silently truncating a large result set.
    """
    limit, offset = pagination
    query = {"organizationId": current_user["organizationId"]}

    # Basic filters
    if status_filter and status_filter != "all":
        query["status"] = status_filter
    if contract_type and contract_type != "all":
        query["contractType"] = contract_type
    if risk_level and risk_level != "all":
        query["riskLevel"] = risk_level
    if counterparty:
        query["counterparty"] = {"$regex": _escape_regex(counterparty), "$options": "i"}

    # Text search
    if search:
        escaped = _escape_regex(search)
        query["$or"] = [
            {"title": {"$regex": escaped, "$options": "i"}},
            {"counterparty": {"$regex": escaped, "$options": "i"}},
            {"tags": {"$regex": escaped, "$options": "i"}},
        ]

    # Date range filters. Callers may send a bare date (YYYY-MM-DD) or a full
    # ISO timestamp; a date-only upper bound is widened to the end of that UTC
    # day so "created before X" cannot silently exclude records created on X.
    normalized_from = normalize_date_bound(date_from, "createdAt", is_upper_bound=False)
    normalized_to = normalize_date_bound(date_to, "createdAt", is_upper_bound=True)
    if normalized_from or normalized_to:
        created_filter = {}
        if normalized_from:
            created_filter["$gte"] = normalized_from
        if normalized_to:
            created_filter["$lte"] = normalized_to
        query["createdAt"] = created_filter

    # Expiring within N days
    if expiring_within:
        from datetime import timedelta

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        future = (
            datetime.now(timezone.utc) + timedelta(days=expiring_within)
        ).strftime("%Y-%m-%d")
        query["expiryDate"] = {"$gte": today, "$lte": future}
        # Do not clobber an explicit status filter the caller already supplied.
        if "status" not in query:
            query["status"] = {"$ne": "expired"}

    # Tags filter
    if tags:
        tag_list = [t.strip() for t in tags.split(",")]
        query["tags"] = {"$in": tag_list}

    # Sorting
    sort_direction = -1 if sort_order == "desc" else 1
    sort_field = (
        sort_by
        if sort_by in ["createdAt", "title", "expiryDate", "riskLevel"]
        else "createdAt"
    )

    total = await db.contracts.count_documents(query)

    if sort_field == "riskLevel":
        # By severity, then score. The level names would sort alphabetically, and
        # some contracts have a level but no score.
        contracts = await db.contracts.aggregate(
            [
                {"$match": query},
                {"$project": {"_id": 0, "originalText": 0}},
                {"$addFields": {"_rank": _RISK_RANK_EXPR}},
                {
                    "$sort": {
                        "_rank": sort_direction,
                        "riskAssessment.score": sort_direction,
                        "id": 1,
                    }
                },
                {"$skip": offset},
                {"$limit": limit},
            ]
        ).to_list(limit)
    else:
        contracts = (
            await db.contracts.find(query, {"_id": 0, "originalText": 0})
            .sort(sort_field, sort_direction)
            .skip(offset)
            .limit(limit)
            .to_list(limit)
        )

    response.headers["X-Total-Count"] = str(total)
    response.headers["X-Page-Limit"] = str(limit)
    response.headers["X-Page-Offset"] = str(offset)

    # Batch fetch uploader emails to avoid N+1 queries
    uploader_ids = list(
        set(c.get("uploadedBy") for c in contracts if c.get("uploadedBy"))
    )
    uploaders = await db.users.find(
        {"id": {"$in": uploader_ids}}, {"_id": 0, "id": 1, "email": 1}
    ).to_list(len(uploader_ids))
    uploader_map = {u["id"]: u["email"] for u in uploaders}

    result = []
    for c in contracts:
        result.append(
            ContractResponse(
                id=c["id"],
                organizationId=c["organizationId"],
                uploadedBy=c["uploadedBy"],
                title=c["title"],
                counterparty=c.get("counterparty"),
                contractType=c.get("contractType", "General"),
                status=c.get("status", "draft"),
                value=c.get("value"),
                effectiveDate=c.get("effectiveDate"),
                expiryDate=c.get("expiryDate"),
                riskLevel=c.get("riskLevel"),
                riskAssessment=c.get("riskAssessment"),
                aiAnalysis=c.get("aiAnalysis"),
                aiAnalysisStatus=c.get("aiAnalysisStatus"),
                aiAnalysisError=_public_analysis_error(c.get("aiAnalysisError")),
                fileName=c.get("fileName"),
                fileSize=c.get("fileSize"),
                tags=c.get("tags", []),
                createdAt=c["createdAt"],
                updatedAt=c["updatedAt"],
                uploaderEmail=uploader_map.get(c.get("uploadedBy")),
            )
        )

    return result


@router.get("/{contract_id}", response_model=ContractResponse)
async def get_contract(
    contract_id: str, current_user: dict = Depends(get_current_user)
):
    """Get a single contract by ID."""
    contract = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]},
        {"_id": 0},
    )

    if not contract:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Contract not found"
        )

    uploader = await db.users.find_one(
        {"id": contract.get("uploadedBy")}, {"_id": 0, "email": 1}
    )

    return ContractResponse(
        id=contract["id"],
        organizationId=contract["organizationId"],
        uploadedBy=contract["uploadedBy"],
        title=contract["title"],
        counterparty=contract.get("counterparty"),
        contractType=contract.get("contractType", "General"),
        status=contract.get("status", "draft"),
        value=contract.get("value"),
        effectiveDate=contract.get("effectiveDate"),
        expiryDate=contract.get("expiryDate"),
        riskLevel=contract.get("riskLevel"),
        riskAssessment=contract.get("riskAssessment"),
        aiAnalysis=contract.get("aiAnalysis"),
        aiAnalysisStatus=contract.get("aiAnalysisStatus"),
        aiAnalysisError=_public_analysis_error(contract.get("aiAnalysisError")),
        fileName=contract.get("fileName"),
        fileSize=contract.get("fileSize"),
        tags=contract.get("tags", []),
        createdAt=contract["createdAt"],
        updatedAt=contract["updatedAt"],
        uploaderEmail=uploader["email"] if uploader else None,
    )


@router.get("/{contract_id}/text")
async def get_contract_text(
    contract_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Extracted text of a contract the caller can already open."""
    contract = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]},
        {"_id": 0, "originalText": 1},
    )
    if not contract:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Contract not found"
        )
    text = contract.get("originalText") or ""
    if not text.strip():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Contract text not available"
        )
    return {"text": text, "characters": len(text)}


@router.get("/{contract_id}/file")
async def download_contract_file(
    contract_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Short-lived attachment URL for the original upload. Org-scoped."""
    contract = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]},
        {"_id": 0, "originalText": 0},
    )
    if not contract:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Contract not found"
        )
    storage_key = contract.get("storageKey")
    if not storage_key:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Original file is not available",
        )

    extension = (
        "pdf"
        if (
            contract.get("mimeType") == "application/pdf"
            or str(storage_key).endswith(".pdf")
        )
        else "txt"
    )
    filename = attachment_filename(
        contract.get("fileName") or contract.get("title") or "contract", extension
    )
    content_type = "application/pdf" if extension == "pdf" else "text/plain"
    url = await generate_presigned_url(
        storage_key,
        expiration=DOWNLOAD_URL_TTL_SECONDS,
        download_name=filename,
        content_type=content_type,
    )
    if not url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The original file isn't available for download right now.",
        )
    return {"url": url, "fileName": filename, "expiresIn": DOWNLOAD_URL_TTL_SECONDS}


#: (current, restored) status -> capability required to restore across it.
RESTORE_TRANSITION_CAPABILITY = {
    ("draft", "review"): "submit_for_review",
    ("review", "approved"): "approve",
    ("review", "draft"): "reject",
    ("approved", "active"): "activate",
    ("approved", "review"): "submit_for_review",
}


async def _rollback_failed_upload(
    org_id: str, storage_key: Optional[str], contract_id: Optional[str]
) -> None:
    """Undo every partial artifact of a failed upload; the quota refund always runs.

    Each step is isolated so a storage or database error in one step cannot
    skip the others (or the trial-slot refund).
    """
    try:
        if contract_id:
            await db.contracts.delete_one({"id": contract_id, "organizationId": org_id})
    except Exception:
        logger.exception("Upload rollback: failed to delete partial contract record")
    try:
        if storage_key:
            if not await purge_uploaded_object(storage_key):
                logger.error(
                    "Upload rollback: stored object %s may not have been fully removed",
                    storage_key,
                )
    except Exception:
        logger.exception("Upload rollback: failed to delete stored object")
    finally:
        try:
            await release_trial_upload(org_id)
        except Exception:
            logger.exception("Upload rollback: failed to release trial upload slot")


def _insert_not_applied(exc: Exception) -> bool:
    """True when an insert error proves the write was never applied.

    The server rejected the write (an ``OperationFailure`` such as a validation
    error), no server was ever selected, or the document could not be encoded.
    A write-concern error and an execution timeout are excluded: the write may
    have been applied. A network error or timeout after sending is ambiguous.
    """
    from pymongo.errors import (
        DocumentTooLarge,
        ExecutionTimeout,
        InvalidDocument,
        OperationFailure,
        ServerSelectionTimeoutError,
        WriteConcernError,
    )

    if isinstance(exc, (WriteConcernError, ExecutionTimeout)):
        return False
    return isinstance(
        exc,
        (
            OperationFailure,
            ServerSelectionTimeoutError,
            InvalidDocument,
            DocumentTooLarge,
        ),
    )


def _log_unverified_upload(contract_doc: dict) -> None:
    """Structured record of an upload whose outcome is unknown, to alert on and
    reconcile from (the object and quota slot are kept)."""
    logger.error(
        "Could not confirm whether contract %s was saved; keeping storage object "
        "%s and the quota slot for reconciliation",
        contract_doc.get("id"),
        contract_doc.get("storageKey"),
        extra={
            "event": "upload_unverified",
            "contract_id": contract_doc.get("id"),
            "organization_id": contract_doc.get("organizationId"),
            "storage_key": contract_doc.get("storageKey"),
        },
    )


async def _persist_contract(contract_doc: dict) -> Optional[bool]:
    """Insert an uploaded contract and report whether the write committed.

    Returns True when the record exists, False when it definitely does not, and
    None when neither can be established. A server rejection proves nothing was
    written. A duplicate-key error is looked up (a retried write may have
    committed our record); if the record is absent the server rejected it, so
    the result is False. Any other error (a timeout, a dropped connection) may
    hide a write that committed or is still in flight, so the record is looked
    up and finding nothing is still not proof.
    With an unknown outcome the caller must keep the stored object and the
    quota slot: deleting them could orphan a committed contract.
    """
    from asyncio import CancelledError

    from pymongo.errors import DuplicateKeyError

    try:
        await db.contracts.insert_one(contract_doc)
        return True
    except CancelledError:
        # The insert may still commit; record the unknown outcome first.
        _log_unverified_upload(contract_doc)
        raise
    except Exception as exc:
        logger.exception(
            "Contract insert raised for %s; verifying whether it committed",
            contract_doc.get("id"),
        )
        error = exc
    duplicate = isinstance(error, DuplicateKeyError)
    if _insert_not_applied(error) and not duplicate:
        return False
    try:
        found = await db.contracts.find_one(
            {
                "id": contract_doc["id"],
                "organizationId": contract_doc["organizationId"],
            },
            {"_id": 0, "id": 1},
        )
    except CancelledError:
        _log_unverified_upload(contract_doc)
        raise
    except Exception:
        logger.exception("Lookup of contract %s failed", contract_doc.get("id"))
        found = None
        duplicate = False
    if found is not None:
        return True
    if duplicate:
        # Rejected by a unique index and our record is absent: not written.
        return False
    _log_unverified_upload(contract_doc)
    return None


async def _after_upload_committed(current_user: dict, contract) -> None:
    """Best-effort follow-up for a committed upload; never fails the upload."""
    try:
        await log_action(
            organization_id=current_user["organizationId"],
            user_id=current_user["sub"],
            user_email=current_user.get("email"),
            action="contract_uploaded",
            resource_type="contract",
            resource_id=contract.id,
            resource_title=contract.title,
        )
    except Exception:
        logger.exception("Audit log for uploaded contract %s failed", contract.id)


@router.post("", response_model=ContractResponse)
async def upload_contract(
    file: UploadFile = File(...),
    title: str = Form(..., max_length=MAX_TITLE_CHARS),
    counterparty: Optional[str] = Form(None, max_length=MAX_TITLE_CHARS),
    contractType: str = Form("General", max_length=MAX_TYPE_CHARS),
    current_user: dict = Depends(get_current_user),
):
    """Upload and analyze a new contract."""
    require_capability(current_user, "upload")
    # Size first: nothing is read, reserved or stored for an oversized file.
    ensure_within_upload_limit(file)
    file_content = await file.read()

    if len(file_content) > max_upload_bytes():
        raise too_large()

    content_type, extension, extracted_text = await _read_contract_file(
        file.filename, file_content
    )

    # Atomically reserve one trial upload slot BEFORE any storage/DB writes.
    # Concurrent requests can never exceed the cap, and we can refund on failure.
    reserved, trial_message = await reserve_trial_upload_atomic(
        current_user["organizationId"]
    )
    if not reserved:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=trial_message)

    storage_key = None
    contract_id: Optional[str] = None
    committed: Optional[bool] = False
    try:
        storage_key = await upload_file_to_s3(
            file_content,
            file.filename,
            current_user["organizationId"],
            content_type,
            extension=extension,
        )

        ai_analysis = None
        ai_error = None
        effective_date = None
        expiry_date = None
        contract_value = None

        try:
            ai_analysis = await analyze_contract(extracted_text)
            if ai_analysis is None:
                # AI provider unavailable / not configured -- surface as recoverable state
                ai_error = ANALYSIS_UNAVAILABLE_MESSAGE
            else:
                if ai_analysis.get("error"):
                    logger.warning(
                        "AI analysis returned an error for %r: %s",
                        title,
                        ai_analysis.get("error"),
                    )
                    ai_error = ANALYSIS_FAILED_MESSAGE
                columns = _analysis_columns(ai_analysis)
                effective_date = columns["effectiveDate"]
                expiry_date = columns["expiryDate"]
                contract_value = columns["value"]
        except Exception:
            logger.exception("AI analysis failed for %r", title)
            ai_error = ANALYSIS_FAILED_MESSAGE

        # Runs even when the AI did not: high-liability clauses are always flagged.
        risk_level, risk_assessment = await _assess_risk(extracted_text, ai_analysis)

        contract = Contract(
            organizationId=current_user["organizationId"],
            uploadedBy=current_user["sub"],
            title=title,
            counterparty=counterparty,
            contractType=contractType,
            status="draft",
            value=contract_value,
            effectiveDate=effective_date,
            expiryDate=expiry_date,
            riskLevel=risk_level,
            riskAssessment=risk_assessment,
            originalText=extracted_text,
            aiAnalysis=ai_analysis,
            storageKey=storage_key,
            fileName=file.filename,
            fileSize=len(file_content),
            mimeType=content_type,
        )

        contract_doc = contract.model_dump()
        contract_id = contract.id
        # Attach AI error onto the stored document so the UI can render a
        # recoverable state instead of silently missing analysis.
        if ai_error:
            contract_doc["aiAnalysisError"] = ai_error
            contract_doc["aiAnalysisStatus"] = "failed"
        else:
            contract_doc["aiAnalysisStatus"] = "success"
        committed = await _persist_contract(contract_doc)
    except StorageUnavailableError:
        # Durable storage is unavailable/not configured: nothing was stored, so
        # no contract record exists. Refund the reserved slot and fail clearly.
        logger.error("Upload rejected: durable file storage is unavailable")
        await _rollback_failed_upload(current_user["organizationId"], storage_key, None)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=STORAGE_UNAVAILABLE_MESSAGE,
        )
    except HTTPException:
        # Failed before the insert: purge the object, refund, keep the status.
        await _rollback_failed_upload(current_user["organizationId"], storage_key, None)
        raise
    except Exception:
        # Failed before the insert: nothing references the object.
        logger.exception("Contract upload failed after quota reservation")
        committed = False
    if committed is None:
        # The record may exist; keep its object and quota slot.
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=UPLOAD_UNCONFIRMED_MESSAGE,
        )
    if not committed:
        # The insert never committed: purge the object and refund the slot once.
        # The org-scoped delete also removes a write that commits late.
        await _rollback_failed_upload(
            current_user["organizationId"], storage_key, contract_id
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Upload failed. Nothing was saved. Please retry.",
        )

    # The contract is saved: nothing below may fail or roll back the upload.
    await _after_upload_committed(current_user, contract)
    try:
        uploader = await db.users.find_one(
            {"id": current_user["sub"]}, {"_id": 0, "email": 1}
        )
    except Exception:
        logger.exception("Uploader lookup failed for contract %s", contract.id)
        uploader = None

    return ContractResponse(
        id=contract.id,
        organizationId=contract.organizationId,
        uploadedBy=contract.uploadedBy,
        title=contract.title,
        counterparty=contract.counterparty,
        contractType=contract.contractType,
        status=contract.status,
        value=contract.value,
        effectiveDate=contract.effectiveDate,
        expiryDate=contract.expiryDate,
        riskLevel=contract.riskLevel,
        riskAssessment=contract.riskAssessment,
        aiAnalysis=contract.aiAnalysis,
        aiAnalysisStatus="failed" if ai_error else "success",
        aiAnalysisError=ai_error,
        fileName=contract.fileName,
        fileSize=contract.fileSize,
        tags=contract.tags,
        createdAt=contract.createdAt,
        updatedAt=contract.updatedAt,
        uploaderEmail=uploader["email"] if uploader else None,
    )


@router.post("/bulk")
async def bulk_upload_contracts(
    files: List[UploadFile] = File(...),
    contractType: str = Form("General", max_length=MAX_TYPE_CHARS),
    current_user: dict = Depends(get_current_user),
):
    """Bulk upload multiple contracts at once."""
    require_capability(current_user, "upload")
    if len(files) > BULK_MAX_FILES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Maximum {BULK_MAX_FILES} files allowed per bulk upload",
        )
    # Refuse the whole request up front if any file is over the limit, before
    # any quota is reserved or object stored.
    for file in files:
        ensure_within_upload_limit(file)

    results = {"successful": [], "failed": []}

    for file in files:
        try:
            file_content = await file.read()

            if len(file_content) > max_upload_bytes():
                results["failed"].append(
                    {"filename": file.filename, "error": too_large_message()}
                )
                continue

            try:
                content_type, extension, extracted_text = await _read_contract_file(
                    file.filename, file_content
                )
            except HTTPException as exc:
                results["failed"].append(
                    {
                        "filename": file.filename,
                        "error": (
                            exc.detail
                            if isinstance(exc.detail, str)
                            else "Could not read this file"
                        ),
                    }
                )
                continue

            # Atomically reserve one trial slot per file. Concurrent bulk
            # requests cannot exceed the cap.
            reserved, trial_message = await reserve_trial_upload_atomic(
                current_user["organizationId"]
            )
            if not reserved:
                results["failed"].append(
                    {"filename": file.filename, "error": trial_message}
                )
                continue

            committed: Optional[bool] = False
            storage_key = None
            contract_id: Optional[str] = None
            try:
                storage_key = await upload_file_to_s3(
                    file_content,
                    file.filename,
                    current_user["organizationId"],
                    content_type,
                    extension=extension,
                )

                # Generate title from filename
                title = (
                    file.filename.rsplit(".", 1)[0]
                    .replace("_", " ")
                    .replace("-", " ")
                    .title()[:MAX_TITLE_CHARS]
                )

                # Analyze contract
                ai_analysis = None
                ai_error = None
                effective_date = None
                expiry_date = None
                contract_value = None

                try:
                    ai_analysis = await analyze_contract(extracted_text)
                    if ai_analysis is None:
                        ai_error = ANALYSIS_UNAVAILABLE_MESSAGE
                    else:
                        if ai_analysis.get("error"):
                            logger.warning(
                                "AI analysis returned an error for %r: %s",
                                file.filename,
                                ai_analysis.get("error"),
                            )
                            ai_error = ANALYSIS_FAILED_MESSAGE
                        columns = _analysis_columns(ai_analysis)
                        effective_date = columns["effectiveDate"]
                        expiry_date = columns["expiryDate"]
                        contract_value = columns["value"]
                except Exception:
                    logger.exception("AI analysis failed for %r", file.filename)
                    ai_error = ANALYSIS_FAILED_MESSAGE

                risk_level, risk_assessment = await _assess_risk(
                    extracted_text, ai_analysis
                )

                contract = Contract(
                    organizationId=current_user["organizationId"],
                    uploadedBy=current_user["sub"],
                    title=title,
                    contractType=contractType,
                    status="draft",
                    value=contract_value,
                    effectiveDate=effective_date,
                    expiryDate=expiry_date,
                    riskLevel=risk_level,
                    riskAssessment=risk_assessment,
                    originalText=extracted_text,
                    aiAnalysis=ai_analysis,
                    storageKey=storage_key,
                    fileName=file.filename,
                    fileSize=len(file_content),
                    mimeType=content_type,
                )

                contract_doc = contract.model_dump()
                contract_id = contract.id
                if ai_error:
                    contract_doc["aiAnalysisError"] = ai_error
                    contract_doc["aiAnalysisStatus"] = "failed"
                else:
                    contract_doc["aiAnalysisStatus"] = "success"
                # Unknown until the insert call returns: a cancellation here
                # must not be handled as a confirmed failure.
                committed = None
                committed = await _persist_contract(contract_doc)
            finally:
                # If the insert definitely did not commit, delete the S3 object
                # (no contract references it) and refund the slot. An unknown
                # outcome keeps both so a committed contract is never orphaned.
                if committed is False:
                    await _rollback_failed_upload(
                        current_user["organizationId"], storage_key, contract_id
                    )
            if committed is None:
                results["failed"].append(
                    {"filename": file.filename, "error": UPLOAD_UNCONFIRMED_MESSAGE}
                )
                continue
            if not committed:
                results["failed"].append(
                    {"filename": file.filename, "error": BULK_FILE_FAILED_MESSAGE}
                )
                continue

            results["successful"].append(
                {
                    "id": contract.id,
                    "filename": file.filename,
                    "title": title,
                    "riskLevel": risk_level,
                    "flagCount": len((risk_assessment or {}).get("flags") or []),
                }
            )
            await _after_upload_committed(current_user, contract)

        except StorageUnavailableError:
            logger.error(
                "Bulk upload rejected for %r: durable file storage is unavailable",
                file.filename,
            )
            results["failed"].append(
                {"filename": file.filename, "error": STORAGE_UNAVAILABLE_MESSAGE}
            )
        except Exception:
            logger.exception("Bulk upload failed for %r", file.filename)
            results["failed"].append(
                {"filename": file.filename, "error": BULK_FILE_FAILED_MESSAGE}
            )

    return {
        "message": f"Processed {len(files)} files",
        "successful": len(results["successful"]),
        "failed": len(results["failed"]),
        "results": results,
    }


@router.post("/{contract_id}/chat", response_model=ChatResponse)
async def chat_with_contract(
    contract_id: str,
    message: ChatMessage,
    current_user: dict = Depends(_chat_rate_limited_user),
):
    """Ask a question about a contract."""
    # Chat spends AI credits: only an active trial, a paid plan or past-due grace.
    await ensure_ai_access(current_user["organizationId"])
    contract = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]},
        {"_id": 0},
    )

    if not contract:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Contract not found"
        )

    if not contract.get("originalText"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Contract text not available for analysis",
        )

    session_id = f"chat-{contract_id}-{current_user['sub']}"

    try:
        answer = await get_chat_response(
            contract["originalText"], message.question, session_id
        )

        chat_doc = {
            "id": str(uuid.uuid4()),
            "contractId": contract_id,
            "userId": current_user["sub"],
            "question": message.question,
            "answer": answer,
            "createdAt": datetime.now(timezone.utc).isoformat(),
        }
        await db.chat_history.insert_one(chat_doc)

        return ChatResponse(answer=answer, contractId=contract_id)

    except Exception as e:
        logger.error("Chat failed: %s", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to process question",
        )


@router.patch("/{contract_id}")
async def update_contract(
    contract_id: str,
    payload: ContractUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Update a contract's metadata and create a version history entry."""
    await assert_org_writable(current_user["organizationId"])
    contract = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]},
        {"_id": 0},
    )

    if not contract:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Contract not found"
        )

    require_contract_write(current_user, contract, "contract_edit")

    title = payload.title
    counterparty = payload.counterparty
    contractType = payload.contractType
    contract_status = payload.status
    tags = payload.tags
    changeReason = payload.changeReason

    if contract_status is not None and contract_status not in VALID_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid status value"
        )

    # A status change is a workflow transition, not a free-form field edit: it
    # must pass the state machine (allowed transition + role gate) and is
    # recorded in workflowHistory + the audit log. Without this, PATCH was a
    # side door around the workflow endpoints (e.g. draft -> approved).
    current_status = contract.get("status", "draft")
    status_changed = contract_status is not None and contract_status != current_status
    if status_changed:
        if current_user["role"] not in TRANSITION_ROLES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{current_user['role']}' cannot change contract status",
            )
        if (
            contract_status in ("approved", "active")
            and current_user["role"] not in PRIVILEGED_TRANSITION_ROLES
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Role '{current_user['role']}' cannot move a contract "
                    f"to '{contract_status}'"
                ),
            )
        validate_transition(current_status, contract_status)

    # Get current version number
    latest_version = await db.contract_versions.find_one(
        {"contractId": contract_id}, {"_id": 0, "version": 1}, sort=[("version", -1)]
    )
    new_version = (latest_version["version"] + 1) if latest_version else 1

    # Create version snapshot before update
    version = ContractVersion(
        contractId=contract_id,
        version=new_version,
        title=contract.get("title"),
        counterparty=contract.get("counterparty"),
        contractType=contract.get("contractType"),
        status=contract.get("status"),
        value=contract.get("value"),
        effectiveDate=contract.get("effectiveDate"),
        expiryDate=contract.get("expiryDate"),
        riskLevel=contract.get("riskLevel"),
        riskAssessment=contract.get("riskAssessment"),
        originalText=contract.get("originalText"),
        aiAnalysis=contract.get("aiAnalysis"),
        changedBy=current_user["sub"],
        changeReason=changeReason,
    )
    await db.contract_versions.insert_one(version.model_dump())

    # Apply updates
    update_data = {"updatedAt": datetime.now(timezone.utc).isoformat()}
    if title is not None:
        update_data["title"] = title
    if counterparty is not None:
        update_data["counterparty"] = counterparty
    if contractType is not None:
        update_data["contractType"] = contractType
    if tags is not None:
        update_data["tags"] = tags

    update = {"$set": update_data}
    if status_changed:
        transition = status_update_fields(
            current_status,
            contract_status,
            current_user,
            action="status_change",
            comment=changeReason,
        )
        update["$set"].update(transition["$set"])
        update["$push"] = transition["$push"]

    await db.contracts.update_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]}, update
    )

    if status_changed:
        await record_transition_audit(
            contract,
            current_status,
            contract_status,
            current_user,
            action="status_change",
            comment=changeReason,
        )

    return {"message": "Contract updated successfully", "version": new_version}


@router.get("/{contract_id}/versions", response_model=List[ContractVersionResponse])
async def get_contract_versions(
    contract_id: str, current_user: dict = Depends(get_current_user)
):
    """Get version history for a contract."""
    contract = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]}
    )

    if not contract:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Contract not found"
        )

    versions = (
        await db.contract_versions.find({"contractId": contract_id}, {"_id": 0})
        .sort("version", -1)
        .to_list(100)
    )

    result = []
    changer_ids = list(set(v["changedBy"] for v in versions if v.get("changedBy")))
    changers = await db.users.find(
        {"id": {"$in": changer_ids}}, {"_id": 0, "id": 1, "email": 1}
    ).to_list(len(changer_ids))
    changer_map = {u["id"]: u["email"] for u in changers}
    for v in versions:
        result.append(
            ContractVersionResponse(
                id=v["id"],
                contractId=v["contractId"],
                version=v["version"],
                title=v["title"],
                status=v["status"],
                changedBy=v["changedBy"],
                changedByEmail=changer_map.get(v["changedBy"]),
                changeReason=v.get("changeReason"),
                createdAt=v["createdAt"],
            )
        )

    return result


@router.get("/{contract_id}/versions/{version_num}")
async def get_contract_version(
    contract_id: str, version_num: int, current_user: dict = Depends(get_current_user)
):
    """Get a specific version of a contract."""
    contract = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]}
    )

    if not contract:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Contract not found"
        )

    version = await db.contract_versions.find_one(
        {"contractId": contract_id, "version": version_num}, {"_id": 0}
    )

    if not version:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Version not found"
        )

    user = await db.users.find_one({"id": version["changedBy"]}, {"_id": 0, "email": 1})
    version["changedByEmail"] = user["email"] if user else None

    return version


@router.post("/{contract_id}/restore/{version_num}")
async def restore_contract_version(
    contract_id: str, version_num: int, current_user: dict = Depends(get_current_user)
):
    """Restore a contract to a previous version.

    Restoring mutates the contract, so it is gated exactly like PATCH: the
    actor must be a writer (not a viewer) and either an admin/manager or the
    uploader. The restored status is a workflow transition, so it is validated
    against the state machine and recorded in workflowHistory + the audit log.
    """
    await assert_org_writable(current_user["organizationId"])
    contract = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]}
    )

    if not contract:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Contract not found"
        )

    version = await db.contract_versions.find_one(
        {"contractId": contract_id, "version": version_num}, {"_id": 0}
    )

    if not version:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Version not found"
        )

    require_contract_write(current_user, contract, "restore")

    # The restored status is a workflow transition: validate it against the
    # state machine so a restore cannot bypass the workflow (e.g. draft->approved).
    current_status = contract.get("status", "draft")
    restored_status = version.get("status", current_status)
    # A restore that changes status is a workflow transition: the actor needs
    # the same capability the workflow endpoint would require for it.
    if restored_status != current_status:
        transition_capability = RESTORE_TRANSITION_CAPABILITY.get(
            (current_status, restored_status),
            # Check the destination's action even when this edge is illegal,
            # matching workflow's permission-before-transition ordering.
            {
                "review": "submit_for_review",
                "approved": "approve",
                "draft": "reject",
                "active": "activate",
            }.get(restored_status),
        )
        if not transition_capability:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid status transition",
            )
        require_capability(current_user, transition_capability)
        validate_transition(current_status, restored_status)

    # Create a new version entry for the current state before restoring
    latest_version = await db.contract_versions.find_one(
        {"contractId": contract_id}, {"_id": 0, "version": 1}, sort=[("version", -1)]
    )
    new_version = (latest_version["version"] + 1) if latest_version else 1

    current_version = ContractVersion(
        contractId=contract_id,
        version=new_version,
        title=contract.get("title"),
        counterparty=contract.get("counterparty"),
        contractType=contract.get("contractType"),
        status=contract.get("status"),
        value=contract.get("value"),
        effectiveDate=contract.get("effectiveDate"),
        expiryDate=contract.get("expiryDate"),
        riskLevel=contract.get("riskLevel"),
        riskAssessment=contract.get("riskAssessment"),
        originalText=contract.get("originalText"),
        aiAnalysis=contract.get("aiAnalysis"),
        changedBy=current_user["sub"],
        changeReason=f"Before restoring to version {version_num}",
    )
    await db.contract_versions.insert_one(current_version.model_dump())

    # Restore the contract to the selected version. Versions saved before clause
    # scanning existed carry no assessment, so work it out from their text.
    restored_risk_level = version.get("riskLevel")
    restored_assessment = version.get("riskAssessment")
    if restored_assessment is None and version.get("originalText"):
        restored_risk_level, restored_assessment = await _assess_risk(
            version["originalText"], version.get("aiAnalysis"), restored_risk_level
        )
    update = {
        "$set": {
            "title": version["title"],
            "counterparty": version.get("counterparty"),
            "contractType": version["contractType"],
            "value": version.get("value"),
            "effectiveDate": version.get("effectiveDate"),
            "expiryDate": version.get("expiryDate"),
            "riskLevel": restored_risk_level,
            "riskAssessment": restored_assessment,
            "originalText": version.get("originalText"),
            "aiAnalysis": version.get("aiAnalysis"),
            "updatedAt": datetime.now(timezone.utc).isoformat(),
        }
    }
    if restored_status != current_status:
        transition = status_update_fields(
            current_status,
            restored_status,
            current_user,
            action="restore",
            comment=f"Restored to version {version_num}",
        )
        update["$set"].update(transition["$set"])
        update["$push"] = transition["$push"]
    else:
        update["$set"]["status"] = restored_status

    await db.contracts.update_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]}, update
    )

    if restored_status != current_status:
        await record_transition_audit(
            contract,
            current_status,
            restored_status,
            current_user,
            action="restore",
            comment=f"Restored to version {version_num}",
        )

    return {
        "message": f"Contract restored to version {version_num}",
        "newVersion": new_version,
    }


@router.delete("/{contract_id}")
async def delete_contract(
    contract_id: str, current_user: dict = Depends(get_current_user)
):
    """Delete a contract."""
    await assert_org_writable(current_user["organizationId"])
    contract = await db.contracts.find_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]}
    )

    if not contract:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Contract not found"
        )

    require_org_capability(current_user, contract, "delete")

    if contract.get("storageKey"):
        try:
            storage_deleted = await delete_file_from_s3(contract["storageKey"])
        except Exception as exc:
            logger.error(
                "Storage deletion raised %s for contract %s",
                type(exc).__name__,
                contract_id,
            )
            storage_deleted = False
        if not storage_deleted:
            logger.error(
                "Failed to delete contract file for contract %s; retaining database record",
                contract_id,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to delete contract file. Please try again.",
            )

    await db.contracts.delete_one(
        {"id": contract_id, "organizationId": current_user["organizationId"]}
    )
    # Chat and version rows carry no organizationId; contract_id was verified in
    # this org. Versions hold the full document text, so they must go too.
    await db.chat_history.delete_many({"contractId": contract_id})
    await db.contract_versions.delete_many({"contractId": contract_id})

    await log_action(
        organization_id=current_user["organizationId"],
        user_id=current_user["sub"],
        user_email=current_user.get("email"),
        action="contract_deleted",
        resource_type="contract",
        resource_id=contract_id,
        resource_title=contract.get("title"),
    )

    return {"message": "Contract deleted successfully"}
