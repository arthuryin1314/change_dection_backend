import asyncio
import logging
from pathlib import Path
from typing import Annotated, NoReturn, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from crud.image import records as crud_images
from models.users import User
from schemas.image.contracts import (
    ExpectedImageSha256,
    ExpectedImageVersion,
    ImageCreateForm,
    ImageEditForm,
    ImageKeyword,
    ImageMapQuery,
    ImageMutationPreviewResponse,
    ImagePageData,
    ImagePageNumber,
    ImagePageResponse,
    ImagePageSize,
    ImageRecordResponse,
    ImageResponse,
    ImageSuggestionData,
    ImageSuggestionField,
    ImageSuggestionQuery,
    ImageSuggestionResponse,
    UPLOAD_CHUNK_BODY,
    UploadSessionData,
    UploadSessionRequest,
    UploadSessionResponse,
    parse_image_name,
    read_explicit_empty_fields,
    read_upload_chunk,
)
from schemas.image.upload_id import UploadIdError, parse_upload_id
from schemas.image.resolution import ImageFieldError, read_resolution
from schemas.resource.heavy_tasks import HeavyTaskId
from services.image import content, lifecycle, map as image_map, map_publications, mutations, suggestions, upload_receipts, upload_sessions
from services.image.errors import WorkflowConflictError, WorkflowError, WorkflowNotFoundError, WorkflowSessionExpired
from utils.date_parser import CaptureDateError
from utils.gis.geoserver import MapRenderError
from utils.security.get_user_by_token import get_current_user
from utils.web.disconnect import while_connected
from utils.web.response import api_response, error_response, success_response


router = APIRouter(prefix="/api/images", tags=["images"])
logger = logging.getLogger(__name__)
PRIVATE_NO_STORE = {"Cache-Control": "private, no-store"}


def _raise_http_error(
    exc: WorkflowError | UploadIdError | CaptureDateError | ImageFieldError,
    *, headers: dict[str, str] | None = None,
) -> NoReturn:
    if isinstance(exc, WorkflowSessionExpired):
        raise HTTPException(401, headers={"WWW-Authenticate": "Bearer"}) from exc
    if isinstance(exc, WorkflowNotFoundError):
        status_code = 404
    elif isinstance(exc, WorkflowConflictError):
        status_code = 409
    else:
        status_code = 422
    if isinstance(exc, UploadIdError):
        data = {"field": "uploadId"}
    elif isinstance(exc, CaptureDateError):
        data = {"field": "captureDate"}
    elif isinstance(exc, ImageFieldError):
        data = {"field": exc.field}
    else:
        data = exc.data
    raise HTTPException(status_code, detail={"message": str(exc), "data": data}, headers=headers) from exc


def _session_data(session: dict) -> dict:
    return UploadSessionData.model_validate(session).model_dump(mode="json", by_alias=True, exclude_unset=True)


def _to_public_path(path_value: Optional[str]) -> Optional[str]:
    if not path_value:
        return None
    return Path(path_value.replace("\\", "/")).name


def _serialize_image(image, preview: map_publications.MapPreview) -> dict:
    resolution_x, resolution_y = read_resolution(image.resolution, image.resolution_x, image.resolution_y)
    return {
        "id": image.id,
        "image_name": image.image_name,
        "resolution": resolution_x if resolution_x == resolution_y else None,
        "resolution_x": resolution_x,
        "resolution_y": resolution_y,
        "content_version": content.current_version(image),
        "image_version": mutations.image_version(image),
        "capture_date": image.capture_date,
        "satellite": image.satellite,
        "image_type": image.image_type,
        "region_code": image.region_code,
        "region_name": image.region_name,
        "img_path": _to_public_path(getattr(image, "img_path", None)),
        "bbox": getattr(image, "bbox", None),
        "layer_name": preview.layer_name,
        "wms_url": f"/api/images/{image.id}/map" if preview.layer_name else None,
        "map_status": preview.status,
        "map_error": preview.error,
        "upload_time": image.upload_time,
    }


async def _image_data(db: AsyncSession, user_id: int, image) -> dict:
    previews = await map_publications.previews(db, user_id, [image])
    return ImageResponse.model_validate(await asyncio.to_thread(_serialize_image, image, previews[image.id])).model_dump(mode="json")


def _serialize_catalog(items, previews: dict[int, map_publications.MapPreview]) -> list[ImageResponse]:
    return [ImageResponse.model_validate(_serialize_image(image, previews[image.id])) for image in items]


