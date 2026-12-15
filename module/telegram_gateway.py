"""Managed python-telegram-bot ingress for the downloader bot."""

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Callable, Dict, List, Optional, Pattern, Tuple

from loguru import logger
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, ApplicationBuilder, MessageHandler, filters
from telegram.request import HTTPXRequest

from module.bot_api_poller import BotApiCallbackQuery, BotApiMessage
from module.task_runtime import cancel_and_wait, run_with_timeout

# python-telegram-bot delegates transport diagnostics to httpx. At INFO those
# records include the complete Bot API URL, which contains the secret token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


class ObservedPollingRequest(HTTPXRequest):
    """Observe successful empty polls too, without logging authenticated URLs."""

    def __init__(self, gateway, **kwargs):
        self.gateway = gateway
        super().__init__(**kwargs)

    async def do_request(self, url, method, *args, **kwargs):
        try:
            result = await super().do_request(url, method, *args, **kwargs)
        except Exception as error:
            self.gateway._poll_failed(type(error).__name__)
            raise
        try:
            success = result[0] == 200 and json.loads(result[1]).get("ok") is True
        except (ValueError, AttributeError):
            success = False
        if success:
            self.gateway._poll_succeeded()
        else:
            self.gateway._poll_failed("BotAPIError")
        return result


class TelegramBotClientAdapter:
    """Compatibility surface used by the existing downloader handlers."""

    def __init__(self, gateway: "TelegramGateway"):
        self._gateway = gateway
        self.loop = None
        self._me = None

    @property
    def bot(self):
        return self._gateway.application.bot

    async def get_me(self):
        if self._me is None:
            result = await self.bot.get_me()
            self._me = SimpleNamespace(
                id=result.id,
                first_name=result.first_name or "",
                last_name=result.last_name or "",
                username=result.username or "",
                is_bot=result.is_bot,
            )
        return self._me

    @staticmethod
    def _reply_markup(value):
        if value is None or isinstance(value, InlineKeyboardMarkup):
            return value
        rows = getattr(value, "inline_keyboard", None)
        if rows is None and isinstance(value, dict):
            rows = value.get("inline_keyboard")
        if not rows:
            return None
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        text=button.get("text")
                        if isinstance(button, dict)
                        else button.text,
                        callback_data=(
                            button.get("callback_data")
                            if isinstance(button, dict)
                            else button.callback_data
                        ),
                        url=button.get("url")
                        if isinstance(button, dict)
                        else button.url,
                    )
                    for button in row
                ]
                for row in rows
            ]
        )

    @staticmethod
    def _parse_mode(value):
        """Translate legacy Pyrogram enums to Bot API parse-mode strings."""
        if value is None or isinstance(value, str):
            return value

        name = getattr(value, "name", None)
        if isinstance(name, str):
            normalized = name.lower()
        else:
            normalized = str(value).lower().replace("parsemode.", "")

        if normalized == "markdown":
            return "Markdown"
        if normalized == "html":
            return "HTML"
        raise TypeError(f"Unsupported parse_mode type: {type(value).__name__}")

    async def send_message(
        self,
        chat_id,
        text,
        *,
        reply_to_message_id=None,
        parse_mode=None,
        reply_markup=None,
        disable_web_page_preview=None,
        **kwargs,
    ) -> BotApiMessage:
        result = await self.bot.send_message(
            chat_id=int(chat_id),
            text=str(text),
            reply_to_message_id=(
                int(reply_to_message_id) if reply_to_message_id else None
            ),
            parse_mode=self._parse_mode(parse_mode),
            reply_markup=self._reply_markup(reply_markup),
            disable_web_page_preview=bool(disable_web_page_preview),
        )
        return BotApiMessage(result.to_dict())

    async def edit_message_text(
        self,
        chat_id,
        message_id,
        text,
        *,
        parse_mode=None,
        reply_markup=None,
        disable_web_page_preview=None,
        **kwargs,
    ) -> BotApiMessage:
        result = await self.bot.edit_message_text(
            chat_id=int(chat_id),
            message_id=int(message_id),
            text=str(text),
            parse_mode=self._parse_mode(parse_mode),
            reply_markup=self._reply_markup(reply_markup),
            disable_web_page_preview=bool(disable_web_page_preview),
        )
        return BotApiMessage(result.to_dict())

    async def set_bot_commands(self, commands) -> bool:
        values = [
            command
            if isinstance(command, BotCommand)
            else BotCommand(
                command=command["command"], description=command["description"]
            )
            for command in commands
        ]
        return bool(await self.bot.set_my_commands(values))

    async def answer_callback_query(
        self, callback_query_id, text=None, show_alert=False, **kwargs
    ):
        return bool(
            await self.bot.answer_callback_query(
                callback_query_id=str(callback_query_id),
                text=text,
                show_alert=show_alert,
            )
        )

    async def start(self):
        return None

    async def stop(self):
        return None


