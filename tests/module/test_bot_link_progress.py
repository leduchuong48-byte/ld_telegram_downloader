"""Bot link jobs must use the standard download status message."""

import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from module.bot import DownloadBot
from module.language import Language


class BotLinkProgressTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = DownloadBot()
        self.bot.link_task_submit = AsyncMock(return_value={"ok": True, "task_id": 123})
        self.summary = dict(
            task_id=123, chat_id="-10042", status="running", type="Download", total=1,
            downloaded=0, forwarded=0, failed=0, skipped=0, last_reason="",
            downloaded_bytes=0, total_bytes=335240233, speed_bps=0, eta_seconds=0,
        )
        self.service = NS(running={}, snapshot=Mock(side_effect=lambda: [dict(self.summary)]))
        self.bot.link_task_service = self.service
        self.client = NS(send_message=AsyncMock(return_value=NS(id=77)), edit_message_text=AsyncMock())
        self.message = NS(text="https://t.me/example/123", id=501,
                          chat=NS(id=42), from_user=NS(id=99))
        self.locale = patch("module.language._language", Language.ZH)
        self.locale.start()
        self.addCleanup(self.locale.stop)

    async def test_single_link_returns_standard_progress_and_final_counts(self):
        async def sent(*args, **kwargs):
            self.summary.update(status="completed", downloaded=1, downloaded_bytes=335240233)
            return NS(id=77)
        self.client.send_message.side_effect = sent
        await self.bot.handle_link_task(self.client, self.message)
        initial = self.client.send_message.await_args.args[1]
        self.assertIn("🆔 task id: 123", initial)
        self.assertIn("📥 下载:", initial)
        self.assertNotIn("已创建", initial)
        final = self.client.edit_message_text.await_args.kwargs["text"]
        self.assertIn(
            "🆔 task id: 123\n📥 下载: 319.71MB\n├─ 📁 总数: 1\n"
            "├─ ✅ 成功: 1\n├─ ❌ 失败: 0\n└─ ⏩ 跳过: 0", final
        )
        self.assertEqual(self.client.edit_message_text.await_args.kwargs["chat_id"], 42)
        self.assertEqual(self.client.edit_message_text.await_args.kwargs["message_id"], 77)
        self.client.send_message.assert_awaited_once()

    async def test_live_byte_progress_updates_same_reply_then_finishes(self):
        import asyncio
        future = asyncio.get_running_loop().create_future()
        self.service.running[123] = future
        calls = 0
        stats = {-10042: {7: dict(
            task_id=123, down_byte=512, total_size=1024,
            file_name="video.mp4", download_speed=128,
        )}}

        async def advance(*args, **kwargs):
            nonlocal calls
            calls += 1
            self.summary["downloaded_bytes"] = 512 if calls == 1 else 1024
            if calls == 2:
                self.summary.update(status="completed", downloaded=1)
                stats[-10042][7]["down_byte"] = 1024
                future.set_result(None)
            return set(), set()

        with patch("module.bot.asyncio.wait", side_effect=advance), patch(
            "module.pyrogram_extension.get_download_result", return_value=stats
        ):
            await self.bot.handle_link_task(self.client, self.message)
        edits = self.client.edit_message_text.await_args_list
        self.assertEqual(len(edits), 2)
        self.assertIn("(50%)", edits[0].kwargs["text"])
        self.assertIn("128B/s", edits[0].kwargs["text"])
        self.assertIn("📥 下载: 1.0KB", edits[1].kwargs["text"])
        self.assertIn("├─ ✅ 成功: 1", edits[1].kwargs["text"])
        self.assertNotIn("(50%)", edits[1].kwargs["text"])
        self.assertTrue(all(call.kwargs["message_id"] == 77 for call in edits))
        self.assertFalse(future.cancelled())

    async def test_failure_and_pause_remain_visible(self):
        for status, label in [("failed", "失败"), ("paused", "已暂停")]:
            with self.subTest(status=status):
                self.summary.update(status=status, failed=1, last_reason="source unavailable")
                self.client.send_message.reset_mock()
                await self.bot.handle_link_task(self.client, self.message)
                text = self.client.send_message.await_args.args[1]
                self.assertIn("状态：" + label, text)
                self.assertIn("source unavailable", text)
                self.assertIn("├─ ❌ 失败: 1", text)

    async def test_completed_before_reply_does_not_lose_final_counts(self):
        self.summary.update(status="completed", downloaded=1, downloaded_bytes=1024)
        await self.bot.handle_link_task(self.client, self.message)
        text = self.client.send_message.await_args.args[1]
        self.assertIn("├─ ✅ 成功: 1", text)
        self.client.edit_message_text.assert_not_awaited()

    async def test_stop_remains_a_control_receipt(self):
        self.bot.link_task_stop = Mock(return_value={"ok": True, "task_id": 123})
        self.message.text = "/stop_link 123"
        await self.bot.handle_link_task(self.client, self.message)
        self.bot.link_task_stop.assert_called_once_with(123)
        self.assertIn("已请求停止", self.client.send_message.await_args.args[1])
        self.client.edit_message_text.assert_not_awaited()

    async def test_cancelled_reply_monitor_does_not_cancel_download(self):
        import asyncio
        future = asyncio.get_running_loop().create_future()
        self.service.running[123] = future
        monitor = asyncio.create_task(self.bot.handle_link_task(self.client, self.message))
        await asyncio.sleep(0)
        monitor.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await monitor
        self.assertFalse(future.cancelled())
        future.set_result(None)
