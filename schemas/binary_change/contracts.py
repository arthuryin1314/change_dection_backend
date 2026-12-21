from typing import Annotated, Literal

from fastapi import Path, Query
from pydantic import BaseModel, PositiveInt

from utils.gis.raster_vector_export import VectorFormat


BinaryTaskId = Annotated[str, Path()]
BinaryHistoryPage = Annotated[int, Query(ge=1)]
BinaryHistoryPageSize = Annotated[int, Query(ge=1, le=100)]
BinaryVectorFormat = Annotated[VectorFormat, Query()]
BinaryReportUnit = Annotated[Literal["m2", "ha", "km2"], Query()]


class CreateBinaryChangeTask(BaseModel):
    before_image_id: PositiveInt
    after_image_id: PositiveInt
    model_id: PositiveInt
