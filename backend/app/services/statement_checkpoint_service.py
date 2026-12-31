"""Booked end-of-day comparisons for checking and savings accounts (#2278)."""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import and_, false, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.money import as_stored_amount
from app.core.workspace_context import WorkspaceContext, resolve_workspace
from app.models.account import Account
from app.models.account_connection_link import AccountConnectionLink
from app.models.category import Category
from app.models.statement_checkpoint import StatementCheckpoint
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.schemas.statement_checkpoint import (
    Checkpoint,
    Comparison,
    Confirmation,
    Movement,
    Statement,
)


@dataclass
class Ledger:
    currency: str
    provisional: bool
    opening_unset: bool
    snapshot: Decimal | None
    movements: list[Movement]
    # Pending recurring placeholders are absent from the provider's balance.
    placeholders: set[uuid.UUID]

    def booked(self, cutoff: date) -> list[Movement]:
        return [row for row in self.movements if row.booked_on <= cutoff and row.status == "posted"]

    def balance(self, cutoff: date) -> Decimal | None:
        if self.opening_unset:
            return None
        if any(row.status == "unconverted" and row.booked_on <= cutoff for row in self.movements):
            return None
        return sum((row.amount for row in self.booked(cutoff) if row.amount is not None), Decimal("0.00"))

    def provider_balance(self, cutoff: date) -> Decimal | None:
        """Unwind the moving snapshot separately, as in get_period_opening_balance."""
        if self.snapshot is None:
            return None
        balance = self.snapshot
        for row in self.movements:
            if row.booked_on <= cutoff or row.status == "ignored":
                continue
            if row.status == "pending" and row.transaction_id in self.placeholders:
                continue
            if row.amount is None:
                return None
            balance -= row.amount
        return balance


async def _ledger(session: AsyncSession, workspace_id: uuid.UUID, account_id: uuid.UUID) -> Ledger:
    # One statement gives a consistent snapshot of the account, its rows and
    # their categories even at PostgreSQL READ COMMITTED. Keep NULL conversions
    # visible here, where an incomplete sum cannot establish a match.
    # The statement-opening feature tracks omitted amounts separately.
    # Without that column, accounts follow the existing zero default.
    opening_unset = getattr(Account, "opening_unset", false())
    rows = (await session.execute(
        select(
            Account.type, Account.currency, Account.connection_id, Account.balance, opening_unset,
            select(AccountConnectionLink.id).where(
                AccountConnectionLink.account_id == Account.id,
                AccountConnectionLink.workspace_id == workspace_id,
                AccountConnectionLink.status == "active",
            ).exists(),
            Transaction.id, Transaction.date, Transaction.source, Transaction.type,
            Transaction.amount, Transaction.currency, Transaction.amount_account,
            Transaction.status, Transaction.is_ignored, Category.is_ignored,
        )
        .outerjoin(Transaction, and_(
            Transaction.account_id == Account.id,
            Transaction.workspace_id == workspace_id,
            Transaction.date <= app_today(),
        ))
        .outerjoin(Category, and_(
            Category.id == Transaction.category_id, Category.workspace_id == workspace_id,
        ))
        .where(Account.workspace_id == workspace_id, Account.id == account_id)
        .order_by(Transaction.date, Transaction.id)
    )).all()
    if not rows:
        raise HTTPException(404, "Account not found")
    kind, currency, connection, snapshot, missing, linked = rows[0][:6]
    if kind not in {"checking", "savings"}:
        raise HTTPException(422, "Only checking and savings accounts support statement checkpoints")
    ledger = Ledger(currency.upper(), bool(connection or linked), missing, snapshot if connection else None, [], set())
    for _, _, _, _, _, _, tx_id, day, source, direction, amount, code, converted, status, ignored, category_ignored in rows:
        if tx_id is None:
            continue
        value = amount if code.upper() == ledger.currency else converted
        if value is not None and direction == "debit":
            value = -value
        if ignored or category_ignored:
            status = "ignored"
        elif status == "posted" and value is None:
            status = "unconverted"
        if source == "recurring":
            ledger.placeholders.add(tx_id)
        ledger.movements.append(Movement(
            transaction_id=tx_id, booked_on=day, opening=source == "opening_balance",
            amount=value, status=status,
        ))
    return ledger


