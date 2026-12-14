import re
from contextlib import closing
from io import BytesIO
from pathlib import PurePosixPath

from pypdfium2 import PdfDocument
from sqlalchemy import Text, case, column, func, select, table

from app.modules.diagnosis.schemas import Audience, Item
from app.modules.identity.access import project_scope
from app.modules.identity.models import FieldGrant, Project, ProjectField
from app.modules.knowledge.formats import PDF_LOCK, inspect_file
from app.modules.qa.generation import read_preference

PROJECT_ASSET = table(
    "asset_project",
    column("project_id", Text),
    column("project_type", Text),
    column("region", Text),
    column("division_code", Text),
    column("customer_code", Text),
)
DATA = {
    "milestone": r"里程碑|交付|延期|到期",
    "research": r"研发任务|研发工单",
    "production": r"生产批次|批记录|批号",
    "quality": r"质量|\bQMS\b|批放行",
    "catalog": r"资产目录|字段目录",
}
OUTPUTS = {
    "reuse": r"复用|现成方案",
    "assets": r"数据资产|资产清单",
    "risks": r"风险|合规|审核",
    "preview": r"样例|样本|预览",
    "design": r"建设建议|架构方案|设计方案",
}
OPERATIONS = {
    "read_summary": r"只读摘要|读取摘要|只读[^，。；\n]{0,15}摘要|查看[^，。；\n]{0,10}摘要",
    "copy_detail": r"复制[^，。；\n]{0,14}(?:明细|质量记录)",
    "write_back": (
        r"(?:拟|需要|计划|要)?写回[^，。；\n]{0,14}(?:记录|QMS|质量系统)"
        r"|(?:拟|计划|需要)写回"
    ),
    "replace": r"替代[^，。；\n]{0,10}(?:记录|QMS|质量系统)|替换原记录",
}
ROLE = r"项目经理|事业部负责人|部门负责人|数据负责人|质量负责人|生产负责人|管理层|生产部门|研发部门"
NUMBERS = {
    "一": 1,
    "两": 2,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}


def recommend(text):
    preference, query = read_preference(text)
    if preference is not None and not query:
        return "qa"
    if re.search(
        r"诊断|评估|搭建|建设建议|设计方案|(?:申请|判断|是否|可否|能否|方案).{0,10}复用"
        r"|(?:做|建|新增|想要).{0,12}看板",
        query,
    ):
        return "diagnosis"
    if re.search(r"[？?]|谁|什么|哪[个些]|如何定义|怎么查|含义|查询", query):
        return "qa"
    return "clarify"


def available_projects(session, actor_id):
    allowed = project_scope(actor_id).subquery()
    granted = select(FieldGrant.field_id).where(
        FieldGrant.account_id == actor_id, FieldGrant.revoked_at.is_(None)
    )
    metadata = []
    for field in ("project_type", "region", "division_code", "customer_code"):
        denied = select(ProjectField.id).where(
            ProjectField.project_code == Project.code,
            ProjectField.code == field,
            ProjectField.sensitivity == "restricted",
            ProjectField.id.not_in(granted),
        )
        metadata.append(case((~denied.exists(), PROJECT_ASSET.c[field])).label(field))
    return [
        dict(row)
        for row in session.execute(
            select(
                Project.code,
                Project.name,
                *metadata,
            )
            .join(allowed, allowed.c.project_code == Project.code)
            .outerjoin(PROJECT_ASSET, func.lower(PROJECT_ASSET.c.project_id) == Project.code)
            .where(allowed.c.access == "contribute")
            .order_by(Project.code)
        ).mappings()
    ]


def _typed(project, kind):
    if project["project_type"]:
        return project["project_type"] == kind
    if kind == "research":
        return "研发" in project["name"] or re.match(r"^rd\d|^rd-", project["code"])
    return "生产" in project["name"] or re.match(r"^prod\d|^prod-", project["code"])


def project_matches(text, projects):
    lowered = text.lower()
    explicit = [
        project["code"]
        for project in projects
        if re.search(rf"(?<![\w.-]){re.escape(project['code'])}(?![a-z0-9_.-])", lowered, re.ASCII)
        or (len(project["name"]) >= 2 and project["name"] in text)
    ]
    if explicit:
        return explicit
    match = re.search(
        r"(?:(?P<count>\d{1,2}|[一两二三四五六七八九十])\s*个)?\s*(?P<kind>研发|生产)项目", text
    )
    if not match:
        return []
    kind = "research" if match["kind"] == "研发" else "production"
    regional = "CN" if "中国区" in text else "OVERSEAS" if "海外" in text else None
    candidates = [
        row["code"]
        for row in projects
        if _typed(row, kind)
        and (
            not regional
            or (
                (row["region"] or "").upper() in {"CN", "CHINA", "中国区"}
                if regional == "CN"
                else (row["region"] or "").upper() in {"OVERSEAS", "GLOBAL", "海外"}
            )
        )
    ]
    count = match["count"]
    if count:
        return (
            candidates
            if len(candidates) == (int(count) if count.isdigit() else NUMBERS[count])
            else []
        )
    return (
        candidates
        if re.search(r"全部|所有|仅|只看|纳入|包含", text) or len(candidates) == 1
        else []
    )


def production_projects(projects):
    return [row["code"] for row in projects if _typed(row, "production")]


