from typing import Annotated
from uuid import UUID

from fastapi import Path, Query
from pydantic import BaseModel, Field

from utils.gis.raster_vector_export import VectorFormat


ChangeRequestId = Annotated[UUID, Path()]
ChangeResultId = Annotated[int, Path()]
ChangeArtifactName = Annotated[str, Path()]
ChangePage = Annotated[int, Query(ge=1)]
ChangePageSize = Annotated[int, Query(ge=1, le=100)]
ChangeVectorFormat = Annotated[VectorFormat, Query()]
ReportUnitQuery = Annotated[str, Query()]
REPORT_UNITS = ("m2", "ha", "km2")


class CreateChangeResultRequest(BaseModel):
    request_id: UUID
    before_image_id: int = Field(..., gt=0)
    after_image_id: int = Field(..., gt=0)
    model_id: int = Field(..., gt=0)


class RetryChangeResultRequest(BaseModel):
    request_id: UUID
