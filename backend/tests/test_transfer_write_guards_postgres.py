"""Busy transfer categories must reject linking or unlinking atomically."""

import asyncio
import uuid

import pytest
from sqlalchemy import select

from app.core.app_clock import app_today
from app.models.category import Category
from app.models.workspace import Workspace
from app.services import category_service
from tests.test_backup_money_tables_postgres import (
    clean_db as clean_db,
    client as client,
    session as session,
)
from tests.test_manual_transfer_pairing import _account, _insert

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def legs(session, test_workspace, test_user, test_categories):
    previous, target = test_categories[:2]
    test_workspace.transfer_category_mode = "always"
    test_workspace.transfer_category_id = target.id
    first = await _account(session, test_user.id, test_workspace.id, "First")
    second = await _account(session, test_user.id, test_workspace.id, "Second")
    debit = await _insert(session, test_user.id, first, "100", "debit", app_today())
    credit = await _insert(session, test_user.id, second, "100", "credit", app_today())
    debit.category_id = credit.category_id = previous.id
    await session.commit()
    return debit, credit


async def _link(client, headers, legs):
    return await client.post(
        "/api/transactions/link-transfer", headers=headers,
        json={"transaction_ids": [str(leg.id) for leg in legs]},
    )


@pytest.mark.parametrize("action", ["link", "unlink"])
async def test_busy_category_rejects_whole_change(
    client, auth_headers, postgres_sessions, legs, test_categories, action,
):
    previous, target = test_categories[:2]
    if action == "unlink":
        linked = await _link(client, auth_headers, legs)
        assert linked.status_code == 200
        path = f"/api/connections/transfers/{linked.json()['transfer_pair_id']}"
        change = client.delete(path, headers=auth_headers)
        expected = target
    else:
        change = _link(client, auth_headers, legs)
        expected = previous

    # A merge holds both categories before it writes the legs. The
    # competing transfer must not wait on either category with the legs held.
    async with postgres_sessions() as merge:
        await merge.execute(
            select(Category.id).where(Category.id.in_([previous.id, target.id])).with_for_update()
        )
        result = await asyncio.wait_for(change, 5)
        assert result.status_code == 409

    for leg in legs:
        current = await client.get(f"/api/transactions/{leg.id}", headers=auth_headers)
        assert current.json()["category_id"] == str(expected.id)
        assert bool(current.json()["transfer_pair_id"]) == (action == "unlink")
    if action == "unlink":
        assert (await client.delete(path, headers=auth_headers)).status_code == 204
    else:
        assert (await _link(client, auth_headers, legs)).status_code == 200


async def test_category_delete_allows_foreign_key_checks(postgres_sessions, test_workspace, session):
    await session.commit()
    async with postgres_sessions() as merge, postgres_sessions() as writer:
        # Stop after acquiring the workspace lock, before changing any category.
        assert not await category_service.delete_category(merge, uuid.uuid4(), test_workspace.id)
        # A writer holding a leg needs this lock to insert a reconciliation event.
        workspace = select(Workspace.id).where(Workspace.id == test_workspace.id)
        assert await writer.scalar(
            workspace.with_for_update(read=True, key_share=True, nowait=True)
        ) == test_workspace.id
