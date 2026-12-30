import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic

from sqlalchemy.ext.asyncio import AsyncSession

from models.users import User
from services.exports import artifacts, requests
from services.resource.heavy_tasks import heavy_tasks
from utils.content_hash import FileIdentity, resolve_stable_content_sha256


GRANT_SECONDS = 60


@dataclass(frozen=True)
class DownloadGrant:
    export_id: int
    user_id: int
    token_version: int
    browser_session: str | None
    claim: str
    expires_at: float
    identity: FileIdentity


@dataclass(frozen=True)
class DownloadFile:
    export_id: int
    path: Path
    filename: str
    media_type: str
    sha256: str


_grants: dict[str, DownloadGrant] = {}
_active_downloads: Counter[int] = Counter()


def prune_grants() -> None:
    now = monotonic()
    for token in tuple(_grants):
        if _grants[token].expires_at <= now:
            del _grants[token]


async def issue(
    db: AsyncSession, user: User, export_id: int, browser_session: str | None, claim: str,
) -> str:
    user_id, token_version = user.id, user.token_version
    file = await _ready_file(db, user_id, export_id)
    await db.rollback()

    # Hash incrementally outside the database transaction. A same-size modification
    # cannot receive a grant, even if the file's displayed timestamp is unchanged.
    try:
        async with heavy_tasks.slot("disk", user_id) as slot:
            digest, identity = await slot.run_sync(resolve_stable_content_sha256, file.path)
    except OSError as exc:
        raise artifacts.ExportError(409, artifacts.MISSING_PRODUCT) from exc

    await requests.lock_account(db, user_id, token_version)
    await _ready_file(db, user_id, export_id, lock=True)
    if digest != file.sha256:
        row = await requests.get_owned(db, user_id, export_id, lock=True)
        now = datetime.now(timezone.utc)
        row.status, row.updated_at, row.reason = "unavailable", now, artifacts.MISSING_PRODUCT
        await db.commit()
        raise artifacts.ExportError(409, artifacts.MISSING_PRODUCT)
    await db.rollback()

    prune_grants()
    token = token_urlsafe(32)
    _grants[token] = DownloadGrant(export_id, user_id, token_version, browser_session, claim,
                                   monotonic() + GRANT_SECONDS, identity)
    return token


async def redeem(
    db: AsyncSession, export_id: int, claim: str, token: str | None, browser_session: str | None,
) -> DownloadFile:
    if token is None:
        raise artifacts.ExportError(401, "下载授权无效或已失效，请返回页面重新下载。")
    grant = _grants.get(token)
    if (grant is None or grant.expires_at <= monotonic() or grant.export_id != export_id
            or grant.claim != claim or grant.browser_session != browser_session):
        raise artifacts.ExportError(401, "下载授权无效或已失效，请返回页面重新下载。")
    # Claim before awaiting I/O so two requests cannot use the same grant.
    del _grants[token]
    await requests.lock_account(db, grant.user_id, grant.token_version)
    file = await _ready_file(db, grant.user_id, export_id, lock=True)
    try:
        identity = await asyncio.to_thread(FileIdentity.from_path, file.path)
    except OSError as exc:
        raise artifacts.ExportError(409, artifacts.MISSING_PRODUCT) from exc
    if identity != grant.identity:
        raise artifacts.ExportError(409, artifacts.MISSING_PRODUCT)
    _active_downloads[export_id] += 1
    try:
        await db.rollback()
    except BaseException:
        release(export_id)
        raise
    return file


async def _ready_file(db: AsyncSession, user_id: int, export_id: int, *, lock: bool = False) -> DownloadFile:
    row = await requests.get_owned(db, user_id, export_id, lock=lock)
    item = await requests.current_item(row, datetime.now(timezone.utc))
    if item.status != "ready":
        raise artifacts.ExportError(409, item.reason or "矢量文件正在准备，请稍后下载。")
    try:
        source = await artifacts.get_source(db, user_id, row.source, row.result_id)
    except artifacts.ExportError as exc:
        raise artifacts.ExportError(409, "原结果已删除，矢量文件不可下载。") from exc
    if source.fingerprint != row.source_key:
        raise artifacts.ExportError(409, artifacts.SOURCE_CHANGED)
    assert row.content_sha256 is not None
    return DownloadFile(
        export_id, artifacts.product(export_id, row.format),
        f"{row.source.replace('_', '-')}-{row.result_id}.{artifacts.extension(row.format)}",
        "application/geopackage+sqlite3" if row.format == "gpkg" else "application/zip",
        row.content_sha256,
    )


def downloading(export_id: int) -> bool:
    return _active_downloads[export_id] > 0


def release(export_id: int) -> None:
    _active_downloads[export_id] -= 1
    if not _active_downloads[export_id]:
        del _active_downloads[export_id]
