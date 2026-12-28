from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from app.models.transaction import TransactionCreateReceipt


@pytest.mark.asyncio
async def test_retry_contract(client, auth_headers, test_account, session):
    headers = {**auth_headers, "Idempotency-Key": "test-1"}
    url = "/api/transactions"
    data = dict(description="Shop", amount="4.80", type="debit", date="2026-01-01",
                account_id=str(test_account.id))

    async def post(**changes):
        return await client.post(url, headers=headers, json={**data, **changes})

    first = await post()
    assert first.status_code == 201, first.text
    target = url + "/" + first.json()["id"]
    edit = await client.patch(target, headers=auth_headers, json={"description": "Edited"})
    assert edit.status_code == 200
    replay = await post(amount="4.8")
    assert replay.status_code == 200
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json()["id"] == first.json()["id"]
    assert replay.json()["description"] == "Edited"
    assert (await post(amount=6)).status_code == 409
    assert (await client.delete(target, headers=auth_headers)).is_success
    assert (await post()).status_code == 410
    await session.execute(update(TransactionCreateReceipt).values(
        expires_at=datetime.now(timezone.utc) - timedelta(days=1)))
    await session.commit()
    assert (await post()).status_code == 201
