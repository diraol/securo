"""Checkpoint writes and ledger changes run in independent PostgreSQL sessions."""
import asyncio
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.core.app_clock import app_today
from app.core.workspace_context import resolve_workspace
from app.models.account import Account
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.statement_checkpoint import Confirmation, Statement
from app.services import statement_checkpoint_service as service

pytestmark = pytest.mark.asyncio


@pytest.fixture
def clean_db(postgres_sessions):
    """Use the isolated PostgreSQL schema for this test."""


@pytest.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
async def review(session, test_workspace, test_user):
    account = Account(
        workspace_id=test_workspace.id, user_id=test_user.id, type="checking",
        currency="EUR", name="Checking", balance=Decimal("0"),
    )
    session.add(account)
    await session.commit()
    ctx = await resolve_workspace(str(test_workspace.id), test_user, session)
    statement = Statement(cutoff=app_today(), closing=Decimal("0"))
    comparison = await service.compare(session, ctx, account.id, statement)
    assert comparison.preview
    return ctx, account, Confirmation(**statement.model_dump(), preview=comparison.preview)


async def test_only_one_confirmation_uses_a_preview(postgres_sessions, review, session):
    ctx, account, request = review

    async def confirm():
        async with postgres_sessions() as other:
            user = await other.get(User, ctx.user_id)
            fresh = await resolve_workspace(str(ctx.id), user, other)
            try:
                await service.confirm(other, fresh, account.id, request)
            except HTTPException as exc:
                return exc.status_code
            return 201

    assert sorted(await asyncio.gather(confirm(), confirm())) == [201, 409]
    history = await service.history(session, ctx, account.id)
    assert len(history) == 1
    assert history[0].status == "matched"


async def test_import_during_confirmation(postgres_sessions, review, session):
    ctx, account, request = review
    async with postgres_sessions() as importer:
        await importer.scalar(select(Account.id).where(Account.id == account.id).with_for_update())
        importer.add(Transaction(
            workspace_id=ctx.id, user_id=ctx.user_id, account_id=account.id, source="import",
            amount=Decimal("1"), type="credit", currency="EUR", description="Imported",
            date=app_today(), effective_date=app_today(),
        ))
        await importer.flush()
        task = asyncio.create_task(service.confirm(session, ctx, account.id, request))
        await asyncio.sleep(0)
        await importer.commit()
        with pytest.raises(HTTPException) as exc:
            await task
        assert exc.value.status_code == 409
    assert await service.history(session, ctx, account.id) == []
