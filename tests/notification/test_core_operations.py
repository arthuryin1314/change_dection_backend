import asyncio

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
