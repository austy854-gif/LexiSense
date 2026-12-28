"""Risk scoring end to end: uploads, versions, dashboards, PDF and backfill."""

import pytest
from pypdf import PdfReader
from io import BytesIO

from routes import analytics as analytics_route
from routes import contracts as contracts_route
from routes import dashboard as dashboard_route
from services.pdf_export_service import generate_contract_pdf
from tests.unit.conftest import API_PREFIX, auth_headers, make_contract, make_user
from utils.migrations import _m005_backfill_risk_assessment

RISKY = "Supplier's liability under this Agreement shall be unlimited."


@pytest.fixture
def admin(org_id):
    return make_user(org_id, role="admin")


@pytest.fixture
def pipeline(monkeypatch):
    """Upload pipeline without storage, quota or audit side effects."""

    async def _reserve(org_id):
        return True, ""

    async def _s3(content, filename, org_id, mime, extension=None):
        return f"{org_id}/{filename}"

    async def _none(*args, **kwargs):
        return None

    monkeypatch.setattr(contracts_route, "reserve_trial_upload_atomic", _reserve)
    monkeypatch.setattr(contracts_route, "upload_file_to_s3", _s3)
    monkeypatch.setattr(contracts_route, "log_action", _none)

    def set_ai(result):
        async def _analyze(text):
            return result

        monkeypatch.setattr(contracts_route, "analyze_contract", _analyze)

    return set_ai


async def _upload(client, user, text=RISKY):
    response = await client.post(
        f"{API_PREFIX}/contracts",
        headers=auth_headers(user),
        files={"file": ("msa.txt", text.encode(), "text/plain")},
        data={"title": "MSA", "contractType": "General"},
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    "ai", [{"summary": "ok", "riskLevel": "low", "dates": {}}, None]
)
async def test_upload_flags_clauses_with_or_without_the_ai(
    client, db, pipeline, admin, ai
):
    pipeline(ai)
    body = await _upload(client, admin)
    assert body["riskLevel"] == "critical"
    assert body["riskAssessment"]["flags"][0]["excerpt"] == RISKY
    stored = await db.contracts.find_one({"id": body["id"]})
    assert stored["riskLevel"] == "critical"
    assert stored["riskAssessment"] == body["riskAssessment"]
    fetched = await client.get(
        f"{API_PREFIX}/contracts/{body['id']}", headers=auth_headers(admin)
    )
    assert fetched.json()["riskAssessment"] == body["riskAssessment"]


async def test_unchecked_ai_clauses_are_not_stored_or_returned(
    client, db, pipeline, admin
):
    invented = {
        "category": "uncapped_liability",
        "quote": "The Supplier forfeits its entire business to the Customer",
        "severity": "critical",
    }
    pipeline(
        {
            "summary": "ok",
            "riskLevel": "low",
            "dates": {},
            "highLiabilityClauses": [invented],
        }
    )
    body = await _upload(client, admin, "The Studio delivers design work each month.")
    assert body["riskAssessment"]["flags"] == []
    assert "highLiabilityClauses" not in body["aiAnalysis"]
    stored = await db.contracts.find_one({"id": body["id"]})
    assert "highLiabilityClauses" not in stored["aiAnalysis"]


async def test_unreviewed_contract_without_flags_is_not_called_low(
    client, pipeline, admin
):
    pipeline(None)
    body = await _upload(client, admin, "The Studio delivers design work each month.")
    assert body["riskLevel"] is None


async def test_a_scanner_failure_never_fails_the_upload(
    client, pipeline, admin, monkeypatch
):
    pipeline({"summary": "ok", "riskLevel": "high", "dates": {}})

    def _boom(*args):
        raise RuntimeError("scanner bug")

    monkeypatch.setattr(contracts_route, "assess_risk", _boom)
    body = await _upload(client, admin)
    assert body["riskLevel"] == "high"
    assert body["riskAssessment"] is None


async def test_bulk_upload_scores_every_file(client, db, pipeline, admin):
    pipeline(None)
    response = await client.post(
        f"{API_PREFIX}/contracts/bulk",
        headers=auth_headers(admin),
        files=[("files", (f"{i}.txt", RISKY.encode(), "text/plain")) for i in (1, 2)],
    )
    rows = response.json()["results"]["successful"]
    assert [(r["riskLevel"], r["flagCount"]) for r in rows] == [("critical", 1)] * 2
    assert await db.contracts.count_documents({"riskAssessment.level": "critical"}) == 2


