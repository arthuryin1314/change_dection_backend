"""Prepare optional PDF inputs from already-published business sources."""

import asyncio
from collections import OrderedDict
from collections.abc import Generator
from datetime import datetime, timedelta, timezone
from itertools import cycle, islice
import logging
import os
from pathlib import Path
import re
from time import monotonic

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from crud.exports import report_thumbnails as records
from crud.exports.report_thumbnails import RecentCursor, SourceId, ThumbnailKind, ThumbnailSource
from models.classification_results import ClassificationResult
from models.images import Image
from services.binary_change import report as binary_report
from services.change import report as change_report
from services.exports.pdf_artifacts import shared_thumbnail_root
from services.exports.sources import fingerprint
from services.exports.storage import remove_directory
from services.image import report_sources
from services.resource.heavy_tasks import HeavyTaskSlot, heavy_tasks
from utils.report import thumbnail_cache


logger = logging.getLogger(__name__)
_KINDS: tuple[ThumbnailKind, ...] = ("original", "classification", "binary")
_RECENT_WINDOW = timedelta(minutes=10)
_RESCAN_EXISTING_SECONDS = 300
_IDLE_SECONDS = 3.0
_BETWEEN_WORK_SECONDS = 0.25
_FAILURE_COOLDOWN_SECONDS = 900
_FAILURE_CACHE_SIZE = 1024
_CLEANUP_BATCH_SIZE = 32
_CLEANUP_SECONDS = 60
_SOURCE_ID = re.compile(r"[0-9a-f]{32}")
_USER_ID = re.compile(r"[1-9][0-9]{0,18}")
_THUMBNAIL_KEY = re.compile(r"[0-9a-f]{64}")
Scope = tuple[int, ThumbnailKind, SourceId, Path]
PreparedVersion = tuple[str, str]


def _source_stamp(row: ThumbnailSource) -> str:
    # Bump when the report thumbnail format changes and previously prepared variants need refreshing.
    if isinstance(row, Image):
        return fingerprint(1, row.content_version, row.img_path, row.content_sha256, row.content_mask_sha256)
    if isinstance(row, ClassificationResult):
        return fingerprint(1, row.identity_sha256, row.classes_path, row.valid_mask_path,
                           row.completed_at.isoformat() if row.completed_at is not None else None)
    return fingerprint(1, row.identity_sha256, row.artifact.get("sha256") if row.artifact is not None else None)


def _read_prepared(scope: Path) -> PreparedVersion | None:
    try:
        stamp, key = (scope / ".prepared").read_text(encoding="ascii").splitlines()
    except (OSError, ValueError):
        return None
    if _THUMBNAIL_KEY.fullmatch(stamp) and _THUMBNAIL_KEY.fullmatch(key):
        return stamp, key
    return None


def _prepare(scope: Path, source: ThumbnailSource, root: Path, stamp: str) -> bool:
    marker = _read_prepared(scope)
    if marker is not None and marker[0] == stamp and (scope / f"{marker[1]}.thumbnail").is_file():
        return True

    cache = thumbnail_cache.ThumbnailCache(root, int(source.user_id))
    if isinstance(source, Image):
        prepared = report_sources.prepare_original_thumbnail(source, cache)
    elif isinstance(source, ClassificationResult):
        prepared = change_report.prepare_classification_thumbnail(source, cache)
    else:
        prepared = binary_report.prepare_binary_thumbnail(source, cache)
    if prepared is None:
        return False
    # A lost or interrupted marker can be rebuilt from the matching cache entries.
    with thumbnail_cache.thumbnail_cleanup_lock(scope) as acquired:
        if acquired:
            try:
                (scope / ".prepared").write_text(f"{stamp}\n{prepared}\n", encoding="ascii")
            except OSError:
                pass
    return True


def _directories(root: Path) -> list[Path]:
    try:
        with os.scandir(root) as entries:
            return [Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)]
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("暂时无法扫描报告缩略图目录 errno=%s", exc.errno)
        return []


def _thumbnail_scopes(root: Path) -> Generator[Scope, None, None]:
    for owner in _directories(root):
        if _USER_ID.fullmatch(owner.name) is None:
            continue
        for kind in _KINDS:
            for scope in _directories(owner / kind):
                if kind == "original":
                    if _USER_ID.fullmatch(scope.name) is not None:
                        yield int(owner.name), kind, int(scope.name), scope
                elif _SOURCE_ID.fullmatch(scope.name) is not None:
                    yield int(owner.name), kind, scope.name, scope


def _sweep_scope(
    scope: Path, referenced: bool, observed: PreparedVersion | None, obsolete_keys: set[str],
) -> None:
    with thumbnail_cache.thumbnail_cleanup_lock(scope) as acquired:
        if acquired:
            if not referenced:
                remove_directory(scope)
                return
            # A hard stop can leave an unpublished sibling beside a valid cache entry.
            for temporary in scope.glob("*.tmp"):
                temporary.unlink(missing_ok=True)
            if obsolete_keys and observed == _read_prepared(scope):
                for key in obsolete_keys:
                    (scope / f"{key}.thumbnail").unlink(missing_ok=True)


