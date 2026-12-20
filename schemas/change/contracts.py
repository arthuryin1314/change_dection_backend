from uuid import UUID

from pydantic import BaseModel, Field


class CreateChangeResultRequest(BaseModel):
    request_id: UUID
    before_image_id: int = Field(..., gt=0)
    after_image_id: int = Field(..., gt=0)
    model_id: int = Field(..., gt=0)


class RetryChangeResultRequest(BaseModel):
    request_id: UUID
