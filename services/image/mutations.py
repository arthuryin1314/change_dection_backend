import json
from hashlib import sha256

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_versions
from crud.image.records import get_image_by_id
from crud.image.references import ImageReference, list_image_references
from models.images import Image
from schemas.image.contracts import ImageMutationPreview, ImageMutationReference
from services.image.errors import IMAGE_NOT_FOUND_MESSAGE, WorkflowConflictError, WorkflowNotFoundError, WorkflowSessionExpired


def image_version(image: Image) -> str:
    # Legacy originals can lack a content version. Replacement always changes the managed path.
    source = json.dumps((image.id, image.img_path, image.content_version))
    return sha256(source.encode()).hexdigest()[:32]


def _preview(image: Image, references: list[ImageReference]) -> ImageMutationPreview:
    return ImageMutationPreview(
        image_id=image.id,
        image_version=image_version(image),
        references=[ImageMutationReference(
            kind=ref.kind, business_id=ref.business_id, task_id=ref.task_id, status=ref.status,
            history_available=ref.history_available,
        ) for ref in references if ref.user_id == image.user_id],
    )


async def preview(db: AsyncSession, user_id: int, image_id: int) -> ImageMutationPreview:
    image = await get_image_by_id(db, image_id, user_id, lock=True)
    if image is None:
        raise WorkflowNotFoundError(IMAGE_NOT_FOUND_MESSAGE)
    return _preview(image, await list_image_references(db, image_id))


async def require_current_session(db: AsyncSession, user_id: int, expected_token_version: int) -> None:
    # Read the token version just before writing. Logout can commit during lock waits or file staging.
    versions = await get_user_versions(db, user_id)
    if versions is None or versions[0] != expected_token_version:
        raise WorkflowSessionExpired("请重新登录后继续操作")


async def require_unreferenced_version(db: AsyncSession, image: Image, expected_version: str | None) -> None:
    # The caller holds the same image row lock as task admission until commit.
    references = await list_image_references(db, image.id)
    if references:
        raise WorkflowConflictError(
            "这张影像仍在使用，请先处理关联任务或历史记录。",
            error_code="IMAGE_REFERENCED", **_preview(image, references).model_dump(mode="json"),
        )
    if expected_version != image_version(image):
        raise WorkflowConflictError(
            "请打开当前影像版本，重新核对后操作。",
            error_code="IMAGE_VERSION_CHANGED", **_preview(image, references).model_dump(mode="json"),
        )
