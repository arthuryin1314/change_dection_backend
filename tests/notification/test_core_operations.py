import asyncio
from datetime import datetime
import json

import pytest

from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


def test_terminal_result_is_written_once_across_sessions(account_database):
    from router.notifications.routes import ACCESS_RULES
    from services.notifications.inbox import get_page
    from services.notifications.operations import finish_operation, register_operation

    _, _, _, sessions = account_database

    async def run():
        async with sessions.begin() as db:
            operation_id = await register_operation(db, operation_type="model_validation", initiator_id=2)
        async with sessions.begin() as db:
            assert await finish_operation(
                db, operation_type="model_validation", operation_id=operation_id,
                outcome="failed", title="模型环境准备失败", reason="缺少运行依赖",
            )
        async with sessions.begin() as db:
            assert not await finish_operation(
                db, operation_type="model_validation", operation_id=operation_id,
                outcome="success", title="旧回写不能覆盖第一次结果",
            )
            page = await get_page(db, 2, True, ACCESS_RULES, limit=20, before_id=None)
            (message,) = page.items
            assert (message.outcome, message.reason) == ("failed", "缺少运行依赖")

    asyncio.run(run())


@pytest.mark.parametrize("mark_as_read", ["open_notification", "mark_read", "mark_all_read"])
def test_clear_preview_counts_read_committed_by_another_page(account_database, monkeypatch, mark_as_read):
    from sqlalchemy import func, select

    from models.users import User
    from router.notifications import routes
    from services.notifications.inbox import get_page
    from services.notifications.operations import finish_operation, register_operation

    _, _, _, sessions = account_database
    owner = User(id=2, is_admin=True)

    async def run():
        async with sessions.begin() as db:
            operation_id = await register_operation(db, operation_type="model_validation", initiator_id=owner.id)
            await finish_operation(
                db, operation_type="model_validation", operation_id=operation_id, outcome="success", title="一条新消息",
            )
            (message,) = (await get_page(db, owner.id, True, routes.ACCESS_RULES, limit=20, before_id=None)).items

        async with sessions() as reading, sessions() as previewing, sessions() as observer:
            preview_pid = await previewing.scalar(select(func.pg_backend_pid()))
            read_written = asyncio.Event()
            resume_read_commit = asyncio.Event()
            real_commit = reading.commit

            async def delay_read_commit():
                read_written.set()
                await resume_read_commit.wait()
                await real_commit()

            monkeypatch.setattr(reading, "commit", delay_read_commit)
            mark = getattr(routes, mark_as_read)
            reading_call = mark(reading, owner) if mark_as_read == "mark_all_read" else mark(message.id, reading, owner)
            read_task = asyncio.create_task(reading_call)
            await asyncio.wait_for(read_written.wait(), timeout=5)
            preview_task = asyncio.create_task(routes.preview_clear_read(previewing, owner))

            async def wait_until_preview_returns_or_waits_for_commit():
                while not preview_task.done():
                    if await observer.scalar(select(func.cardinality(func.pg_blocking_pids(preview_pid)))):
                        break
                    await asyncio.sleep(0.01)

            try:
                await asyncio.wait_for(wait_until_preview_returns_or_waits_for_commit(), timeout=5)
            finally:
                resume_read_commit.set()
                await read_task
            preview = json.loads((await preview_task).body)["data"]

        async with sessions() as db:
            cleared = json.loads((await routes.clear_read(datetime.fromisoformat(preview["before"]), db, owner)).body)
        assert cleared["data"]["deleted_count"] == preview["count"] == 1

    asyncio.run(run())


def test_rollback_discards_terminal_message_and_allows_the_actual_result(account_database):
    from router.notifications.routes import ACCESS_RULES
    from services.notifications.inbox import get_page
    from services.notifications.operations import finish_operation, register_operation

    _, _, _, sessions = account_database

    async def run():
        async with sessions.begin() as db:
            operation_id = await register_operation(db, operation_type="model_validation", initiator_id=2)
        with pytest.raises(RuntimeError, match="业务结果写入失败"):
            async with sessions.begin() as db:
                assert await finish_operation(
                    db, operation_type="model_validation", operation_id=operation_id,
                    outcome="success", title="未提交的结果",
                )
                raise RuntimeError("业务结果写入失败")
        async with sessions.begin() as db:
            assert not (await get_page(db, 2, True, ACCESS_RULES, limit=20, before_id=None)).items
            assert await finish_operation(
                db, operation_type="model_validation", operation_id=operation_id,
                outcome="failed", title="实际回写结果",
            )
        async with sessions.begin() as db:
            (message,) = (await get_page(db, 2, True, ACCESS_RULES, limit=20, before_id=None)).items
            assert (message.outcome, message.title) == ("failed", "实际回写结果")

    asyncio.run(run())
