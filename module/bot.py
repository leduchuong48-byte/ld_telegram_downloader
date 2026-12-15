"""Bot for media downloader"""

import asyncio
import functools
from contextvars import ContextVar
import os
from datetime import datetime
from typing import Callable, List, Union

import pyrogram
from loguru import logger
from pyrogram.handlers import MessageHandler
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from ruamel import yaml

import utils
from module.app import (
    Application,
    ChatDownloadConfig,
    ForwardStatus,
    QueryHandler,
    QueryHandlerStr,
    TaskNode,
    TaskType,
    UploadStatus,
)
from module.bot_api_poller import BotApiMessage
from module.filter import Filter
from module.get_chat_history_v2 import get_chat_history_v2
from module.language import Language, _t
from module.pyrogram_extension import (
    build_bot_status_message,
    check_user_permission,
    parse_link,
    proc_cache_forward,
    report_bot_forward_status,
    report_bot_status,
    retry,
    set_meta_data,
    upload_telegram_chat_message,
)
from module.task_runtime import run_with_timeout
from module.telegram_gateway import TelegramBotClientAdapter, TelegramGateway
from module.trusted_users import parse_user_ids
from utils.file_management import (
    cleanup_dir_by_freeing,
    clear_dir_contents,
    get_dir_size,
)
from utils.format import (
    extract_info_from_link,
    format_byte,
    parse_size_to_bytes,
    replace_date_time,
    validate_title,
)
from utils.meta_data import MetaData

# pylint: disable = C0301, R0902

LINK_RESOLUTION_TIMEOUT = 25
LINK_RETRY_DELAYS = (2, 5)


