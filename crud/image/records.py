from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, or_, select
from sqlalchemy.engine import Result
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.sql.elements import ColumnElement
from models.images import Image, BoundaryFile
from datetime import datetime
from typing import List, Optional, Any, Dict


async def create_image(
    db: AsyncSession,
    user_id: int,
    image_name: str,
    resolution: float,
    capture_date,
    satellite: str,
    image_type: str,
    region_code: str,
    img_path: str,
    bbox: Optional[List[float]] = None,
    layer_name: Optional[str] = None,
    wms_url: Optional[str] = None,
    content_sha256: Optional[str] = None,
    content_sha256_size: Optional[int] = None,
    content_sha256_mtime_ns: Optional[int] = None,
) -> Image:
    """创建新的影像记录"""
    db_image = Image(
        user_id=user_id,
        image_name=image_name,
        resolution=resolution,
        capture_date=capture_date,
        satellite=satellite,
        image_type=image_type,
        region_code=region_code,
        img_path=img_path,
        bbox=bbox,
        layer_name=layer_name,
        wms_url=wms_url,
        content_sha256=content_sha256,
        content_sha256_size=content_sha256_size,
        content_sha256_mtime_ns=content_sha256_mtime_ns,
        upload_time=datetime.now()
    )
    db.add(db_image)
    await db.flush()
    await db.refresh(db_image)
    return db_image


async def create_boundary_files(
    db: AsyncSession,
    image_id: int,
    file_prefix: str,
    shp_path: Optional[str] = None,
    dbf_path: Optional[str] = None,
    prj_path: Optional[str] = None
) -> BoundaryFile:
    """创建边界文件记录"""
    db_boundary = BoundaryFile(
        image_id=image_id,
        file_prefix=file_prefix,
        shp_path=shp_path,
        dbf_path=dbf_path,
        prj_path=prj_path
    )
    db.add(db_boundary)
    await db.flush()
    await db.refresh(db_boundary)
    return db_boundary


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
        .options(joinedload(Image.boundary_files))
        .where(*filters)
        .order_by(Image.upload_time.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    images = list(result.scalars().unique().all())
    if page == 1 and len(images) < page_size:
        return images, len(images)

    count_result = await db.execute(select(func.count()).select_from(Image).where(*filters))
    return images, count_result.scalar() or 0


async def get_image_by_id(db: AsyncSession, image_id: int, user_id: int, *, lock: bool = False) -> Optional[Image]:
    """根据ID获取当前用户的影像记录"""
    statement = (
        select(Image)
        .options(selectinload(Image.boundary_files))
        .where(Image.id == image_id, Image.user_id == user_id)
    )
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    result = await db.execute(statement)
    return result.scalar_one_or_none()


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
    if paths:
        columns: tuple[ColumnElement[str], ...] = (BoundaryFile.shp_path, BoundaryFile.dbf_path, BoundaryFile.prj_path)
        boundaries: Result[tuple[str | None, str | None, str | None]] = await db.execute(
            select(*columns).where(or_(*(column.in_(paths) for column in columns))),
        )
        referenced_paths.update(path for row in boundaries for path in row if path is not None and path in paths)
    return referenced_paths, referenced_layers


async def update_image_fields(db: AsyncSession, image: Image, updates: Dict[str, Any]) -> Image:
    """局部更新影像主表字段"""
    for key, value in updates.items():
        setattr(image, key, value)
    await db.flush()
    await db.refresh(image)
    return image


async def upsert_boundary_files(
    db: AsyncSession,
    image: Image,
    boundary: BoundaryFile | None,
    file_prefix: Optional[str] = None,
    shp_path: Optional[str] = None,
    dbf_path: Optional[str] = None,
    prj_path: Optional[str] = None,
) -> BoundaryFile:
    """更新或创建边界文件记录，仅覆盖传入的路径字段"""
    if boundary is None:
        boundary = BoundaryFile(image_id=image.id)
        image.boundary_files.append(boundary)

    for key, value in (
        ("file_prefix", file_prefix),
        ("shp_path", shp_path),
        ("dbf_path", dbf_path),
        ("prj_path", prj_path),
    ):
        if value is not None:
            setattr(boundary, key, value)

    await db.flush()
    await db.refresh(boundary)
    return boundary


async def delete_images(db: AsyncSession, images: Sequence[Image]) -> None:
    for image in images:
        for boundary in image.boundary_files:
            await db.delete(boundary)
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
        .options(selectinload(Image.boundary_files))
        .where(Image.user_id == user_id)
        .order_by(Image.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(result.scalars())
