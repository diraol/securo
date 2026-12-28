import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from app.models.transaction import Transaction, TransactionCreateReceipt
from app.models.user import User
from app.models.workspace import WorkspaceMember
from app.schemas.transaction import TransactionCreate
from app.services import transaction_retry, transaction_service

pytestmark = pytest.mark.asyncio


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test gets a new schema."""


@pytest.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


async def test_concurrent_create(postgres_sessions, test_workspace, test_account, test_user, session, monkeypatch):
    data = TransactionCreate.model_validate(dict(account_id=test_account.id, amount="13.00",
        description="One", date="2026-01-02", type="credit"))
    ws = test_workspace.id
    editor = User(email="editor@example.com", hashed_password=test_user.hashed_password)
    session.add(editor)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=ws, user_id=editor.id, role="editor"))
    await session.commit()
    match = AsyncMock(wraps=transaction_service.reconciliation_service.match_incoming)
    monkeypatch.setattr(transaction_service.reconciliation_service, "match_incoming", match)

    async def create(user_id):
        async with postgres_sessions() as db:
            receipt = await transaction_retry.claim(db, ws, "one", data)
            if receipt.transaction_id is not None:
                return receipt.transaction_id
            tx = await transaction_service.create_transaction(db, ws, user_id, data, receipt=receipt)
            return tx.id

    async with postgres_sessions() as db:
        await transaction_retry.claim(db, ws, "one", data)
        with pytest.raises(transaction_retry.KeyBusy):
            await create(editor.id)
        await db.rollback()
    left, right = await asyncio.gather(create(test_user.id), create(editor.id))
    assert left == right
    match.assert_awaited_once()
    async with postgres_sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Transaction)) == 1
        assert await db.scalar(select(func.count()).select_from(TransactionCreateReceipt)) == 1
