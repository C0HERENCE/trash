"""Per-job bounded work queues. Results retain input order even when jobs finish out of order."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from threading import BoundedSemaphore

from ui_language import tr

# default, maximum, label
STAGES = {
    "battle": (2, 4, "营地战绩"),
    "probe": (4, 8, "片段检测"),
    "clock": (2, 4, "画面校时"),
    "repair": (2, 4, "切点修复"),
    "local": (2, 4, "本地裁剪"),
    "encode": (1, 4, "完整转码"),
    "merge": (1, 4, "多场合并"),
    "upload": (0, 8, "上传分块"),
}
DEFAULTS = {k + "_workers": str(v[0]) for k, v in STAGES.items()}
_active = ContextVar("processing_limits", default={})


def validate_limits(prefs):
    values = {}
    for stage, (default, maximum, label) in STAGES.items():
        raw = prefs.get(stage + "_workers", str(default))
        minimum = 0 if stage == "upload" else 1
        if raw not in [str(i) for i in range(minimum, maximum + 1)]:
            raise ValueError(tr(f"{stage}: choose {minimum}–{maximum} workers.",
                                f"{label}并发数须为 {minimum} 至 {maximum}。"))
        values[stage] = int(raw)
    return values


@contextmanager
def processing_limits(prefs):
    # Different folders share the same probe/repair limits within a desktop task.
    token = _active.set({k: (n, BoundedSemaphore(n)) for k, n in validate_limits(prefs).items()})
    try:
        yield
    finally:
        _active.reset(token)


def limit(stage):
    return _active.get().get(stage, (0 if stage == "upload" else 1, None))[0]


def run_stage(stage, function, items, *, progress=None, cancel=None, workers=None):
    items = list(items)
    count = len(items)
    slots = min(count, workers if workers is not None else limit(stage))
    gate = _active.get().get(stage, (None, None))[1]

    def check():
        if cancel is not None and cancel.is_set():
            raise InterruptedError()

    def execute(item):
        if gate is None:
            check()
            return function(item)
        with gate:
            check()
            return function(item)

    if slots <= 1:
        results = []
        for item in items:
            results.append(execute(item))
            if progress:
                progress(len(results), count)
        return results

    results = [None] * count
    pending = {}
    submitted = completed = 0
    with ThreadPoolExecutor(max_workers=slots, thread_name_prefix=stage) as pool:
        while completed < count:
            check()
            while submitted < count and len(pending) < slots:
                task = pool.submit(copy_context().run, execute, items[submitted])
                pending[task] = submitted
                submitted += 1
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for task in done:
                results[pending.pop(task)] = task.result()
                completed += 1
                if progress:
                    progress(completed, count)
    return results
