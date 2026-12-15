"""Unittest module for media downloader."""
import asyncio
import os
import platform
import queue
import signal
import sys
import threading
import tempfile
from pathlib import Path
import unittest
from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from typing import List, Union
from unittest import mock
from unittest.mock import AsyncMock

import pyrogram
from pyrogram.file_id import FileType

from media_downloader import (
    DownloadStalled,
    _can_download,
    _check_config,
    _download_with_stall_guard,
    _get_media_meta,
    _is_exist,
    app,
    download_all_chat,
    download_media,
    download_task,
    main,
    save_msg_to_file,
    upload_task,
    worker,
)
from module.app import (
    Application,
    DownloadStatus,
    ForwardStatus,
    TaskNode,
    UploadStatus,
)
from module.cloud_drive import CloudDriveConfig
from module.download_stat import (
    DownloadState,
    set_download_state,
    update_download_status,
)
from module.pyrogram_extension import (
    HookClient,
    get_extension,
    record_download_status,
    reset_download_cache,
)
from module.task_runtime import UnresponsiveOperation

from .test_common import (
    Chat,
    Date,
    MockAudio,
    MockDocument,
    MockMessage,
    MockPhoto,
    MockVideo,
    MockVideoNote,
    MockVoice,
    get_extension,
    platform_generic_path,
)


class DownloadResilienceTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset_download_cache()
        self.application = SimpleNamespace(
            media_types=[],
            file_formats={},
            rpc_timeout=0.01,
            download_timeout=0.1,
            notification_timeout=0.01,
            enable_download_txt=False,
            cloud_drive_config=SimpleNamespace(enable_upload_file=False),
            set_download_id=mock.Mock(),
            hide_file_name=False,
            save_path="/unused",
            temp_save_path="/unused",
        )

    async def test_stall_timeout_starts_after_first_progress_callback(self):
        self.application.download_stall_timeout = 0.01
        self.application.download_timeout = 0.2

        async def waiting_for_slot():
            await asyncio.sleep(0.03)
            return "completed"

        result = await _download_with_stall_guard(
            waiting_for_slot(), TaskNode(chat_id=1), 1, self.application
        )
        self.assertEqual(result, "completed")

    async def test_started_transfer_stall_cancels_operation(self):
        self.application.download_stall_timeout = 0.01
        node = TaskNode(chat_id=1)
        cancelled = asyncio.Event()

        async def stalled():
            try:
                await update_download_status(1, 2, 1, "fixture", 0, node, mock.Mock())
                await asyncio.Future()
            finally:
                cancelled.set()

        with self.assertRaises(DownloadStalled):
            await asyncio.wait_for(
                _download_with_stall_guard(stalled(), node, 1, self.application),
                timeout=0.5,
            )
        self.assertTrue(cancelled.is_set())

    async def test_repeated_identical_byte_counts_do_not_reset_stall_clock(self):
        self.application.download_stall_timeout = 0.015
        node = TaskNode(chat_id=1)

        async def stagnant():
            while True:
                await update_download_status(1, 2, 1, "fixture", 0, node, mock.Mock())
                await asyncio.sleep(0.003)

        with self.assertRaises(DownloadStalled):
            await asyncio.wait_for(
                _download_with_stall_guard(stagnant(), node, 1, self.application),
                timeout=0.5,
            )

    async def test_manual_pause_does_not_count_as_transfer_stall(self):
        self.application.download_stall_timeout = 0.01
        self.application.download_timeout = 0.2
        node = TaskNode(chat_id=1)
        started = asyncio.Event()

        async def paused_transfer():
            await update_download_status(1, 2, 1, "fixture", 0, node, mock.Mock())
            started.set()
            set_download_state(DownloadState.StopDownload)
            await asyncio.sleep(0.03)
            set_download_state(DownloadState.Downloading)
            return "completed"

        try:
            result = await _download_with_stall_guard(
                paused_transfer(), node, 1, self.application
            )
            self.assertEqual(result, "completed")
        finally:
            set_download_state(DownloadState.Downloading)

    async def test_advancing_bytes_keep_transfer_alive_and_stall_guard_can_be_disabled(
        self,
    ):
        node = TaskNode(chat_id=1)
        self.application.download_stall_timeout = 0.015

        async def advancing():
            for current in range(1, 5):
                await update_download_status(
                    current, 4, 1, "fixture", 0, node, mock.Mock()
                )
                await asyncio.sleep(0.005)
            return "completed"

        self.assertEqual(
            await _download_with_stall_guard(advancing(), node, 1, self.application),
            "completed",
        )
        self.application.download_stall_timeout = 0

        async def no_new_bytes():
            await update_download_status(1, 4, 1, "fixture", 0, node, mock.Mock())
            await asyncio.sleep(0.03)
            return "completed"

        self.assertEqual(
            await _download_with_stall_guard(no_new_bytes(), node, 1, self.application),
            "completed",
        )

    async def test_explicit_flood_wait_propagates_without_becoming_a_stall(self):
        async def flooded():
            raise pyrogram.errors.FloodWait(10)

        with self.assertRaises(pyrogram.errors.FloodWait):
            await _download_with_stall_guard(
                flooded(), TaskNode(chat_id=1), 1, self.application
            )

    async def test_stalled_transfer_ignoring_cancellation_is_quarantined(self):
        release = asyncio.Event()
        node = TaskNode(chat_id=1)
        self.application.download_stall_timeout = 0.01
        self.application.unresponsive_operations = set()

        async def unresponsive():
            await update_download_status(1, 2, 1, "fixture", 0, node, mock.Mock())
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await release.wait()

        try:
            with self.assertRaises(UnresponsiveOperation):
                await asyncio.wait_for(
                    _download_with_stall_guard(
                        unresponsive(), node, 1, self.application
                    ),
                    timeout=2,
                )
            self.assertEqual(len(self.application.unresponsive_operations), 1)
        finally:
            release.set()
            await asyncio.gather(*self.application.unresponsive_operations)

    def message(self, message_id):
        return SimpleNamespace(
            id=message_id,
            chat=SimpleNamespace(id=1),
            empty=False,
            text="",
            media=None,
        )

    async def test_lookup_timeout_finishes_failed_item_and_allows_next_item(self):
        first, second = self.message(11), self.message(12)

        async def lookup(**kwargs):
            if kwargs["message_ids"] == 11:
                await asyncio.Future()
            return second

        client = SimpleNamespace(name="fixture", get_messages=lookup)
        nodes = [TaskNode(chat_id=1, task_id=i) for i in (1, 2)]
        for message, node in zip((first, second), nodes):
            await asyncio.wait_for(
                download_task(client, message, node, app_override=self.application),
                timeout=0.5,
            )
        self.assertEqual(nodes[0].download_status[11], DownloadStatus.FailedDownload)
        self.assertIn("lookup timeout", nodes[0].last_download_reason)
        self.assertEqual(nodes[0].total_download_task, 1)
        self.assertEqual(nodes[1].download_status[12], DownloadStatus.SkipDownload)

    async def test_download_deadline_and_rpc_timeout_are_distinct_and_release_slot(self):
        message = self.message(22)
        message.video = SimpleNamespace(file_size=1)
        app = self.application
        app.download_timeout = 0.02
        semaphore = asyncio.Semaphore(1)
        node = TaskNode(chat_id=1)
        node.application = app

        async def stall(*_args, **_kwargs):
            async with semaphore:
                await asyncio.Future()

        client = SimpleNamespace(
            name="fixture",
            get_messages=AsyncMock(return_value=message),
            download_media=AsyncMock(side_effect=stall),
            stop_transmission=mock.Mock(side_effect=pyrogram.StopTransmission),
        )
        with tempfile.TemporaryDirectory() as temp:
            staged = Path(temp) / "staged.mp4"
            target = Path(temp) / "done.mp4"
            with mock.patch(
                "media_downloader._get_media_meta",
                new=AsyncMock(return_value=(str(target), str(staged), "mp4")),
            ):
                async def attempt():
                    return await download_media(
                        client, message, ["video"], {"video": ["all"]}, node
                    )

                self.assertEqual(await attempt(), (DownloadStatus.FailedDownload, None))
                self.assertEqual(node.last_download_reason, "Media download timeout after 0.02s.")
                client.stop_transmission.assert_not_called()
                await asyncio.wait_for(semaphore.acquire(), 0.2)
                semaphore.release()

                real_client = HookClient("fixture", in_memory=True)
                file_id = SimpleNamespace(
                    file_type=FileType.DOCUMENT, media_id=1, access_hash=0,
                    file_reference=b"", thumbnail_size="", dc_id=1,
                )

                async def fetch_file(*_args, **kwargs):
                    return await real_client.handle_download(
                        (file_id, temp, staged.name, False, 1,
                         kwargs["progress"], kwargs["progress_args"])
                    )

                client.download_media.side_effect = fetch_file
                session = SimpleNamespace(
                    invoke=AsyncMock(side_effect=TimeoutError("Request timed out"))
                )
                with mock.patch("pyrogram.client.get_session", new=AsyncMock(return_value=session)):
                    self.assertEqual(await attempt(), (DownloadStatus.FailedDownload, None))
                self.assertIn("file RPC timed out: Request timed out", node.last_download_reason)
                self.assertFalse(staged.exists())
                self.assertEqual(client.get_messages.await_count, 2)

                session.invoke.side_effect = pyrogram.StopTransmission()
                with mock.patch("pyrogram.client.get_session", new=AsyncMock(return_value=session)):
                    self.assertEqual(await attempt(), (DownloadStatus.FailedDownload, None))
                self.assertIn("传输意外停止", node.last_download_reason)
                self.assertNotIn("账号权限", node.last_download_reason)
                self.assertFalse(staged.exists())
                self.assertEqual(client.get_messages.await_count, 3)

                async def short_file(*_args, **_kwargs):
                    staged.write_bytes(b"")
                    return str(staged)

                client.download_media.side_effect = short_file
                self.assertEqual(await attempt(), (DownloadStatus.FailedDownload, None))
                self.assertIn("Received 0 of 1 bytes", node.last_download_reason)
                self.assertFalse(staged.exists())
                self.assertEqual(client.get_messages.await_count, 4)

    async def test_expired_reference_refresh_is_bounded_and_returns_failure(self):
        message = self.message(21)
        message.video = SimpleNamespace(file_size=1)
        self.application.media_types = ["video"]
        self.application.file_formats = {"video": ["all"]}
        attempts = 0

        async def lookup(**_kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return message
            await asyncio.Future()

        client = SimpleNamespace(
            name="fixture",
            get_messages=lookup,
            download_media=AsyncMock(side_effect=pyrogram.errors.FileReferenceExpired()),
        )
        node = TaskNode(chat_id=1)
        node.application = self.application
        with mock.patch(
            "media_downloader._get_media_meta",
            new=AsyncMock(return_value=("/unused/file.mp4", "/unused/temp.mp4", "mp4")),
        ), mock.patch("media_downloader._is_exist", return_value=False), mock.patch(
            "media_downloader.RETRY_TIME_OUT", 0
        ):
            result = await asyncio.wait_for(
                download_media(client, message, ["video"], {"video": ["all"]}, node),
                timeout=0.5,
            )
        self.assertEqual(result, (DownloadStatus.FailedDownload, None))
        self.assertIn("reference refresh timeout", node.last_download_reason)
        self.assertEqual(attempts, 2)
        client.download_media.assert_awaited_once()

    async def test_account_upload_queue_receives_job_and_legacy_queue_stays_empty(self):
        import media_downloader

        account_queue, legacy_queue = asyncio.Queue(), asyncio.Queue()
        node = TaskNode(chat_id=1, upload_telegram_chat_id=2)
        with mock.patch(
            "media_downloader.download_media",
            new=AsyncMock(return_value=(DownloadStatus.SuccessDownload, None)),
        ), mock.patch.object(media_downloader, "upload_queue", legacy_queue):
            await download_task(
                mock.Mock(),
                self.message(31),
                node,
                app_override=self.application,
                upload_queue_override=account_queue,
            )
        self.assertEqual(account_queue.qsize(), 1)
        self.assertEqual(legacy_queue.qsize(), 0)
        self.assertIs(node.application, self.application)

    async def test_unresponsive_lookup_is_quarantined_without_retry_and_cache_releases(
        self,
    ):
        release = asyncio.Event()
        calls = 0

        async def lookup(**_kwargs):
            nonlocal calls
            calls += 1
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await release.wait()

        self.application.unresponsive_operations = set()
        client = SimpleNamespace(name="fixture", get_messages=lookup)
        message = self.message(32)
        node = TaskNode(chat_id=1)
        node.application = self.application
        try:
            with self.assertRaises(UnresponsiveOperation):
                await asyncio.wait_for(
                    download_media(client, message, [], {}, node), timeout=2
                )
            self.assertEqual(calls, 1)
            self.assertEqual(len(self.application.unresponsive_operations), 1)
        finally:
            release.set()
            await asyncio.gather(*self.application.unresponsive_operations)
        client.get_messages = AsyncMock(return_value=message)
        result = await download_media(client, message, [], {}, node)
        self.assertEqual(result, (DownloadStatus.SkipDownload, None))

    async def test_legacy_caller_still_uses_default_upload_queue(self):
        import media_downloader

        legacy_queue = asyncio.Queue()
        node = TaskNode(chat_id=1, upload_telegram_chat_id=2)
        with mock.patch(
            "media_downloader.download_media",
            new=AsyncMock(return_value=(DownloadStatus.SuccessDownload, None)),
        ), mock.patch.object(media_downloader, "upload_queue", legacy_queue):
            await download_task(
                mock.Mock(), self.message(33), node, app_override=self.application
            )
        self.assertEqual(legacy_queue.qsize(), 1)

    async def test_full_upload_queue_times_out_without_losing_download_success(self):
        self.application.queue_put_timeout = 0.01
        account_queue = asyncio.Queue(maxsize=1)
        account_queue.put_nowait("existing item")
        node = TaskNode(chat_id=1, upload_telegram_chat_id=2)
        with mock.patch(
            "media_downloader.download_media",
            new=AsyncMock(return_value=(DownloadStatus.SuccessDownload, None)),
        ):
            with self.assertRaises(TimeoutError):
                await download_task(
                    mock.Mock(),
                    self.message(34),
                    node,
                    app_override=self.application,
                    upload_queue_override=account_queue,
                )
        self.assertEqual(node.success_download_task, 1)
        self.assertEqual(node.upload_status[34], UploadStatus.FailedUpload)
        self.assertIn("TimeoutError", node.last_download_reason)
        self.assertEqual(account_queue.qsize(), 1)

    async def test_upload_uses_account_application_instead_of_global_configuration(
        self,
    ):
        node = TaskNode(chat_id=1, upload_telegram_chat_id=2)
        node.application = self.application
        client, message = mock.Mock(), self.message(41)
        with mock.patch(
            "media_downloader.upload_telegram_chat", new=AsyncMock()
        ) as upload:
            await upload_task(
                client, message, node, DownloadStatus.SuccessDownload, None
            )
        self.assertIs(upload.await_args.args[2], self.application)

    async def test_cloud_upload_uses_explicit_application_override(self):
        node = TaskNode(chat_id=1)
        node.application = SimpleNamespace(upload_file=AsyncMock())
        original_application = node.application
        self.application.upload_file = AsyncMock(return_value=True)
        with mock.patch("media_downloader.upload_telegram_chat", new=AsyncMock()):
            await upload_task(
                mock.Mock(),
                self.message(42),
                node,
                DownloadStatus.SuccessDownload,
                "fixture.bin",
                app_override=self.application,
            )
        self.application.upload_file.assert_awaited_once()
        original_application.upload_file.assert_not_awaited()
        self.assertEqual(node.upload_success_count, 1)

    async def test_whole_cloud_upload_times_out_and_reaches_terminal_failure(self):
        async def blocked(*_args, **_kwargs):
            await asyncio.Future()

        self.application.upload_timeout = 0.01
        self.application.upload_file = AsyncMock(side_effect=blocked)
        node = TaskNode(chat_id=1)
        with mock.patch(
            "media_downloader.upload_telegram_chat",
            new=AsyncMock(return_value=ForwardStatus.SkipForward),
        ):
            with self.assertRaises(TimeoutError):
                await upload_task(
                    mock.Mock(),
                    self.message(43),
                    node,
                    DownloadStatus.SuccessDownload,
                    "fixture.bin",
                    app_override=self.application,
                )
        self.assertEqual(node.upload_status[43], UploadStatus.FailedUpload)
        self.assertEqual(node.upload_success_count, 0)

    async def test_cached_album_result_is_terminal_for_upload_queue_item(self):
        node = TaskNode(chat_id=1, upload_telegram_chat_id=2)
        with mock.patch(
            "media_downloader.upload_telegram_chat",
            new=AsyncMock(return_value=ForwardStatus.CacheForward),
        ):
            await upload_task(
                mock.Mock(),
                self.message(44),
                node,
                DownloadStatus.SuccessDownload,
                None,
                app_override=self.application,
            )
        self.assertEqual(node.upload_status[44], UploadStatus.SuccessUpload)


class AccountEntryPointResilienceTestCase(unittest.IsolatedAsyncioTestCase):
    def callbacks(self, instance):
        import media_downloader
        from module.account_manager import AccountStatus

        manager = mock.Mock()
        manager.migrate_legacy_config.return_value = None
        manager.get_authenticated_accounts.return_value = []
        manager.get_account.return_value = SimpleNamespace(
            status=AccountStatus.Authenticated.value
        )
        original_loop = app.loop
        patches = ExitStack()
        patches.enter_context(
            mock.patch("media_downloader._load_global_config", return_value={})
        )
        patches.enter_context(mock.patch("media_downloader._load_config"))
        patches.enter_context(
            mock.patch("module.account_manager.AccountManager", return_value=manager)
        )
        factory = patches.enter_context(
            mock.patch("module.account_instance.AccountInstance", return_value=instance)
        )
        patches.enter_context(mock.patch("module.web_auth.WebAuthManager"))
        ready = threading.Event()
        captured = {}

        def initialize(**kwargs):
            captured.update(kwargs)
            ready.set()

        patches.enter_context(
            mock.patch("module.web.init_web_multi", side_effect=initialize)
        )
        thread = threading.Thread(target=media_downloader.main_multi, daemon=True)
        thread.start()

        def cleanup():
            captured["loop"].call_soon_threadsafe(captured["loop"].stop)
            thread.join(timeout=2)
            patches.close()
            app.loop = original_loop

        self.addCleanup(cleanup)
        self.assertTrue(ready.wait(timeout=1))
        return captured, factory

    async def test_failed_stop_retains_instance_and_prevents_replacement(self):
        instance = SimpleNamespace(is_running=True, start=AsyncMock(return_value=True))

        async def failed_stop():
            instance.is_running = False
            raise TimeoutError("cleanup incomplete")

        instance.stop = AsyncMock(side_effect=failed_stop)
        callbacks, factory = self.callbacks(instance)
        self.assertTrue(await callbacks["start_account_cb"]("fixture"))
        with self.assertRaises(TimeoutError):
            await callbacks["stop_account_cb"]("fixture")
        self.assertIs(callbacks["get_instance_cb"]("fixture"), instance)
        self.assertFalse(await callbacks["start_account_cb"]("fixture"))
        self.assertEqual(factory.call_count, 1)
        instance.stop.side_effect = None
        await callbacks["stop_account_cb"]("fixture")
        self.assertIsNone(callbacks["get_instance_cb"]("fixture"))

    async def test_concurrent_start_requests_create_only_one_account_instance(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def start(_loop):
            started.set()
            await release.wait()
            return True

        instance = SimpleNamespace(
            is_running=True, start=AsyncMock(side_effect=start), stop=AsyncMock()
        )
        callbacks, factory = self.callbacks(instance)
        first = asyncio.create_task(callbacks["start_account_cb"]("fixture"))
        await started.wait()
        second = asyncio.create_task(callbacks["start_account_cb"]("fixture"))
        await asyncio.sleep(0)
        release.set()
        self.assertEqual(await asyncio.gather(first, second), [True, True])
        self.assertEqual(factory.call_count, 1)
        instance.start.assert_awaited_once()

    async def test_failed_start_with_pending_cleanup_retains_instance(self):
        instance = SimpleNamespace(
            is_running=False,
            start=AsyncMock(return_value=False),
            stop=AsyncMock(),
            app=SimpleNamespace(unresponsive_operations={object()}),
            tasks=[],
            client=SimpleNamespace(is_connected=False),
        )
        callbacks, factory = self.callbacks(instance)
        self.assertFalse(await callbacks["start_account_cb"]("fixture"))
        self.assertIs(callbacks["get_instance_cb"]("fixture"), instance)
        self.assertFalse(await callbacks["start_account_cb"]("fixture"))
        self.assertEqual(factory.call_count, 1)


class MainLifecycleTests(unittest.TestCase):
    def test_failed_start_retains_instance_when_cleanup_is_still_required(self):
        instance = SimpleNamespace(
            is_running=False,
            cleanup_required=True,
            start=AsyncMock(return_value=False),
            stop=AsyncMock(),
            app=SimpleNamespace(unresponsive_operations=set()),
            tasks=[],
            client=SimpleNamespace(is_connected=False),
        )
        callbacks, factory = AccountEntryPointResilienceTestCase.callbacks(
            self, instance
        )

        async def verify():
            self.assertFalse(await callbacks["start_account_cb"]("fixture"))
            self.assertIs(callbacks["get_instance_cb"]("fixture"), instance)
            self.assertFalse(await callbacks["start_account_cb"]("fixture"))
            self.assertEqual(factory.call_count, 1)

        asyncio.run(verify())

    def run_signal_shutdown(self, during_startup=False, unsupported=False):
        import media_downloader
        from module.account_manager import AccountStatus

        loop = asyncio.new_event_loop()
        registered = {}
        finished = []
        stopping = []
        expected_stops = 1 if during_startup else 2
        all_stopping = asyncio.Event()
        accounts = [
            SimpleNamespace(
                account_id=str(index), status=AccountStatus.Authenticated.value
            )
            for index in (1, 2)
        ]
        manager = mock.Mock()
        manager.migrate_legacy_config.return_value = None
        manager.get_authenticated_accounts.return_value = accounts
        manager.get_account.side_effect = lambda account_id: next(
            account for account in accounts if account.account_id == account_id
        )
        manager.has_session_file.return_value = True

        def fire_term():
            if unsupported:
                registered[signal.SIGTERM](signal.SIGTERM, None)
            else:
                registered[signal.SIGTERM]()

        def factory(account, _manager):
            async def start(_loop):
                if during_startup:
                    loop.call_soon(fire_term)
                    await asyncio.Future()
                if account.account_id == "2":
                    loop.call_later(0.001, fire_term)
                return True

            async def stop():
                stopping.append(account.account_id)
                if len(stopping) == expected_stops:
                    all_stopping.set()
                await asyncio.wait_for(all_stopping.wait(), timeout=0.2)
                finished.append(account.account_id)

            return SimpleNamespace(
                is_running=True,
                start=AsyncMock(side_effect=start),
                stop=AsyncMock(side_effect=stop),
                client=SimpleNamespace(is_connected=True),
            )

        def install_signal(signum, callback):
            registered[signum] = callback

        original_loop = app.loop
        try:
            with mock.patch(
                "media_downloader._load_global_config", return_value={}
            ), mock.patch("media_downloader._load_config"), mock.patch(
                "media_downloader.asyncio.new_event_loop", return_value=loop
            ), mock.patch(
                "module.account_manager.AccountManager", return_value=manager
            ), mock.patch(
                "module.account_instance.AccountInstance", side_effect=factory
            ) as instances, mock.patch(
                "module.web_auth.WebAuthManager"
            ), mock.patch(
                "module.web.init_web_multi"
            ), mock.patch.object(
                loop,
                "add_signal_handler",
                side_effect=NotImplementedError() if unsupported else install_signal,
            ), mock.patch.object(
                loop, "remove_signal_handler"
            ), mock.patch(
                "media_downloader.signal.signal", side_effect=install_signal
            ):
                media_downloader.main_multi()
            self.assertEqual(sorted(finished), ["1"] if during_startup else ["1", "2"])
            self.assertEqual(instances.call_count, expected_stops)
            self.assertTrue(loop.is_closed())
        finally:
            app.loop = original_loop
            asyncio.set_event_loop(None)
            if not loop.is_closed():
                loop.close()

    def test_sigterm_stops_all_accounts_concurrently(self):
        self.run_signal_shutdown()

    def test_sigterm_during_startup_stops_partially_registered_account(self):
        self.run_signal_shutdown(during_startup=True)

    def test_unsupported_asyncio_signal_api_uses_synchronous_fallback(self):
        self.run_signal_shutdown(unsupported=True)


MOCK_DIR: str = "/app/project"
if platform.system() == "Windows":
    MOCK_DIR = "\\root\\project"
MOCK_CONF = {
    "api_id": 123,
    "api_hash": "hasw5Tgawsuj67",
    "chat": [{"chat_id": 8654123, "last_read_message_id": 0, "ids_to_retry": [1, 2]}],
    "media_types": ["audio", "voice", "document", "photo", "video", "video_note"],
    "file_formats": {"audio": ["all"], "voice": ["all"], "video": ["all"]},
    "save_path": MOCK_DIR,
    "file_name_prefix": ["message_id", "caption", "file_name"],
}

event_str = "asyncio.AbstractEventLoop.run_forever"
if sys.version_info > (3, 8):
    event_str = "asyncio.ProactorEventLoop.run_forever"


def os_remove(_: str):
    pass


def is_exist(file: str):
    if os.path.basename(file).find("313 - test_sucess_exist_down.mp4") != -1:
        return True
    elif os.path.basename(file).find("422 - test_exception.mov") != -1:
        raise Exception
    return False


def os_get_file_size(file: str) -> int:
    if os.path.basename(file).find("311 - test_failed_down.mp4") != -1:
        return 0
    elif os.path.basename(file).find("312 - test_sucess_down.mp4") != -1:
        return 1024
    elif os.path.basename(file).find("313 - test_sucess_exist_down.mp4") != -1:
        return 1024
    return 0


def rest_app(conf: dict):
    config_test = os.path.join(os.path.abspath("."), "config_test.yaml")
    data_test = os.path.join(os.path.abspath("."), "data_test.yaml")
    if os.path.exists(config_test):
        os.remove(config_test)
    if os.path.exists(data_test):
        os.remove(data_test)
    app.total_download_task = 0
    app.is_running = True
    app.chat_download_config: dict = {}
    # app.already_download_ids_set = set()
    app.save_path = os.path.abspath(".")
    app.api_id: str = ""
    app.api_hash: str = ""
    app.media_types: List[str] = []
    app.file_formats: dict = {}
    app.proxy: dict = {}
    app.restart_program = False
    app.config: dict = {}
    app.app_data: dict = {}
    app.file_path_prefix: List[str] = ["chat_title", "media_datetime"]
    app.file_name_prefix: List[str] = ["message_id", "file_name"]
    app.file_name_prefix_split: str = " - "
    app.log_file_path = os.path.join(os.path.abspath("."), "log")
    app.cloud_drive_config = CloudDriveConfig()
    app.hide_file_name = False
    app.caption_name_dict: dict = {}
    app.max_concurrent_transmissions: int = 1
    app.web_host: str = "localhost"
    app.web_port: int = 5000
    app.config_file = "config_test.yaml"
    app.app_data_file = "data_test.yaml"
    app.config = conf
    app.assign_config(conf)
    app.assign_app_data(conf)


def mock_manage_duplicate_file(file_path: str) -> str:
    return file_path


def raise_keyboard_interrupt():
    raise KeyboardInterrupt


async def new_upload_telegram_chat(
    client: pyrogram.Client,
    upload_user: pyrogram.Client,
    app: Application,
    node: TaskNode,
    message: pyrogram.types.Message,
    download_status: DownloadStatus,
    file_name: str = None,
):
    pass


def raise_exception():
    raise Exception


def load_config():
    raise ValueError("error load config")


class MyQueue:
    def __init__(self, queue_list_obj):
        self._queue = queue.Queue()
        for item in queue_list_obj:
            self._queue.put(item)

    async def get(self):
        if self._queue.empty():
            raise Exception
        return self._queue.get()


class MockEventLoop:
    def __init__(self):
        pass

    def run_until_complete(self, *args, **kwargs):
        return {"api_id": 1, "api_hash": "asdf", "ids_to_retry": [1, 2, 3]}


class MockAsync:
    def __init__(self):
        pass

    def get_event_loop(self):
        return MockEventLoop()


async def async_get_media_meta(chat_id, message, message_media, _type):
    result = await _get_media_meta(chat_id, message, message_media, _type)
    return result


async def async_download_media(
    client, message, media_types, file_formats, chat_id=-123
):
    node = TaskNode(chat_id=chat_id)
    return await download_media(client, message, media_types, file_formats, node)


def mock_move_to_download_path(temp_download_path: str, download_path: str):
    pass


def mock_check_download_finish(media_size: int, download_path: str, ui_file_name: str):
    pass


async def new_fetch_message(
    client: pyrogram.Client, message: pyrogram.types.Message, **_kwargs
):
    return message


async def get_chat_history(client, *args, **kwargs):
    items = [
        MockMessage(
            id=1213,
            media=True,
            voice=MockVoice(
                mime_type="audio/ogg",
                date=datetime(2019, 7, 25, 14, 53, 50),
            ),
        ),
        MockMessage(
            id=1214,
            media=False,
            text="test message 1",
        ),
        MockMessage(
            id=1215,
            media=False,
            text="test message 2",
        ),
        MockMessage(
            id=1216,
            media=False,
            text="test message 3",
        ),
    ]
    for item in items:
        yield item


class MockClient:
    def __init__(self, *args, **kwargs):
        pass

    def __aiter__(self):
        return self

    async def start(self):
        pass

    async def stop(self):
        pass

    async def get_messages(self, *args, **kwargs):
        if kwargs["message_ids"] == 7:
            return MockMessage(
                id=7,
                media=True,
                chat_id=123456,
                chat_title="123456",
                date=datetime.now(),
                video=MockVideo(
                    file_name="sample_video.mov",
                    mime_type="video/mov",
                ),
            )
        elif kwargs["message_ids"] == 8:
            return MockMessage(
                id=8,
                media=True,
                chat_id=234567,
                chat_title="234567",
                date=datetime.now(),
                video=MockVideo(
                    file_name="sample_video.mov",
                    mime_type="video/mov",
                ),
            )
        elif kwargs["message_ids"] == [1, 2]:
            return [
                MockMessage(
                    id=1,
                    media=True,
                    chat_id=234568,
                    chat_title="234568",
                    date=datetime.now(),
                    video=MockVideo(
                        file_name="sample_video.mov",
                        mime_type="video/mov",
                    ),
                ),
                MockMessage(
                    id=2,
                    media=True,
                    chat_id=234568,
                    chat_title="234568",
                    date=datetime.now(),
                    video=MockVideo(
                        file_name="sample_video2.mov",
                        mime_type="video/mov",
                    ),
                ),
            ]
        elif kwargs["message_ids"] == 313:
            return MockMessage(
                id=313,
                media=True,
                video=MockVideo(
                    file_name="test_sucess_exist_down.mp4",
                    mime_type="video/mp4",
                    file_size=1024,
                ),
            )
        elif kwargs["message_ids"] == 312:
            return MockMessage(
                id=312,
                media=True,
                video=MockVideo(
                    file_name="test_sucess_down.mp4",
                    mime_type="video/mp4",
                    file_size=1024,
                ),
            )
        elif kwargs["message_ids"] == 311:
            return MockMessage(
                id=311,
                media=True,
                video=MockVideo(
                    file_name="test_failed_down.mp4",
                    mime_type="video/mp4",
                    file_size=1024,
                ),
            )
        return []

    async def download_media(self, *args, **kwargs):
        mock_message = args[0]
        if mock_message.id in [7, 8]:
            raise pyrogram.errors.FileReferenceExpired
        elif mock_message.id == 9:
            raise pyrogram.errors.exceptions.unauthorized_401.Unauthorized
        elif mock_message.id == 11:
            raise TypeError
        elif mock_message.id == 420:
            raise pyrogram.errors.exceptions.flood_420.FloodWait(value=420)
        elif mock_message.id == 421:
            raise Exception
        return kwargs["file_name"]

    async def edit_message_text(self, *args, **kwargs):
        return True


def check_for_updates(_: dict = None):
    pass


@mock.patch("media_downloader.get_extension", new=get_extension)
@mock.patch("module.pyrogram_extension.get_extension", new=get_extension)
@mock.patch("media_downloader.fetch_message", new=new_fetch_message)
@mock.patch("media_downloader.get_chat_history_v2", new=get_chat_history)
@mock.patch("media_downloader.RETRY_TIME_OUT", new=0)
@mock.patch("media_downloader.check_for_updates", new=check_for_updates)
class MediaDownloaderTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(cls.loop)
        rest_app(MOCK_CONF)

    @classmethod
    def tearDownClass(cls):
        cls.loop.close()
        asyncio.set_event_loop(None)

    # @mock.patch("media_downloader.app.save_path", new=MOCK_DIR)
    def test_get_media_meta(self):
        rest_app(MOCK_CONF)
        app.save_path = MOCK_DIR
        # Test Voice notes
        message = MockMessage(
            id=1,
            media=True,
            chat_title="test1",
            date=datetime(2019, 7, 25, 14, 53, 50),
            voice=MockVoice(
                mime_type="audio/ogg",
                date=datetime(2019, 7, 25, 14, 53, 50),
            ),
        )
        result = self.loop.run_until_complete(
            async_get_media_meta(-123, message, message.voice, "voice")
        )

        self.assertEqual(
            (
                platform_generic_path(
                    "/app/project/test1/2019_07/1 - voice_2019-07-25T14_53_50.ogg"
                ),
                platform_generic_path(
                    os.path.join(
                        app.temp_save_path, "test1/1 - voice_2019-07-25T14_53_50.ogg"
                    )
                ),
                "ogg",
            ),
            result,
        )

        # Test photos
        message = MockMessage(
            id=2,
            media=True,
            date=datetime(2019, 8, 5, 14, 35, 12),
            chat_title="test2",
            photo=MockPhoto(
                date=datetime(2019, 8, 5, 14, 35, 12), file_unique_id="ADAVKJYIFV"
            ),
        )
        result = self.loop.run_until_complete(
            async_get_media_meta(-123, message, message.photo, "photo")
        )
        self.assertEqual(
            (
                platform_generic_path("/app/project/test2/2019_08/2 - ADAVKJYIFV.jpg"),
                platform_generic_path(
                    os.path.join(app.temp_save_path, "test2/2 - ADAVKJYIFV.jpg")
                ),
                None,
            ),
            result,
        )

        message = MockMessage(
            id=2,
            media=True,
            date=datetime(2019, 8, 5, 14, 35, 12),
            chat_title="test2",
            media_group_id="AAA213213",
            caption="#home #book",
            photo=MockPhoto(
                date=datetime(2019, 8, 5, 14, 35, 12), file_unique_id="ADAVKJYIFV"
            ),
        )
        result = self.loop.run_until_complete(
            async_get_media_meta(-123, message, message.photo, "photo")
        )
        self.assertEqual(
            (
                platform_generic_path(
                    "/app/project/test2/2019_08/2 - #home #book - ADAVKJYIFV.jpg"
                ),
                platform_generic_path(
                    os.path.join(
                        app.temp_save_path, "test2/2 - #home #book - ADAVKJYIFV.jpg"
                    )
                ),
                None,
            ),
            result,
        )

        # Test Documents
        message = MockMessage(
            id=3,
            media=True,
            chat_title="test2",
            document=MockDocument(
                file_name="sample_document.pdf",
                mime_type="application/pdf",
            ),
        )
        result = self.loop.run_until_complete(
            async_get_media_meta(-123, message, message.document, "document")
        )
        self.assertEqual(
            (
                platform_generic_path("/app/project/test2/0/3 - sample_document.pdf"),
                platform_generic_path(
                    os.path.join(app.temp_save_path, "test2/3 - sample_document.pdf")
                ),
                "pdf",
            ),
            result,
        )

        before_file_name_prefix_split = app.file_name_prefix_split
        app.file_name_prefix_split = "-"

        message = MockMessage(
            id=3,
            media=True,
            chat_title="test2",
            media_group_id="BBB213213",
            caption="#work",
            document=MockDocument(
                file_name="sample_document.pdf",
                mime_type="application/pdf",
            ),
        )
        result = self.loop.run_until_complete(
            async_get_media_meta(-123, message, message.document, "document")
        )
        self.assertEqual(
            (
                platform_generic_path(
                    "/app/project/test2/0/3-#work-sample_document.pdf"
                ),
                platform_generic_path(
                    os.path.join(
                        app.temp_save_path, "test2/3-#work-sample_document.pdf"
                    )
                ),
                "pdf",
            ),
            result,
        )

        app.file_name_prefix_split = before_file_name_prefix_split
        # Test audio
        message = MockMessage(
            id=4,
            media=True,
            date=datetime(2021, 8, 5, 14, 35, 12),
            chat_title="test2",
            audio=MockAudio(
                file_name="sample_audio.mp3",
                mime_type="audio/mp3",
            ),
        )
        result = self.loop.run_until_complete(
            async_get_media_meta(-123, message, message.audio, "audio")
        )
        self.assertEqual(
            (
                platform_generic_path(
                    "/app/project/test2/2021_08/4 - sample_audio.mp3"
                ),
                platform_generic_path(
                    os.path.join(app.temp_save_path, "test2/4 - sample_audio.mp3")
                ),
                "mp3",
            ),
            result,
        )

        # Test Video 1
        message = MockMessage(
            id=5,
            media=True,
            date=datetime(2022, 8, 5, 14, 35, 12),
            chat_title="test2",
            video=MockVideo(
                mime_type="video/mp4",
            ),
        )
        result = self.loop.run_until_complete(
            async_get_media_meta(-123, message, message.video, "video")
        )
        self.assertEqual(
            (
                platform_generic_path("/app/project/test2/2022_08/5.mp4"),
                platform_generic_path(os.path.join(app.temp_save_path, "test2/5.mp4")),
                "mp4",
            ),
            result,
        )

        # Test Video 2
        message = MockMessage(
            id=5,
            media=True,
            date=datetime(2022, 8, 5, 14, 35, 12),
            chat_title="test2",
            video=MockVideo(
                file_name="test.mp4",
                mime_type="video/mp4",
            ),
        )
        result = self.loop.run_until_complete(
            async_get_media_meta(-123, message, message.video, "video")
        )
        self.assertEqual(
            (
                platform_generic_path("/app/project/test2/2022_08/5 - test.mp4"),
                platform_generic_path(
                    os.path.join(app.temp_save_path, "test2/5 - test.mp4")
                ),
                "mp4",
            ),
            result,
        )

        # Test Video 3: not exist chat_title
        message = MockMessage(
            id=5,
            media=True,
            dis_chat=True,
            date=datetime(2022, 8, 5, 14, 35, 12),
            video=MockVideo(
                file_name="test.mp4",
                mime_type="video/mp4",
            ),
        )
        result = self.loop.run_until_complete(
            async_get_media_meta(-123, message, message.video, "video")
        )

        self.assertEqual(
            (
                platform_generic_path("/app/project/-123/2022_08/5 - test.mp4"),
                platform_generic_path(
                    os.path.join(app.temp_save_path, "-123/5 - test.mp4")
                ),
                "mp4",
            ),
            result,
        )

        # Test VideoNote
        message = MockMessage(
            id=6,
            media=True,
            date=datetime(2019, 7, 25, 14, 53, 50),
            chat_title="test2",
            video_note=MockVideoNote(
                mime_type="video/mp4",
                date=datetime(2019, 7, 25, 14, 53, 50),
            ),
        )
        result = self.loop.run_until_complete(
            async_get_media_meta(-123, message, message.video_note, "video_note")
        )
        self.assertEqual(
            (
                platform_generic_path(
                    "/app/project/test2/2019_07/6 - test_video_note_2019-07-25T14_53_50.mp4"
                ),
                platform_generic_path(
                    os.path.join(
                        app.temp_save_path,
                        "test2/6 - test_video_note_2019-07-25T14_53_50.mp4",
                    )
                ),
                "mp4",
            ),
            result,
        )

    @mock.patch("media_downloader.app.save_path", new=MOCK_DIR)
    @mock.patch("media_downloader.asyncio.sleep", return_value=None)
    @mock.patch("media_downloader.logger")
    @mock.patch("media_downloader._is_exist", new=is_exist)
    @mock.patch(
        "media_downloader._move_to_download_path", new=mock_move_to_download_path
    )
    @mock.patch(
        "media_downloader._check_download_finish", new=mock_check_download_finish
    )
    def test_download_media(self, mock_logger, patch_sleep):
        reset_download_cache()
        rest_app(MOCK_CONF)
        client = MockClient()
        app.hide_file_name = True
        message = MockMessage(
            id=5,
            media=True,
            video=MockVideo(
                file_name="sample_video.mp4",
                mime_type="video/mp4",
            ),
        )
        result = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["mp4"]}, -123
            )
        )
        self.assertEqual(
            (
                DownloadStatus.SuccessDownload,
                platform_generic_path("/app/project/-123/0/5 - sample_video.mp4"),
            ),
            result,
        )

        message = MockMessage(
            id=6,
            media=True,
            video=MockVideo(
                file_name="sample_video.mov",
                mime_type="video/mov",
            ),
        )
        result = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["all"]}
            )
        )
        self.assertEqual(
            (
                DownloadStatus.SuccessDownload,
                platform_generic_path("/app/project/-123/0/6 - sample_video.mov"),
            ),
            result,
        )

        # Test re-fetch message success
        message = MockMessage(
            id=7,
            media=True,
            video=MockVideo(
                file_name="sample_video.mov",
                mime_type="video/mov",
            ),
        )
        result = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["all"]}
            )
        )
        self.assertEqual((DownloadStatus.FailedDownload, None), result)
        mock_logger.warning.assert_called_with(
            "Message[7]: file reference expired, refetching..."
        )

        # Test re-fetch message failure
        message = MockMessage(
            id=8,
            media=True,
            video=MockVideo(
                file_name="sample_video.mov",
                mime_type="video/mov",
            ),
        )
        result = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["all"]}
            )
        )
        self.assertEqual((DownloadStatus.FailedDownload, None), result)
        mock_logger.error.assert_called_with(
            "Message[8]: file reference expired for 3 retries, download skipped."
        )

        # Test other exception
        message = MockMessage(
            id=9,
            media=True,
            video=MockVideo(
                file_name="sample_video.mov",
                mime_type="video/mov",
            ),
        )
        result = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["all"]}
            )
        )
        self.assertEqual((DownloadStatus.FailedDownload, None), result)

        # Check no media
        message = MockMessage(
            id=10,
            media=None,
        )
        result = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["all"]}
            )
        )
        self.assertEqual((DownloadStatus.SkipDownload, None), result)

        # Test timeout
        message = MockMessage(
            id=11,
            media=True,
            video=MockVideo(
                file_name="sample_video.mov",
                mime_type="video/mov",
            ),
        )
        result = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["all"]}
            )
        )
        self.assertEqual((DownloadStatus.FailedDownload, None), result)
        mock_logger.error.assert_called_with(
            "Message[11]: Timing out after 3 reties, download skipped."
        )

        # Test file name with out suffix
        message = MockMessage(
            id=12,
            media=True,
            video=MockVideo(
                file_name="sample_video",
                mime_type="video/mp4",
            ),
        )
        result = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["all"]}
            )
        )
        self.assertEqual(
            (
                DownloadStatus.SuccessDownload,
                platform_generic_path("/app/project/-123/0/12 - sample_video.mp4"),
            ),
            result,
        )

        # Test FloodWait 420
        message = MockMessage(
            id=420,
            media=True,
            video=MockVideo(
                file_name="sample_video.mov",
                mime_type="video/mov",
            ),
        )
        result = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["all"]}
            )
        )
        self.assertEqual((DownloadStatus.FailedDownload, None), result)
        mock_logger.warning.assert_called_with("Message[{}]: FlowWait {}", 420, 420)

        # Test other Exception
        message = MockMessage(
            id=421,
            media=True,
            video=MockVideo(
                file_name="sample_video.mov",
                mime_type="video/mov",
            ),
        )
        result = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["all"]}
            )
        )
        self.assertEqual((DownloadStatus.FailedDownload, None), result)

        # Test other Exception
        message = MockMessage(
            id=422,
            media=True,
            video=MockVideo(
                file_name="422 - test_exception.mov",
                mime_type="video/mov",
            ),
        )
        result = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["all"]}
            )
        )
        self.assertEqual((DownloadStatus.FailedDownload, None), result)

    @mock.patch("media_downloader.HookClient", new=MockClient)
    @mock.patch("media_downloader.asyncio.Queue.put")
    def test_download_task(self, moc_put):
        rest_app(MOCK_CONF)
        client = MockClient()
        app.chat_download_config[8654123].download_filter = "id != 1213"
        self.loop.run_until_complete(download_all_chat(client))
        moc_put.assert_called()

    def test_can_download(self):
        file_formats = {
            "audio": ["mp3"],
            "video": ["mp4"],
            "document": ["all"],
        }
        result = _can_download("audio", file_formats, "mp3")
        self.assertEqual(result, True)

        result1 = _can_download("audio", file_formats, "ogg")
        self.assertEqual(result1, False)

        result2 = _can_download("document", file_formats, "pdf")
        self.assertEqual(result2, True)

        result3 = _can_download("document", file_formats, "epub")
        self.assertEqual(result3, True)

    def test_is_exist(self):
        this_dir = os.path.dirname(os.path.abspath(__file__))
        result = _is_exist(os.path.join(this_dir, "__init__.py"))
        self.assertEqual(result, True)

        result1 = _is_exist(os.path.join(this_dir, "init.py"))
        self.assertEqual(result1, False)

        result2 = _is_exist(this_dir)
        self.assertEqual(result2, False)

    @mock.patch("media_downloader.os.makedirs")
    @mock.patch("builtins.open", new_callable=mock.mock_open)
    def test_save_msg_to_file(self, mock_open, mock_makedirs):
        rest_app(MOCK_CONF)
        app.enable_download_txt = True
        app.temp_save_path = "/tmp"
        app.date_format = "%Y_%m"

        message = MockMessage(
            id=123,
            dis_chat=True,
            chat=Chat(chat_id=456, chat_title="Test Chat"),
            date=datetime(2023, 5, 15, 10, 30, 0),
            text="This is a test message",
        )

        expected_file_path = platform_generic_path(
            "/app/project/Test Chat/2023_05/123.txt"
        )

        result = self.loop.run_until_complete(save_msg_to_file(app, 456, message))

        self.assertEqual(result, (DownloadStatus.SuccessDownload, expected_file_path))
        mock_makedirs.assert_called_once_with(
            os.path.dirname(expected_file_path), exist_ok=True
        )
        mock_open.assert_called_once_with(expected_file_path, "w", encoding="utf-8")
        mock_open().write.assert_called_once_with("This is a test message")

    @mock.patch("media_downloader.RETRY_TIME_OUT", new=0)
    @mock.patch("media_downloader.os.path.getsize", new=os_get_file_size)
    @mock.patch("media_downloader.os.remove", new=os_remove)
    @mock.patch("media_downloader._is_exist", new=is_exist)
    @mock.patch(
        "media_downloader._move_to_download_path", new=mock_move_to_download_path
    )
    def test_issues_311(self):
        # issue 311: timeout/retry regression coverage
        rest_app(MOCK_CONF)

        client = MockClient()
        # 1. test `TimeOutError`
        message = MockMessage(
            id=311,
            media=True,
            video=MockVideo(
                file_name="test_failed_down.mp4",
                mime_type="video/mp4",
                file_size=1024,
            ),
        )

        media_size = getattr(message.video, "file_size")
        self.assertEqual(media_size, 1024)

        res = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["mp4"]}
            )
        )
        self.assertEqual(res, (DownloadStatus.FailedDownload, None))

        # 2. test sucess download
        rest_app(MOCK_CONF)
        message = MockMessage(
            id=312,
            media=True,
            video=MockVideo(
                file_name="test_sucess_down.mp4",
                mime_type="video/mp4",
                file_size=1024,
            ),
        )

        res = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["mp4"]}
            )
        )

        self.assertEqual(
            res,
            (
                DownloadStatus.SuccessDownload,
                platform_generic_path("/app/project/-123/0/312 - test_sucess_down.mp4"),
            ),
        )

        rest_app(MOCK_CONF)
        # 3. test already download
        message = MockMessage(
            id=313,
            media=True,
            video=MockVideo(
                file_name="test_sucess_exist_down.mp4",
                mime_type="video/mp4",
                file_size=1024,
            ),
        )

        res = self.loop.run_until_complete(
            async_download_media(
                client, message, ["video", "photo"], {"video": ["mp4"]}
            )
        )

        self.assertEqual(res, (DownloadStatus.SkipDownload, None))

    @mock.patch("media_downloader.HookClient", new=MockClient)
    @mock.patch("media_downloader.RETRY_TIME_OUT", new=1)
    @mock.patch("media_downloader.logger")
    def test_main_with_bot(self, mock_logger):
        rest_app(MOCK_CONF)

        main()

        mock_logger.success.assert_called_with(
            "Updated last read message_id to config file,total download 0, total upload file 0"
        )

    @mock.patch("media_downloader.app.pre_run", new=raise_keyboard_interrupt)
    @mock.patch("media_downloader.HookClient", new=MockClient)
    @mock.patch("media_downloader.RETRY_TIME_OUT", new=1)
    @mock.patch("media_downloader.logger")
    def test_keyboard_interrupt(self, mock_logger):
        rest_app(MOCK_CONF)

        main()

        mock_logger.info.assert_any_call("KeyboardInterrupt")
        mock_logger.success.assert_called_with(
            "Updated last read message_id to config file,total download 0, total upload file 0"
        )

    @mock.patch("media_downloader.app.pre_run", new=raise_exception)
    @mock.patch("media_downloader.HookClient", new=MockClient)
    @mock.patch("media_downloader.RETRY_TIME_OUT", new=1)
    @mock.patch("media_downloader.logger")
    def test_other_exception(self, mock_logger):
        rest_app(MOCK_CONF)

        main()

        mock_logger.success.assert_called_with(
            "Updated last read message_id to config file,total download 0, total upload file 0"
        )

    @mock.patch("media_downloader._load_config", new=load_config)
    @mock.patch("media_downloader.logger")
    def test_check_config(self, mock_logger):
        _check_config()
        mock_logger.exception.assert_called_with("load config error: error load config")

    def test_check_config_suc(self):
        app.update_config()
        self.assertEqual(_check_config(), True)

    # @mock.patch(
    #     "media_downloader.queue",
    #     new=MyQueue(
    #         [
    #             (
    #                 MockMessage(
    #                     id=312,
    #                     media=True,
    #                     chat_id=8654123,
    #                     chat_title="8654123",
    #                     video=MockVideo(
    #                         file_name="test_sucess_down.mp4",
    #                         mime_type="video/mp4",
    #                         file_size=1024,
    #                     ),
    #                 ),
    #                 TaskNode(chat_id=8654123, upload_telegram_chat_id=123456),
    #             ),
    #             (
    #                 MockMessage(
    #                     id=333,
    #                     media=True,
    #                     chat_id=8654123,
    #                     chat_title="8654123",
    #                     text="123",
    #                 ),
    #                 TaskNode(chat_id=8654123, upload_telegram_chat_id=123456),
    #             ),
    #         ]
    #     ),
    # )
    # @mock.patch("media_downloader.app.set_download_id", new=new_set_download_id)
    # @mock.patch("media_downloader.upload_telegram_chat", new=new_upload_telegram_chat)
    # @mock.patch("media_downloader.os.remove")
    # @mock.patch(
    #     "media_downloader._move_to_download_path", new=mock_move_to_download_path
    # )
    # @mock.patch("media_downloader.os.path.getsize", new=os_get_file_size)
    # def test_upload_telegram_chat(self, mock_remove):
    #     rest_app(MOCK_CONF)
    #     client = MockClient()
    #     app.chat_download_config[8654123].last_read_message_id = 0
    #     self.loop.run_until_complete(worker(client))
    #     mock_remove.assert_called_with(
    #         platform_generic_path("/app/project/8654123/0/312 - test_sucess_down.mp4")
    #     )

    @classmethod
    def tearDownClass(cls):
        cls.loop.close()
