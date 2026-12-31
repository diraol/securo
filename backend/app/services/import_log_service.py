"""Undoing a statement import (`DELETE /api/import-logs/{id}`)."""
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import Base
from app.models.account import Account
from app.models.import_log import ImportLog
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.transaction_attachment import TransactionAttachment
from app.services import recurring_detection_service, statement_opening


class UnsafeUndo(ValueError):
    """An import with an opening has changed or gained dependents."""


async def _undo_opening(session: AsyncSession, workspace_id: uuid.UUID, log: ImportLog) -> None:
    # Match the import's lock order. The row locks also block new FK dependents
    # until the deletion commits. Never remove a later balance or its history.
    account = await session.scalar(select(Account).where(
        Account.workspace_id == workspace_id, Account.id == log.account_id,
    ).with_for_update().execution_options(populate_existing=True))
    current = await session.scalar(select(ImportLog).where(
        ImportLog.workspace_id == workspace_id, ImportLog.id == log.id,
    ).with_for_update().execution_options(populate_existing=True))
    if not account or not current or current.undone_at or not current.opening_audit:
        raise UnsafeUndo
    audit = current.opening_audit
    if (account.balance != Decimal(audit["statement"]["opening"]) or account.opening_unset
            or account.currency != audit["statement"]["currency"] or account.connection_id
            or account.is_closed or account.type not in ("checking", "savings")):
        raise UnsafeUndo
    rows = list((await session.scalars(select(Transaction).where(
        Transaction.workspace_id == workspace_id, Transaction.account_id == account.id,
    ).with_for_update().execution_options(populate_existing=True))).all())
    if (len(rows) != log.transaction_count + 1 or any(row.import_id != log.id for row in rows)
            or statement_opening.snapshot(rows) != audit["snapshot"]):
        raise UnsafeUndo
    if await session.scalar(select(RecurringTransaction.id).where(
        RecurringTransaction.workspace_id == workspace_id, RecurringTransaction.import_log_id == log.id,
    ).limit(1)):
        raise UnsafeUndo
    ids = [row.id for row in rows]
    # Checkpoint confirmations take the same account lock. Their evidence
    # stores transaction IDs in JSON, outside the foreign key scan below.
    checkpoints = Base.metadata.tables.get("statement_checkpoints")
    if checkpoints is not None:
        reviewed_ids = {str(tx_id) for tx_id in ids}
        snapshots = await session.scalars(select(checkpoints.c.evidence).where(
            checkpoints.c.workspace_id == workspace_id,
            checkpoints.c.account_id == account.id,
        ))
        if any(item["transaction_id"] in reviewed_ids for snapshot in snapshots for item in snapshot):
            raise UnsafeUndo
    # A cascade can erase attachments, allocations or splits. Refuse any
    # referencing row, including new dependencies introduced by later models.
    for table in Base.metadata.tables.values():
        for key in table.foreign_keys:
            if key.column is Transaction.__table__.c.id:
                query = select(key.parent).where(key.parent.in_(ids))
                if "workspace_id" in table.c:
                    query = query.where(table.c.workspace_id == workspace_id)
                if await session.scalar(query.limit(1)):
                    raise UnsafeUndo
    await session.execute(delete(Transaction).where(
        Transaction.workspace_id == workspace_id, Transaction.import_id == log.id,
    ))
    account.balance = Decimal(0)
    account.opening_unset = True
    current.undone_at = datetime.now(timezone.utc)
    await session.commit()


async def undo_transaction_import(
    session: AsyncSession, workspace_id: uuid.UUID, log: ImportLog
) -> None:
    """Delete what a statement import wrote: its transactions, their
    attachments, the detected recurring records only it supports (ADR 0077),
    and the log itself. Commits."""
    from app.services.attachment_service import cleanup_attachment_files

    log_id = log.id
    if log.opening_audit:
        await _undo_opening(session, workspace_id, log)
        return
    # A detection run of this import holds the log until it commits: waiting
    # here means its records exist by the time `forget_import` looks.
    await session.execute(select(ImportLog.id).where(ImportLog.id == log_id).with_for_update())
    tx_ids = list(
        (await session.scalars(select(Transaction.id).where(Transaction.import_id == log_id))).all()
    )
    # Clean up attachment files before deleting transactions
    await cleanup_attachment_files(session, tx_ids)
    # Also delete attachment DB records (raw SQL delete bypasses ORM cascade)
    if tx_ids:
        await session.execute(
            delete(TransactionAttachment).where(TransactionAttachment.transaction_id.in_(tx_ids))
        )
    await session.execute(delete(Transaction).where(Transaction.import_id == log_id))
    # Read once the import's rows are gone: a record is kept when the rest
    # of the transactions still show its pattern.
    await recurring_detection_service.forget_import(session, workspace_id, log_id)
    await session.delete(log)
    await session.commit()