class TelegramGateway:
    """Ordered update delivery with supervised background handler tasks."""

    def __init__(
        self,
        bot_token: str,
        allowed_user_ids: list,
        loop,
        *,
        proxy=None,
        max_background_tasks=32,
        notification_timeout=10,
        health_timeout=60,
    ):
        self.allowed_user_ids = {str(user_id) for user_id in allowed_user_ids or []}
        self.loop = loop
        self.max_background_tasks = max(1, int(max_background_tasks))
        self.notification_timeout = notification_timeout
        self.health_timeout = health_timeout
        self.last_poll_success_at = None
        self._last_poll_success_mono = None
        self._first_poll_failure_mono = None
        self.consecutive_poll_failures = 0
        self.last_poll_error_type = None
        self._recovery_successes = 0
        self._started_mono = None
        self._control_tasks = set()
        self.unresponsive_operations = set()
        self.api_request = HTTPXRequest(
            proxy=proxy,
            connect_timeout=10,
            read_timeout=10,
            write_timeout=10,
            pool_timeout=2,
        )
        self.polling_request = ObservedPollingRequest(
            self,
            proxy=proxy,
            connect_timeout=10,
            read_timeout=15,
            write_timeout=10,
            pool_timeout=2,
        )
        self.application: Application = (
            ApplicationBuilder()
            .token(bot_token)
            .concurrent_updates(False)
            .request(self.api_request)
            .get_updates_request(self.polling_request)
            .build()
        )
        self.bot_client: Optional[TelegramBotClientAdapter] = None
        self._command_handlers: Dict[str, Callable] = {}
        self._regex_handlers: List[Tuple[Pattern[str], Callable]] = []
        self._media_handler: Optional[Callable] = None
        self._callback_handler: Optional[Callable] = None
        self._background_tasks: set[asyncio.Task] = set()
        self.last_update_at: Optional[datetime] = None
        self._initialized = False
        self.is_running = False

    def _poll_succeeded(self):
        self.last_poll_success_at = datetime.now(timezone.utc)
        self._last_poll_success_mono = time.monotonic()
        self._recovery_successes += 1
        if self._first_poll_failure_mono is None or self._recovery_successes >= 2:
            self.consecutive_poll_failures = 0
            self._first_poll_failure_mono = None
            self.last_poll_error_type = None

    def _poll_failed(self, error_type):
        if self._first_poll_failure_mono is None:
            self._first_poll_failure_mono = time.monotonic()
        self.consecutive_poll_failures += 1
        self._recovery_successes = 0
        self.last_poll_error_type = error_type

    def _poll_error(self, error):
        # PTB requires a synchronous error callback. Transport failures have
        # already been counted at the request boundary; refine only their type.
        if not self.consecutive_poll_failures:
            self._poll_failed(type(error).__name__)
        self.last_poll_error_type = type(error).__name__
        logger.warning("Bot polling failed error_type={}", type(error).__name__)

    def runtime_health(self):
        now = time.monotonic()
        age = (
            now - self._last_poll_success_mono
            if self._last_poll_success_mono is not None
            else None
        )
        failure_age = (
            now - self._first_poll_failure_mono
            if self._first_poll_failure_mono is not None
            else 0
        )
        ready = bool(
            self.is_running
            and self.application.updater.running
            and not self.unresponsive_operations
            and age is not None
            and age < self.health_timeout
            and failure_age < self.health_timeout
        )
        return dict(
            ready=ready,
            state="degraded"
            if self.consecutive_poll_failures
            else "ready"
            if ready
            else "unavailable",
            last_poll_success_at=self.last_poll_success_at.isoformat()
            if self.last_poll_success_at
            else None,
            consecutive_poll_failures=self.consecutive_poll_failures,
            last_poll_error_type=self.last_poll_error_type,
        )

    @property
    def background_task_count(self) -> int:
        return len(self._background_tasks)

    async def initialize(self):
        if self._initialized:
            return
        await self.application.initialize()
        self._initialized = True
        webhook = await self.application.bot.get_webhook_info()
        if webhook.url:
            raise RuntimeError(
                "Bot webhook is configured; remove it before enabling long polling."
            )

    def set_handlers(
        self, command_handlers, regex_handlers, media_handler, callback_handler
    ):
        self._command_handlers = {
            str(name).lower(): handler
            for name, handler in (command_handlers or {}).items()
        }
        self._regex_handlers = [
            (re.compile(pattern), handler)
            for pattern, handler in (regex_handlers or [])
        ]
        self._media_handler = media_handler
        self._callback_handler = callback_handler

    def _is_allowed(self, user_id: int) -> bool:
        return str(user_id) in self.allowed_user_ids

    def _spawn(self, coro, label: str, *, control=False):
        tasks = self._control_tasks if control else self._background_tasks
        if len(tasks) >= (8 if control else self.max_background_tasks):
            coro.close()
            return False
        operation = (
            run_with_timeout(
                coro, self.notification_timeout, pending=self.unresponsive_operations
            )
            if control
            else coro
        )
        task = asyncio.create_task(operation, name=label)
        tasks.add(task)

        def complete(completed: asyncio.Task):
            tasks.discard(completed)
            if completed.cancelled():
                return
            try:
                completed.result()
            except Exception as error:
                logger.error(
                    "Bot handler failed label={} error_type={}",
                    label,
                    type(error).__name__,
                )

        task.add_done_callback(complete)
        return True

    async def _busy_reply(self, message):
        try:
            await run_with_timeout(
                self.bot_client.send_message(
                    message.chat.id, "任务入口繁忙，请稍后重试；停止和帮助命令仍可使用。"
                ),
                self.notification_timeout,
                pending=self.unresponsive_operations,
            )
        except Exception:
            pass

    async def _handle_message(self, message_raw: dict):
        user_id = int((message_raw.get("from") or {}).get("id", 0) or 0)
        if not self._is_allowed(user_id):
            logger.warning("[TelegramGateway] unauthorized user_id={}", user_id)
            return
        message = BotApiMessage(message_raw)
        text = message.text or ""
        if message.media:
            logger.info(
                "[TelegramGateway] media ingress user_id={} message_id={} media_type={}",
                user_id,
                message.id,
                message.media.value,
            )
        dispatched = False
        if text.startswith("/"):
            command = text.split(maxsplit=1)[0][1:].split("@", maxsplit=1)[0].lower()
            handler = self._command_handlers.get(command)
            if handler:
                control = command in {
                    "help",
                    "start",
                    "stop",
                    "stop_link",
                    "link_tasks",
                    "trusted",
                    "trust",
                    "untrust",
                }
                accepted = self._spawn(
                    handler(self.bot_client, message),
                    f"command:{command}",
                    control=control,
                )
                if not accepted:
                    self._spawn(self._busy_reply(message), "busy-reply", control=True)
                dispatched = True
        if not dispatched:
            for pattern, handler in self._regex_handlers:
                if text and pattern.search(text):
                    if not self._spawn(
                        handler(self.bot_client, message), "link-or-regex-handler"
                    ):
                        self._spawn(
                            self._busy_reply(message), "busy-reply", control=True
                        )
                    dispatched = True
                    break
        if not dispatched and message.media and self._media_handler:
            logger.info(
                "[TelegramGateway] dispatching media handler message_id={}",
                message.id,
            )
            if not self._spawn(
                self._media_handler(self.bot_client, message), "media-handler"
            ):
                self._spawn(self._busy_reply(message), "busy-reply", control=True)

    async def _on_update(self, update: Update, _context):
        self.last_update_at = datetime.now(timezone.utc)
        try:
            if update.effective_message:
                await self._handle_message(update.effective_message.to_dict())
            elif update.callback_query and self._callback_handler:
                query_raw = update.callback_query.to_dict()
                user_id = int((query_raw.get("from") or {}).get("id", 0) or 0)
                if self._is_allowed(user_id):
                    self._spawn(
                        self._callback_handler(
                            self.bot_client, BotApiCallbackQuery(query_raw)
                        ),
                        "callback-handler",
                        control=True,
                    )
        except Exception:
            logger.exception("[TelegramGateway] update dispatch failed")

    async def start(self):
        await self.initialize()
        self.application.add_handler(MessageHandler(filters.ALL, self._on_update))
        await self.application.start()
        await self.application.updater.start_polling(
            allowed_updates=["message", "callback_query"],
            drop_pending_updates=False,
            error_callback=self._poll_error,
        )
        self._started_mono = time.monotonic()
        self.is_running = True

    async def stop(self):
        self.is_running = False
        remaining = await cancel_and_wait(self._background_tasks | self._control_tasks)
        if remaining:
            raise TimeoutError("Bot handlers did not stop")
        if self.unresponsive_operations:
            raise TimeoutError("Bot operations are still awaiting cancellation")
        if self.application.updater.running:
            await self.application.updater.stop()
        if self._initialized:
            await self.application.stop()
            await self.application.shutdown()
            self._initialized = False
        else:
            await self.api_request.shutdown()
            await self.polling_request.shutdown()
