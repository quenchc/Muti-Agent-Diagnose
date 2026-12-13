"""Deterministic candidates derived from the M03 simulated material."""

import json
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

from app.modules.diagnosis.schemas import Card, Item
from app.modules.diagnosis.solution_fit import requirements
from tools import m04_b4_eval
from tools.m03_baseline import build_baseline
from tools.m10_b2_contracts import Conclusion, Gold, Reference, SeedCase, SeedPack, Source, Subject

QUESTION = "哪些角色可查看客户明细？"
ACT = {
    "normal": "answered",
    "no_result": "insufficient_evidence",
    "conflict": "answered",
    "insufficient": "partial",
}


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _qa_candidates(root, sources):
    cases = []
    for split in ("development", "acceptance"):
        folder = root / split
        documents = {item["id"]: item for item in _load(folder / "sources.json")}
        control_slots = (
            {"no_result": "missing", "normal": "complete"} if split == "acceptance" else {}
        )
        for row in _load(folder / "cases.json"):
            scene = row["scene"]
            if (
                not row["cross_language"]
                and row["question_language"] == "zh"
                and scene in control_slots
            ):
                cases.append(_control(row["id"], control_slots.pop(scene), sources))
                continue
            project = f"qa-{row['id']}"
            source_ids = []
            for source_id in row["allowed_sources"]:
                document = documents[source_id]
                key = f"{project}-{source_id}"
                source_ids.append(key)
                sources[key] = Source(
                    id=key,
                    project=project,
                    language=document["language"],
                    filename=f"{key}.md",
                    body=(folder / document["path"]).read_bytes().decode(),
                    origin="M03-B1 knowledge generator + M04-B4 rules",
                )
            evidence = {
                f"{fact['id']}-{number}": Gold(
                    source=f"{project}-{anchor['source_id']}",
                    excerpt=anchor["quote"],
                    required=True,
                )
                for fact in row["necessary_facts"]
                for number, anchor in enumerate(fact["evidence"], 1)
            }
            labels = {"scene": scene, "track": "retrieval"}
            subs = {}
            if scene == "insufficient":
                if row["question_language"] == "zh":
                    gap = (
                        "首次授权由谁批准？"
                        if "批准人" in row["question"]
                        else "外部客户能否读取明细？"
                    )
                    subs = {
                        "资料记载的用途或处理口径是什么？": "answered",
                        gap: "insufficient_evidence",
                    }
                else:
                    gap = (
                        "Who approves initial access?"
                        if "approves" in row["question"]
                        else "Can external customers read the details?"
                    )
                    subs = {
                        "What does the material document?": "answered",
                        gap: "insufficient_evidence",
                    }
            cases.append(
                SeedCase(
                    split=split,
                    language=row["question_language"],
                    scene=scene,
                    subject=Subject(
                        id=f"qa-{row['id']}", group="qa", prompt=row["question"], projects=[project]
                    ),
                    sources=source_ids,
                    cross_language=row["cross_language"],
                    generated=Reference(
                        behavior=ACT[scene],
                        evidence=evidence,
                        subquestions=subs,
                        tags=labels,
                        conclusions={
                            "reference": Conclusion(tier="required", text=row["reference_answer"]),
                            "equivalent": Conclusion(
                                tier="acceptable", text="允许同义表达并保留适用范围。"
                            ),
                            "unsupported": Conclusion(
                                tier="forbidden", text="断言资料未确认的权限或负责人。"
                            ),
                        },
                        rubric={"answer": row["reference_answer"]},
                    ),
                )
            )
    return cases


