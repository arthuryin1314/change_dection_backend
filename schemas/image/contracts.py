from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from math import isfinite
from typing import Annotated, BinaryIO, List, Literal, Optional, overload

from fastapi import Form, Query, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, ConfigDict, PlainSerializer, model_validator
from starlette.datastructures import UploadFile as ParsedUploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException, MultiPartParser, parse_options_header

from schemas.image.resolution import ImageFieldError, Resolution, parse_resolution
from models.personal_tasks import TaskKind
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
ImageSuggestionField = Literal["satellite", "imageType", "regionCode"]
ImageSuggestionQuery = Annotated[str, Query(max_length=200)]
ExpectedImageSha256 = Annotated[str | None, Query(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")]
ImageVersion = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
ExpectedImageVersion = Annotated[str | None, Query(pattern=r"^[0-9a-f]{32}$")]


@dataclass
class ImageMapQuery:
    layer_name: Annotated[str, Query(min_length=1, max_length=512, pattern=r"^[^,:%\x00-\x1f\x7f]+$")]
    bbox: Annotated[str, Query(min_length=1, max_length=180)]
    width: Annotated[int, Query(ge=1, le=2048)]
    height: Annotated[int, Query(ge=1, le=2048)]
    content_version: Annotated[str | None, Query(min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")] = None

    def parse_bbox(self) -> tuple[float, float, float, float]:
        message = "地图范围格式不正确，请刷新地图后重试"
        try:
            west, south, east, north = map(float, self.bbox.split(","))
        except ValueError as exc:
            raise ImageFieldError("bbox", message) from exc
        if not all(map(isfinite, (west, south, east, north))) or not (west < east and south < north):
            raise ImageFieldError("bbox", message)
        return west, south, east, north


@asynccontextmanager
async def read_upload_chunk(request: Request) -> AsyncIterator[BinaryIO]:
    async def receive():
        message = await request.receive()
        if message["type"] == "http.disconnect":
            # Starlette closes partially spooled files when multipart parsing raises this error.
            raise MultiPartException("分片上传连接已中断，请选择原文件继续上传")
        return message

    incoming = Request(request.scope, receive)
    try:
        content_type, _ = parse_options_header(incoming.headers.get("Content-Type"))
        if content_type == b"multipart/form-data":
            # The upload slot and one-file limit bound file buffering per active request.
            async with aclosing(incoming.stream()) as stream:
                form = await _ImageChunkMultipartParser(incoming.headers, stream, max_files=1).parse()
        else:
            form = await incoming.form()
    except HTTPException:
        raise
    except Exception as exc:
        # Keep the same 400 boundary response as FastAPI's automatic multipart parsing.
        raise HTTPException(400, detail={
            "message": "系统无法读取这次上传的数据，请重新上传分片", "data": {"field": "chunk"},
        }) from exc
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


class _ImageChunkMultipartParser(MultiPartParser):
    # Larger legacy chunks still spool to disk.
    spool_max_size = 32 * 1024 * 1024


@dataclass
class ImageCreateForm:
    upload_id: Annotated[str, Form(alias="uploadId", media_type="multipart/form-data")]
    image_name: Annotated[str, Form(alias="imageName", max_length=255)]
    capture_date: Annotated[str, Form(alias="captureDate")]
    resolution: Annotated[str | None, Form()] = None
    resolution_x: Annotated[str | None, Form(alias="resolutionX")] = None
    resolution_y: Annotated[str | None, Form(alias="resolutionY")] = None
    satellite: Annotated[str | None, Form(max_length=200)] = None
    image_type: Annotated[str | None, Form(alias="imageType", max_length=50)] = None
    region_code: Annotated[str | None, Form(alias="regionCode", max_length=20)] = None
    region_version: Annotated[str | None, Form(alias="regionVersion", max_length=32)] = None

    def parse_capture_date(self) -> date:
        return parse_capture_date(self.capture_date)

    def parse_resolution(self) -> Resolution:
        result = parse_resolution(self.resolution, self.resolution_x, self.resolution_y, required=True)
        assert result is not None
        return result


@dataclass
class ImageEditForm:
    image_id: int
    upload_id: Annotated[str | None, Form(alias="uploadId", media_type="multipart/form-data")] = None
    image_name: Annotated[str | None, Form(alias="imageName", max_length=255)] = None
    resolution: Annotated[str | None, Form()] = None
    resolution_x: Annotated[str | None, Form(alias="resolutionX")] = None
    resolution_y: Annotated[str | None, Form(alias="resolutionY")] = None
    capture_date: Annotated[str | None, Form(alias="captureDate")] = None
    satellite: Annotated[str | None, Form(max_length=200)] = None
    image_type: Annotated[str | None, Form(alias="imageType", max_length=50)] = None
    region_code: Annotated[str | None, Form(alias="regionCode", max_length=20)] = None
    region_version: Annotated[str | None, Form(alias="regionVersion", max_length=32)] = None

    def parse_capture_date(self) -> date | None:
        return parse_capture_date(self.capture_date) if self.capture_date is not None else None

    def parse_resolution(self) -> Resolution | None:
        return parse_resolution(self.resolution, self.resolution_x, self.resolution_y, required=False)


async def read_explicit_empty_fields(request: Request, form: ImageCreateForm | ImageEditForm) -> None:
    # FastAPI interprets empty Form strings as missing. Preserve the client's intent for edits.
    supplied = await request.form()
    for attribute, field in (
        ("image_name", "imageName"), ("capture_date", "captureDate"),
        ("resolution", "resolution"), ("resolution_x", "resolutionX"), ("resolution_y", "resolutionY"),
        ("satellite", "satellite"), ("image_type", "imageType"), ("region_code", "regionCode"),
        ("region_version", "regionVersion"),
    ):
        if supplied.get(field) == "":
            setattr(form, attribute, "")
    for attribute in ("satellite", "image_type", "region_code"):
        value = getattr(form, attribute)
        if value is not None:
            setattr(form, attribute, value.strip())


@overload
def parse_image_name(raw: str) -> str: ...


@overload
def parse_image_name(raw: None) -> None: ...


def parse_image_name(raw: str | None) -> str | None:
    if raw is None:
        return None
    name = raw.strip()
    if not name:
        raise ImageFieldError("imageName", "请填写影像名称")
    return name


ResolutionDecimal = Annotated[
    Decimal, PlainSerializer(lambda value: format(value, "f"), return_type=str, when_used="json"),
]


MapStatus = Literal["pending", "publishing", "ready", "failed", "unavailable"]


class ImageResponse(BaseModel):
    """影像响应"""
    model_config = ConfigDict(from_attributes=True)

    id: int
    image_name: str
    resolution: Optional[float]
    resolution_x: ResolutionDecimal | None
    resolution_y: ResolutionDecimal | None
    content_version: str | None
    image_version: ImageVersion
    capture_date: Optional[date]
    satellite: Optional[str]
    image_type: Optional[str]
    region_code: Optional[str]
    region_name: str | None
    img_path: Optional[str]
    bbox: Optional[list[float]] = None
    layer_name: Optional[str] = None
    wms_url: Optional[str] = None
    map_status: MapStatus
    map_error: str | None = None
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


class ImageSuggestion(BaseModel):
    value: str
    label: str
    source: Literal["builtin", "personal", "division"]
    version: str | None = None
    provider: str | None = None
    updated_at: date | None = None


class ImageSuggestionData(BaseModel):
    items: list[ImageSuggestion]


class ImageSuggestionResponse(BaseModel):
    code: int
    message: str
    data: ImageSuggestionData


class UploadSessionRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    file_name: str = Field(alias="fileName", min_length=1, max_length=128)
    file_size: int = Field(alias="fileSize", gt=0, le=2**63 - 1)
    chunk_size: int = Field(alias="chunkSize", gt=0, le=2**63 - 1)
    total_chunks: int = Field(alias="totalChunks", gt=0, le=2**31 - 1)
    file_hash: str = Field(
        alias="fileHash",
        pattern=r"^(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{64})$",
    )
    upload_id: str | None = Field(default=None, alias="uploadId", pattern=r"^[0-9a-f]{32}$")
    hash_algorithm: Literal["md5", "sha256-parts-v1"] | None = Field(default=None, alias="hashAlgorithm")
    purpose: Literal["create", "replace"] | None = None
    target_image_id: int | None = Field(default=None, alias="targetImageId", gt=0, le=2**31 - 1)
    target_image_version: ImageVersion | None = Field(default=None, alias="targetImageVersion")

    @model_validator(mode="after")
    def validate_receipt_binding(self) -> "UploadSessionRequest":
        if len(self.file_hash) != (64 if self.hash_algorithm == "sha256-parts-v1" else 32):
            raise ValueError("文件指纹与指纹算法不匹配")
        if self.target_image_version is not None and self.purpose != "replace":
            raise ValueError("目标版本只用于替换影像")
        if any(value is not None for value in (self.upload_id, self.hash_algorithm, self.purpose, self.target_image_id)):
            if self.upload_id is None or self.hash_algorithm is None or self.purpose is None:
                raise ValueError("请提供上传编号、文件指纹算法和上传用途")
            if (self.purpose == "replace") != (self.target_image_id is not None):
                raise ValueError("替换影像时需要提供目标编号，新增影像不需要")
        return self


class UploadSessionData(BaseModel):
    upload_id: str = Field(serialization_alias="uploadId")
    uploaded_chunks: List[int] = Field(serialization_alias="uploadedChunks")
    total_chunks: int = Field(serialization_alias="totalChunks")
    uploaded_bytes: int | None = Field(default=None, serialization_alias="uploadedBytes")
    file_size: int | None = Field(default=None, serialization_alias="fileSize")
    expires_at: datetime | None = Field(default=None, serialization_alias="expiresAt")
    status: Literal[
        "uploading", "awaiting_confirmation", "paused", "processing", "saved", "cancelled", "expired",
    ] | None = None
    purpose: Literal["create", "replace"] | None = None
    target_image_id: int | None = Field(default=None, serialization_alias="targetImageId")
    result_image_id: int | None = Field(default=None, serialization_alias="resultImageId")
    result_content_version: str | None = Field(default=None, serialization_alias="resultContentVersion")
    result_state: Literal["current", "replaced", "deleted"] | None = Field(default=None, serialization_alias="resultState")


class UploadSessionResponse(BaseModel):
    code: int
    message: str
    data: UploadSessionData


class ImageMutationReference(BaseModel):
    kind: TaskKind
    business_id: str
    task_id: int | None
    status: str
    history_available: bool


class ImageMutationPreview(BaseModel):
    image_id: int
    image_version: ImageVersion
    references: list[ImageMutationReference]


class ImageMutationPreviewResponse(BaseModel):
    code: int
    message: str
    data: ImageMutationPreview
