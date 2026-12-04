import asyncio
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse
from pydantic import BaseModel, PositiveInt
from rasterio.errors import RasterioError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from models.binary_change_results import BinaryChangeResult
from models.inference_jobs import InferenceJob
from models.users import User
from services.binary_artifacts import (
    binary_artifact_path, binary_storage_root, render_binary_preview, summarize_binary_areas,
)
from services.binary_change_report import BinaryReportSourceError, build_binary_change_report
from services.binary_change_tasks import get_reusable_artifact, submit_binary_task
from utils.get_user_by_token import get_current_user
from utils.inference_failures import inference_failure_message
from utils.response import api_response


router = APIRouter(prefix="/api/binary-change-tasks", tags=["binary-change-tasks"])
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


class CreateBinaryChangeTask(BaseModel):
    before_image_id: PositiveInt
    after_image_id: PositiveInt
    model_id: PositiveInt


def _owner_tasks(user_id: int):
    return select(BinaryChangeResult, InferenceJob).join(
        InferenceJob, InferenceJob.binary_result_id == BinaryChangeResult.id,
    ).where(BinaryChangeResult.user_id == user_id)


async def _get_task(db: AsyncSession, user_id: int, task_id: str):
    task = (await db.execute(_owner_tasks(user_id).where(BinaryChangeResult.id == task_id))).one_or_none()
    if task is None:
        raise HTTPException(404, "二值变化检测任务不存在")
    return task


def _serialize(row: BinaryChangeResult, job: InferenceJob) -> dict:
    sources = [{key: source[key] for key in ("id", "name", "capture_date")} for source in row.inputs]
    failure = None
    if job.failure is not None:
        code = job.failure["code"]
        failure = {"code": code, "message": inference_failure_message(code, binary=True)}
    return jsonable_encoder({
        "task_id": row.id,
        "status": job.status,
        "source": {
            "before": sources[0],
            "after": sources[1],
            "model": {key: row.model[key] for key in ("id", "name", "version_id", "version", "threshold")},
        },
        "failure": failure,
        "cleanup_pending": job.status in ("FAILED", "TIMEOUT") and job.finished_at is None,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    })


@router.post("")
async def create_task(payload: CreateBinaryChangeTask, db: Database, current_user: CurrentUser):
    row, job = await submit_binary_task(db, user_id=current_user.id, **payload.model_dump())
    if job.status == "SUCCEEDED":
        return api_response(200, "已复用二值变化检测结果", _serialize(row, job))
    if job.status in ("FAILED", "TIMEOUT"):
        return api_response(200, "二值变化检测任务等待清理", _serialize(row, job))
    return api_response(202, "二值变化检测任务处理中", _serialize(row, job))


@router.get("/history")
async def list_history(
    db: Database, current_user: CurrentUser,
    page: Annotated[int, Query(ge=1)] = 1,
    pageSize: Annotated[int, Query(ge=1, le=100)] = 10,
):
    query = _owner_tasks(current_user.id).where(InferenceJob.status == "SUCCEEDED")
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    tasks = (await db.execute(query.order_by(InferenceJob.finished_at.desc(), BinaryChangeResult.id.desc())
                              .limit(pageSize).offset((page - 1) * pageSize))).all()
    return api_response(200, "查询成功", {
        "items": [_serialize(row, job) for row, job in tasks], "total": total, "page": page, "pageSize": pageSize,
    })


@router.get("/{task_id}")
async def get_task(task_id: str, db: Database, current_user: CurrentUser):
    row, job = await _get_task(db, current_user.id, task_id)
    return api_response(200, "查询成功", _serialize(row, job))


async def _get_saved_result(db: AsyncSession, user_id: int, task_id: str):
    row, job = await _get_task(db, user_id, task_id)
    if job.status != "SUCCEEDED":
        raise HTTPException(404, "二值变化检测任务暂无成功结果")
    artifact = await get_reusable_artifact(row)
    if artifact is None:
        raise HTTPException(409, "二值变化检测结果文件缺失或损坏，请重新提交")
    return row, job, artifact


async def _get_result_areas(path: Path, sha256: str):
    try:
        return await asyncio.to_thread(summarize_binary_areas, path, sha256)
    except (OSError, RasterioError) as exc:
        raise HTTPException(409, "二值变化检测结果文件缺失或损坏，请重新提交") from exc


@router.get("/{task_id}/result")
async def get_result(task_id: str, db: Database, current_user: CurrentUser):
    row, job, artifact = await _get_saved_result(db, current_user.id, task_id)
    path = binary_artifact_path(binary_storage_root(), row.id)
    areas = await _get_result_areas(path, artifact["sha256"])
    return api_response(200, "查询成功", {
        **_serialize(row, job),
        "artifact": {key: value for key, value in artifact.items() if key not in ("sha256", "changed_pixels")},
        **areas,
        "preview_url": f"{router.prefix}/{row.id}/result/preview",
        "raster_url": f"{router.prefix}/{row.id}/result/raster",
        "report_url": f"{router.prefix}/{row.id}/result/report.pdf",
    })


@router.get("/{task_id}/result/preview")
async def get_preview(task_id: str, db: Database, current_user: CurrentUser):
    row, _, _ = await _get_saved_result(db, current_user.id, task_id)
    png = await asyncio.to_thread(render_binary_preview, binary_artifact_path(binary_storage_root(), row.id))
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.get("/{task_id}/result/raster")
async def download_raster(task_id: str, db: Database, current_user: CurrentUser):
    row, _, _ = await _get_saved_result(db, current_user.id, task_id)
    return FileResponse(
        binary_artifact_path(binary_storage_root(), row.id), media_type="image/tiff",
        filename=f"binary-change-{row.id}.tif",
    )


@router.get("/{task_id}/result/report.pdf", response_class=Response,
            responses={200: {"content": {"application/pdf": {}}}})
async def get_report(task_id: str, db: Database, current_user: CurrentUser) -> Response:
    row, _, artifact = await _get_saved_result(db, current_user.id, task_id)
    path = binary_artifact_path(binary_storage_root(), row.id)
    areas = await _get_result_areas(path, artifact["sha256"])
    try:
        pdf = await asyncio.to_thread(build_binary_change_report, row.id, row.inputs, row.model, path, areas)
    except BinaryReportSourceError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, RasterioError) as exc:
        raise HTTPException(409, "二值变化检测结果文件缺失或损坏，请重新提交") from exc
    return Response(content=pdf, media_type="application/pdf", headers={"Cache-Control": "no-store"})
