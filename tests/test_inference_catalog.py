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
