from datetime import datetime

from sqlalchemy import exists, or_, update

from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from services.identification_results import FAILED, PROCESSING


async def recover_expired_processing_results(session_factory, *, now: datetime) -> int:
    statement = (
        update(ClassificationResult)
        .where(
            ClassificationResult.status == PROCESSING,
            ~exists().where(InferenceJob.result_id == ClassificationResult.id),
            or_(
                ClassificationResult.lease_expires_at.is_(None),
                ClassificationResult.lease_expires_at <= now,
            ),
        )
        .values(
            status=FAILED,
            completed_at=now,
            failure_detail="处理进程中断，可重新提交",
            lease_expires_at=None,
        )
    )
    async with session_factory() as session:
        result = await session.execute(statement)
        await session.commit()
        return result.rowcount
