import asyncio

import pytest
from sqlalchemy import func, select, text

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

    # The counterpart must fail fast while the attachment is in flight.
    async with postgres_sessions() as db:
        await db.execute(text("SET LOCAL lock_timeout = '2s'"))
        with pytest.raises(transaction_service.CounterpartDestinationBusy):
            await transaction_service.create_transfer_counterpart(
                db, *transfer_setup, counterpart_external_id="incoming"
            )
        assert not db.in_transaction()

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


async def test_preloaded_anchor_sees_committed_pair(postgres_sessions, session, transfer_setup):
    ws, _, anchor_id, _ = transfer_setup
    anchor = await transaction_service.get_transaction(session, anchor_id, ws)
    assert anchor is not None and anchor.transfer_pair_id is None
    async with postgres_sessions() as db:
        _, credit = await transaction_service.create_transfer_counterpart(
            db, *transfer_setup, counterpart_external_id="incoming"
        )
    with pytest.raises(ValueError, match="already part"):
        await transaction_service.create_transfer_counterpart(
            session, *transfer_setup, counterpart_external_id="retry"
        )
    assert anchor.transfer_pair_id == credit.transfer_pair_id
    assert await session.scalar(select(func.count()).select_from(Transaction)) == 2


async def test_destination_fk_lock_releases_anchor(postgres_sessions, session, transfer_setup):
    ws, user_id, anchor_id, destination_id = transfer_setup
    anchor = await session.get(Transaction, anchor_id)
    assert anchor is not None
    # Pause an ordinary create after its insert and before transfer detection.
    session.add(Transaction(
        workspace_id=ws, user_id=user_id, account_id=destination_id,
        description="Incoming", type="credit", source="manual",
        amount=anchor.amount, currency=anchor.currency, date=anchor.date, effective_date=anchor.date,
    ))
    await session.flush()
    async with postgres_sessions() as db:
        await db.execute(text("SET LOCAL lock_timeout = '2s'"))
        with pytest.raises(transaction_service.CounterpartDestinationBusy):
            await transaction_service.create_transfer_counterpart(
                db, *transfer_setup, counterpart_external_id="incoming"
            )
        # The caller can now lock the anchor without waiting for a retry.
        await session.execute(
            select(Transaction.id).where(Transaction.id == anchor_id).with_for_update(nowait=True)
        )
        assert not db.in_transaction()
    await session.rollback()
    assert await session.scalar(select(func.count()).select_from(Transaction)) == 1


async def test_reciprocal_counterparts(postgres_sessions, session, transfer_setup, test_account):
    ws, user_id, anchor_id, destination_id = transfer_setup
    test_account.connection_id = None
    test_account.workspace_id = ws
    other = await transaction_service.create_transaction(
        session, ws, user_id,
        TransactionCreate.model_validate({
            "account_id": destination_id, "description": "Other", "type": "debit",
            "date": "2026-01-03", "amount": "19.00", "external_id": "other",
        }),
    )

    async def pair(tx_id, account_id, ref):
        async with postgres_sessions() as db:
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            await transaction_service.create_transfer_counterpart(
                db, ws, user_id, tx_id, account_id, counterpart_external_id=ref
            )

    await asyncio.gather(
        pair(anchor_id, destination_id, "first"),
        pair(other.id, test_account.id, "second"),
    )
    rows = (await session.execute(
        select(Transaction.external_id, Transaction.transfer_pair_id)
    )).all()
    ids = dict(rows)
    assert ids["out"] == ids["first"]
    assert ids["other"] == ids["second"]
    assert ids["first"] != ids["second"]
