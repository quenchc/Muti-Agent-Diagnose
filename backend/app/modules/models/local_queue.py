import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Lock
from time import perf_counter


class QueueFull(RuntimeError):
    pass


@dataclass(frozen=True)
class JobResult:
    value: object
    queue_seconds: float
    load_seconds: float
    execution_seconds: float


class InferenceQueue:
    def __init__(self, name: str, loader: Callable[[], Callable], capacity: int = 8):
        self._loader = loader
        self._capacity = capacity
        self._model: Callable | None = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
        self._lock = Lock()
        self._pending = 0
        self._active = 0
        self._loads = 0
        self._peak_active = 0
        self._completed = 0

    async def submit(self, *args) -> JobResult:
        with self._lock:
            if self._pending >= self._capacity:
                raise QueueFull
            self._pending += 1
        try:
            job = self._executor.submit(self._execute, perf_counter(), args)
        except RuntimeError:
            self._release()
            raise
        job.add_done_callback(lambda _: self._release())
        return await asyncio.wrap_future(job)

    def _execute(self, queued: float, args: tuple) -> JobResult:
        started = perf_counter()
        with self._lock:
            self._active += 1
            self._peak_active = max(self._active, self._peak_active)
        try:
            load_seconds = 0.0
            if self._model is None:
                self._model = self._loader()
                load_seconds = perf_counter() - started
                with self._lock:
                    self._loads += 1
            inference_started = perf_counter()
            value = self._model(*args)
            with self._lock:
                self._completed += 1
            return JobResult(
                value, started - queued, load_seconds, perf_counter() - inference_started
            )
        finally:
            with self._lock:
                self._active -= 1

    def _release(self):
        with self._lock:
            self._pending -= 1

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "loads": self._loads,
                "active": self._active,
                "pending": self._pending,
                "peak_active": self._peak_active,
                "completed": self._completed,
            }

    def close(self):
        self._executor.shutdown(wait=True, cancel_futures=True)
