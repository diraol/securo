"""The validator belongs to the representation the caller actually opened."""

import re
import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.models.transaction import Transaction
from app.services import transaction_service, transfer_detection_service
from tests.test_attachments_api import STORAGE_PATCH, TINY_PNG, _make_mock_storage
from tests.test_manual_transfer_pairing import _account, _insert
from tests.test_transaction_splits_api import _create_group_with_members
from tests.test_viewer_currency_shared_workspace import couple as couple

pytestmark = pytest.mark.asyncio


async def test_strong_tags_and_lists(client, auth_headers, test_transactions):
    path = f"/api/transactions/{test_transactions[0].id}"
    first = await client.get(path, headers={**auth_headers, "Origin": get_settings().frontend_url})
    tag = first.headers["etag"]
    assert re.fullmatch(r'"[0-9a-f]{64}"', tag)
    assert "etag" in first.headers["access-control-expose-headers"].lower()
    again = await client.get(path, headers=auth_headers)
    assert again.content == first.content
    assert again.headers["etag"] == tag

    for invalid in (f"W/{tag}", tag.strip('"'), "", f"*, {tag}", f'"{tag[1:-1]},x"'):
        response = await client.patch(
            path, headers={**auth_headers, "If-Match": invalid}, json={"notes": "lost"}
        )
        assert response.status_code == 412
    headers = [*auth_headers.items(), ("If-Match", '"other,tag"'), ("If-Match", f"W/{tag}, {tag}")]
    assert (await client.patch(path, headers=headers, json={"notes": "saved"})).status_code == 200
    assert (await client.delete(path, headers={**auth_headers, "If-Match": tag})).status_code == 412
    fresh = await client.get(path, headers=auth_headers)
    assert fresh.json()["notes"] == "saved"
    assert fresh.headers["etag"] != tag
    assert (await client.delete(path, headers={**auth_headers, "If-Match": "*"})).status_code == 204
    assert (await client.delete(path, headers={**auth_headers, "If-Match": "*"})).status_code == 404


async def test_permission_and_missing_precede_matching(
    client, viewer_auth_headers, auth_headers, test_transactions
):
    path = f"/api/transactions/{test_transactions[0].id}"
    for method in ("PATCH", "DELETE"):
        payload = {"json": {"notes": "x"}} if method == "PATCH" else {}
        response = await client.request(
            method, path, headers={**viewer_auth_headers, "If-Match": '"bad"'}, **payload
        )
        assert response.status_code == 403
        response = await client.request(
            method, f"/api/transactions/{uuid.uuid4()}",
            headers={**auth_headers, "If-Match": '"bad"'}, **payload
        )
        assert response.status_code == 404


async def test_stale_delete_keeps_attachment(client, auth_headers, test_transactions):
    path = f"/api/transactions/{test_transactions[0].id}"
    tag = (await client.get(path, headers=auth_headers)).headers["etag"]
    storage = _make_mock_storage()
    with patch(STORAGE_PATCH, return_value=storage):
        added = await client.post(
            f"{path}/attachments", headers=auth_headers,
            files={"file": ("receipt.png", TINY_PNG, "image/png")},
        )
        assert added.status_code == 201
        stale = await client.delete(path, headers={**auth_headers, "If-Match": tag})
        assert stale.status_code == 412
        storage.delete.assert_not_awaited()
        fresh = await client.get(path, headers=auth_headers)
        assert fresh.json()["attachment_count"] == 1
        assert (await client.delete(
            path, headers={**auth_headers, "If-Match": fresh.headers["etag"]}
        )).status_code == 204
        storage.delete.assert_awaited_once()


@pytest.mark.parametrize("kind", ["splits", "category_lines"])
async def test_child_only_changes(client, auth_headers, test_transactions, test_categories, kind):
    path = f"/api/transactions/{test_transactions[0].id}"
    if kind == "splits":
        _, members = await _create_group_with_members(client, auth_headers, "Me", "A")
        parts = [{"group_member_id": member["id"]} for member in members]
        payload = {kind: {"share_type": "equal", "splits": parts}}
    else:
        parts = [{"category_id": str(category.id), "share_pct": 50} for category in test_categories[:2]]
        payload = {kind: {"share_type": "percent", "lines": parts}}
    assert (await client.patch(path, headers=auth_headers, json=payload)).status_code == 200
    old = await client.get(path, headers=auth_headers)
    parts[0]["notes"] = "updated"
    assert (await client.patch(path, headers=auth_headers, json=payload)).status_code == 200
    fresh = await client.get(path, headers=auth_headers)
    assert fresh.headers["etag"] != old.headers["etag"]
    assert fresh.json()[kind] == (await client.get(path, headers=auth_headers)).json()[kind]
    assert (await client.patch(
        path, headers={**auth_headers, "If-Match": old.headers["etag"]}, json={"notes": "lost"}
    )).status_code == 412


