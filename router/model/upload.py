"""Model HTTP errors and raw multipart limits before upload spooling."""
from fastapi import HTTPException, Request
from fastapi.routing import APIRoute

from schemas.model.contracts import ModelUploadFormError
from services.model.packages import InvalidModelPackage, ModelPackageTooLarge, PackageLimits
from services.model.registry import ModelConflict, ModelNotFound, ModelTypeMismatch


UPLOAD_BODY_LIMIT = PackageLimits().archive_bytes + 1024 * 1024


class ModelRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle_model(request: Request):
            if request.method == "POST" and request.url.path.rstrip("/") == "/api/models/upload":
                request = _bound_upload(request)
            try:
                return await handler(request)
            except ModelNotFound as exc:
                raise HTTPException(404, str(exc)) from exc
            except ModelConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            except ModelPackageTooLarge as exc:
                raise HTTPException(413, str(exc)) from exc
            except (ModelUploadFormError, InvalidModelPackage, ModelTypeMismatch) as exc:
                raise HTTPException(422, str(exc)) from exc

        return handle_model


def _bound_upload(request: Request) -> Request:
    length = request.headers.get("content-length")
    if length is not None:
        try:
            size = int(length)
        except ValueError as exc:
            raise HTTPException(400, "无效 Content-Length") from exc
        if size < 0:
            raise HTTPException(400, "无效 Content-Length")
        if size > UPLOAD_BODY_LIMIT:
            raise HTTPException(413, "上传请求大小超限")
    received = 0

    async def receive():
        nonlocal received
        message = await request.receive()
        if message["type"] == "http.request":
            received += len(message["body"])
            if received > UPLOAD_BODY_LIMIT:
                raise HTTPException(413, "上传请求大小超限")
        return message

    return Request(request.scope, receive=receive)
