"""Requests run on threads that already exist; more start only when all are busy."""
from __future__ import annotations

import threading
import time

from game_input_mcp import ipc


def _workers():
    return {t.ident for t in threading.enumerate() if t.name == "pipe-worker"}


def test_sequential_requests_start_no_thread():
    before, seen, done = _workers(), set(), threading.Semaphore(0)

    def work(_):
        seen.add(threading.get_ident())
        done.release()

    pool = ipc.WorkerPool(work, size=2)
    pool.start()
    mine = _workers() - before
    for i in range(50):
        pool.submit(i)
        assert done.acquire(timeout=2)
        time.sleep(0.002)
    assert len(mine) == 2
    assert seen <= mine


def test_a_request_never_waits_for_a_busy_worker():
    release, started = threading.Event(), threading.Semaphore(0)

    def work(_):
        started.release()
        release.wait(5)

    pool = ipc.WorkerPool(work, size=2)
    pool.start()
    for i in range(6):
        pool.submit(i)
    try:
        assert all(started.acquire(timeout=2) for _ in range(6))
    finally:
        release.set()


def test_a_failing_request_does_not_cost_a_worker():
    before, done = _workers(), threading.Semaphore(0)

    def work(item):
        done.release()
        if item == 0:
            raise OSError("pipe")

    pool = ipc.WorkerPool(work, size=1)
    pool.start()
    mine = _workers() - before
    for i in range(3):
        pool.submit(i)
        assert done.acquire(timeout=2)
    assert mine <= _workers()
