from _thread import LockType
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
import re
from threading import Lock
from typing import Literal
from uuid import uuid4


ThumbnailKind = Literal["original", "classification", "binary"]

_state_lock = Lock()
_scope_users: Counter[Path] = Counter()
_cleaning: set[Path] = set()


@dataclass
class _BuildLock:
    lock: LockType = field(default_factory=Lock)
    users: int = 0


_build_locks: dict[Path, _BuildLock] = {}


def cache_scope(root: Path, user_id: int, kind: ThumbnailKind, owner_id: int | str) -> Path:
    owner = str(owner_id)
    if re.fullmatch(r"[A-Za-z0-9_-]+", owner) is None:
        raise ValueError("无效的报告缩略图来源编号")
    return root.resolve() / str(user_id) / kind / owner


@contextmanager
def thumbnail_cleanup_lock(scope: Path) -> Iterator[bool]:
    """Reserve an idle source for cleanup without waiting for rendering threads."""
    with _state_lock:
        allowed = not _scope_users[scope] and scope not in _cleaning
        if allowed:
            _cleaning.add(scope)
    try:
        yield allowed
    finally:
        if allowed:
            with _state_lock:
                _cleaning.remove(scope)


@contextmanager
def _scope_access(scope: Path) -> Iterator[bool]:
    with _state_lock:
        allowed = scope not in _cleaning
        if allowed:
            _scope_users[scope] += 1
    try:
        yield allowed
    finally:
        if allowed:
            with _state_lock:
                _scope_users[scope] -= 1
                if not _scope_users[scope]:
                    del _scope_users[scope]


@contextmanager
def _build_lock(path: Path) -> Iterator[None]:
    with _state_lock:
        entry = _build_locks.get(path)
        if entry is None:
            entry = _build_locks[path] = _BuildLock()
        entry.users += 1
    try:
        with entry.lock:
            yield
    finally:
        with _state_lock:
            entry.users -= 1
            if not entry.users:
                del _build_locks[path]


@dataclass(frozen=True)
class ThumbnailCache:
    """Share proven drawing inputs within one account and the single Web process."""

    root: Path
    user_id: int

    def render(self, kind: ThumbnailKind, owner_id: int | str, key: str, build: Callable[[], bytes]) -> bytes:
        scope = cache_scope(self.root, self.user_id, kind, owner_id)
        with _scope_access(scope) as allowed:
            return _load_or_build(scope, key, build)[0] if allowed else build()

    def prepare(self, kind: ThumbnailKind, owner_id: int | str, key: str, build: Callable[[], bytes]) -> bool:
        scope = cache_scope(self.root, self.user_id, kind, owner_id)
        with _scope_access(scope) as allowed:
            return allowed and _load_or_build(scope, key, build)[1]


def _load_or_build(scope: Path, key: str, build: Callable[[], bytes]) -> tuple[bytes, bool]:
    cached = read_thumbnail(scope, key)
    if cached is not None:
        return cached, True
    with _build_lock(scope / key):
        cached = read_thumbnail(scope, key)
        if cached is not None:
            return cached, True
        thumbnail = build()
        return thumbnail, save_thumbnail(scope, key, thumbnail)


def read_thumbnail(directory: Path, key: str) -> bytes | None:
    try:
        stored = (directory / f"{key}.thumbnail").read_bytes()
    except OSError:
        return None
    data = stored[32:]
    return data if stored[:32] == sha256(data).digest() else None


def save_thumbnail(directory: Path, key: str, thumbnail: bytes) -> bool:
    final = directory / f"{key}.thumbnail"
    staged = directory / f".{uuid4().hex}.tmp"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(sha256(thumbnail).digest() + thumbnail)
        staged.replace(final)
    except OSError:
        with suppress(OSError):
            staged.unlink(missing_ok=True)
        return False
    return True
