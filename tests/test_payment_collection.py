"""Exercise real billing routes with a mocked PayPal transport and disposable data."""
from uuid import uuid4

import pytest

import credit_wallet as billing
from test_credit_wallet import balance, client, notification_headers


@pytest.mark.parametrize("pack,cents,credit_count", [
    ("regular", 2000, 5), ("frequent", 7000, 20), ("bulk", 15000, 50),
])
@pytest.mark.parametrize("method", ["paypal_link", "apple_pay", "google_pay"])
def test_current_pack_collection_grants_exact_credits_once_and_refunds_once(
    client, monkeypatch, pack, cents, credit_count, method,
):
    monkeypatch.setenv("PAYPAL_APPLE_PAY_ENABLED", "1")
    monkeypatch.setenv("PAYPAL_GOOGLE_PAY_MERCHANT_ID", "test-google-merchant")
    amount = {"currency_code": "USD", "value": f"{cents / 100:.2f}"}
    resource_id = "PLB-COLLECTION" if method == "paypal_link" else "ORDERCOLLECT01"
    payment_id = "PAYMENTCOLLECT01"
    calls = []
    checkout_id = None

    def order(status):
        unit = {
            "custom_id": checkout_id, "payee": {"merchant_id": "MERCHANT"},
            "amount": amount,
        }
        if status == "COMPLETED":
            unit["payments"] = {"captures": [{
                "id": payment_id, "status": "COMPLETED", "amount": amount,
            }]}
        return {"id": resource_id, "status": status, "purchase_units": [unit]}

    def provider(verb, path, **kwargs):
        calls.append((verb, path, kwargs))
        if path == "/v1/notifications/verify-webhook-signature":
            return {"verification_status": "SUCCESS"}
        if path == "/v1/checkout/payment-resources":
            assert verb == "POST"
            line = kwargs["body"]["line_items"][0]
            assert line["unit_amount"] == amount
            assert line["name"] == f"LockX — {credit_count} verification credits"
            return {"id": resource_id, "links": [{
                "rel": "payment_link",
                "href": "https://www.sandbox.paypal.com/ncp/payment/" + resource_id,
            }]}
        if (verb, path) == ("POST", "/v2/checkout/orders"):
            assert kwargs["body"]["purchase_units"][0]["amount"] == amount
            assert kwargs["body"]["purchase_units"][0]["description"] == (
                f"LockX — {credit_count} verification credits"
            )
            return {"id": resource_id}
        if path == "/v2/checkout/orders/" + resource_id:
            assert verb == "GET"
            return order("APPROVED")
        if path == "/v2/checkout/orders/" + resource_id + "/capture":
            assert verb == "POST"
            return order("COMPLETED")
        pytest.fail(f"Unexpected provider request: {verb} {path}")

    monkeypatch.setattr(billing, "paypal_call", provider)
    headers = {"Authorization": "Bearer alice"}
    intent = {"pack_id": pack, "provider": method, "request_key": str(uuid4())}
    response = client.post("/api/v1/credits/checkouts", headers=headers, json=intent)
    assert response.status_code == 201, response.text
    checkout = response.json()
    checkout_id = checkout["id"]
    assert (checkout["amount_cents"], checkout["credits"]) == (cents, credit_count)
    again = client.post("/api/v1/credits/checkouts", headers=headers, json=intent)
    assert again.status_code == 201 and again.json()["id"] == checkout_id
    assert len(calls) == 1
    assert balance(client) == 0

    webhook = "/api/v1/credits/paypal/webhook"
    if method == "paypal_link":
        event = {"id": "COLLECTIONEVENT", "event_type":
                 "CHECKOUT.PAYMENT-RESOURCE.PAYMENT-COMPLETED", "resource": {
                     "payment_resource_id": resource_id,
                     "transaction_id": payment_id, "transaction_status": "COMPLETED",
                     "payee": {"merchant_id": "MERCHANT"}, "gross_amount": amount,
                 }}
        for _ in range(2):
            result = client.post(webhook, json=event, headers=notification_headers())
            assert result.status_code == 200, result.text
    else:
        for _ in range(2):
            result = client.post(
                f"/api/v1/credits/checkouts/{checkout_id}/capture", headers=headers,
                json={"order_id": resource_id},
            )
            assert result.status_code == 200, result.text
        assert sum(path.endswith("/capture") for _, path, _ in calls) == 1

    assert balance(client) == credit_count
    assert balance(client, "bob") == 0
    with billing.database() as db:
        payment = db.execute("SELECT * FROM credit_payments").fetchone()
        assert (payment["amount_cents"], payment["credits"]) == (cents, credit_count)
        assert db.execute("SELECT count(*) FROM credit_payments").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM credit_ledger WHERE delta>0").fetchone()[0] == 1

    refund = {"id": "REFUNDEVENT", "event_type": "PAYMENT.CAPTURE.REFUNDED",
              "resource": {"id": "REFUNDCOLLECT01", "amount": amount,
                           "supplementary_data": {"related_ids": {"capture_id": payment_id}}}}
    for _ in range(2):
        result = client.post(webhook, json=refund, headers=notification_headers())
        assert result.status_code == 200, result.text
    assert balance(client) == 0
    with billing.database() as db:
        payment = db.execute("SELECT * FROM credit_payments").fetchone()
        assert (payment["refunded_cents"], payment["reversed_credits"]) == (cents, credit_count)
        assert db.execute("SELECT sum(delta) FROM credit_ledger").fetchone()[0] == 0