class DownloadBot:
    """Download bot"""

    def __init__(self):
        self.bot = None
        self.bot_media_client = None
        self.client = None
        self.add_download_task: Callable = None
        self.download_chat_task: Callable = None
        self.app = None
        self.listen_forward_chat: dict = {}
        self.config: dict = {}
        self._yaml = yaml.YAML()
        self.config_path = os.path.join(os.path.abspath("."), "bot.yaml")
        self.download_command: dict = {}
        self.filter = Filter()
        self.bot_info = None
        self.task_node: dict = {}
        self.is_running = True
        self.allowed_user_ids: List[Union[int, str]] = []
        self.owner_id = None

        meta = MetaData(datetime(2022, 8, 5, 14, 35, 12), 0, "", 0, 0, 0, "", 0)
        self.filter.set_meta_data(meta)

        self.download_filter: List[str] = []
        self.task_id: int = 0
        self.reply_task = None
        self.poller = None
        self._poller_task = None
        self.finish_download_task: Callable = None
        self.link_resolution_lock = asyncio.Lock()
        self.last_successful_link_resolution = None
        self.link_task_submit = None
        self.link_task_service = None
        self.link_task_stop = None
        self.runtime_owner = None
        self._listen_handler = None

    def _bind_handler(self, handler, *, control=False):
        """Scope legacy handlers to this account and fence business ingress."""
        @functools.wraps(handler)
        async def bound(client, message):
            if not self.is_running:
                return
            owner = self.runtime_owner
            if owner and not control and not owner._accepts_work(owner._generation):
                if client is self.bot:
                    await client.send_message(message.chat.id, "账号正在恢复，请稍后再提交。")
                return
            token = _bot_context.set(self)
            try:
                await handler(client, message)
            finally:
                _bot_context.reset(token)
        return bound

    def set_trusted_users(self, user_ids, persist=True):
        """Save account authorization and replace the live gateway allowlist."""
        user_ids = parse_user_ids(user_ids)
        if persist:
            path = self.app._resolve_path(self.app.config_file)
            with open(path, encoding="utf-8") as stream:
                config = self._yaml.load(stream) or {}
            config["allowed_user_ids"] = user_ids
            with open(path, "w", encoding="utf-8") as stream:
                self._yaml.dump(config, stream)
        self.app.config["allowed_user_ids"] = user_ids
        self.app.allowed_user_ids = yaml.comments.CommentedSeq(user_ids)
        self.allowed_user_ids = list(user_ids)
        if self.owner_id is not None and self.owner_id not in self.allowed_user_ids:
            self.allowed_user_ids.append(self.owner_id)
        if self.poller:
            self.poller.allowed_user_ids = {str(uid) for uid in self.allowed_user_ids}

    async def handle_trust_command(self, client, message):
        """Only the logged-in account owner may delegate access to this bot."""
        chat_id = _reply_chat_id(message)
        if self.owner_id is None or message.from_user.id != self.owner_id:
            await client.send_message(chat_id, "仅账号本人可管理信任用户。")
            return
        args = message.text.strip().split()
        command = args[0].split("@")[0].lower()
        if command == "/trusted":
            ids = [uid for uid in self.allowed_user_ids if uid != self.owner_id]
            text = (
                "信任用户：\n" + "\n".join(str(uid) for uid in ids) if ids else "暂无额外信任用户。"
            )
            await client.send_message(chat_id, text)
            return
        try:
            ids = parse_user_ids(args[1:])
            if len(ids) != 1:
                raise ValueError("用法：/trust 用户ID 或 /untrust 用户ID")
            target = ids[0]
            if target == self.owner_id:
                raise ValueError("账号本人始终拥有访问权限，无需添加或移除。")
            trusted = [uid for uid in self.allowed_user_ids if uid != self.owner_id]
            if command == "/trust":
                trusted.append(target)
            else:
                trusted = [uid for uid in trusted if uid != target]
            self.set_trusted_users(trusted)
        except ValueError as error:
            await client.send_message(chat_id, str(error))
            return
        except OSError:
            logger.exception("Failed to persist trusted users")
            await client.send_message(chat_id, "保存信任列表失败，请检查配置文件权限。")
            return
        action = "已信任" if command == "/trust" else "已取消信任"
        await client.send_message(chat_id, f"{action} {target}，立即生效。")

    async def handle_link_task(self, client, message):
        """Bound per-account handler; never use the module-global Bot for links."""
        args = message.text.strip().split()
        command = args[0].split("@")[0].lower()
        service = self.link_task_service
        if not self.link_task_submit:
            return await download_from_link(client, message)
        submit = self.link_task_submit
        message_id = getattr(message, "id", None)
        if isinstance(message_id, int):
            submit = functools.partial(
                submit,
                idempotency_key="bot:%s:%s" % (_reply_chat_id(message), message_id),
            )
        result = None
        if command == "/link_tasks":
            labels = {
                "completed": "已完成",
                "failed": "失败",
                "paused": "已暂停",
                "running": "执行中",
                "scanning": "扫描中",
                "waiting": "等待中",
            }
            lines = [
                "%s %s 成功:%s 跳过:%s 失败:%s%s"
                % (
                    r["task_id"],
                    labels.get(r["status"], r["status"]),
                    r["downloaded"] + r["forwarded"],
                    r["skipped"],
                    r["failed"],
                    " " + r["last_reason"] if r["last_reason"] else "",
                )
                for r in service.snapshot()[:10]
            ]
            await client.send_message(
                _reply_chat_id(message), "\n".join(lines) or "暂无链接任务。"
            )
            return
        if command in ("/resume_link", "/stop_link"):
            try:
                task_id = int(args[1])
                result = (
                    await service.resume(task_id)
                    if command == "/resume_link"
                    else self.link_task_stop(task_id)
                )
            except (IndexError, ValueError):
                result = {"ok": False, "error": "请提供正确的任务 ID。"}
        else:
            try:
                if command.startswith(("https://", "http://")):
                    if len(args) != 1:
                        raise ValueError("one link per message")
                    result = await submit(args[0])
                elif command == "/download_link":
                    result = await submit(args[1], args[2] if len(args) > 2 else "auto")
                elif command == "/forward_link":
                    result = await submit(
                        args[1], args[3] if len(args) > 3 else "auto", args[2]
                    )
                elif command in ("/download", "/forward"):
                    location = extract_info_from_link(args[1])
                    if not (location.topic_id or location.comment_id):
                        handler = (
                            download_from_bot
                            if command == "/download"
                            else forward_messages
                        )
                        return await handler(client, message)
                    scope = "comments" if location.comment_id else "topic"
                    if command == "/download":
                        parts = message.text.split(maxsplit=4)
                        result = await submit(
                            parts[1],
                            scope,
                            start_id=int(parts[2]),
                            end_id=int(parts[3]),
                            filter_str=parts[4] if len(parts) > 4 else "",
                        )
                    else:
                        parts = message.text.split(maxsplit=5)
                        result = await submit(
                            parts[1],
                            scope,
                            parts[2],
                            int(parts[3]),
                            int(parts[4]),
                            parts[5] if len(parts) > 5 else "",
                        )
            except (IndexError, ValueError):
                result = {
                    "ok": False,
                    "error": "用法：/download_link 链接 [auto|message|album|comments|topic]；/forward_link 链接 目标 [范围]",
                }
        if not result:
            return
        if not result.get("ok"):
            await client.send_message(
                _reply_chat_id(message), result.get("error", "任务创建失败。")
            )
            return
        task_id = result["task_id"]
        if command == "/stop_link":
            await client.send_message(_reply_chat_id(message), f"任务 {task_id} 已请求停止。")
            return
        # Link jobs live in LinkTaskService, outside the legacy node updater.
        # Observe the existing snapshot and edit a single standard status reply.
        task = service.running.get(task_id)
        text = self.build_link_status_message(task_id)
        reply = await client.send_message(
            _reply_chat_id(message),
            text,
            reply_to_message_id=getattr(message, "id", None),
            parse_mode=pyrogram.enums.ParseMode.MARKDOWN,
        )
        while True:
            if task and not task.done():
                await asyncio.wait({task}, timeout=3)
            final = not task or task.done()
            updated = self.build_link_status_message(task_id)
            if updated != text:
                try:
                    await client.edit_message_text(
                        chat_id=_reply_chat_id(message),
                        message_id=reply.id,
                        text=updated,
                        parse_mode=pyrogram.enums.ParseMode.MARKDOWN,
                    )
                    text = updated
                except Exception as error:
                    logger.warning(
                        "Link progress update failed task_id={} error_type={}",
                        task_id,
                        type(error).__name__,
                    )
                    if final:
                        await client.send_message(
                            _reply_chat_id(message),
                            updated,
                            parse_mode=pyrogram.enums.ParseMode.MARKDOWN,
                        )
            if final:
                break
        self.last_successful_direct_media_resolution = None

    def build_link_status_message(self, task_id):
        """Render durable job counters with the existing Bot status formatter."""
        summary = next(
            (
                row
                for row in self.link_task_service.snapshot()
                if row["task_id"] == task_id
            ),
            {},
        )
        forward = summary.get("type") == "Forward"
        node = TaskNode(
            chat_id=int(summary.get("chat_id", 0)),
            task_id=task_id,
            upload_telegram_chat_id=1 if forward else None,
        )
        node.total_download_byte = summary.get("downloaded_bytes", 0)
        node.total_download_task = 0 if forward else summary.get("total", 0)
        node.success_download_task = summary.get("downloaded", 0)
        node.failed_download_task = 0 if forward else summary.get("failed", 0)
        node.skip_download_task = 0 if forward else summary.get("skipped", 0)
        if forward:
            node.total_forward_task = summary.get("total", 0)
            node.success_forward_task = summary.get("forwarded", 0)
            node.failed_forward_task = summary.get("failed", 0)
            node.skip_forward_task = summary.get("skipped", 0)
        text = build_bot_status_message(node)
        state = {
            "waiting": "等待中",
            "scanning": "扫描中",
            "paused": "已暂停",
            "failed": "失败",
        }.get(summary.get("status"))
        if state:
            reason = str(summary.get("last_reason", "")).replace("`", "'")[:500]
            text = text[:-1] + f"\n状态：{state} {reason}\n`"
        return text

    def gen_task_id(self) -> int:
        """Gen task id"""
        self.task_id += 1
        return self.task_id

    def add_task_node(self, node: TaskNode):
        """Add task node"""
        self.task_node[node.task_id] = node

    def remove_task_node(self, task_id: int):
        """Remove task node"""
        self.task_node.pop(task_id, None)

    def stop_task(self, task_id: str):
        """Stop task"""
        if task_id == "all":
            for value in self.task_node.values():
                value.stop_transmission()
        else:
            try:
                task = self.task_node.get(int(task_id))
                if task:
                    task.stop_transmission()
            except Exception:
                return

    async def _maintain_reply_updates(self):
        for attempt in range(3):
            try:
                await self.update_reply_message()
                return
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.error(
                    "Status updater failed error_type={}", type(error).__name__
                )
                if not self.is_running:
                    return
                await asyncio.sleep(2**attempt)

    async def update_reply_message(self):
        """Update reply message"""
        while self.is_running:
            finished = []
            for key, value in self.task_node.copy().items():
                if value.is_finish() and (
                    value.is_running or value.is_stop_transmission
                ):
                    value.is_running = False
                    self.remove_task_node(key)
                    if self.finish_download_task:
                        self.finish_download_task(key)
                    finished.append((key, value))
            for key, value in finished + list(self.task_node.copy().items()):
                if value.is_running or (key, value) in finished:
                    try:
                        await run_with_timeout(
                            report_bot_status(
                                self.bot, value, immediate_reply=not value.is_running
                            ),
                            self.app.notification_timeout,
                            pending=self.app.unresponsive_operations,
                        )
                    except Exception as error:
                        logger.warning(
                            "Status notification failed task={} error_type={}",
                            key,
                            type(error).__name__,
                        )
            await asyncio.sleep(3)

    def assign_config(self, _config: dict):
        """assign config from str.

        Parameters
        ----------
        _config: dict
            application config dict

        Returns
        -------
        bool
        """

        self.download_filter = _config.get("download_filter", self.download_filter)

        return True

    def update_config(self):
        """Update config from str."""
        self.config["download_filter"] = self.download_filter

        with open("d", "w", encoding="utf-8") as yaml_file:
            self._yaml.dump(self.config, yaml_file)

    async def start(
        self,
        app: Application,
        client: pyrogram.Client,
        add_download_task: Callable,
        download_chat_task: Callable,
        finish_download_task: Callable = None,
    ):
        """Start bot"""
        self.poller = TelegramGateway(
            bot_token=app.bot_token,
            allowed_user_ids=[],
            loop=app.loop,
            proxy=app.bot_api_proxy,
            notification_timeout=app.notification_timeout,
        )
        await self.poller.initialize()
        self.bot = TelegramBotClientAdapter(self.poller)
        self.bot.loop = getattr(app, "loop", None)
        self.poller.bot_client = self.bot
        # 命令列表
        commands = [
            {"command": "trust", "description": "信任用户 ID（仅账号本人）"},
            {"command": "untrust", "description": "取消信任用户 ID（仅账号本人）"},
            {"command": "trusted", "description": "查看信任用户（仅账号本人）"},
            {"command": "help", "description": _t("Help")},
            {"command": "download_link", "description": "下载消息、相册、话题或全部评论"},
            {"command": "forward_link", "description": "转发指定链接的媒体"},
            {"command": "link_tasks", "description": "查看链接任务状态"},
            {"command": "resume_link", "description": "恢复暂停或失败的链接任务"},
            {"command": "stop_link", "description": "停止链接任务"},
            {
                "command": "get_info",
                "description": _t("Get group and user info from message link"),
            },
            {
                "command": "download",
                "description": _t(
                    "To download the video, use the method to directly enter /download to view"
                ),
            },
            {
                "command": "forward",
                "description": _t(
                    "Forward video, use the method to directly enter /forward to view"
                ),
            },
            {
                "command": "listen_forward",
                "description": _t(
                    "Listen forward, use the method to directly enter /listen_forward to view"
                ),
            },
            {
                "command": "add_filter",
                "description": _t(
                    "Add download filter, use the method to directly enter /add_filter to view"
                ),
            },
            {"command": "set_language", "description": _t("Set language")},
            {"command": "stop", "description": _t("Stop bot download or forward")},
            {
                "command": "cleanup",
                "description": _t(
                    "Toggle delete downloaded files after forward/upload, use /cleanup on|off"
                ),
            },
            {"command": "forward_clean", "description": "Clean forward folders"},
            {
                "command": "forward_limit",
                "description": "Set forward folder size limit",
            },
        ]

        self.app = app
        self.client = client
        self.add_download_task = add_download_task
        self.download_chat_task = download_chat_task
        self.finish_download_task = finish_download_task

        # load config
        if os.path.exists(self.config_path):
            with open(self.config_path, encoding="utf-8") as f:
                config = self._yaml.load(f.read())
                if config:
                    self.config = config
                    self.assign_config(self.config)

        # Get bot info via Bot API HTTP (no MTProto connection)
        self.bot_info = await self.bot.get_me()
        logger.info(f"Bot info: @{self.bot_info.username} (id={self.bot_info.id})")

        # The Bot API receives updates, while this separate MTProto session
        # reads the exact message copy in the Bot's private chat. It must not
        # receive updates itself, otherwise it can interfere with long polling.
        try:
            self.bot_media_client = pyrogram.Client(
                app.application_name + "_bot_media",
                api_hash=app.api_hash,
                api_id=app.api_id,
                bot_token=app.bot_token,
                workdir=app.session_file_path,
                proxy=app.proxy,
                no_updates=True,
                skip_updates=True,
            )
            await self.bot_media_client.start()
            media_me = await self.bot_media_client.get_me()
            if media_me.id != self.bot_info.id:
                raise RuntimeError("Bot MTProto identity does not match Bot API")
            logger.info("Bot MTProto media client connected id={}", media_me.id)
        except Exception as err:
            logger.warning(
                "Bot MTProto media client unavailable error_type={}",
                type(err).__name__,
            )
            if self.bot_media_client:
                try:
                    await self.bot_media_client.stop()
                except Exception:
                    raise
            self.bot_media_client = None

        for allowed_user_id in self.app.allowed_user_ids:
            try:
                if str(allowed_user_id).isdigit() and int(allowed_user_id) > 0:
                    self.allowed_user_ids.append(int(allowed_user_id))
                else:
                    chat = await self.client.get_chat(allowed_user_id)
                    self.allowed_user_ids.append(chat.id)
            except Exception as e:
                logger.warning(f"set allowed_user_ids error: {e}")

        admin = await self.client.get_me()
        self.owner_id = admin.id
        self.allowed_user_ids.append(admin.id)

        await self.bot.set_bot_commands(commands)

        # Listen for forwarded messages on the USER client (not the bot)
        self._listen_handler = MessageHandler(self._bind_handler(listen_forward_msg))
        self.client.add_handler(self._listen_handler)

        try:
            await send_help_str(self.bot, admin.id)
        except Exception as e:
            logger.warning(f"Failed to send welcome message: {e}")

        self.reply_task = self.app.loop.create_task(self._maintain_reply_updates())

        self.poller.allowed_user_ids = {
            str(user_id) for user_id in self.allowed_user_ids
        }
        self.poller.set_handlers(
            command_handlers={
                "trust": self.handle_trust_command,
                "untrust": self.handle_trust_command,
                "trusted": self.handle_trust_command,
                "download": self.handle_link_task,
                "forward": self.handle_link_task,
                "download_link": self.handle_link_task,
                "forward_link": self.handle_link_task,
                "link_tasks": self.handle_link_task,
                "resume_link": self.handle_link_task,
                "stop_link": self.handle_link_task,
                "forward_to_comments": forward_to_comments,
                "listen_forward": set_listen_forward_msg,
                "help": help_command,
                "start": help_command,
                "get_info": get_info,
                "set_language": set_language,
                "add_filter": add_filter,
                "cleanup": toggle_cleanup,
                "stop": stop,
            },
            regex_handlers=[
                (r"^https?://(?:t\.me|telegram\.me)/", self.handle_link_task),
                (r"^/forward[-_]clean(?:@\w+)?(\s|$)", forward_clean),
                (r"^/forward[-_]limit(?:@\w+)?(\s|$)", set_forward_limit),
            ],
            media_handler=download_forward_media,
            callback_handler=on_query_handler,
        )
        controls = {"trust", "untrust", "trusted", "help", "start", "stop",
                    "stop_link", "link_tasks"}
        self.poller._command_handlers = {
            name: self._bind_handler(handler, control=name in controls)
            for name, handler in self.poller._command_handlers.items()
        }
        self.poller._regex_handlers = [
            (pattern, self._bind_handler(handler))
            for pattern, handler in self.poller._regex_handlers
        ]
        self.poller._media_handler = self._bind_handler(self.poller._media_handler)
        self.poller._callback_handler = self._bind_handler(self.poller._callback_handler, control=True)
        await self.poller.start()