async def test_viewer_currency(client, couple):
    ana, bruno = couple["ana"], couple["bruno"]
    rows = (await client.get("/api/transactions", headers=ana)).json()["items"]
    path = f"/api/transactions/{rows[0]['id']}"
    first = await client.get(path, headers=ana)
    second = await client.get(path, headers=bruno)
    assert first.json()["amount_primary"] != second.json()["amount_primary"]
    assert first.headers["etag"] != second.headers["etag"]
    for read, status in ((first, 412), (second, 200)):
        saved = await client.patch(
            path, headers={**bruno, "If-Match": read.headers["etag"]}, json={"notes": "reviewed"}
        )
        assert saved.status_code == status


@pytest.mark.parametrize("automatic", [True, False])
async def test_pairing_and_unlinking(client, auth_headers, session, test_workspace, test_user, automatic):
    ws, user = test_workspace.id, test_user.id
    a = await _account(session, user, ws, "A")
    b = await _account(session, user, ws, "B")
    debit = await _insert(session, user, a, "100", "debit", app_today())
    credit = await _insert(session, user, b, "100", "credit", app_today())
    path = f"/api/transactions/{debit.id}"
    old = (await client.get(path, headers=auth_headers)).headers["etag"]
    if automatic:
        assert await transfer_detection_service.detect_transfer_pairs(session, ws) == 1
        await session.commit()
    else:
        await transaction_service.link_existing_as_transfer(session, ws, [debit.id, credit.id])
    paired = await client.get(path, headers=auth_headers)
    assert (await client.delete(path, headers={**auth_headers, "If-Match": old})).status_code == 412
    headers = {**auth_headers, "If-Match": paired.headers["etag"]}
    assert (await client.patch(path, headers=headers, json={"amount": "99"})).status_code == 409
    assert (await client.delete(path, headers=headers)).status_code == 409
    same = await client.patch(path, headers=headers, json={"description": paired.json()["description"]})
    assert same.status_code == 200
    pair_id = uuid.UUID(paired.json()["transfer_pair_id"])
    assert await transfer_detection_service.unlink_transfer_pair(session, ws, pair_id) == 2
    await session.commit()
    assert (await client.delete(path, headers=headers)).status_code == 412
    assert (await client.get(path, headers=auth_headers)).json()["transfer_pair_id"] is None


async def test_automatic_cascade_rolls_back(client, auth_headers, session, test_workspace, test_user):
    ws, user = test_workspace.id, test_user.id
    a = await _account(session, user, ws, "A")
    b = await _account(session, user, ws, "B")
    debit = await _insert(session, user, a, "99", "debit", app_today())
    credit = await _insert(session, user, b, "100", "credit", app_today())
    path = f"/api/transactions/{debit.id}"
    tag = (await client.get(path, headers=auth_headers)).headers["etag"]
    response = await client.patch(
        path, headers={**auth_headers, "If-Match": tag}, json={"amount": "100"}
    )
    assert response.status_code == 409
    assert (await client.get(path, headers=auth_headers)).headers["etag"] == tag
    assert await session.scalar(select(Transaction.transfer_pair_id).where(Transaction.id == credit.id)) is None


async def test_installment_totals(client, auth_headers, session, test_account, test_workspace, test_user):
    series = uuid.uuid4()
    first = await _insert(session, test_user.id, test_account, "100", "debit", app_today())
    second = await _insert(session, test_user.id, test_account, "100", "debit", app_today())
    for number, row in enumerate((first, second), start=1):
        row.installment_series_id = series
        row.installment_number = number
        row.total_installments = 2
        row.installment_total_amount = Decimal("200")
        row.installment_purchase_date = app_today()
    await session.commit()
    path = f"/api/transactions/{first.id}"
    tag = (await client.get(path, headers=auth_headers)).headers["etag"]
    headers = {**auth_headers, "If-Match": tag}
    for data in ({"amount": "99"}, {"apply_to": "all", "notes": "others"}):
        assert (await client.patch(path, headers=headers, json=data)).status_code == 409
    assert (await client.delete(path + "?apply_to=future", headers=headers)).status_code == 409
    assert (await client.patch(path, headers=headers, json={"notes": "one"})).status_code == 200
    peer = await client.get(f"/api/transactions/{second.id}", headers=auth_headers)
    assert peer.json()["installment_total_amount"] == 200
    assert peer.json()["notes"] is None


async def test_undo_metadata_changes_validator(client, auth_headers, test_transactions, monkeypatch):
    path = f"/api/transactions/{test_transactions[0].id}"
    original = transaction_service.get_transaction
    undo = {}

    async def with_undo(*args, **kwargs):
        tx = await original(*args, **kwargs)
        if tx is not None:
            # Supply the optional fields without changing the mapped class.
            tx.__dict__.update(undo)
        return tx

    monkeypatch.setattr(transaction_service, "get_transaction", with_undo)
    before = await client.get(path, headers=auth_headers)
    assert before.status_code == 200
    for field in ("pair", "previous", "assigned"):
        name = f"transfer_category_{field}_id"
        undo[name] = uuid.uuid4()
        after = await client.get(path, headers=auth_headers)
        assert after.content == before.content
        assert after.headers["etag"] != before.headers["etag"]
        before = after
