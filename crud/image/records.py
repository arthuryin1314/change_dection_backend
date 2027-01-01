from collections.abc import Sequence
from os.path import abspath, normcase

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, or_, select, text
from sqlalchemy.engine import Result
from models.images import Image
from datetime import datetime
from typing import List, Optional, Any, Dict

from schemas.image.resolution import Resolution, resolution_fields


async def create_image(
    db: AsyncSession,
    user_id: int,
    image_name: str,
    resolution: Resolution,
    capture_date,
    satellite: str | None,
    image_type: str | None,
    region_code: str | None,
    img_path: str,
    bbox: Optional[List[float]] = None,
    layer_name: Optional[str] = None,
    wms_url: Optional[str] = None,
    *, content_fields: dict[str, Any], region_name: str | None = None,
) -> Image:
    """创建新的影像记录"""
    db_image = Image(
        user_id=user_id,
        image_name=image_name,
        **resolution_fields(resolution),
        capture_date=capture_date,
        satellite=satellite,
        image_type=image_type,
        region_code=region_code,
        region_name=region_name,
        img_path=img_path,
        bbox=bbox,
        layer_name=layer_name,
        wms_url=wms_url,
        upload_time=datetime.now(),
        **content_fields,
    )
    db.add(db_image)
    await db.flush()
    await db.refresh(db_image)
    return db_image


async def query_images(
    db: AsyncSession,
    user_id: int,
    page: int,
    page_size: int,
    keyword: Optional[str] = None,
) -> tuple[List[Image], int]:
    filters = [Image.user_id == user_id]
    keyword = (keyword or "").strip()
    if keyword:
        escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        filters.append(Image.image_name.ilike(f"%{escaped}%", escape="\\"))

    result = await db.execute(
        select(Image)
        .where(*filters)
        .order_by(Image.upload_time.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    images = list(result.scalars())
    if page == 1 and len(images) < page_size:
        return images, len(images)

    count_result = await db.execute(select(func.count()).select_from(Image).where(*filters))
    return images, count_result.scalar() or 0


async def get_image_by_id(
    db: AsyncSession, image_id: int, user_id: int, *, lock: bool = False,
) -> Optional[Image]:
    """根据ID获取当前用户的影像记录"""
    statement = select(Image).where(Image.id == image_id, Image.user_id == user_id)
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    result = await db.execute(statement)
    return result.scalar_one_or_none()


async def get_task_images(
    db: AsyncSession, image_ids: tuple[int, ...], user_id: int, *, lock: bool = False,
) -> dict[int, Image]:
    query = select(Image).where(Image.id.in_(image_ids), Image.user_id == user_id)
    if lock:
        query = query.order_by(Image.id).with_for_update().execution_options(populate_existing=True)
    return {image.id: image for image in await db.scalars(query)}


async def referenced_assets(
    db: AsyncSession, paths: set[str], layers: set[str],
) -> tuple[set[str], set[str]]:
    """有旧数据可能共用资产，回收前核对所有影像的引用。"""
    if not paths and not layers:
        return set(), set()
    referenced_paths: set[str] = set()
    referenced_layers: set[str] = set()
    images: Result[tuple[str | None, str | None]] = await db.execute(select(Image.img_path, Image.layer_name).where(
        or_(Image.img_path.in_(paths), Image.layer_name.in_(layers)),
    ))
    for path, layer in images:
        if path is not None and path in paths:
            referenced_paths.add(path)
        if layer is not None and layer in layers:
            referenced_layers.add(layer)
    referenced_paths.update(await legacy_attachment_references(db, paths - referenced_paths))
    return referenced_paths, referenced_layers


async def legacy_attachment_paths(db: AsyncSession) -> set[str]:
    """新库和已清理的库没有旧表。"""
    if not await db.scalar(text("SELECT to_regclass('boundary_files') IS NOT NULL")):
        return set()
    rows = await db.execute(text("SELECT shp_path, dbf_path, prj_path FROM boundary_files"))
    return {path for row in rows for path in row if path}


async def legacy_attachment_references(db: AsyncSession, paths: set[str]) -> set[str]:
    if not paths:
        return set()
    retained = {normcase(abspath(path)) for path in await legacy_attachment_paths(db)}
    return {path for path in paths if normcase(abspath(path)) in retained}


async def update_image_fields(db: AsyncSession, image: Image, updates: Dict[str, Any]) -> Image:
    """局部更新影像主表字段"""
    for key, value in updates.items():
        setattr(image, key, value)
    await db.flush()
    await db.refresh(image)
    return image


async def delete_images(db: AsyncSession, images: Sequence[Image]) -> None:
    if images and await db.scalar(text("SELECT to_regclass('boundary_files') IS NOT NULL")):
        await db.execute(text("DELETE FROM boundary_files WHERE image_id = ANY(:image_ids)"),
                         {"image_ids": [image.id for image in images]})
    for image in images:
        await db.delete(image)
    await db.flush()


async def list_owned_image_names(db: AsyncSession, user_id: int, image_ids: set[int]) -> dict[int, str]:
    rows: Result = await db.execute(select(Image.id, Image.image_name).where(
        Image.user_id == user_id, Image.id.in_(image_ids),
    ).order_by(Image.id))
    return {image_id: name for image_id, name in rows}


async def lock_images_for_owner(db: AsyncSession, user_id: int) -> list[Image]:
    result = await db.execute(
        select(Image)
        .where(Image.user_id == user_id)
        .order_by(Image.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(result.scalars())
