from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from config.db_config import get_db
from crud.model import builds, catalog
from models.system_models import SystemModelVersion
from models.users import User
from router.model.permissions import require_model_admin
from router.model.upload import ModelRoute
from schemas.model.contracts import (
    BusinessCapability, MLModelListResponse, MLModelUpdateRequest,
    ModelBuildAttemptSummary, ModelBuildDiagnostics, ModelBuildIdentity, ModelListKeyword,
    ModelListPage, ModelListPageSize, ModelType, ModelUploadForm, ModelUploadNotAccepted, ModelUploadReceipt,
    ModelVersionsResponse,
)
from services.model import availability, lifecycle, registry, upload_submissions, validation_progress
from services.model.storage import ModelAssetStore, get_model_asset_store
from utils.security.get_user_by_token import get_current_user
from utils.web.response import api_response, error_response, success_response


router = APIRouter(prefix="/api/models", tags=["models"], route_class=ModelRoute)
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]
AssetStore = Annotated[ModelAssetStore, Depends(get_model_asset_store)]
ModelAdmin = Annotated[User, Depends(require_model_admin)]


@router.get("/list", summary="系统模型目录")
async def list_models(
    db: Database,
    current_user: CurrentUser,
    store: AssetStore,
    page: ModelListPage = 1,
    pageSize: ModelListPageSize = 10,
    keyword: ModelListKeyword = "",
    modelType: ModelType | None = None,
    business: BusinessCapability | None = None,
):
    items, total = await availability.catalog_page(
        db, store, page=page, page_size=pageSize, keyword=keyword.strip(), model_type=modelType, business=business,
        can_manage=current_user.is_admin,
    )
    data = MLModelListResponse(
        items=items, total=total, page=page, pageSize=pageSize, can_manage=current_user.is_admin,
    )
    return success_response(data=data.model_dump(mode="json"))


@router.put("/{model_id}", summary="编辑模型目录信息", dependencies=[Depends(require_model_admin)])
async def update_model(model_id: int, payload: MLModelUpdateRequest, db: Database):
    await registry.update_model_metadata(db, model_id, payload)
    return success_response(message="目录信息已更新")


@router.post("/upload", summary="接收不可变模型版本 ZIP 包")
async def upload_model(request: Request, db: Database, store: AssetStore, admin: ModelAdmin):
    # Manually parse after admin dependency resolution; unauthorized callers do
    # not make the multipart parser consume or spool their model assets.
    initiator_id = admin.id
    # Release the authentication connection while the client sends the package.
    await db.rollback()
    try:
        form = await request.form(max_files=1, max_fields=5, max_part_size=64 * 1024)
    except ClientDisconnect:
        return Response(status_code=499)
    try:
        try:
            upload = ModelUploadForm.parse(form)
        except ValidationError as exc:
            raise RequestValidationError(exc.errors()) from exc
        version = await registry.receive_uploaded_model(
            db, upload.file.file, store, model_id=upload.model_id, metadata=upload.metadata, initiator_id=initiator_id,
            submission_id=upload.submission_id,
        )
    finally:
        await form.close()
    return _upload_receipt(version, upload.submission_id)


def _upload_receipt(version: SystemModelVersion, submission_id: UUID | None):
    data = ModelUploadReceipt.model_validate({
        "submission_id": submission_id, "model_id": version.model_id, "version_id": version.id,
        "version": version.version, "status": version.status,
    })
    message = (
        "模型包已收到，正在排队。系统会自动准备运行环境并验证模型"
        if submission_id is None else "模型包已受理"
    )
    return success_response(message=message, data=data.model_dump(mode="json", exclude_none=True))


@router.get("/uploads/{submission_id}", summary="按本人的提交编号核对模型包受理结果")
async def get_upload_receipt(submission_id: UUID, db: Database, admin: ModelAdmin):
    version = await upload_submissions.get_uploaded_version(db, admin.id, submission_id)
    if version is None:
        return error_response(404, "暂未找到这次提交的受理记录。请按原提交编号继续核对。", {
            "error_code": "MODEL_UPLOAD_SUBMISSION_NOT_FOUND",
        })
    return _upload_receipt(version, submission_id)


@router.post("/uploads/{submission_id}/resolve", summary="最终核对受理结果并关闭尚未受理的提交")
async def resolve_upload_receipt(submission_id: UUID, db: Database, admin: ModelAdmin):
    version = await upload_submissions.resolve_upload_submission(db, admin.id, submission_id)
    if version is not None:
        return _upload_receipt(version, submission_id)
    data = ModelUploadNotAccepted(submission_id=submission_id)
    return success_response(message="已确认这次提交未受理", data=data.model_dump(mode="json"))