async def compare(
    session: AsyncSession, ctx: WorkspaceContext, account_id: uuid.UUID, statement: Statement,
) -> Comparison:
    if statement.cutoff > app_today():
        raise HTTPException(422, "The statement closing date cannot be in the future")
    revision = await session.scalar(
        select(StatementCheckpoint.revision)
        .where(
            StatementCheckpoint.workspace_id == ctx.id,
            StatementCheckpoint.account_id == account_id,
            StatementCheckpoint.cutoff == statement.cutoff,
        )
        .order_by(StatementCheckpoint.revision.desc()).limit(1)
    )
    ledger = await _ledger(session, ctx.id, account_id)
    closing = as_stored_amount(statement.closing)
    booked = ledger.balance(statement.cutoff)
    result = Comparison(
        cutoff=statement.cutoff, closing=closing, currency=ledger.currency,
        booked=booked, difference=closing - booked if booked is not None else None,
        provider_balance=ledger.provider_balance(statement.cutoff),
        provisional=ledger.provisional,
        movements=[row for row in ledger.movements if row.booked_on <= statement.cutoff],
        preview=None, revision=revision or 0,
    )
    if result.difference == 0 and not result.provisional:
        # Bind the exact review to the account, reviewer and current revision.
        # Confirmation independently checks access and recomputes every field.
        data = f"{ctx.id}:{ctx.user_id}:{account_id}:{result.model_dump_json()}"
        result.preview = hashlib.sha256(data.encode()).hexdigest()
    return result


async def confirm(
    session: AsyncSession, ctx: WorkspaceContext, account_id: uuid.UUID, request: Confirmation,
) -> Checkpoint:
    # Serialize confirmations, including the first one, which has no checkpoint
    # to lock yet. An edit racing the ledger read is detected again on each read.
    account = await session.scalar(
        select(Account.id).where(Account.id == account_id, Account.workspace_id == ctx.id)
        .with_for_update()
    )
    if account is None:
        raise HTTPException(404, "Account not found")
    await session.refresh(ctx.user)
    if not ctx.user.is_active:
        raise HTTPException(401, "Unauthorized")
    await session.get(Workspace, ctx.id, populate_existing=True)
    fresh = await resolve_workspace(str(ctx.id), ctx.user, session)
    if fresh.role != "manager":
        await session.refresh(fresh.member, with_for_update=True)
    fresh.require_write()
    review = await compare(session, fresh, account_id, request)
    if review.preview != request.preview:
        raise HTTPException(409, "The statement comparison changed. Compare again.")
    row = StatementCheckpoint(
        workspace_id=ctx.id, account_id=account_id, user_id=ctx.user_id,
        cutoff=review.cutoff, closing=review.closing, currency=review.currency,
        revision=review.revision + 1,
        evidence=[item.model_dump(mode="json") for item in review.movements if item.status == "posted"],
    )
    session.add(row)
    await session.flush()
    result = _checkpoint(row, "matched")
    await session.commit()
    return result


def _checkpoint(row: StatementCheckpoint, status: str) -> Checkpoint:
    return Checkpoint.model_validate({
        "id": row.id, "cutoff": row.cutoff, "closing": row.closing, "currency": row.currency,
        "revision": row.revision, "user_id": row.user_id, "reviewed_at": row.reviewed_at,
        "status": status, "evidence": row.evidence,
    })


async def history(session: AsyncSession, ctx: WorkspaceContext, account_id: uuid.UUID) -> list[Checkpoint]:
    rows = (await session.scalars(
        select(StatementCheckpoint)
        .where(StatementCheckpoint.workspace_id == ctx.id, StatementCheckpoint.account_id == account_id)
        .order_by(StatementCheckpoint.cutoff.desc(), StatementCheckpoint.revision.desc())
    )).all()
    ledger = await _ledger(session, ctx.id, account_id)
    result: list[Checkpoint] = []
    seen: set[date] = set()
    for row in rows:
        checkpoint = _checkpoint(row, "superseded")
        if row.cutoff not in seen:
            seen.add(row.cutoff)
            balance = ledger.balance(row.cutoff)
            if ledger.provisional or row.currency != ledger.currency or balance is None:
                checkpoint.status = "inconclusive"
            elif balance != row.closing:
                checkpoint.status = "changed"
            elif {m.transaction_id: m for m in checkpoint.evidence} != {
                m.transaction_id: m for m in ledger.booked(row.cutoff)
            }:
                checkpoint.status = "activity_changed"
            else:
                checkpoint.status = "matched"
        result.append(checkpoint)
    return result
