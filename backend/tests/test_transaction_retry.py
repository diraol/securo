from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from sqlalchemy import select, update

from app.core.config import get_settings
from app.models.fx_rate import FxRate
from app.models.transaction import Transaction, TransactionCreateReceipt
from app.models.user import User
from app.models.workspace import WorkspaceMember
from app.services import transaction_retry, transaction_service, workspace_service


def _purchase(account_id):
    return {
        "description": "Shop",
        "amount": "4.80",
        "type": "debit",
        "date": "2026-01-01",
        "account_id": str(account_id),
    }


@pytest.mark.asyncio
async def test_invalid_or_repeated_key_rejected_before_create(client, auth_headers, test_account, session):
    purchase = _purchase(test_account.id)
    for keys in ([""], ["a b"], ["a\tb"], ["a,b"], ["a\x7f"], ["x" * 256], ["a", "b"], ["a", "a"]):
        response = await client.post(
            "/api/transactions",
            headers=[*auth_headers.items(), *(("Idempotency-Key", key) for key in keys)],
            json=purchase,
        )
        assert response.status_code == 422, response.text
    assert await session.scalar(select(Transaction.id)) is None
    assert await session.scalar(select(TransactionCreateReceipt)) is None
    response = await client.post(
        "/api/transactions", headers={**auth_headers, "Idempotency-Key": "-" * 255}, json=purchase
    )
    assert response.status_code == 201


@pytest.mark.asyncio
async def test_busy_key_exposes_retry_headers(client, auth_headers, test_account, monkeypatch):
    monkeypatch.setattr(transaction_retry, "claim", AsyncMock(side_effect=transaction_retry.KeyBusy))
    response = await client.post(
        "/api/transactions",
        headers={**auth_headers, "Idempotency-Key": "busy", "Origin": get_settings().frontend_url},
        json=_purchase(test_account.id),
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "idempotency_key_busy"
    assert response.headers["Retry-After"] == "1"
    exposed = response.headers["Access-Control-Expose-Headers"].lower()
    assert "idempotency-replayed" in exposed
    assert "retry-after" in exposed


@pytest.mark.asyncio
async def test_retry_contract(client, auth_headers, test_account, session):
    headers = {**auth_headers, "Idempotency-Key": "test-1"}
    url = "/api/transactions"
    data = _purchase(test_account.id)

    async def post(**changes):
        return await client.post(url, headers=headers, json={**data, **changes})

    first = await post()
    assert first.status_code == 201, first.text
    target = url + "/" + first.json()["id"]
    edit = await client.patch(target, headers=auth_headers, json={"description": "Edited"})
    assert edit.status_code == 200
    replay = await post(amount="4.8", is_paid=False, status="posted")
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


@pytest.mark.asyncio
async def test_replay_uses_current_editor_currency_and_rechecks_access(
    client, auth_headers, viewer_auth_headers, test_account, test_workspace, session
):
    headers = {**viewer_auth_headers, "Idempotency-Key": "shared"}
    purchase = _purchase(test_account.id)
    member = await session.scalar(select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == test_workspace.id, WorkspaceMember.role == "viewer"
    ))
    editor = await session.get(User, member.user_id)
    editor.preferences = {"currency_display": "EUR"}
    member.role = "editor"
    session.add_all([
        FxRate(base_currency="USD", quote_currency=currency, date=date(2026, 1, 1),
               rate=Decimal(rate), source="test")
        for currency, rate in [("BRL", "4"), ("EUR", "1")]
    ])
    await session.commit()
    first = await client.post(
        "/api/transactions", headers={**auth_headers, "Idempotency-Key": "shared"}, json=purchase
    )
    assert first.status_code == 201, first.text
    replay = await client.post("/api/transactions", headers=headers, json=purchase)
    assert replay.status_code == 200, replay.text
    assert first.json()["id"] == replay.json()["id"]
    assert Decimal(str(first.json()["amount_primary"])) == Decimal("4.80")
    assert Decimal(str(replay.json()["amount_primary"])) == Decimal("1.20")
    member.role = "viewer"
    await session.commit()
    for amount in ["4.80", "5.00"]:
        denied = await client.post("/api/transactions", headers=headers, json={**purchase, "amount": amount})
        assert denied.status_code == 403
    await session.delete(member)
    await session.commit()
    assert (await client.post("/api/transactions", headers=headers, json=purchase)).status_code == 404


