from models.change_results import ChangeRequest, DELETED_REQUEST_FINGERPRINT
from schemas.change.errors import (
    CHANGE_RESULT_DELETED,
    CHANGE_SUBMISSION_TEMPORARILY_REJECTED,
    INPUT_VERSION_UNAVAILABLE,
    REQUEST_ID_CONFLICT,
)


class ChangeResultError(Exception):
    def __init__(self, status: int, message: str, data: dict | None = None):
        super().__init__(message)
        self.status = status
        self.data = data


def deleted_submission(request_id: str) -> ChangeResultError:
    return ChangeResultError(
        410, "对应的检测记录已删除。如需再次检测，请重新选择影像和模型，开始新的检测。",
        {"request_id": request_id, "error_code": CHANGE_RESULT_DELETED},
    )


def temporarily_rejected_submission(request_id: str) -> ChangeResultError:
    return ChangeResultError(
        409, "这次变化分析未受理。仍使用原影像、顺序和模型版本时，可以按原编号补交一次。",
        {"request_id": request_id, "error_code": CHANGE_SUBMISSION_TEMPORARILY_REJECTED,
         "submission_status": "not_accepted", "can_resubmit": True},
    )


def unbound_submission_error(binding: ChangeRequest) -> ChangeResultError:
    if binding.request_fingerprint == DELETED_REQUEST_FINGERPRINT:
        return deleted_submission(binding.request_id)
    if binding.unaccepted_inputs_sha256 is not None:
        return temporarily_rejected_submission(binding.request_id)
    rejection = (binding.selection or {}).get("rejection", {})
    return ChangeResultError(
        409, rejection.get("message", "这次变化分析的影像或模型未通过核对，提交未受理。请核对资料后开始新的检测。"),
        {"error_code": INPUT_VERSION_UNAVAILABLE, **{key: value for key, value in rejection.items() if key != "message"},
         "request_id": binding.request_id,
         "submission_status": "not_accepted", "can_resubmit": False},
    )


def submission_rejection(error: ChangeResultError, request_id: str) -> ChangeResultError:
    data = error.data or {}
    if data.get("error_code") in (CHANGE_RESULT_DELETED, REQUEST_ID_CONFLICT, CHANGE_SUBMISSION_TEMPORARILY_REJECTED):
        return error
    return ChangeResultError(error.status, str(error), {
        **data, "request_id": request_id, "submission_status": "not_accepted", "can_resubmit": False,
    })
