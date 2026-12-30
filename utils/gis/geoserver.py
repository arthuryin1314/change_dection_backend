import asyncio
import httpx
import os
import xml.etree.ElementTree as ET
from pathlib import Path


_required_env_vars = ("GEOSERVER_URL", "GEOSERVER_USER", "GEOSERVER_PASSWORD", "GEOSERVER_WORKSPACE")
missing_env_vars = [name for name in _required_env_vars if not os.environ.get(name)]
if missing_env_vars:
    raise RuntimeError(
        "以下 GeoServer 环境变量必须通过环境变量设置且不能为空: "
        + ", ".join(missing_env_vars)
    )

GEOSERVER_URL = os.environ["GEOSERVER_URL"].rstrip("/")
GEOSERVER_USER = os.environ["GEOSERVER_USER"]
GEOSERVER_PASSWORD = os.environ["GEOSERVER_PASSWORD"]
GEOSERVER_WORKSPACE = os.environ["GEOSERVER_WORKSPACE"]

_AUTH     = (GEOSERVER_USER, GEOSERVER_PASSWORD)
_XML_HDR  = {"Content-Type": "application/xml"}
_REQUEST_TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0)
_RETRYABLE_STATUS_CODES = {429, 502, 503, 504}
_RETRYABLE_METHODS = {"GET", "HEAD", "OPTIONS"}
_MAX_RETRIES = 3
_BASE_RETRY_DELAY_SECONDS = 0.5


class GeoServerRequestError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.retryable = status is None or status == 429 or status >= 500


class GeoServerStoreConflictError(GeoServerRequestError):
    """The batch name was found on a store belonging to a different original."""


async def _req(method: str, url: str, *, retry_reads: bool = True, **kwargs) -> httpx.Response:
    method = method.upper()
    can_retry = retry_reads and method in _RETRYABLE_METHODS
    last_error: Exception | None = None
    last_response: httpx.Response | None = None

    async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
        for attempt in range(_MAX_RETRIES):
            try:
                response = await client.request(method, url, auth=_AUTH, **kwargs)

                if response.status_code in _RETRYABLE_STATUS_CODES:
                    last_response = response
                    if can_retry and attempt < _MAX_RETRIES - 1:
                        await asyncio.sleep(_BASE_RETRY_DELAY_SECONDS * (2 ** attempt))
                        continue
                    break

                return response
            except httpx.RequestError as exc:
                last_error = exc
                if not can_retry or attempt >= _MAX_RETRIES - 1:
                    break
                await asyncio.sleep(_BASE_RETRY_DELAY_SECONDS * (2 ** attempt))

    if last_response is not None:
        response_text = (last_response.text or "").strip()
        if len(response_text) > 300:
            response_text = response_text[:300] + "..."
        detail = (
            f"; 最后状态码: {last_response.status_code}"
            + (f"; 响应: {response_text}" if response_text else "")
        )
    elif last_error is not None:
        detail = f"; 最后错误: {last_error.__class__.__name__}: {last_error}"
    else:
        detail = ""

    raise GeoServerRequestError(
        f"GeoServer 请求失败: {method} {url}{detail}",
        status=last_response.status_code if last_response is not None else None,
    ) from last_error


async def _ensure_workspace() -> None:
    resp = await _req("GET", f"{GEOSERVER_URL}/rest/workspaces/{GEOSERVER_WORKSPACE}", retry_reads=False)
    if resp.status_code == 404:
        r = await _req(
            "POST",
            f"{GEOSERVER_URL}/rest/workspaces",
            content=f"<workspace><name>{GEOSERVER_WORKSPACE}</name></workspace>",
            headers=_XML_HDR,
        )
        if r.status_code not in (200, 201, 409):
            raise GeoServerRequestError(f"创建工作区失败 [{r.status_code}]: {r.text}", status=r.status_code)
    elif resp.status_code != 200:
        raise GeoServerRequestError(f"查询工作区失败 [{resp.status_code}]: {resp.text}", status=resp.status_code)


def _to_geoserver_path(tif_path: Path) -> str:
    """
    把 Windows 绝对路径转成 GeoServer file: URL。
    Path.as_posix() 会把反斜杠转为正斜杠：
      E:\\change_detection\\...\\xxx.tif
      → file:///E:/change_detection/.../xxx.tif
    """
    posix = tif_path.absolute().as_posix()   # E:/change_detection/.../xxx.tif
    return f"file:///{posix}"                # file:///E:/change_detection/.../xxx.tif


def _build_coverage_store_xml(layer_name: str, workspace: str, file_url: str) -> str:
    root = ET.Element("coverageStore")
    ET.SubElement(root, "name").text = layer_name
    ET.SubElement(root, "workspace").text = workspace
    ET.SubElement(root, "enabled").text = "true"
    ET.SubElement(root, "type").text = "GeoTIFF"
    ET.SubElement(root, "url").text = file_url
    return ET.tostring(root, encoding="unicode")


def _build_coverage_xml(layer_name: str, native_name: str | None = None) -> str:
    root = ET.Element("coverage")
    ET.SubElement(root, "name").text = layer_name
    ET.SubElement(root, "title").text = layer_name
    ET.SubElement(root, "enabled").text = "true"
    if native_name is not None:
        ET.SubElement(root, "nativeName").text = native_name
    return ET.tostring(root, encoding="unicode")


