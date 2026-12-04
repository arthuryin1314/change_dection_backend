"""The business selector only accepts callable production land-cover versions."""
import os

import pytest

from tests.test_model_package_upload_postgres import uploads, upload  # noqa: F401
from tests.model_package_fixtures import change_manifest

pytest_plugins = ("tests.test_system_model_catalog_postgres",)
pytestmark = pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="需要隔离 PostgreSQL")


def test_business_catalog_filters_before_pagination_and_tracks_validation(uploads):
    connection, client, _, _ = uploads
    ready = upload(client, model_name="可运行土地").json()["data"]
    upload(client, model_name="待验证土地")
    change = upload(client, change_manifest(), model_name="可运行变化").json()["data"]
    with connection.cursor() as cursor:
        for item in (ready, change):
            cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s", ("sha256:" + "a" * 64, item["version_id"]))
            cursor.execute("UPDATE system_models SET production_version_id=%s WHERE id=%s", (item["version_id"], item["model_id"]))
    data = client.get("/api/models/list", params={"business": "land-cover", "pageSize": 1}).json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["id"] == ready["model_id"]
    assert data["items"][0]["business_capabilities"] == ["land-cover"]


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
