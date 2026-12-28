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


async def test_competing_counterparts(postgres_sessions, session, test_workspace, test_account, test_user):
    from app.models.account import Account
    from app.models.transaction import Transaction
    from app.schemas.transaction import TransactionCreate
    from app.services import transaction_service

    ws = test_workspace.id
    destination = Account(workspace_id=ws, user_id=test_user.id, name="Destination",
                          type="savings", currency=test_account.currency, balance=0)
    session.add(destination)
    await session.commit()
    anchor = await transaction_service.create_transaction(
        session, ws, test_user.id, TransactionCreate.model_validate(dict(
            account_id=test_account.id, description="Anchor", type="debit", date="2026-01-02",
            amount="9.00", external_id="out")))
    await session.commit()

    async def pair(ref):
        async with postgres_sessions() as db:
            try:
                await transaction_service.create_transfer_counterpart(
                    db, ws, test_user.id, anchor.id, destination.id, counterpart_external_id=ref)
            except ValueError as exc:
                assert "already part" in str(exc)
                return None
            return ref

    results = await asyncio.gather(pair("first"), pair("second"))
    assert results.count(None) == 1
    assert await session.scalar(select(func.count()).select_from(Transaction)) == 2
    refs = set(await session.scalars(select(Transaction.external_id)))
    assert refs == {"out", next(ref for ref in results if ref)}