async def _get_rest_resource(url: str) -> ET.Element | None:
    response = await _req("GET", url, retry_reads=False)
    if response.status_code != 200:
        return None
    try:
        return ET.fromstring(response.content)
    except ET.ParseError as exc:
        raise GeoServerRequestError("GeoServer 返回了无法读取的资源信息", status=502) from exc


async def publish_geotiff_layer(tif_path: Path, layer_name: str) -> str:
    """
    同机 Windows：让 GeoServer 直接读取本地 TIF 文件路径，发布为图层。
    返回图层的 WMS GetMap URL 前缀。
    """
    await _ensure_workspace()

    file_url = _to_geoserver_path(tif_path)
    stores_url = f"{GEOSERVER_URL}/rest/workspaces/{GEOSERVER_WORKSPACE}/coveragestores"
    store_url = f"{stores_url}/{layer_name}"
    coverages_url = f"{store_url}/coverages"

    # ── Step 1：创建 CoverageStore ─────────────────────────────────────
    store_xml = _build_coverage_store_xml(
        layer_name=layer_name,
        workspace=GEOSERVER_WORKSPACE,
        file_url=file_url,
    )

    resp = await _req("POST", stores_url, content=store_xml, headers=_XML_HDR)
    if resp.status_code not in (200, 201):
        existing = await _get_rest_resource(f"{store_url}.xml") if resp.status_code in (409, 500) else None
        if existing is None:
            raise GeoServerRequestError(f"创建 CoverageStore 失败 [{resp.status_code}]: {resp.text}", status=resp.status_code)
        if (existing.tag != "coverageStore" or existing.findtext("name") != layer_name
                or existing.findtext("type") != "GeoTIFF" or existing.findtext("url") != file_url):
            raise GeoServerStoreConflictError(f"CoverageStore 与本批原图不符: {layer_name}", status=409)

    # ── Step 2：发布 Coverage（图层） ──────────────────────────────────
    # GeoTIFF 的原生 coverage 名通常来自文件名（不含扩展名），
    # 不能直接用业务图层名，否则可能报 coverageName not supported。
    native_name = tif_path.stem
    coverage_xml = _build_coverage_xml(layer_name=layer_name, native_name=native_name)

    resp = await _req("POST", coverages_url, content=coverage_xml, headers=_XML_HDR)
    if resp.status_code not in (200, 201, 409) and "not supported" in resp.text.lower():
        # Some GeoServer readers publish their native coverage without an explicit name.
        resp = await _req("POST", coverages_url, content=_build_coverage_xml(layer_name), headers=_XML_HDR)
    if resp.status_code in (200, 201):
        return build_wms_url(layer_name)
    if resp.status_code in (409, 500):
        coverage = await _get_rest_resource(f"{coverages_url}/{layer_name}.xml")
        if coverage is not None and coverage.tag == "coverage" and coverage.findtext("name") == layer_name:
            layer = await _get_rest_resource(f"{GEOSERVER_URL}/rest/layers/{GEOSERVER_WORKSPACE}:{layer_name}.xml")
            if layer is not None and layer.tag == "layer" and layer.findtext("name") == layer_name:
                return build_wms_url(layer_name)

    raise GeoServerRequestError(f"发布 Coverage 失败 [{resp.status_code}]: {resp.text}", status=resp.status_code)


def build_wms_url(layer_name: str) -> str:
    return (
        f"{GEOSERVER_URL}/{GEOSERVER_WORKSPACE}/wms"
        f"?service=WMS&version=1.1.0&request=GetMap"
        f"&layers={GEOSERVER_WORKSPACE}:{layer_name}"
        f"&format=image/png"
    )


class MapRenderError(RuntimeError):
    pass


async def render_wms_png(
    http: httpx.AsyncClient,
    layer: str,
    bbox: tuple[float, float, float, float],
    width: int,
    height: int,
) -> bytes:
    try:
        response = await http.get(
            f"{GEOSERVER_URL}/{GEOSERVER_WORKSPACE}/wms",
            auth=_AUTH,
            follow_redirects=False,
            params={
                "service": "WMS",
                "version": "1.1.1",
                "request": "GetMap",
                "layers": f"{GEOSERVER_WORKSPACE}:{layer}",
                "styles": "",
                "srs": "EPSG:3857",
                "bbox": ",".join(map(str, bbox)),
                "width": width,
                "height": height,
                "format": "image/png",
                "transparent": "TRUE",
                "exceptions": "application/vnd.ogc.se_xml",
            },
        )
    except httpx.RequestError as exc:
        raise MapRenderError("GeoServer GetMap request failed") from exc
    media_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    if response.status_code != 200 or media_type != "image/png" or not response.content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise MapRenderError(f"GeoServer GetMap did not return a PNG (status {response.status_code})")
    return response.content


async def delete_geotiff_layer(layer_name: str) -> None:
    response = await _req(
        "DELETE",
        f"{GEOSERVER_URL}/rest/workspaces/{GEOSERVER_WORKSPACE}"
        f"/coveragestores/{layer_name}?recurse=true",
    )
    if response.status_code not in (200, 202, 404):
        raise RuntimeError(f"删除 CoverageStore 失败 [{response.status_code}]: {response.text}")
