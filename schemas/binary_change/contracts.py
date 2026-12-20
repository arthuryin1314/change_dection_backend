from typing import Annotated

from fastapi import Path, Query
from pydantic import BaseModel, PositiveInt

from utils.gis.raster_vector_export import VectorFormat


BinaryTaskId = Annotated[str, Path()]
BinaryHistoryPage = Annotated[int, Query(ge=1)]
BinaryHistoryPageSize = Annotated[int, Query(ge=1, le=100)]
BinaryVectorFormat = Annotated[VectorFormat, Query()]


class CreateBinaryChangeTask(BaseModel):
    before_image_id: PositiveInt
    after_image_id: PositiveInt
    model_id: PositiveInt
