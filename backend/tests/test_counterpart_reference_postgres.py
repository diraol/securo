import asyncio

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.models.account import Account
from app.models.account_connection_link import AccountConnectionLink
from app.models.transaction import Transaction
from app.schemas.transaction import TransactionCreate
from app.services import transaction_service

pytestmark = pytest.mark.asyncio


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test gets a new schema."""


@pytest.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
async def transfer_setup(session, test_workspace, test_account, test_user):
    ws = test_workspace.id
    destination = Account(
        workspace_id=ws, user_id=test_user.id, name="Destination",
        type="savings", currency=test_account.currency, balance=0,
    )
    session.add(destination)
    await session.commit()
    anchor = await transaction_service.create_transaction(
        session, ws, test_user.id,
        TransactionCreate.model_validate({
            "account_id": test_account.id, "description": "Anchor", "type": "debit",
            "date": "2026-01-02", "amount": "9.00", "external_id": "out",
        }),
    )
    await session.commit()

    return ws, test_user.id, anchor.id, destination.id


async def test_competing_counterparts(postgres_sessions, session, transfer_setup):
    async def pair(ref):
        async with postgres_sessions() as db:
            try:
                await transaction_service.create_transfer_counterpart(
                    db, *transfer_setup, counterpart_external_id=ref)
            except ValueError as exc:
                assert "already part" in str(exc)
                return None
            return ref

    results = await asyncio.gather(pair("first"), pair("second"))
    assert results.count(None) == 1
    assert await session.scalar(select(func.count()).select_from(Transaction)) == 2
    refs = set(await session.scalars(select(Transaction.external_id)))
    assert refs == {"out", next(ref for ref in results if ref)}


@pytest.mark.parametrize("attachment", ["direct", "new_link", "confirm"])
async def test_feed_attachment_race(postgres_sessions, session, transfer_setup, test_connection, attachment):
    ws, _, anchor_id, destination_id = transfer_setup
    link = AccountConnectionLink(
        workspace_id=ws, account_id=destination_id,
        connection_id=test_connection.id, external_id="feed", status="pending",
    )
    if attachment == "confirm":
        session.add(link)
        await session.commit()
        link.status = "active"
    elif attachment == "new_link":
        link.status = "active"
        session.add(link)
    else:
        account = await session.get(Account, destination_id)
        account.connection_id = test_connection.id
    await session.flush()

    # Keep the attachment uncommitted. The counterpart must wait, then
    # observe the committed feed rather than relying on a stale snapshot.
    async with postgres_sessions() as db:
        await db.execute(text("SET LOCAL lock_timeout = '250ms'"))
        with pytest.raises(DBAPIError) as exc:
            await transaction_service.create_transfer_counterpart(
                db, *transfer_setup, counterpart_external_id="incoming"
            )
        assert getattr(exc.value.orig, "sqlstate", None) == "55P03"
        await db.rollback()

    await session.commit()
    async with postgres_sessions() as db:
        with pytest.raises(ValueError, match="manual destination"):
            await transaction_service.create_transfer_counterpart(
                db, *transfer_setup, counterpart_external_id="incoming"
            )
    assert await session.scalar(select(func.count()).select_from(Transaction)) == 1
    assert await session.scalar(
        select(Transaction.transfer_pair_id).where(Transaction.id == anchor_id)
    ) is None
