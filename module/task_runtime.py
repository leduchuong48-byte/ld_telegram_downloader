"""Bound cancellation as well as the operation; retain unfinished work visibly."""

import asyncio


class OperationDeadlineExceeded(TimeoutError):
    """The local deadline expired and cancellation was acknowledged."""


class UnresponsiveOperation(TimeoutError):
    """An operation did not acknowledge cancellation and must not be retried."""


_unfinished = set()


def _retain(task, pending):
    target = pending if pending is not None else _unfinished
    target.add(task)

    def finished(result):
        target.discard(result)
        if not result.cancelled():
            result.exception()

    task.add_done_callback(finished)


async def cancel_and_wait(tasks, timeout=2.0):
    """Return unresponsive tasks without losing their references or exceptions."""
    tasks = set(tasks) - {asyncio.current_task()}
    if not tasks:
        return set()
    for task in tasks:
        if not task.done():
            task.cancel()
    done, pending = await asyncio.wait(tasks, timeout=max(0.0, timeout))
    for task in done:
        if not task.cancelled():
            task.exception()
    return pending


async def run_with_timeout(
    awaitable, timeout, *, pending=None, cleanup_timeout=1.0, deadline_error=TimeoutError
):
    """Raise at a finite deadline even if cancellation is suppressed downstream.

    Pending operations belong to the account's quarantine set: callers must
    suspend that account instead of retrying an operation with unknown outcome.
    """
    task = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait({task}, timeout=max(0.0, timeout))
        if done:
            return task.result()
    finally:
        if not task.done():
            try:
                await cancel_and_wait({task}, cleanup_timeout)
            finally:
                # A second cancellation may interrupt cleanup itself. Never
                # lose ownership of a send that may still reach the server.
                if not task.done():
                    _retain(task, pending)
        elif not task.cancelled():
            task.exception()
    if not task.done():
        raise UnresponsiveOperation("Operation did not stop after cancellation")
    raise deadline_error("Operation exceeded its deadline")
