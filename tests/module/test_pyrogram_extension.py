"""test pyrogram extension"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from module.app import DownloadStatus, ForwardStatus, TaskNode, TaskType
from module.pyrogram_extension import (
    HookClient,
    fetch_message,
    report_bot_download_status,
    upload_telegram_chat,
)


class RpcAndNotificationResilienceTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_service_start_rejects_unauthorized_session_without_interactive_login(
        self,
    ):
        import pyrogram

        client = SimpleNamespace(
            connect=mock.AsyncMock(return_value=False),
            authorize=mock.AsyncMock(),
            disconnect=mock.AsyncMock(),
        )
        with self.assertRaises(pyrogram.errors.Unauthorized):
            await HookClient.start(client, require_authorized=True)
        client.authorize.assert_not_awaited()
        client.disconnect.assert_awaited_once()

    async def test_ambiguous_forward_is_not_copied_retried_or_deleted(self):
        node = TaskNode(
            chat_id=1, upload_telegram_chat_id=2, task_type=TaskType.Forward
        )
        application = SimpleNamespace(
            forward_limit_call=SimpleNamespace(wait=mock.AsyncMock()),
            after_upload_telegram_delete=True,
        )
        client = SimpleNamespace(
            me=None,
            forward_messages=mock.AsyncMock(side_effect=TimeoutError("private URL")),
            copy_message=mock.AsyncMock(),
        )
        message = SimpleNamespace(
            id=1, media_group_id=None, caption=None, caption_entities=None
        )
        with mock.patch("module.pyrogram_extension.os.remove") as remove:
            with self.assertRaises(TimeoutError):
                await upload_telegram_chat(
                    client,
                    client,
                    application,
                    node,
                    message,
                    DownloadStatus.SuccessDownload,
                    "retained-file.bin",
                )
        client.forward_messages.assert_awaited_once()
        client.copy_message.assert_not_awaited()
        remove.assert_not_called()
        self.assertIn("delivery uncertain", node.last_download_reason)
        self.assertNotIn("private URL", node.last_download_reason)

    async def test_fetch_message_has_a_deadline_and_propagates_cancellation(self):
        cancelled = asyncio.Event()

        async def blocked(**_kwargs):
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        client = SimpleNamespace(get_messages=blocked)
        message = SimpleNamespace(id=1, chat=SimpleNamespace(id=2))
        with self.assertRaises(asyncio.TimeoutError):
            await fetch_message(client, message, timeout=0.01)
        self.assertTrue(cancelled.is_set())

    async def test_notifications_cannot_block_success_counters(self):
        async def blocked(*_args, **_kwargs):
            await asyncio.Future()

        node = TaskNode(chat_id=1, from_user_id=2, reply_message_id=3, bot=True)
        node.application = SimpleNamespace(notification_timeout=0.01)
        client = SimpleNamespace(send_message=mock.AsyncMock(side_effect=blocked))
        with mock.patch("module.pyrogram_extension._report_bot_status", new=blocked):
            await asyncio.wait_for(
                report_bot_download_status(
                    client, node, DownloadStatus.SuccessDownload, 7
                ),
                timeout=0.5,
            )
        self.assertEqual(node.success_download_task, 1)
        self.assertEqual(node.total_download_byte, 7)
        client.send_message.assert_awaited_once()

    async def test_notification_errors_do_not_turn_a_download_into_failure(self):
        node = TaskNode(chat_id=1, from_user_id=2, reply_message_id=3, bot=True)
        node.application = SimpleNamespace(notification_timeout=0.01)
        client = SimpleNamespace(
            send_message=mock.AsyncMock(side_effect=ConnectionError())
        )
        with mock.patch(
            "module.pyrogram_extension._report_bot_status",
            new=mock.AsyncMock(side_effect=ConnectionError()),
        ):
            await report_bot_download_status(
                client, node, DownloadStatus.SuccessDownload
            )
        self.assertEqual(node.success_download_task, 1)

    async def test_notification_cancellation_is_not_swallowed(self):
        node = TaskNode(chat_id=1, bot=True)
        with mock.patch(
            "module.pyrogram_extension._report_bot_status",
            new=mock.AsyncMock(side_effect=asyncio.CancelledError()),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await report_bot_download_status(
                    mock.Mock(), node, DownloadStatus.SuccessDownload
                )


class PyrogramExtensionTestCase(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)

    def tearDown(self):
        self.loop.close()

    def test_upload_telegram_chat_no_delete_on_failure(self):
        node = TaskNode(chat_id=1, upload_telegram_chat_id=123)
        message = mock.Mock()
        message.media = True
        message.media_group_id = None

        app = mock.Mock()
        app.after_upload_telegram_delete = True

        async def _raise_upload(*_args, **_kwargs):
            raise Exception("upload failed")

        with mock.patch(
            "module.pyrogram_extension.upload_telegram_chat_message",
            new=_raise_upload,
        ), mock.patch("module.pyrogram_extension.os.remove") as mock_remove:
            self.loop.run_until_complete(
                upload_telegram_chat(
                    client=mock.Mock(),
                    upload_user=mock.Mock(),
                    app=app,
                    node=node,
                    message=message,
                    download_status=DownloadStatus.SuccessDownload,
                    file_name="file.txt",
                )
            )

        mock_remove.assert_not_called()

    def test_upload_telegram_chat_delete_on_success(self):
        node = TaskNode(chat_id=1, upload_telegram_chat_id=123)
        message = mock.Mock()
        message.media = True
        message.media_group_id = None

        app = mock.Mock()
        app.after_upload_telegram_delete = True

        async def _success_upload(*_args, **_kwargs):
            return ForwardStatus.SuccessForward

        with mock.patch(
            "module.pyrogram_extension.upload_telegram_chat_message",
            new=_success_upload,
        ), mock.patch("module.pyrogram_extension.os.remove") as mock_remove:
            self.loop.run_until_complete(
                upload_telegram_chat(
                    client=mock.Mock(),
                    upload_user=mock.Mock(),
                    app=app,
                    node=node,
                    message=message,
                    download_status=DownloadStatus.SuccessDownload,
                    file_name="file.txt",
                )
            )

        mock_remove.assert_called_once_with("file.txt")