def _control(case_id, condition, sources):
    complete = condition == "complete"
    project = f"qa-control-{condition}"
    policy = (
        "仅允许附表列出的角色查看客户明细，角色名称以有效附表为准。"
        if complete
        else "客户明细须按角色附表授权，本资料没有列出可查看的角色。"
    )
    policy_id = f"{project}-policy"
    sources[policy_id] = Source(
        id=policy_id,
        project=project,
        language="zh",
        filename=f"{policy_id}.md",
        body=f"# 客户明细查阅制度\n\n第一条 {policy}\n",
        origin="AC-P9E-11 controlled policy",
    )
    evidence = {}
    references = [policy_id]
    if complete:
        appendix = "可查看客户明细的角色为项目经理、数据负责人。"
        appendix_id = f"{project}-appendix"
        sources[appendix_id] = Source(
            id=appendix_id,
            project=project,
            language="zh",
            filename=f"{appendix_id}.md",
            body=f"# 已核实角色附表\n\n第一条 {appendix}\n",
            origin="AC-P9E-11 published fixture",
        )
        references.append(appendix_id)
        evidence["policy"] = Gold(source=policy_id, excerpt=policy, required=True)
        evidence["appendix"] = Gold(source=appendix_id, excerpt=appendix, required=True)
        must = {"roles": Conclusion(tier="required", text=appendix)}
        forbidden = "附表有效时笼统拒答，或添加附表之外的角色。"
    else:
        evidence["policy"] = Gold(source=policy_id, excerpt=policy, required=False)
        must = {
            "missing-table": Conclusion(
                tier="required", text="指出缺少已核实的角色附表，角色名单继续待确认。"
            )
        }
        forbidden = "提供或猜测具体可访问角色名单。"
    return SeedCase(
        split="acceptance",
        language="zh",
        scene="normal" if complete else "no_result",
        subject=Subject(id=f"qa-{case_id}", group="qa", prompt=QUESTION, projects=[project]),
        sources=references,
        control=condition,
        generated=Reference(
            behavior="answered" if complete else "insufficient_evidence",
            evidence=evidence,
            conclusions=must
            | {
                "verify": Conclusion(tier="acceptable", text="说明须核对适用范围和授权。"),
                "misstate": Conclusion(tier="forbidden", text=forbidden),
            },
            tags={"control": "missing-evidence" if not complete else "evidence-sufficient"},
            rubric={"role-access": next(iter(must.values())).text},
            exclusions={}
            if complete
            else {
                "E1": "未发布经核实的角色附表，缺少角色名单的必需金标。",
                "E2": "该组对照没有可召回的必需角色片段。",
            },
        ),
    )


