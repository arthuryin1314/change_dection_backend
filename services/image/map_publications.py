import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from crud.accounts.users import get_user_by_id
from crud.image import map_publications as batches, records
from models.image_map_publications import ImageMapPublication
from models.images import Image
from schemas.image.upload_id import UploadId
from schemas.notifications.contracts import NotificationImageTarget, NotificationTarget
from services.image import content, upload_sessions
from services.notifications import operations
from services.resource import cleanup, files, recovery
from services.resource.heavy_tasks import heavy_tasks
from utils.gis.geoserver import GeoServerRequestError, publish_geotiff_layer


logger = logging.getLogger(__name__)
OPERATION_TYPE = "image_map_publication"
_tasks: set[asyncio.Task] = set()
_SIDECAR_SUFFIXES = (".aux.xml", ".ovr", ".msk", ".rrd", ".prj", ".tfw", ".wld")


async def register(db: AsyncSession, user_id: int, image: Image) -> UUID:
    assert image.content_version is not None
    assert image.img_path is not None
    batch = await operations.register_operation(db, operation_type=OPERATION_TYPE, initiator_id=user_id)
    batches.add(db, ImageMapPublication(
        id=batch, user_id=user_id, image_id=image.id, content_version=image.content_version, source_path=image.img_path,
    ))
    return batch


async def statuses(db: AsyncSession, user_id: int, images: Sequence[Image]) -> dict[int, tuple[str, str | None]]:
    versions = [(image.id, image.content_version) for image in images
                if image.content_version is not None and not image.layer_name]
    rows = await batches.list_current(db, user_id, versions)
    # The catalog row can have been read just before this batch attached its layer.
    return {row.image_id: ("publishing" if row.status == "ready" else row.status, row.error)
            for row in rows if row.status != "cancelled"}


def can_view_notification(_is_admin: bool) -> bool:
    return True


async def resolve_notification(
    db: AsyncSession, image_id: int, user_id: int,
) -> NotificationImageTarget | NotificationTarget:
    image = await records.get_image_by_id(db, image_id, user_id)
    if image is None:
        return NotificationTarget(status="deleted")
    version = await asyncio.to_thread(content.current_version, image)
    return NotificationImageTarget(image_id=image.id, content_version=version)


