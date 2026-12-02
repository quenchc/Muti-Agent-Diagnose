from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import islice, zip_longest
from time import monotonic

SAMPLE_LIMIT = 10


@dataclass(frozen=True)
class Required:
    field: str
    condition_field: str | None = None
    condition_values: tuple[str, ...] = ()
    placeholders: tuple[str, ...] = ()

    def __post_init__(self):
        if (
            bool(self.condition_field) != bool(self.condition_values)
            or len(self.condition_values) > 20
        ):
            raise ValueError("条件必填须指定状态字段及 1 至 20 个状态")


@dataclass(frozen=True)
class Unique:
    keys: tuple[str, ...]
    scope: tuple[str, ...] = ()

    def __post_init__(self):
        if (
            not 1 <= len(self.keys) <= 4
            or len(self.scope) > 2
            or len(set(self.keys + self.scope)) != len(self.keys + self.scope)
        ):
            raise ValueError("唯一键和范围字段须互异，上限分别为 4 和 2")


@dataclass(frozen=True)
class Link:
    keys: tuple[str, ...]
    asset: str
    target_keys: tuple[str, ...]

    def __post_init__(self):
        if (
            not 1 <= len(self.keys) == len(self.target_keys) <= 3
            or len(set(self.keys)) != len(self.keys)
            or len(set(self.target_keys)) != len(self.target_keys)
        ):
            raise ValueError("关联键须对应且互异，上限为 3 个字段")


@dataclass(frozen=True)
class State:
    field: str
    system_field: str | None
    dictionary_version: str
    dictionaries: Mapping[str, Mapping[str, str | None]]

    def __post_init__(self):
        if not self.dictionary_version.strip():
            raise ValueError("状态规则须绑定字典版本")


Rule = Required | Unique | Link | State


@dataclass(frozen=True)
class QualityRow:
    ref: str
    project: str
    order: int
    line: int
    values: Mapping[str, str | int | None]


@dataclass(frozen=True)
class Target:
    rows: list[QualityRow]
    complete_projects: set[str]


class CheckLimit(Exception):
    pass


def fields_for(rule: Rule) -> tuple[str, ...]:
    if isinstance(rule, Required):
        return (rule.field, rule.condition_field) if rule.condition_field else (rule.field,)
    if isinstance(rule, Unique):
        return rule.scope + rule.keys
    if isinstance(rule, Link):
        return rule.keys
    return (rule.field, rule.system_field) if rule.system_field else (rule.field,)


def check_time(deadline: float) -> None:
    if monotonic() >= deadline:
        raise CheckLimit("检查超过执行时间上限")


def _missing(value, placeholders=()) -> bool:
    return (
        value is None
        or isinstance(value, str)
        and (not value.strip() or value.strip() in placeholders)
    )


def _key(row: QualityRow, fields: tuple[str, ...], *, known_project: bool = False):
    values = tuple(
        row.project
        if field == "project_id" and (known_project or field in row.values)
        else row.values.get(field)
        for field in fields
    )
    return None if any(_missing(value) for value in values) else values


def _ordered(rows):
    return sorted(rows, key=lambda row: (row.order, row.project, row.ref))


def _rotate(rows):
    ordered = _ordered(rows)
    if not all("project_id" in row.values for row in ordered):
        return ordered[:SAMPLE_LIMIT]
    projects = defaultdict(list)
    for row in ordered:
        projects[row.project].append(row)
    turns = zip_longest(*(projects[code] for code in sorted(projects)))
    return list(islice((row for turn in turns for row in turn if row is not None), SAMPLE_LIMIT))


def _sample(row: QualityRow, fields: tuple[str, ...]) -> dict:
    project = {"project_code": row.project} if "project_id" in row.values else {}
    return {
        "row_ref": row.ref,
        "source_line": row.line,
        **project,
        "values": {field: row.values[field] for field in fields if field in row.values},
    }


def _duplicates(rule, rows, counts, reasons, deadline, outcomes):
    groups = defaultdict(list)
    incomplete = set()
    scope_unknown = False
    for row in rows:
        check_time(deadline)
        key = _key(row, fields_for(rule))
        if key is None:
            counts["unverifiable"] += 1
            if outcomes is not None:
                outcomes[row.ref] = "unverifiable"
            if any(field not in row.values for field in fields_for(rule)):
                reasons["field_denied"] += 1
                scope = _key(row, rule.scope, known_project=True)
                if scope is None:
                    scope_unknown = True
                else:
                    incomplete.add(scope)
            else:
                reasons["missing_key"] += 1
        else:
            groups[key].append(row)
    repeated = []
    for key, members in sorted(groups.items(), key=lambda item: tuple(map(str, item[0]))):
        check_time(deadline)
        if len(members) > 1:
            if outcomes is not None:
                outcomes.update((row.ref, "abnormal") for row in members)
            counts["abnormal"] += len(members)
            counts["duplicate_groups"] += 1
            counts["extra_occurrences"] += len(members) - 1
            if len(repeated) < SAMPLE_LIMIT // 2:
                repeated.append(_ordered(members))
        elif scope_unknown or key[: len(rule.scope)] in incomplete:
            counts["unverifiable"] += 1
            reasons["incomplete_unique_scope"] += 1
            if outcomes is not None:
                outcomes[members[0].ref] = "unverifiable"
        else:
            counts["normal"] += 1
            if outcomes is not None:
                outcomes[members[0].ref] = "normal"
    paired = [row for group in repeated for row in group[:2]]
    remainder = (row for group in repeated for row in group[2:])
    return paired + list(islice(remainder, SAMPLE_LIMIT - len(paired)))


