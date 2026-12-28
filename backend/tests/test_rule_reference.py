import pytest


@pytest.mark.asyncio
async def test_rule_reference(client, auth_headers, test_categories):
    base = dict(name="One", conditions=[dict(field="description", op="contains", value="shop")],
                actions=[dict(op="set_category", value=str(test_categories[1].id))])
    ref = dict(external_source="Feed", external_id="007")
    url = "/api/rules"
    for invalid in ({"external_source": "Feed"}, {**ref, "external_id": " "}, {**ref, "external_source": " Feed"}):
        assert (await client.post(url, headers=auth_headers, json={**base, **invalid})).status_code == 422
    response = await client.post(url, headers=auth_headers, json={**base, **ref})
    assert response.status_code == 201, response.text
    target = url + "/" + response.json()["id"]
    assert (await client.patch(target, headers=auth_headers, json={"name": "Two"})).status_code == 200
    assert (await client.patch(target, headers=auth_headers, json={"external_id": None})).status_code == 422
    assert (await client.post(url, headers=auth_headers, json={**base, **ref})).status_code == 409
    assert (await client.post(url, headers=auth_headers, json=base)).status_code == 201
    rows = (await client.get(url, headers=auth_headers, params=ref)).json()
    assert [row["name"] for row in rows] == ["Two"]
    assert (await client.get(url, headers=auth_headers, params={"external_source": "feed"})).json() == []
    assert (await client.get(url, headers=auth_headers, params={"external_id": "007"})).status_code == 422
