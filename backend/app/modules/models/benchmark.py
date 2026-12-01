import argparse
import asyncio
import json
import math
import re
import socket
import subprocess
from contextlib import suppress
from importlib.metadata import version
from os import environ, getpid
from os import name as os_name
from pathlib import Path
from shutil import which
from time import perf_counter

import httpx2

from app.modules.models.benchmark_samples import render_native, render_report, render_scan
from app.modules.models.local_inference import BGE, RERANKER
from app.modules.models.review import review_regions

QUERY = "如何查看跨项目进度"
PASSAGES = ["Use the dashboard to monitor progress across multiple projects.", "厂房空调保养记录"]
BASE = "http://127.0.0.1:8001/v1"


def _snapshot():
    fields = {}
    for name in ("memory.current", "memory.peak", "memory.max"):
        with suppress(ValueError, OSError):
            fields[name] = int((Path("/sys/fs/cgroup") / name).read_text())
    with suppress(ValueError, OSError):
        stats = dict(
            line.split() for line in Path("/sys/fs/cgroup/memory.stat").read_text().splitlines()
        )
        fields["memory.anon"] = int(stats["anon"])
    if os_name == "nt":
        import psutil

        memory = psutil.virtual_memory()
        fields["host.used_bytes"] = memory.total - memory.available
        pid = environ.get("CXO_BENCH_MODEL_PID")
        if pid:
            with suppress(psutil.Error):
                process = psutil.Process(int(pid))
                fields["model.rss_bytes"] = sum(
                    child.memory_info().rss
                    for child in [process, *process.children(recursive=True)]
                )
    with suppress(ValueError, OSError, subprocess.SubprocessError):
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            text=True,
            timeout=3,
        )
        fields["gpu.used_mib"] = max(int(line) for line in out.splitlines())
    return fields


async def _sample(resources: list[dict], stop: asyncio.Event):
    while not stop.is_set():
        resources.append(await asyncio.to_thread(_snapshot))
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=0.2)


async def _measure(report, name, operation):
    print(f"Running {name}", flush=True)
    resources = [await asyncio.to_thread(_snapshot)]
    stop = asyncio.Event()
    monitor = asyncio.create_task(_sample(resources, stop))
    start = perf_counter()
    value = None
    measurement = {}
    try:
        value = await operation()
    except Exception as error:
        measurement["error"] = f"{type(error).__name__}: {error}"
        print(measurement["error"], flush=True)
    finally:
        measurement["elapsed_seconds"] = perf_counter() - start
        stop.set()
        await monitor
        resources.append(await asyncio.to_thread(_snapshot))
        keys = set().union(*resources)
        measurement["resource_start"] = resources[0]
        measurement["resource_end"] = resources[-1]
        measurement["resource_peaks"] = {
            key: max(point[key] for point in resources if key in point) for key in keys
        }
        measurement["samples"] = len(resources)
        report[name] = measurement
    return value


async def _post(client, endpoint, **kwargs):
    response = await client.post(endpoint, **kwargs)
    response.raise_for_status()
    return response.json()


def _timings(result):
    return {key: result[key] for key in ("load_seconds", "queue_seconds", "execution_seconds")}


def _pdf_content(path: Path) -> tuple[list[str], str]:
    if which("pdftotext") and which("pdffonts"):
        text = subprocess.check_output(
            ["pdftotext", "-layout", str(path), "-"], text=True, encoding="utf-8"
        )
        fonts = subprocess.check_output(["pdffonts", str(path)], text=True, encoding="utf-8")
        return [page for page in text.split("\f") if page.strip()], fonts

    from pypdf import PdfReader

    reader = PdfReader(path)
    fonts = set()
    for page in reader.pages:
        font_map = page["/Resources"].get("/Font")
        if font_map is None:
            continue
        for reference in font_map.get_object().values():
            font = reference.get_object()
            base = font.get("/DescendantFonts", [font])[0].get_object()
            desc = base.get("/FontDescriptor")
            embedded = desc is not None and any(
                key in desc.get_object() for key in ("/FontFile", "/FontFile2", "/FontFile3")
            )
            fonts.add(f"{font.get('/BaseFont', '')} {'yes' if embedded else 'no'}")
    return [page.extract_text(extraction_mode="layout") for page in reader.pages], "\n".join(
        sorted(fonts)
    )


