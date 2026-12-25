"""Evidence used to resume an accepted comparison in the Web process."""

from contextlib import contextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from crud.inference.jobs import ClassificationProgress, get_classification_progress
from models.change_results import ChangeResult
from models.classification_results import ClassificationResult
from schemas.change.status import FAILED, PROCESSING, SUCCEEDED


PERIODS = ("before", "after")
_checking: dict[tuple[int, str], bool] = {}


class InputVersionError(RuntimeError):
    pass


class RecoveryPending(RuntimeError):
    pass


class IdentificationExecutionError(RuntimeError):
    def __init__(self, period: str, detail: str):
        super().__init__(detail)
        self.period = period


@contextmanager
def track_verification(result_id: int, owner: str):
    set_checking(result_id, owner, True)
    try:
        yield
    finally:
        _checking.pop((result_id, owner))


def set_checking(result_id: int, owner: str, checking: bool) -> None:
    _checking[(result_id, owner)] = checking


def is_checking(row: ChangeResult, *, stale: bool) -> bool:
    return _checking.get((row.id, row.lease_owner), stale)


def _verified_period(
    live: ClassificationProgress | None, *, row: ChangeResult, period: str,
) -> ClassificationResult | None:
    submitted = row.submitted_inputs
    if live is None or live.record is None:
        raise InputVersionError(f"原{period}期识别记录已不可用")
    record = live.record
    identity = submitted[period]["identity_sha256"]
    if record.identity_sha256 != identity or (
        record.source_image_id is not None and record.source_image_id != submitted[f"{period}_image_id"]
    ):
        raise InputVersionError(f"原{period}期识别记录与任务输入不一致")
    job = live.job
    if job is not None and (live.job_user_id != row.user_id or live.job_identity_sha256 != identity):
        raise InputVersionError(f"原{period}期推理作业与任务输入不一致")
    if record.status == SUCCEEDED:
        return record
    if record.status == FAILED:
        if job is not None and job.cleanup_pending:
            raise RecoveryPending(f"原{period}期推理作业仍在清理执行资源")
        raise IdentificationExecutionError(period, record.failure_detail or "原识别作业执行失败")
    if record.status != PROCESSING or job is None or job.status not in ("QUEUED", "RUNNING"):
        raise RecoveryPending(f"暂不能核实原{period}期推理作业的状态")
    if job.version_id != submitted["model"]["version_id"]:
        raise InputVersionError(f"原{period}期推理作业使用的模型版本不一致")
    if job.status == "RUNNING":
        if not job.worker_id or not job.container_name:
            raise RecoveryPending(f"暂不能核实原{period}期推理作业的执行实例")
        if len(set(job.gpu_devices)) != len(job.gpu_devices) or len(job.gpu_devices) != live.required_gpu_count:
            raise RecoveryPending(f"暂不能核实原{period}期推理作业的 GPU 分配")
    return None


async def verify_classification_periods(db: AsyncSession, row: ChangeResult) -> dict[str, ClassificationResult]:
    submitted = row.submitted_inputs
    if any(period not in submitted or "result_id" not in submitted[period] for period in PERIODS):
        raise InputVersionError("未保存两期识别结果的编号")
    live = await get_classification_progress(db, row.user_id, {submitted[p]["result_id"] for p in PERIODS})
    ready = {}
    for period in PERIODS:
        record = _verified_period(live.get(submitted[period]["result_id"]), row=row, period=period)
        if record is not None:
            ready[period] = record
    return ready
