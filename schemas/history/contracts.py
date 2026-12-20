from typing import Annotated, Literal

from pydantic import BaseModel, Field


IdentificationId = Annotated[str, Field(strict=True, min_length=1, max_length=32)]
ComparisonId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
BinaryHistoryId = Annotated[str, Field(strict=True, pattern=r"^binary:[0-9a-f]{32}$")]
HistoryMode = Literal["classification", "binary"]
HistoryDeletionKind = Literal["identification", "classification"]


class IdentificationDeletionPreview(BaseModel):
    result_ids: list[IdentificationId] = Field(min_length=1, max_length=100)


class ComparisonDeletionPreview(BaseModel):
    result_ids: list[ComparisonId | BinaryHistoryId] = Field(min_length=1, max_length=100)


class HistoryDeletionConfirmation(BaseModel):
    confirmation_token: str = Field(min_length=1, max_length=8192)