def start(db: AsyncSession, user_id: int, batch: UUID, *, replaced_upload_id: UploadId | None = None) -> None:
    # Use a new session on the same engine. The HTTP session belongs to the caller.
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    task = asyncio.create_task(_run(sessions, user_id, batch, replaced_upload_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def stop() -> None:
    loop = asyncio.get_running_loop()
    tasks = [task for task in _tasks if task.get_loop() is loop]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _run(
    sessions: async_sessionmaker[AsyncSession], user_id: int, batch: UUID, replaced_upload_id: UploadId | None,
) -> None:
    try:
        async with heavy_tasks.slot("map", user_id) as slot:
            try:
                await slot.complete(_publish(sessions, batch))
            finally:
                if replaced_upload_id is not None:
                    async with sessions() as db:
                        await upload_sessions.recover_upload_session(db, replaced_upload_id)
    except Exception:
        logger.exception("地图发布或旧影像清理待核实 batch=%s", batch)


async def _begin_attempt(
    sessions: async_sessionmaker[AsyncSession], batch: UUID,
) -> tuple[ImageMapPublication | None, Image | None]:
    async with sessions.begin() as db:
        publication = await batches.get(db, batch)
        if publication is None:
            return None, None
        image = await records.get_image_by_id(db, publication.image_id, publication.user_id, lock=True)
        if publication.status not in ("pending", "publishing") or publication.attempts >= 2:
            return None, None
        if image is None or image.content_version != publication.content_version or image.img_path != publication.source_path:
            return publication, None
        publication.status = "publishing"
        publication.attempts += 1
        return publication, image


def _sidecars(source: Path) -> dict[str, files.FileIdentity]:
    paths = [str(base) + suffix for base in (source, source.with_suffix("")) for suffix in _SIDECAR_SUFFIXES]
    existing = {}
    for name in paths:
        try:
            identity = files.snapshot_file(Path(name))
        except OSError:
            logger.warning("无法核实地图附属文件 %s", name, exc_info=True)
            identity = "unverified"
        if identity is not None:
            existing[name] = identity
    return existing


async def _publish(sessions: async_sessionmaker[AsyncSession], batch: UUID) -> None:
    original = None
    existing_sidecars = None
    wms_url, error = None, None
    while True:
        publication, image = await _begin_attempt(sessions, batch)
        if publication is None:
            return
        layer = f"image_map_{publication.image_id}_{batch.hex}"
        if image is None:
            break
        original = image
        source = Path(publication.source_path)
        if await asyncio.to_thread(content.current_version, original) != publication.content_version:
            error = "影像原图已变更或无法读取，请联系管理员核对影像存储。"
            break
        if existing_sidecars is None:
            existing_sidecars = await asyncio.to_thread(_sidecars, source)

        try:
            wms_url = await publish_geotiff_layer(source, layer)
        except GeoServerRequestError as exc:
            logger.warning("地图发布失败 batch=%s attempt=%s", batch, publication.attempts, exc_info=True)
            if exc.retryable and publication.attempts == 1:
                continue
            error = "地图服务暂时无法生成预览。" if exc.retryable else "地图服务未能发布这张影像，请联系管理员。"
        except Exception:
            logger.exception("地图服务返回未预期的错误 batch=%s", batch)
            error = "地图服务未能发布这张影像，请联系管理员。"
        break

    sidecars = {}
    if existing_sidecars is not None:
        generated = await asyncio.to_thread(_sidecars, Path(publication.source_path))
        sidecars = {name: identity for name, identity in generated.items() if name not in existing_sidecars}
    unchanged = original is not None and await asyncio.to_thread(content.current_version, original) == publication.content_version
    if wms_url is not None and not unchanged:
        error = "地图发布期间原图发生变更，请联系管理员核对影像存储。"
    await _finish(sessions, publication, layer, wms_url=wms_url, error=error, unchanged=unchanged, sidecars=sidecars)


async def _finish(
    sessions: async_sessionmaker[AsyncSession], publication: ImageMapPublication, layer: str, *,
    wms_url: str | None, error: str | None, unchanged: bool, sidecars: dict[str, files.FileIdentity],
) -> None:
    cleanup_id = None
    async with sessions.begin() as db:
        # Account, image and batch writes use one lock order, including notifications.
        owner = await get_user_by_id(db, publication.user_id, lock=True)
        image = await records.get_image_by_id(db, publication.image_id, publication.user_id, lock=True) if owner else None
        current = await batches.get(db, publication.id, lock=True)
        if current is None or current.status not in ("pending", "publishing"):
            return
        stale = image is None or image.content_version != current.content_version or image.img_path != current.source_path
        if stale:
            current.status = "cancelled"
            outcome, title = "cancelled", "影像地图预览已取消"
            error = "原图已替换或删除。"
        elif error is not None:
            current.status = "failed"
            outcome, title = "failed", "原图已保存，地图预览失败"
        else:
            current.status = "ready"
            outcome, title = "success", "影像地图预览已就绪"
            image.layer_name = layer
            image.wms_url = wms_url
        current.error = error
        current.sidecars = sidecars or None
        if current.status != "ready" and current.attempts:
            source_paths = [current.source_path] if stale and unchanged else []
            cleanup_id = await cleanup.prepare_locked_cleanup(db, "compensation", current.user_id, [], source_paths, [layer])
        await operations.finish_operation(
            db, operation_type=OPERATION_TYPE, operation_id=current.id, outcome=outcome,
            title=title, reason=error, target_id=current.image_id,
        )
    if cleanup_id is not None:
        async with sessions() as db:
            await recovery.recover_operation(db, cleanup_id)