def _inspect_pdf(path: Path):
    pages, fonts = _pdf_content(path)
    text = "\n".join(pages)
    row_ids = re.findall(r"\bE-\d{3}\b", text)
    compact = ["".join(page.split()) for page in pages]
    return {
        "pages": len(pages),
        "rows": len(row_ids),
        "ordered_rows": row_ids == [f"E-{i:03}" for i in range(1, 85)],
        "all_headers": all(
            "CXO企业AI诊断智能体" in page and "证据编号" in page for page in compact
        ),
        "all_footers": all(
            f"第{i}/{len(pages)}页" in page and "组件验证样张" in page
            for i, page in enumerate(compact, 1)
        ),
        "embedded_cjk": any(
            any(
                name in line.lower().replace("-", "")
                for name in ("notosanscjksc", "notosanssc", "microsoftyahei")
            )
            and "yes" in line
            for line in fonts.splitlines()
        ),
        "fonts": fonts,
    }


def _parse_checks(native: dict | None, scan: dict | None):
    checks = {}
    for name, result in (("native", native), ("scan", scan)):
        if result is None:
            continue
        parsed = result["value"]
        text = " ".join(item.get("text", "") for item in parsed["regions"])
        tables = [item["rows"] for item in parsed["regions"] if item["kind"] == "table"]
        checks[name] = {
            "timing": _timings(result),
            "pages": parsed["page_count"],
            "ocr_pages": parsed["ocr_pages"],
            "chinese": ("跨项目进度看板" if name == "native" else "项目进度审核记录") in text,
            "english": (
                "Project milestone status" if name == "native" else "Project progress review"
            )
            in text,
            "table_matches": any(
                row == ["A01", "已完成", "Chen"] for table in tables for row in table
            ),
            "recognized_tables": len(tables),
            "blocked_regions": parsed["review"]["blocked"],
        }
    return checks


