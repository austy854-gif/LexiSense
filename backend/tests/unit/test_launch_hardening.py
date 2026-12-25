"""Regressions for the launch-readiness audit."""

import pytest
from fastapi import APIRouter

from routes import alerts as alerts_route
from routes import notifications as notifications_route
from routes import templates as templates_route
from services.email_service import get_email_template
from tests.unit.conftest import API_PREFIX, auth_headers, make_contract, make_user
from utils.database import apply_indexes

ORG = "org-alpha"


async def _writable(org_id):
    return None


@pytest.fixture
def admin():
    return make_user(ORG, role="admin", user_id="user-admin")


@pytest.fixture
def mounted(app, db, monkeypatch):
    modules = (alerts_route, notifications_route, templates_route)
    api = APIRouter(prefix=API_PREFIX)
    for module in modules:
        monkeypatch.setattr(module, "db", db)
        if hasattr(module, "assert_org_writable"):
            monkeypatch.setattr(module, "assert_org_writable", _writable)
        api.include_router(module.router)
    app.include_router(api)
    return app


async def test_custom_alert_days_are_saved(mounted, client, db, admin):
    response = await client.put(
        f"{API_PREFIX}/alerts/settings",
        json={"alertDays": [3, 60, 3], "emailEnabled": False},
        headers=auth_headers(admin),
    )

    assert response.status_code == 200
    saved = await db.alert_settings.find_one({"organizationId": ORG})
    assert saved["alertDays"] == [60, 3]
    assert saved["emailEnabled"] is False


@pytest.mark.parametrize("days", [[], [0], [366], list(range(1, 12))])
async def test_out_of_range_alert_days_are_rejected(mounted, client, admin, days):
    response = await client.put(
        f"{API_PREFIX}/alerts/settings",
        json={"alertDays": days},
        headers=auth_headers(admin),
    )

    assert response.status_code == 422


@pytest.mark.parametrize("search", ["(", "(a+)+$", "["])
async def test_template_search_is_literal(mounted, client, db, admin, search):
    await db.templates.insert_one(
        {
            "id": "t1",
            "organizationId": ORG,
            "name": f"Lease {search}",
            "description": "",
            "contractType": "Lease",
            "content": "x",
            "fields": [],
            "tags": [],
            "isPublic": False,
            "createdBy": "system",
            "createdAt": "2026-01-01",
        }
    )

    response = await client.get(
        f"{API_PREFIX}/templates",
        params={"search": search},
        headers=auth_headers(admin),
    )

    assert response.status_code == 200
    assert [t["id"] for t in response.json()] == ["t1"]


async def test_notifications_stay_inside_the_current_org(mounted, client, db, admin):
    for org in (ORG, "org-previous"):
        await db.notifications.insert_one(
            {
                "id": f"n-{org}",
                "organizationId": org,
                "userId": admin["id"],
                "type": "workflow_submitted",
                "title": "t",
                "message": "m",
                "isRead": False,
                "createdAt": "2026-01-01",
            }
        )

    listed = await client.get(
        f"{API_PREFIX}/notifications",
        params={"limit": 10_000},
        headers=auth_headers(admin),
    )
    unread = await client.get(
        f"{API_PREFIX}/notifications/unread-count", headers=auth_headers(admin)
    )

    assert [n["id"] for n in listed.json()] == [f"n-{ORG}"]
    assert unread.json() == {"count": 1}


async def test_deleting_a_contract_removes_its_versions(app, client, db, admin):
    contract = make_contract(ORG, admin["id"], contract_id="c-del")
    await db.organization_billing.insert_one(
        {"organizationId": ORG, "plan": "team", "subscriptionStatus": "active"}
    )
    await db.contracts.insert_one(contract)
    await db.contract_versions.insert_one(
        {"id": "v1", "contractId": "c-del", "originalText": "confidential"}
    )

    response = await client.delete(
        f"{API_PREFIX}/contracts/c-del", headers=auth_headers(admin)
    )

    assert response.status_code == 200
    assert await db.contract_versions.count_documents({}) == 0


async def test_revoked_token_index_is_created_with_a_ttl(db):
    await apply_indexes(db)

    indexes = await db.revoked_tokens.index_information()
    assert indexes["ttl_revoked_exp"]["expireAfterSeconds"] == 0


def test_expiration_email_escapes_contract_fields():
    payload = '<a href="https://evil.example">Pay now</a>'

    subject, html = get_email_template(
        "expiration_alert",
        {
            "contract_title": f"{payload}\r\nBcc: x",
            "counterparty": payload,
            "days_remaining": 5,
        },
    )

    assert "<a href=\"https://evil.example\">" not in html
    assert "&lt;a href=" in html
    assert "\n" not in subject and "\r" not in subject


@pytest.mark.parametrize(
    "body",
    [{"title": "x" * 201}, {"tags": ["x" * 51]}, {"tags": ["a"] * 21}],
)
async def test_oversized_contract_metadata_is_rejected(app, client, db, admin, body):
    await db.contracts.insert_one(make_contract(ORG, admin["id"], contract_id="c-big"))

    response = await client.patch(
        f"{API_PREFIX}/contracts/c-big", json=body, headers=auth_headers(admin)
    )

    assert response.status_code == 422
