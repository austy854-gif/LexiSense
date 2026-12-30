import uuid
import asyncio
import logging
import re
from typing import Optional
import boto3
from botocore.exceptions import BotoCoreError, ClientError

from utils.env import get_env

logger = logging.getLogger(__name__)

#: Environments where durable object storage is mandatory. Local/test
#: environments may run in mock mode (no S3 writes); production and staging
#: must never accept an upload without storing the original file.
PRODUCTION_ENVIRONMENTS = frozenset({"production", "prod", "staging"})

#: Back-compat snapshots (values at import time). Storage helpers read the
#: environment at call time so runtime configuration and tests are observed.
AWS_ACCESS_KEY_ID = get_env("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = get_env("AWS_SECRET_ACCESS_KEY")
AWS_REGION = get_env("AWS_REGION", "us-east-1")


class StorageUnavailableError(RuntimeError):
    """Durable object storage is not configured or not usable.

    Uploads must fail closed: callers map this to a 5xx and never create a
    contract record without a stored original file.
    """


def current_environment() -> str:
    return (get_env("ENVIRONMENT", "development") or "development").strip().lower()


def is_production_environment() -> bool:
    return current_environment() in PRODUCTION_ENVIRONMENTS


def get_bucket_name() -> Optional[str]:
    """The S3 bucket: ``AWS_S3_BUCKET``, else the legacy ``S3_BUCKET_NAME``.

    Single source of truth for storage *and* the /health probe. Read at call
    time so both always agree.
    """
    return get_env("AWS_S3_BUCKET") or get_env("S3_BUCKET_NAME") or None


#: Back-compat alias (value at import time). Prefer :func:`get_bucket_name`.
S3_BUCKET_NAME = get_bucket_name()


def missing_storage_config() -> list:
    """Names (never values) of the S3 settings that are still missing."""
    missing = []
    if not get_env("AWS_ACCESS_KEY_ID"):
        missing.append("AWS_ACCESS_KEY_ID")
    if not get_env("AWS_SECRET_ACCESS_KEY"):
        missing.append("AWS_SECRET_ACCESS_KEY")
    if not get_bucket_name():
        missing.append("AWS_S3_BUCKET")
    return missing


def validate_storage_config() -> None:
    """Refuse production/staging startup when durable storage is incomplete.

    Local/test environments may run in mock mode with an incomplete S3
    configuration. Production and staging have no safe mock path: every
    accepted upload must have a durable, retrievable original file.
    """
    missing = missing_storage_config()
    if not missing:
        return
    env = current_environment()
    if env in PRODUCTION_ENVIRONMENTS:
        raise RuntimeError(
            f"Durable file storage is not configured for ENVIRONMENT={env}: "
            f"missing {', '.join(missing)}. Set the S3 variables before starting."
        )
    logger.warning(
        "Durable storage not configured (%s); mock mode is enabled for %s only",
        ", ".join(missing),
        env,
    )


def get_s3_client():
    """Get the configured durable object-store client, or ``None`` in mock mode.

    Mock mode (returning ``None``) is only reachable in local/test
    environments. In production/staging an incomplete configuration raises
    :class:`StorageUnavailableError`, so callers fail closed instead of
    silently reporting an unstored upload as successful.
    """
    access_key = get_env("AWS_ACCESS_KEY_ID")
    secret_key = get_env("AWS_SECRET_ACCESS_KEY")
    if not access_key or not secret_key or not get_bucket_name():
        missing = missing_storage_config()
        if is_production_environment():
            logger.error(
                "Durable storage is not configured; refusing file operation "
                "(missing %s)",
                ", ".join(missing),
            )
            raise StorageUnavailableError(
                "Durable file storage is not configured for "
                f"ENVIRONMENT={current_environment()} (missing {', '.join(missing)})"
            )
        logger.warning(
            "Durable storage not configured (missing %s); using local mock mode",
            ", ".join(missing),
        )
        return None

    return boto3.client(
        "s3",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=get_env("AWS_REGION", "us-east-1"),
    )


def _safe_extension(filename: str, extension: Optional[str]) -> str:
    raw = extension or ""
    if not raw and filename and "." in filename:
        raw = filename.rsplit(".", 1)[-1]
    cleaned = re.sub(r"[^a-z0-9]", "", (raw or "bin").lower())[:8]
    return cleaned or "bin"


async def upload_file_to_s3(
    file_content: bytes,
    filename: str,
    organization_id: str,
    content_type: str = "application/octet-stream",
    extension: Optional[str] = None,
) -> str:
    """Upload a file to S3 and return the storage key.

    ``extension`` should be the sniffed extension (``pdf`` or ``txt``). The
    original filename is never interpolated into the key.
    """
    file_ext = _safe_extension(filename, extension)
    storage_key = f"{organization_id}/{uuid.uuid4()}.{file_ext}"

    s3_client = get_s3_client()
    if not s3_client:
        # Mock mode is local/test only; an upload still fails closed.
        raise StorageUnavailableError(
            "Durable file storage is unavailable. Upload was not accepted."
        )

    try:
        # boto3 is synchronous; run it in a worker thread so the event loop
        # (and every other in-flight request) is not blocked during upload.
        await asyncio.to_thread(
            s3_client.put_object,
            Bucket=get_bucket_name(),
            Key=storage_key,
            Body=file_content,
            ContentType=content_type,
        )
        # A successful PUT is not sufficient: immediately prove the object is
        # readable before the API creates/returns a contract.
        metadata = await asyncio.to_thread(
            s3_client.head_object, Bucket=get_bucket_name(), Key=storage_key
        )
        if int(metadata.get("ContentLength", -1)) != len(file_content):
            raise ValueError("Stored file failed retrieval verification")
        response = await asyncio.to_thread(
            s3_client.get_object, Bucket=get_bucket_name(), Key=storage_key
        )
        body = response["Body"]
        try:
            retrieved = await asyncio.to_thread(body.read)
        finally:
            close = getattr(body, "close", None)
            if close:
                close()
        if retrieved != file_content:
            raise ValueError("Stored file failed retrieval verification")
        logger.info("Uploaded and retrieval-verified durable object")
        return storage_key
    except (BotoCoreError, ClientError, ValueError) as e:
        logger.error(
            "Durable upload/retrieval verification failed: %s", type(e).__name__
        )
        # The caller never receives storage_key on this path, so this is the
        # only chance to remove the bytes. Purge every version (a plain key
        # delete on a versioned bucket only adds a delete marker).
        try:
            purged = await purge_uploaded_object(storage_key)
        except Exception:
            purged = False
        if not purged:
            logger.error("Failed upload could not be fully purged from storage")
        if isinstance(e, ValueError) and str(e).startswith("Durable"):
            raise
        raise ValueError(
            "Durable storage verification failed. Upload was not accepted."
        ) from e


async def generate_presigned_url(
    storage_key: str,
    expiration: int = 300,
    download_name: Optional[str] = None,
    content_type: Optional[str] = None,
) -> Optional[str]:
    """Generate a presigned URL for downloading a file.

    The URL forces an attachment download and a known content type so a stored
    text file is not opened inline as HTML.
    """
    try:
        s3_client = get_s3_client()
    except StorageUnavailableError:
        logger.error("Cannot generate presigned URL: durable storage is not configured")
        return None
    if not s3_client:
        logger.warning("Presigned URL not available in local mock mode")
        return None

    params = {
        "Bucket": get_bucket_name(),
        "Key": storage_key,
        "ResponseCacheControl": "no-store",
    }
    if download_name:
        params["ResponseContentDisposition"] = f'attachment; filename="{download_name}"'
    if content_type:
        params["ResponseContentType"] = content_type

    try:
        url = await asyncio.to_thread(
            s3_client.generate_presigned_url,
            "get_object",
            Params=params,
            ExpiresIn=expiration,
        )
        return url
    except ClientError as e:
        logger.error("Failed to generate presigned URL: %s", type(e).__name__)
        return None


async def delete_file_from_s3(storage_key: str) -> bool:
    """Confirm an idempotent S3 key deletion; missing storage configuration fails closed."""
    try:
        s3_client = get_s3_client()
    except StorageUnavailableError:
        logger.error("Cannot delete file: durable storage is not configured")
        return False
    if not s3_client:
        logger.error("Cannot delete file: S3 client is not configured")
        return False

    bucket = get_bucket_name()

    def versions():
        entries = []
        params = {"Bucket": bucket, "Prefix": storage_key}
        while True:
            page = s3_client.list_object_versions(**params)
            entries.extend(
                item
                for group in ("Versions", "DeleteMarkers")
                for item in page.get(group, [])
                if item.get("Key") == storage_key
            )
            if not page.get("IsTruncated"):
                return entries
            params["KeyMarker"] = page["NextKeyMarker"]
            params["VersionIdMarker"] = page["NextVersionIdMarker"]

    try:
        retained = await asyncio.to_thread(versions)
        for item in retained:
            # "null" is also a retained version in suspended/unversioned buckets.
            await asyncio.to_thread(
                s3_client.delete_object,
                Bucket=bucket,
                Key=storage_key,
                VersionId=item["VersionId"],
            )
        if await asyncio.to_thread(versions):
            logger.error("Object versions remain after deletion")
            return False
        logger.info("Confirmed all object versions removed")
        return True
    except (BotoCoreError, ClientError, KeyError) as e:
        logger.error("Failed to delete from S3: %s", type(e).__name__)
        return False


async def _delete_key_marker(storage_key: str) -> bool:
    """Best-effort hiding for upload rollback; does not confirm version removal."""
    try:
        client = get_s3_client()
    except StorageUnavailableError:
        return False
    if not client:
        return False
    try:
        await asyncio.to_thread(
            client.delete_object, Bucket=get_bucket_name(), Key=storage_key
        )
        return True
    except (BotoCoreError, ClientError):
        return False


async def purge_uploaded_object(storage_key: str) -> bool:
    """Permanently remove an object written by a failed upload.

    On a versioned bucket a plain ``delete_object`` only adds a delete marker
    and leaves the uploaded bytes behind, so every version (and marker) of the
    key is deleted explicitly. Upload keys are unique per upload, so all
    versions under the exact key belong to this upload. Falls back to a plain
    key delete on an unversioned bucket. If versions cannot be listed (for
    example missing ``s3:ListBucketVersions``) the key delete is still
    attempted but the purge reports failure, because on a versioned bucket
    that only adds a delete marker and the uploaded bytes may remain.
    """
    try:
        s3_client = get_s3_client()
    except StorageUnavailableError:
        logger.error("Cannot purge %s: durable storage is not configured", storage_key)
        return False
    if not s3_client:
        # Local/test mock mode never stored the bytes, so there is nothing to purge.
        logger.info("Mock purge (no stored object in local mode): %s", storage_key)
        return True
    bucket = get_bucket_name()
    try:
        listing = await asyncio.to_thread(
            s3_client.list_object_versions, Bucket=bucket, Prefix=storage_key
        )
        entries = [
            item
            for group in ("Versions", "DeleteMarkers")
            for item in (listing.get(group) or [])
            if item.get("Key") == storage_key
            and item.get("VersionId") not in (None, "null")
        ]
    except (BotoCoreError, ClientError) as e:
        logger.error(
            "Could not list object versions for rollback (%s); object may be retained "
            "if the bucket is versioned",
            type(e).__name__,
        )
        await _delete_key_marker(storage_key)
        return False
    if not entries:
        return await _delete_key_marker(storage_key)
    ok = True
    for item in entries:
        try:
            await asyncio.to_thread(
                s3_client.delete_object,
                Bucket=bucket,
                Key=storage_key,
                VersionId=item["VersionId"],
            )
        except (BotoCoreError, ClientError) as e:
            logger.error(
                "Failed to delete object version during rollback: %s", type(e).__name__
            )
            ok = False
    if not ok:
        # e.g. DeleteObjectVersion denied but DeleteObject allowed: a key delete
        # at least hides the object. Still report failure so it is cleaned up.
        await _delete_key_marker(storage_key)
        logger.error(
            "Object versions retained after rollback; needs manual purge: key=%s",
            storage_key,
        )
    return ok


async def ensure_bucket_exists():
    """Ensure the S3 bucket exists, create if needed."""
    try:
        s3_client = get_s3_client()
    except StorageUnavailableError:
        return False
    if not s3_client:
        return False

    region = get_env("AWS_REGION", "us-east-1")
    try:
        await asyncio.to_thread(s3_client.head_bucket, Bucket=get_bucket_name())
        return True
    except ClientError as e:
        error_code = e.response.get("Error", {}).get("Code")
        if error_code == "404":
            try:
                if region == "us-east-1":
                    await asyncio.to_thread(
                        s3_client.create_bucket, Bucket=get_bucket_name()
                    )
                else:
                    await asyncio.to_thread(
                        s3_client.create_bucket,
                        Bucket=get_bucket_name(),
                        CreateBucketConfiguration={"LocationConstraint": region},
                    )
                logger.info(f"Created S3 bucket: {get_bucket_name()}")
                return True
            except ClientError as create_err:
                logger.error(f"Failed to create bucket: {create_err}")
                return False
        else:
            logger.error(f"Failed to check bucket: {e}")
            return False
