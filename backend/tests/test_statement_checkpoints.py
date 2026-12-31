import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, true

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.account_connection_link import AccountConnectionLink
from app.models.category import Category
from app.models.transaction import Transaction

pytestmark = pytest.mark.asyncio
CUTOFF = date(2026, 1, 31)
STATEMENT = {"cutoff": CUTOFF.isoformat(), "closing": "170.00"}


def movement(account, day, amount, **values):
    return Transaction(
        workspace_id=account.workspace_id, user_id=account.user_id, account_id=account.id,
        date=day, effective_date=day, description="Test", currency="EUR",
        amount=abs(Decimal(amount)), type="debit" if amount < 0 else "credit",
        **values,
    )


@pytest.fixture
async def ledger(session, test_workspace, test_user):
    account = Account(
        workspace_id=test_workspace.id, user_id=test_user.id, name="Checking",
        type="checking", currency="EUR", balance=Decimal("200"),
    )
    session.add(account)
    await session.flush()
    rows = [
        movement(account, date(2025, 12, 31), 200, source="opening_balance"),
        movement(account, date(2026, 1, 1), -20, source="manual"),
        movement(account, CUTOFF, -10, source="manual", reporting_date_override=date(2026, 2, 1)),
        movement(account, date(2026, 2, 1), 50, source="manual"),
    ]
    session.add_all(rows)
    await session.commit()
    return account, rows


