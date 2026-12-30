"""Model HTTP errors and raw multipart limits before upload spooling."""
from fastapi import HTTPException, Request
from fastapi.routing import APIRoute

from schemas.model.contracts import ModelUploadFormError
from services.model.packages import InvalidModelPackage, ModelPackageTooLarge, PackageLimits, format_package_size
from services.model.registry import ModelConflict, ModelNotFound, ModelTypeMismatch
from services.model.upload_submissions import UploadSubmissionConflict, UploadSubmissionDeleted, UploadSubmissionNotAccepted
from services.model.validation_notifications import ValidationInitiatorForbidden, ValidationInitiatorMissing
from utils.web.response import error_response


MODEL_ARCHIVE_LIMIT = PackageLimits().archive_bytes
UPLOAD_BODY_LIMIT = MODEL_ARCHIVE_LIMIT + 1024 * 1024
UPLOAD_BODY_TOO_LARGE = (
    f"上传总量超过 {format_package_size(UPLOAD_BODY_LIMIT)}，请将 ZIP 缩小到 "
    f"{format_package_size(MODEL_ARCHIVE_LIMIT)} 以内后重新上传。"
)
_INVALID_UPLOAD_LENGTH = "无法识别上传数据的大小，模型包未接收。请重新上传，若仍失败，请联系开发人员"


class ModelRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle_model(request: Request):
            if request.method == "POST" and request.url.path.rstrip("/") == "/api/models/upload":
                request = _bound_upload(request)
            try:
                return await handler(request)
            except ValidationInitiatorMissing as exc:
                raise HTTPException(401, "token过期或无效") from exc
            except ValidationInitiatorForbidden as exc:
                raise HTTPException(403, "当前账号没有管理员权限，无法修改模型目录") from exc
            except ModelNotFound as exc:
                raise HTTPException(404, str(exc)) from exc
            except ModelConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            except UploadSubmissionConflict as exc:
                return error_response(409, str(exc), {"error_code": "MODEL_UPLOAD_SUBMISSION_CONFLICT"})
            except UploadSubmissionDeleted as exc:
                return error_response(410, str(exc), {"error_code": "MODEL_UPLOAD_SUBMISSION_DELETED"})
            except UploadSubmissionNotAccepted as exc:
                return error_response(410, str(exc), {"error_code": "MODEL_UPLOAD_SUBMISSION_NOT_ACCEPTED"})
            except ModelPackageTooLarge as exc:
                return error_response(413, str(exc), {
                    "error_code": "UPLOAD_TOO_LARGE", "field": "file",
                })
            except ModelUploadFormError as exc:
                data: dict[str, str | list[str]] = {"error_code": "INVALID_FIELD"}
                if exc.field is not None:
                    data["field"] = exc.field
                return error_response(422, str(exc), data)
            except InvalidModelPackage as exc:
                data = {"error_code": "MODEL_PACKAGE_INVALID", "field": "file"}
                if exc.missing_items is not None:
                    data.update(error_code="MODEL_PACKAGE_MISSING_ITEMS", missing_items=exc.missing_items)
                return error_response(422, str(exc), data)
            except ModelTypeMismatch as exc:
                return error_response(422, str(exc), {
                    "error_code": "MODEL_TYPE_MISMATCH", "field": "file",
                })

        return handle_model


def _bound_upload(request: Request) -> Request:
    length = request.headers.get("content-length")
    if length is not None:
        try:
            size = int(length)
        except ValueError as exc:
            raise HTTPException(400, _INVALID_UPLOAD_LENGTH) from exc
        if size < 0:
            raise HTTPException(400, _INVALID_UPLOAD_LENGTH)
        if size > UPLOAD_BODY_LIMIT:
            raise HTTPException(413, UPLOAD_BODY_TOO_LARGE)
    received = 0

    async def receive():
        nonlocal received
        message = await request.receive()
        if message["type"] == "http.request":
            received += len(message["body"])
            if received > UPLOAD_BODY_LIMIT:
                raise HTTPException(413, UPLOAD_BODY_TOO_LARGE)
        return message

    return Request(request.scope, receive=receive)
