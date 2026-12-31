"""One-time category assignments made when a transfer pair forms."""
import uuid
from collections.abc import Sequence
from typing import cast

from fastapi import HTTPException
from sqlalchemy import Select, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.category import Category
from app.models.category_group import CategoryGroup
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.schemas.transaction import TransactionType, TransferUnlinkPreview


class TransferCategoryBusy(HTTPException):
    def __init__(self) -> None:
        super().__init__(409, "The transfer category is busy. Try again in a moment.")


async def _lock_category(session: AsyncSession, query: Select[tuple[uuid.UUID]]) -> uuid.UUID | None:
    # A merge locks categories before updating transactions. We already
    # hold the legs, so waiting here could deadlock. Distinguish a busy
    # category from one that was deleted or is no longer eligible.
    category_id = await session.scalar(query.with_for_update(of=Category, read=True, skip_locked=True))
    if category_id is None and await session.scalar(query) is not None:
        raise TransferCategoryBusy()
    return category_id


def _eligible_category(workspace_id: uuid.UUID):
    # Match the picker and the rule engine. Ignored categories would drop
    # the leg from the account balance.
    return (
        select(Category.id)
        .outerjoin(CategoryGroup, Category.group_id == CategoryGroup.id)
        .where(
            Category.workspace_id == workspace_id,
            Category.is_hidden.is_(False),
            Category.is_ignored.is_(False),
            or_(Category.group_id.is_(None), CategoryGroup.is_hidden.is_(False)),
        )
    )


async def update_policy(session: AsyncSession, workspace: Workspace, updates: dict) -> None:
    if "transfer_category_mode" not in updates and "transfer_category_id" not in updates:
        return
    mode = updates.pop("transfer_category_mode", workspace.transfer_category_mode)
    category_id = updates.pop("transfer_category_id", workspace.transfer_category_id)
    if mode == "disabled":
        category_id = None
    elif category_id is None or not await session.scalar(
        _eligible_category(workspace.id)
        .where(Category.id == category_id)
        .with_for_update(of=Category, read=True)
    ):
        raise ValueError("Choose a visible, non-ignored category in this workspace")
    workspace.transfer_category_mode = mode
    workspace.transfer_category_id = category_id
    workspace.transfer_category_missing = False


async def link_pair(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    pair_id: uuid.UUID,
    legs: Sequence[Transaction],
    *,
    refresh_categories: bool = False,
) -> None:
    """Finish a validated link under the caller's locks, before its commit."""
    policy = await session.execute(
        select(Workspace.transfer_category_mode, Workspace.transfer_category_id)
        .where(Workspace.id == workspace_id)
    )
    mode, target = policy.one()
    if mode != "disabled" and target is not None:
        target = await _lock_category(
            session, _eligible_category(workspace_id).where(Category.id == target)
        )
    for leg in legs:
        leg.transfer_pair_id = pair_id
    if mode == "disabled" or target is None:
        return
    if refresh_categories:
        # The detector read its pool before taking the locks. Use the latest
        # category when recording the history of a winning claim.
        for leg in legs:
            await session.refresh(leg, ["category_id", "has_category_lines"])
    existing_ids = {leg.category_id for leg in legs if leg.category_id is not None}
    ignored = set()
    if existing_ids and mode == "always":
        # Keep a leg already excluded from its balance excluded.
        ignored = set(await session.scalars(
            select(Category.id).where(
                Category.workspace_id == workspace_id,
                Category.id.in_(existing_ids),
                Category.is_ignored.is_(True),
            )
        ))
    for leg in legs:
        if (
            leg.has_category_lines
            or leg.category_id in ignored
            or leg.transfer_category_pair_id == pair_id
            or leg.category_id == target
            or (mode == "uncategorized_only" and leg.category_id is not None)
        ):
            continue
        leg.transfer_category_pair_id = pair_id
        leg.transfer_category_previous_id = leg.category_id
        leg.transfer_category_assigned_id = target
        leg.category_id = target


async def unlink_plan(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    pair_id: uuid.UUID,
    *,
    lock: bool = False,
) -> list[tuple[Transaction, TransferUnlinkPreview]]:
    """The preview and the write use the same restoration conditions."""
    query = (
        select(Transaction)
        .where(Transaction.workspace_id == workspace_id, Transaction.transfer_pair_id == pair_id)
        .order_by(Transaction.id)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update(of=Transaction)
    legs = (await session.scalars(query)).all()
    plan = []
    for leg in sorted(legs, key=lambda row: row.type, reverse=True):
        category_id = leg.category_id
        if (
            not leg.has_category_lines
            and leg.transfer_category_pair_id == pair_id
            and leg.transfer_category_assigned_id == category_id
        ):
            category_id = leg.transfer_category_previous_id
            if category_id is not None:
                previous = select(Category.id).where(
                    Category.workspace_id == workspace_id, Category.id == category_id
                )
                category_id = await _lock_category(session, previous) if lock else await session.scalar(previous)
        preview = TransferUnlinkPreview(
            transaction_id=leg.id,
            type=cast(TransactionType, leg.type),
            category_id=category_id,
            has_category_lines=leg.has_category_lines,
        )
        plan.append((leg, preview))
    return plan
