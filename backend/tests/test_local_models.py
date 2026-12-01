import asyncio
from threading import Event

import pytest

from app.modules.models.local_queue import InferenceQueue, QueueFull
from app.modules.models.review import classify_table, needs_ocr, review_regions


def test_three_requests_reuse_one_loader_and_run_serially():
    loads = []

    def load():
        loads.append(1)
        return str.upper

    async def run():
        queue = InferenceQueue("test", load)
        try:
            results = await asyncio.gather(*(queue.submit(value) for value in ["a", "b", "c"]))
            assert [result.value for result in results] == ["A", "B", "C"]
            assert queue.stats()["loads"] == 1
            assert queue.stats()["peak_active"] == 1
            assert queue.stats()["completed"] == 3
        finally:
            queue.close()

    asyncio.run(run())
    assert loads == [1]


def test_queue_capacity_counts_the_running_job():
    started, release = Event(), Event()

    def infer(value):
        started.set()
        release.wait(2)
        return value

    async def run():
        queue = InferenceQueue("test", lambda: infer, capacity=1)
        try:
            job = asyncio.create_task(queue.submit("first"))
            assert await asyncio.to_thread(started.wait, 1)
            with pytest.raises(QueueFull):
                await queue.submit("second")
            release.set()
            assert (await job).value == "first"
        finally:
            release.set()
            queue.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("characters", "images", "expected"), [(19, True, True), (20, True, False), (0, False, False)]
)
def test_scan_rule_requires_both_few_characters_and_an_image(characters, images, expected):
    assert needs_ocr("文" * characters, images) is expected


def test_complex_table_checks_strict_merge_ratio_and_independent_rules():
    assert classify_table([1], 1, 5, False) == []
    assert classify_table([1], 2, 5, False) == ["merged_cells"]
    assert classify_table([1, 2], 0, 5, True) == ["cross_page", "nested_header"]


def test_correction_preserves_source_and_releases_transitive_dependencies():
    source = [
        {"id": "ocr", "text": "原件识别", "confidence": 0.79},
        {"id": "exact", "text": "边界", "confidence": 0.80},
        {"id": "clause", "text": "依赖识别行"},
        {"id": "summary", "text": "依赖条款"},
    ]
    dependencies = {"clause": ["ocr"], "summary": ["clause"]}
    assert review_regions(source, {}, dependencies)["publishable"] == ["exact"]

    reviewed = review_regions(source, {"ocr": "人工已核对"}, dependencies)
    assert reviewed["publishable"] == ["ocr", "exact", "clause", "summary"]
    assert reviewed["corrected_text"] == {"ocr": "人工已核对"}
    assert source[0]["text"] == "原件识别"
