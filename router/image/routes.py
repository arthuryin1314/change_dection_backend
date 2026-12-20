import logging
from pathlib import Path
from typing import NoReturn, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from crud.image import records as crud_images
from schemas.image.contracts import (
    ImageCreateForm,
    ImageEditForm,
    ImagePageData,
    ImagePageResponse,
    ImageRecordResponse,
    ImageResponse,
    UploadSessionData,
    UploadSessionRequest,
    UploadSessionResponse,
)
from services.image import lifecycle, upload_sessions
from services.image.errors import WorkflowConflictError, WorkflowNotFoundError
from utils.security.get_user_by_token import get_current_user
from utils.web.response import success_response


router = APIRouter(prefix="/api/images", tags=["images"])
logger = logging.getLogger(__name__)


def _raise_http_error(exc: Exception) -> NoReturn:
    if isinstance(exc, WorkflowNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, WorkflowConflictError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    logger.exception("影像工作流执行失败")
    raise HTTPException(status_code=500, detail="影像处理失败，请稍后重试") from exc


def _session_data(session: dict) -> dict:
    return UploadSessionData.model_validate(session).model_dump(mode="json", by_alias=True)


def _to_public_path(path_value: Optional[str]) -> Optional[str]:
    if not path_value:
        return None
    normalized = str(path_value).replace("\\", "/")
    marker_index = normalized.lower().find("/uploads/")
    if marker_index >= 0:
        return normalized[marker_index + 1 :]
    if normalized.lower().startswith("uploads/"):
        return normalized
    return Path(normalized).name


def _pick_boundary_paths(image) -> dict:
    for boundary in getattr(image, "boundary_files", None) or []:
        if any(
            getattr(boundary, field, None)
            for field in ("shp_path", "dbf_path", "prj_path")
        ):
            return {
                field: _to_public_path(getattr(boundary, field, None))
                for field in ("shp_path", "dbf_path", "prj_path")
            }
    return {"shp_path": None, "dbf_path": None, "prj_path": None}


def _serialize_image(image) -> dict:
    return {
        "id": image.id,
        "image_name": image.image_name,
        "resolution": image.resolution,
        "capture_date": image.capture_date,
        "satellite": image.satellite,
        "image_type": image.image_type,
        "region_code": image.region_code,
        "img_path": _to_public_path(getattr(image, "img_path", None)),
        "bbox": getattr(image, "bbox", None),
        **lifecycle.image_layer_info(image),
        **_pick_boundary_paths(image),
        "upload_time": image.upload_time,
    }


def _image_data(image) -> dict:
    return ImageResponse.model_validate(_serialize_image(image)).model_dump(mode="json")


@router.post("/uploads", response_model=UploadSessionResponse, summary="初始化或恢复影像上传")
async def begin_upload(
    payload: UploadSessionRequest,
    current_user=Depends(get_current_user),
):
    try:
        session = upload_sessions.begin_upload_session(
            current_user.id,
            file_name=payload.file_name,
            file_size=payload.file_size,
            chunk_size=payload.chunk_size,
            total_chunks=payload.total_chunks,
            file_hash=payload.file_hash,
        )
    except Exception as exc:
        _raise_http_error(exc)
    return success_response(message="上传会话已就绪", data=_session_data(session))


@router.put(
    "/uploads/{upload_id}/chunks/{chunk_index}",
    response_model=UploadSessionResponse,
    summary="上传影像分片",
)
async def upload_chunk_part(
    upload_id: str,
    chunk_index: int,
    chunk: UploadFile = File(..., alias="chunk"),
    current_user=Depends(get_current_user),
):
    try:
        session = await upload_sessions.save_upload_chunk(
            current_user.id,
            upload_id,
            chunk_index,
            chunk.file,
        )
    except Exception as exc:
        _raise_http_error(exc)
    return success_response(message="分片上传成功", data=_session_data(session))


@router.post("", response_model=ImageRecordResponse, summary="创建影像")
async def create_image(
    form: ImageCreateForm = Depends(),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        image = await lifecycle.create_image(
            db,
            current_user.id,
            form.upload_id,
            form.image_name,
            form.resolution,
            form.capture_date,
            form.satellite,
            form.image_type,
            form.region_code,
            [(item.filename or "", item.file) for item in form.boundary_files],
        )
    except Exception as exc:
        _raise_http_error(exc)
    return success_response(message="影像创建成功", data=_image_data(image))


@router.get("", response_model=ImagePageResponse, summary="查询影像目录")
async def query_images(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100, alias="pageSize"),
    keyword: Optional[str] = Query(None, max_length=100),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        items, total = await crud_images.query_images(
            db,
            current_user.id,
            page,
            page_size,
            keyword,
        )
    except Exception as exc:
        logger.exception("获取影像目录失败")
        raise HTTPException(status_code=500, detail="获取影像目录失败，请稍后重试") from exc
    data = ImagePageData(
        items=[_serialize_image(image) for image in items],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=(total + page_size - 1) // page_size,
    )
    return success_response(
        message="获取成功",
        data=data.model_dump(mode="json", by_alias=True),
    )


@router.put("/{image_id}", response_model=ImageRecordResponse, summary="编辑影像")
async def edit_image(
    image_id: int,
    form: ImageEditForm = Depends(),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        image = await lifecycle.edit_image(
            db,
            current_user.id,
            image_id,
            form.upload_id,
            form.image_name,
            form.resolution,
            form.capture_date,
            form.satellite,
            form.image_type,
            form.region_code,
            [(item.filename or "", item.file) for item in form.boundary_files]
            if form.boundary_files
            else None,
        )
    except Exception as exc:
        _raise_http_error(exc)
    return success_response(message="影像编辑成功", data=_image_data(image))


@router.get("/{image_id}", response_model=ImageRecordResponse, summary="根据ID获取影像")
async def get_image(
    image_id: int,
    expected_sha256: Optional[str] = Query(
        None,
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
    ),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        image = await lifecycle.get_image(db, current_user.id, image_id, expected_sha256)
    except (WorkflowNotFoundError, WorkflowConflictError) as exc:
        _raise_http_error(exc)
    return success_response(message="获取成功", data=_image_data(image))


@router.delete("/delete/{image_id}", summary="删除影像")
async def delete_image(
    image_id: int,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        deleted = await lifecycle.delete_image(db, current_user.id, image_id)
    except Exception as exc:
        _raise_http_error(exc)
    if not deleted:
        raise HTTPException(status_code=404, detail="影像不存在")
    return success_response(message="影像删除成功", data={"id": image_id})
