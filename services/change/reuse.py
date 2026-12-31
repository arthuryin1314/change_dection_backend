"""Verify completed comparison files before the acceptance transaction."""

import asyncio
from dataclasses import dataclass
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from crud.change import results as crud_results
from models.change_results import ChangeResult, has_saved_matrix
from services.change.artifacts import ARTIFACT_FILES
from services.change.downloads import artifact_path
from services.change.errors import ChangeResultError
from services.change.storage import resolve_artifact_file
from utils.content_hash import FileIdentity


@dataclass(frozen=True)
class VerifiedComparison:
    id: int
    identity: str
    files: tuple[tuple[str, FileIdentity], ...]

    @property
    def intact(self) -> bool:
        return bool(self.files)

    def matches(self) -> bool:
        if not self.intact:
            return False
        try:
            for name, expected in self.files:
                path = resolve_artifact_file(self.id, name)
                if path is None or FileIdentity.from_path(path) != expected:
                    return False
        except OSError:
            return False
        return True


def _verify(row: ChangeResult) -> VerifiedComparison | None:
    files = []
    try:
        for name, _ in ARTIFACT_FILES.values():
            path = resolve_artifact_file(row.id, name)
            if path is None:
                break
            signature = FileIdentity.from_path(path)
            validated, _ = artifact_path(row, name)
            if validated != path or FileIdentity.from_path(validated) != signature:
                break
            files.append((name, signature))
    except (ChangeResultError, OSError):
        pass
    if len(files) == len(ARTIFACT_FILES):
        return VerifiedComparison(row.id, cast(str, row.orchestration_identity_sha256), tuple(files))
    if has_saved_matrix(row):
        return VerifiedComparison(row.id, cast(str, row.orchestration_identity_sha256), ())
    return None


async def prepare_saved_reuse(db: AsyncSession, user_id: int, identity: str) -> VerifiedComparison | None:
    row = await crud_results.get_reuse_candidate(db, user_id, identity)
    if row is not None:
        db.expunge(row)
    await db.rollback()
    return await asyncio.to_thread(_verify, row) if row is not None else None