async def test_list_filters_critical_and_sorts_by_severity(client, db, admin, org_id):
    for level, score in (("low", 10), ("critical", 90), ("medium", 35), ("high", 60)):
        await db.contracts.insert_one(
            make_contract(
                org_id,
                admin["id"],
                title=level,
                riskLevel=level,
                riskAssessment={"level": level, "score": score, "flags": []},
            )
        )
    # A level with no score (no stored text to scan) still ranks by its level.
    await db.contracts.insert_one(
        make_contract(org_id, admin["id"], title="high-unscored", riskLevel="high")
    )
    await db.contracts.insert_one(make_contract(org_id, admin["id"], title="none"))
    headers = auth_headers(admin)
    only = await client.get(
        f"{API_PREFIX}/contracts", params={"risk_level": "critical"}, headers=headers
    )
    assert [c["title"] for c in only.json()] == ["critical"]
    ranked = await client.get(
        f"{API_PREFIX}/contracts", params={"sort_by": "riskLevel"}, headers=headers
    )
    assert [c["title"] for c in ranked.json()] == [
        "critical",
        "high",
        "high-unscored",
        "medium",
        "low",
        "none",
    ]


async def test_restoring_an_old_version_rescores_it(client, db, pipeline, admin):
    pipeline(None)
    body = await _upload(client, admin)
    await db.contract_versions.insert_one(
        {
            "id": "v1",
            "contractId": body["id"],
            "version": 1,
            "title": "MSA",
            "contractType": "General",
            "status": "draft",
            "riskLevel": "low",
            "originalText": RISKY,
            "changedBy": admin["id"],
            "createdAt": "2026-01-01T00:00:00+00:00",
        }
    )
    response = await client.post(
        f"{API_PREFIX}/contracts/{body['id']}/restore/1", headers=auth_headers(admin)
    )
    assert response.status_code == 200, response.text
    stored = await db.contracts.find_one({"id": body["id"]})
    assert stored["riskLevel"] == "critical"
    assert stored["riskAssessment"]["flags"]


async def test_critical_contracts_count_as_high_risk(db, admin, org_id, monkeypatch):
    for level in ("critical", "high", "low"):
        await db.contracts.insert_one(
            make_contract(org_id, admin["id"], riskLevel=level)
        )
    user = {"sub": admin["id"], "organizationId": org_id, "role": "admin"}
    monkeypatch.setattr(dashboard_route, "db", db)
    monkeypatch.setattr(analytics_route, "db", db)
    stats = await dashboard_route.get_dashboard_stats(current_user=user)
    assert stats["overview"]["highRisk"] == 2
    overview = await analytics_route.get_analytics_overview(current_user=user)
    assert overview["riskDistribution"] == {
        "critical": 1,
        "high": 1,
        "medium": 0,
        "low": 1,
        "unassessed": 0,
    }


async def test_backfill_scores_old_contracts_once_and_never_lowers(db, admin, org_id):
    old = make_contract(org_id, admin["id"], originalText=RISKY, riskLevel="low")
    kept = make_contract(
        org_id, admin["id"], originalText="Plain services text.", riskLevel="high"
    )
    no_text = make_contract(org_id, admin["id"], riskLevel="medium")
    old.pop("riskAssessment")
    await db.contracts.insert_many([old, kept, no_text])
    await _m005_backfill_risk_assessment(db)
    levels = {c["id"]: c["riskLevel"] async for c in db.contracts.find({})}
    assert levels == {
        old["id"]: "critical",
        kept["id"]: "high",
        no_text["id"]: "medium",
    }
    assert await db.contracts.count_documents({"riskAssessment": None}) == 1


def test_pdf_lists_flagged_clauses_and_escapes_contract_text():
    from services.clause_risk import assess_risk

    risky = "Supplier's <b>liability</b> & cost shall be unlimited."
    contract = make_contract("o", "u", riskAssessment=assess_risk(risky))
    contract["riskLevel"] = "critical"
    pdf = PdfReader(BytesIO(generate_contract_pdf(contract)))
    text = " ".join(page.extract_text() for page in pdf.pages)
    assert "Flagged Clauses" in text and "CRITICAL" in text
    assert "<b>liability</b> & cost" in text
