from pathlib import Path

from fastapi.responses import FileResponse
from starlette.types import Receive, Scope, Send

from services.resource import downloads


class ResultDownload(FileResponse):
    def __init__(self, path: Path, *, media_type: str, filename: str):
        super().__init__(path, media_type=media_type, filename=filename, headers={"Cache-Control": "no-store"})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            downloads.release(Path(self.path))
