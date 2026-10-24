"""Limit raw multipart traffic before Starlette writes upload spool files."""
from fastapi import HTTPException, Request
from fastapi.routing import APIRoute

from services.model_packages import PackageLimits


UPLOAD_BODY_LIMIT = PackageLimits().archive_bytes + 1024 * 1024


class BoundedModelUploadRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def bounded(request: Request):
            if request.method != "POST" or request.url.path.rstrip("/") != "/api/models/upload":
                return await handler(request)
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

            return await handler(Request(request.scope, receive=receive))

        return bounded
