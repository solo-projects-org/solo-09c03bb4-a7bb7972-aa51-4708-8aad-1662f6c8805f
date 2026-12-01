"""请求 / 响应模型。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .noise import DecimalFormatError, parse_decimal


class GridCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class GridOut(BaseModel):
    id: int
    name: str


class ExposuresCreate(BaseModel):
    labels: list[str] = Field(min_length=1)

    @field_validator("labels")
    @classmethod
    def _no_duplicates(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("labels 中存在重复项")
        return v


class ExposureOut(BaseModel):
    id: int
    label: str


class ExposuresOut(BaseModel):
    grid_id: int
    exposures: list[ExposureOut]


class ImageCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["original", "stack"]
    readable: bool = True
    weights: dict[str, int] = Field(default_factory=dict)

    @field_validator("weights")
    @classmethod
    def _nonzero_weights(cls, v: dict[str, int]) -> dict[str, int]:
        zeros = sorted(k for k, w in v.items() if w == 0)
        if zeros:
            raise ValueError(f"权重必须为非零整数,以下曝光权重为 0: {zeros}")
        return v


class ImageOut(BaseModel):
    id: int
    grid_id: int
    name: str
    kind: str
    readable: bool
    weights: dict[str, int]


class ImagesOut(BaseModel):
    grid_id: int
    images: list[ImageOut]


class ReadabilityUpdate(BaseModel):
    readable: bool


class ReconstructionRequest(BaseModel):
    old_image_id: int
    bad_exposures: list[str] = Field(default_factory=list)


class PlanTermOut(BaseModel):
    image_id: int
    image_name: str
    numerator: int
    denominator: int
    coefficient: str  # 形如 "3/2"、"-3"、"1"


class PlanOut(BaseModel):
    id: int
    grid_id: int
    old_image_id: int
    old_image_name: str
    status: str
    bad_exposures: list[str]
    target_weights: dict[str, int]
    terms: list[PlanTermOut]


# ----------------------------------------------------------- 噪声方差标定


class VarianceEntryIn(BaseModel):
    exposure: str = Field(min_length=1, max_length=200)
    variance: str = Field(strict=True)

    @field_validator("variance")
    @classmethod
    def _valid_decimal(cls, v: str) -> str:
        try:
            parse_decimal(v)
        except DecimalFormatError as exc:
            raise ValueError(str(exc)) from exc
        return v


class CalibrationCreate(BaseModel):
    entries: list[VarianceEntryIn] = Field(min_length=1)

    @field_validator("entries")
    @classmethod
    def _no_duplicates(cls, v: list[VarianceEntryIn]) -> list[VarianceEntryIn]:
        labels = [e.exposure for e in v]
        if len(set(labels)) != len(labels):
            raise ValueError("entries 中同一曝光重复出现")
        return v


class CalibrationEntryOut(BaseModel):
    exposure: str
    variance: str
    previous_variance: str | None  # 新增项为 null


class CalibrationOut(BaseModel):
    grid_id: int
    # 本次提交生效后的版本;无任何变化时沿用上版
    version: int
    previous_version: int
    # 本版实际新增 / 变化的项;无变化时为空,不新建版本
    entries: list[CalibrationEntryOut]


class CalibrationVersionOut(BaseModel):
    grid_id: int
    version: int
    created_at: str


class CalibrationVersionsOut(BaseModel):
    grid_id: int
    versions: list[CalibrationVersionOut]


class VarianceViewOut(BaseModel):
    exposure: str
    variance: str


class CalibrationViewOut(BaseModel):
    grid_id: int
    version: int
    # 该版本下完整的有效方差表,按曝光标签排序
    variances: list[VarianceViewOut]


class CovarianceItemOut(BaseModel):
    index: int
    first: DifferenceImageRefOut
    second: DifferenceImageRefOut
    # 两张差图(按曝光净权重)相同时为 "variance",否则为 "covariance"
    kind: Literal["variance", "covariance"]
    # 缺任一参与曝光的方差时为 null,并在 known=false 时进入 unknown_items
    value: str | None
    known: bool
    # 已知时参与计算的曝光(两差图净权重都非零);未知时为 null
    contributing_exposures: list[str] | None


class MissingVarianceOut(BaseModel):
    exposure: str
    needed_for: list[int]  # 受影响项的 index


class CovarianceOut(BaseModel):
    grid_id: int
    # 本次查询实际采用的标定版本(默认返回当前版本,便于按该版本续查)
    version: int
    items: list[CovarianceItemOut]
    unknown_items: list[int]
    missing_variances: list[MissingVarianceOut]


class DifferenceImageRef(BaseModel):
    """一张差图:取前图减后图(同一网格内的两个图号)。"""

    front_image_id: int
    back_image_id: int

    @property
    def key(self) -> tuple[int, int]:
        return (self.front_image_id, self.back_image_id)


class DifferenceImageRefOut(BaseModel):
    front_image_id: int
    back_image_id: int


class CovarianceItemIn(BaseModel):
    """一项协方差查询:两张差图;两张相同时即查该差图的方差。

    也接受扁平写法(直接给 front_image_id / back_image_id),等价于
    两张差图都取该差图,即查它的方差。
    """

    first: DifferenceImageRef | None = None
    second: DifferenceImageRef | None = None
    front_image_id: int | None = None
    back_image_id: int | None = None

    def resolved(self) -> tuple[DifferenceImageRef, DifferenceImageRef]:
        flat = self.front_image_id is not None or self.back_image_id is not None
        if flat:
            if self.first is not None or self.second is not None:
                raise ValueError("同一项不能同时使用 first/second 与扁平写法")
            if self.front_image_id is None or self.back_image_id is None:
                raise ValueError("扁平写法需同时提供 front_image_id 与 back_image_id")
            ref = DifferenceImageRef(
                front_image_id=self.front_image_id,
                back_image_id=self.back_image_id,
            )
            return ref, ref
        if self.first is None:
            raise ValueError("缺少 first(两张差图)或扁平的两个图号")
        return self.first, (self.second or self.first)

    @model_validator(mode="after")
    def _check_shape(self) -> "CovarianceItemIn":
        # 提前在请求解析阶段校验,确保形状错误返回 422 而非 500
        self.resolved()
        return self


class CovarianceRequest(BaseModel):
    items: list[CovarianceItemIn] = Field(min_length=1)
    # 可选:按历史版本续查;省略时用当前标定。0 表示"尚未标定"的基线
    version: int | None = Field(default=None, ge=0)
