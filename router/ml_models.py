from typing import Annotated
import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from config.db_config import get_db
from crud.system_models import list_system_models
from models.system_models import ModelBuildAttempt, SystemModel, SystemModelVersion
from models.users import User
from schemas.ml_models import BusinessCapability, MLModelListItem, MLModelListResponse, MLModelUpdateRequest, ModelType, ModelVersionSummary
from utils.security.get_user_by_token import get_current_user
from utils.model_permissions import require_model_admin
from services.model_packages import InvalidModelPackage, ModelPackageTooLarge, parse_model_package
from services.model_registry import ModelDeletionBlocked, delete_registered_model, receive_model_version
from utils.model_asset_storage import ModelAssetStore, get_model_asset_store
from utils.model_upload_request import BoundedModelUploadRoute
from utils.web.response import api_response, success_response


router = APIRouter(prefix="/api/models", tags=["models"], route_class=BoundedModelUploadRoute)
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


@router.get("/list", summary="系统模型目录")
async def list_models(
    db: Database,
    current_user: CurrentUser,
    page: Annotated[int, Query(ge=1)] = 1,
    pageSize: Annotated[int, Query(ge=1, le=100)] = 10,
    keyword: Annotated[str, Query(max_length=255)] = "",
    modelType: ModelType | None = None,
    business: BusinessCapability | None = None,
):
    rows, total = await list_system_models(
        db, page=page, page_size=pageSize, keyword=keyword.strip(), model_type=modelType, business=business,
    )
    data = MLModelListResponse(
        items=[MLModelListItem(
            id=model.id, model_name=model.model_name, model_type=model.model_type,
            description=model.description, tags=model.tags,
            production_version_id=model.production_version_id,
            version=ModelVersionSummary.model_validate(version) if version is not None else None,
            business_capabilities=[capability] if capability is not None else [], updated_at=model.updated_at,
        ) for model, version, capability in rows],
        total=total, page=page, pageSize=pageSize, can_manage=current_user.is_admin,
    )
    return success_response(data=data.model_dump(mode="json"))


@router.put("/{model_id}", summary="编辑模型目录信息", dependencies=[Depends(require_model_admin)])
async def update_model(model_id: int, payload: MLModelUpdateRequest, db: Database):
    model = await db.get(SystemModel, model_id)
    if model is None:
        raise HTTPException(status_code=404, detail="模型不存在")
    model.model_name = payload.model_name
    model.description = payload.description
    model.tags = payload.tags
    await db.commit()
    return success_response(message="目录信息已更新")


@router.post("/upload", summary="接收不可变模型版本 ZIP 包", dependencies=[Depends(require_model_admin)])
async def upload_model(request: Request, db: Database, store: Annotated[ModelAssetStore, Depends(get_model_asset_store)]):
    # Manually parse after admin dependency resolution; unauthorized callers do
    # not make the multipart parser consume or spool their model assets.
    async with request.form(max_files=1, max_fields=4, max_part_size=64 * 1024) as form:
        if set(form) - {"file", "model_id", "model_name", "description", "tags"} or len(form.multi_items()) != len(form):
            raise HTTPException(422, "上传字段非法或重复")
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or upload.filename is None or not upload.filename.lower().endswith(".zip"):
            raise HTTPException(422, "请选择 ZIP 模型包")
        raw_model_id = form.get("model_id")
        metadata = None
        model_id = None
        try:
            if raw_model_id is not None:
                if not isinstance(raw_model_id, str) or not raw_model_id.isascii() or not raw_model_id.isdecimal() or int(raw_model_id) < 1:
                    raise ValueError("无效 model_id")
                model_id = int(raw_model_id)
                if set(form) - {"file", "model_id"}:
                    raise ValueError("追加版本不能同时修改目录信息")
            else:
                tags = form.get("tags", "[]")
                if not isinstance(tags, str):
                    raise ValueError("无效 tags")
                metadata = MLModelUpdateRequest.model_validate({
                    "model_name": form.get("model_name"), "description": form.get("description"),
                    "tags": json.loads(tags),
                })
        except (ValueError, ValidationError) as exc:
            raise HTTPException(422, "新模型需要合法的名称、描述和 JSON 标签数组；追加版本仅需 model_id") from exc
        try:
            package = await asyncio.to_thread(parse_model_package, upload.file)
        except ModelPackageTooLarge as exc:
            raise HTTPException(413, str(exc)) from exc
        except InvalidModelPackage as exc:
            raise HTTPException(422, str(exc)) from exc
        try:
            version = await receive_model_version(db, package, store, model_id=model_id, metadata=metadata)
        finally:
            await asyncio.to_thread(package.close)
    return success_response(message="模型包已接收，等待构建", data={
        "model_id": version.model_id, "version_id": version.id,
        "version": version.version, "status": version.status,
    })


