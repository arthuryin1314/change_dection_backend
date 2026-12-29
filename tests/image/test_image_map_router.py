from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image as PngImage
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from config.db_config import get_db
from models.images import Image
from models.users import User
from router.image.routes import router
from services.image import storage
from services.image.content import capture_content
from utils.content_hash import resolve_stable_content_sha256
from utils.gis import geoserver
from utils.security import jwt_utils
from utils.security.jwt_utils import create_access_token
from utils.web.exception_handler import register_exception_handlers


pytestmark = pytest.mark.http
PARAMS = {"layer_name": "river", "bbox": "1,2,3,4", "width": 256, "height": 256}
MAP_PATH = "/api/images/12/map"


@pytest.fixture
def image_map(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'images.db'}")
    User.__table__.create(engine)
    Image.__table__.create(engine)
    with Session(engine) as db:
        db.add_all([
            User(id=user_id, username=f"user-{user_id}", phone=str(user_id), password="unused", is_admin=is_admin)
            for user_id, is_admin in [(1, False), (2, False), (3, True)]
        ])
        db.add(Image(id=12, user_id=1, image_name="河流", layer_name="river", wms_url="http://unused.invalid/wms"))
        db.commit()

    async def test_db():
        with Session(engine) as db:
            async def execute(statement):
                return db.execute(statement)

            async def rollback():
                db.rollback()

            yield SimpleNamespace(execute=execute, rollback=rollback)

    image_bytes = BytesIO()
    PngImage.new("RGBA", (256, 256), (1, 2, 3, 255)).save(image_bytes, format="PNG")
    png = image_bytes.getvalue()
    requests = []
    upstream = SimpleNamespace(response=None)

    def render(request):
        requests.append(request)
        if upstream.response is not None:
            return upstream.response(request)
        return httpx.Response(200, content=png, headers={"Content-Type": "image/png"})

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(transport=httpx.MockTransport(render)) as client:
            app.state.geoserver_map_http = client
            yield

    monkeypatch.setattr(geoserver, "GEOSERVER_URL", "http://maps.example.test/geoserver")
    monkeypatch.setattr(geoserver, "GEOSERVER_WORKSPACE", "private_maps")
    monkeypatch.setattr(storage, "IMAGE_DIR", tmp_path)
    monkeypatch.setattr(jwt_utils, "_get_jwt_settings", lambda: ("test-map-jwt-signing-key" * 2, "HS256", 24))
    app = FastAPI(lifespan=lifespan)
    app.include_router(router)
    register_exception_handlers(app)
    app.dependency_overrides[get_db] = test_db
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, png=png, requests=requests, engine=engine, upstream=upstream)
    engine.dispose()


def auth(user_id):
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


def test_owner_renders_a_png_via_the_configured_private_workspace(image_map):
    response = image_map.client.get(
        MAP_PATH,
        params=PARAMS | {"url": "http://unused.invalid/wms", "layers": "different_layer", "tiled": "true"},
        headers=auth(1),
    )

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "image/png"
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.content == image_map.png
    [request] = image_map.requests
    assert request.url.host == "maps.example.test"
    assert request.url.path == "/geoserver/private_maps/wms"
    assert dict(request.url.params) == {
        "service": "WMS", "version": "1.1.1", "request": "GetMap", "layers": "private_maps:river",
        "styles": "", "srs": "EPSG:3857", "bbox": "1.0,2.0,3.0,4.0", "width": "256", "height": "256",
        "format": "image/png", "transparent": "TRUE", "exceptions": "application/vnd.ogc.se_xml",
    }
    assert request.headers["Authorization"].startswith("Basic ")


def test_owner_url_replay_requires_the_current_owner_and_login(image_map):
    owner_headers = auth(1)
    get = image_map.client.get
    assert get(MAP_PATH, params=PARAMS, headers=owner_headers).status_code == 200
    assert get(MAP_PATH, params=PARAMS).status_code == 401
    assert get(MAP_PATH, params=PARAMS, headers=auth(2)).status_code == 404
    assert get(MAP_PATH, params=PARAMS, headers=auth(3)).status_code == 404
    with Session(image_map.engine) as db:
        db.get(User, 1).token_version = 1
        db.commit()
    assert get(MAP_PATH, params=PARAMS, headers=owner_headers).status_code == 401
    assert len(image_map.requests) == 1