async def compare(client, headers, account, **fields):
    response = await client.get(
        f"/api/statement-checkpoints/{account.id}/preview",
        params={**STATEMENT, **fields}, headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


async def confirm(client, headers, account, preview):
    return await client.post(
        f"/api/statement-checkpoints/{account.id}",
        json={**STATEMENT, "preview": preview}, headers=headers,
    )


async def history(client, headers, account):
    response = await client.get(f"/api/statement-checkpoints/{account.id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def test_booked_day_and_exclusions(client, auth_headers, session, ledger):
    account, rows = ledger
    category = Category(
        workspace_id=account.workspace_id, user_id=account.user_id, name="Ignored", is_ignored=True,
    )
    session.add(category)
    await session.flush()
    session.add_all([
        movement(account, CUTOFF, -4, source="manual", status="pending"),
        movement(account, CUTOFF, -8, source="manual", is_ignored=True),
        movement(account, CUTOFF, -2, source="manual", category_id=category.id),
    ])
    await session.commit()
    result = await compare(client, auth_headers, account)
    assert result["booked"] == "170.00"
    assert result["difference"] == "0.00"
    assert result["movements"][0]["opening"]
    assert sorted(row["status"] for row in result["movements"]) == [
        "ignored", "ignored", "pending", "posted", "posted", "posted",
    ]
    assert await history(client, auth_headers, account) == []
    later = await compare(client, auth_headers, account, cutoff="2026-02-01", closing="220.00")
    assert later["booked"] == "220.00"
    mismatch = await compare(client, auth_headers, account, closing="170.01")
    assert mismatch["difference"] == "0.01"
    assert mismatch["preview"] is None
    assert (await confirm(client, auth_headers, account, result["preview"])).status_code == 201
    assert not rows[1].is_paid
    assert len(await history(client, auth_headers, account)) == 1


async def test_bad_dates_and_amounts(client, auth_headers, ledger):
    account, _ = ledger
    for changes in ({"cutoff": (app_today() + timedelta(days=1)).isoformat()}, {"closing": "170.001"}):
        result = await client.get(
            f"/api/statement-checkpoints/{account.id}/preview",
            headers=auth_headers, params={**STATEMENT, **changes},
        )
        assert result.status_code == 422


async def test_omitted_opening_cannot_confirm_zero(client, auth_headers, monkeypatch):
    response = await client.post("/api/accounts", headers=auth_headers, json={
        "name": "Checking", "type": "checking", "currency": "EUR", "balance": "0.00",
    })
    assert response.status_code == 201, response.text
    url = f"/api/statement-checkpoints/{response.json()['id']}/preview"
    params = {"cutoff": CUTOFF.isoformat(), "closing": "0.00"}
    known = await client.get(url, headers=auth_headers, params=params)
    assert known.json()["booked"] == known.json()["difference"] == "0.00"
    assert known.json()["preview"]

    # Simulate the statement-opening feature's flag on the standalone branch.
    if hasattr(Account, "opening_unset"):
        response = await client.post("/api/accounts", headers=auth_headers, json={
            "name": "Missing", "type": "checking", "currency": "EUR",
        })
        assert response.status_code == 201, response.text
        url = f"/api/statement-checkpoints/{response.json()['id']}/preview"
    else:
        monkeypatch.setattr(Account, "opening_unset", true(), raising=False)
    unknown = await client.get(url, headers=auth_headers, params=params)
    assert unknown.status_code == 200, unknown.text
    assert unknown.json()["booked"] is unknown.json()["difference"] is unknown.json()["preview"] is None


async def test_stale_review_and_offsetting_corrections(client, auth_headers, session, ledger):
    account, rows = ledger
    old = await compare(client, auth_headers, account)
    assert (await confirm(client, auth_headers, account, old["preview"])).status_code == 201
    assert (await confirm(client, auth_headers, account, old["preview"])).status_code == 409
    rows[3].amount = Decimal("52")
    await session.commit()
    assert (await history(client, auth_headers, account))[0]["status"] == "matched"
    fresh = await compare(client, auth_headers, account)
    rows[1].amount = Decimal("19")
    await session.commit()
    assert (await history(client, auth_headers, account))[0]["status"] == "changed"
    rows[2].amount = Decimal("11")
    await session.commit()
    assert (await history(client, auth_headers, account))[0]["status"] == "activity_changed"
    assert (await confirm(client, auth_headers, account, fresh["preview"])).status_code == 409
    revised = await compare(client, auth_headers, account)
    assert (await confirm(client, auth_headers, account, revised["preview"])).status_code == 201
    current, original = await history(client, auth_headers, account)
    assert [current["status"], original["status"]] == ["matched", "superseded"]
    assert original["evidence"][1]["amount"] == "-20.00"
    assert current["evidence"][1]["amount"] == "-19.00"


async def test_missing_conversion(client, auth_headers, session, ledger):
    account, rows = ledger
    account.type = "savings"
    rows[2].currency = "USD"
    rows[2].amount_primary = Decimal("10")
    await session.commit()
    result = await compare(client, auth_headers, account)
    assert result["booked"] is result["difference"] is result["preview"] is None
    assert result["movements"][-1]["status"] == "unconverted"
    rows[2].amount_account = Decimal("9.99")
    await session.commit()
    result = await compare(client, auth_headers, account, closing="170.01")
    assert result["booked"] == "170.01"
    assert result["preview"]


async def test_connected_ledger_is_provisional(client, auth_headers, session, ledger, test_connection):
    account, rows = ledger
    account.balance = Decimal("220")
    link = AccountConnectionLink(
        workspace_id=account.workspace_id, account_id=account.id,
        connection_id=test_connection.id, external_id="test",
    )
    session.add(link)
    await session.commit()
    linked = await compare(client, auth_headers, account)
    assert linked["provisional"] and linked["preview"] is None
    account.connection_id = test_connection.id
    rows[0].amount = Decimal("191")
    await session.commit()
    result = await compare(client, auth_headers, account)
    assert result["booked"] == "161.00"
    assert result["provider_balance"] == "170.00"
    assert result["provisional"] and result["preview"] is None


async def test_viewer_and_cross_workspace(client, auth_headers, viewer_auth_headers, session, ledger, test_user):
    account, _ = ledger
    preview = await compare(client, viewer_auth_headers, account)
    assert preview["booked"] == "170.00"
    assert (await confirm(client, viewer_auth_headers, account, preview["preview"])).status_code == 403
    owner = await compare(client, auth_headers, account)
    assert (await confirm(client, auth_headers, account, owner["preview"])).status_code == 201
    new = await client.post("/api/workspaces", headers=auth_headers, json={"name": "Other"})
    assert new.status_code == 201, new.text
    headers = {**auth_headers, "X-Workspace-Id": new.json()["id"]}
    path = f"/api/statement-checkpoints/{account.id}"
    assert (await client.get(path, headers=headers)).status_code == 404
    assert (await client.get(path + "/preview", headers=headers, params=STATEMENT)).status_code == 404
    assert (await confirm(client, headers, account, owner["preview"])).status_code == 404


async def test_backup_remaps_living_and_deleted_evidence(client, auth_headers, session, ledger):
    account, rows = ledger
    for _ in range(2):
        result = await compare(client, auth_headers, account)
        assert (await confirm(client, auth_headers, account, result["preview"])).status_code == 201
    await session.delete(rows[1])
    await session.commit()
    backup = await client.get("/api/export/backup?content=data", headers=auth_headers)
    restore = await client.post(
        "/api/backups/restore-upload", headers=auth_headers,
        data={"mode": "new_workspace", "content": "data"},
        files={"file": ("backup.zip", backup.content, "application/zip")},
    )
    assert restore.status_code == 200, restore.text
    workspace_id = restore.json()["workspace_id"]
    headers = {**auth_headers, "X-Workspace-Id": workspace_id}
    accounts = (await client.get("/api/accounts", headers=headers)).json()
    restored = await session.get(Account, uuid.UUID(accounts[0]["id"]))
    current, original = await history(client, headers, restored)
    assert current["status"] == "changed"
    assert original["status"] == "superseded"
    assert current["evidence"] == original["evidence"]
    ids = [row["transaction_id"] for row in current["evidence"]]
    assert not set(ids) & {str(row.id) for row in rows}
    restored_ids = set(await session.scalars(select(Transaction.id).where(Transaction.account_id == restored.id)))
    assert set(ids) & {str(tx_id) for tx_id in restored_ids} == {ids[0], ids[2]}