@pytest.mark.asyncio
async def test_keys_are_independent_across_workspaces_and_optional(
    client, auth_headers, test_account, test_user, session
):
    headers = {**auth_headers, "Idempotency-Key": "same"}
    purchase = _purchase(test_account.id)
    first = await client.post("/api/transactions", headers=headers, json=purchase)
    assert first.status_code == 201
    other = await workspace_service.create_workspace(session, creator=test_user, name="Other")
    other_headers = {**headers, "X-Workspace-Id": str(other.id)}
    denied = await client.post("/api/transactions", headers=other_headers, json=purchase)
    assert denied.status_code == 400
    account = await client.post("/api/accounts", headers=other_headers, json={
        "name": "Other", "type": "checking", "balance": 0, "currency": "BRL"
    })
    assert account.status_code == 201, account.text
    second = await client.post(
        "/api/transactions", headers=other_headers, json=_purchase(account.json()["id"])
    )
    assert second.status_code == 201, second.text
    assert second.json()["id"] != first.json()["id"]
    for extra in [{}, {}, {"Idempotency-Key": "different"}]:
        response = await client.post("/api/transactions", headers={**auth_headers, **extra}, json=purchase)
        assert response.status_code == 201


@pytest.mark.asyncio
async def test_lost_response_and_rollback(client, auth_headers, test_account, session, monkeypatch):
    purchase = _purchase(test_account.id)
    headers = {**auth_headers, "Idempotency-Key": "retry"}
    match = AsyncMock(side_effect=ValueError("failed before commit"))
    monkeypatch.setattr(transaction_service.reconciliation_service, "match_incoming", match)
    failed = await client.post("/api/transactions", headers=headers, json=purchase)
    assert failed.status_code == 400
    assert await session.scalar(select(Transaction.id)) is None
    assert await session.scalar(select(TransactionCreateReceipt)) is None
    match.side_effect = None
    original = transaction_service.get_transaction
    monkeypatch.setattr(transaction_service, "get_transaction", AsyncMock(side_effect=RuntimeError("lost")))
    with pytest.raises(RuntimeError, match="lost"):
        await client.post("/api/transactions", headers=headers, json=purchase)
    monkeypatch.setattr(transaction_service, "get_transaction", original)
    replay = await client.post("/api/transactions", headers=headers, json=purchase)
    assert replay.status_code == 200
    assert replay.json()["id"] == str(await session.scalar(select(Transaction.id)))
    assert match.await_count == 2


@pytest.mark.asyncio
async def test_expiry_and_restore(client, auth_headers, test_account, session):
    purchase = _purchase(test_account.id)
    headers = {**auth_headers, "Idempotency-Key": "kept"}
    assert (await client.post("/api/transactions", headers=headers, json=purchase)).status_code == 201
    expired = {**headers, "Idempotency-Key": "expired"}
    assert (await client.post("/api/transactions", headers=expired, json=purchase)).status_code == 201
    receipt = await session.scalar(select(TransactionCreateReceipt).order_by(
        TransactionCreateReceipt.expires_at.desc()
    ))
    receipt.expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
    await session.commit()
    await transaction_retry.purge_expired(session)
    assert len((await session.scalars(select(TransactionCreateReceipt))).all()) == 1

    for content, expected in [("configuration", 200), ("data", 201)]:
        archive = await client.get(f"/api/export/backup?content={content}", headers=auth_headers)
        assert archive.status_code == 200, archive.text
        with ZipFile(BytesIO(archive.content)) as backup:
            assert "transaction_create_receipts.json" not in backup.namelist()
        restored = await client.post(
            "/api/backups/restore-upload",
            files={"file": ("backup.zip", archive.content, "application/zip")},
            data={"mode": "current_workspace", "content": content, "confirmation": "RESTORE"},
            headers=auth_headers,
        )
        assert restored.status_code == 200, restored.text
        assert (await client.post("/api/transactions", headers=headers, json=purchase)).status_code == expected
