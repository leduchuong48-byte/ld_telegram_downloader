import asyncio
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from module.account_instance import AccountInstance
from module.account_manager import AccountConfig, AccountManager
from module.app import DownloadStatus, TaskNode
from module.task_runtime import cancel_and_wait


class AccountRuntime(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.manager = AccountManager(self.temp.name)
        self.instances = []

    def account(self, name="fixture"):
        instance = AccountInstance(AccountConfig(name, session_name=name), self.manager)
        instance.app.max_download_task = instance.app.max_upload_task = 1
        instance.app.rpc_timeout = 0.02
        instance.app.shutdown_timeout = 0.2
        instance.app.queue_put_timeout = 0.01
        instance.app.set_download_id = Mock()
        instance.app.update_config = Mock()
        instance.client = NS(
            name=name,
            is_connected=True,
            stop=AsyncMock(),
            get_messages=AsyncMock(),
            get_me=AsyncMock(),
        )
        instance.is_running = True
        instance._loop = asyncio.get_running_loop()
        instance._last_monitor_tick = time.monotonic()
        instance._rpc_succeeded()
        self.instances.append(instance)
        return instance

    async def asyncTearDown(self):
        for instance in self.instances:
            instance.is_running = False
            pending = await cancel_and_wait(instance.tasks, 0.2)
            self.assertFalse(pending)
            if instance._link_service:
                await instance._link_service.close()
        self.temp.cleanup()

    async def test_blocked_lookup_releases_worker_and_other_account_progresses(self):
        instance = self.account()
        other = self.account("second")

        async def lookup(**kwargs):
            if kwargs["message_ids"] == 11:
                await asyncio.Future()
            return NS(id=kwargs["message_ids"], chat=NS(id=1), media=None, text="")

        instance.client.get_messages.side_effect = lookup
        other.client.get_messages.side_effect = lookup
        instance._start_workers()
        other._start_workers()
        nodes = [TaskNode(1, task_id=i) for i in (1, 2, 3)]
        for node in nodes:
            node.is_running = True
        await instance._add_download_task(
            NS(id=11, empty=False, chat=NS(id=1)), nodes[0]
        )
        await instance._add_download_task(
            NS(id=12, empty=False, chat=NS(id=1)), nodes[1]
        )
        await other._add_download_task(NS(id=13, empty=False, chat=NS(id=1)), nodes[2])
        await asyncio.wait_for(
            asyncio.gather(instance.queue.join(), other.queue.join()), 0.5
        )
        self.assertEqual(nodes[0].download_status[11], DownloadStatus.FailedDownload)
        self.assertEqual(nodes[0].total_download_task, 1)
        self.assertEqual(nodes[1].download_status[12], DownloadStatus.SkipDownload)
        self.assertEqual(nodes[2].download_status[13], DownloadStatus.SkipDownload)

    async def test_connected_flag_does_not_mask_dead_workers_or_stale_rpc(self):
        instance = self.account()
        self.assertFalse(instance.web_get_runtime_health()["ready"])
        instance._start_workers()
        self.assertTrue(instance.web_get_runtime_health()["ready"])
        instance._last_rpc_success = time.monotonic() - 1000
        self.assertFalse(instance.web_get_runtime_health()["ready"])

    async def test_stop_cancels_inflight_before_closing_transport(self):
        instance = self.account()
        instance.app.rpc_timeout = 60
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def blocked(**kwargs):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        async def close():
            self.assertTrue(cancelled.is_set())

        instance.client.get_messages.side_effect = blocked
        instance.client.stop.side_effect = close
        instance._start_workers()
        node = TaskNode(1, task_id=1)
        await instance._add_download_task(NS(id=99, empty=False, chat=NS(id=1)), node)
        await started.wait()
        await instance.stop()
        instance.client.stop.assert_awaited_once()
        self.assertFalse(instance.tasks)
        self.assertFalse(instance.app.unresponsive_operations)

    async def test_queue_full_has_bounded_explicit_failure(self):
        instance = self.account()
        instance.queue = asyncio.Queue(maxsize=1)
        instance.queue.put_nowait("existing")
        node = TaskNode(1, task_id=1)
        with self.assertRaises(TimeoutError):
            await instance._add_download_task(NS(id=99, empty=False), node)
        self.assertEqual(node.download_status[99], DownloadStatus.FailedDownload)
        self.assertIn("queue", node.last_download_reason)

    async def test_startup_rejects_tasks_until_transport_is_initialized(self):
        instance = self.account()
        instance.app.start_timeout = 0.02
        instance.load_config = Mock(return_value=True)
        instance.app.pre_run = Mock()
        began = asyncio.Event()

        async def blocked(**kwargs):
            began.set()
            await asyncio.Future()

        transport = NS(is_connected=False, start=AsyncMock(side_effect=blocked))
        with patch("module.account_instance.HookClient", return_value=transport):
            starting = asyncio.create_task(instance.start(asyncio.get_running_loop()))
            await began.wait()
            result = await instance.web_link_task("https://t.me/fixture/11")
            self.assertFalse(result["ok"])
            self.assertFalse(await starting)

    async def test_recovery_stops_before_reconnecting_and_leaves_jobs_paused(self):
        instance = self.account()
        instance.app.start_timeout = 0.1
        source = instance.link_service()
        with source.store.db:
            source.store.db.execute(
                "INSERT INTO jobs(id,request,source,status) VALUES(1,'{}','{}','paused')"
            )

        async def stopped():
            instance.client.is_connected = False

        async def connected():
            self.assertFalse(instance.client.is_connected)
            instance.client.is_connected = True
            return True

        instance.client.stop.side_effect = stopped
        instance.client.connect = AsyncMock(side_effect=connected)
        instance.client.initialize = AsyncMock()
        with patch("module.account_instance.random.uniform", return_value=0), patch(
            "module.account_instance.asyncio.sleep", new=AsyncMock()
        ):
            self.assertTrue(await instance._recover_client())
        instance.client.stop.assert_awaited_once()
        instance.client.connect.assert_awaited_once()
        self.assertEqual(source.store.job(1)["status"], "paused")
        self.assertFalse(instance._recovering)

    async def test_authentication_loss_pauses_without_reconnect_or_interactive_login(
        self,
    ):
        from pyrogram.errors import Unauthorized

        instance = self.account()
        instance.app.health_probe_interval = 0.001
        instance.client.get_me.side_effect = Unauthorized()
        instance._start_workers()
        await asyncio.wait_for(instance._monitor_runtime(), 0.2)
        self.assertTrue(instance._auth_required)
        self.assertTrue(instance._recovering)
        instance.client.stop.assert_not_awaited()
        self.assertFalse(instance.web_get_runtime_health()["ready"])

    async def test_legacy_submission_cannot_launch_after_lifecycle_changes(self):
        instance = self.account()
        instance.app.rpc_timeout = 0.2
        for name, arguments in (
            ("web_download", ("source",)),
            ("web_forward", ("source", "destination")),
            ("web_listen_forward", ("source", "destination")),
            ("web_forward_to_comments", ("source", "destination")),
        ):
            began, release = asyncio.Event(), asyncio.Event()

            async def parse(*args):
                began.set()
                await release.wait()
                return 1, 2, 0

            instance.client.get_chat = AsyncMock(return_value=NS(id=1, title="fixture"))
            instance.client.get_discussion_message = AsyncMock(return_value=NS(id=2))
            with patch(
                "module.pyrogram_extension.parse_link", side_effect=parse
            ), patch.object(instance, "_spawn") as spawn:
                pending = asyncio.create_task(getattr(instance, name)(*arguments))
                await began.wait()
                instance._generation += 1
                release.set()
                result = await pending
            self.assertFalse(result["ok"], name)
            spawn.assert_not_called()
            self.assertFalse(instance._active_tasks)
            self.assertFalse(instance._listen_tasks)

    async def test_failed_handshake_closes_unpublished_session(self):
        instance = self.account()
        instance.load_config = Mock(return_value=True)
        instance.app.pre_run = Mock()
        transport = NS(
            is_connected=False,
            start=AsyncMock(side_effect=TimeoutError()),
            session=NS(stop=AsyncMock()),
            storage=NS(close=AsyncMock()),
        )
        with patch("module.account_instance.HookClient", return_value=transport):
            self.assertFalse(await instance.start(asyncio.get_running_loop()))
        transport.session.stop.assert_awaited_once()
        transport.storage.close.assert_awaited_once()
        self.assertFalse(instance.cleanup_required)
        self.assertFalse(instance.is_running)

    async def test_bot_cleanup_error_keeps_account_quarantined(self):
        instance = self.account()
        instance.account_cfg.bot_token = "offline-fixture"
        instance.load_config = Mock(return_value=True)
        instance.app.pre_run = Mock()
        instance.client.start = AsyncMock()
        bot = NS(
            start=AsyncMock(side_effect=RuntimeError()),
            is_running=True,
            stop_task=Mock(),
            reply_task=None,
            bot_media_client=None,
            poller=NS(stop=AsyncMock(side_effect=RuntimeError())),
        )
        with patch(
            "module.account_instance.HookClient", return_value=instance.client
        ), patch("module.account_instance.DownloadBot", return_value=bot):
            self.assertTrue(await instance.start(asyncio.get_running_loop()))
        self.assertFalse(instance.app.unresponsive_operations)
        self.assertTrue(instance._cleanup_failed)
        self.assertTrue(instance._recovering)
        self.assertFalse(
            (await instance.web_link_task("https://t.me/fixture/11"))["ok"]
        )

    async def recovery_fixture(self, instance, online):
        instance.app.health_probe_interval = 0.002

        async def stopped():
            instance.client.is_connected = False

        async def connected():
            self.assertFalse(instance.client.is_connected)
            if not online.is_set():
                raise TimeoutError("injected outage")
            instance.client.is_connected = True
            return True

        async def probe():
            if not online.is_set():
                raise TimeoutError("injected outage")
            return True

        instance.client.stop.side_effect = stopped
        instance.client.connect = AsyncMock(side_effect=connected)
        instance.client.initialize = AsyncMock()
        instance.client.get_me.side_effect = probe
        instance._start_workers()

        # Advance the long retry clock without delaying the test suite.
        async def fast_wait(_seconds):
            await asyncio.sleep(0.002)

        instance._wait_for_retry = fast_wait
        instance._start_monitor()

    async def eventually(self, condition, timeout=2):
        async with asyncio.timeout(timeout):
            while not condition():
                await asyncio.sleep(0.002)

    async def test_transport_returns_after_three_failed_reconnects(self):
        account = self.account()
        online = asyncio.Event()
        source = account.link_service()
        with source.store.db:
            source.store.db.execute(
                "INSERT INTO jobs(id,request,source,status) VALUES(1,'{}','{}','paused')"
            )
        await self.recovery_fixture(account, online)
        await self.eventually(lambda: account.client.connect.await_count >= 4)
        self.assertTrue(account._recovering)
        self.assertFalse(account._monitor_task.done())
        online.set()
        await self.eventually(lambda: account.web_get_runtime_health()["ready"])
        self.assertEqual(source.store.job(1)["status"], "paused")
        self.assertEqual(account.web_get_runtime_health()["download_workers_alive"], 1)
        self.assertEqual(account.web_get_runtime_health()["upload_workers_alive"], 1)
        self.assertTrue(account._configured_scans_paused)

    async def test_quarantine_drains_then_reconnects(self):
        account = self.account()
        online = asyncio.Event()
        online.set()
        pending = asyncio.get_running_loop().create_future()
        account.app.unresponsive_operations.add(pending)
        pending.add_done_callback(account.app.unresponsive_operations.discard)
        await self.recovery_fixture(account, online)
        await self.eventually(lambda: account._pause_started)
        await asyncio.sleep(0.015)
        self.assertEqual(account.client.connect.await_count, 0)
        self.assertFalse(account._monitor_task.done())
        pending.set_result(None)
        await self.eventually(lambda: account.web_get_runtime_health()["ready"])
        self.assertEqual(account.client.connect.await_count, 1)

    async def test_unproven_transport_cleanup_never_connects(self):
        account = self.account()
        online = asyncio.Event()
        await self.recovery_fixture(account, online)
        account.client.stop.side_effect = RuntimeError("injected cleanup failure")
        await self.eventually(lambda: account._cleanup_failed)
        self.assertFalse(account.web_get_runtime_health()["ready"])
        self.assertEqual(account.web_get_runtime_health()["status"], "manual_intervention")
        self.assertEqual(account.client.connect.await_count, 0)

    async def test_manual_stop_fences_retry_timer(self):
        account = self.account()
        online = asyncio.Event()
        await self.recovery_fixture(account, online)
        await self.eventually(lambda: account.client.connect.await_count >= 2)
        await account.stop()
        calls = account.client.connect.await_count
        online.set()
        await asyncio.sleep(0.03)
        self.assertEqual(account.client.connect.await_count, calls)
        self.assertFalse(account.is_running)

    async def test_unexpected_monitor_exit_is_supervised(self):
        account = self.account()
        online = asyncio.Event()
        online.set()
        await self.recovery_fixture(account, online)
        first = account._monitor_task
        first.cancel()
        await self.eventually(lambda: account._monitor_task is not first)
        await self.eventually(lambda: account.web_get_runtime_health()["ready"])
        self.assertEqual(len([t for t in account.tasks if t.get_name() == "runtime-monitor"]), 1)

    async def test_initial_transport_failure_retries_without_new_account(self):
        account = self.account()
        account.retry_startup = True
        account.app.health_probe_interval = .002
        account.app.start_timeout = .1
        account.load_config = Mock(return_value=True)
        account.app.pre_run = Mock()
        transport = NS(is_connected=False,
                       start=AsyncMock(side_effect=TimeoutError()),
                       session=NS(stop=AsyncMock()), storage=NS(close=AsyncMock()),
                       get_me=AsyncMock(), initialize=AsyncMock(),
                       stop=AsyncMock())
        async def connect():
            transport.is_connected = True
            return True
        transport.connect = AsyncMock(side_effect=connect)
        with patch("module.account_instance.HookClient", return_value=transport):
            self.assertTrue(await account.start(asyncio.get_running_loop()))
            await self.eventually(lambda: account.web_get_runtime_health()["ready"])
        self.assertEqual(transport.connect.await_count, 1)

    async def test_many_recoveries_keep_worker_count_constant(self):
        account = self.account()
        online = asyncio.Event()
        online.set()
        await self.recovery_fixture(account, online)
        for attempt in range(20):
            previous = account._attempt
            account._recovering = True
            await self.eventually(lambda: account._attempt > previous and
                                  account.web_get_runtime_health()["ready"])
            self.assertEqual(sum(not t.done() and t.get_name().startswith("download:")
                                 for t in account.tasks), 1)
            self.assertEqual(sum(not t.done() and t.get_name().startswith("upload:")
                                 for t in account.tasks), 1)

    async def test_flood_wait_does_not_trigger_transport_replacement(self):
        from pyrogram.errors import FloodWait

        account = self.account()
        account.app.health_probe_interval = .002
        account.client.get_me.side_effect = FloodWait(180)
        account.client.connect = AsyncMock()
        account._start_workers()
        account._start_monitor()
        await self.eventually(lambda: account._phase == "rate_limited")
        await asyncio.sleep(.025)
        self.assertGreater(account._next_attempt - time.monotonic(), 175)
        self.assertEqual(account.client.get_me.await_count, 1)
        account.client.connect.assert_not_awaited()
        self.assertTrue(account.web_get_runtime_health()["runtime_monitor_recent"])

    async def test_bot_handler_scope_and_recovery_gate(self):
        from module.bot import DownloadBot, _current_bot

        first, second = self.account(), self.account("second")
        bot_a, bot_b = DownloadBot(), DownloadBot()
        bot_a.runtime_owner, bot_b.runtime_owner = first, second
        received = []
        async def handler(client, message):
            await asyncio.sleep(0)
            received.append(_current_bot())
        await asyncio.gather(bot_a._bind_handler(handler)(None, NS()),
                             bot_b._bind_handler(handler)(None, NS()))
        first._recovering = True
        await bot_a._bind_handler(handler)(object(), NS())
        await bot_b._bind_handler(handler)(object(), NS())
        self.assertEqual(received, [bot_a, bot_b, bot_b])

    async def test_thirty_minute_outage_with_virtual_retry_time(self):
        account = self.account()
        online = asyncio.Event()
        elapsed = 0
        waits = []
        await self.recovery_fixture(account, online)
        async def virtual_wait(seconds):
            nonlocal elapsed
            waits.append(seconds)
            elapsed += seconds
            if elapsed >= 30 * 60:
                online.set()
            await asyncio.sleep(0)
        account._wait_for_retry = virtual_wait
        await self.eventually(lambda: online.is_set() and account.web_get_runtime_health()["ready"])
        self.assertGreaterEqual(elapsed, 1800)
        self.assertGreater(account.client.connect.await_count, 30)
        self.assertLessEqual(max(waits), 60)
        self.assertFalse(account._monitor_task.done())

    async def test_initialization_and_worker_start_failures_retry_safely(self):
        for stage in ("initialize", "workers"):
            account = self.account(stage)
            online = asyncio.Event()
            online.set()
            await self.recovery_fixture(account, online)
            if stage == "initialize":
                account.client.initialize.side_effect = [RuntimeError("once"), None]
            else:
                original = account._start_workers
                calls = 0
                def start_workers():
                    nonlocal calls
                    calls += 1
                    original()
                    if calls == 1:
                        raise RuntimeError("partial worker startup")
                account._start_workers = start_workers
            account._recovering = True
            await self.eventually(lambda: account._attempt >= 2 and
                                  account.web_get_runtime_health()["ready"])
            self.assertEqual(account.web_get_runtime_health()["download_workers_alive"], 1)
            self.assertEqual(account.web_get_runtime_health()["upload_workers_alive"], 1)
            self.assertFalse(account.app.unresponsive_operations)

    async def test_unauthorized_connect_does_not_retry(self):
        account = self.account()
        online = asyncio.Event()
        await self.recovery_fixture(account, online)
        account.client.connect.side_effect = None
        account.client.connect.return_value = False
        await self.eventually(lambda: account._auth_required)
        await self.eventually(lambda: account._monitor_task.done())
        self.assertEqual(account.client.connect.await_count, 1)
        self.assertEqual(account.web_get_runtime_health()["status"], "auth_required")
