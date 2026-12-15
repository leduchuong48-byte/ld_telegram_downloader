"""Single account runtime instance.

Wraps one Telegram user client + optional bot client + Application
into a cohesive unit that can be started/stopped independently.
"""

import asyncio
import os
import random
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Union

import pyrogram
from loguru import logger
from ruamel import yaml as _ryaml

import utils
from module.account_manager import AccountConfig, AccountManager, AccountStatus
from module.app import (
    Application,
    ChatDownloadConfig,
    DownloadStatus,
    TaskNode,
    TaskType,
)
from module.bot import DownloadBot
from module.download_stat import (
    DownloadState,
    get_download_result,
    get_download_state,
    set_download_state,
    update_download_status,
)
from module.get_chat_history_v2 import get_chat_history_v2
from module.language import _t
from module.pyrogram_extension import (
    HookClient,
    fetch_message,
    record_download_status,
    report_bot_download_status,
    report_bot_status,
    set_max_concurrent_transmissions,
    set_meta_data,
    update_cloud_upload_stat,
    upload_telegram_chat,
)
from module.task_runtime import UnresponsiveOperation, cancel_and_wait, run_with_timeout
from module.transfer_events import log_transfer_config
from module.trusted_users import parse_user_ids
from utils.file_management import (
    cleanup_dir_by_freeing,
    clear_dir_contents,
    get_dir_size,
)
from utils.format import format_byte, parse_size_to_bytes, validate_title
from utils.meta_data import MetaData