_bot = DownloadBot()
_bot_context = ContextVar("download_bot_context", default=None)


def _current_bot():
    return _bot_context.get() or _bot


async def start_download_bot(
    app: Application,
    client: pyrogram.Client,
    add_download_task: Callable,
    download_chat_task: Callable,
):
    """Start download bot"""
    await _bot.start(app, client, add_download_task, download_chat_task)


async def stop_download_bot():
    """Stop download bot"""
    _bot.update_config()
    _bot.is_running = False
    if _bot.reply_task:
        _bot.reply_task.cancel()
    _bot.stop_task("all")
    if hasattr(_bot, "poller") and _bot.poller:
        await _bot.poller.stop()
    if hasattr(_bot, "_poller_task") and _bot._poller_task:
        _bot._poller_task.cancel()
    if hasattr(_bot, "bot_media_client") and _bot.bot_media_client:
        try:
            await _bot.bot_media_client.stop()
        except Exception as e:
            logger.warning(f"Stop bot media client failed: {e}")
    if _bot.bot:
        await _bot.bot.stop()


async def send_help_str(client: pyrogram.Client, chat_id):
    """
    Sends a help string to the specified chat ID using the provided client.

    Parameters:
        client (pyrogram.Client): The Pyrogram client used to send the message.
        chat_id: The ID of the chat to which the message will be sent.

    Returns:
        str: The help string that was sent.

    Note:
        The help string includes information about the LD Telegram Downloader bot,
        its version, and the available commands.
    """

    latest_release_str = ""
    # try:
    #     latest_release = get_latest_release(_current_bot().app.proxy)

    #     latest_release_str = (
    #         f"{_t('New Version')}: [{latest_release['name']}]({latest_release['html_url']})\an"
    #         if latest_release
    #         else ""
    #     )
    # except Exception:
    #     latest_release_str = ""

    msg = (
        f"`\n🤖 {_t('ld_tg_downloader')}\n"
        f"🌐 {_t('Version')}: {utils.__version__}`\n"
        f"{latest_release_str}\n"
        f"{_t('Available commands:')}\n"
        f"/help - {_t('Show available commands')}\n"
        "/trust 用户ID - 添加信任用户（仅账号本人）\n"
        "/untrust 用户ID - 取消信任用户（仅账号本人）\n"
        "/trusted - 查看信任用户（仅账号本人）\n"
        f"/get_info - {_t('Get group and user info from message link')}\n"
        f"/download - {_t('Download messages')}\n"
        f"/forward - {_t('Forward messages')}\n"
        "/download_link 链接 [auto|message|album|comments|topic] - 链接下载\n"
        "/forward_link 链接 目标 [范围] - 链接转发，收藏夹目标填 me\n"
        "/link_tasks - 查看链接任务\n"
        "/stop_link ID / /resume_link ID - 停止或恢复链接任务\n"
        f"/listen_forward - {_t('Listen for forwarded messages')}\n"
        f"/forward_to_comments - {_t('Forward a specific media to a comment section')}\n"
        f"/set_language - {_t('Set language')}\n"
        f"/cleanup on|off - {_t('Delete downloaded files after forward/upload')}\n"
        f"/forward-clean - Clean forward folders\n"
        f"/forward-limit SIZE|off - Set forward folder size limit\n"
        f"/stop - {_t('Stop bot download or forward')}\n\n"
        f"{_t('**Note**: 1 means the start of the entire chat')},"
        f"{_t('0 means the end of the entire chat')}\n"
        f"`[` `]` {_t('means optional, not required')}\n"
    )

    await client.send_message(chat_id, msg)


