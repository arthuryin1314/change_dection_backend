from fastapi import HTTPException
from fastapi.responses import FileResponse, Response
from starlette.types import Receive, Scope, Send

from services.exports import artifacts, downloads
from services.resource import downloads as result_downloads


NO_STORE = {"Cache-Control": "no-store"}


def export_http_error(exc: artifacts.ExportError) -> HTTPException:
    detail = str(exc) if exc.data is None else {"message": str(exc), "data": exc.data}
    return HTTPException(exc.status, detail, headers=NO_STORE)


class LeasedDownload(FileResponse):
    def __init__(
        self, file: downloads.DownloadFile, delivery: downloads.DownloadDelivery = downloads.vector, *,
        disposition: str = "attachment",
    ):
        super().__init__(file.path, filename=file.filename, media_type=file.media_type, headers=NO_STORE,
                         content_disposition_type=disposition)
        self.export_id = file.export_id
        self.delivery = delivery

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.delivery.release(self.export_id)


class LeasedLegacyPdf(Response):
    def __init__(self, content: bytes, download: result_downloads.ResourceDownload):
        super().__init__(content, media_type="application/pdf", headers=NO_STORE)
        self.download = download

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            result_downloads.release(self.download)
