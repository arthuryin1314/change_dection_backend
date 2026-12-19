"""Opt-in end-to-end Worker validation of formal ZIPs supplied from outside the backend."""
import asyncio
import json
import os
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml

from tests.support.postgres import CONTAINER_MARKS, schema_sessions


ROOT = Path(__file__).resolve().parents[1]
pytest_plugins = ("tests.support.formal_packages", "tests.test_model_package_upload_postgres")
pytestmark = CONTAINER_MARKS


def test_formal_upload_becomes_technically_available_and_first_production(uploads, formal_package_path):
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime, _command
    from model_worker.worker import BuildWorker

    connection, client, user, store = uploads
    with formal_package_path.open("rb") as source:
        response = client.post("/api/models/upload", data={"model_name": "DeepLabV3+（Xception）"},
                               files={"file": ("deeplab-xception-1.0.0.zip", source, "application/zip")})
    assert response.status_code == 200, response.text
    version = response.json()["data"]
    before = client.get("/api/models/list").json()["data"]["items"][0]
    assert before["production_version_id"] is None
    engine, sessions = schema_sessions(connection)
    jobs = store.root.parent / "jobs"

    async def process():
        try:
            assert await BuildWorker(sessions, store, DockerRuntime(WorkerConfig.read(
                ROOT / "model_worker/runtime-profiles.example.json")), jobs).run_once()
        finally:
            await engine.dispose()

    asyncio.run(process())
    path = f'/api/models/{version["model_id"]}/versions/{version["version_id"]}'
    diagnostics = client.get(path + "/diagnostics").json()["data"]
    assert diagnostics["status"] == "AVAILABLE", json.dumps(diagnostics, ensure_ascii=False)
    attempt = diagnostics["attempts"][0]
    assert attempt["result"]["valid_pixels"] == 62
    assert attempt["result"]["gpu_count"] == 1
    assert '"strict_weights": true' in attempt["logs"]
    assert '"model_device": "cuda:0"' in attempt["logs"]
    user.is_admin = False
    items = client.get("/api/models/list").json()["data"]["items"]
    assert len(items) == 1
    assert items[0]["model_name"] == "DeepLabV3+（Xception）"
    assert items[0]["production_version_id"] == version["version_id"]
    assert items[0]["version"]["version"] == "1.0.0"
    assert items[0]["version"]["status"] == "AVAILABLE"
    assert items[0]["business_capabilities"] == ["land-cover"]
    assert not list(jobs.iterdir())
    assert _command(["docker", "ps", "-aq", "--filter", "label=rs.model-validation=true"]).stdout.strip() == ""


def test_lcd_upload_is_available_in_binary_business_catalog(uploads, formal_lcd_package):
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime, _command
    from model_worker.worker import BuildWorker
    from services.model_packages import parse_model_package

    connection, client, user, store = uploads
    with formal_lcd_package.open("rb") as source, parse_model_package(source) as package:
        expected_valid_pixels = 44 if package.manifest.alignment is not None else 61
    with formal_lcd_package.open("rb") as source:
        response = client.post("/api/models/upload", data={"model_name": "LCD-Net"},
                               files={"file": (formal_lcd_package.name, source, "application/zip")})
    assert response.status_code == 200, response.text
    version = response.json()["data"]
    engine, sessions = schema_sessions(connection)
    jobs = store.root.parent / "jobs"

    async def process():
        try:
            assert await BuildWorker(sessions, store, DockerRuntime(WorkerConfig.read(
                ROOT / "model_worker/runtime-profiles.example.json")), jobs).run_once()
        finally:
            await engine.dispose()

    asyncio.run(process())
    path = f'/api/models/{version["model_id"]}/versions/{version["version_id"]}'
    diagnostics = client.get(path + "/diagnostics").json()["data"]
    assert diagnostics["status"] == "AVAILABLE", json.dumps(diagnostics, ensure_ascii=False)
    attempt = diagnostics["attempts"][0]
    assert attempt["result"]["valid_pixels"] == expected_valid_pixels
    assert attempt["result"]["gpu_count"] == 1
    assert '"strict_weights": true' in attempt["logs"]
    assert '"model_device": "cuda:0"' in attempt["logs"]
    for administrator in (True, False):
        user.is_admin = administrator
        item = client.get("/api/models/list").json()["data"]["items"][0]
        assert item["model_name"] == "LCD-Net" and item["model_type"] == "change-detection"
        assert item["version"]["status"] == "AVAILABLE"
        assert item["production_version_id"] == version["version_id"]
        assert item["business_capabilities"] == ["binary-change"]
        for query in ({"business": "land-cover"}, {"modelType": "land-cover"}):
            assert client.get("/api/models/list", params=query).json()["data"]["total"] == 0
    assert not list(jobs.iterdir())
    assert _command(["docker", "ps", "-aq", "--filter", "label=rs.model-validation=true"]).stdout.strip() == ""