async def help_command(client: pyrogram.Client, message: pyrogram.types.Message):
    """
    Sends a message with the available commands and their usage.

    Parameters:
        client (pyrogram.Client): The client instance.
        message (pyrogram.types.Message): The message object.

    Returns:
        None
    """

    await send_help_str(client, message.chat.id)


async def set_language(client: pyrogram.Client, message: pyrogram.types.Message):
    """
    Set the language of the bot.

    Parameters:
        client (pyrogram.Client): The pyrogram client.
        message (pyrogram.types.Message): The message containing the command.

    Returns:
        None
    """

    if len(message.text.split()) != 2:
        await client.send_message(
            message.from_user.id,
            _t("Invalid command format. Please use /set_language en/ru/zh/ua"),
        )
        return

    language = message.text.split()[1]

    try:
        language = Language[language.upper()]
        _current_bot().app.set_language(language)
        await client.send_message(
            message.from_user.id, f"{_t('Language set to')} {language.name}"
        )
    except KeyError:
        await client.send_message(
            message.from_user.id,
            _t("Invalid command format. Please use /set_language en/ru/zh/ua"),
        )


async def toggle_cleanup(client: pyrogram.Client, message: pyrogram.types.Message):
    """切换转发后是否删除本地文件"""
    args = message.text.split()
    if len(args) != 2 or args[1].lower() not in ["on", "off"]:
        await client.send_message(
            message.from_user.id,
            _t("Invalid command format. Please use /cleanup on|off"),
        )
        return

    enabled = args[1].lower() == "on"
    _current_bot().app.after_upload_telegram_delete = enabled
    _current_bot().app.config["after_upload_telegram_delete"] = enabled
    await client.send_message(
        message.from_user.id,
        _t("Cleanup after upload is turned on")
        if enabled
        else _t("Cleanup after upload is turned off"),
    )


async def forward_clean(client: pyrogram.Client, message: pyrogram.types.Message):
    """清理 forward 与 forward/temp"""
    forward_root = _current_bot().app.forward_save_path
    forward_temp = _current_bot().app.forward_temp_path
    os.makedirs(forward_root, exist_ok=True)
    freed = clear_dir_contents(forward_root)
    os.makedirs(forward_temp, exist_ok=True)
    await client.send_message(
        message.from_user.id,
        f"forward 清理完成，释放 {format_byte(freed)}",
    )


async def set_forward_limit(client: pyrogram.Client, message: pyrogram.types.Message):
    """设置 forward 目录容量上限"""
    args = message.text.split()
    if len(args) != 2:
        await client.send_message(
            message.from_user.id,
            "参数错误，请使用 /forward-limit SIZE|off，例如 /forward-limit 20GB",
        )
        return

    value = args[1].lower()
    if value in ("off", "0", "disable", "none"):
        _current_bot().app.forward_max_size = 0
        _current_bot().app.config["forward_max_size"] = 0
        await client.send_message(message.from_user.id, "已关闭 forward 容量上限")
        return

    size_bytes = parse_size_to_bytes(args[1])
    if not size_bytes or size_bytes <= 0:
        await client.send_message(
            message.from_user.id,
            "参数错误，请使用 /forward-limit SIZE|off，例如 /forward-limit 20GB",
        )
        return

    _current_bot().app.forward_max_size = size_bytes
    _current_bot().app.config["forward_max_size"] = size_bytes

    os.makedirs(_current_bot().app.forward_save_path, exist_ok=True)
    total_size = get_dir_size(_current_bot().app.forward_save_path)
    freed = 0
    if total_size >= size_bytes:
        freed = cleanup_dir_by_freeing(
            _current_bot().app.forward_save_path, int(size_bytes * 0.3)
        )

    await client.send_message(
        message.from_user.id,
        (
            f"forward 上限已设置为 {format_byte(size_bytes)}，"
            f"当前占用 {format_byte(total_size)}，"
            f"本次清理 {format_byte(freed)}"
        ),
    )


async def get_info(client: pyrogram.Client, message: pyrogram.types.Message):
    """
    Async function that retrieves information from a group message link.
    """

    msg = _t("Invalid command format. Please use /get_info group_message_link")

    args = message.text.split()
    if len(args) != 2:
        await client.send_message(
            message.from_user.id,
            msg,
        )
        return

    chat_id, message_id, _ = await parse_link(_current_bot().client, args[1])

    entity = None
    if chat_id:
        entity = await _current_bot().client.get_chat(chat_id)

    if entity:
        if message_id:
            _message = await retry(
                _current_bot().client.get_messages,
                kwargs={"chat_id": chat_id, "message_ids": message_id},
            )
            if _message:
                meta_data = MetaData()
                set_meta_data(meta_data, _message)
                msg = (
                    f"`\n"
                    f"{_t('Group/Channel')}\n"
                    f"├─ {_t('id')}: {entity.id}\n"
                    f"├─ {_t('first name')}: {entity.first_name}\n"
                    f"├─ {_t('last name')}: {entity.last_name}\n"
                    f"└─ {_t('name')}: {entity.username}\n"
                    f"{_t('Message')}\n"
                )

                for key, value in meta_data.data().items():
                    if key == "send_name":
                        msg += f"└─ {key}: {value or None}\n"
                    else:
                        msg += f"├─ {key}: {value or None}\n"

                msg += "`"
    await client.send_message(
        message.from_user.id,
        msg,
    )


async def add_filter(client: pyrogram.Client, message: pyrogram.types.Message):
    """
    Set the download filter of the bot.

    Parameters:
        client (pyrogram.Client): The pyrogram client.
        message (pyrogram.types.Message): The message containing the command.

    Returns:
        None
    """

    args = message.text.split(maxsplit=1)
    if len(args) != 2:
        await client.send_message(
            message.from_user.id,
            _t("Invalid command format. Please use /add_filter your filter"),
        )
        return

    filter_str = replace_date_time(args[1])
    res, err = _current_bot().filter.check_filter(filter_str)
    if res:
        _current_bot().app.down = args[1]
        await client.send_message(
            message.from_user.id, f"{_t('Add download filter')} : {args[1]}"
        )
    else:
        await client.send_message(
            message.from_user.id, f"{err}\n{_t('Check error, please add again!')}"
        )
    return