def _matches(text, patterns):
    return [name for name, pattern in patterns.items() if re.search(pattern, text, re.I)]


def _quality_operations(text):
    negative = re.compile(r"(?:不|不做|不要|不允许|无需|禁止|不得|避免|不会)\s*$")
    return [
        name
        for name, pattern in OPERATIONS.items()
        if any(
            not negative.search(clause[: match.start()])
            for clause in re.split(r"[，,。；;！？\n]|但是|但", text)
            for match in re.finditer(pattern, clause, re.I)
        )
    ]


def _label(text, labels):
    found = re.search(rf"(?:^|[\n。；;])\s*(?:{labels})\s*[：:]\s*([^\n。；;]+)", text)
    return found[1].strip() if found else ""


def _grain(text):
    if re.search(r"里程碑明细|逐条|记录明细|逐笔", text):
        return "record_detail"
    if re.search(r"逐项目|项目明细", text):
        return "project_detail"
    if re.search(r"汇总|数量|总数|统计|合计", text):
        return "summary"
    return "project_detail" if "明细" in text else None


def _local_scope(proposal, projects, whole):
    mentioned = project_matches(proposal, projects)
    if mentioned:
        return mentioned
    if re.search(r"本部门|本事业部", proposal):
        anchors = [row for row in projects if row["code"] in project_matches(whole, projects)]
        divisions = {row["division_code"] for row in anchors if row["division_code"]}
        if len(divisions) == 1:
            return [row["code"] for row in projects if row["division_code"] in divisions]
    return []


def _audience_rows(text, projects):
    matches = list(re.finditer(ROLE, text))
    rows = []
    for index, match in enumerate(matches):
        content = text[
            match.end() : matches[index + 1].start() if index + 1 < len(matches) else len(text)
        ]
        for segment in re.split(
            r"并\s*额外|另(?:外|需)|其中(?=[^，。；\n]{0,10}还要)|[，,]\s*还要", content
        ):
            segment = segment.strip("，。；： \n")
            grain = _grain(segment)
            if not grain or not segment:
                continue
            row = Audience(
                audience=match[0],
                scope=segment[:160],
                project_codes=_local_scope(segment, projects, text),
                grain=grain,
                suggested_priority="required" if "必须" in segment else "negotiable",
            )
            rows.append(row.model_dump(mode="json"))
    return rows[:50]


def suggestions(text, projects, *, attachment=False):
    update = {}
    goal = _label(text, "问题与目标|需求目标|目标")
    if goal or (not attachment and recommend(text) == "diagnosis"):
        update["goal"] = (goal or text)[:2000]
    context = _label(text, "使用者与业务场景|使用场景|业务场景|使用者")
    if context:
        update["audience_context"] = context
    categories = _matches(_label(text, "数据类别|数据范围") or text, DATA)
    if categories:
        update["data_categories"] = categories
    outputs = _matches(_label(text, "预期输出|预期诊断输出") or text, OUTPUTS)
    if outputs:
        update["expected_outputs"] = outputs
    scope = _label(text, "项目范围|范围")
    codes = project_matches(scope or text, projects)
    if codes:
        update["project_codes"] = codes
        update["across_projects"] = len(codes) > 1
    if scope or re.search(r"中国区|海外|研发项目|生产项目|跨项目", text):
        update["scope_text"] = (scope or text)[:2000]
    rows = _audience_rows(text, projects)
    if rows:
        update["audiences"] = rows
        if not scope and (row_codes := {code for row in rows for code in row["project_codes"]}):
            update["project_codes"] = sorted(set(codes) | row_codes)
            update["across_projects"] = len(update["project_codes"]) > 1
    if item := _label(text, "需求项|必须满足|可协商"):
        update["items"] = [
            Item(
                text=item, suggested_priority="required" if "必须满足" in text else "negotiable"
            ).model_dump(mode="json")
        ]
    quality = {}
    operations = _quality_operations(text)
    if operations:
        quality["operations"] = operations
    if authority := _label(text, "权威记录系统|权威来源|权威系统"):
        quality["authoritative_system"] = authority[:160]
    if unknowns := _label(text, "未知事项|待核实事项"):
        quality["unknowns"] = unknowns
    if quality:
        update["quality"] = quality
    if re.search(r"多个客户|跨客户", text):
        update["multiple_customers"] = True
    customers = sorted(
        {
            project["customer_code"]
            for project in projects
            if project["customer_code"] and project["customer_code"].lower() in text.lower()
        }
    )
    if customers:
        update["customer_codes"] = customers
    if re.search(r"质量检查|质量核查", text):
        update["needs_quality_check"] = True
    if "准时交付率" in text:
        update["needs_delivery_rate"] = True
    return update


def attachment_text(filename, payload):
    suffix = PurePosixPath(filename).suffix.lower()
    if suffix == ".pdf":
        with PDF_LOCK, PdfDocument(payload) as pdf:
            parts = []
            for page in pdf:
                with closing(page), closing(page.get_textpage()) as text:
                    parts.append(text.get_text_range()[:2000])
                if sum(map(len, parts)) >= 4000:
                    break
            return "\n".join(parts)[:4000]
    parts = inspect_file(filename, BytesIO(payload), knowledge=False, extract=True)
    lines = (
        part.get("text") or "\n".join(" ".join(row) for row in part.get("rows", []))
        for part in parts
    )
    return "\n".join(lines)[:4000]
