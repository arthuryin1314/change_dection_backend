import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services.accounts import account_closure


def _db(*, commit=None):
    return SimpleNamespace(
        commit=AsyncMock(side_effect=commit),
        rollback=AsyncMock(),
    )


def _stubs(monkeypatch, *, user=True, cleanup=False):
    monkeypatch.setattr(
        account_closure,
        "get_user_by_id",
        AsyncMock(return_value=SimpleNamespace(id=7) if user else None),
    )
    monkeypatch.setattr(
        account_closure,
        "delete_user_record",
        AsyncMock(return_value={"user_id": 7}),
    )
    monkeypatch.setattr(
        account_closure, "has_unfinished_binary_tasks", AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        account_closure, "has_unfinished_classification", AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        account_closure, "has_processing_comparison", AsyncMock(return_value=False),
    )
    monkeypatch.setattr(account_closure, "has_active_exports", AsyncMock(return_value=False))
    monkeypatch.setattr(account_closure, "invalidate_user", AsyncMock())
    monkeypatch.setattr(account_closure.pdf_reports, "has_active_reports", AsyncMock(return_value=False))
    monkeypatch.setattr(account_closure.pdf_reports, "invalidate_user", AsyncMock())
    monkeypatch.setattr(account_closure.change_zip, "has_active", AsyncMock(return_value=False))
    monkeypatch.setattr(account_closure.change_zip, "invalidate_user", AsyncMock())
    monkeypatch.setattr(
        account_closure, "has_pending_map_publications", AsyncMock(return_value=False),
    )
    monkeypatch.setattr(account_closure, "try_area_guard", AsyncMock(return_value=True))
    monkeypatch.setattr(account_closure.recovery, "has_unresolved_account_operations", Mock(return_value=False))
    monkeypatch.setattr(account_closure.upload_sessions, "has_unresolved_account_uploads", Mock(return_value=False))
    monkeypatch.setattr(account_closure.crud_images, "lock_images_for_owner", AsyncMock(return_value=[]))
    monkeypatch.setattr(account_closure.crud_images, "delete_images", AsyncMock())
    monkeypatch.setattr(
        account_closure, "binary_result_ids_for_owner", AsyncMock(return_value=()),
    )
    monkeypatch.setattr(account_closure, "comparison_result_ids_for_owner", AsyncMock(return_value=()))
    monkeypatch.setattr(account_closure.cleanup, "prepare_account_cleanup", AsyncMock(return_value="op-1"))
    finish_cleanup = AsyncMock(return_value=cleanup)
    monkeypatch.setattr(
        account_closure.recovery,
        "recover_operation",
        finish_cleanup,
        raising=False,
    )
    return finish_cleanup


def test_closing_missing_account_rolls_back_without_committing(monkeypatch):
    finish_cleanup = _stubs(monkeypatch, user=False)
    db = _db()

    with pytest.raises(account_closure.AccountNotFoundError, match="用户不存在"):
        asyncio.run(account_closure.close_account(db, 7))

    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
    finish_cleanup.assert_not_awaited()


def test_closing_account_retains_cleanup_record_when_commit_fails(monkeypatch):
    finish_cleanup = _stubs(monkeypatch)
    cancel_cleanup = Mock()
    monkeypatch.setattr(account_closure.cleanup, "cancel_cleanup", cancel_cleanup)
    db = _db(commit=RuntimeError("commit failed"))

    with pytest.raises(account_closure.AccountClosureFailedError) as failed:
        asyncio.run(account_closure.close_account(db, 7))

    assert str(failed.value.__cause__) == "commit failed"
    db.commit.assert_awaited_once()
    db.rollback.assert_awaited_once()
    finish_cleanup.assert_not_awaited()
    cancel_cleanup.assert_not_called()


def test_closing_account_succeeds_when_post_commit_cleanup_fails(monkeypatch):
    finish_cleanup = _stubs(monkeypatch, cleanup=False)
    db = _db()

    result = asyncio.run(account_closure.close_account(db, 7))

    assert result == {"id": 7, "deleted_images": 0}
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()
    finish_cleanup.assert_awaited_once_with(db, "op-1")