class AccountInstance:
    """Runtime instance for a single Telegram account.

    Lifecycle:
        1. __init__(account_cfg, manager)
        2. start(loop) — connect client + bot, launch workers
        3. stop() — graceful shutdown
    """

    def __init__(self, account_cfg: AccountConfig, manager: AccountManager):
        self.account_cfg = account_cfg
        self.manager = manager
        self.account_id = account_cfg.account_id

        # paths
        config_path = manager.get_account_config_path(self.account_id)
        data_path = manager.get_account_data_path(self.account_id)

        # Application instance (per-account config)
        self.app = Application(
            config_file=config_path,
            app_data_file=data_path,
            application_name=account_cfg.session_name,
        )

        self.client: Optional[HookClient] = None
        self.bot_instance: Optional[DownloadBot] = None
        self.tasks: List[asyncio.Task] = []
        self.queue: asyncio.Queue = asyncio.Queue()
        self.upload_queue: asyncio.Queue = asyncio.Queue()
        self._task_counter = 0
        self._active_tasks: Dict[int, TaskNode] = {}
        self._task_history: Dict[int, TaskNode] = {}
        self._listen_tasks: Dict[str, TaskNode] = {}
        self.is_running = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._link_service = None
        self._recovering = False
        self._runtime_error = None
        self._auth_required = False
        self._media_rpc_ready = False
        self._media_rpc_error = None
        self._last_rpc_success = None
        self._last_rpc_success_at = None
        self._last_monitor_tick = None
        self._last_loop_delay = None
        self._worker_restarts = {}
        self._inflight = {}
        self._recovery_lock = asyncio.Lock()
        self._control_cancellations = set()
        self._generation = 0
        self.cleanup_required = False
        self._cleanup_failed = False
        self._pause_started = False
        self._pause_complete = False
        self._supervisor_restarts = 0
        self._monitor_task = None
        self._next_attempt = None
        self._phase = "starting"
        self._phase_since = time.monotonic()
        self._attempt_deadline = None
        self._attempt = 0
        self._retry_delay = 5
        self._initial_retryable = False
        self.retry_startup = False
        self._transport_dirty = False
        self._recovery_marker = Path(manager.configs_dir) / (self.account_id + "_recovery.paused")
        self._configured_scans_paused = self._recovery_marker.exists()

    def _set_phase(self, phase):
        if self._phase != phase:
            self._phase = phase
            self._phase_since = time.monotonic()
            logger.info("Account recovery phase account={} phase={} attempt={}",
                        self.account_id, phase, self._attempt)

    def _manual_attention(self, error):
        self._runtime_error = error
        self._cleanup_failed = True
        self._recovering = True
        self._next_attempt = None
        self._set_phase("manual_intervention")

    def _start_monitor(self):
        if self._monitor_task and not self._monitor_task.done():
            return
        self._last_monitor_tick = time.monotonic()
        self._monitor_task = self._spawn(self._monitor_runtime, "runtime-monitor")

    def _spawn(self, factory, name, *, worker=False):
        task = asyncio.create_task(factory(), name=name)
        self.tasks.append(task)
        started = time.monotonic()
        generation = self._generation

        def finished(result):
            if result in self.tasks:
                self.tasks.remove(result)
            self._inflight.pop(result, None)
            error = None if result.cancelled() else result.exception()
            if error:
                self._runtime_error = type(error).__name__
                logger.error(
                    "Account background task failed account={} stage={} error_type={}",
                    self.account_id,
                    name,
                    type(error).__name__,
                )
            if name == "runtime-monitor" and self.is_running:
                if not self._auth_required and not self._cleanup_failed:
                    self._recovering = True
                    if self._supervisor_restarts < 1:
                        self._supervisor_restarts += 1
                        self._start_monitor()
                    else:
                        self._manual_attention("RuntimeMonitorExited")
                        self._start_monitor()
            if (worker and self.is_running and not self._recovering
                    and generation == self._generation):
                controlled = result in self._control_cancellations
                count = (
                    0
                    if controlled or time.monotonic() - started > 60
                    else self._worker_restarts.get(name, 0)
                )
                self._worker_restarts[name] = 0 if controlled else count + 1
                if count < 3:

                    async def restart():
                        await asyncio.sleep(0 if controlled else min(2**count, 8))
                        if self._accepts_work(generation):
                            self._spawn(factory, name, worker=True)

                    self._spawn(restart, "restart:" + name)
                else:
                    self._runtime_error = "WorkerRestartExhausted"
                    self._recovering = True
            self._control_cancellations.discard(result)

        task.add_done_callback(finished)
        return task

    def _start_workers(self):
        alive = {task.get_name() for task in self.tasks if not task.done()}
        for prefix, count, factory in (
            ("download:", self.app.max_download_task, self._worker),
            ("upload:", self.app.max_upload_task, self._upload_worker),
        ):
            for index in range(count):
                name = prefix + str(index)
                if name not in alive:
                    self._spawn(factory, name, worker=True)

    def _rpc_succeeded(self):
        self._last_rpc_success = time.monotonic()
        self._last_rpc_success_at = datetime.now(timezone.utc).isoformat()

    def _accepts_work(self, generation):
        return (
            generation == self._generation
            and self.is_running
            and not self._recovering
            and not self._auth_required
            and not self._cleanup_failed
            and not self.app.unresponsive_operations
        )

    async def _read(self, operation):
        return await run_with_timeout(
            operation, self.app.rpc_timeout, pending=self.app.unresponsive_operations
        )

    async def _wait_for_retry(self, seconds):
        self._next_attempt = time.monotonic() + seconds
        try:
            while self.is_running and time.monotonic() < self._next_attempt:
                self._last_monitor_tick = time.monotonic()
                await asyncio.sleep(min(self.app.health_probe_interval,
                                        max(0, self._next_attempt - time.monotonic())))
        finally:
            self._next_attempt = None

    @staticmethod
    def _flood_seconds(error):
        # FloodPremiumWait exists only in some Pyrogram distributions.
        if type(error).__name__ in ("FloodWait", "FloodPremiumWait"):
            return max(0, float(getattr(error, "value", 0)))
        return None

    async def _monitor_runtime(self):
        failures = 0
        while self.is_running:
            self._last_monitor_tick = time.monotonic()
            if self._auth_required or self._cleanup_failed:
                if not self._pause_complete:
                    try:
                        await self._pause_work()
                    except UnresponsiveOperation:
                        pass
                    except Exception as error:
                        self._manual_attention(type(error).__name__)
                self._set_phase("auth_required" if self._auth_required else "manual_intervention")
                return

            if self._recovering or self.app.unresponsive_operations:
                if self.app.unresponsive_operations:
                    self._recovering = True
                    self._set_phase("quarantined")
                    # Still fence ingress and cancel other workers exactly once.
                    if not self._pause_started:
                        try:
                            await self._pause_work()
                        except UnresponsiveOperation:
                            pass
                        except Exception as error:
                            self._manual_attention(type(error).__name__)
                    await self._wait_for_retry(min(5, self.app.health_probe_interval))
                    continue
                try:
                    recovered = await self._recover_client()
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self._manual_attention(type(error).__name__)
                    continue
                if recovered:
                    failures = 0
                    self._retry_delay = 5
                    self._supervisor_restarts = 0
                    continue
                if self._cleanup_failed or self._auth_required or not self.is_running:
                    continue
                wait = min(60, self._retry_delay + random.uniform(0, 0.5))
                if self._next_attempt is not None:
                    wait = max(wait, self._next_attempt - time.monotonic())
                self._retry_delay = min(60, self._retry_delay * 2)
                self._set_phase("backoff" if not self.app.unresponsive_operations else "quarantined")
                await self._wait_for_retry(wait)
                continue

            wake_at = time.monotonic() + self.app.health_probe_interval
            await asyncio.sleep(self.app.health_probe_interval)
            self._last_loop_delay = max(0, time.monotonic() - wake_at)
            if not self.is_running or self._recovering or self.app.unresponsive_operations:
                continue
            try:
                await run_with_timeout(self.client.get_me(), min(10, self.app.rpc_timeout),
                                       pending=self.app.unresponsive_operations)
                self._rpc_succeeded()
                failures = 0
                self._runtime_error = None
                await self._probe_bot_media()
                if self._next_attempt is not None and self._next_attempt > time.monotonic():
                    self._set_phase("rate_limited")
                    await self._wait_for_retry(self._next_attempt - time.monotonic())
                    continue
                if not self._bot_usable():
                    # A configured bot can fail independently of the user transport.
                    self._recovering = True
                    self._runtime_error = "BotUnavailable"
                else:
                    self._set_phase("ready")
                    self._supervisor_restarts = 0
            except asyncio.CancelledError:
                raise
            except pyrogram.errors.Unauthorized:
                self._auth_required = True
                self._runtime_error = "Unauthorized"
                self._recovering = True
            except Exception as error:
                self._runtime_error = type(error).__name__
                flood = self._flood_seconds(error)
                if flood is not None:
                    self._set_phase("rate_limited")
                    await self._wait_for_retry(flood)
                    continue
                failures += 1
                self._set_phase("degraded")
                if failures >= 3 or self.app.unresponsive_operations:
                    self._recovering = True
                logger.warning("Account RPC probe failed account={} failures={} error_type={}",
                               self.account_id, failures, type(error).__name__)

    def _bot_usable(self):
        if not self.account_cfg.bot_token:
            return True
        bot = self.bot_instance
        return bool(bot and bot.poller and bot.poller.runtime_health()["ready"]
                    and self._media_rpc_ready and bot.reply_task and not bot.reply_task.done())

    async def _probe_bot_media(self):
        media = getattr(self.bot_instance, "bot_media_client", None)
        if media:
            try:
                await run_with_timeout(media.get_me(), min(10, self.app.rpc_timeout),
                                       pending=self.app.unresponsive_operations)
                self._media_rpc_ready = True
                self._media_rpc_error = None
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._media_rpc_ready = False
                self._media_rpc_error = type(error).__name__
                flood = self._flood_seconds(error)
                if flood is not None:
                    self._next_attempt = time.monotonic() + flood
        elif self.account_cfg.bot_token:
            self._media_rpc_ready = False

    async def _pause_work(self):
        self._recovering = True
        if not self._pause_started:
            self._generation += 1
            self._pause_started = True
            self._recovery_marker.touch()
            self._configured_scans_paused = True
            self._set_phase("pausing")
            nodes = {id(node): node for node in self._active_tasks.values()}
            nodes.update({id(node): node for node in self._inflight.values()})
            for config in self.app.chat_download_config.values():
                if config.node:
                    nodes[id(config.node)] = config.node
            nodes.update({id(node): node for node in self._listen_tasks.values()})
            self._listen_tasks.clear()
            if self.bot_instance:
                nodes.update({id(node): node for node in
                              getattr(self.bot_instance, "task_node", {}).values()})
                if hasattr(self.bot_instance, "listen_forward_chat"):
                    self.bot_instance.listen_forward_chat.clear()
            for node in nodes.values():
                if not getattr(node, "managed_link_task", False):
                    node.stop_transmission()
                    node.is_running = False
                    node.completed_at = time.time()
                    node.last_download_reason = "账号连接中断，任务已停止；发送结果请核对目的端后再提交"
                    logger.warning("Legacy task paused account={} task={} delivery=verify_before_retry",
                                   self.account_id, node.task_id)
        work = [task for task in self.tasks
                if task is not asyncio.current_task() and task.get_name() != "runtime-monitor"]
        gateway = getattr(self.bot_instance, "poller", None)
        if gateway:
            work.extend(getattr(gateway, "_background_tasks", ()))
        pending = await cancel_and_wait(work, min(2, self.app.shutdown_timeout))
        for task in pending:
            self.app.unresponsive_operations.add(task)
            task.add_done_callback(self.app.unresponsive_operations.discard)
        if self.app.unresponsive_operations:
            raise UnresponsiveOperation("Account work is still draining")
        if self._link_service is not None:
            await self._link_service.pause_all()
        for queue in (self.queue, self.upload_queue):
            while not queue.empty():
                queue.get_nowait()
                queue.task_done()
        self._pause_complete = True

    async def _close_user_transport(self):
        client = self.client
        if client.is_connected:
            if getattr(client, "is_initialized", True):
                await client.stop()
            else:
                # A partly initialized dispatcher may still own workers.
                if getattr(getattr(client, "dispatcher", None), "handler_worker_tasks", []):
                    raise UnresponsiveOperation("Partially initialized dispatcher")
                await client.disconnect()
        elif self._transport_dirty:
            session = getattr(client, "session", None)
            if session:
                await session.stop()
            storage = getattr(client, "storage", None)
            if storage and getattr(storage, "conn", None) is not None:
                await storage.close()
        self._transport_dirty = False

    async def _recover_client(self):
        async with self._recovery_lock:
            if not self.is_running or self._auth_required or self._cleanup_failed:
                return False
            self._attempt += 1
            self._attempt_deadline = time.monotonic() + 90
            generation = self._generation

            async def stage(name, operation, timeout):
                self._set_phase(name)
                self._last_monitor_tick = time.monotonic()
                remaining = self._attempt_deadline - time.monotonic()
                return await run_with_timeout(operation(),
                                              min(timeout, max(0, remaining)),
                                              pending=self.app.unresponsive_operations)

            try:
                if not self._pause_complete:
                    await stage("pausing", self._pause_work, self.app.shutdown_timeout)
                generation = self._generation
                if self.app.unresponsive_operations or not self.is_running:
                    return False
                try:
                    await stage("closing", self._close_user_transport, self.app.shutdown_timeout)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self._manual_attention(type(error).__name__)
                    return False
                self._transport_dirty = True
                authorized = await stage("connecting", self.client.connect, self.app.start_timeout)
                if not authorized:
                    raise pyrogram.errors.Unauthorized()
                await stage("initializing", self.client.initialize, self.app.start_timeout)
                await stage("verifying", self.client.get_me, self.app.rpc_timeout)
                self._rpc_succeeded()
                retained_bot = self.bot_instance
                if self.account_cfg.bot_token and self.bot_instance:
                    await stage("verifying_bot", self._probe_bot_media, self.app.rpc_timeout)
                if self.account_cfg.bot_token and not self._bot_usable():
                    if self._next_attempt is not None and self._next_attempt > time.monotonic():
                        return False
                    if self.bot_instance:
                        try:
                            await stage("closing_bot", self._stop_bot, self.app.shutdown_timeout)
                        except asyncio.CancelledError:
                            raise
                        except Exception as error:
                            self._manual_attention(type(error).__name__)
                            return False
                        self.bot_instance = None
                    await stage("starting_bot", lambda: self._start_bot(notify=False),
                                self.app.start_timeout)
                    await stage("verifying_bot", self._probe_bot_media, self.app.rpc_timeout)
                    # An empty long-poll may take a full polling interval.
                    while (not self._bot_usable() and self._media_rpc_ready
                           and time.monotonic() < self._attempt_deadline - 1):
                        self._last_monitor_tick = time.monotonic()
                        await asyncio.sleep(0.5)
                    if not self._bot_usable():
                        return False
                if (not self.is_running or generation != self._generation
                        or self.app.unresponsive_operations or self._cleanup_failed):
                    return False
                self.link_service()
                handler = getattr(self.bot_instance, "_listen_handler", None)
                if handler and self.bot_instance is retained_bot and hasattr(self.client, "add_handler"):
                    self.client.add_handler(handler)
                self._set_phase("starting_workers")
                self._worker_restarts.clear()
                self._start_workers()
                self._runtime_error = None
                self._pause_started = self._pause_complete = False
                self._recovering = False
                self._set_phase("ready")
                logger.info("Account transport recovered account={}; prior jobs remain paused",
                            self.account_id)
                return True
            except asyncio.CancelledError:
                raise
            except pyrogram.errors.Unauthorized:
                self._auth_required = True
                self._runtime_error = "Unauthorized"
                return False
            except Exception as error:
                self._runtime_error = type(error).__name__
                flood = self._flood_seconds(error)
                if flood is not None:
                    self._next_attempt = time.monotonic() + flood
                elif self._phase == "starting_workers":
                    # A partly started worker set needs another complete drain.
                    self._pause_started = self._pause_complete = False
                elif self._phase == "pausing" and not isinstance(error, UnresponsiveOperation):
                    self._manual_attention(type(error).__name__)
                logger.warning("Account recovery failed account={} phase={} attempt={} error_type={}",
                               self.account_id, self._phase, self._attempt, self._runtime_error)
                return False
            finally:
                self._attempt_deadline = None

    def link_service(self):
        if self._link_service is None:
            from module.link_tasks import LinkTaskService

            self._link_service = LinkTaskService(self)
        return self._link_service

    async def web_link_task(
        self,
        link,
        scope="auto",
        to_chat="",
        start_id=0,
        end_id=0,
        filter_str="",
        idempotency_key=None,
    ):
        if (
            not self.client
            or not self.is_running
            or self._recovering
            or self._auth_required
            or self.app.unresponsive_operations
        ):
            return {"ok": False, "error": "下载账号未连接。"}
        return await run_with_timeout(
            self.link_service().submit(
                link,
                scope,
                to_chat,
                start_id,
                end_id,
                filter_str,
                idempotency_key=idempotency_key,
            ),
            min(100, self.app.rpc_timeout * 3),
            pending=self.app.unresponsive_operations,
        )

    async def web_resume_link_task(self, task_id):
        if (
            not self.client
            or not self.is_running
            or self._recovering
            or self._auth_required
            or self.app.unresponsive_operations
        ):
            return {"ok": False, "error": "账号未就绪，请检查账号状态后再恢复任务。"}
        return await self.link_service().resume(int(task_id))

    async def web_pause_link_task(self, task_id):
        service = self._link_service
        if service is None:
            return {"ok": False, "error": "链接任务服务未启动。"}
        return await service.pause(task_id)

    def web_link_task_items(self, task_id, after, status):
        service = self._link_service
        return service.item_page(task_id, after, status) if service else None

    @property
    def display_name(self) -> str:
        phone = self.account_cfg.phone
        if phone:
            return f"{self.account_id} ({phone})"
        return self.account_id

    def load_config(self) -> bool:
        """Load per-account config. Returns True on success."""
        try:
            self.app.load_config()
            # override api credentials from account registry (source of truth)
            self.app.api_id = self.account_cfg.api_id
            self.app.api_hash = self.account_cfg.api_hash
            self.app.bot_token = self.account_cfg.bot_token
            return True
        except Exception as e:
            logger.error("[{}] Failed to load config: {}", self.account_id, e)
            return False

    async def start(self, loop: asyncio.AbstractEventLoop):
        self._generation += 1
        self._recovering = True
        try:
            result = await run_with_timeout(
                self._start(loop),
                min(100, self.app.start_timeout * 2),
                pending=self.app.unresponsive_operations,
            )
        except BaseException:
            self.is_running = False
            try:
                await run_with_timeout(
                    self.stop(),
                    min(5, self.app.shutdown_timeout),
                    pending=self.app.unresponsive_operations,
                )
            except Exception:
                self._cleanup_failed = True
            raise
        if not result and (self.client or self.tasks or self.bot_instance):
            try:
                await run_with_timeout(
                    self.stop(),
                    min(5, self.app.shutdown_timeout),
                    pending=self.app.unresponsive_operations,
                )
            except Exception:
                self._cleanup_failed = True
        if (not result and self.retry_startup and self._initial_retryable
                and not self._cleanup_failed and not self.app.unresponsive_operations):
            self.is_running = True
            self.app.is_running = True
            self._recovering = True
            self._pause_started = self._pause_complete = True
            self._recovery_marker.touch()
            self._configured_scans_paused = True
            self.cleanup_required = True
            self._transport_dirty = False
            self._start_monitor()
            return True
        if not result and self.retry_startup and (self._auth_required or self._cleanup_failed):
            self._recovering = True
            self.cleanup_required = True
            self._set_phase("auth_required" if self._auth_required else "manual_intervention")
        return result

    async def _start(self, loop: asyncio.AbstractEventLoop):
        """Start the account: connect client, start bot, launch workers."""
        self._loop = loop
        self.is_running = True

        if not self.load_config():
            self.is_running = False
            return False

        # Ensure app.loop points to the running event loop (needed by bot.py)
        self.app.loop = loop

        self.app.pre_run()

        # init queues
        maxsize = self.app.queue_max_size or self.app.max_download_task * 20
        self.queue = asyncio.Queue(maxsize=maxsize)
        upload_maxsize = self.app.upload_queue_max_size or self.app.max_upload_task * 20
        self.upload_queue = asyncio.Queue(maxsize=upload_maxsize)

        # create user client
        self.cleanup_required = True
        self._transport_dirty = True
        self.client = HookClient(
            self.account_cfg.session_name,
            api_id=self.app.api_id,
            api_hash=self.app.api_hash,
            proxy=self.app.proxy,
            workdir=self.manager.sessions_dir,
            start_timeout=self.app.start_timeout,
        )

        self.client.managed_recovery = True
        set_max_concurrent_transmissions(
            self.client,
            self.app.max_download_concurrent_transmissions,
            self.app.max_upload_concurrent_transmissions,
        )

        try:
            await run_with_timeout(
                self.client.start(require_authorized=True),
                self.app.start_timeout,
                pending=self.app.unresponsive_operations,
            )
            self._rpc_succeeded()
            logger.success("[{}] User client started", self.display_name)
            log_transfer_config(self.account_id, self.app)
        except Exception as e:
            self._runtime_error = type(e).__name__
            self._auth_required = isinstance(e, pyrogram.errors.Unauthorized)
            self._initial_retryable = not self._auth_required
            logger.error(
                "[{}] Failed to start user client: {}",
                self.display_name,
                e,
            )
            self.is_running = False
            return False

        # start download workers
        self.link_service()
        self._start_workers()

        # start bot if configured
        if self.account_cfg.bot_token:
            try:
                await self._start_bot(notify=True)
            except Exception as e:
                logger.warning(
                    "Bot start failed account={} error_type={}",
                    self.account_id,
                    type(e).__name__,
                )
                try:
                    await run_with_timeout(
                        self._stop_bot(),
                        min(5, self.app.shutdown_timeout),
                        pending=self.app.unresponsive_operations,
                    )
                except Exception:
                    self._runtime_error = "BotCleanupFailed"
                    self._cleanup_failed = True
                else:
                    self.bot_instance = None

        # start downloading configured chats
        self._recovering = bool(
            self.app.unresponsive_operations or self._cleanup_failed
            or (self.account_cfg.bot_token and not self.bot_instance)
        )
        if not self._recovering:
            self._set_phase("ready")
            if not self._configured_scans_paused:
                self._spawn(self._download_all_chat, "configured-downloads")
        self._start_monitor()

        logger.success("[{}] Account instance fully started", self.display_name)
        return True

    async def _start_bot(self, notify=False):
        self.bot_instance = DownloadBot()
        self.bot_instance.runtime_owner = self
        self.bot_instance.link_task_submit = self.web_link_task
        self.bot_instance.link_task_service = self.link_service()
        self.bot_instance.link_task_stop = self.web_stop_task
        await run_with_timeout(
            self.bot_instance.start(
                self.app,
                self.client,
                self._add_download_task,
                self._download_chat_task,
                self._finish_bot_download_task,
            ),
            timeout=self.app.start_timeout or 60,
            pending=self.app.unresponsive_operations,
        )
        logger.success("[{}] Bot started", self.display_name)
        self._media_rpc_ready = bool(
            getattr(self.bot_instance, "bot_media_client", None)
        )
        if not notify:
            return
        # Send welcome message to admin
        try:
            me = await self._read(self.client.get_me())
            bot_me = self.bot_instance.bot_info
            bot_name = (
                f"@{bot_me.username}" if bot_me and bot_me.username else "Bot"
            )
            user_name = f"{me.first_name or ''} {me.last_name or ''}".strip()
            welcome = (
                f"🟢 **TG Media Downloader 已上线**\n\n"
                f"📦 版本：`{utils.__version__}`\n"
                f"📡 账号：`{user_name}`\n"
                f"🤖 机器人：{bot_name}\n"
                f"🌐 WebUI：`http://localhost:{getattr(self.app, 'web_port', 5000)}`\n\n"
                f"🔗 仓库：https://github.com/leduchuong48-byte/ld_telegram_downloader\n\n"
                f"发送 /help 查看所有可用命令。"
            )
            await run_with_timeout(
                self.bot_instance.bot.send_message(me.id, welcome),
                self.app.notification_timeout,
                pending=self.app.unresponsive_operations,
            )
        except Exception as exc:
            logger.debug(
                "Welcome notification failed account={} error_type={}",
                self.account_id,
                type(exc).__name__,
            )

    async def stop(self):
        """Stop accepting work, drain tasks, then close clients within one budget."""
        self._generation += 1
        self.is_running = False
        self.app.is_running = False
        self._recovering = True
        if any(task.get_name() == "configured-downloads" and not task.done()
               for task in self.tasks):
            self._recovery_marker.touch()
            self._configured_scans_paused = True
        try:
            await run_with_timeout(
                self._stop_runtime(),
                self.app.shutdown_timeout,
                pending=self.app.unresponsive_operations,
            )
        except Exception as error:
            self._runtime_error = type(error).__name__
            raise

    async def _stop_runtime(self):
        for node in list(self._active_tasks.values()):
            if not getattr(node, "managed_link_task", False):
                node.stop_transmission()
                node.is_running = False
                node.completed_at = time.time()
        pending = await cancel_and_wait(self.tasks, min(3, self.app.shutdown_timeout))
        for task in pending:
            self.app.unresponsive_operations.add(task)
            task.add_done_callback(self.app.unresponsive_operations.discard)
        if self._link_service is not None:
            await self._link_service.close()
            self._link_service = None
        if pending or self.app.unresponsive_operations:
            raise UnresponsiveOperation(
                "Account still has operations awaiting cancellation"
            )
        for queue in (self.queue, self.upload_queue):
            while not queue.empty():
                queue.get_nowait()
                queue.task_done()
        await self._stop_bot()
        if self.client and self.client.is_connected:
            await self._close_user_transport()
        elif self.client and self._transport_dirty:
            # connect() can acquire a socket and open storage before publishing
            # is_connected. Both have to be closed before another attempt.
            session = getattr(self.client, "session", None)
            try:
                if session:
                    await session.stop()
            finally:
                storage = getattr(self.client, "storage", None)
                if storage:
                    await storage.close()
        self._transport_dirty = False
        self.app.update_config()
        self.cleanup_required = False
        self._cleanup_failed = False
        logger.info("Account stopped account={}", self.account_id)

    async def _stop_bot(self):
        if self.bot_instance:
            self.bot_instance.is_running = False
            self.bot_instance.stop_task("all")
            handler = getattr(self.bot_instance, "_listen_handler", None)
            if handler and self.client:
                self.client.remove_handler(handler)
            reply = getattr(self.bot_instance, "reply_task", None)
            if reply and await cancel_and_wait({reply}, 2):
                raise UnresponsiveOperation("Bot status updater did not stop")
            gateway = getattr(self.bot_instance, "poller", None)
            if gateway:
                await gateway.stop()
            media = getattr(self.bot_instance, "bot_media_client", None)
            if media:
                await media.stop()

    # ── internal workers (mirrors media_downloader.py logic) ─────

    async def _add_download_task(
        self,
        message: pyrogram.types.Message,
        node: TaskNode,
    ):
        """Add download task to this account's queue."""
        if not self.is_running or self._recovering or self.app.unresponsive_operations:
            raise ConnectionError("Account is unavailable")
        if message.empty:
            logger.warning(
                "[{}] _add_download_task: message {} is empty, skipping",
                self.account_id,
                message.id,
            )
            return False
        self._active_tasks[node.task_id] = node
        self._task_history[node.task_id] = node
        node.download_status[message.id] = DownloadStatus.Downloading
        logger.info(
            "[{}] _add_download_task: putting msg_id={} into queue (qsize={})",
            self.account_id,
            message.id,
            self.queue.qsize(),
        )
        node.application = self.app
        try:
            await run_with_timeout(
                self.queue.put((message, node)),
                self.app.queue_put_timeout,
                pending=self.app.unresponsive_operations,
            )
        except TimeoutError:
            node.download_status[message.id] = DownloadStatus.FailedDownload
            node.download_reasons[message.id] = "Account queue is full; retry later."
            node.last_download_reason = node.download_reasons[message.id]
            raise
        node.total_task += 1
        return True

    def _finish_bot_download_task(self, task_id: int):
        """Move completed Bot-originated work out of the active task view."""
        node = self._active_tasks.pop(task_id, None)
        if node:
            node.is_running = False
            node.completed_at = time.time()

    async def _download_chat_task(
        self,
        client: pyrogram.Client,
        chat_download_config: ChatDownloadConfig,
        node: TaskNode,
        use_queue: bool = True,
    ):
        """Download all messages for a chat config."""
        from media_downloader import download_task

        node.application = self.app
        producer = asyncio.current_task()
        self._inflight[producer] = node
        node.is_enumerating = True
        node.is_running = True
        try:
            logger.info(
                "[{}] _download_chat_task started chat_id={} limit={} offset_id={}",
                self.account_id,
                node.chat_id,
                node.limit,
                chat_download_config.last_read_message_id,
            )

            messages_iter = get_chat_history_v2(
                client,
                node.chat_id,
                limit=node.limit,
                max_id=node.end_offset_id,
                offset_id=chat_download_config.last_read_message_id,
                reverse=True,
            )

            chat_download_config.node = node

            if chat_download_config.ids_to_retry:
                skipped_messages = await run_with_timeout(
                    client.get_messages(
                        chat_id=node.chat_id,
                        message_ids=chat_download_config.ids_to_retry,
                    ),
                    self.app.rpc_timeout,
                    pending=self.app.unresponsive_operations,
                )
                for message in skipped_messages:
                    if use_queue:
                        await self._add_download_task(message, node)
                    else:
                        node.total_task += 1
                        await download_task(
                            client,
                            message,
                            node,
                            app_override=self.app,
                            upload_queue_override=self.upload_queue,
                        )

            async for message in self._bounded_history(messages_iter):
                meta_data = MetaData()
                caption = message.caption
                if caption:
                    caption = validate_title(caption)
                    self.app.set_caption_name(
                        node.chat_id, message.media_group_id, caption
                    )
                    self.app.set_caption_entities(
                        node.chat_id,
                        message.media_group_id,
                        message.caption_entities,
                    )
                else:
                    caption = self.app.get_caption_name(
                        node.chat_id, message.media_group_id
                    )
                set_meta_data(meta_data, message, caption)

                if self.app.need_skip_message(chat_download_config, message.id):
                    continue

                if self.app.exec_filter(chat_download_config, meta_data):
                    if use_queue:
                        await self._add_download_task(message, node)
                    else:
                        node.total_task += 1
                        await download_task(
                            client,
                            message,
                            node,
                            app_override=self.app,
                            upload_queue_override=self.upload_queue,
                        )
                else:
                    node.download_status[message.id] = DownloadStatus.SkipDownload

            chat_download_config.need_check = True
            chat_download_config.total_task = node.total_task
            node.is_running = True
            logger.info(
                "[{}] _download_chat_task finished chat_id={} total={}",
                self.account_id,
                node.chat_id,
                node.total_task,
            )
        except asyncio.CancelledError:
            node.stop_transmission()
            raise
        except Exception as e:
            node.last_download_reason = type(e).__name__
            node.stop_transmission()
            logger.error(
                "Task enumeration failed account={} task={} error_type={}",
                self.account_id,
                node.task_id,
                type(e).__name__,
            )
        finally:
            node.is_enumerating = False
            self._inflight.pop(producer, None)

    async def _bounded_history(self, iterator):
        iterator = iterator.__aiter__()
        while True:
            try:
                yield await run_with_timeout(
                    iterator.__anext__(),
                    self.app.rpc_timeout,
                    pending=self.app.unresponsive_operations,
                )
            except StopAsyncIteration:
                return

    async def _worker(self):
        """Download worker for this account."""
        from media_downloader import download_task

        logger.info(
            "[{}] _worker started, queue_size={}", self.account_id, self.queue.qsize()
        )
        while self.is_running:
            item = None
            try:
                item = await self.queue.get()
                message = item[0]
                node: TaskNode = item[1]
                node.transfer_account_id = self.account_id
                self._inflight[asyncio.current_task()] = node
                node.application = self.app
                logger.info(
                    "[{}] _worker dequeued msg_id={} chat_id={}",
                    self.account_id,
                    message.id,
                    node.chat_id,
                )

                if node.is_stop_transmission or self._recovering or not self.is_running:
                    continue

                if node.client:
                    await download_task(
                        node.client,
                        message,
                        node,
                        app_override=self.app,
                        upload_queue_override=self.upload_queue,
                    )
                else:
                    await download_task(
                        self.client,
                        message,
                        node,
                        app_override=self.app,
                        upload_queue_override=self.upload_queue,
                    )
            except UnresponsiveOperation:
                self._runtime_error = "UnresponsiveOperation"
                self._recovering = True
                raise
            except Exception as e:
                if item is not None:
                    previous = node.download_status.get(message.id)
                    if previous in (None, DownloadStatus.Downloading):
                        node.download_status[message.id] = DownloadStatus.FailedDownload
                        node.stat(DownloadStatus.FailedDownload)
                    node.download_reasons[message.id] = type(e).__name__
                    node.last_download_reason = type(e).__name__
                logger.error(
                    "Worker failed account={} error_type={}",
                    self.account_id,
                    type(e).__name__,
                )
            finally:
                self._inflight.pop(asyncio.current_task(), None)
                if item is not None:
                    self.queue.task_done()

    async def _upload_worker(self):
        """Upload worker for this account."""
        from media_downloader import upload_task

        while self.is_running:
            item = None
            try:
                item = await self.upload_queue.get()
                message, node, download_status, file_name = item
                node.transfer_claimed_at = time.time()
                node.transfer_account_id = self.account_id
                self._inflight[asyncio.current_task()] = node

                if node.is_stop_transmission or self._recovering or not self.is_running:
                    continue

                if node.client:
                    await upload_task(
                        node.client,
                        message,
                        node,
                        download_status,
                        file_name,
                        app_override=self.app,
                    )
                else:
                    await upload_task(
                        self.client,
                        message,
                        node,
                        download_status,
                        file_name,
                        app_override=self.app,
                    )
            except UnresponsiveOperation:
                self._runtime_error = "UnresponsiveOperation"
                self._recovering = True
                raise
            except Exception as e:
                logger.error(
                    "Upload failed account={} error_type={}",
                    self.account_id,
                    type(e).__name__,
                )
            finally:
                self._inflight.pop(asyncio.current_task(), None)
                if item is not None:
                    self.upload_queue.task_done()

    async def _download_all_chat(self):
        """Download all configured chats for this account."""
        for key, value in self.app.chat_download_config.items():
            value.node = TaskNode(chat_id=key)
            try:
                await self._download_chat_task(self.client, value, value.node)
            except Exception as e:
                logger.warning(
                    "[{}] Download {} error: {}",
                    self.account_id,
                    key,
                    e,
                )
            finally:
                value.need_check = True

    # ══════════════════════════════════════════════════════════════
    # WebUI-callable methods
    # ══════════════════════════════════════════════════════════════

    _task_counter: int = 0
    _active_tasks: Dict[int, TaskNode] = {}
    _task_history: Dict[int, TaskNode] = {}

    def _gen_task_id(self) -> int:
        self._task_counter += 1
        return self._task_counter

    # ── download from WebUI ──────────────────────────────────────

    async def web_download(
        self,
        chat_id_or_link: str,
        start_id: int = 0,
        end_id: int = 0,
        download_filter: str = "",
    ) -> dict:
        """Start a download task from WebUI (equivalent to Bot /download)."""
        generation = self._generation
        if (
            not self.client
            or self._recovering
            or self._auth_required
            or self.app.unresponsive_operations
        ):
            return {"ok": False, "error": "账号不可用或正在恢复，请稍后重试。"}

        from module.pyrogram_extension import parse_link
        from utils.format import extract_info_from_link

        location = extract_info_from_link(chat_id_or_link)
        if location.topic_id or location.comment_id:
            return await self.web_link_task(
                chat_id_or_link,
                "comments" if location.comment_id else "topic",
                start_id=start_id,
                end_id=end_id,
                filter_str=download_filter,
            )

        resolved_chat_id, _, _ = await self._read(
            parse_link(self.client, chat_id_or_link)
        )
        if not resolved_chat_id:
            try:
                resolved_chat_id = int(chat_id_or_link)
            except ValueError:
                return {"ok": False, "error": f"Cannot resolve: {chat_id_or_link}"}

        try:
            entity = await self._read(self.client.get_chat(resolved_chat_id))
        except Exception as e:
            return {"ok": False, "error": f"Cannot get chat: {e}"}

        limit = 0
        if end_id and end_id > start_id:
            limit = end_id - start_id + 1

        chat_download_config = ChatDownloadConfig()
        chat_download_config.last_read_message_id = start_id
        if download_filter:
            chat_download_config.download_filter = download_filter

        task_id = self._gen_task_id()
        node = TaskNode(
            chat_id=entity.id,
            limit=limit,
            start_offset_id=start_id,
            end_offset_id=end_id,
            download_filter=download_filter or None,
            task_id=task_id,
        )
        if not self._accepts_work(generation):
            return {"ok": False, "error": "账号状态已变化，请检查任务列表后重试。"}
        self._active_tasks[task_id] = node
        self._task_history[task_id] = node

        self._spawn(
            lambda: self._download_chat_task(self.client, chat_download_config, node),
            "producer:" + str(task_id),
        )

        chat_title = getattr(entity, "title", None) or str(entity.id)
        return {
            "ok": True,
            "task_id": task_id,
            "chat_title": chat_title,
            "range": f"{start_id} - {end_id or 'latest'}",
        }

    # ── forward from WebUI ───────────────────────────────────────

    async def web_forward(
        self,
        from_chat_link: str,
        to_chat_link: str,
        start_id: int = 0,
        end_id: int = 0,
        download_filter: str = "",
    ) -> dict:
        """Start a forward task from WebUI (equivalent to Bot /forward)."""
        generation = self._generation
        if (
            not self.client
            or self._recovering
            or self._auth_required
            or self.app.unresponsive_operations
        ):
            return {"ok": False, "error": "账号不可用或正在恢复，请稍后重试。"}

        from module.pyrogram_extension import parse_link
        from utils.format import extract_info_from_link

        location = extract_info_from_link(from_chat_link)
        if location.topic_id or location.comment_id:
            return await self.web_link_task(
                from_chat_link,
                "comments" if location.comment_id else "topic",
                to_chat_link,
                start_id,
                end_id,
                download_filter,
            )
        src_chat_id, _, _ = await self._read(parse_link(self.client, from_chat_link))
        dst_chat_id, _, topic_id = await self._read(
            parse_link(self.client, to_chat_link)
        )

        if not src_chat_id or not dst_chat_id:
            return {"ok": False, "error": "Cannot resolve source or destination chat"}

        limit = 0
        if end_id and end_id > start_id:
            limit = end_id - start_id + 1

        try:
            src_entity = await self._read(self.client.get_chat(src_chat_id))
            dst_entity = await self._read(self.client.get_chat(dst_chat_id))
        except Exception as e:
            return {"ok": False, "error": f"Cannot get chat info: {e}"}

        task_id = self._gen_task_id()
        node = TaskNode(
            chat_id=src_entity.id,
            upload_telegram_chat_id=dst_entity.id,
            limit=limit,
            start_offset_id=start_id,
            end_offset_id=end_id,
            download_filter=download_filter or None,
            task_type=TaskType.Forward,
            task_id=task_id,
            topic_id=topic_id or 0,
        )
        node.upload_user = self.client
        if not self._accepts_work(generation):
            return {"ok": False, "error": "账号状态已变化，请检查任务列表后重试。"}
        self._active_tasks[task_id] = node
        self._task_history[task_id] = node

        chat_download_config = ChatDownloadConfig()
        chat_download_config.last_read_message_id = start_id
        if download_filter:
            chat_download_config.download_filter = download_filter

        self._spawn(
            lambda: self._download_chat_task(self.client, chat_download_config, node),
            "producer:" + str(task_id),
        )

        src_title = getattr(src_entity, "title", None) or str(src_entity.id)
        dst_title = getattr(dst_entity, "title", None) or str(dst_entity.id)
        return {
            "ok": True,
            "task_id": task_id,
            "from": src_title,
            "to": dst_title,
            "range": f"{start_id} - {end_id or 'latest'}",
        }

    # ── listen forward from WebUI ────────────────────────────────

    _listen_tasks: Dict[str, TaskNode] = {}

    async def web_listen_forward(
        self,
        from_chat_link: str,
        to_chat_link: str,
        download_filter: str = "",
    ) -> dict:
        """Start a listen-forward task (equivalent to Bot /listen_forward)."""
        generation = self._generation
        if (
            not self.client
            or self._recovering
            or self._auth_required
            or self.app.unresponsive_operations
        ):
            return {"ok": False, "error": "账号不可用或正在恢复，请稍后重试。"}

        from module.pyrogram_extension import parse_link

        src_chat_id, _, _ = await self._read(parse_link(self.client, from_chat_link))
        dst_chat_id, _, topic_id = await self._read(
            parse_link(self.client, to_chat_link)
        )

        if not src_chat_id or not dst_chat_id:
            return {"ok": False, "error": "Cannot resolve source or destination chat"}

        key = f"{src_chat_id}_{dst_chat_id}"
        if key in self._listen_tasks:
            return {"ok": False, "error": "Already listening on this pair"}

        task_id = self._gen_task_id()
        node = TaskNode(
            chat_id=src_chat_id,
            upload_telegram_chat_id=dst_chat_id,
            download_filter=download_filter or None,
            task_type=TaskType.ListenForward,
            task_id=task_id,
            topic_id=topic_id or 0,
        )
        node.upload_user = self.client
        node.is_running = True
        if not self._accepts_work(generation):
            return {"ok": False, "error": "账号状态已变化，请检查任务列表后重试。"}
        self._listen_tasks[key] = node
        if not self._accepts_work(generation):
            return {"ok": False, "error": "账号状态已变化，请检查任务列表后重试。"}
        self._active_tasks[task_id] = node
        self._task_history[task_id] = node

        return {"ok": True, "task_id": task_id, "key": key}

    async def web_stop_listen(self, key: str) -> dict:
        node = self._listen_tasks.pop(key, None)
        if node:
            node.stop_transmission()
            self._task_history[node.task_id] = node
            self._active_tasks.pop(node.task_id, None)
            return {"ok": True}
        return {"ok": False, "error": "Not found"}

    # ── download single link ─────────────────────────────────────

    async def web_download_link(
        self, link: str, scope: str = "auto", **options
    ) -> dict:
        return await self.web_link_task(link, scope, **options)

    # ── task management ──────────────────────────────────────────

    def web_get_runtime_health(self) -> dict:
        """Read cached capability and worker observations; never issue network IO."""
        gateway = getattr(self.bot_instance, "poller", None)
        polling = (
            gateway.runtime_health()
            if gateway
            else {"ready": False, "state": "unavailable"}
        )
        now = time.monotonic()
        workers = list(self.tasks)
        downloads = sum(
            not task.done() and task.get_name().startswith("download:")
            for task in workers
        )
        uploads = sum(
            not task.done() and task.get_name().startswith("upload:")
            for task in workers
        )
        connected = bool(self.client and getattr(self.client, "is_connected", False))
        rpc_age = (
            now - self._last_rpc_success if self._last_rpc_success is not None else None
        )
        monitor_alive = (
            (self._monitor_task is None or not self._monitor_task.done())
            and self._last_monitor_tick is not None
            and (now - self._last_monitor_tick
                 < self.app.health_probe_interval + self.app.rpc_timeout + 5
                 or (self._attempt_deadline is not None and now < self._attempt_deadline + 2))
        )
        ready = bool(
            self.is_running
            and connected
            and not self._recovering
            and not self._auth_required
            and not self.app.unresponsive_operations
            and downloads == self.app.max_download_task
            and uploads == self.app.max_upload_task
            and monitor_alive
            and rpc_age is not None
            and rpc_age < self.app.health_failure_timeout
            and (
                not self.account_cfg.bot_token
                or (
                    polling["ready"]
                    and self._media_rpc_ready
                    and self.bot_instance.reply_task
                    and not self.bot_instance.reply_task.done()
                )
            )
        )
        return {
            "account_id": self.account_id,
            "ready": ready,
            "status": "ready"
            if ready
            else "auth_required"
            if self._auth_required
            else "manual_intervention"
            if self._cleanup_failed
            else "recovering"
            if self._recovering
            else "unavailable",
            "recovery_phase": self._phase,
            "recovery_attempt": self._attempt,
            "phase_age_seconds": max(0, now - self._phase_since),
            "retry_in_seconds": max(0, self._next_attempt - now) if self._next_attempt is not None else None,
            "attempt_remaining_seconds": max(0, self._attempt_deadline - now) if self._attempt_deadline is not None else None,
            "configured_scans_paused": self._configured_scans_paused,
            "user_client_connected": connected,
            "bot_polling": bool(gateway and gateway.is_running),
            "polling": polling,
            "download_workers_alive": downloads,
            "upload_workers_alive": uploads,
            "download_queue_size": self.queue.qsize(),
            "upload_queue_size": self.upload_queue.qsize(),
            "last_successful_rpc_at": self._last_rpc_success_at,
            "last_rpc_success_age_seconds": rpc_age,
            "runtime_monitor_recent": monitor_alive,
            "event_loop_delay_seconds": self._last_loop_delay,
            "status_updater_alive": bool(
                self.bot_instance
                and self.bot_instance.reply_task
                and not self.bot_instance.reply_task.done()
            ),
            "last_error_type": self._runtime_error,
            "unresponsive_operations": len(self.app.unresponsive_operations),
            "link_tasks": gateway.background_task_count if gateway else 0,
            "active_link_jobs": len(self._link_service.running)
            if self._link_service
            else 0,
            "last_bot_update_at": gateway.last_update_at.isoformat()
            if gateway and gateway.last_update_at
            else None,
            "last_successful_link_resolution": getattr(
                self.bot_instance, "last_successful_link_resolution", None
            ),
            "bot_mtproto_connected": bool(
                self.bot_instance
                and getattr(self.bot_instance, "bot_media_client", None)
                and self.bot_instance.bot_media_client.is_connected
            ),
            "bot_mtproto_usable": self._media_rpc_ready,
            "last_bot_mtproto_error_type": self._media_rpc_error,
            "last_successful_direct_media_resolution": getattr(
                self.bot_instance, "last_successful_direct_media_resolution", None
            ),
        }

    def web_get_tasks(self) -> list:
        # WebUI tasks do not have DownloadBot's status updater to retire them.
        # Bot-originated nodes are left to that updater so its final reply and
        # task-node cleanup remain a single operation.
        bot_nodes = (
            getattr(self.bot_instance, "task_node", {}) if self.bot_instance else {}
        )
        for task_id, node in list(self._active_tasks.items()):
            if (
                task_id not in bot_nodes
                and not getattr(node, "managed_link_task", False)
                and node.is_finish()
            ):
                node.is_running = False
                node.completed_at = time.time()
                self._active_tasks.pop(task_id, None)

        result = []
        # Pre-fetch download snapshot for speed/progress aggregation
        download_result = get_download_result()
        ordered_tasks = list(self._active_tasks.items()) + [
            (tid, node)
            for tid, node in self._task_history.items()
            if tid not in self._active_tasks
        ]
        for tid, node in ordered_tasks:
            if getattr(node, "managed_link_task", False):
                continue
            # Aggregate per-file stats for this task
            task_downloaded_bytes = 0
            task_total_bytes = 0
            task_speed_bps = 0
            file_count = 0

            chat_ids = list(download_result.keys())
            for chat_id in chat_ids:
                messages = download_result.get(chat_id)
                if not messages:
                    continue
                msg_ids = list(messages.keys())
                for msg_id in msg_ids:
                    entry = messages.get(msg_id)
                    if not entry:
                        continue
                    if entry.get("task_id") != tid:
                        continue
                    task_downloaded_bytes += entry.get("down_byte", 0)
                    task_total_bytes += entry.get("total_size", 0)
                    task_speed_bps += entry.get("download_speed", 0)
                    file_count += 1

            eta = (
                round((task_total_bytes - task_downloaded_bytes) / task_speed_bps)
                if task_speed_bps > 0 and task_downloaded_bytes < task_total_bytes
                else 0
            )

            result.append(
                {
                    "task_id": tid,
                    "chat_id": str(node.chat_id),
                    "type": node.task_type.name
                    if hasattr(node.task_type, "name")
                    else str(node.task_type),
                    "total": node.total_task,
                    "downloaded": node.success_download_task,
                    "failed": node.failed_download_task,
                    "skipped": node.skip_download_task,
                    "last_reason": node.last_download_reason or None,
                    "completed_at": node.completed_at,
                    "forwarded": node.success_forward_task,
                    "running": node.is_running,
                    "stopped": node.is_stop_transmission,
                    "downloaded_bytes": task_downloaded_bytes,
                    "total_bytes": task_total_bytes,
                    "speed_bps": int(task_speed_bps),
                    "speed_display": format_byte(int(task_speed_bps)) + "/s",
                    "eta_seconds": eta,
                    "active_files": file_count,
                }
            )
        if getattr(self, "_link_service", None) is not None:
            result.extend(self._link_service.snapshot())
        return result

    def web_stop_task(self, task_id: int) -> dict:
        node = self._active_tasks.get(task_id)
        if not node:
            return {"ok": False, "error": "Task not found"}
        service = self._link_service
        if getattr(node, "managed_link_task", False) and service is not None:
            self._loop.call_soon_threadsafe(service.request_pause, task_id)
            return {"ok": True}
        node.stop_transmission()
        for task, current_node in list(self._inflight.items()):
            if current_node is node:
                self._control_cancellations.add(task)
                self._loop.call_soon_threadsafe(task.cancel)
        return {"ok": True}

    # ── get chat info ────────────────────────────────────────────

    async def web_get_chat_info(self, chat_id_or_link: str) -> dict:
        if (
            not self.client
            or self._recovering
            or self._auth_required
            or self.app.unresponsive_operations
        ):
            return {"ok": False, "error": "账号不可用或正在恢复，请稍后重试。"}

        from module.pyrogram_extension import parse_link

        resolved_id, _, _ = await self._read(parse_link(self.client, chat_id_or_link))
        if not resolved_id:
            try:
                resolved_id = int(chat_id_or_link)
            except ValueError:
                return {"ok": False, "error": f"Cannot resolve: {chat_id_or_link}"}

        try:
            chat = await self._read(self.client.get_chat(resolved_id))
            return {
                "ok": True,
                "chat": {
                    "id": chat.id,
                    "title": getattr(chat, "title", None) or "",
                    "username": getattr(chat, "username", None) or "",
                    "type": str(chat.type),
                    "members_count": getattr(chat, "members_count", None),
                },
            }
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── config management (read/write per-account yaml) ──────────

    def web_get_config(self) -> dict:
        _y = _ryaml.YAML()
        config_path = self.manager.get_account_config_path(self.account_id)
        if not os.path.exists(config_path):
            return {}
        with open(config_path, encoding="utf-8") as f:
            return dict(_y.load(f.read()) or {})

    def web_save_config(self, data: dict) -> dict:
        if not isinstance(data, dict):
            return {"ok": False, "error": "配置必须是 JSON 对象。"}
        data = dict(data)
        if "allowed_user_ids" in data:
            try:
                data["allowed_user_ids"] = parse_user_ids(data["allowed_user_ids"])
            except ValueError as error:
                return {"ok": False, "error": str(error)}
        _y = _ryaml.YAML()
        config_path = self.manager.get_account_config_path(self.account_id)

        if os.path.exists(config_path):
            with open(config_path, encoding="utf-8") as f:
                existing = _y.load(f.read()) or {}
        else:
            existing = {}

        existing.update(data)
        with open(config_path, "w", encoding="utf-8") as f:
            _y.dump(existing, f)

        # Sync bot_token to accounts.yaml if changed
        if "bot_token" in data:
            self.manager.set_bot_token(self.account_id, data["bot_token"])
            self.account_cfg = self.manager.get_account(self.account_id)

        if self.is_running:
            self.load_config()

        if "allowed_user_ids" in data:
            self.app.config["allowed_user_ids"] = data["allowed_user_ids"]
            self.app.allowed_user_ids = _ryaml.comments.CommentedSeq(
                data["allowed_user_ids"]
            )
            if self.bot_instance:
                self.bot_instance.set_trusted_users(
                    data["allowed_user_ids"], persist=False
                )

        return {"ok": True}

    # ── chat (channel) management ────────────────────────────────

    def web_get_chats(self) -> list:
        config = self.web_get_config()
        chats = config.get("chat", [])
        return chats if isinstance(chats, list) else []

    def web_add_chat(self, chat_id: str, download_filter: str = "") -> dict:
        _y = _ryaml.YAML()
        config_path = self.manager.get_account_config_path(self.account_id)
        with open(config_path, encoding="utf-8") as f:
            config = _y.load(f.read()) or {}

        if "chat" not in config:
            config["chat"] = []

        for c in config["chat"]:
            if str(c.get("chat_id")) == str(chat_id):
                return {"ok": False, "error": "Chat already exists"}

        entry = {"chat_id": chat_id, "last_read_message_id": 0}
        if download_filter:
            entry["download_filter"] = download_filter
        config["chat"].append(entry)

        with open(config_path, "w", encoding="utf-8") as f:
            _y.dump(config, f)

        return {"ok": True}

    def web_remove_chat(self, chat_id: str) -> dict:
        _y = _ryaml.YAML()
        config_path = self.manager.get_account_config_path(self.account_id)
        with open(config_path, encoding="utf-8") as f:
            config = _y.load(f.read()) or {}

        chats = config.get("chat", [])
        config["chat"] = [c for c in chats if str(c.get("chat_id")) != str(chat_id)]

        with open(config_path, "w", encoding="utf-8") as f:
            _y.dump(config, f)

        return {"ok": True}

    def web_get_listen_forwards(self) -> list:
        result = []
        for key, node in self._listen_tasks.items():
            result.append(
                {
                    "key": key,
                    "from_chat": str(node.chat_id),
                    "to_chat": str(node.upload_telegram_chat_id),
                    "running": node.is_running,
                    "forwarded": node.success_forward_task,
                }
            )
        return result

    # ── forward to comments (equivalent to Bot /forward_to_comments) ─

    async def web_forward_to_comments(
        self,
        from_chat_link: str,
        to_chat_link: str,
        start_id: int = 0,
        end_id: int = 0,
        download_filter: str = "",
    ) -> dict:
        """Forward messages to a discussion/comment section.

        Same as web_forward but resolves the discussion message
        from the target link's message_id so replies land in comments.
        """
        generation = self._generation
        if (
            not self.client
            or self._recovering
            or self._auth_required
            or self.app.unresponsive_operations
        ):
            return {"ok": False, "error": "账号不可用或正在恢复，请稍后重试。"}

        from module.pyrogram_extension import parse_link

        src_chat_id, _, _ = await self._read(parse_link(self.client, from_chat_link))
        dst_chat_id, target_msg_id, topic_id = await self._read(
            parse_link(self.client, to_chat_link)
        )

        if not src_chat_id or not dst_chat_id:
            return {"ok": False, "error": "Cannot resolve source or destination chat"}

        limit = 0
        if end_id and end_id > start_id:
            limit = end_id - start_id + 1

        try:
            src_entity = await self._read(self.client.get_chat(src_chat_id))
            await self._read(self.client.get_chat(dst_chat_id))
        except Exception as e:
            return {"ok": False, "error": f"Cannot get chat info: {e}"}

        task_id = self._gen_task_id()
        node = TaskNode(
            chat_id=src_entity.id,
            upload_telegram_chat_id=dst_chat_id,
            limit=limit,
            start_offset_id=start_id,
            end_offset_id=end_id,
            download_filter=download_filter or None,
            task_type=TaskType.Forward,
            task_id=task_id,
            topic_id=topic_id or 0,
        )
        node.upload_user = self.client

        # Resolve discussion message so forwards land in comments
        if target_msg_id:
            try:
                node.reply_to_message = await self._read(
                    self.client.get_discussion_message(dst_chat_id, target_msg_id)
                )
            except Exception as e:
                return {
                    "ok": False,
                    "error": f"Cannot get discussion message: {e}",
                }

        if not self._accepts_work(generation):
            return {"ok": False, "error": "账号状态已变化，请检查任务列表后重试。"}
        self._active_tasks[task_id] = node
        self._task_history[task_id] = node

        chat_download_config = ChatDownloadConfig()
        chat_download_config.last_read_message_id = start_id
        if download_filter:
            chat_download_config.download_filter = download_filter

        self._spawn(
            lambda: self._download_chat_task(self.client, chat_download_config, node),
            "producer:" + str(task_id),
        )

        src_title = getattr(src_entity, "title", None) or str(src_entity.id)
        return {
            "ok": True,
            "task_id": task_id,
            "from": src_title,
            "range": f"{start_id} - {end_id or 'latest'}",
        }

    # ── add runtime download filter ──────────────────────────────

    def web_add_filter(self, filter_str: str) -> dict:
        """Add/replace the runtime download filter (equivalent to Bot /add_filter)."""
        from datetime import datetime

        from module.filter import Filter
        from utils.format import replace_date_time

        resolved = replace_date_time(filter_str)
        f = Filter()
        # Set dummy meta_data so check_filter can validate the expression
        dummy_meta = MetaData(datetime(2022, 8, 5, 14, 35, 12), 0, "", 0, 0, 0, "", 0)
        f.set_meta_data(dummy_meta)
        ok, err = f.check_filter(resolved)
        if not ok:
            return {"ok": False, "error": err or "Invalid filter expression"}

        # Store on the bot instance if running, otherwise just validate
        if self.bot_instance:
            self.bot_instance.download_filter = [filter_str]
        return {"ok": True, "filter": filter_str}

    # ── toggle cleanup after upload ──────────────────────────────

    def web_toggle_cleanup(self, enabled: bool) -> dict:
        """Toggle delete-after-forward/upload (equivalent to Bot /cleanup on|off)."""
        self.app.after_upload_telegram_delete = enabled
        self.app.config["after_upload_telegram_delete"] = enabled
        return {
            "ok": True,
            "cleanup_enabled": enabled,
        }

    def web_get_cleanup_status(self) -> dict:
        """Get current cleanup toggle state."""
        return {
            "ok": True,
            "cleanup_enabled": self.app.after_upload_telegram_delete,
        }

    # ── forward folder cleanup ───────────────────────────────────

    def web_forward_clean(self) -> dict:
        """Clean forward folders (equivalent to Bot /forward-clean)."""
        forward_root = self.app.forward_save_path
        forward_temp = self.app.forward_temp_path
        os.makedirs(forward_root, exist_ok=True)
        os.makedirs(forward_temp, exist_ok=True)
        freed = clear_dir_contents(forward_root)
        return {
            "ok": True,
            "freed_bytes": freed,
            "freed_display": format_byte(freed),
        }

    # ── forward folder size limit ────────────────────────────────

    def web_forward_limit(self, size_str: str) -> dict:
        """Set forward folder size limit (equivalent to Bot /forward-limit).

        size_str: e.g. "20GB", "500MB", "off"
        """
        value = size_str.strip().lower()
        if value in ("off", "0", "disable", "none"):
            self.app.forward_max_size = 0
            self.app.config["forward_max_size"] = 0
            return {"ok": True, "limit": 0, "limit_display": "off"}

        size_bytes = parse_size_to_bytes(size_str)
        if not size_bytes or size_bytes <= 0:
            return {"ok": False, "error": f"Invalid size: {size_str}"}

        self.app.forward_max_size = size_bytes
        self.app.config["forward_max_size"] = size_bytes

        # Immediate cleanup if over limit
        os.makedirs(self.app.forward_save_path, exist_ok=True)
        total_size = get_dir_size(self.app.forward_save_path)
        freed = 0
        if total_size >= size_bytes:
            freed = cleanup_dir_by_freeing(
                self.app.forward_save_path, int(size_bytes * 0.3)
            )

        return {
            "ok": True,
            "limit": size_bytes,
            "limit_display": format_byte(size_bytes),
            "current_size": format_byte(total_size),
            "freed": format_byte(freed),
        }

    def web_get_forward_limit(self) -> dict:
        """Get current forward folder limit and usage."""
        forward_root = self.app.forward_save_path
        os.makedirs(forward_root, exist_ok=True)
        total_size = get_dir_size(forward_root)
        limit = self.app.forward_max_size
        return {
            "ok": True,
            "limit": limit,
            "limit_display": format_byte(limit) if limit else "off",
            "current_size": total_size,
            "current_size_display": format_byte(total_size),
        }

    # ══════════════════════════════════════════════════════════════
    # Download progress API (account-scoped)
    # ══════════════════════════════════════════════════════════════

    def _get_account_task_ids(self) -> set:
        """Get set of task_ids belonging to this account."""
        return set(self._active_tasks.keys())

    def get_downloads_snapshot(self) -> dict:
        """Read global download_stat, filter by this account's task_ids.

        Returns {"active": [...], "completed": [...]} with per-file info.
        """
        task_ids = self._get_account_task_ids()
        if not task_ids:
            return {"active": [], "completed": []}

        download_result = get_download_result()
        active = []
        completed = []

        # Shallow-copy the outer dict keys to avoid mutation during iteration
        chat_ids = list(download_result.keys())
        for chat_id in chat_ids:
            messages = download_result.get(chat_id)
            if not messages:
                continue
            msg_ids = list(messages.keys())
            for msg_id in msg_ids:
                entry = messages.get(msg_id)
                if not entry:
                    continue
                if entry.get("task_id") not in task_ids:
                    continue

                total_bytes = entry.get("total_size", 0)
                down_bytes = entry.get("down_byte", 0)
                speed = entry.get("download_speed", 0)
                progress = (
                    round(down_bytes / total_bytes * 100, 1) if total_bytes > 0 else 0
                )
                eta = (
                    round((total_bytes - down_bytes) / speed)
                    if speed > 0 and down_bytes < total_bytes
                    else 0
                )

                item = {
                    "message_id": msg_id,
                    "chat_id": str(chat_id),
                    "file_name": os.path.basename(entry.get("file_name", "")),
                    "file_path": entry.get("file_name", ""),
                    "total_bytes": total_bytes,
                    "downloaded_bytes": down_bytes,
                    "speed_bps": int(speed),
                    "progress_pct": progress,
                    "eta_seconds": eta,
                    "task_id": entry.get("task_id", 0),
                }

                if down_bytes >= total_bytes and total_bytes > 0:
                    completed.append(item)
                else:
                    active.append(item)

        return {"active": active, "completed": completed}

    def web_get_downloads_status(self) -> dict:
        """Summary status for the download monitor header."""
        snapshot = self.get_downloads_snapshot()
        active_items = snapshot["active"]
        total_speed = sum(item["speed_bps"] for item in active_items)

        state = "idle"
        if active_items:
            if get_download_state() == DownloadState.StopDownload:
                state = "paused"
            else:
                state = "running"

        return {
            "ok": True,
            "state": state,
            "active_count": len(active_items),
            "completed_count": len(snapshot["completed"]),
            "total_speed_bps": total_speed,
            "total_speed_display": format_byte(total_speed) + "/s",
        }

    def web_get_downloads_list(self) -> dict:
        """Full download list for the download monitor page."""
        snapshot = self.get_downloads_snapshot()
        return {
            "ok": True,
            "active": snapshot["active"],
            "completed": snapshot["completed"],
        }

    def web_pause_downloads(self) -> dict:
        """Pause all downloads (global state)."""
        if get_download_state() == DownloadState.Downloading:
            set_download_state(DownloadState.StopDownload)
        return {"ok": True, "state": "paused"}

    def web_continue_downloads(self) -> dict:
        """Resume all downloads (global state)."""
        if get_download_state() == DownloadState.StopDownload:
            set_download_state(DownloadState.Downloading)
        return {"ok": True, "state": "running"}
