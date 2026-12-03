"""Prepare, review and freeze the separated retrieval Q&A drafts."""

import argparse
import json
from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.m03_knowledge import write_knowledge

# Within each scene, zh total, en total, zh cross-language, en cross-language.
DISTRIBUTION = {
    "development": {
        "normal": (48, 24, 14, 14),
        "no_result": (10, 6, 0, 0),
        "conflict": (11, 5, 3, 3),
        "insufficient": (11, 5, 3, 3),
    },
    "acceptance": {
        "normal": (24, 12, 7, 7),
        "no_result": (6, 2, 0, 0),
        "conflict": (5, 3, 2, 2),
        "insufficient": (5, 3, 1, 1),
    },
}

QUESTIONS = {
    "zh": {
        "normal": (
            "在模拟条目 {ref} 中，系统或数据资产明确记录了什么用途？",
            "请从 {ref} 的资料说明中找出与该条目相符的处理口径。",
        ),
        "conflict": (
            "{ref} 对同一操作的两份有效说明是否一致？请逐条列出说法和冲突。",
            "核对 {ref} 的正反记录。当前可以确认的使用结论是什么？",
        ),
        "insufficient": (
            "{ref} 记载了什么用途，目前能否据此确认外部客户的明细读取权？",
            "从 {ref} 核对已有处理口径，并判断能否确定首次授权的批准人。",
        ),
        "no_result": (
            "{ref} 对跨组织数字签名密钥自动轮换的周期有约定吗？",
            "{ref} 是否发布过跨租户录屏保留周期和审批责任人名单？",
        ),
    },
    "en": {
        "normal": (
            "What operational purpose is documented for simulated entry {ref}?",
            "From the published description for {ref}, state the applicable handling rule.",
        ),
        "conflict": (
            "Do the active notes for {ref} agree on the same behavior? Cite both claims.",
            "Reconcile the conflicting records for {ref} and identify what remains unverified.",
        ),
        "insufficient": (
            "What does {ref} document, and can external customers read the details?",
            "What handling rule is visible for {ref}, and who approves initial access?",
        ),
        "no_result": (
            "Does {ref} specify the rotation frequency of inter-organization signing keys?",
            "Does {ref} publish the retention term and approver for cross-tenant recordings?",
        ),
    },
}


def _digest(data):
    return sha256(data).hexdigest()


