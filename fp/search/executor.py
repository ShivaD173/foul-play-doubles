"""Keep native-search workers warm between decisions and games."""

import atexit
import faulthandler
import os
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from threading import Lock

_lock = Lock()
_executor = None
_neural_executor = None
_worker_count = None


def get_search_executor(workers: int) -> ProcessPoolExecutor:
    global _executor, _worker_count
    if workers < 1:
        raise ValueError("Search parallelism must be at least one")
    with _lock:
        if _executor is not None and _worker_count != workers:
            _executor.shutdown(wait=True, cancel_futures=True)
            _executor = None
        if _executor is None:
            # Search is dispatched from an asyncio executor thread. Spawn avoids
            # forking a multithreaded process and also matches macOS behavior.
            _executor = ProcessPoolExecutor(
                max_workers=workers, mp_context=get_context("spawn")
            )
            _worker_count = workers
        return _executor


def warmup_preview_workers(workers: int):
    """Start the preview share of the pool before a decision is timed."""
    pool = get_search_executor(workers)
    ready = [pool.submit(os.getpid) for _ in range(max(1, workers // 2))]
    for task in ready:
        task.result()


def get_neural_executor() -> ProcessPoolExecutor:
    # The same process main thread must own both warmup and every live search.
    # Keep it separate from preview workers, which can be resized or recycled.
    global _neural_executor
    with _lock:
        if _neural_executor is None:
            _neural_executor = ProcessPoolExecutor(
                max_workers=1,
                mp_context=get_context("spawn"),
                initializer=faulthandler.enable,
            )
        return _neural_executor


def shutdown_search_executor():
    global _executor, _worker_count, _neural_executor
    with _lock:
        if _neural_executor is not None:
            _neural_executor.shutdown(wait=True, cancel_futures=True)
            _neural_executor = None
        if _executor is not None:
            _executor.shutdown(wait=True, cancel_futures=True)
            _executor = None
            _worker_count = None


atexit.register(shutdown_search_executor)
