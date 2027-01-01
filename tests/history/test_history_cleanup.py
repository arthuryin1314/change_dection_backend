import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from models.classification_results import ClassificationResult
from models.users import User
from services.history import deletion
from services.image import upload_sessions
from services.resource import cleanup, recovery


def test_identification_cleanup_resumes_after_file_occupancy(monkeypatch, tmp_path):
    result_id = "before-result"
    result = ClassificationResult(id=result_id)
    storage_root = tmp_path / "classifications"
    result_dir = storage_root / result_id
    result_dir.mkdir(parents=True)
    classes, mask = (result_dir / name for name in ("classes.tif", "valid_mask.tif"))
    for target in (classes, mask):
        target.write_bytes(b"old classification")

    monkeypatch.setenv("CLASSIFICATION_RESULT_DIR", str(storage_root))
    monkeypatch.setattr(cleanup, "OPERATION_DIR", tmp_path / "operations")
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(deletion, "retire_exports", AsyncMock())
    monkeypatch.setattr(deletion, "withdrawn_task_results", AsyncMock(return_value={}))
    unlink = Path.unlink

    def remove_while_open(path, *args, **kwargs):
        if path in (classes, mask):
            raise PermissionError("模拟识别成果仍在使用")
        return unlink(path, *args, **kwargs)

    db = SimpleNamespace(
        scalars=AsyncMock(side_effect=lambda statement: SimpleNamespace(
            all=lambda: [result] if statement.column_descriptions[0]["entity"] is ClassificationResult else [],
            first=lambda: None,
        )),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [], scalar_one_or_none=lambda: User(id=4, token_version=0))),
        scalar=AsyncMock(side_effect=lambda statement: True if not statement.get_final_froms() else None),
        delete=AsyncMock(), commit=AsyncMock(),
    )

    class RecoverySession:
        async def __aenter__(self):
            return db

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    preview = asyncio.run(deletion.preview_history_deletion(db, 4, "identification", [result_id]))
    with monkeypatch.context() as occupied:
        occupied.setattr(Path, "unlink", remove_while_open)
        confirmed = asyncio.run(deletion.confirm_history_deletion(
            db, 4, "identification", preview["confirmation_token"], token_version=0,
        ))

    assert confirmed == {"deleted_ids": [result_id], "skipped": []}
    assert classes.exists() and mask.exists()
    asyncio.run(recovery.recover_cleanup_operations(RecoverySession))
    asyncio.run(recovery.recover_cleanup_operations(RecoverySession))
    assert not result_dir.exists()
    assert (storage_root / ".locks" / f"{result_id}.lock").exists()
    assert not list(cleanup.OPERATION_DIR.glob("*.json"))