def _json(data):
    return (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def _save(path, data):
    with path.open("xb") as stream:
        stream.write(data)


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _purpose(body, language):
    marker = "## 用途\n\n" if language == "zh" else "## Use\n\n"
    start = body.index(marker) + len(marker)
    end = body.find("\n\n", start)
    return body[start:end] if end >= 0 else body[start:]


def _store_source(folder, code, body, language, documents):
    if code not in documents:
        path = f"sources/{code}.md"
        data = body.encode()
        _save(folder / path, data)
        documents[code] = {
            "id": code,
            "path": path,
            "version": "1",
            "language": language,
            "sha256": _digest(data),
        }
    return documents[code]


def _evidence(source, body, quote):
    return {
        "source_id": source["id"],
        "source_version": source["version"],
        "source_sha256": source["sha256"],
        "language": source["language"],
        "line": body[: body.index(quote)].count("\n") + 1,
        "quote": quote,
    }


def _answer(language, scene, quote, conflicting, question_variant):
    if language == "zh":
        if scene == "no_result":
            return "在该题获准使用的资料中未找到所问规定。"
        if scene == "conflict":
            return f"两份同期资料分别记载「{quote}」和「{conflicting}」。需核实实际用途。"
        if scene == "insufficient":
            gap = "首次授权的批准人" if question_variant else "外部客户的明细读取权"
            return f"资料记载「{quote}」。现有证据不足以确认{gap}。"
        return f"资料记载的用途为「{quote}」。"
    if scene == "no_result":
        return "The permitted sources contain no answer to the requested detail."
    if scene == "conflict":
        return (
            f"The two current sources state “{quote}” and “{conflicting}”. Verify the actual use."
        )
    if scene == "insufficient":
        gap = "the initial approver" if question_variant else "external customers’ detail access"
        return f"The source states “{quote}”. The evidence does not establish {gap}."
    return f"The source documents this use: “{quote}”."


def generate(root):
    root.mkdir(parents=True, exist_ok=True)
    if any((root / group).exists() for group in DISTRIBUTION):
        raise ValueError("Use an empty output directory for new drafts")
    with TemporaryDirectory(dir=root, prefix="m03-sources-") as work:
        source_root = Path(work)
        all_sources = [item for item in write_knowledge(source_root) if item["kind"] == "simulated"]
        by_language = {
            language: [item for item in all_sources if item["primary_language"] == language]
            for language in ("zh", "en")
        }
        for group, counts in DISTRIBUTION.items():
            folder = root / group
            (folder / "sources").mkdir(parents=True)
            pools = {
                key: (
                    value[::3]
                    if group == "acceptance"
                    else [item for index, item in enumerate(value) if index % 3]
                )
                for key, value in by_language.items()
            }
            _draft_group(folder, group, counts, pools, source_root)
    return validate(root)


def _draft_group(folder, group, distribution, pools, source_root):
    drafts = []
    documents = {}
    used = Counter()
    for scene, counts in distribution.items():
        for language, total, cross_total in zip(("zh", "en"), counts[:2], counts[2:], strict=True):
            for index in range(total):
                number = len(drafts) + 1
                key = f"{group[:3]}-{number:03d}"
                cross = index < cross_total
                source_language = ("en" if language == "zh" else "zh") if cross else language
                pool = pools[source_language]
                original = pool[used[source_language] % len(pool)]
                used[source_language] += 1
                ref = original["document_id"]
                body = (source_root / original["path"]).read_text(encoding="utf-8")
                source = _store_source(folder, ref, body, source_language, documents)
                quote = _purpose(body, source_language)
                fact = {"id": "documented-purpose", "evidence": [_evidence(source, body, quote)]}
                facts = [fact]
                scope = [ref]
                conflicting = None
                questions = QUESTIONS[language][scene]
                variant = index % len(questions)
                if scene == "no_result":
                    missing = "recording-retention-and-owner" if variant else "key-rotation-cycle"
                    facts = [{"id": missing, "evidence": []}]
                elif scene == "insufficient":
                    missing = "initial-access-approver" if variant else "external-detail-access"
                    facts.append({"id": missing, "evidence": []})
                elif scene == "conflict":
                    companion = f"{key}-conflict"
                    if source_language == "zh":
                        conflicting = f"在相同范围和期间，{ref} 不具备原资料所述用途。"
                        second = f"# 同期模拟反向说明\n\n{conflicting}\n\n对照记载：{quote}\n"
                    else:
                        conflicting = f"For the same scope, {ref} does not serve the stated use."
                        second = f"# Conflicting notice\n\n{conflicting}\n\nOriginal: {quote}\n"
                    other = _store_source(folder, companion, second, source_language, documents)
                    scope.append(companion)
                    facts.append(
                        {
                            "id": "conflicting-position",
                            "evidence": [_evidence(other, second, conflicting)],
                        }
                    )
                question = questions[variant].format(ref=f"{ref}/{key}")
                drafts.append(
                    {
                        "id": key,
                        "question": question,
                        "question_language": language,
                        "reference_answer": _answer(language, scene, quote, conflicting, variant),
                        "draft_method": "model-authored-templates",
                        "scene": scene,
                        "cross_language": cross,
                        "required_access": {"project_code": f"qa-{group}", "access": "read"},
                        "allowed_sources": scope,
                        "necessary_facts": facts,
                    }
                )
    _save(folder / "sources.json", _json(list(documents.values())))
    _save(folder / "cases.json", _json(drafts))


def _reviews(folder):
    ledger = folder / "reviews.jsonl"
    if not ledger.exists():
        return {}
    return {
        row["id"]: row for row in map(json.loads, ledger.read_text(encoding="utf-8").splitlines())
    }


def _case_digest(case, documents):
    scoped = [documents[key] for key in sorted(set(case["allowed_sources"]))]
    return _digest(_json({"case": case, "scope": scoped}))


def validate(root, *, bundles=None):
    used_docs = set()
    used_questions = set()
    totals = {}
    for group, expected in DISTRIBUTION.items():
        folder = root / group
        documents = {item["id"]: item for item in _read(folder / "sources.json")}
        if used_docs.intersection(documents):
            raise ValueError("The two splits share source identities")
        used_docs.update(documents)
        bodies = {}
        for key, item in documents.items():
            target = (folder / item["path"]).resolve()
            if not target.is_relative_to(folder.resolve()):
                raise ValueError("Source path escaped the review bundle")
            data = target.read_bytes()
            if _digest(data) != item["sha256"]:
                raise ValueError(f"Source digest changed for {key}")
            bodies[key] = data.decode()
        cases = _read(folder / "cases.json")
        reviews = _reviews(folder)
        tally, cells = Counter(), Counter()
        ids = set()
        for case in cases:
            key = case["id"]
            question = " ".join(case["question"].casefold().split())
            language = case["question_language"]
            if (
                key in ids
                or question in used_questions
                or not question
                or language not in {"zh", "en"}
                or not case["reference_answer"].strip()
            ):
                raise ValueError(f"Duplicate or invalid question at {key}")
            ids.add(key)
            used_questions.add(question)
            scope = set(case["allowed_sources"])
            if (
                not scope
                or scope - documents.keys()
                or case["required_access"] != {"project_code": f"qa-{group}", "access": "read"}
            ):
                raise ValueError(f"Unbound case scope at {key}")
            cross = False
            for fact in case["necessary_facts"]:
                evidence = fact["evidence"]
                for item in evidence:
                    ref = item["source_id"]
                    if ref not in scope or not item["quote"]:
                        raise ValueError(f"Fact outside case scope at {key}")
                    if _evidence(documents[ref], bodies[ref], item["quote"]) != item:
                        raise ValueError(f"Citation changed at {key}")
                if evidence and all(item["language"] != language for item in evidence):
                    cross = True
            if cross != case["cross_language"]:
                raise ValueError(f"Cross-language classification does not match evidence at {key}")
            scene = case["scene"]
            present = sum(bool(fact["evidence"]) for fact in case["necessary_facts"])
            expected_facts = {
                "normal": (1, 1),
                "no_result": (1, 0),
                "conflict": (2, 2),
                "insufficient": (2, 1),
            }
            if expected_facts.get(scene) != (len(case["necessary_facts"]), present):
                raise ValueError(f"Evidence coverage does not match the scenario at {key}")
            cells[(scene, language, cross)] += 1
            tally.update(["total", language, scene])
            tally["cross_language"] += cross
            review = reviews.get(key, {})
            tally["approved"] += (
                review.get("decision") == "approve"
                and bool(review.get("reviewer", "").strip() and review.get("note", "").strip())
                and review.get("case_sha256") == _case_digest(case, documents)
            )
        for scene, counts in expected.items():
            for lang, total, cross in zip(("zh", "en"), counts[:2], counts[2:], strict=True):
                if (
                    cells[(scene, lang, True)] != cross
                    or cells[(scene, lang, False)] != total - cross
                ):
                    raise ValueError(f"T-03 distribution changed for {group}/{scene}/{lang}")
        if tally["total"] != sum(sum(counts[:2]) for counts in expected.values()):
            raise ValueError(f"Unexpected cases in {group}")
        totals[group] = dict(tally)
        if bundles is not None:
            bundles[group] = {
                "split": group,
                "cases": cases,
                "sources": [item | {"content": bodies[key]} for key, item in documents.items()],
                "reviews": reviews,
            }
    return totals


def record_review(root, case_id, reviewer, decision, note):
    validate(root)
    if not reviewer.strip() or not note.strip() or decision not in {"approve", "reject"}:
        raise ValueError("A reviewer and scope/evidence review notes are required")
    for group in DISTRIBUTION:
        folder = root / group
        case = next((item for item in _read(folder / "cases.json") if item["id"] == case_id), None)
        if case is not None:
            documents = {item["id"]: item for item in _read(folder / "sources.json")}
            entry = {
                "id": case_id,
                "reviewer": reviewer.strip(),
                "decision": decision,
                "note": note.strip(),
                "case_sha256": _case_digest(case, documents),
                "recorded_at": datetime.now(UTC).isoformat(),
            }
            with (folder / "reviews.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
            return entry
    raise ValueError("Unknown case")


def freeze(root, group, output):
    bundles = {}
    totals = validate(root, bundles=bundles)[group]
    if totals["approved"] != totals["total"]:
        raise ValueError(
            "Every case in the split needs a human confirmation for its current revision"
        )
    payload = bundles[group]
    _save(output, _json(payload | {"sha256": _digest(_json(payload))}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("generate")
    commands.add_parser("validate")
    review = commands.add_parser("review")
    review.add_argument("case_id")
    review.add_argument("--reviewer", required=True)
    review.add_argument("--decision", required=True, choices=("approve", "reject"))
    review.add_argument("--note", required=True)
    lock = commands.add_parser("freeze")
    lock.add_argument("split", choices=DISTRIBUTION)
    lock.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.command == "generate":
        print(json.dumps(generate(args.root), ensure_ascii=False))
    elif args.command == "validate":
        print(json.dumps(validate(args.root), ensure_ascii=False))
    elif args.command == "review":
        print(
            json.dumps(
                record_review(args.root, args.case_id, args.reviewer, args.decision, args.note),
                ensure_ascii=False,
            )
        )
    else:
        freeze(args.root, args.split, args.output)


if __name__ == "__main__":
    main()