async def direct_download(
    download_bot: DownloadBot,
    chat_id: Union[str, int],
    message: pyrogram.types.Message,
    download_message: pyrogram.types.Message,
    client: pyrogram.Client = None,
):
    """Enqueue a direct download without making status notifications critical."""

    # Bot API message IDs are scoped to the bot dialog. The Bot MTProto session
    # sees that exact dialog and is therefore the authoritative media reader.
    if isinstance(download_message, BotApiMessage):
        bot_message = download_message
        logger.info(
            "Direct Bot media resolving message_id={} media_type={}",
            download_message.id,
            getattr(getattr(download_message, "media", None), "value", "unknown"),
        )
        direct_media_client = download_bot.bot_media_client
        download_message = None
        if direct_media_client:
            try:
                download_message = await _resolve_with_retry(
                    lambda: direct_media_client.get_messages(
                        chat_id=bot_message.chat.id, message_ids=bot_message.id
                    ),
                    "读取 Bot 媒体",
                )
                if (
                    download_message
                    and not getattr(download_message, "empty", False)
                    and getattr(download_message, "media", None)
                ):
                    chat_id = bot_message.chat.id
                    client = direct_media_client
                    download_bot.last_successful_direct_media_resolution = (
                        datetime.utcnow().isoformat() + "Z"
                    )
                    logger.info(
                        "Bot MTProto media resolved message_id={} chat_id={}",
                        bot_message.id,
                        chat_id,
                    )
            except Exception as err:
                logger.warning(
                    "Bot MTProto media resolution failed message_id={} error_type={}",
                    message.id,
                    type(err).__name__,
                )

        # A channel origin is a valid secondary source only when the Bot's own
        # message copy cannot be retrieved.
        if (
            not download_message
            or getattr(download_message, "empty", False)
            or not getattr(download_message, "media", None)
        ):
            origin = _forward_origin_source(bot_message)
            if origin and download_bot.client:
                origin_chat_id, origin_message_id = origin
                logger.info(
                    "Direct Bot media falling back to forward origin chat_id={} message_id={}",
                    origin_chat_id,
                    origin_message_id,
                )
                try:
                    download_message = await _resolve_with_retry(
                        lambda: download_bot.client.get_messages(
                            chat_id=origin_chat_id, message_ids=origin_message_id
                        ),
                        "读取转发源消息",
                    )
                    chat_id = origin_chat_id
                    client = download_bot.client
                except Exception as err:
                    logger.warning(
                        "Forward origin resolution failed message_id={} error_type={}",
                        message.id,
                        type(err).__name__,
                    )

        if (
            not download_message
            or getattr(download_message, "empty", False)
            or not getattr(download_message, "media", None)
        ):
            logger.warning(
                "Direct Bot media unavailable after resolution message_id={}",
                message.id,
            )
            failure_text = (
                "Bot 媒体读取失败。请稍后重试。"
                if not direct_media_client
                else "无法读取 Bot 媒体副本或转发源消息。"
            )
            await download_bot.bot.send_message(
                _reply_chat_id(message),
                failure_text,
                reply_to_message_id=message.id,
            )
            return False

    node = TaskNode(
        chat_id=chat_id,
        from_user_id=message.from_user.id,
        limit=1,
        bot=download_bot.bot,
        task_id=_current_bot().gen_task_id(),
    )
    node.source_type = "direct_message"
    node.reply_chat_id = _reply_chat_id(message)

    download_client = client
    if not (
        download_client
        and hasattr(download_client, "get_messages")
        and hasattr(download_client, "download_media")
    ):
        download_client = download_bot.client

    if not download_client:
        logger.error(
            "No MTProto media client available for direct download, chat_id={}",
            chat_id,
        )
        await download_bot.bot.send_message(
            node.reply_chat_id,
            "下载账号当前不可用，请稍后重试。",
            reply_to_message_id=message.id,
        )
        return False

    node.client = download_client
    _current_bot().add_task_node(node)

    enqueue_ok = await _current_bot().add_download_task(
        download_message,
        node,
    )
    if not enqueue_ok:
        _current_bot().remove_task_node(node.task_id)
        await download_bot.bot.send_message(
            node.reply_chat_id,
            f"Direct download enqueue failed. task id: {node.task_id}",
            reply_to_message_id=message.id,
        )
        return False

    logger.info(
        "Direct Bot media enqueued task_id={} source_message_id={}",
        node.task_id,
        download_message.id,
    )

    # The worker can now process this node. A Bot API notification failure must
    # not reclassify the already-enqueued download as a source-link failure.
    node.is_running = True
    replay_message = build_bot_status_message(node)
    try:
        last_reply_message = await download_bot.bot.send_message(
            node.reply_chat_id,
            replay_message,
            reply_to_message_id=message.id,
            parse_mode=pyrogram.enums.ParseMode.MARKDOWN,
        )
        node.reply_message_id = last_reply_message.id
        node.reply_message = replay_message
        node.last_edit_msg = replay_message
    except Exception as err:
        logger.warning(
            "Bot notification failed after enqueue task_id={} error_type={}",
            node.task_id,
            type(err).__name__,
        )
        return True

    await report_bot_status(download_bot.bot, node, immediate_reply=True)
    return True


async def download_forward_media(
    client: pyrogram.Client, message: pyrogram.types.Message
):
    """
    Downloads the media from a forwarded message.

    Parameters:
        client (pyrogram.Client): The client instance.
        message (pyrogram.types.Message): The message object.

    Returns:
        None
    """

    if message.media and getattr(message, message.media.value):
        await direct_download(_current_bot(), message.from_user.id, message, message, client)
        return

    await client.send_message(
        message.from_user.id,
        f"1. {_t('Direct download, directly forward the message to your robot')}\n\n",
        parse_mode=pyrogram.enums.ParseMode.HTML,
    )


def _reply_chat_id(message) -> int:
    """Keep bot replies in the chat that submitted the link."""
    chat = getattr(message, "chat", None)
    chat_id = getattr(chat, "id", None)
    return chat_id if isinstance(chat_id, (int, str)) else message.from_user.id


def _forward_origin_source(message: BotApiMessage):
    """Return the original chat/message pair carried by a forwarded Bot update."""
    raw = getattr(message, "_message", {})
    origin = raw.get("forward_origin") or {}
    chat = origin.get("chat") or origin.get("sender_chat")
    message_id = origin.get("message_id")

    # Bot API versions before forward_origin used these two top-level fields.
    if not chat:
        chat = raw.get("forward_from_chat")
    if not message_id:
        message_id = raw.get("forward_from_message_id")

    chat_id = chat.get("id") if isinstance(chat, dict) else None
    try:
        return int(chat_id), int(message_id)
    except (TypeError, ValueError):
        return None


async def _ensure_link_client() -> bool:
    """Reconnect the shared source client only when it is safe to do so."""
    source_client = _current_bot().client
    owner = _current_bot().runtime_owner
    if owner:
        return owner._accepts_work(owner._generation) and bool(source_client.is_connected)
    if getattr(source_client, "is_connected", True):
        return True

    async with _current_bot().link_resolution_lock:
        if getattr(source_client, "is_connected", True):
            return True
        if any(getattr(node, "is_running", False) for node in _current_bot().task_node.values()):
            return False
        reconnect = getattr(source_client, "restart", None) or getattr(
            source_client, "start", None
        )
        if reconnect is None:
            return False
        try:
            await asyncio.wait_for(reconnect(), timeout=LINK_RESOLUTION_TIMEOUT)
        except Exception as err:
            logger.warning(
                "Unable to reconnect source Telegram client error_type={}",
                type(err).__name__,
            )
            return False
        return bool(getattr(source_client, "is_connected", True))