def test_legacy_layer_republication_and_delete_end_access_with_the_old_map_url(image_map):
    get = image_map.client.get
    headers = auth(1)
    legacy = "330100_河流_12"
    with Session(image_map.engine) as db:
        image = db.get(Image, 12)
        image.layer_name = image.wms_url = None
        image.legacy_layer_name = legacy
        db.commit()
    old_params = PARAMS | {"layer_name": legacy}
    assert get(MAP_PATH, params=old_params, headers=headers).status_code == 200
    assert image_map.requests[-1].url.params["layers"] == f"private_maps:{legacy}"

    with Session(image_map.engine) as db:
        db.get(Image, 12).layer_name = "river"
        db.commit()
    assert get(MAP_PATH, params=old_params, headers=headers).status_code == 409
    assert get(MAP_PATH, params=PARAMS, headers=headers).status_code == 200

    with Session(image_map.engine) as db:
        db.add(Image(id=13, user_id=1, image_name="山脉", layer_name="mountain"))
        db.delete(db.get(Image, 12))
        db.commit()
    assert get(MAP_PATH, params=PARAMS, headers=headers).status_code == 404
    assert get("/api/images/13/map", params=PARAMS | {"layer_name": "mountain"}, headers=headers).status_code == 200
    assert len(image_map.requests) == 3


def test_map_content_version_and_current_file_identity_are_required(image_map, tmp_path):
    get = image_map.client.get
    headers = auth(1)
    original = tmp_path / "image.tif"
    original.write_bytes(b"first raster fixture")
    digest, identity = resolve_stable_content_sha256(original)
    content = capture_content(original, digest, identity)
    version = "a" * 32
    with Session(image_map.engine) as db:
        image = db.get(Image, 12)
        image.img_path = str(original)
        for field, value in content.fields(version).items():
            setattr(image, field, value)
        db.commit()

    assert get(MAP_PATH, params=PARAMS, headers=headers).status_code == 409
    assert get(MAP_PATH, params=PARAMS | {"content_version": "b" * 32}, headers=headers).status_code == 409
    assert get(MAP_PATH, params=PARAMS | {"content_version": version}, headers=headers).status_code == 200
    original.write_bytes(b"changed raster fixture payload")
    assert get(MAP_PATH, params=PARAMS | {"content_version": version}, headers=headers).status_code == 409
    assert get(MAP_PATH, params=PARAMS, headers=headers).status_code == 409
    assert len(image_map.requests) == 1


@pytest.mark.parametrize("invalid", [
    {"layer_name": "river,mountain"},
    {"layer_name": "different:river"},
    {"bbox": "1,2,NaN,4"},
    {"bbox": "5,2,3,4"},
    {"bbox": "1,2,3"},
    {"width": 0},
    {"height": 2049},
    {"content_version": ""},
])
def test_bad_map_input_does_not_call_geoserver(image_map, invalid):
    response = image_map.client.get(MAP_PATH, params=PARAMS | invalid, headers=auth(1))

    assert response.status_code == 422
    assert not image_map.requests


@pytest.mark.parametrize("upstream", ["xml", "not-png", "timeout", "redirect"])
def test_map_failure_is_sanitized_and_a_new_request_recovers(image_map, upstream):
    def fail(request):
        if upstream == "timeout":
            raise httpx.ReadTimeout("private detail", request=request)
        if upstream == "redirect":
            return httpx.Response(302, headers={"Location": "http://unused.invalid/wms"})
        media_type = "text/xml" if upstream == "xml" else "image/png"
        return httpx.Response(200, content=b"private detail", headers={"Content-Type": media_type})

    image_map.upstream.response = fail
    failed = image_map.client.get(MAP_PATH, params=PARAMS, headers=auth(1))
    assert failed.status_code == 502
    assert failed.headers["Cache-Control"] == "private, no-store"
    assert "private detail" not in failed.text
    assert "地图服务暂时无法加载这张影像" in failed.json()["message"]

    image_map.upstream.response = None
    assert image_map.client.get(MAP_PATH, params=PARAMS, headers=auth(1)).status_code == 200
    assert len(image_map.requests) == 2
