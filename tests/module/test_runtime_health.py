import asyncio
import json
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import module.web as web
from module.telegram_gateway import ObservedPollingRequest, TelegramGateway


class GatewayHealth(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gateway = TelegramGateway(
            "123456:offline-fixture",
            [42],
            asyncio.get_running_loop(),
            max_background_tasks=1,
        )
        self.requests = [self.gateway.api_request, self.gateway.polling_request]

    async def asyncTearDown(self):
        self.gateway.is_running = False
        for task in list(self.gateway._background_tasks | self.gateway._control_tasks):
            task.cancel()
        await asyncio.gather(
            *list(self.gateway._background_tasks | self.gateway._control_tasks),
            return_exceptions=True
        )
        for request in self.requests:
            await request.shutdown()

    async def test_empty_poll_success_recovers_health_without_user_messages(self):
        self.gateway.is_running = True
        self.gateway.application = NS(updater=NS(running=True))
        request = self.requests[1]
        with patch(
            "telegram.request.HTTPXRequest.do_request",
            new=AsyncMock(
                return_value=(200, json.dumps({"ok": True, "result": []}).encode())
            ),
        ):
            await request.do_request("https://example.invalid/getUpdates", "POST")
        self.assertIsNone(self.gateway.last_update_at)
        self.assertTrue(self.gateway.runtime_health()["ready"])
        self.gateway._poll_failed("NetworkError")
        self.gateway._first_poll_failure_mono = time.monotonic() - 61
        self.assertFalse(self.gateway.runtime_health()["ready"])
        self.gateway._poll_succeeded()
        self.assertFalse(self.gateway.runtime_health()["ready"])
        self.gateway._poll_succeeded()
        self.assertTrue(self.gateway.runtime_health()["ready"])

    async def test_handler_backpressure_preserves_control_capacity(self):
        entered = asyncio.Event()
        control = asyncio.Event()

        async def blocked():
            entered.set()
            await asyncio.Future()

        async def help_command():
            control.set()

        self.assertTrue(self.gateway._spawn(blocked(), "download"))
        await entered.wait()
        self.assertFalse(self.gateway._spawn(blocked(), "another-download"))
        self.assertTrue(self.gateway._spawn(help_command(), "help", control=True))
        await asyncio.wait_for(control.wait(), 0.1)


class WebHealth(unittest.TestCase):
    def test_unavailable_account_returns_503_and_partial_availability_remains_visible(
        self,
    ):
        instances = {
            "good": NS(
                web_get_runtime_health=lambda: {"account_id": "good", "ready": True}
            ),
            "bad": NS(
                web_get_runtime_health=lambda: {"account_id": "bad", "ready": False}
            ),
        }
        with patch.object(
            web, "_account_manager", NS(accounts=instances)
        ), patch.object(web, "_get_instance_callback", side_effect=instances.get):
            response = web.get_flask_app().test_client().get("/healthz")
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json["ok"])
        self.assertTrue(response.json["available"])
        self.assertEqual(response.json["ready_accounts"], 1)

    def test_web_timeout_cancels_the_underlying_future(self):
        import concurrent.futures

        future = NS(
            result=lambda **kwargs: (_ for _ in ()).throw(
                concurrent.futures.TimeoutError()
            ),
            cancel=unittest.mock.Mock(),
        )

        async def query():
            return True

        coroutine = query()
        with patch.object(web, "_event_loop", object()), patch(
            "module.web.asyncio.run_coroutine_threadsafe", return_value=future
        ):
            with self.assertRaises(concurrent.futures.TimeoutError):
                web._run_async(coroutine)
        coroutine.close()
        future.cancel.assert_called_once()


class BotNotificationIsolation(unittest.IsolatedAsyncioTestCase):
    async def test_finished_task_is_retired_before_final_notification_waits(self):
        from unittest.mock import Mock

        from module.app import Application, TaskNode
        from module.bot import DownloadBot

        bot = DownloadBot()
        bot.app = Application("unused", "unused")
        bot.app.notification_timeout = 0.01
        bot.finish_download_task = Mock()
        node = TaskNode(1, task_id=1)
        node.is_running = True
        node.total_task = node.total_download_task = 1
        bot.add_task_node(node)

        async def notify(*args, **kwargs):
            bot.finish_download_task.assert_called_once_with(1)
            self.assertFalse(bot.task_node)
            bot.is_running = False
            await asyncio.Future()

        with patch(
            "module.bot.report_bot_status", new=AsyncMock(side_effect=notify)
        ) as report, patch("module.bot.asyncio.sleep", new=AsyncMock()):
            await asyncio.wait_for(bot.update_reply_message(), 0.2)
        report.assert_awaited_once()
        self.assertTrue(report.await_args.kwargs["immediate_reply"])
        self.assertFalse(node.is_running)


class RuntimeConfiguration(unittest.TestCase):
    def configuration(self):
        from pathlib import Path

        from ruamel.yaml import YAML

        return YAML(typ="safe").load(Path("examples/config.example.yaml").read_text())

    def test_invalid_stage_deadlines_are_rejected(self):
        from module.app import Application

        for value in (0, -1, float("inf"), True):
            configuration = self.configuration()
            configuration["rpc_timeout"] = value
            with self.assertRaises(ValueError):
                Application("unused", "unused").assign_config(configuration)

    def test_reload_preserves_quarantine_and_does_not_implicitly_reuse_mtproto_proxy(
        self,
    ):
        from module.app import Application

        application = Application("unused", "unused")
        marker = object()
        application.unresponsive_operations.add(marker)
        configuration = self.configuration()
        configuration["proxy"] = {
            "scheme": "socks5",
            "hostname": "fixture.invalid",
            "port": 1080,
        }
        application.assign_config(configuration)
        self.assertIsNone(application.bot_api_proxy)
        self.assertEqual(application.unresponsive_operations, {marker})
