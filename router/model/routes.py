from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from crud.model import builds, catalog
from models.users import User
from router.model.permissions import require_model_admin
from router.model.upload import ModelRoute
from schemas.model.contracts import (
    BusinessCapability, MLModelListResponse, MLModelUpdateRequest,
    ModelBuildAttemptSummary, ModelBuildDiagnostics, ModelBuildIdentity, ModelListKeyword,
    ModelListPage, ModelListPageSize, ModelType, ModelUploadForm, ModelVersionsResponse,
)
from services.model import availability, lifecycle, registry
from services.model.storage import ModelAssetStore, get_model_asset_store
from utils.security.get_user_by_token import get_current_user
from utils.web.response import api_response, success_response


router = APIRouter(prefix="/api/models", tags=["models"], route_class=ModelRoute)
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]
AssetStore = Annotated[ModelAssetStore, Depends(get_model_asset_store)]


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
    rows, total = await catalog.list_system_models(
        db, page=page, page_size=pageSize, keyword=keyword.strip(), model_type=modelType, business=business,
        include_latest=current_user.is_admin,
    )
    data = MLModelListResponse(
        items=[await availability.summarize_model(
            model, version, capability, store, can_manage=current_user.is_admin,
        ) for model, version, capability in rows],
        total=total, page=page, pageSize=pageSize, can_manage=current_user.is_admin,
    )
    return success_response(data=data.model_dump(mode="json"))


@router.put("/{model_id}", summary="编辑模型目录信息", dependencies=[Depends(require_model_admin)])
async def update_model(model_id: int, payload: MLModelUpdateRequest, db: Database):
    await registry.update_model_metadata(db, model_id, payload)
    return success_response(message="目录信息已更新")


@router.post("/upload", summary="接收不可变模型版本 ZIP 包", dependencies=[Depends(require_model_admin)])
async def upload_model(request: Request, db: Database, store: Annotated[ModelAssetStore, Depends(get_model_asset_store)]):
    # Manually parse after admin dependency resolution; unauthorized callers do
    # not make the multipart parser consume or spool their model assets.
    async with request.form(max_files=1, max_fields=4, max_part_size=64 * 1024) as form:
        try:
            upload = ModelUploadForm.parse(form)
        except ValidationError as exc:
            raise RequestValidationError(exc.errors()) from exc
        version = await registry.receive_uploaded_model(
            db, upload.file.file, store, model_id=upload.model_id, metadata=upload.metadata,
        )
    return success_response(message="模型包已收到，正在排队。系统会自动准备运行环境并验证模型", data={
        "model_id": version.model_id, "version_id": version.id,
        "version": version.version, "status": version.status,
    })


@router.get("/{model_id}/versions", summary="模型版本公开状态摘要")
async def list_versions(model_id: int, db: Database, current_user: CurrentUser, store: AssetStore):
    model, versions = await catalog.get_visible_versions(db, model_id, can_manage=current_user.is_admin)
    if model is None:
        raise HTTPException(404, registry.MODEL_NOT_FOUND_MESSAGE)
    data = ModelVersionsResponse(
        production_version_id=model.production_version_id,
        items=[await availability.summarize_version(model, version, store, can_manage=current_user.is_admin) for version in versions],
    )
    return success_response(data=data.model_dump(mode="json"))


@router.get("/{model_id}/versions/{version_id}", summary="模型版本状态摘要")
async def get_version(model_id: int, version_id: int, db: Database, current_user: CurrentUser, store: AssetStore):
    model, versions = await catalog.get_visible_versions(db, model_id, version_id=version_id, can_manage=current_user.is_admin)
    if model is None or not versions:
        raise HTTPException(404, registry.VERSION_NOT_FOUND_MESSAGE)
    data = await availability.summarize_version(model, versions[0], store, can_manage=current_user.is_admin)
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


@router.post("/{model_id}/versions/{version_id}/retry", dependencies=[Depends(require_model_admin)])
async def retry_validation(model_id: int, version_id: int, db: Database):
    status = await lifecycle.retry_model_validation(db, model_id, version_id)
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