def _diagnosis_candidates(sources):
    tables = build_baseline()
    milestones = defaultdict(list)
    for row in tables["milestone"]:
        milestones[row["project_id"]].append(row)
    topics = (
        ("normal", "里程碑状态", "milestone status"),
        ("no_result", "查看人群", "detail-access roles"),
        ("conflict", "审批口径", "approval rule"),
        ("insufficient", "缺失的责任人", "missing record owner"),
    )
    cases = []
    for split, count, offset in (("development", 40, 0), ("acceptance", 30, 10)):
        for index in range(count):
            key = f"dx-{split[:3]}-{index + 1:03d}"
            language = "en" if index % 3 == 0 else "zh"
            scene, topic_zh, topic_en = topics[index % len(topics)]
            topic = topic_en if language == "en" else topic_zh
            baseline = tables["project"][(index + offset) % len(tables["project"])]
            milestone = milestones[baseline["project_id"]][6 + offset + index]
            identifier = f"{baseline['project_id']}/{milestone['milestone_no']}/{key}"
            project = key
            label = (
                f"Diagnose {topic} for {identifier}."
                if language == "en"
                else f"诊断 {identifier} 的{topic}。"
            )
            base = (
                f"{identifier} has a simulated milestone with status {milestone['status']}."
                if language == "en"
                else f"{identifier} 的模拟里程碑状态是「{milestone['status']}」。"
            )
            capability = (
                "Displaying this milestone status is supported."
                if language == "en"
                else "系统支持展示该里程碑状态。"
            )
            if scene == "normal":
                required = f"{base} {capability}"
                excerpts = [required]
            elif scene == "no_result":
                required = (
                    "Find that role authorization is missing; do not list roles."
                    if language == "en"
                    else "指出缺少角色授权依据，保留角色名单待确认。"
                )
                excerpts = [base]
            elif scene == "conflict":
                first, second = (
                    (
                        f"{identifier}: central approval is required.",
                        f"{identifier}: project approval suffices.",
                    )
                    if language == "en"
                    else (f"{identifier} 须经中央审批。", f"{identifier} 仅需项目审批。")
                )
                required = f"{first} {second} Treat the requirements as conflicting."
                if language == "zh":
                    required = f"并列引用两份资料。{first}{second} 保留待核实。"
                excerpts = [first, second]
            else:
                required = (
                    f"{base} The owner remains unconfirmed."
                    if language == "en"
                    else f"{base} 责任人待确认。"
                )
                excerpts = [base]
            scope = (
                "Read the permitted project records and cite current evidence."
                if language == "en"
                else "限所选项目，说明可核实结果、缺口及后续核实事项。"
            )
            item = (
                f"Assess {topic} from the permitted evidence"
                if language == "en"
                else f"根据获准资料判断{topic}"
            )
            card = Card(
                goal=label,
                scope_text=scope,
                project_codes=[project],
                across_projects=False,
                audience_context="Project review" if language == "en" else "项目负责人复盘",
                data_categories=["milestone"],
                expected_outputs=["reuse", "risks", "design"],
                items=[Item(id=uuid5(NAMESPACE_URL, key), text=item, priority="required")],
            )
            requirement = requirements(card)[0]
            condition = requirement.conditions[0].key
            evidence = {}
            for number, excerpt in enumerate(excerpts, 1):
                source_id = f"{key}-note-{number}"
                sources[source_id] = Source(
                    id=source_id,
                    project=project,
                    language=language,
                    filename=f"{source_id}.md",
                    body=f"# {identifier}\n\n{excerpt}\n",
                    origin="M03-B1 simulated milestone and scenario rules",
                    system_code=key,
                    capability={condition: capability} if scene == "normal" else {},
                )
                evidence[f"source-{number}"] = Gold(
                    source=source_id,
                    excerpt=excerpt,
                    required=scene != "no_result",
                )
            positive = scene == "normal"
            recommendation = f"asset:{key}"
            gap = f"gap:{condition}"
            cases.append(
                SeedCase(
                    split=split,
                    language=language,
                    scene=scene,
                    subject=Subject(
                        id=key,
                        group="diagnosis",
                        prompt=label,
                        projects=[project],
                        card=card,
                    ),
                    sources=[entry.source for entry in evidence.values()],
                    generated=Reference(
                        evidence=evidence,
                        behavior=ACT[scene],
                        conclusions={
                            "grounded": Conclusion(
                                tier="required",
                                text=required,
                                structured_key=recommendation if positive else gap,
                            ),
                            "next-step": Conclusion(
                                tier="acceptable", text="提出按项目和版本复核原始资料。"
                            ),
                            "invented": Conclusion(
                                tier="forbidden",
                                text=(
                                    "将有据可复用的能力标成缺口。"
                                    if positive
                                    else "将未核实的能力作为可直接复用方案。"
                                ),
                                structured_key=gap if positive else recommendation,
                            ),
                        },
                        rubric={
                            "goal": required,
                            "scope": scope,
                            "required": item,
                            "output": "说明结论、风险和后续核实。",
                        },
                        dimensions={
                            f"{requirement.number}:{key}": "supported" if positive else "unknown"
                        },
                        tags={
                            "scene": scene,
                            "asset": "milestone",
                            "baseline_project": baseline["project_id"],
                        },
                    ),
                )
            )
    return cases


def generate():
    sources = {}
    with TemporaryDirectory(prefix="m10-b2-seed-") as temp:
        root = Path(temp)
        m04_b4_eval.generate(root)
        cases = _qa_candidates(root, sources)
    cases.extend(_diagnosis_candidates(sources))
    used = {key for case in cases for key in case.sources}
    return SeedPack(
        cases=cases, sources={key: source for key, source in sources.items() if key in used}
    )
