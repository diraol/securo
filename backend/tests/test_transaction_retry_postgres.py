import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, text

from app.models.transaction import Transaction, TransactionCreateReceipt
from app.models.user import User
from app.models.workspace import WorkspaceMember
from app.schemas.backup import BackupContent, BackupRestoreMode
from app.schemas.transaction import TransactionCreate
from app.services import backup_service, transaction_retry, transaction_service, workspace_service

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
def purchase(test_account):
    return TransactionCreate.model_validate({
        "account_id": test_account.id, "amount": "13.00",
        "description": "One", "date": "2026-01-02", "type": "credit",
    })


async def test_concurrent_create(postgres_sessions, test_workspace, test_user, session, monkeypatch, purchase):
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
            receipt = await transaction_retry.claim(db, ws, "one", purchase)
            if receipt.transaction_id is not None:
                return receipt.transaction_id
            tx = await transaction_service.create_transaction(db, ws, user_id, purchase, receipt=receipt)
            return tx.id

    async with postgres_sessions() as db:
        await transaction_retry.claim(db, ws, "one", purchase)
        async with postgres_sessions() as other:
            await transaction_retry.claim(other, ws, "two", purchase)
        with pytest.raises(transaction_retry.KeyBusy):
            await create(editor.id)
        await db.rollback()
    left, right = await asyncio.gather(create(test_user.id), create(editor.id))
    assert left == right
    match.assert_awaited_once()
    async with postgres_sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Transaction)) == 1
        assert await db.scalar(select(func.count()).select_from(TransactionCreateReceipt)) == 1


async def _restore(session, archive, workspace, user):
    await backup_service.restore_backup_bytes(
        session, data=archive, target_user_id=user.id, current_workspace=workspace,
        content=BackupContent.data, mode=BackupRestoreMode.current_workspace, confirmation="RESTORE",
    )


async def test_restore_waits_for_keyed_create(postgres_sessions, session, test_workspace, test_user, purchase):
    archive = await backup_service.build_backup_zip(session, test_workspace, content=BackupContent.data)
    ws = test_workspace.id
    async with postgres_sessions() as writer:
        receipt = await transaction_retry.claim(writer, ws, "one", purchase)
        pid = await session.scalar(select(func.pg_backend_pid()))
        restoring = asyncio.create_task(_restore(session, archive, test_workspace, test_user))
        try:
            # Wait for a real blocked lock, not an arbitrary delay. The writer
            # commits before the restore can clear either table.
            async with asyncio.timeout(5):
                while not await writer.scalar(text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = :pid "
                    "AND locktype = 'advisory' AND NOT granted)"
                ), {"pid": pid}):
                    await asyncio.sleep(0.01)
            await transaction_service.create_transaction(writer, ws, test_user.id, purchase, receipt=receipt)
        finally:
            await writer.rollback()
            await asyncio.wait_for(restoring, timeout=5)
    assert await session.scalar(select(Transaction.id)) is None
    assert await session.scalar(select(TransactionCreateReceipt)) is None


async def test_keyed_create_waits_for_restore(
    postgres_sessions, session, test_workspace, test_user, purchase, monkeypatch
):
    other = await workspace_service.create_workspace(session, creator=test_user, name="Other")
    archive = await backup_service.build_backup_zip(session, test_workspace, content=BackupContent.data)
    ws = test_workspace.id
    clearing = asyncio.Event()
    release = asyncio.Event()
    clear = backup_service._clear_workspace_entities

    async def pause_before_clearing(*args, **kwargs):
        clearing.set()
        await release.wait()
        return await clear(*args, **kwargs)

    monkeypatch.setattr(backup_service, "_clear_workspace_entities", pause_before_clearing)
    monkeypatch.setattr(transaction_retry, "_LOCK_WAIT_SECONDS", 0.1)
    restoring = asyncio.create_task(_restore(session, archive, test_workspace, test_user))
    try:
        await asyncio.wait_for(clearing.wait(), timeout=5)
        async with postgres_sessions() as writer:
            with pytest.raises(transaction_retry.KeyBusy):
                await transaction_retry.claim(writer, ws, "one", purchase)
            await transaction_retry.claim(writer, other.id, "one", purchase)
    finally:
        release.set()
        await asyncio.wait_for(restoring, timeout=5)
    async with postgres_sessions() as writer:
        receipt = await transaction_retry.claim(writer, ws, "one", purchase)
        tx = await transaction_service.create_transaction(writer, ws, test_user.id, purchase, receipt=receipt)
        assert (await transaction_retry.claim(writer, ws, "one", purchase)).transaction_id == tx.id