@router.post("/uploads", response_model=UploadSessionResponse, summary="初始化或恢复影像上传")
async def begin_upload(
    payload: UploadSessionRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user=Depends(get_current_user),
):
    try:
        if payload.upload_id is None:
            session = await asyncio.to_thread(
                upload_sessions.begin_upload_session,
                current_user.id,
                file_name=payload.file_name,
                file_size=payload.file_size,
                chunk_size=payload.chunk_size,
                total_chunks=payload.total_chunks,
                file_hash=payload.file_hash,
            )
        else:
            session = await upload_receipts.begin(db, current_user.id, parse_upload_id(payload.upload_id), payload)
    except (WorkflowError, UploadIdError) as exc:
        _raise_http_error(exc)
    return success_response(message="已准备好，可以开始或继续上传影像", data=_session_data(session))


@router.get("/uploads/{upload_id}", response_model=UploadSessionResponse, summary="查询影像上传回执")
async def get_upload_receipt(
    upload_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    try:
        receipt = await upload_receipts.require_receipt(db, current_user.id, parse_upload_id(upload_id))
        session = await upload_receipts.inspect(db, receipt)
    except (WorkflowError, UploadIdError) as exc:
        _raise_http_error(exc, headers=PRIVATE_NO_STORE)
    return api_response(200, "已获取上传状态", _session_data(session), headers=PRIVATE_NO_STORE)


@router.delete("/uploads/{upload_id}", response_model=UploadSessionResponse, summary="取消尚未接手的影像上传")
async def cancel_upload(
    upload_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    try:
        session = await upload_receipts.control(db, current_user.id, parse_upload_id(upload_id), "cancel")
    except (WorkflowError, UploadIdError) as exc:
        _raise_http_error(exc)
    return success_response(message="已核对上传状态", data=_session_data(session))


@router.post("/uploads/{upload_id}/pause", response_model=UploadSessionResponse, summary="暂停影像上传")
async def pause_upload(
    upload_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    try:
        session = await upload_receipts.control(db, current_user.id, parse_upload_id(upload_id), "pause")
    except (WorkflowError, UploadIdError) as exc:
        _raise_http_error(exc)
    return success_response(message="已核对上传状态", data=_session_data(session))


@router.post("/uploads/{upload_id}/resume", response_model=UploadSessionResponse, summary="继续影像上传")
async def resume_upload(
    upload_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    try:
        session = await upload_receipts.control(db, current_user.id, parse_upload_id(upload_id), "resume")
    except (WorkflowError, UploadIdError) as exc:
        _raise_http_error(exc)
    return success_response(message="已核对上传状态", data=_session_data(session))


@router.put(
    "/uploads/{upload_id}/chunks/{chunk_index}",
    response_model=UploadSessionResponse,
    summary="上传影像分片",
    openapi_extra=UPLOAD_CHUNK_BODY,
)
async def upload_chunk_part(
    upload_id: str,
    chunk_index: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    heavy_task_id: HeavyTaskId = None,
):
    try:
        session = await upload_receipts.receive_chunk(
            db, current_user.id, upload_id, chunk_index, read_upload_chunk(request), heavy_task_id,
        )
    except (WorkflowError, UploadIdError) as exc:
        _raise_http_error(exc)
    return success_response(message="这部分影像数据已上传", data=_session_data(session))


@router.post("", response_model=ImageRecordResponse, summary="创建影像")
async def create_image(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    form: ImageCreateForm = Depends(),
    heavy_task_id: HeavyTaskId = None,
):
    user_id = current_user.id
    try:
        await read_explicit_empty_fields(request, form)
        image = await while_connected(request, lifecycle.create_image(
            db,
            user_id,
            parse_upload_id(form.upload_id),
            parse_image_name(form.image_name),
            form.parse_resolution(),
            form.parse_capture_date,
            form.satellite,
            form.image_type,
            form.region_code,
            region_version=form.region_version,
            task_id=heavy_task_id,
        ))
    except (WorkflowError, UploadIdError, CaptureDateError, ImageFieldError) as exc:
        _raise_http_error(exc)
    return success_response(message="原图及影像资料已保存", data=await _image_data(db, user_id, image))


@router.get("", response_model=ImagePageResponse, summary="查询影像目录")
async def query_images(
    page: ImagePageNumber = 1,
    page_size: ImagePageSize = 10,
    keyword: ImageKeyword = None,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    items, total = await crud_images.query_images(db, current_user.id, page, page_size, keyword)
    previews = await map_publications.previews(db, current_user.id, items)
    data = ImagePageData(
        items=await asyncio.to_thread(_serialize_catalog, items, previews),
        total=total,
        page=page,
        page_size=page_size,
        total_pages=(total + page_size - 1) // page_size,
    )
    return success_response(
        message="已获取影像列表",
        data=data.model_dump(mode="json", by_alias=True),
    )


@router.get("/suggestions", response_model=ImageSuggestionResponse, summary="搜索影像资料候选值")
async def query_suggestions(
    field: ImageSuggestionField,
    q: ImageSuggestionQuery = "",
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    items = await suggestions.search(db, current_user.id, field, q)
    return success_response(data=ImageSuggestionData(items=items).model_dump(mode="json"))


@router.put("/{image_id}", response_model=ImageRecordResponse, summary="编辑影像")
async def edit_image(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    form: ImageEditForm = Depends(),
    heavy_task_id: HeavyTaskId = None,
):
    user_id = current_user.id
    try:
        await read_explicit_empty_fields(request, form)
        edit = lifecycle.edit_image(
            db,
            user_id,
            form.image_id,
            form.upload_id,
            parse_image_name(form.image_name),
            form.parse_resolution(),
            form.parse_capture_date,
            form.satellite,
            form.image_type,
            form.region_code,
            token_version=current_user.token_version,
            region_version=form.region_version,
            task_id=heavy_task_id,
        )
        image = await while_connected(request, edit) if form.upload_id else await edit
    except (WorkflowError, UploadIdError, CaptureDateError, ImageFieldError) as exc:
        _raise_http_error(exc)
    return success_response(message="影像编辑成功", data=await _image_data(db, user_id, image))


@router.get("/{image_id}", response_model=ImageRecordResponse, summary="根据ID获取影像")
async def get_image(
    image_id: int,
    expected_sha256: ExpectedImageSha256 = None,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    user_id = current_user.id
    try:
        image = await lifecycle.get_image(db, user_id, image_id, expected_sha256)
    except (WorkflowNotFoundError, WorkflowConflictError) as exc:
        _raise_http_error(exc, headers=PRIVATE_NO_STORE)
    return api_response(200, "已获取影像资料", await _image_data(db, user_id, image), headers=PRIVATE_NO_STORE)


@router.get(
    "/{image_id}/map", summary="获取本人影像的地图图片", response_class=Response,
    responses={200: {"content": {"image/png": {"schema": {"type": "string", "format": "binary"}}}}},
)
async def get_image_map(
    image_id: int,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
    query: Annotated[ImageMapQuery, Depends()],
) -> Response:
    http: AsyncClient = request.app.state.geoserver_map_http
    try:
        png = await image_map.render_map(
            db, current_user.id, image_id, http, layer_name=query.layer_name, content_version=query.content_version,
            bbox=query.parse_bbox(), width=query.width, height=query.height,
        )
    except (WorkflowNotFoundError, WorkflowConflictError, ImageFieldError) as exc:
        _raise_http_error(exc, headers=PRIVATE_NO_STORE)
    except MapRenderError:
        logger.exception("地图图片渲染失败 image_id=%s", image_id)
        return error_response(502, "地图服务暂时无法加载这张影像，请稍后重试", headers=PRIVATE_NO_STORE)
    return Response(png, media_type="image/png", headers=PRIVATE_NO_STORE)


@router.get("/{image_id}/mutation-preview", response_model=ImageMutationPreviewResponse, summary="核对影像版本及关联记录")
async def preview_image_mutation(
    image_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    try:
        result = await mutations.preview(db, current_user.id, image_id)
    except WorkflowNotFoundError as exc:
        _raise_http_error(exc, headers=PRIVATE_NO_STORE)
    return api_response(200, "已核对影像及关联记录", result.model_dump(mode="json"), headers=PRIVATE_NO_STORE)


@router.delete("/delete/{image_id}", summary="删除影像")
async def delete_image(
    image_id: int,
    image_version: ExpectedImageVersion = None,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        deleted = await lifecycle.delete_image(db, current_user.id, image_id, image_version, token_version=current_user.token_version)
    except WorkflowError as exc:
        _raise_http_error(exc)
    if not deleted:
        raise HTTPException(status_code=404, detail="未找到要删除的影像，请刷新影像列表核对")
    return success_response(message="影像删除成功", data={"id": image_id})
