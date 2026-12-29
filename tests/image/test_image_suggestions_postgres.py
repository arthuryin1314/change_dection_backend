import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest

from models.administrative_divisions import AdministrativeDivision
from models.images import Image
from tests.support.accounts import LEGACY_PASSWORD, VERIFIED_PHONE, authorization, login
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


def test_only_successful_saves_add_deduplicated_suggestions_for_the_current_account(account_database):
    client, _, _, _ = account_database
    owner = authorization(login(client, VERIFIED_PHONE))
    admin = authorization(login(client, "13900000072", LEGACY_PASSWORD))
    image_id = client.get("/api/images", headers=owner).json()["data"]["items"][0]["id"]
    image_path = f"/api/images/{image_id}"
    suggestion_path = "/api/images/suggestions"

    assert client.put(image_path, headers=owner, data={"regionCode": "NT-002", "resolutionX": "invalid"}).status_code == 422
    for region_code in (" NT-001 ", "NT-001"):
        response = client.put(image_path, headers=owner, data={"regionCode": region_code})
        assert response.status_code == 200
        assert response.json()["data"]["region_name"] is None

    query = {"field": "regionCode", "q": "NT-00"}
    owner_again = authorization(login(client, VERIFIED_PHONE))
    response = client.get(suggestion_path, headers=owner_again, params=query)
    assert response.status_code == 200
    assert [(item["value"], item["source"]) for item in response.json()["data"]["items"]] == [("NT-001", "personal")]
    assert client.get(suggestion_path, headers=admin, params=query).json()["data"]["items"] == []
    assert client.get(suggestion_path, params=query).status_code == 401

    response = client.put(image_path, headers=owner, data={"regionCode": ""})
    assert response.status_code == 200
    assert response.json()["data"]["region_code"] is None
    assert client.get(suggestion_path, headers=owner, params=query).json()["data"]["items"][0]["value"] == "NT-001"


def test_catalog_updates_change_suggestions_without_rewriting_the_saved_region_name(account_database):
    client, _, _, sessions = account_database
    headers = authorization(login(client, VERIFIED_PHONE))
    image_id = client.get("/api/images", headers=headers).json()["data"]["items"][0]["id"]
    image_path = f"/api/images/{image_id}"
    code = "320612"

    async def publish(version, name, updated_at):
        async with sessions.begin() as db:
            db.add(AdministrativeDivision(
                version=version, code=code, name=name, full_name=f"江苏省南通市{name}", parent_code="320600",
                level=3, provider="测试来源", source_url="https://example.test/catalog", updated_at=updated_at,
            ))

    def read_suggestions(query):
        response = client.get("/api/images/suggestions", params={"field": "regionCode", "q": query}, headers=headers)
        assert response.status_code == 200
        return response.json()["data"]["items"]

    asyncio.run(publish("2025-12-31", "通州区", date(2025, 12, 31)))
    assert read_suggestions("通州区")[0]["source"] == "division"

    selected = client.put(image_path, data={"regionCode": code, "regionVersion": "2025-12-31"}, headers=headers)
    assert selected.status_code == 200
    assert selected.json()["data"]["region_name"] == "江苏省南通市通州区"

    asyncio.run(publish("2026-12-31", "测试新区", date(2026, 12, 31)))
    latest = read_suggestions(code)
    assert latest == [{
        "value": code, "label": "江苏省南通市测试新区", "source": "personal",
        "version": "2026-12-31", "provider": "测试来源", "updated_at": "2026-12-31",
    }]

    response = client.put(image_path, data={"imageName": "改名", "regionCode": code}, headers=headers)
    assert response.status_code == 200
    assert response.json()["data"]["region_name"] == "江苏省南通市通州区"

    invalid = client.put(image_path, data={"regionCode": "999999", "regionVersion": "2026-12-31"}, headers=headers)
    assert invalid.status_code == 422
    assert read_suggestions("999999") == []
    assert client.get(image_path, headers=headers).json()["data"]["region_name"] == "江苏省南通市通州区"

    response = client.put(image_path, data={"regionCode": code, "regionVersion": "2026-12-31"}, headers=headers)
    assert response.status_code == 200
    assert response.json()["data"]["region_name"] == "江苏省南通市测试新区"


def test_concurrent_saves_of_two_images_share_one_personal_suggestion(account_database):
    client, _, _, sessions = account_database
    user = login(client, VERIFIED_PHONE)
    headers = authorization(user)
    first = client.get("/api/images", headers=headers).json()["data"]["items"][0]["id"]

    async def add_second_image():
        async with sessions.begin() as db:
            image = Image(user_id=user["userInfo"]["id"], image_name="另一个影像")
            db.add(image)
            await db.flush()
            return image.id

    second = asyncio.run(add_second_image())

    def save(image_id):
        return client.put(f"/api/images/{image_id}", headers=headers, data={"satellite": "本地定制卫星"})

    with ThreadPoolExecutor(max_workers=2) as workers:
        responses = list(workers.map(save, (first, second)))
    assert [response.status_code for response in responses] == [200, 200]
    response = client.get("/api/images/suggestions", headers=headers, params={"field": "satellite", "q": "定制卫星"})
    assert [item["value"] for item in response.json()["data"]["items"]] == ["本地定制卫星"]


def test_same_code_can_be_saved_as_an_official_selection_or_personal_project_code(account_database):
    client, _, _, sessions = account_database
    headers = authorization(login(client, VERIFIED_PHONE))
    image_id = client.get("/api/images", headers=headers).json()["data"]["items"][0]["id"]
    image_path = f"/api/images/{image_id}"
    code = "320612"
    version = "2025-12-31"

    async def publish():
        async with sessions.begin() as db:
            db.add(AdministrativeDivision(
                version=version, code=code, name="通州区", full_name="江苏省南通市通州区", parent_code="320600",
                level=3, provider="测试来源", source_url="https://example.test/catalog", updated_at=date(2025, 12, 31),
            ))

    asyncio.run(publish())

    def save(fields):
        response = client.put(image_path, data=fields, headers=headers)
        assert response.status_code == 200
        return response.json()["data"]

    assert save({"regionCode": code})["region_name"] is None
    assert save({"regionCode": code, "regionVersion": version})["region_name"] == "江苏省南通市通州区"
    assert save({"imageName": "改名", "regionCode": code})["region_name"] == "江苏省南通市通州区"
    assert save({"regionVersion": ""})["region_name"] == "江苏省南通市通州区"

    options = client.get("/api/images/suggestions", params={"field": "regionCode", "q": code}, headers=headers)
    assert options.status_code == 200
    assert {(item["value"], item["version"]) for item in options.json()["data"]["items"]} == {
        (code, version), (code, None),
    }

    switched = save({"regionCode": code, "regionVersion": ""})
    assert (switched["region_code"], switched["region_name"]) == (code, None)
