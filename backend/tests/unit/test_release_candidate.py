"""Regression tests for launch candidate fixes."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from routes import contracts
from services import ai_service, malware_scan
from utils import auth
from utils.billing_access import upload_gate


@pytest.mark.asyncio
async def test_scan_required_and_fail_closed(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("CLAMAV_HOST", raising=False)
    with pytest.raises(malware_scan.ScannerUnavailable):
        await malware_scan.scan_upload(b"contract")
    assert not await malware_scan.scanner_ready()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,error",
    [
        (b"stream: OK\x00", None),
        (b"stream: Test FOUND\x00", malware_scan.MalwareDetected),
        (b"stream: Size limit exceeded ERROR\x00", malware_scan.ScannerUnavailable),
        (b"unexpected\x00", malware_scan.ScannerUnavailable),
    ],
)
async def test_scanner_verdict(monkeypatch, reply, error):
    monkeypatch.setenv("CLAMAV_HOST", "scanner.internal")
    exchange = AsyncMock(return_value=reply)
    monkeypatch.setattr(malware_scan, "_exchange", exchange)
    if error:
        with pytest.raises(error):
            await malware_scan.scan_upload(b"test")
    else:
        await malware_scan.scan_upload(b"test")
    exchange.assert_awaited_once_with(b"zINSTREAM\x00", b"test")


@pytest.mark.asyncio
async def test_malware_stops_before_parsing(monkeypatch):
    scan = AsyncMock(side_effect=malware_scan.MalwareDetected())
    parse = AsyncMock()
    monkeypatch.setattr(malware_scan, "scan_upload", scan)
    monkeypatch.setattr(contracts, "extract_text_from_file", parse)
    with pytest.raises(HTTPException) as error:
        await contracts._read_contract_file("contract.txt", b"test")
    assert error.value.status_code == 400
    parse.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_ai_chunk_does_not_claim_full_coverage(monkeypatch):
    monkeypatch.setattr(ai_service, "OPENAI_API_KEY", "test")
    monkeypatch.setenv("AI_ANALYSIS_MAX_CHUNKS", "8")
    monkeypatch.setattr(
        ai_service,
        "_analyze_chunk",
        AsyncMock(side_effect=[{"summary": "ok"}, {"error": "bad"}]),
    )
    result = await ai_service.analyze_contract("a" * 10000)
    assert result["coverage"] == {
        "totalCharacters": 10000,
        "analyzedCharacters": 8000,
        "chunksAnalyzed": 1,
        "partial": True,
    }
    assert result["coverageNote"]


def test_missing_grace_timestamp_does_not_reset_grace():
    assert (
        upload_gate(
            {"subscriptionTier": "team", "billingStatus": "past_due"},
            datetime.now(timezone.utc),
        )
        == "readonly"
    )


@pytest.mark.asyncio
async def test_production_never_uses_token_only_auth(monkeypatch):
    from fastapi.security import HTTPAuthorizationCredentials

    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setattr(auth, "_users_collection", None)
    monkeypatch.setattr(
        auth, "decode_token", lambda token: {"sub": "user", "role": "admin"}
    )
    with pytest.raises(HTTPException) as error:
        await auth._authenticate(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials="test")
        )
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_scanner_stream_wire_protocol(monkeypatch):
    import asyncio
    import struct

    payload = b"contract" * 10000
    received = bytearray()

    async def handle(reader, writer):
        try:
            assert await reader.readuntil(b"\x00") == b"zINSTREAM\x00"
            while True:
                size = struct.unpack("!I", await reader.readexactly(4))[0]
                if size == 0:
                    break
                received.extend(await reader.readexactly(size))
            writer.write(b"stream: OK\x00")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        monkeypatch.setenv("CLAMAV_HOST", "127.0.0.1")
        monkeypatch.setenv("CLAMAV_PORT", str(server.sockets[0].getsockname()[1]))
        await malware_scan.scan_upload(payload)
    assert received == payload