class ThumbnailPreparation:
    """One low-priority Web worker; recovery reuses existing source rows and cache entries."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession], *, root: Path | None = None):
        self.sessions = sessions
        self.root = shared_thumbnail_root() if root is None else root.resolve()
        self._order = cycle((kind, recent) for kind in _KINDS for recent in (True, False))
        now = datetime.now(timezone.utc)
        self._recent: dict[ThumbnailKind, RecentCursor] = {
            "original": (datetime.now() - _RECENT_WINDOW, 0),
            "classification": (now - _RECENT_WINDOW, ""),
            "binary": (now - _RECENT_WINDOW, ""),
        }
        self._existing: dict[ThumbnailKind, SourceId] = {"original": 0, "classification": "", "binary": ""}
        self._deferred: dict[tuple[ThumbnailKind, bool], float] = {}
        self._failed: OrderedDict[tuple[ThumbnailKind, int, str, str], float] = OrderedDict()
        self._cleanup_scopes: Generator[Scope, None, None] | None = None

    async def _next_source(self) -> tuple[ThumbnailKind, ThumbnailSource] | None:
        now = monotonic()
        async with self.sessions() as db:
            for kind, recent in islice(self._order, len(_KINDS) * 2):
                if self._deferred.get((kind, recent), 0) > now:
                    continue
                if recent:
                    candidate = await records.next_recent(db, kind, self._recent[kind])
                    if candidate is not None:
                        row, published = candidate
                        self._recent[kind] = published, row.id
                        return kind, row
                    self._deferred[(kind, recent)] = now + _IDLE_SECONDS
                else:
                    existing = await records.next_existing(db, kind, self._existing[kind])
                    if existing is not None:
                        self._existing[kind] = existing.id
                        return kind, existing
                    self._existing[kind] = 0 if kind == "original" else ""
                    self._deferred[(kind, recent)] = now + _RESCAN_EXISTING_SECONDS
        return None

    async def prepare_once(self) -> bool:
        async with heavy_tasks.idle_raster_slot() as slot:
            if slot is None:
                return False
            candidate = await self._next_source()
            if candidate is None:
                return False
            kind, row = candidate
            stamp = _source_stamp(row)
            user_id = int(row.user_id)
            failure_key = kind, user_id, str(row.id), stamp
            if self._failed.get(failure_key, 0) > monotonic():
                return True
            scope = thumbnail_cache.cache_scope(self.root, user_id, kind, row.id)
            try:
                prepared = await slot.run_sync(_prepare, scope, row, self.root, stamp)
            except Exception:
                logger.exception("报告缩略图预备失败 user_id=%s kind=%s source_id=%s", row.user_id, kind, row.id)
                prepared = False
            if prepared:
                self._failed.pop(failure_key, None)
            else:
                self._failed[failure_key] = monotonic() + _FAILURE_COOLDOWN_SECONDS
                self._failed.move_to_end(failure_key)
                if len(self._failed) > _FAILURE_CACHE_SIZE:
                    self._failed.popitem(last=False)
            return True

    async def cleanup_once(self) -> None:
        if self._cleanup_scopes is None:
            self._cleanup_scopes = _thumbnail_scopes(self.root)
        scopes = self._cleanup_scopes
        try:
            batch = await HeavyTaskSlot.complete(asyncio.to_thread(lambda: list(islice(scopes, _CLEANUP_BATCH_SIZE))))
        except OSError:
            self._cleanup_scopes = None
            raise
        if len(batch) < _CLEANUP_BATCH_SIZE:
            self._cleanup_scopes = None
        for user_id, kind, owner_id, scope in batch:
            try:
                await self._cleanup_scope(user_id, kind, owner_id, scope)
            except OSError:
                logger.exception("报告缩略图清理失败 user_id=%s kind=%s source_id=%s", user_id, kind, owner_id)

    async def _cleanup_scope(self, user_id: int, kind: ThumbnailKind, owner_id: SourceId, scope: Path) -> None:
        def candidates():
            keys = {file.stem for file in scope.glob("*.thumbnail") if _THUMBNAIL_KEY.fullmatch(file.stem)}
            return keys, _read_prepared(scope)

        keys, marker = await asyncio.to_thread(candidates)
        binary_originals = set()
        async with self.sessions() as db:
            source = await records.get_scope_source(db, user_id, kind, owner_id)
            if kind == "original" and (source is None or len(keys) > 1):
                binary_originals = await records.referenced_binary_originals(db, user_id, owner_id)
        obsolete = set()
        if source is None or (marker is not None and marker[0] == _source_stamp(source) and marker[1] in keys):
            referenced_keys = {
                key for digest, mask in binary_originals for key in report_sources.original_thumbnail_version_keys(digest, mask)
            }
            if source is not None and marker is not None:
                referenced_keys.add(marker[1])
            obsolete = keys - referenced_keys
        await asyncio.to_thread(_sweep_scope, scope, source is not None or bool(binary_originals), marker, obsolete)

    async def run(self) -> None:
        while True:
            delay = _IDLE_SECONDS
            try:
                if await self.prepare_once():
                    delay = _BETWEEN_WORK_SECONDS
            except Exception:
                logger.exception("扫描待预备的报告缩略图失败")
            await asyncio.sleep(delay)

    async def run_cleanup(self) -> None:
        try:
            while True:
                await asyncio.sleep(_CLEANUP_SECONDS)
                try:
                    await self.cleanup_once()
                except Exception:
                    logger.exception("扫描报告缩略图缓存失败")
        finally:
            if self._cleanup_scopes is not None:
                self._cleanup_scopes.close()
                self._cleanup_scopes = None
