import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from pyproj.exceptions import CRSError as ProjectionError
from rasterio.errors import RasterioError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from crud.identification import results as crud_results
from schemas.identification.status import FAILED, SUCCEEDED
from services.identification.artifacts import check_artifacts
from services.identification.errors import (
    IdentificationBusyError,
    IdentificationConflictError,
    IdentificationInternalError,
    IdentificationInvalidError,
    IdentificationNotFoundError,
)
from services.identification.vector_export import (
    InvalidIdentificationRasterError, MissingIdentificationRasterError, export_identification_vector,
)
from utils.gis.classification_area import summarize_classification_area_m2, validate_class_area_m2
from utils.gis.classification_render import RenderBoundsError, render_classification_png
from utils.gis.classification_result_lock import classification_raster_read_lock
from utils.gis.classification_storage import is_stored_classification_reusable
from utils.gis.raster_vector_export import VectorFormat


logger = logging.getLogger(__name__)
# Bound each operation's allocations without queuing viewport reads behind whole-image work.
_area_scan_slots = asyncio.Semaphore(1)
_vector_export_slots = asyncio.Semaphore(1)
classification_render_slots = asyncio.Semaphore(2)


def _serialize_area(
    result_id,
    identity_sha256,
    status,
    values,
    completed_at,
    failure_detail=None,
):
    return {
        "result_id": result_id,
        "identity_sha256": identity_sha256,
        "area_status": status,
        "class_area_m2": values,
        "area_completed_at": completed_at.isoformat() if completed_at is not None else None,
        "area_failure_detail": failure_detail,
    }


async def calculate_areas(
    db: AsyncSession, result_id: str, user_id: int, identity_sha256: str,
) -> tuple[dict, bool]:
    row = await _get_area_result(db, result_id, user_id, identity_sha256)
    if row.area_status == SUCCEEDED:
        areas = validate_class_area_m2(row.class_area_m2)
        return _serialize_area(row.id, identity_sha256, SUCCEEDED, areas, row.area_completed_at), True
    # Requests waiting for the raster scanner do not hold a database connection.
    await db.rollback()
    async with _area_scan_slots:
        try:
            if not await crud_results.try_area_guard(db, user_id, scanning=True):
                raise IdentificationConflictError("账号正在注销，暂时无法统计面积")
            return await _calculate_areas(db, result_id, user_id, identity_sha256)
        finally:
            await db.rollback()


async def _get_area_result(db: AsyncSession, result_id: str, user_id: int, identity_sha256: str):
    row = await crud_results.get_result_by_id(db, result_id, user_id)
    if row is None:
        raise IdentificationNotFoundError("未找到这条识别结果，请到“识别历史”核对")
    if row.identity_sha256 != identity_sha256:
        raise IdentificationConflictError("识别结果已更新，请重新打开这条记录查看最新结果。")
    if row.status != SUCCEEDED:
        raise IdentificationConflictError("识别结果尚未就绪，暂时无法统计面积，请先查看识别进度")
    return row


async def _calculate_areas(
    db: AsyncSession, result_id: str, user_id: int, identity_sha256: str,
) -> tuple[dict, bool]:
    row = await _get_area_result(db, result_id, user_id, identity_sha256)
    if row.area_status == SUCCEEDED:
        areas = validate_class_area_m2(row.class_area_m2)
        return _serialize_area(row.id, identity_sha256, SUCCEEDED, areas, row.area_completed_at), True
    if (
        row.classes_path is None
        or row.valid_mask_path is None
        or row.completed_at is None
    ):
        raise IdentificationConflictError("暂时无法读取统计面积所需的识别结果文件，请稍后重试面积统计")

    raster_paths = row.classes_path, row.valid_mask_path
    lease_owner = row.lease_owner
    generation_completed_at = row.completed_at
    try:
        areas = await run_in_threadpool(summarize_classification_area_m2, *raster_paths)
    except TimeoutError as exc:
        logger.warning("面积统计等待超时 result=%s", result_id, exc_info=True)
        raise IdentificationBusyError("分类图已保存，暂时无法统计面积。请稍后点“重试面积统计”，无需重新检测", status=SUCCEEDED) from exc
    except Exception as exc:
        area_completed_at = datetime.now(timezone.utc)
        changed = await crud_results.mark_area_failed(
            db,
            result_id=result_id,
            user_id=user_id,
            lease_owner=lease_owner,
            completed_at=generation_completed_at,
            raster_paths=raster_paths,
            detail=str(exc),
            area_completed_at=area_completed_at,
        )
        if not changed:
            raise IdentificationConflictError("识别结果已更新，请重新打开这条记录查看最新结果。") from exc
        await db.commit()
        raise IdentificationInternalError(
            "分类图已保存，面积统计失败", status=SUCCEEDED, area_status=FAILED,
            reason_code="CLASSIFICATION_AREA_INTERNAL_ERROR",
        ) from exc

    area_completed_at = datetime.now(timezone.utc)
    changed = await crud_results.mark_area_succeeded(
        db,
        result_id=result_id,
        user_id=user_id,
        lease_owner=lease_owner,
        completed_at=generation_completed_at,
        raster_paths=raster_paths,
        class_area_m2=areas,
        area_completed_at=area_completed_at,
    )
    if not changed:
        raise IdentificationConflictError("识别结果已更新，请重新打开这条记录查看最新结果。")
    await db.commit()
    return _serialize_area(result_id, identity_sha256, SUCCEEDED, areas, area_completed_at), False


