from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, BinaryIO, List, Optional

from fastapi import File, Form, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, ConfigDict
from starlette.datastructures import UploadFile as ParsedUploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException

from utils.date_parser import parse_capture_date


UPLOAD_CHUNK_BODY = {"requestBody": {
    "required": True,
    "content": {"multipart/form-data": {"schema": {
        "type": "object", "required": ["chunk"], "properties": {"chunk": {"type": "string", "format": "binary"}},
    }}},
}}
ImagePageNumber = Annotated[int, Query(ge=1)]
ImagePageSize = Annotated[int, Query(ge=1, le=100, alias="pageSize")]
ImageKeyword = Annotated[str | None, Query(max_length=100)]
ExpectedImageSha256 = Annotated[str | None, Query(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")]


@asynccontextmanager
async def read_upload_chunk(request: Request) -> AsyncIterator[BinaryIO]:
    async def receive():
        message = await request.receive()
        if message["type"] == "http.disconnect":
            # Starlette closes partially spooled files when multipart parsing raises this error.
            raise MultiPartException("分片上传连接已中断，请选择原文件继续上传")
        return message

    try:
        form = await Request(request.scope, receive).form()
    except HTTPException:
        raise
    except Exception as exc:
        # Keep the same 400 boundary response as FastAPI's automatic multipart parsing.
        raise HTTPException(400, "系统无法读取这次上传的数据，请重新上传分片") from exc
    try:
        chunk = form.get("chunk")
        if not isinstance(chunk, ParsedUploadFile):
            raise RequestValidationError([{
                "type": "missing" if chunk in (None, "") else "value_error", "loc": ("body", "chunk"),
                "msg": "This field requires a file", "input": chunk,
            }])
        yield chunk.file
    finally:
        await form.close()


@dataclass
class ImageCreateForm:
    upload_id: Annotated[str, Form(alias="uploadId")]
    image_name: Annotated[str, Form(alias="imageName")]
    resolution: Annotated[float, Form()]
    capture_date: Annotated[str, Form(alias="captureDate")]
    satellite: Annotated[str, Form()]
    image_type: Annotated[str, Form(alias="imageType")]
    region_code: Annotated[str, Form(alias="regionCode")]
    boundary_files: Annotated[list[UploadFile], File(alias="boundaryFiles")]

    def parse_capture_date(self) -> date:
        return parse_capture_date(self.capture_date)


@dataclass
class ImageEditForm:
    image_id: int
    upload_id: Annotated[str | None, Form(alias="uploadId")] = None
    image_name: Annotated[str | None, Form(alias="imageName")] = None
    resolution: Annotated[float | None, Form()] = None
    capture_date: Annotated[str | None, Form(alias="captureDate")] = None
    satellite: Annotated[str | None, Form()] = None
    image_type: Annotated[str | None, Form(alias="imageType")] = None
    region_code: Annotated[str | None, Form(alias="regionCode")] = None
    boundary_files: Annotated[list[UploadFile] | None, File(alias="boundaryFiles")] = None

    def parse_capture_date(self) -> date | None:
        return parse_capture_date(self.capture_date) if self.capture_date else None


class ImageResponse(BaseModel):
    """影像响应"""
    model_config = ConfigDict(from_attributes=True)

    id: int
    image_name: str
    resolution: Optional[float]
    capture_date: Optional[date]
    satellite: Optional[str]
    image_type: Optional[str]
    region_code: Optional[str]
    img_path: Optional[str]
    bbox: Optional[list[float]] = None
    layer_name: Optional[str] = None
    wms_url: Optional[str] = None
    shp_path: Optional[str] = None
    dbf_path: Optional[str] = None
    prj_path: Optional[str] = None
    upload_time: Optional[datetime]


class ImagePageData(BaseModel):
    items: List[ImageResponse]
    total: int
    page: int
    page_size: int = Field(serialization_alias="pageSize")
    total_pages: int = Field(serialization_alias="totalPages")


class ImagePageResponse(BaseModel):
    code: int
    message: str
    data: ImagePageData


class ImageRecordResponse(BaseModel):
    code: int
    message: str
    data: ImageResponse


class UploadSessionRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    file_name: str = Field(alias="fileName", min_length=1, max_length=128)
    file_size: int = Field(alias="fileSize", gt=0)
    chunk_size: int = Field(alias="chunkSize", gt=0)
    total_chunks: int = Field(alias="totalChunks", gt=0)
    file_hash: str = Field(
        alias="fileHash",
        min_length=32,
        max_length=32,
        pattern=r"^[0-9a-fA-F]{32}$",
    )


class UploadSessionData(BaseModel):
    upload_id: str = Field(serialization_alias="uploadId")
    uploaded_chunks: List[int] = Field(serialization_alias="uploadedChunks")
    total_chunks: int = Field(serialization_alias="totalChunks")


class UploadSessionResponse(BaseModel):
    code: int
    message: str
    data: UploadSessionData