@router.get("/{model_id}/versions", summary="模型版本公开状态摘要")
async def list_versions(model_id: int, db: Database, current_user: CurrentUser, store: AssetStore):
    model, versions, cleanup_pending = await catalog.get_visible_versions(db, model_id, can_manage=current_user.is_admin)
    if model is None:
        raise HTTPException(404, registry.MODEL_NOT_FOUND_MESSAGE)
    data = ModelVersionsResponse(
        production_version_id=model.production_version_id,
        items=[await validation_progress.summarize_version(
            model, version, store, can_manage=current_user.is_admin, attempt=attempt, cleanup_pending=cleanup_pending,
        ) for version, attempt in versions],
    )
    return success_response(data=data.model_dump(mode="json"))


@router.get("/{model_id}/versions/{version_id}", summary="模型版本状态摘要")
async def get_version(model_id: int, version_id: int, db: Database, current_user: CurrentUser, store: AssetStore):
    model, versions, cleanup_pending = await catalog.get_visible_versions(
        db, model_id, version_id=version_id, can_manage=current_user.is_admin,
    )
    if model is None or not versions:
        raise HTTPException(404, registry.VERSION_NOT_FOUND_MESSAGE)
    version, attempt = versions[0]
    data = await validation_progress.summarize_version(
        model, version, store, can_manage=current_user.is_admin, attempt=attempt, cleanup_pending=cleanup_pending,
    )
    return success_response(data=data.model_dump(mode="json"))


@router.get("/{model_id}/versions/{version_id}/diagnostics", dependencies=[Depends(require_model_admin)])
async def build_diagnostics(model_id: int, version_id: int, db: Database):
    version = await catalog.get_model_version(db, model_id, version_id)
    if version is None:
        raise HTTPException(404, registry.VERSION_NOT_FOUND_MESSAGE)
    attempts = await builds.list_build_attempts(db, version_id)
    data = ModelBuildDiagnostics(
        version_id=version.id, version=version.version, status=version.status, image_digest=version.image_digest,
        identity=ModelBuildIdentity.model_validate(version),
        attempts=[ModelBuildAttemptSummary.model_validate(attempt) for attempt in attempts],
    )
    return success_response(data=jsonable_encoder(data.model_dump()))


@router.post("/{model_id}/versions/{version_id}/retry")
async def retry_validation(model_id: int, version_id: int, db: Database, admin: ModelAdmin):
    status = await lifecycle.retry_model_validation(db, model_id, version_id, admin.id)
    return success_response(message="已排队，系统会用原模型包重新准备运行环境并验证模型，无需再次上传", data={"status": status})


@router.delete("/{model_id}", summary="删除模型及全部版本")
async def delete_model(
    model_id: int, db: Database, admin: Annotated[User, Depends(require_model_admin)],
    store: Annotated[ModelAssetStore, Depends(get_model_asset_store)],
):
    try:
        cleanup_pending = await registry.delete_registered_model(db, model_id, store, admin.id)
    except registry.ModelDeletionBlocked as exc:
        return api_response(409, str(exc), {"error_code": "MODEL_DELETE_REFERENCED", "versions": exc.versions})
    return success_response(
        message=(
            "模型已从模型库删除，无需重复删除。部分文件未能清理，请联系开发人员。"
            if cleanup_pending else "模型及全部版本已删除"
        ),
        data={"cleanup_pending": cleanup_pending},
    )


@router.post("/{model_id}/versions/{version_id}/production", summary="切换生产版本", dependencies=[Depends(require_model_admin)])
async def switch_production_version(
    model_id: int, version_id: int, db: Database, store: AssetStore,
):
    production_version_id = await lifecycle.publish_production_version(db, model_id, version_id, store)
    return success_response(message="生产版本已切换。新任务使用此版本，已提交的任务和历史结果不受影响", data={"production_version_id": production_version_id})


@router.post("/{model_id}/versions/{version_id}/restore", summary="恢复停用版本", dependencies=[Depends(require_model_admin)])
async def restore_model_version(
    model_id: int, version_id: int, db: Database, store: AssetStore,
):
    production_version_id = await lifecycle.publish_production_version(db, model_id, version_id, store, restore=True)
    return success_response(message="版本已恢复为当前版本。新任务将使用此版本。", data={"production_version_id": production_version_id})


@router.post("/{model_id}/versions/{version_id}/offline", summary="停用模型版本")
async def offline_model_version(
    model_id: int, version_id: int, db: Database, admin: Annotated[User, Depends(require_model_admin)],
):
    production_version_id = await lifecycle.retire_model_version(db, model_id, version_id, admin.id)
    return success_response(
        message="版本已停用。已受理任务和历史结果所需的文件仍保留。",
        data={"production_version_id": production_version_id},
    )
