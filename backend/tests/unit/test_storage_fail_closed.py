"""Durable storage fails closed in production/staging.

An upload only counts once the original file is durably stored and
retrievable. Production/staging must refuse to start with incomplete S3
configuration, uploads must fail with a clear 5xx instead of using mock mode,
and mock mode must remain unreachable there (local/test only).
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from routes import contracts as contracts_route
from services import storage_service
from tests.unit.conftest import API_PREFIX, auth_headers, make_user

BACKEND = Path(__file__).resolve().parents[2]

S3_VARS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_S3_BUCKET",
    "S3_BUCKET_NAME",
)


def _clear_s3_env(monkeypatch):
    for name in S3_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def upload_stubs(monkeypatch):
    """Stub non-storage upload side effects; storage itself stays real."""
    released = []

    async def _extract(content, mime):
        return "This Agreement is made between A and B."

    async def _reserve(org_id):
        return True, ""

    async def _release(org_id):
        released.append(org_id)

    async def _analyze(text):
        return {"summary": "ok"}

    async def _noop(**kwargs):
        return None

    monkeypatch.setattr(contracts_route, "extract_text_from_file", _extract)
    monkeypatch.setattr(contracts_route, "reserve_trial_upload_atomic", _reserve)
    monkeypatch.setattr(contracts_route, "release_trial_upload", _release)
    monkeypatch.setattr(contracts_route, "analyze_contract", _analyze)
    monkeypatch.setattr(contracts_route, "log_action", _noop)
    return released


async def _post_contract(client, user):
    return await client.post(
        f"{API_PREFIX}/contracts",
        headers=auth_headers(user),
        files={
            "file": (
                "msa.txt",
                b"This Agreement is made between A and B.",
                "text/plain",
            )
        },
        data={"title": "MSA", "contractType": "General"},
    )


class TestUploadFailsClosedInProduction:
    @pytest.mark.parametrize("environment", ["production", "staging"])
    async def test_missing_bucket_rejects_upload_and_creates_no_contract(
        self, client, db, org_id, upload_stubs, monkeypatch, environment
    ):
        monkeypatch.setenv("ENVIRONMENT", environment)
        _clear_s3_env(monkeypatch)
        # Credentials are present; only the bucket is missing.
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-key")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")

        user = make_user(org_id, role="user")
        await db.users.insert_one(dict(user))

        r = await _post_contract(client, user)

        assert r.status_code == 503, r.text
        assert r.json()["detail"] == contracts_route.STORAGE_UNAVAILABLE_MESSAGE
        assert await db.contracts.count_documents({}) == 0
        # The reserved trial upload slot was refunded.
        assert upload_stubs == [org_id]


class TestMockModeIsLocalOnly:
    async def test_mock_mode_unreachable_under_production(self, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "production")
        _clear_s3_env(monkeypatch)

        with pytest.raises(storage_service.StorageUnavailableError):
            storage_service.get_s3_client()
        with pytest.raises(storage_service.StorageUnavailableError):
            await storage_service.upload_file_to_s3(
                b"hello", "c.txt", "org", "text/plain"
            )

    async def test_staging_refuses_mock_mode(self, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "staging")
        _clear_s3_env(monkeypatch)

        with pytest.raises(storage_service.StorageUnavailableError):
            storage_service.get_s3_client()

    def test_mock_mode_remains_available_in_local_development(self, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "development")
        _clear_s3_env(monkeypatch)

        assert storage_service.get_s3_client() is None
        storage_service.validate_storage_config()


class TestProductionStartupRefusesIncompleteStorage:
    @staticmethod
    def _import_server(environment):
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in S3_VARS and k != "ENVIRONMENT"
        }
        env["ENVIRONMENT"] = environment
        env["CORS_ORIGINS"] = "https://app.lexisense.test"
        env["JWT_SECRET"] = "test-secret-do-not-use-in-production-32"
        env["DATABASE_URL"] = "mongodb://localhost:27017/lexisense"
        return subprocess.run(
            [sys.executable, "-c", "import server"],
            cwd=BACKEND,
            env=env,
            capture_output=True,
            text=True,
        )

    @pytest.mark.parametrize("environment", ["production", "staging"])
    def test_incomplete_s3_config_refuses_startup(self, environment):
        out = self._import_server(environment)
        combined = out.stdout + out.stderr
        assert out.returncode != 0
        assert "Durable file storage is not configured" in combined
        assert "AWS_S3_BUCKET" in combined
        assert "ModuleNotFoundError" not in combined

    def test_complete_s3_config_allows_startup_validation(self, monkeypatch):
        monkeypatch.setenv("ENVIRONMENT", "production")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-key")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")
        monkeypatch.setenv("AWS_S3_BUCKET", "test-bucket")

        storage_service.validate_storage_config()