async def render_result(
    db: AsyncSession,
    result_id: str,
    user_id: int,
    *,
    bbox: str,
    width: int,
    height: int,
    srs: str,
    classes: list[int],
) -> bytes:
    await db.rollback()
    async with classification_render_slots:
        row = await crud_results.get_result_by_id(db, result_id, user_id)
        if row is None:
            raise IdentificationNotFoundError("未找到这条识别结果，请到“识别历史”核对")
        if row.status != SUCCEEDED:
            raise IdentificationConflictError("分类图还未就绪，请查看识别进度", status=row.status, actions=["check_status"])
        saved = SimpleNamespace(
            classes_path=row.classes_path, valid_mask_path=row.valid_mask_path,
            crs=row.crs, transform=row.transform, raster_width=row.raster_width, raster_height=row.raster_height,
        )
        await db.rollback()
        try:
            return await render_saved_raster(
                saved.classes_path, saved.valid_mask_path,
                bbox=bbox, width=width, height=height, srs=srs, classes=classes,
                verify_saved=lambda: is_stored_classification_reusable(saved),
            )
        except RenderBoundsError as exc:
            raise IdentificationInvalidError("当前地图范围无法展示分类图，请调整查看范围", field="bbox") from exc
        except ProjectionError as exc:
            raise IdentificationInvalidError("分类图的坐标系与当前地图不兼容，无法显示。请联系开发人员。", field="srs") from exc
        except (OSError, RasterioError) as exc:
            raise await _unavailable_render(saved) from exc


async def render_saved_raster(
    classes_path: str | Path | None,
    valid_mask_path: str | Path | None,
    *,
    bbox: str,
    width: int,
    height: int,
    srs: str,
    classes: list[int],
    verify_saved: Callable[[], bool] | None = None,
) -> bytes:
    """Render one saved pair under shared file locks while the caller holds a render slot."""
    def render_under_lock() -> bytes:
        if classes_path is None or valid_mask_path is None:
            raise RasterioError("缺少分类栅格或有效掩膜")
        with classification_raster_read_lock(classes_path, valid_mask_path, timeout_seconds=2):
            if verify_saved is not None and not verify_saved():
                raise RasterioError("已保存的分类栅格不可用")
            return render_classification_png(
                str(classes_path), str(valid_mask_path), bbox=bbox, width=width, height=height, srs=srs, classes=classes,
            )

    try:
        return await run_in_threadpool(render_under_lock)
    except TimeoutError as exc:
        raise IdentificationBusyError(
            "分类图已保存，暂时无法在地图上显示。请稍后重新加载分类图，无需重新识别", status=SUCCEEDED,
        ) from exc


async def _unavailable_render(row) -> IdentificationConflictError:
    artifacts = await asyncio.to_thread(check_artifacts, row)
    return IdentificationConflictError("暂时无法读取已保存的分类图，请打开识别记录核对文件。", status=SUCCEEDED,
                                       error_code="ARTIFACT_UNAVAILABLE", actions=["check_status"],
                                       artifact_check=artifacts.to_dict())


async def export_vector(
    db: AsyncSession, result_id: str, user_id: int, file_format: VectorFormat,
) -> tuple[Path, TemporaryDirectory]:
    missing_raster = "找不到生成矢量文件所需的分类图或有效区域文件。请重新进行地物识别后再导出。"
    await db.rollback()

    async with _vector_export_slots:
        row = await crud_results.get_succeeded_history_by_id(db, result_id, user_id)
        if row is None:
            raise IdentificationNotFoundError("识别结果不存在或无权访问")
        if row.classes_path is None or row.valid_mask_path is None:
            raise IdentificationConflictError(missing_raster)
        classes_path, valid_mask_path = Path(row.classes_path), Path(row.valid_mask_path)
        await db.rollback()

        def make_download() -> tuple[Path, TemporaryDirectory]:
            temporary = TemporaryDirectory(prefix="identification-vector-")
            try:
                path = export_identification_vector(classes_path, valid_mask_path, Path(temporary.name), file_format)
                return path, temporary
            except Exception:
                temporary.cleanup()
                raise

        try:
            return await run_in_threadpool(make_download)
        except MissingIdentificationRasterError as exc:
            raise IdentificationConflictError(missing_raster) from exc
        except TimeoutError as exc:
            raise IdentificationBusyError("分类图已保存，暂时无法读取。请稍后重新导出矢量文件，无需重新识别", status=SUCCEEDED) from exc
        except (InvalidIdentificationRasterError, RasterioError, ProjectionError) as exc:
            raise IdentificationInvalidError("系统无法读取分类结果文件，暂时无法导出矢量文件。请联系开发人员", status=SUCCEEDED,
                                             error_code="ARTIFACT_UNAVAILABLE", actions=["check_result"]) from exc
        except Exception as exc:
            raise IdentificationInternalError(
                "识别矢量导出失败", status=SUCCEEDED, reason_code="IDENTIFICATION_VECTOR_EXPORT_INTERNAL_ERROR",
            ) from exc
