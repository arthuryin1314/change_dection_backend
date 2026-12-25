"""The business selector only accepts callable production land-cover versions."""


from tests.support.model_catalog import upload
from tests.support.model_package_fixtures import change_manifest
from tests.support.postgres import POSTGRES_MARKS

pytestmark = POSTGRES_MARKS


def test_business_catalog_filters_before_pagination_and_tracks_validation(uploads):
    connection, client, user, store = uploads
    ready = upload(client, model_name="可运行土地").json()["data"]
    upload(client, model_name="待验证土地")
    change = upload(client, change_manifest(), model_name="可运行变化").json()["data"]
    broken = upload(client, model_name="文件缺失土地").json()["data"]
    with connection.cursor() as cursor:
        for item in (ready, change, broken):
            cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s", ("sha256:" + "a" * 64, item["version_id"]))
            cursor.execute("UPDATE system_models SET production_version_id=%s WHERE id=%s", (item["version_id"], item["model_id"]))
        cursor.execute("SELECT storage_key FROM system_model_versions WHERE id=%s", (broken["version_id"],))
        storage_key, = cursor.fetchone()
    store.remove(storage_key)
    user.is_admin = False
    data = client.get("/api/models/list", params={"business": "land-cover", "pageSize": 1}).json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["id"] == ready["model_id"]
    assert data["items"][0]["business_capabilities"] == ["land-cover"]
    second = client.get("/api/models/list", params={"business": "land-cover", "pageSize": 1, "page": 2}).json()["data"]
    assert second["total"] == 1
    assert second["items"] == []
    general = client.get("/api/models/list", params={"pageSize": 1}).json()["data"]
    assert general["total"] == 4
    assert general["items"][0]["id"] == broken["model_id"]
    assert general["items"][0]["availability"] == "UNAVAILABLE"


def test_binary_business_catalog_lists_only_callable_production_models(uploads):
    connection, client, user, _ = uploads
    change = upload(client, change_manifest(alignment="first-grid-nearest/v1"), model_name="可用二值").json()["data"]
    upload(client, change_manifest(), model_name="待验证二值")
    land = upload(client, model_name="可用土地").json()["data"]
    with connection.cursor() as cursor:
        for item in (change, land):
            cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s",
                           ("sha256:" + "a" * 64, item["version_id"]))
            cursor.execute("UPDATE system_models SET production_version_id=%s WHERE id=%s",
                           (item["version_id"], item["model_id"]))
    user.is_admin = False
    response = client.get("/api/models/list", params={"business": "binary-change", "pageSize": 1})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["id"] == change["model_id"]
    assert data["items"][0]["production_version_id"] == change["version_id"]
    assert data["items"][0]["business_capabilities"] == ["binary-change"]
    assert data["can_manage"] is False