async def _resolve_with_retry(operation, operation_name: str):
    """Bound source lookups so a broken MTProto socket cannot hang a link task."""
    attempts = len(LINK_RETRY_DELAYS) + 1
    for attempt in range(attempts):
        try:
            return await asyncio.wait_for(operation(), timeout=LINK_RESOLUTION_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            if attempt == attempts - 1:
                raise RuntimeError(f"{operation_name}: {err}") from err
            delay = LINK_RETRY_DELAYS[attempt]
            logger.warning(
                "{} failed on attempt {}/{}, retrying in {}s: {}",
                operation_name,
                attempt + 1,
                attempts,
                delay,
                err,
            )
            await asyncio.sleep(delay)


async def download_from_link(client: pyrogram.Client, message: pyrogram.types.Message):
    """
    Downloads a single message from a Telegram link.

    Parameters:
        client (pyrogram.Client): The pyrogram client.
        message (pyrogram.types.Message): The message containing the Telegram link.

    Returns:
        None
    """

    if not message.text:
        return

    msg = (
        f"1. {_t('Directly download a single message')}\n"
        "<i>https://t.me/12000000/1</i>\n\n"
    )

    text = message.text.strip().split()
    if len(text) != 1:
        await client.send_message(
            _reply_chat_id(message), msg, parse_mode=pyrogram.enums.ParseMode.HTML
        )
        return

    source_url = text[0]
    if not source_url.startswith(("https://t.me/", "http://t.me/")):
        return

    link = extract_info_from_link(source_url)
    if not link.group_id or not (link.post_id or link.comment_id):
        await client.send_message(
            _reply_chat_id(message),
            "链接格式无效。请发送单条消息链接，例如 https://t.me/channel/123 。",
            reply_to_message_id=message.id,
        )
        return

    reply_chat_id = _reply_chat_id(message)
    await client.send_message(
        reply_chat_id,
        "正在解析链接并创建下载任务...",
        reply_to_message_id=message.id,
    )

    if not await _ensure_link_client():
        await client.send_message(
            reply_chat_id,
            "下载账号当前未连接，且存在运行中的任务；请稍后重试。",
            reply_to_message_id=message.id,
        )
        return

    try:
        async with _current_bot().link_resolution_lock:
            chat_id, message_id, _ = await _resolve_with_retry(
                lambda: parse_link(_current_bot().client, source_url), "解析链接"
            )
            if not chat_id or not message_id:
                raise RuntimeError("链接没有可下载的消息编号")
            entity = await _resolve_with_retry(
                lambda: _current_bot().client.get_chat(chat_id), "访问源频道"
            )
            download_message = await _resolve_with_retry(
                lambda: _current_bot().client.get_messages(
                    chat_id=chat_id, message_ids=message_id
                ),
                "读取源消息",
            )

        if (
            not entity
            or not download_message
            or getattr(download_message, "empty", False)
        ):
            await client.send_message(
                reply_chat_id,
                "无法读取该消息。请确认下载账号已加入私有群组，且链接指向存在的消息。",
                reply_to_message_id=message.id,
            )
            return

    except asyncio.CancelledError:
        raise
    except Exception as err:
        logger.warning(
            "Link download resolution failed error_type={}", type(err).__name__
        )
        await client.send_message(
            reply_chat_id,
            "无法访问链接对应的频道或消息（网络超时、账号未加入群组或链接无效）。请稍后重试。",
            reply_to_message_id=message.id,
        )
        return

    _current_bot().last_successful_link_resolution = datetime.utcnow().isoformat() + "Z"
    try:
        await direct_download(
            _current_bot(), entity.id, message, download_message, client=_current_bot().client
        )
    except asyncio.CancelledError:
        raise
    except Exception as err:
        logger.warning("Link download enqueue failed error_type={}", type(err).__name__)
        await client.send_message(
            reply_chat_id,
            "下载任务入队失败，请稍后重试。",
            reply_to_message_id=message.id,
        )


# pylint: disable = R0912, R0915,R0914


async def download_from_bot(client: pyrogram.Client, message: pyrogram.types.Message):
    """Download from bot"""

    msg = (
        f"{_t('Parameter error, please enter according to the reference format')}:\n\n"
        f"1. {_t('Download all messages of common group')}\n"
        "<i>/download https://t.me/fkdhlg 1 0</i>\n\n"
        f"{_t('The private group (channel) link is a random group message link')}\n\n"
        f"2. {_t('The download starts from the N message to the end of the M message')}. "
        f"{_t('When M is 0, it means the last message. The filter is optional')}\n"
        f"<i>/download https://t.me/12000000 N M [filter]</i>\n\n"
    )

    args = message.text.split(maxsplit=4)
    if not message.text or len(args) < 4:
        await client.send_message(
            message.from_user.id, msg, parse_mode=pyrogram.enums.ParseMode.HTML
        )
        return

    url = args[1]
    try:
        start_offset_id = int(args[2])
        end_offset_id = int(args[3])
    except Exception:
        await client.send_message(
            message.from_user.id, msg, parse_mode=pyrogram.enums.ParseMode.HTML
        )
        return

    limit = 0
    if end_offset_id:
        if end_offset_id < start_offset_id:
            raise ValueError(
                f"end_offset_id < start_offset_id, {end_offset_id} < {start_offset_id}"
            )

        limit = end_offset_id - start_offset_id + 1

    download_filter = args[4] if len(args) > 4 else None

    if download_filter:
        download_filter = replace_date_time(download_filter)
        res, err = _current_bot().filter.check_filter(download_filter)
        if not res:
            await client.send_message(
                message.from_user.id, err, reply_to_message_id=message.id
            )
            return
    try:
        chat_id, _, _ = await parse_link(_current_bot().client, url)
        if chat_id:
            entity = await _current_bot().client.get_chat(chat_id)
        if entity:
            chat_title = entity.title
            reply_message = f"from {chat_title} "
            chat_download_config = ChatDownloadConfig()
            chat_download_config.last_read_message_id = start_offset_id
            chat_download_config.download_filter = download_filter
            reply_message += (
                f"download message id = {start_offset_id} - {end_offset_id} !"
            )
            last_reply_message = await client.send_message(
                message.from_user.id, reply_message, reply_to_message_id=message.id
            )
            node = TaskNode(
                chat_id=entity.id,
                from_user_id=message.from_user.id,
                reply_message_id=last_reply_message.id,
                replay_message=reply_message,
                limit=limit,
                start_offset_id=start_offset_id,
                end_offset_id=end_offset_id,
                bot=_current_bot().bot,
                task_id=_current_bot().gen_task_id(),
            )
            _current_bot().add_task_node(node)
            download_message = await _current_bot().client.get_messages(
                chat_id=entity.id,
                message_ids=start_offset_id,
            )
            if not download_message or getattr(download_message, "empty", False):
                _current_bot().remove_task_node(node.task_id)
                await client.send_message(
                    message.from_user.id,
                    f"/download target message not found. task id: {node.task_id}",
                    reply_to_message_id=message.id,
                )
                return
            enqueue_ok = await _current_bot().add_download_task(download_message, node)
            if not enqueue_ok:
                _current_bot().remove_task_node(node.task_id)
                await client.send_message(
                    message.from_user.id,
                    f"/download enqueue failed. task id: {node.task_id}",
                    reply_to_message_id=message.id,
                )
                return
    except Exception as e:
        await client.send_message(
            message.from_user.id,
            f"{_t('chat input error, please enter the channel or group link')}\n\n"
            f"{_t('Error type')}: {e.__class__}"
            f"{_t('Exception message')}: {e}",
        )
        return


async def get_forward_task_node(
    client: pyrogram.Client,
    message: pyrogram.types.Message,
    task_type: TaskType,
    src_chat_link: str,
    dst_chat_link: str,
    offset_id: int = 0,
    end_offset_id: int = 0,
    download_filter: str = None,
    reply_comment: bool = False,
):
    """Get task node"""
    limit: int = 0

    if end_offset_id:
        if end_offset_id < offset_id:
            await client.send_message(
                message.from_user.id,
                f" end_offset_id({end_offset_id}) < start_offset_id({offset_id}),"
                f" end_offset_id{_t('must be greater than')} offset_id",
            )
            return None

        limit = end_offset_id - offset_id + 1

    src_chat_id, _, _ = await parse_link(_current_bot().client, src_chat_link)
    dst_chat_id, target_msg_id, topic_id = await parse_link(_current_bot().client, dst_chat_link)

    if not src_chat_id or not dst_chat_id:
        logger.info(f"{src_chat_id} {dst_chat_id}")
        await client.send_message(
            message.from_user.id,
            _t("Invalid chat link") + f"{src_chat_id} {dst_chat_id}",
            reply_to_message_id=message.id,
        )
        return None

    try:
        src_chat = await _current_bot().client.get_chat(src_chat_id)
        dst_chat = await _current_bot().client.get_chat(dst_chat_id)
    except Exception as e:
        await client.send_message(
            message.from_user.id,
            f"{_t('Invalid chat link')} {e}",
            reply_to_message_id=message.id,
        )
        logger.exception(f"get chat error: {e}")
        return None

    me = await client.get_me()
    if dst_chat.id == me.id:
        # TODO: when bot receive message judge if download
        await client.send_message(
            message.from_user.id,
            _t("Cannot be forwarded to this bot, will cause an infinite loop"),
            reply_to_message_id=message.id,
        )
        return None

    if download_filter:
        download_filter = replace_date_time(download_filter)
        res, err = _current_bot().filter.check_filter(download_filter)
        if not res:
            await client.send_message(
                message.from_user.id, err, reply_to_message_id=message.id
            )

    last_reply_message = await client.send_message(
        message.from_user.id,
        "Forwarding message, please wait...",
        reply_to_message_id=message.id,
    )

    node = TaskNode(
        chat_id=src_chat.id,
        from_user_id=message.from_user.id,
        upload_telegram_chat_id=dst_chat_id,
        reply_message_id=last_reply_message.id,
        replay_message=last_reply_message.text,
        has_protected_content=src_chat.has_protected_content,
        download_filter=download_filter,
        limit=limit,
        start_offset_id=offset_id,
        end_offset_id=end_offset_id,
        bot=_current_bot().bot,
        task_id=_current_bot().gen_task_id(),
        task_type=task_type,
        topic_id=topic_id,
    )

    if target_msg_id and reply_comment:
        node.reply_to_message = await _current_bot().client.get_discussion_message(
            dst_chat_id, target_msg_id
        )

    _current_bot().add_task_node(node)

    # Always use the user client for uploads since the bot facade
    # (BotApiFacadeClient) cannot upload files via MTProto.
    node.upload_user = _current_bot().client

    return node


# pylint: disable = R0914
async def forward_message_impl(
    client: pyrogram.Client, message: pyrogram.types.Message, reply_comment: bool
):
    """
    Forward message
    """

    async def report_error(client: pyrogram.Client, message: pyrogram.types.Message):
        """Report error"""

        await client.send_message(
            message.from_user.id,
            f"{_t('Invalid command format')}."
            f"{_t('Please use')} "
            "/forward https://t.me/c/src_chat https://t.me/c/dst_chat "
            f"1 400 `[`{_t('Filter')}`]`\n",
        )

    args = message.text.split(maxsplit=5)
    if len(args) < 5:
        await report_error(client, message)
        return

    src_chat_link = args[1]
    dst_chat_link = args[2]

    try:
        offset_id = int(args[3])
        end_offset_id = int(args[4])
    except Exception:
        await report_error(client, message)
        return

    download_filter = args[5] if len(args) > 5 else None

    node = await get_forward_task_node(
        client,
        message,
        TaskType.Forward,
        src_chat_link,
        dst_chat_link,
        offset_id,
        end_offset_id,
        download_filter,
        reply_comment,
    )

    if not node:
        return
    node.is_running = True
    await report_bot_status(client, node, immediate_reply=True)

    if not node.has_protected_content:
        try:
            async for item in get_chat_history_v2(  # type: ignore
                _current_bot().client,
                node.chat_id,
                limit=node.limit,
                max_id=node.end_offset_id,
                offset_id=offset_id,
                reverse=True,
            ):
                # Skip service messages (channel created, topic created, etc.)
                # These cannot be forwarded or copied — saves API calls and avoids
                # MESSAGE_ID_INVALID errors that waste rate-limit budget.
                if item.service is not None:
                    logger.debug(f"Skipping service msg {item.id} ({item.service})")
                    node.stat_forward(ForwardStatus.SkipForward)
                    continue

                logger.info(
                    f"Processing msg {item.id} (media={item.media}, media_group={item.media_group_id})"
                )
                try:
                    logger.debug(f"Calling forward_normal_content for msg {item.id}...")
                    # Total timeout per message: 90s covers wait_for(30s) * 3 retries + overhead.
                    # Prevents permanent hang if Pyrogram Session.invoke() deadlocks.
                    await asyncio.wait_for(
                        forward_normal_content(client, node, item),
                        timeout=90,
                    )
                    _consecutive_timeouts = 0
                    logger.info(
                        f"Msg {item.id} done (success={node.success_forward_task}, failed={node.failed_forward_task}, skip={node.skip_forward_task})"
                    )
                except asyncio.TimeoutError:
                    _consecutive_timeouts = (
                        getattr(node, "_consecutive_timeouts", 0) + 1
                    )
                    node._consecutive_timeouts = _consecutive_timeouts
                    logger.warning(
                        f"Forward msg {item.id} TOTAL timeout (90s), skipping (consecutive={_consecutive_timeouts})"
                    )
                    node.stat_forward(ForwardStatus.FailedForward)
                    # If 3+ consecutive timeouts, the connection is likely dead.
                    # Force reconnect by stopping and restarting the client session.
                    if _consecutive_timeouts >= 3:
                        if _current_bot().runtime_owner:
                            node.stop_transmission()
                            node.last_download_reason = "发送结果待核对，账号连接交由恢复控制器处理"
                            break
                        logger.error(
                            f"3 consecutive timeouts — forcing client reconnect"
                        )
                        try:
                            await asyncio.wait_for(_current_bot().client.stop(), timeout=10)
                        except Exception:
                            pass
                        try:
                            await asyncio.wait_for(_current_bot().client.start(), timeout=30)
                        except Exception as reconn_err:
                            logger.error(f"Reconnect failed: {reconn_err}")
                            break
                        node._consecutive_timeouts = 0
                        logger.info("Client reconnected, resuming forward")
                except Exception as fwd_err:
                    logger.warning(f"Forward msg {item.id} failed: {fwd_err}, skipping")
                    node.stat_forward(ForwardStatus.FailedForward)
                if node.is_stop_transmission:
                    await client.edit_message_text(
                        message.from_user.id,
                        node.reply_message_id,
                        f"{_t('Stop Forward')}",
                    )
                    break
        except Exception as e:
            await client.edit_message_text(
                message.from_user.id,
                node.reply_message_id,
                f"{_t('Error forwarding message')} {e}",
            )
        finally:
            await report_bot_status(client, node, immediate_reply=True)
            node.stop_transmission()
    else:
        await forward_msg(node, offset_id)


async def forward_messages(client: pyrogram.Client, message: pyrogram.types.Message):
    """
    Forwards messages from one chat to another.

    Parameters:
        client (pyrogram.Client): The pyrogram client.
        message (pyrogram.types.Message): The message containing the command.

    Returns:
        None
    """
    return await forward_message_impl(client, message, False)


async def forward_normal_content(
    client: pyrogram.Client, node: TaskNode, message: pyrogram.types.Message
):
    """Forward normal content"""
    forward_ret = ForwardStatus.FailedForward
    if node.download_filter:
        meta_data = MetaData()
        caption = message.caption
        if caption:
            caption = validate_title(caption)
            _current_bot().app.set_caption_name(node.chat_id, message.media_group_id, caption)
        else:
            caption = _current_bot().app.get_caption_name(node.chat_id, message.media_group_id)
        set_meta_data(meta_data, message, caption)
        _current_bot().filter.set_meta_data(meta_data)
        if not _current_bot().filter.exec(node.download_filter):
            forward_ret = ForwardStatus.SkipForward
            if message.media_group_id:
                node.upload_status[message.id] = UploadStatus.SkipUpload
                await proc_cache_forward(_current_bot().client, node, message, False)
            await report_bot_forward_status(client, node, forward_ret)
            return

    await upload_telegram_chat_message(
        _current_bot().client, node.upload_user, _current_bot().app, node, message
    )


async def forward_msg(node: TaskNode, message_id: int):
    """Forward normal message"""

    chat_download_config = ChatDownloadConfig()
    chat_download_config.last_read_message_id = message_id
    chat_download_config.download_filter = node.download_filter  # type: ignore

    await _current_bot().download_chat_task(_current_bot().client, chat_download_config, node)


async def set_listen_forward_msg(
    client: pyrogram.Client, message: pyrogram.types.Message
):
    """
    Set the chat to listen for forwarded messages.

    Args:
        client (pyrogram.Client): The pyrogram client.
        message (pyrogram.types.Message): The message sent by the user.

    Returns:
        None
    """
    args = message.text.split(maxsplit=3)

    if len(args) < 3:
        await client.send_message(
            message.from_user.id,
            f"{_t('Invalid command format')}. {_t('Please use')} /listen_forward "
            f"https://t.me/c/src_chat https://t.me/c/dst_chat [{_t('Filter')}]\n",
        )
        return

    src_chat_link = args[1]
    dst_chat_link = args[2]

    download_filter = args[3] if len(args) > 3 else None

    node = await get_forward_task_node(
        client,
        message,
        TaskType.ListenForward,
        src_chat_link,
        dst_chat_link,
        download_filter=download_filter,
    )

    if not node:
        return

    if node.chat_id in _current_bot().listen_forward_chat:
        _current_bot().remove_task_node(_current_bot().listen_forward_chat[node.chat_id].task_id)

    node.is_running = True
    _current_bot().listen_forward_chat[node.chat_id] = node


async def listen_forward_msg(client: pyrogram.Client, message: pyrogram.types.Message):
    """
    Forwards messages from a chat to another chat if the message does not contain protected content.
    If the message contains protected content, it will be downloaded and forwarded to the other chat.

    Parameters:
        client (pyrogram.Client): The pyrogram client.
        message (pyrogram.types.Message): The message to be forwarded.
    """

    owner = _current_bot().runtime_owner
    if owner and not owner._accepts_work(owner._generation):
        return
    if message.chat and message.chat.id in _current_bot().listen_forward_chat:
        node = _current_bot().listen_forward_chat[message.chat.id]

        # TODO: fix run time change protected content
        if not node.has_protected_content:
            await forward_normal_content(client, node, message)
            await report_bot_status(client, node, immediate_reply=True)
        else:
            await _current_bot().add_download_task(
                message,
                node,
            )


async def stop(client: pyrogram.Client, message: pyrogram.types.Message):
    """Stops listening for forwarded messages."""
    removed_files = 0
    removed_dirs = 0
    cleanup_paths = []
    if _current_bot().app:
        cleanup_paths.append(os.path.join(_current_bot().app.save_path, "temp"))
    for root in cleanup_paths:
        if not root or not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root, topdown=False):
            for filename in filenames:
                try:
                    os.remove(os.path.join(dirpath, filename))
                    removed_files += 1
                except FileNotFoundError:
                    pass
            for dirname in dirnames:
                try:
                    os.rmdir(os.path.join(dirpath, dirname))
                    removed_dirs += 1
                except OSError:
                    pass
    if removed_files or removed_dirs:
        await client.send_message(
            message.chat.id,
            f"{_t('Stop')} - cleaned temp files: {removed_files}, dirs: {removed_dirs}",
        )

    await client.send_message(
        message.chat.id,
        _t("Please select:"),
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        _t("Stop Download"), callback_data="stop_download"
                    ),
                    InlineKeyboardButton(
                        _t("Stop Forward"), callback_data="stop_forward"
                    ),
                ],
                [  # Second row
                    InlineKeyboardButton(
                        _t("Stop Listen Forward"), callback_data="stop_listen_forward"
                    )
                ],
            ]
        ),
    )


