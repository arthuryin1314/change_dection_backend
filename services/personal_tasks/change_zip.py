from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from crud.personal_tasks import attempts
from models.change_zip_exports import ChangeZipExport
from services.personal_tasks.attempts import finish_attempt


def zip_title(export: ChangeZipExport) -> str:
    return f"分类对比 ZIP 打包 · 成果 #{export.result_id}"


async def record_zip_outcome(db: AsyncSession, export: ChangeZipExport, now: datetime) -> None:
    rows = await attempts.list_owned_task_attempts(db, export.user_id, export.task_id)
    if not rows:
        return
    task, attempt = rows[-1]
    if task.kind != "change_zip" or attempt.status != "PROCESSING":
        return
    if export.status == "ready":
        await finish_attempt(db, attempt, task, "SUCCEEDED", now, None, title=zip_title(export))
    else:
        message = export.reason or "分类对比 ZIP 打包失败，请重试。"
        await finish_attempt(db, attempt, task, "FAILED", now,
                             {"code": "CHANGE_ZIP_FAILED", "message": message}, title=zip_title(export))
