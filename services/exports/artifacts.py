import logging
import os
from collections.abc import Awaitable, Callable
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

import fiona
from sqlalchemy.ext.asyncio import AsyncSession

from schemas.exports.contracts import ExportFormat, ExportSource
from services.binary_change.vector_export import get_vector_source as binary_source
from services.change.errors import ChangeResultError
from services.change.vector_export import (
    ClassificationChangeVectorSource,
    get_vector_source as classification_change_source,
    verify_legacy_vector_source,
)
from services.exports.sources import VectorSource
from services.exports import storage
from services.identification.vector_export import get_vector_source as identification_source
from utils.content_hash import ContentHash, resolve_stable_content_sha256


MISSING_PRODUCT = "已生成的矢量文件不可用，请重新生成。"
SOURCE_CHANGED = "原结果已更新，请重新生成矢量文件。"
logger = logging.getLogger(__name__)
_SOURCE_LOADERS = {
    "identification": identification_source,
    "classification_change": classification_change_source,
    "binary_change": binary_source,
}


class ExportError(Exception):
    def __init__(self, status: int, message: str, *, error_code: str | None = None, data: dict | None = None):
        super().__init__(message)
        self.status = status
        self.data = {"error_code": error_code} if error_code is not None else data
        self.error_code = self.data.get("error_code") if self.data is not None else None


async def get_source(db: AsyncSession, user_id: int, source: ExportSource, result_id: str) -> VectorSource:
    data = await _SOURCE_LOADERS[source](db, user_id, result_id)
    if data is None:
        raise ExportError(404, "成功结果不存在或无权访问。")
    return data


def require_generation_available(source: VectorSource) -> None:
    block = source.generation_block
    if block is not None:
        raise ExportError(block.status, block.message, error_code=block.error_code)


def generation_verifier(source: VectorSource) -> Callable[[AsyncSession, int, str], Awaitable[None]] | None:
    if isinstance(source, ClassificationChangeVectorSource) and source.needs_legacy_verification:
        return _verify_classification_change_source
    return None


async def _verify_classification_change_source(db: AsyncSession, user_id: int, result_id: str) -> None:
    try:
        await verify_legacy_vector_source(db, user_id, result_id)
    except ChangeResultError as exc:
        raise ExportError(exc.status, str(exc), error_code=(exc.data or {}).get("error_code")) from exc


def directory(export_id: int) -> Path:
    return Path(os.environ.get("VECTOR_EXPORT_DIR", "uploads/vector_exports")).resolve() / str(export_id)


def extension(file_format: ExportFormat) -> str:
    return "gpkg" if file_format == "gpkg" else "zip"


def product(export_id: int, file_format: ExportFormat) -> Path:
    return directory(export_id) / f"vector.{extension(file_format)}"


def remove(export_id: int) -> None:
    storage.remove_directory(directory(export_id))


def build(source: VectorSource, export_id: int, file_format: ExportFormat) -> ContentHash:
    # A hard shutdown can leave staging data. Only the Web process publishes the final file.
    final_path = product(export_id, file_format)
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as process:
        if final_path.is_file():
            try:
                content = process.submit(_verify_product, final_path, file_format).result()
            except (OSError, ValueError, BadZipFile, fiona.errors.FionaError):
                pass
            else:
                for staging in final_path.parent.glob(".staging-*"):
                    try:
                        storage.remove_directory(staging)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        logger.warning("恢复时清理矢量暂存文件失败 export_id=%s errno=%s", export_id, exc.errno)
                return content
        remove(export_id)
        final_path.parent.mkdir(parents=True)
        with TemporaryDirectory(prefix=".staging-", dir=final_path.parent) as stage:
            path, content = process.submit(_generate, source, Path(stage), file_format).result()
            os.replace(path, final_path)
    return content


def _generate(source: VectorSource, stage: Path, file_format: ExportFormat) -> tuple[Path, ContentHash]:
    path = source.generate(stage, file_format)
    return path, _verify_product(path, file_format)


def _verify_product(path: Path, file_format: ExportFormat) -> ContentHash:
    if file_format == "shp":
        with ZipFile(path) as archive:
            members = archive.namelist()
            layers = [name for name in members if name.endswith(".shp") and Path(name).name == name]
            if len(layers) != 1:
                raise ValueError("Shapefile 压缩包缺少唯一图层。")
            base = Path(layers[0])
            expected = {base.with_suffix(ext).name for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg")}
            if set(members) != expected or len(members) != len(expected) or archive.testzip() is not None:
                raise ValueError("Shapefile 压缩包不完整。")
        vector = f"zip://{path}!{base}"
    else:
        vector = str(path)
    with fiona.open(vector) as layer:
        if not layer.crs or not layer.schema["properties"]:
            raise ValueError("矢量成果缺少坐标系或属性。")
    sha256, identity = resolve_stable_content_sha256(path)
    if identity.size == 0:
        raise ValueError("矢量文件为空。")
    return ContentHash(sha256, identity.size, identity.mtime_ns)
