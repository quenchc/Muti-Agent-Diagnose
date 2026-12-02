from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, StringConstraints, model_validator

from app.modules.assets.delivery_models import Code, InputModel
from app.modules.assets.quality_checks import Link, Required, Rule, State, Unique
from app.modules.assets.quality_rules import DICTIONARY_VERSION, RULES
from app.modules.assets.template_schema import SOURCE_STATE_EXTRAS, TEMPLATES, AssetCode
from app.modules.identity.security import normalize_slug

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
Revision = Annotated[int, Field(strict=True, ge=1)]
Expected = Literal["normal", "abnormal", "not_applicable"]


class RequiredConfig(InputModel):
    kind: Literal["required"]
    field: Code
    condition_field: Code | None = None
    condition_values: list[Text] = Field(default_factory=list, max_length=20)
    placeholders: list[Text] = Field(default_factory=list)


class UniqueConfig(InputModel):
    kind: Literal["unique"]
    keys: list[Code] = Field(min_length=1, max_length=4)
    scope: list[Code] = Field(default_factory=list, max_length=2)


class LinkConfig(InputModel):
    kind: Literal["link"]
    keys: list[Code] = Field(min_length=1, max_length=3)
    target_asset: AssetCode
    target_keys: list[Code] = Field(min_length=1, max_length=3)


class StateConfig(InputModel):
    kind: Literal["state"]
    field: Code
    dictionary_version: Literal["sim-source-status-v1"]


RuleConfig = Annotated[
    RequiredConfig | UniqueConfig | LinkConfig | StateConfig, Field(discriminator="kind")
]


def condition_states(asset: AssetCode) -> list[str]:
    states = dict.fromkeys(TEMPLATES[asset].states)
    for (kind, _), extra in SOURCE_STATE_EXTRAS.items():
        if kind == asset:
            states.update(dict.fromkeys(extra))
    return list(states)


def compile_rule(asset: AssetCode, config: RuleConfig) -> Rule:
    if isinstance(config, RequiredConfig):
        if config.condition_field and (
            config.condition_field != TEMPLATES[asset].state_field
            or set(config.condition_values).difference(condition_states(asset))
        ):
            raise ValueError("条件必填须使用资产的状态字段及有效状态")
        return Required(
            config.field,
            config.condition_field,
            tuple(config.condition_values),
            tuple(config.placeholders),
        )
    if isinstance(config, UniqueConfig):
        return Unique(tuple(config.keys), tuple(config.scope))
    if isinstance(config, LinkConfig):
        if config.target_asset not in TEMPLATES[asset].parents:
            raise ValueError("关联目标须来自资产已登记的配套类型")
        return Link(tuple(config.keys), config.target_asset, tuple(config.target_keys))
    state = RULES[asset].get("state")
    if (
        not isinstance(state, State)
        or config.field != state.field
        or config.dictionary_version != DICTIONARY_VERSION
    ):
        raise ValueError("状态规则须使用资产的状态字段和已发布的字典")
    return state


class Snapshot(InputModel):
    version: Code
    project_codes: list[Code] = Field(min_length=1)

    @model_validator(mode="after")
    def normalize_projects(self) -> Self:
        self.project_codes = sorted({normalize_slug(code) for code in self.project_codes})
        return self


class Sample(InputModel):
    version: Code
    row_ref: UUID
    expected: Expected


class DraftData(InputModel):
    config: RuleConfig
    description: Annotated[str, Field(max_length=1000)] = ""
    snapshots: list[Snapshot] = Field(min_length=1)
    samples: list[Sample] = Field(default_factory=list)

    @model_validator(mode="after")
    def distinct_inputs(self) -> Self:
        if len({item.version for item in self.snapshots}) != len(self.snapshots):
            raise ValueError("每个测试版本须使用一个明确的项目范围")
        if len({(item.version, item.row_ref) for item in self.samples}) != len(self.samples):
            raise ValueError("同一测试记录只能登记一个预期结果")
        if {item.version for item in self.samples} - {item.version for item in self.snapshots}:
            raise ValueError("测试记录须属于本次选择的版本")
        return self

    @property
    def projects(self) -> set[str]:
        return {code for snapshot in self.snapshots for code in snapshot.project_codes}


class ReviseDraft(InputModel):
    revision: Annotated[int, Field(strict=True, ge=0)]
    data: DraftData


class DraftAction(InputModel):
    revision: Revision


class CopyDraft(DraftAction):
    historical_version: Revision


class PublishDraft(DraftAction):
    trial_id: UUID


class ReplaceField(DraftAction):
    old: Code
    new: Code
    side: Literal["source", "target"] = "source"
    suggested: bool = False
    reason: Text | None = None
    document_version_id: UUID | None = None


class FieldMigration(InputModel):
    old: Code
    source_version: Code
    targets: list[Code] = Field(min_length=1)
    source_ref: Text


class FieldCatalog(InputModel):
    asset: AssetCode
    version: Code
    project_code: Code
    retired: list[Code]
    migrations: list[FieldMigration] = Field(default_factory=list)
    missing_values: dict[Code, list[Text]] = Field(default_factory=dict)
