from fastapi.responses import FileResponse
from starlette.types import Receive, Scope, Send

from services.resource import downloads


class ResultDownload(FileResponse):
    def __init__(self, download: downloads.ResourceDownload, *, media_type: str, filename: str):
        assert download.path is not None
        super().__init__(download.path, media_type=media_type, filename=filename, headers={"Cache-Control": "no-store"})
        self.download = download

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            downloads.release(self.download)
