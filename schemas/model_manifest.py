"""The v1 upload contract. Parsing this data never imports model code."""
import re
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from utils.classification_contract import CLASS_NAMES


Name = Annotated[str, StringConstraints(min_length=1, max_length=100)]


def package_path(value: str) -> str:
    path = PurePosixPath(value)
    if (not value or "\\" in value or ":" in value or path.is_absolute()
            or any(part in ("", ".", "..") for part in value.split("/"))
            or any(ord(character) < 32 for character in value)):
        raise ValueError("包内路径必须是安全的相对路径")
    return value


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class ClassDefinition(ContractModel):
    id: int = Field(ge=0, le=254)
    name: Name


class OutputContract(ContractModel):
    contract: Name
    dtype: Literal["uint8"]
    nodata: Literal[255]
    prediction: Literal["probabilities"]


class Normalization(ContractModel):
    scale: float = Field(gt=0)
    offset: float


class Framework(ContractModel):
    name: Name
    version: Name

    @model_validator(mode="after")
    def validate_display_length(self):
        if len(self.name) + len(self.version) + 1 > 100:
            raise ValueError("framework 名称与版本组合不能超过 100 字符")
        return self


class Resources(ContractModel):
    cpu_cores: float = Field(gt=0, le=256)
    memory_mb: int = Field(gt=0, le=1048576)
    gpu_count: int = Field(ge=0, le=16)


class ModelManifest(ContractModel):
    model_type: Literal["land-cover", "change-detection"]
    version: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,99}$")]
    entrypoint: str = Field(max_length=255)
    inputs: Literal[1, 2]
    alignment: Literal["first-grid-nearest/v1"] | None = None
    classes: list[ClassDefinition] = Field(min_length=2, max_length=255)
    # Source probability-channel index -> canonical output class id.
    class_mapping: list[int] = Field(min_length=2, max_length=255)
    threshold: float | None = Field(default=None, ge=0, le=1)
    output: OutputContract
    input_bands: list[Annotated[int, Field(ge=1, le=1024)]] = Field(min_length=1, max_length=64)
    input_dtype: Literal["float32", "float64", "uint8", "uint16", "int16"]
    normalization: Normalization
    tile_size: int = Field(gt=0, le=16384)
    overlap: int = Field(ge=0)
    size_divisor: int = Field(gt=0, le=16384)
    batch_size: int = Field(gt=0, le=1024)
    framework: Framework
    cuda: str | None = Field(max_length=100)
    resources: Resources
    weights: list[str] = Field(min_length=1, max_length=64)
    configs: list[str] = Field(max_length=100)

    @field_validator("inputs", mode="before")
    @classmethod
    def integer_inputs(cls, value):
        if type(value) is not int:
            raise ValueError("inputs 必须为整数 1 或 2")
        return value

    @model_validator(mode="after")
    def validate_contract(self):
        if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*", self.entrypoint, re.ASCII):
            raise ValueError("entrypoint 必须是 module:ClassName")
        if self.inputs != (1 if self.model_type == "land-cover" else 2):
            raise ValueError("模型类型与 inputs 不匹配")
        if self.overlap >= self.tile_size or self.tile_size % self.size_divisor:
            raise ValueError("overlap 必须小于 tile_size，tile_size 必须可被 size_divisor 整除")
        if len(set(self.input_bands)) != len(self.input_bands):
            raise ValueError("input_bands 不能重复")
        ids = [item.id for item in self.classes]
        if ids != list(range(len(ids))) or sorted(self.class_mapping) != ids:
            raise ValueError("classes 必须连续编号，class_mapping 必须是类别编号的双射")
        if self.model_type == "land-cover":
            if self.alignment is not None:
                raise ValueError("仅双时相变化检测可以声明 alignment")
            if self.output.contract != "land-cover-6/v1" or [item.name for item in self.classes] != list(CLASS_NAMES):
                raise ValueError("地物识别必须声明 land-cover-6/v1 的规范六类类别表")
            if self.threshold is not None:
                raise ValueError("地物识别使用融合后 argmax，不声明 threshold")
        elif (self.output.contract != "change-detection-2/v1"
              or [item.name for item in self.classes] != ["未变化", "变化"]
              or self.threshold is None):
            raise ValueError("变化检测必须声明 change-detection-2/v1 二类表及显式 threshold")
        if self.resources.gpu_count > 0 and (self.cuda is None or not self.cuda.strip()):
            raise ValueError("GPU 模型必须声明 CUDA 约束")
        paths = self.weights + self.configs
        for value in paths:
            package_path(value)
        if len(set(paths)) != len(paths):
            raise ValueError("weights/configs 文件不能重复")
        return self
