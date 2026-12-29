"""Real row waits, including a waiter that had already loaded the detail."""

import asyncio
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text

from app.core.app_clock import app_today
from app.core.workspace_context import resolve_workspace
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.backup import BackupContent, BackupRestoreMode
from app.schemas.transaction import TransactionUpdate
from app.services import backup_service, transaction_service as transactions
from app.services.transaction_detail import IfMatch, TransactionStale
from tests.test_backup_money_tables_postgres import clean_db as clean_db, session as session
from tests.test_manual_transfer_pairing import _account, _insert
from tests.test_workspace_suspend_lock_postgres import _waits_or_ends

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def row(session, test_user, test_workspace):
    account = await _account(session, test_user.id, test_workspace.id, "Checking")
    return await _insert(session, test_user.id, account, "100", "debit", app_today())


async def _context(session, row):
    user = await session.get(User, row.user_id)
    return await resolve_workspace(str(row.workspace_id), user, session)


async def _edit(session, row, condition, data):
    return await transactions.update_transaction(
        session, row.id, row.workspace_id, row.user_id,
        TransactionUpdate.model_validate(data), condition=condition,
    )


@pytest.mark.parametrize("operation", ["edit", "delete"])
async def test_waiter_cannot_use_a_preloaded_version(postgres_sessions, row, operation):
    async with postgres_sessions() as winner, postgres_sessions() as waiter:
        first, second = await _context(winner, row), await _context(waiter, row)
        before = await transactions.get_detail(winner, first, row.id)
        preloaded = await transactions.get_transaction(waiter, row.id, row.workspace_id)
        assert before is not None and preloaded is not None
        preloaded.running_balance = 123
        pid = await waiter.scalar(text("SELECT pg_backend_pid()"))
        await transactions.get_transaction(winner, row.id, row.workspace_id, for_update=True)
        condition = IfMatch(second, [before.etag])
        competing = (
            _edit(waiter, row, condition, {"amount": "75"})
            if operation == "edit"
            else transactions.delete_transaction(waiter, row.id, row.workspace_id, condition=condition)
        )
        task = asyncio.create_task(competing)
        await _waits_or_ends(postgres_sessions, task, pid)
        assert not task.done()
        await _edit(winner, row, IfMatch(first, [before.etag]), {"amount": "120"})
        with pytest.raises(TransactionStale):
            await asyncio.wait_for(task, 10)
        assert preloaded.amount == Decimal("120")
        await waiter.rollback()

        second = await _context(waiter, row)
        fresh = await transactions.get_detail(waiter, second, row.id)
        assert fresh is not None and fresh.etag != before.etag
        saved = await _edit(waiter, row, IfMatch(second, [fresh.etag]), {"notes": "reviewed"})
        assert saved is not None and saved.amount == Decimal("120")


async def _restore(session, row, archive, content=BackupContent.both):
    workspace = await session.get(Workspace, row.workspace_id)
    await backup_service.restore_backup_bytes(
        session, data=archive, target_user_id=row.user_id, current_workspace=workspace,
        content=content, mode=BackupRestoreMode.current_workspace, confirmation="RESTORE",
    )


async def test_identical_restore_invalidates_only_ledger_tags(session, row, test_workspace):
    archive = await backup_service.build_backup_zip(session, test_workspace)
    ctx = await _context(session, row)
    before = await transactions.get_detail(session, ctx, row.id)
    assert before is not None
    await _restore(session, row, archive, BackupContent.configuration)
    assert await transactions.get_detail(session, ctx, row.id) == before
    await _restore(session, row, archive)
    restored = await transactions.get_detail(session, ctx, row.id)
    assert restored is not None and restored.body == before.body and restored.etag != before.etag
    with pytest.raises(TransactionStale):
        await _edit(session, row, IfMatch(ctx, [before.etag]), {"notes": "stale"})


async def test_restore_holds_generation_before_replacing_rows(
    postgres_sessions, session, row, test_workspace, monkeypatch
):
    archive = await backup_service.build_backup_zip(session, test_workspace)
    ready, resume = asyncio.Event(), asyncio.Event()
    clear = backup_service._clear_workspace_entities

    async def paused(*args, **kwargs):
        ready.set()
        await resume.wait()
        return await clear(*args, **kwargs)

    monkeypatch.setattr(backup_service, "_clear_workspace_entities", paused)
    async with postgres_sessions() as restore, postgres_sessions() as writer:
        ctx = await _context(writer, row)
        before = await transactions.get_detail(writer, ctx, row.id)
        assert before is not None
        await writer.commit()
        pid = await writer.scalar(text("SELECT pg_backend_pid()"))
        restoring = asyncio.create_task(_restore(restore, row, archive))
        await asyncio.wait_for(ready.wait(), 10)
        task = asyncio.create_task(_edit(writer, row, IfMatch(ctx, [before.etag]), {"notes": "stale"}))
        try:
            await _waits_or_ends(postgres_sessions, task, pid)
            assert not task.done()
        finally:
            resume.set()
        await asyncio.wait_for(restoring, 10)
        with pytest.raises(TransactionStale):
            await asyncio.wait_for(task, 10)
        assert await writer.scalar(select(Transaction.notes).where(Transaction.id == row.id)) is None


async def test_write_access_rechecked_after_lock_wait(postgres_sessions, row):
    async with postgres_sessions() as owner, postgres_sessions() as waiter:
        ctx = await _context(waiter, row)
        detail = await transactions.get_detail(waiter, ctx, row.id)
        assert detail is not None
        pid = await waiter.scalar(text("SELECT pg_backend_pid()"))
        await transactions.get_transaction(owner, row.id, row.workspace_id, for_update=True)
        task = asyncio.create_task(_edit(waiter, row, IfMatch(ctx, [detail.etag]), {"amount": "75"}))
        try:
            await _waits_or_ends(postgres_sessions, task, pid)
            assert not task.done()
            membership = (await _context(owner, row)).member
            membership.role = "viewer"
            await owner.commit()
            with pytest.raises(HTTPException) as denied:
                await asyncio.wait_for(task, 10)
            assert denied.value.status_code == 403
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert await owner.scalar(select(Transaction.amount).where(Transaction.id == row.id)) == Decimal("100")
