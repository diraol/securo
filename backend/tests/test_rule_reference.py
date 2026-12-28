import pytest
from sqlalchemy import select

from app.models.rule import Rule
from app.services import backup_service


@pytest.mark.asyncio
async def test_rule_reference(client, auth_headers, viewer_auth_headers, test_categories):
    base = dict(
        name="One",
        conditions=[dict(field="description", op="contains", value="shop")],
        actions=[dict(op="set_category", value=str(test_categories[1].id))],
    )
    ref = dict(external_source="Feed", external_id="007")
    url = "/api/rules"
    for invalid in (
        {"external_source": "Feed"},
        {"external_id": "007"},
        {**ref, "external_id": " "},
        {**ref, "external_source": " Feed"},
        {**ref, "external_source": "x" * 101},
        {**ref, "external_id": "x" * 256},
    ):
        assert (
            await client.post(url, headers=auth_headers, json={**base, **invalid})
        ).status_code == 422
    response = await client.post(url, headers=auth_headers, json={**base, **ref})
    assert response.status_code == 201, response.text
    target = url + "/" + response.json()["id"]
    assert (await client.patch(target, headers=auth_headers, json=ref)).status_code == 200
    assert (await client.patch(target, headers=auth_headers, json={"name": "Two"})).status_code == 200
    for change in (
        {"external_id": None},
        {"external_source": None, "external_id": None},
        {**ref, "external_source": "feed"},
        {**ref, "external_id": "7"},
    ):
        assert (await client.patch(target, headers=auth_headers, json=change)).status_code == 422
    conflict = await client.post(url, headers=auth_headers, json={**base, **ref})
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "rule_external_reference_conflict"
    personal = await client.post(url, headers=auth_headers, json=base)
    assert personal.status_code == 201
    assert personal.json()["external_id"] is personal.json()["external_source"] is None
    assert (
        await client.patch(url + "/" + personal.json()["id"], headers=auth_headers, json=ref)
    ).status_code == 422
    assert (
        await client.post(
            url,
            headers=auth_headers,
            json={**base, **ref, "name": "Three", "external_source": "feed"},
        )
    ).status_code == 201
    assert (
        await client.post(
            url, headers=auth_headers, json={**base, **ref, "name": "Four", "external_id": "7"}
        )
    ).status_code == 201
    rows = (await client.get(url, headers=viewer_auth_headers, params=ref)).json()
    assert [(row["name"], row["external_id"]) for row in rows] == [("Two", "007")]
    assert (
        await client.patch(target, headers=viewer_auth_headers, json={"name": "Edit"})
    ).status_code == 403
    assert (
        await client.post(url, headers=viewer_auth_headers, json={**base, **ref})
    ).status_code == 403
    collection = await client.get(url, headers=auth_headers, params={"external_source": "Feed"})
    assert {row["name"] for row in collection.json()} == {"Two", "Four"}
    for params in ({"external_id": "007"}, {"external_source": ""}, {**ref, "external_id": "007 "}):
        assert (await client.get(url, headers=auth_headers, params=params)).status_code == 422


@pytest.mark.asyncio
async def test_reference_is_scoped_to_workspace(client, auth_headers):
    ref = {"external_source": "feed", "external_id": "007"}
    rule = {
        **ref,
        "name": "Shop",
        "conditions": [{"field": "description", "op": "contains", "value": "shop"}],
        "actions": [{"op": "set_description", "value": "Shop"}],
    }
    url = "/api/rules"
    original = await client.post(url, headers=auth_headers, json=rule)
    assert original.status_code == 201
    workspace = await client.post(
        "/api/workspaces", headers=auth_headers, json={"name": "Separate", "self_membership": True}
    )
    assert workspace.status_code == 201
    headers = {**auth_headers, "X-Workspace-Id": workspace.json()["id"]}
    assert (await client.get(url, headers=headers, params=ref)).json() == []
    other = await client.post(url, headers=headers, json=rule)
    assert other.status_code == 201
    target = url + "/" + original.json()["id"]
    assert (await client.patch(target, headers=headers, json={"name": "Edit"})).status_code == 404
    for scope, expected in ((auth_headers, original), (headers, other)):
        rows = (await client.get(url, headers=scope, params=ref)).json()
        assert [(row["id"], row["name"]) for row in rows] == [(expected.json()["id"], "Shop")]


@pytest.mark.asyncio
async def test_portable_rules_have_no_references(client, auth_headers, test_categories):
    ref = {"external_source": "feed", "external_id": "007"}
    rule = {
        "name": "Shop",
        **ref,
        "conditions": [{"field": "description", "op": "contains", "value": "shop"}],
        "actions": [{"op": "set_category", "value": str(test_categories[1].id)}],
    }
    created = await client.post("/api/rules", headers=auth_headers, json=rule)
    assert created.status_code == 201
    payload = (await client.get("/api/rules/export", headers=auth_headers)).json()
    template = payload["rules"][0]
    assert not ref.keys() & template.keys()
    template.update(ref)
    result = await client.post(
        "/api/rules/import", headers=auth_headers, json={"payload": payload, "overwrite": True}
    )
    assert result.json()["imported"] == 1
    restored = (await client.get("/api/rules", headers=auth_headers)).json()[0]
    assert restored["id"] != created.json()["id"]
    assert restored["external_id"] is restored["external_source"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(backup_service.BackupRestoreMode))
async def test_restore_preserves_opaque_rule_references(
    session, test_user, test_workspace, test_rules, mode
):
    rule = test_rules[0]
    rule.external_source = "Feed"
    rule.external_id = str(rule.id)
    original_id = rule.id
    await session.commit()
    data = await backup_service.build_backup_zip(
        session, test_workspace, content=backup_service.BackupContent.both
    )
    result = await backup_service.restore_backup_bytes(
        session,
        data=data,
        target_user_id=test_user.id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.both,
        mode=mode,
        confirmation="RESTORE",
    )
    session.expire_all()
    restored = await session.scalar(
        select(Rule).where(Rule.workspace_id == result.workspace_id, Rule.external_source == "Feed")
    )
    assert restored.external_id == str(original_id)
    if mode == backup_service.BackupRestoreMode.new_workspace:
        assert restored.id != original_id
        assert await session.get(Rule, original_id) is not None


@pytest.mark.asyncio
async def test_invalid_backup_reference_rolls_back(
    client, auth_headers, test_workspace, test_rules
):
    row = backup_service._serialize_model(test_rules[0])
    row["external_source"] = "feed"
    archive = backup_service.build_backup_archive(
        {
            "metadata.json": {
                "format_version": backup_service.FORMAT_VERSION,
                "workspace_id": str(test_workspace.id),
                "workspace_name": test_workspace.name,
                "content": "configuration",
            },
            "rules.json": [row],
        }
    )
    response = await client.post(
        "/api/backups/restore-upload",
        headers=auth_headers,
        files={"file": ("backup.zip", archive, "application/zip")},
        data={"content": "configuration", "mode": "current_workspace", "confirmation": "RESTORE"},
    )
    assert response.status_code == 400
    assert "reference" in response.json()["detail"]
    rules = (await client.get("/api/rules", headers=auth_headers)).json()
    assert len(rules) == 3
    assert all(rule["external_source"] is None for rule in rules)
