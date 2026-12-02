from calendar import monthrange
from datetime import date
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Code = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
Reference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
GroupBy = Literal["project", "status"]


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BusinessPeriod(InputModel):
    start: date
    end: date

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.start > self.end:
            raise ValueError("起始日期不能晚于结束日期")
        return self


class Month(InputModel):
    kind: Literal["month"]
    year: Annotated[int, Field(strict=True, ge=1, le=9999)]
    month: Annotated[int, Field(strict=True, ge=1, le=12)]


class Quarter(InputModel):
    kind: Literal["quarter"]
    year: Annotated[int, Field(strict=True, ge=1, le=9999)]
    quarter: Annotated[int, Field(strict=True, ge=1, le=4)]


class CustomPeriod(InputModel):
    kind: Literal["custom"]
    start: date
    end: date


StatPeriod = Annotated[Month | Quarter | CustomPeriod, Field(discriminator="kind")]


class StatRequest(InputModel):
    batch_id: Code
    project_codes: Annotated[list[Code], Field(min_length=1)]
    period: StatPeriod
    group_by: GroupBy = "project"

    @property
    def business_period(self) -> BusinessPeriod:
        period = self.period
        if isinstance(period, CustomPeriod):
            return BusinessPeriod(start=period.start, end=period.end)
        first = period.month if isinstance(period, Month) else 3 * period.quarter - 2
        last = period.month if isinstance(period, Month) else first + 2
        return BusinessPeriod(
            start=date(period.year, first, 1),
            end=date(period.year, last, monthrange(period.year, last)[1]),
        )


class CoverageStatement(InputModel):
    period: BusinessPeriod
    source_as_of: date
    status: Literal["verified", "disputed"]
    source_ref: Reference
    verified_by: Reference

    @model_validator(mode="after")
    def check_cutoff(self) -> Self:
        if self.status == "verified" and self.source_as_of < self.period.end:
            raise ValueError("覆盖说明的截止日期早于完整覆盖期间末日")
        return self


class SourceMetric(InputModel):
    system: Reference
    source_ref: Reference
    period: BusinessPeriod
    as_of: date
    denominator_basis: Literal["due", "completed", "other"]
    due_date_basis: Literal["effective_commitment", "first_commitment", "other"]
    completion_date_basis: Literal["actual_completion_date", "other"]
    on_time: Annotated[int, Field(strict=True, ge=0)]
    denominator: Annotated[int, Field(strict=True, ge=0)]

    @model_validator(mode="after")
    def check_counts(self) -> Self:
        if self.on_time > self.denominator:
            raise ValueError("来源统计的分子不能超过分母")
        return self


class DeliveryEvent(InputModel):
    sequence_no: Annotated[int, Field(strict=True, gt=0)]
    event_type: Literal["reschedule", "cancel"]
    approved_on: date
    decision_ref: Reference
    previous_due_date: date | None = None
    new_due_date: date | None = None
    cancellation_effective_date: date | None = None

    @model_validator(mode="after")
    def check_event(self) -> Self:
        if self.event_type == "reschedule":
            if (
                not self.previous_due_date
                or not self.new_due_date
                or self.cancellation_effective_date
            ):
                raise ValueError("改期须保留批准依据和前后承诺日期")
            if self.new_due_date < self.approved_on:
                raise ValueError("新承诺日不能早于改期批准日")
        elif (
            not self.cancellation_effective_date
            or self.cancellation_effective_date < self.approved_on
            or self.previous_due_date
            or self.new_due_date
        ):
            raise ValueError("取消须保留批准依据及不早于批准日的生效日")
        return self


class DeliveryRecord(InputModel):
    milestone_no: Reference
    first_commitment_date: date | None
    actual_completion_date: date | None = None
    status: Literal["未开始", "进行中", "已完成", "已取消"]
    history: list[DeliveryEvent] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_history_order(self) -> Self:
        ordered = sorted(self.history, key=lambda event: event.sequence_no)
        for previous, current in zip(ordered, ordered[1:]):
            if (
                previous.sequence_no == current.sequence_no
                or previous.approved_on > current.approved_on
            ):
                raise ValueError("交付变更须有唯一顺序及一致的批准日期")
        self.history = ordered
        return self


class ProjectScope(InputModel):
    coverage: list[CoverageStatement] = Field(default_factory=list)
    source_metrics: list[SourceMetric] = Field(default_factory=list)


class ProjectDelivery(ProjectScope):
    records: list[DeliveryRecord]


class DeliveryPublication(InputModel):
    batch_id: Code
    asset_version: Code
    snapshot_date: date
    records_by_project: Annotated[dict[Code, list[DeliveryRecord]], Field(min_length=1)]
    scope: Annotated[dict[Code, ProjectScope], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_snapshot(self) -> Self:
        if self.scope.keys() - self.records_by_project.keys():
            raise ValueError("登记的项目必须包含在所引用的资产版本中")
        for records in self.records_by_project.values():
            if len({record.milestone_no for record in records}) != len(records):
                raise ValueError("同一资产版本的项目内存在重复交付项")
            for record in records:
                if (
                    record.actual_completion_date
                    and record.actual_completion_date > self.snapshot_date
                ):
                    raise ValueError("实际完成日不能晚于资产快照日期")
                if any(event.approved_on > self.snapshot_date for event in record.history):
                    raise ValueError("变更批准日不能晚于资产快照日期")
        for scope in self.scope.values():
            if any(statement.source_as_of > self.snapshot_date for statement in scope.coverage):
                raise ValueError("覆盖说明的截止日不能晚于资产快照日期")
            if any(metric.as_of > self.snapshot_date for metric in scope.source_metrics):
                raise ValueError("来源统计的截止日不能晚于资产快照日期")
        return self
