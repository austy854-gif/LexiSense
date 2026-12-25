"""The webhook handlers must work with the objects the Stripe SDK really builds.

Other billing tests hand the handlers plain dicts, so an SDK upgrade that stops
its objects behaving like dicts would pass them and break every webhook.
"""

import hashlib
import hmac
import json
import time

import pytest
from fastapi import APIRouter

from routes import billing as billing_route
from tests.unit.conftest import API_PREFIX

SECRET = "whsec_test_secret"


@pytest.fixture
def webhook(app, db, monkeypatch):
    monkeypatch.setattr(billing_route, "db", db)
    monkeypatch.setattr(billing_route, "stripe_api_key", "sk_test_x")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("STRIPE_PRICE_TEAM_MONTHLY", "price_team_monthly")
    api = APIRouter(prefix=API_PREFIX)
    api.include_router(billing_route.router)
    app.include_router(api)


def _signed(event):
    payload = json.dumps(event)
    stamp = int(time.time())
    digest = hmac.new(
        SECRET.encode(), f"{stamp}.{payload}".encode(), hashlib.sha256
    ).hexdigest()
    return payload, {"stripe-signature": f"t={stamp},v1={digest}"}


async def test_a_signed_subscription_event_updates_billing(webhook, client, db):
    await db.organization_billing.insert_one(
        {"id": "b1", "organizationId": "org-a", "stripeCustomerId": "cus_1"}
    )
    payload, headers = _signed(
        {
            "id": "evt_1",
            "object": "event",
            "type": "customer.subscription.updated",
            "created": int(time.time()),
            "data": {
                "object": {
                    "id": "sub_1",
                    "object": "subscription",
                    "customer": "cus_1",
                    "status": "active",
                    "metadata": {"organizationId": "org-a"},
                    "items": {"object": "list", "data": [{"price": {"id": "price_team_monthly"}}]},
                }
            },
        }
    )

    response = await client.post(
        f"{API_PREFIX}/billing/webhook", content=payload, headers=headers
    )

    assert response.status_code == 200
    billing = await db.organization_billing.find_one({"organizationId": "org-a"})
    assert billing["stripeSubscriptionId"] == "sub_1"
    assert billing["subscriptionStatus"] == "active"
