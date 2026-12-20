from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, List, Optional

from fastapi import File, Form, Query, UploadFile
from pydantic import BaseModel, Field, ConfigDict

from utils.date_parser import parse_capture_date


UploadChunk = Annotated[UploadFile, File(alias="chunk")]
ImagePageNumber = Annotated[int, Query(ge=1)]
ImagePageSize = Annotated[int, Query(ge=1, le=100, alias="pageSize")]
ImageKeyword = Annotated[str | None, Query(max_length=100)]
ExpectedImageSha256 = Annotated[str | None, Query(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")]


def _parse_capture_date(value: str) -> date | ValueError:
    try:
        return parse_capture_date(value)
    except ValueError as error:
        # The workflow checks any prior submission before surfacing a date error.
        return error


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

    @property
    def parsed_capture_date(self) -> date | ValueError:
        return _parse_capture_date(self.capture_date)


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

    @property
    def parsed_capture_date(self) -> date | ValueError | None:
        return _parse_capture_date(self.capture_date) if self.capture_date else None


class ImageCreate(BaseModel):
    """影像创建请求"""
    ImgName: str = Field(..., description="影像名称")
    ImgResolution: float = Field(..., description="影像分辨率（米）")
    ImgDate: date = Field(..., description="影像日期")
    satellite: str = Field(..., description="卫星名称")
    type: str = Field(..., description="影像类型")
    region_code: str = Field(..., description="区域代码")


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


class BoundaryFileResponse(BaseModel):
    """边界文件响应"""
    model_config = ConfigDict(from_attributes=True)

    id: int
    image_id: int
    file_prefix: Optional[str]
    shp_path: Optional[str]
    dbf_path: Optional[str]
    prj_path: Optional[str]