def _classify(rule, row, targets, complete):
    if isinstance(rule, Required) and rule.condition_field:
        condition = row.values.get(rule.condition_field)
        if _missing(condition):
            reason = (
                "field_denied" if rule.condition_field not in row.values else "condition_unknown"
            )
            return "unknown_applicability", reason
        if condition not in rule.condition_values:
            return "not_applicable", None
    if any(field not in row.values for field in fields_for(rule)):
        return "unverifiable", "field_denied"
    if isinstance(rule, Required):
        return (
            "abnormal" if _missing(row.values[rule.field], rule.placeholders) else "normal"
        ), None
    if isinstance(rule, Link):
        key = _key(row, rule.keys)
        if key is None:
            return "unverifiable", "missing_key"
        if (row.project, key) in targets:
            return "normal", None
        if row.project not in complete:
            return "unverifiable", "reference_unavailable"
        return "abnormal", None
    system = row.values[rule.system_field] if rule.system_field else ""
    dictionary = rule.dictionaries.get(system)
    if dictionary is None:
        return "unverifiable", "dictionary_unavailable"
    state = row.values[rule.field]
    if state not in dictionary:
        return "abnormal", None
    return ("mapping_gap" if dictionary[state] is None else "normal"), None


def evaluate(
    rule: Rule,
    rows: list[QualityRow],
    *,
    target: Target | None = None,
    deadline: float = float("inf"),
    outcomes: dict[str, str] | None = None,
) -> dict:
    counts, reasons = Counter(), Counter()
    gaps = []
    if isinstance(rule, Unique):
        samples = _duplicates(rule, rows, counts, reasons, deadline, outcomes)
    else:
        targets = set()
        complete = set(target.complete_projects) if target else set()
        if isinstance(rule, Link) and target:
            for row in target.rows:
                check_time(deadline)
                key = _key(row, rule.target_keys)
                if key is None:
                    complete.discard(row.project)
                else:
                    targets.add((row.project, key))
        abnormal = []
        for row in rows:
            check_time(deadline)
            result, reason = _classify(rule, row, targets, complete)
            if outcomes is not None:
                outcomes[row.ref] = result
            counts[result] += 1
            if reason:
                reasons[reason] += 1
            if result == "abnormal":
                abnormal.append(row)
            elif result == "mapping_gap":
                gaps.append(row)
        samples = _rotate(abnormal)
    check_time(deadline)
    denominator = counts["normal"] + counts["abnormal"] + counts["mapping_gap"]
    applicable = denominator + counts["unverifiable"]
    checked = {
        "applicable": applicable,
        "verifiable": denominator,
        "unverifiable": counts["unverifiable"],
        "unknown_applicability": counts["unknown_applicability"],
        "abnormal": counts["abnormal"],
        "rate_percent": round(100 * counts["abnormal"] / denominator, 4) if denominator else None,
        "rate_status": "computed"
        if denominator
        else "no_verifiable"
        if applicable or counts["unknown_applicability"]
        else "no_applicable",
        "limitations": dict(reasons),
        "samples": [_sample(row, fields_for(rule)) for row in samples],
    }
    if isinstance(rule, Unique):
        checked.update(
            duplicate_groups=counts["duplicate_groups"],
            extra_occurrences=counts["extra_occurrences"],
        )
    if isinstance(rule, State):
        actions = {
            "source_invalid": (counts["abnormal"], "请对照来源字典核对源记录中的状态值。"),
            "mapping_gap": (counts["mapping_gap"], "请维护看板状态映射。"),
            "dictionary_unavailable": (
                reasons["dictionary_unavailable"],
                "请数据负责人确认适用的来源状态字典版本。",
            ),
        }
        checked.update(
            dictionary_version=rule.dictionary_version,
            mapping_gaps=counts["mapping_gap"],
            mapping_samples=[
                _sample(row, fields_for(rule))
                for row in _rotate(gaps)[: SAMPLE_LIMIT - len(samples)]
            ],
            guidance=[
                {"code": code, "message": message}
                for code, (count, message) in actions.items()
                if count
            ],
        )
    check_time(deadline)
    return checked
