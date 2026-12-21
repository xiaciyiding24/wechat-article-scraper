"""Bounded, exception-safe concurrency helpers shared by the scrapers.

Design notes
------------
* ``ThreadPoolExecutor`` with at most ``max_workers`` threads.  ``max_workers``
  is clamped to the number of items and to a hard cap so a typo in the config
  cannot spawn hundreds of threads.
* Every item's exception is captured in a :class:`TaskResult`; one failing URL
  never cancels the batch, and results always come back in input order.
* A shared ``stop_event`` lets a circuit breaker (too many captcha pages) stop
  the remaining items and interrupt retry sleeps instead of hammering the site.
* If the pool cannot be created (thread limit, interpreter shutdown), the
  remaining items run inline instead of failing the whole batch.
"""

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Iterable, List, Optional

logger = logging.getLogger("wechat-scraper")

# Upper bound on worker threads regardless of configuration.
HARD_WORKER_CAP = 32


class AbortedError(RuntimeError):
    """Raised when a shared stop_event asks workers to stop early."""


@dataclass
class TaskResult:
    """Outcome of one concurrent task: a value or the exception it raised."""

    value: Any = None
    error: Optional[BaseException] = None

    @property
    def ok(self) -> bool:
        return self.error is None


def resolve_workers(configured: Any, item_count: int,
                    hard_cap: int = HARD_WORKER_CAP) -> int:
    """Clamp a configured worker count to something sensible for ``item_count``.

    ``None`` / ``0`` / garbage falls back to 1 (inline, no threads).
    """
    if item_count <= 1:
        return 1
    try:
        workers = int(configured)
    except (TypeError, ValueError):
        workers = 1
    return max(1, min(workers, int(item_count), int(hard_cap)))


def sleep_or_stop(seconds: float, stop_event: Optional[threading.Event] = None) -> bool:
    """Sleep for ``seconds`` unless ``stop_event`` fires first.

    Returns True when the sleep was interrupted by the event.
    """
    if seconds <= 0:
        return bool(stop_event is not None and stop_event.is_set())
    if stop_event is not None:
        return stop_event.wait(seconds)
    import time
    time.sleep(seconds)
    return False


def _run_one(func: Callable[[Any], Any], item: Any,
             stop_event: Optional[threading.Event]) -> Any:
    if stop_event is not None and stop_event.is_set():
        raise AbortedError("并发任务已中止")
    return func(item)


def _captured(func: Callable[[Any], Any], item: Any,
              stop_event: Optional[threading.Event]) -> TaskResult:
    try:
        return TaskResult(value=_run_one(func, item, stop_event))
    except Exception as exc:  # noqa: BLE001 - one bad item must not kill the batch
        return TaskResult(error=exc)


def _capture_future(future) -> TaskResult:
    try:
        return TaskResult(value=future.result())
    except Exception as exc:  # noqa: BLE001
        return TaskResult(error=exc)


def map_concurrent(
    func: Callable[[Any], Any],
    items: Iterable[Any],
    max_workers: int = 1,
    stop_event: Optional[threading.Event] = None,
) -> List[TaskResult]:
    """Apply ``func`` to every item, concurrently when ``max_workers > 1``.

    Returns one :class:`TaskResult` per input item, in input order.  A raised
    exception is stored on its own result; it never cancels sibling tasks.
    With ``max_workers <= 1`` the work runs inline in the calling thread.
    """
    work = list(items)
    if not work:
        return []

    workers = resolve_workers(max_workers, len(work))
    if workers <= 1:
        return [_captured(func, item, stop_event) for item in work]

    results: List[Optional[TaskResult]] = [None] * len(work)
    futures = []
    pool: Optional[ThreadPoolExecutor] = None
    try:
        pool = ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="wechat-scraper"
        )
        for item in work:
            futures.append(pool.submit(_run_one, func, item, stop_event))
    except Exception as exc:  # noqa: BLE001 - degrade to inline execution
        logger.warning(f"线程池不可用({exc})，剩余任务改为顺序执行")

    for index, future in enumerate(futures):
        results[index] = _capture_future(future)
    if pool is not None:
        pool.shutdown(wait=True)
    for index in range(len(futures), len(work)):
        results[index] = _captured(func, work[index], stop_event)
    return results  # type: ignore[return-value]