@router.get("/{model_id}/versions", summary="模型版本公开状态摘要")
async def list_versions(model_id: int, db: Database, current_user: CurrentUser):
    model = await db.get(SystemModel, model_id)
    if model is None:
        raise HTTPException(404, "模型不存在")
    versions = (await db.scalars(select(SystemModelVersion).where(SystemModelVersion.model_id == model_id).order_by(SystemModelVersion.id.desc()))).all()
    return success_response(data={"production_version_id": model.production_version_id,
                                  "items": [ModelVersionSummary.model_validate(version).model_dump(mode="json") for version in versions]})


async def _version(db: AsyncSession, model_id: int, version_id: int, *, lock: bool = False):
    query = select(SystemModelVersion).where(SystemModelVersion.id == version_id, SystemModelVersion.model_id == model_id)
    if lock:
        query = query.with_for_update()
    version = await db.scalar(query)
    if version is None:
        raise HTTPException(404, "模型版本不存在")
    return version


@router.get("/{model_id}/versions/{version_id}/diagnostics", dependencies=[Depends(require_model_admin)])
async def build_diagnostics(model_id: int, version_id: int, db: Database):
    version = await _version(db, model_id, version_id)
    attempts = (await db.scalars(select(ModelBuildAttempt).where(ModelBuildAttempt.version_id == version_id).order_by(ModelBuildAttempt.id.desc()))).all()
    return success_response(data=jsonable_encoder({
        "version_id": version.id, "version": version.version, "status": version.status,
        "image_digest": version.image_digest,
        "identity": {key: getattr(version, key) for key in ("package_sha256", "dependency_sha256", "code_config_sha256", "weight_sha256", "manifest_sha256")},
        "attempts": [{key: getattr(attempt, key) for key in (
            "id", "stage", "image_digest", "logs", "failure", "result", "started_at", "finished_at",
        )} for attempt in attempts],
    }))


@router.post("/{model_id}/versions/{version_id}/retry", dependencies=[Depends(require_model_admin)])
async def retry_validation(model_id: int, version_id: int, db: Database):
    version = await _version(db, model_id, version_id, lock=True)
    if version.status not in ("BUILD_FAILED", "VALIDATION_FAILED") or version.package_sha256 is None:
        raise HTTPException(409, "只有构建或验证失败的不可变模型包可以重试")
    unfinished = await db.scalar(select(ModelBuildAttempt.id).where(
        ModelBuildAttempt.version_id == version_id, ModelBuildAttempt.finished_at.is_(None),
    ).limit(1))
    if unfinished is not None:
        raise HTTPException(409, "上次容器或工作目录尚未清理，请先恢复 Worker")
    version.status = "UPLOADING"
    await db.commit()
    return success_response(message="已排队，将使用原始资产重新构建和验证", data={"status": version.status})


@router.delete("/{model_id}", summary="删除模型及全部版本")
async def delete_model(
    model_id: int, db: Database, admin: Annotated[User, Depends(require_model_admin)],
    store: Annotated[ModelAssetStore, Depends(get_model_asset_store)],
):
    try:
        cleanup_pending = await delete_registered_model(db, model_id, store, admin.id)
    except ModelDeletionBlocked as exc:
        return api_response(409, str(exc), {"error_code": "MODEL_DELETE_REFERENCED", "versions": exc.versions})
    return success_response(
        message="模型已删除，部分文件清理失败，请联系管理员查看服务端日志" if cleanup_pending else "模型及全部版本已删除",
        data={"cleanup_pending": cleanup_pending},
    )


async def _locked_model(db: AsyncSession, model_id: int) -> SystemModel:
    # The submission and validation paths take the same model-first lock: a
    # submit resolves either side of a switch, never a partially updated state.
    model = await db.scalar(select(SystemModel).where(SystemModel.id == model_id).with_for_update())
    if model is None:
        raise HTTPException(404, "模型不存在")
    return model


@router.post("/{model_id}/versions/{version_id}/production", summary="切换生产版本", dependencies=[Depends(require_model_admin)])
async def switch_production_version(model_id: int, version_id: int, db: Database):
    model = await _locked_model(db, model_id)
    version = await _version(db, model_id, version_id, lock=True)
    if (version.status != "AVAILABLE" or version.image_digest is None
            or version.package_sha256 is None or version.manifest is None or version.storage_key is None):
        raise HTTPException(409, "只有已验证且资产完整的可用版本可以设为生产版本")
    model.production_version_id = version.id
    await db.commit()
    return success_response(message="生产版本已切换，历史结果保持原版本", data={"production_version_id": version.id})


@router.post("/{model_id}/versions/{version_id}/offline", summary="下线模型版本", dependencies=[Depends(require_model_admin)])
async def offline_model_version(model_id: int, version_id: int, db: Database):
    model = await _locked_model(db, model_id)
    version = await _version(db, model_id, version_id, lock=True)
    if version.status not in ("AVAILABLE", "OFFLINE"):
        raise HTTPException(409, "只有已验证的可用版本可以下线")
    if model.production_version_id == version.id:
        model.production_version_id = None
    version.status = "OFFLINE"
    await db.commit()
    return success_response(message="版本已下线，已提交任务和历史引用的资产继续保留", data={"production_version_id": model.production_version_id})
