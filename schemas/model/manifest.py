"""The v1 upload contract. Parsing this data never imports model code."""
import re
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from pydantic_core import PydanticCustomError

from schemas.model.classification import CLASS_NAMES


Name = Annotated[str, StringConstraints(min_length=1, max_length=100)]


def package_path(value: str) -> str:
    path = PurePosixPath(value)
    if (not value or "\\" in value or ":" in value or path.is_absolute()
            or any(part in ("", ".", "..") for part in value.split("/"))
            or any(ord(character) < 32 for character in value)):
        raise PydanticCustomError(
            "manifest_contract",
            "manifest.yml 中请使用相对于 ZIP 根目录的路径，用 / 分隔。路径不能含盘符、反斜杠、冒号、控制字符、空路径段或 .、.. 目录。",
        )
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
            raise PydanticCustomError(
                "manifest_contract",
                "manifest.yml 中的 framework.name 和 framework.version 加上一个分隔空格，合计不能超过 100 个字符。",
            )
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
        if type(value) is not int or value not in (1, 2):
            raise PydanticCustomError("manifest_contract", "manifest.yml 中的 inputs 必须是整数 1 或 2，请勿加引号。")
        return value

    @model_validator(mode="after")
    def validate_contract(self):
        if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*", self.entrypoint, re.ASCII):
            raise PydanticCustomError(
                "manifest_contract",
                "manifest.yml 中的 entrypoint 须写成 module:ClassName，例如 adapter:ModelAdapter。模块名不要带 .py。",
            )
        if self.inputs != (1 if self.model_type == "land-cover" else 2):
            raise PydanticCustomError(
                "manifest_contract", "manifest.yml 中的 inputs 与 model_type 不符。land-cover 填 1，change-detection 填 2。",
            )
        if self.overlap >= self.tile_size or self.tile_size % self.size_divisor:
            raise PydanticCustomError(
                "manifest_contract", "manifest.yml 中的 overlap 必须小于 tile_size，且 tile_size 必须能被 size_divisor 整除。",
            )
        if len(set(self.input_bands)) != len(self.input_bands):
            raise PydanticCustomError(
                "manifest_contract", "manifest.yml 中的 input_bands 有重复的波段编号，请去掉重复项后重新打包上传。",
            )
        ids = [item.id for item in self.classes]
        if ids != list(range(len(ids))) or sorted(self.class_mapping) != ids:
            raise PydanticCustomError(
                "manifest_contract",
                "manifest.yml 中 classes 的 id 须从 0 起按顺序连续编号。class_mapping 按输出通道顺序填写，每个类别编号恰好出现一次。",
            )
        if self.model_type == "land-cover":
            if self.alignment is not None:
                raise PydanticCustomError(
                    "manifest_contract", "请删除 manifest.yml 中的 alignment，只有双时相变化检测模型可声明此字段。",
                )
            if self.output.contract != "land-cover-6/v1" or [item.name for item in self.classes] != list(CLASS_NAMES):
                raise PydanticCustomError(
                    "manifest_contract",
                    "地物识别模型的 output.contract 须为 land-cover-6/v1，classes 按编号 0～5 依次填写"
                    "“其他／背景”“水系”“林地”“道路”“种植土地”“房屋建筑”。",
                )
            if self.threshold is not None:
                raise PydanticCustomError(
                    "manifest_contract", "请删除 manifest.yml 中的 threshold。地物识别对融合后的概率取 argmax 确定类别。",
                )
        elif (self.output.contract != "change-detection-2/v1"
              or [item.name for item in self.classes] != ["未变化", "变化"]
              or self.threshold is None):
            raise PydanticCustomError(
                "manifest_contract",
                "二值检测的 output.contract 须为 change-detection-2/v1，classes 依次为 0“未变化”、1“变化”，"
                "并显式设置 threshold（范围为 0～1，含两端）。",
            )
        if self.resources.gpu_count > 0 and (self.cuda is None or not self.cuda.strip()):
            raise PydanticCustomError(
                "manifest_contract", "manifest.yml 中 resources.gpu_count 大于 0 时，必须在 cuda 中填写非空的 CUDA 版本要求。",
            )
        paths = self.weights + self.configs
        for value in paths:
            package_path(value)
        if len(set(paths)) != len(paths):
            raise PydanticCustomError(
                "manifest_contract", "manifest.yml 中的 weights 和 configs 存在重复路径。请去重，确保每个文件只列一次。",
            )
        return self
