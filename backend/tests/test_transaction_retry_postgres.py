import asyncio

import pytest
from sqlalchemy import func, select

pytestmark = pytest.mark.asyncio


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test gets a new schema."""


@pytest.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


async def test_concurrent_create(postgres_sessions, test_workspace, test_account, test_user):
    from app.models.transaction import Transaction
    from app.schemas.transaction import TransactionCreate
    from app.services import transaction_retry, transaction_service

    data = TransactionCreate.model_validate(dict(account_id=test_account.id, amount="13.00",
        description="One", date="2026-01-02", type="credit"))
    ws = test_workspace.id

    async def create():
        async with postgres_sessions() as db:
            receipt = await transaction_retry.claim(db, ws, "one", data)
            if receipt.transaction_id is not None:
                return receipt.transaction_id
            tx = await transaction_service.create_transaction(db, ws, test_user.id, data, receipt=receipt)
            return tx.id

    async with postgres_sessions() as db:
        await transaction_retry.claim(db, ws, "one", data)
        with pytest.raises(transaction_retry.KeyBusy):
            await create()
        await db.rollback()
    left, right = await asyncio.gather(create(), create())
    assert left == right
    async with postgres_sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Transaction)) == 1