def _write(path: Path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _validate(report):
    embedding, rerank, pdf = report.get("embedding", {}), report.get("rerank", {}), report["pdf"]
    native, scan = (report["parsing"].get(mode, {}) for mode in ("native", "scan"))
    scores = rerank.get("scores", [])
    return {
        "embedding": embedding.get("shape") == [3, 1024] and embedding.get("unit_norms") is True,
        "ranking": len(scores) == 2 and scores[0] > scores[1] and rerank.get("device") == "cuda:0",
        "native_parse": native.get("ocr_pages") == []
        and all(native.get(check) is True for check in ("chinese", "english", "table_matches")),
        "scanned_parse": scan.get("ocr_pages") == [1]
        and all(scan.get(check) is True for check in ("chinese", "english", "table_matches")),
        "singleton_and_concurrency": len(report.get("concurrent", [])) == 3
        and all(isinstance(job, dict) for job in report["concurrent"])
        and isinstance(report.get("concurrent_ocr"), dict)
        and report["queues"].keys() == {"embeddings", "rerank", "parse"}
        and all(queue["loads"] == queue["peak_active"] == 1 for queue in report["queues"].values()),
        "pdf": pdf["pages"] > 1
        and all(
            pdf[check] for check in ("ordered_rows", "all_headers", "all_footers", "embedded_cjk")
        ),
    }


async def benchmark(out: Path, base_url: str = BASE) -> int:
    out.mkdir(parents=True, exist_ok=True)
    render_report(out / "m01-b3-sample.pdf")
    render_native(out / "native.pdf")
    render_scan(out / "scan.pdf")
    report = {
        "packages": {
            name: version(name)
            for name in (
                "torch",
                "torchvision",
                "transformers",
                "docling-slim",
                "docling-ibm-models",
                "rapidocr",
                "onnxruntime",
                "weasyprint",
            )
        },
        "models": [BGE, RERANKER],
        "pdf": _inspect_pdf(out / "m01-b3-sample.pdf"),
        "measurements": {},
    }
    phases = report["measurements"]
    try:
        async with httpx2.AsyncClient(base_url=base_url, timeout=300, trust_env=False) as client:

            async def embed():
                return await _post(client, "embeddings", json={"texts": [QUERY, *PASSAGES]})

            async def rerank():
                return await _post(client, "rerank", json={"query": QUERY, "passages": PASSAGES})

            async def parse(name):
                return await _post(
                    client,
                    "parse",
                    content=(out / f"{name}.pdf").read_bytes(),
                    headers={"content-type": "application/pdf"},
                )

            embedding = await _measure(phases, "cold_embedding", embed)
            reranking = await _measure(phases, "cold_rerank", rerank)
            native = await _measure(phases, "native_parse", lambda: parse("native"))
            scan = await _measure(phases, "scan_parse", lambda: parse("scan"))
            if embedding:
                report["embedding"] = _timings(embedding) | {
                    "shape": [len(embedding["value"]), len(embedding["value"][0])],
                    "unit_norms": all(
                        math.isclose(math.hypot(*row), 1, abs_tol=1e-4)
                        for row in embedding["value"]
                    ),
                }
            if reranking:
                report["rerank"] = _timings(reranking) | reranking["value"]
            for name, parsed in (("native", native), ("scan", scan)):
                if parsed:
                    _write(out / f"{name}-parsed.json", parsed["value"])
            report["parsing"] = _parse_checks(native, scan)

            async def diagnosis():
                start = perf_counter()
                embedded = await embed()
                reordered = await rerank()
                return {
                    "embedding": _timings(embedded),
                    "rerank": _timings(reordered),
                    "end_to_end_seconds": perf_counter() - start,
                }

            if embedding and reranking and scan:

                async def coexist():
                    return await asyncio.gather(
                        diagnosis(), diagnosis(), diagnosis(), parse("scan"), return_exceptions=True
                    )

                concurrent = await _measure(phases, "three_diagnoses_with_ocr", coexist)
                report["concurrent"] = [
                    str(item) if isinstance(item, BaseException) else item
                    for item in concurrent[:3]
                ]
                last = concurrent[3]
                report["concurrent_ocr"] = (
                    str(last) if isinstance(last, BaseException) else _timings(last)
                )
            response = await client.get("queues")
            response.raise_for_status()
            report["queues"] = response.json()
            report["validation"] = _validate(report)
    finally:
        _write(out / "metrics.json", report)
    return int(not all(report["validation"].values()))


async def _local_benchmark(output: Path) -> int:
    import uvicorn

    environ["CXO_MODEL_RUNTIME"] = "1"
    environ["CXO_REQUIRE_GPU"] = "1"
    environ["CXO_BENCH_MODEL_PID"] = str(getpid())
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config("app.modules.models.api:app", log_level="warning"))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if serving.done():
                    await serving
                    raise RuntimeError("Local benchmark server failed to start")
                await asyncio.sleep(0.05)
            return await benchmark(output, f"http://127.0.0.1:{port}/v1")
        finally:
            server.should_exit = True
            await serving


def main() -> int:
    parser = argparse.ArgumentParser(description="Run M01-B3 benchmarks against model-svc")
    parser.add_argument("output", type=Path)
    parser.add_argument("--pdf-only", action="store_true")
    parser.add_argument("--review", type=Path, metavar="CORRECTIONS_JSON")
    parser.add_argument(
        "--local", action="store_true", help="launch a loopback-only benchmark server"
    )
    args = parser.parse_args()
    if args.pdf_only:
        args.output.mkdir(parents=True, exist_ok=True)
        path = args.output / "m01-b3-sample.pdf"
        render_report(path)
        _write(args.output / "pdf-checks.json", _inspect_pdf(path))
        return 0
    if args.review:
        source = json.loads((args.output / "scan-parsed.json").read_text(encoding="utf-8"))
        review_input = json.loads(args.review.read_text(encoding="utf-8"))
        decisions = review_regions(
            source["regions"],
            review_input["corrections"],
            source["dependencies"] | review_input.get("dependencies", {}),
        )
        _write(
            args.output / "scan-reviewed.json",
            {"source_sha256": source["source_sha256"], **decisions},
        )
        return 0
    return asyncio.run(_local_benchmark(args.output) if args.local else benchmark(args.output))


if __name__ == "__main__":
    raise SystemExit(main())