async def stop_task(
    client: pyrogram.Client,
    query: pyrogram.types.CallbackQuery,
    queryHandler: str,
    task_type: TaskType,
):
    """Stop task"""
    if query.data == queryHandler:
        buttons: List[InlineKeyboardButton] = []
        temp_buttons: List[InlineKeyboardButton] = []
        for key, value in _current_bot().task_node.copy().items():
            if not value.is_finish() and value.task_type is task_type:
                if len(temp_buttons) == 3:
                    buttons.append(temp_buttons)
                    temp_buttons = []
                temp_buttons.append(
                    InlineKeyboardButton(
                        f"{key}", callback_data=f"{queryHandler} task {key}"
                    )
                )
        if temp_buttons:
            buttons.append(temp_buttons)

        if buttons:
            buttons.insert(
                0,
                [
                    InlineKeyboardButton(
                        _t("all"), callback_data=f"{queryHandler} task all"
                    )
                ],
            )
            await client.edit_message_text(
                query.message.from_user.id,
                query.message.id,
                f"{_t('Stop')} {_t(task_type.name)}...",
                reply_markup=InlineKeyboardMarkup(buttons),
            )
        else:
            await client.edit_message_text(
                query.message.from_user.id,
                query.message.id,
                f"{_t('No Task')}",
            )
    else:
        task_id = query.data.split(" ")[2]
        await client.edit_message_text(
            query.message.from_user.id,
            query.message.id,
            f"{_t('Stop')} {_t(task_type.name)}...",
        )
        _current_bot().stop_task(task_id)


async def on_query_handler(
    client: pyrogram.Client, query: pyrogram.types.CallbackQuery
):
    """
    Asynchronous function that handles query callbacks.

    Parameters:
        client (pyrogram.Client): The Pyrogram client object.
        query (pyrogram.types.CallbackQuery): The callback query object.

    Returns:
        None
    """

    for it in QueryHandler:
        queryHandler = QueryHandlerStr.get_str(it.value)
        if queryHandler in query.data:
            await stop_task(client, query, queryHandler, TaskType(it.value))


async def forward_to_comments(client: pyrogram.Client, message: pyrogram.types.Message):
    """
    Forwards specified media to a designated comment section.

    Usage: /forward_to_comments <source_chat_link> <destination_chat_link> <msg_start_id> <msg_end_id>

    Parameters:
        client (pyrogram.Client): The pyrogram client.
        message (pyrogram.types.Message): The message containing the command.
    """
    return await forward_message_impl(client, message, True)
