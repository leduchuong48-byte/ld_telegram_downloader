import asyncio
import unittest

from module.task_runtime import UnresponsiveOperation, run_with_timeout


class Deadlines(unittest.IsolatedAsyncioTestCase):
    async def test_second_cancellation_during_cleanup_retains_operation(self):
        cancelled = asyncio.Event()
        release = asyncio.Event()
        pending = set()

        async def uncooperative():
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()

        wrapper = asyncio.create_task(
            run_with_timeout(uncooperative(), 0.01, pending=pending, cleanup_timeout=5)
        )
        await cancelled.wait()
        wrapper.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await wrapper
        self.assertEqual(len(pending), 1)
        tasks = list(pending)
        release.set()
        await asyncio.gather(*tasks)
        await asyncio.sleep(0)
        self.assertFalse(pending)

    async def test_timeout_cancels_and_drains_operation(self):
        stopped = asyncio.Event()

        async def blocked():
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        with self.assertRaises(TimeoutError):
            await run_with_timeout(blocked(), 0.01)
        self.assertTrue(stopped.is_set())

    async def test_uncooperative_operation_is_quarantined_without_hanging(self):
        release = asyncio.Event()
        retained = set()

        async def blocked():
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await release.wait()

        try:
            with self.assertRaises(UnresponsiveOperation):
                await run_with_timeout(
                    blocked(), 0.01, pending=retained, cleanup_timeout=0.01
                )
            self.assertEqual(len(retained), 1)
        finally:
            tasks = list(retained)
            release.set()
            await asyncio.gather(*tasks)
            await asyncio.sleep(0)
        self.assertFalse(retained)

    async def test_caller_cancellation_propagates_and_drains_child(self):
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def blocked():
            try:
                started.set()
                await asyncio.Future()
            finally:
                stopped.set()

        wrapper = asyncio.create_task(run_with_timeout(blocked(), 60))
        await started.wait()
        wrapper.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await wrapper
        self.assertTrue(stopped.is_set())