@pytest.mark.parametrize("affected", ["hanet", "changer"])
def test_models_validate_fail_and_offline_independently_in_binary_business_catalog(uploads, affected, tmp_path):
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime
    from model_worker.worker import BuildWorker

    paths = {}
    for name in ("hanet", "changer"):
        variable = "WORKER_" + name.upper() + "_PACKAGE"
        if variable not in os.environ:
            pytest.skip("需显式指定正式包：" + variable)
        paths[name] = Path(os.environ[variable])
    connection, client, user, store = uploads
    versions = {}
    engine, sessions = schema_sessions(connection)
    jobs = store.root.parent / "jobs"

    async def process():
        try:
            return await BuildWorker(sessions, store, DockerRuntime(WorkerConfig.read(
                ROOT / "model_worker/runtime-profiles.example.json")), jobs).run_once()
        finally:
            await engine.dispose()

    def diagnostics(version):
        return client.get(f'/api/models/{version["model_id"]}/versions/{version["version_id"]}/diagnostics').json()["data"]

    for name, path in paths.items():
        with ZipFile(path) as archive:
            manifest = yaml.safe_load(archive.read("manifest.yml"))
        with path.open("rb") as stream:
            response = client.post("/api/models/upload", data={"model_name": "HANet" if name == "hanet" else "Changer"},
                                   files={"file": (name + ".zip", stream, "application/zip")})
        assert response.status_code == 200, response.text
        versions[name] = response.json()["data"]
        assert asyncio.run(process())
        record = diagnostics(versions[name])
        assert record["status"] == "AVAILABLE", json.dumps(record, ensure_ascii=False)
        # The alignment fixture overlaps by 7 × 7 cells, with five masked cells.
        expected_valid_pixels = 44 if manifest.get("alignment") is not None else 61
        assert record["attempts"][0]["result"]["valid_pixels"] == expected_valid_pixels
        assert record["attempts"][0]["result"]["gpu_count"] == 1
        assert '"strict_weights": true' in record["attempts"][0]["logs"]
    assert diagnostics(versions["hanet"])["image_digest"] == diagnostics(versions["changer"])["image_digest"]
    for administrator in (True, False):
        user.is_admin = administrator
        items = client.get("/api/models/list").json()["data"]["items"]
        assert {item["model_name"] for item in items} == {"HANet", "Changer"}
        for item in items:
            assert item["model_type"] == "change-detection" and item["business_capabilities"] == ["binary-change"]
            assert item["version"]["status"] == "AVAILABLE"
        for query in ({"business": "land-cover"}, {"modelType": "land-cover"}):
            assert client.get("/api/models/list", params=query).json()["data"]["total"] == 0
    user.is_admin = True
    # A new version's failure cannot mutate the other logical model or its production version.
    broken = tmp_path / "broken.zip"
    with ZipFile(paths[affected]) as source, ZipFile(broken, "w") as target:
        for name in source.namelist():
            content = source.read(name)
            if name == "manifest.yml":
                manifest = yaml.safe_load(content)
                manifest["version"] = "broken-1"
                content = yaml.safe_dump(manifest, allow_unicode=True).encode("utf-8")
            elif name == "adapter.py":
                content = b"raise RuntimeError('ticket64 controlled validation failure')\n"
            target.writestr(name, content)
    with broken.open("rb") as stream:
        response = client.post('/api/models/upload', data={"model_id": versions[affected]["model_id"]},
                               files={"file": ("broken.zip", stream, "application/zip")})
    assert response.status_code == 200, response.text
    assert asyncio.run(process())
    assert diagnostics(response.json()["data"])["status"] == "VALIDATION_FAILED"
    other = "changer" if affected == "hanet" else "hanet"
    assert diagnostics(versions[other])["status"] == "AVAILABLE"
    version = versions[affected]
    response = client.post(f'/api/models/{version["model_id"]}/versions/{version["version_id"]}/offline')
    assert response.status_code == 200, response.text
    assert diagnostics(version)["status"] == "OFFLINE"
    assert diagnostics(versions[other])["status"] == "AVAILABLE"
    item = next(item for item in client.get("/api/models/list").json()["data"]["items"]
                if item["id"] == versions[other]["model_id"])
    assert item["production_version_id"] == versions[other]["version_id"]
    assert not list(jobs.iterdir())
