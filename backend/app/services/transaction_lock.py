"""Transaction write boundaries for edits, deletes and their dependent rows."""

import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.transaction import Transaction
from app.models.workspace import Workspace


async def hold_generation(session: AsyncSession, workspace_id: uuid.UUID) -> int:
    """Hold the shared side of the restore lock until the caller finishes."""
    return (
        await session.execute(
            select(Workspace.restore_generation)
            .where(Workspace.id == workspace_id)
            .with_for_update(read=True)
        )
    ).scalar_one()


async def lock_parent(session: AsyncSession, tx: Transaction) -> None:
    """Serialize replacements even when only child rows change."""
    await session.flush()
    await session.refresh(
        tx, ["amount", "category_id", "has_category_lines", "transfer_pair_id", "is_ignored"],
        with_for_update=True,
    )


async def lock_edit(
    session: AsyncSession, workspace_id: uuid.UUID, transaction_id: uuid.UUID
) -> None:
    """Lock the anchor, its series and their transfer peers in UUID order.

    The anchor may have been paired while we waited. If so, release only
    this attempt's locks and start over with the new peer in the same order.
    Read scalar columns here so a preloaded ORM instance cannot hide a change.
    """
    anchor = select(Transaction.transfer_pair_id, Transaction.installment_series_id).where(
        Transaction.workspace_id == workspace_id, Transaction.id == transaction_id
    )
    while True:
        before = (await session.execute(anchor)).one_or_none()
        if before is None:
            return
        targets = [Transaction.id == transaction_id]
        if before.installment_series_id is not None:
            siblings = Transaction.installment_series_id == before.installment_series_id
            targets.append(siblings)
            targets.append(Transaction.transfer_pair_id.in_(
                select(Transaction.transfer_pair_id).where(
                    Transaction.workspace_id == workspace_id, siblings,
                    Transaction.transfer_pair_id.is_not(None),
                )
            ))
        if before.transfer_pair_id is not None:
            targets.append(Transaction.transfer_pair_id == before.transfer_pair_id)
        attempt = await session.begin_nested()
        query = select(Transaction.id).where(
            Transaction.workspace_id == workspace_id, or_(*targets)
        )
        locked = set(await session.scalars(query.order_by(Transaction.id).with_for_update()))
        after = (await session.execute(anchor)).one_or_none()
        if after is None or (
            after == before
            and (before.installment_series_id is None or locked.issuperset(await session.scalars(query)))
        ):
            await attempt.commit()
            return
        await attempt.rollback()
