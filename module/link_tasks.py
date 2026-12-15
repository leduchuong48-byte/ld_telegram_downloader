"""Per-account durable, bounded link jobs shared by Web and Bot.

Enumerate into SQLite before processing in message order. A restart pauses jobs;
it never silently republishes a forward whose result was not acknowledged.
"""

import asyncio
import json
import logging
import os
import secrets
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

from loguru import logger
from pyrogram import StopTransmission, raw

from module.app import DownloadStatus, ForwardStatus, TaskNode, TaskType
from module.download_stat import get_download_result
from module.pyrogram_extension import FLOOD_WAIT_EXCEPTIONS
from module.task_runtime import (
    OperationDeadlineExceeded, UnresponsiveOperation, run_with_timeout,
)
from module.transfer_events import transfer_attempt
from module.telegram_links import (
    LinkError,
    Source,
    describe_error,
    get_chat,
    resolve_source,
    rpc,
    selected_messages,
    thread_page,
)
from utils.format import extract_info_from_link
from utils.meta_data import MetaData


ITEM_PAGE_SIZE = 50
ITEM_STATUS_FILTERS = {
    "pending": ("pending",),
    "active": ("downloading", "forwarding"),
    "done": ("done",),
    "failed": ("failed",),
    "skipped": ("skipped",),
    "uncertain": ("uncertain",),
}


class JobStore:
    def __init__(self, path):
        self.path = str(Path(path).resolve())
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=0.2)
        os.chmod(self.path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
          CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY, request TEXT NOT NULL, source TEXT NOT NULL,
            status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
            cursor INTEGER NOT NULL DEFAULT 0, upper_id INTEGER NOT NULL DEFAULT 0,
            scanned INTEGER NOT NULL DEFAULT 0, transfer_mode TEXT NOT NULL DEFAULT 'native');
          CREATE TABLE IF NOT EXISTS items (
            job INTEGER NOT NULL, id INTEGER NOT NULL, group_id TEXT NOT NULL,
            random_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            path TEXT NOT NULL DEFAULT '', PRIMARY KEY(job,id));
        """
        )
        if "transfer_mode" not in {
            row[1] for row in self.db.execute("PRAGMA table_info(jobs)")
        }:
            self.db.execute(
                "ALTER TABLE jobs ADD COLUMN transfer_mode TEXT NOT NULL DEFAULT 'native'"
            )
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}
        for name in ("created_at", "updated_at", "last_progress_at"):
            if name not in columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN " + name + " REAL")
        if "submission_key" not in columns:
            self.db.execute("ALTER TABLE jobs ADD COLUMN submission_key TEXT")
        self.db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS jobs_submission_key ON jobs(submission_key) WHERE submission_key IS NOT NULL"
        )
        with self.db:
            self.db.execute(
                "UPDATE jobs SET status='paused' WHERE status IN ('scanning','running','waiting')"
            )
            self.db.execute(
                "UPDATE items SET status='uncertain' WHERE status='forwarding'"
            )
            self.db.execute(
                "UPDATE items SET status='pending' WHERE status='downloading'"
            )

    def job(self, task_id):
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (task_id,)).fetchone()

    def jobs(self):
        return self.db.execute(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT 200"
        ).fetchall()

    def update(self, task_id, **fields):
        if not set(fields) <= {
            "status",
            "error",
            "cursor",
            "upper_id",
            "scanned",
            "transfer_mode",
            "last_progress_at",
        }:
            raise ValueError("unknown job field")
        with self.db:
            fields["updated_at"] = time.time()
            self.db.execute(
                "UPDATE jobs SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?",
                (*fields.values(), task_id),
            )

    def page(self, task_id, messages, cursor, upper):
        with self.db:
            for message in messages:
                self.db.execute(
                    "INSERT OR IGNORE INTO items(job,id,group_id,random_id) VALUES(?,?,?,?)",
                    (
                        task_id,
                        message.id,
                        str(message.media_group_id or ""),
                        secrets.randbits(63),
                    ),
                )
            self.db.execute(
                "UPDATE jobs SET cursor=?,upper_id=?,last_progress_at=?,updated_at=? WHERE id=?",
                (cursor, upper, time.time(), time.time(), task_id),
            )

    def mark(self, task_id, ids, status, path=""):
        with self.db:
            self.db.executemany(
                "UPDATE items SET status=?,path=? WHERE job=? AND id=?",
                [(status, path, task_id, mid) for mid in ids],
            )
            self.db.execute(
                "UPDATE jobs SET updated_at=?,last_progress_at=? WHERE id=?",
                (time.time(), time.time(), task_id),
            )

    def counts(self, task_id):
        return dict(
            self.db.execute(
                "SELECT status,COUNT(*) FROM items WHERE job=? GROUP BY status",
                (task_id,),
            )
        )


class LinkTaskService:
    def __init__(self, owner):
        self.owner = owner
        self.store = JobStore(
            str(
                Path(owner.manager.configs_dir)
                / (owner.account_id + "_link_tasks.sqlite")
            )
        )
        self.running = {}
        self._pausing = set()
        self._closing = False
        self._generation = 0
        self._last_progress_write = {}
        self._resuming = set()
        self._last_task_id = self.store.db.execute(
            "SELECT COALESCE(MAX(id),0) FROM jobs"
        ).fetchone()[0]
        # Bound concurrent link jobs as well as per-job memory.
        self.semaphore = asyncio.Semaphore(max(1, min(owner.app.max_download_task, 3)))

    async def submit(
        self,
        link,
        scope="auto",
        to_chat="",
        start_id=0,
        end_id=0,
        filter_str="",
        idempotency_key=None,
    ):
        try:
            generation = self._generation
            if (
                self._closing
                or getattr(self.owner, "_recovering", False)
                or getattr(self.owner.app, "unresponsive_operations", None)
            ):
                raise LinkError("ACCOUNT_UNAVAILABLE", "账号尚有未结束操作，请先停止并检查账号。")
            start_id, end_id = int(start_id), int(end_id)
            if start_id < 0 or end_id < 0 or (end_id and end_id < start_id):
                raise LinkError("INVALID_RANGE", "消息范围无效，结束 ID 必须不小于起始 ID。")
            if filter_str:
                valid, error = self.owner.app.download_filter.check_filter(filter_str)
                if not valid:
                    raise LinkError("INVALID_FILTER", str(error))
            submitted = dict(
                link=link,
                scope=scope,
                to_chat=to_chat,
                start_id=start_id,
                end_id=end_id,
                filter=filter_str,
            )
            if idempotency_key is not None:
                if (
                    not isinstance(idempotency_key, str)
                    or not 1 <= len(idempotency_key) <= 128
                ):
                    raise LinkError("INVALID_REQUEST_KEY", "请求标识必须为 1–128 个字符。")
                existing = self.store.db.execute(
                    "SELECT * FROM jobs WHERE submission_key=?", (idempotency_key,)
                ).fetchone()
                if existing:
                    saved = json.loads(existing["request"])
                    if any(saved.get(key) != value for key, value in submitted.items()):
                        raise LinkError("REQUEST_KEY_CONFLICT", "请求标识已用于其他任务。")
                    return {
                        "ok": True,
                        "task_id": existing["id"],
                        "already_submitted": True,
                    }
            source = await self._bounded(
                resolve_source(self.owner.client, link, scope), scale=3
            )
            destination, target_topic = 0, 0
            if to_chat:
                target = extract_info_from_link(to_chat)
                if not target.group_id or target.comment_id:
                    raise LinkError("INVALID_DESTINATION", "目标请使用 me、群链接或群话题链接。")
                chat = await self._bounded(get_chat(self.owner.client, target.group_id))
                destination = chat.id
                target_topic = target.topic_id or 0
                if not target_topic and target.post_id:
                    if not getattr(chat, "is_forum", False):
                        raise LinkError("INVALID_DESTINATION", "普通消息链接不是转发目标，请使用聊天链接。")
                    target_topic = target.post_id
                if target_topic and not getattr(chat, "is_forum", False):
                    raise LinkError("INVALID_DESTINATION", "目标聊天不是话题群。")
            request = dict(
                link=link,
                scope=scope,
                to_chat=to_chat,
                start_id=start_id,
                end_id=end_id,
                filter=filter_str,
                destination=destination,
                target_topic=target_topic,
            )
            self._check_generation(generation)
            # Do not duplicate an active job submitted twice through Web/Bot.
            encoded = json.dumps(request, sort_keys=True)
            existing = self.store.db.execute(
                "SELECT id,submission_key FROM jobs WHERE request=? AND status IN ('scanning','running','waiting')",
                (encoded,),
            ).fetchone()
            if existing:
                if idempotency_key and existing["submission_key"] == idempotency_key:
                    return {
                        "ok": True,
                        "task_id": existing["id"],
                        "already_submitted": True,
                    }
                if idempotency_key:
                    return {
                        "ok": False,
                        "task_id": existing["id"],
                        "error_code": "ALREADY_RUNNING",
                        "error": "已有相同任务运行，请检查任务列表。",
                    }
                return {"ok": True, "task_id": existing["id"], "already_running": True}
            # Resolution awaits can interleave identical idempotent requests.
            if idempotency_key:
                existing = self.store.db.execute(
                    "SELECT id,request FROM jobs WHERE submission_key=?",
                    (idempotency_key,),
                ).fetchone()
                if existing:
                    if existing["request"] != encoded:
                        raise LinkError("REQUEST_KEY_CONFLICT", "请求标识已用于其他任务。")
                    return {
                        "ok": True,
                        "task_id": existing["id"],
                        "already_submitted": True,
                    }
            task_id = max(time.time_ns() // 1000, self._last_task_id + 1)
            self._last_task_id = task_id
            with self.store.db:
                self.store.db.execute(
                    "INSERT INTO jobs(id,request,source,status,created_at,updated_at,submission_key) VALUES(?,?,?,?,?,?,?)",
                    (
                        task_id,
                        encoded,
                        json.dumps(asdict(source)),
                        "waiting",
                        time.time(),
                        time.time(),
                        idempotency_key,
                    ),
                )
            self.launch(task_id)
            return {"ok": True, "task_id": task_id, "source": asdict(source)}
        except Exception as exc:
            code, error = describe_error(exc)
            return {"ok": False, "error_code": code, "error": error}

    async def _bounded(self, operation, scale=1):
        return await run_with_timeout(
            operation,
            min(100, self.owner.app.rpc_timeout * scale),
            pending=self.owner.app.unresponsive_operations,
        )

    def _check_generation(self, generation):
        if (
            generation != self._generation
            or self._closing
            or getattr(self.owner, "_recovering", False)
            or self.owner.app.unresponsive_operations
        ):
            raise LinkError("ACCOUNT_UNAVAILABLE", "账号连接已变化或正在停止，请检查状态后重试。")

    def launch(self, task_id):
        if task_id in self.running and not self.running[task_id].done():
            raise LinkError("TASK_ALREADY_RUNNING", "任务已经在运行。")
        if self.store.counts(task_id).get("uncertain"):
            raise LinkError("FORWARD_UNCERTAIN", "发送结果不确定，请先核对目标。")
        job = self.store.job(task_id)
        source, request = Source(**json.loads(job["source"])), json.loads(
            job["request"]
        )
        node = TaskNode(
            chat_id=source.chat_id,
            task_id=task_id,
            task_type=TaskType.Forward if request["destination"] else TaskType.Download,
            upload_telegram_chat_id=request["destination"] or None,
            topic_id=request["target_topic"],
        )
        node.application = self.owner.app
        node.transfer_account_id = self.owner.account_id
        node.progress_checkpoint = lambda: self._record_transfer_progress(task_id)
        node.link_save_base = os.path.join(
            self.owner.app.save_path, self.owner.account_id, str(source.chat_id)
        )
        node.link_temp_base = os.path.join(
            self.owner.app.temp_save_path, self.owner.account_id, str(source.chat_id)
        )
        node.source_topic_id = source.root_id if source.forum else 0
        node.discussion_root_id = source.root_id if not source.forum else 0
        node.managed_link_task = True
        node.is_running = True
        self.owner._active_tasks[task_id] = node
        self.owner._task_history[task_id] = node
        task = asyncio.create_task(self.run(task_id, source, request, node))
        self.running[task_id] = task

        def finished(result):
            if self.running.get(task_id) is result:
                # Cancellation before the coroutine starts skips its cleanup.
                if result.cancelled():
                    self._mark_paused(task_id)
                    node.is_running = False
                    node.completed_at = time.time()
                    self.owner._active_tasks.pop(task_id, None)
                self.running.pop(task_id, None)
                self._pausing.discard(task_id)
            if not result.cancelled():
                result.exception()

        task.add_done_callback(finished)

    def request_pause(self, task_id):
        task = self.running.get(task_id)
        if task and not task.done() and task_id not in self._pausing:
            self._pausing.add(task_id)
            self.owner._active_tasks[task_id].stop_transmission()
            task.cancel()
        return task

    async def pause(self, task_id):
        if task_id in self._resuming and task_id not in self.running:
            return {"ok": False, "error": "任务正在恢复，请在启动后暂停。"}
        task = self.request_pause(task_id)
        if task:
            _, pending = await asyncio.wait(
                {task}, timeout=min(3, self.owner.app.shutdown_timeout)
            )
            if pending:
                return {"ok": False, "error": "正在暂停，请等待操作结束。"}
        job = self.store.job(task_id)
        if not job:
            return {"ok": False, "error": "找不到该链接任务。"}
        if job["status"] != "paused":
            return {"ok": False, "error": "任务已结束，无法暂停。"}
        return {"ok": True, "task_id": task_id}

    def _mark_paused(self, task_id):
        with self.store.db:
            self.store.db.execute(
                "UPDATE items SET status='uncertain' WHERE job=? AND status='forwarding'",
                (task_id,),
            )
            self.store.db.execute(
                "UPDATE items SET status='pending' WHERE job=? AND status='downloading'",
                (task_id,),
            )
            self.store.db.execute(
                "UPDATE jobs SET status='paused',error='已主动暂停。',updated_at=? WHERE id=?",
                (time.time(), task_id),
            )

    def _record_transfer_progress(self, task_id):
        now = time.monotonic()
        if now - self._last_progress_write.get(task_id, 0) < 10:
            return
        self._last_progress_write[task_id] = now
        try:
            self.store.update(task_id, last_progress_at=time.time())
        except sqlite3.Error as error:
            logger.warning(
                "Progress checkpoint failed task={} error_type={}",
                task_id,
                type(error).__name__,
            )

    async def resume(self, task_id):
        if task_id in self._resuming:
            return {"ok": False, "error": "任务正在恢复，请稍后检查。"}
        self._resuming.add(task_id)
        try:
            return await self._resume(task_id)
        finally:
            self._resuming.discard(task_id)

    async def _resume(self, task_id):
        generation = self._generation
        if (
            self._closing
            or getattr(self.owner, "_recovering", False)
            or self.owner.app.unresponsive_operations
        ):
            return {"ok": False, "error": "账号正在停止或存在未结束操作。"}
        job = self.store.job(task_id)
        if not job:
            return {"ok": False, "error": "找不到该链接任务。"}
        if task_id in self.running:
            return {"ok": False, "error": "任务仍在运行，请先等待停止。"}
        if self.store.counts(task_id).get("uncertain"):
            return {"ok": False, "error": "存在发送结果不确定的消息，请先核对目标，当前任务不会自动重发。"}
        if job["status"] == "completed":
            return {"ok": False, "error": "任务已经完成。"}
        request = json.loads(job["request"])
        try:
            source = await self._bounded(
                resolve_source(self.owner.client, request["link"], request["scope"]),
                scale=3,
            )
            self._check_generation(generation)
            if task_id in self.running or self.store.counts(task_id).get("uncertain"):
                raise LinkError("TASK_ALREADY_RUNNING", "任务已启动或发送结果需要核对。")
            old = Source(**json.loads(job["source"]))
            if asdict(source) != asdict(old):
                raise LinkError("SOURCE_CHANGED", "来源位置或保护状态已变化，请重新核查。")
            self.store.mark(
                task_id,
                [
                    r["id"]
                    for r in self.store.db.execute(
                        "SELECT id FROM items WHERE job=? AND status='failed'",
                        (task_id,),
                    )
                ],
                "pending",
            )
            self.store.update(task_id, status="waiting", error="")
            self.launch(task_id)
            return {"ok": True, "task_id": task_id}
        except Exception as exc:
            code, error = describe_error(exc)
            return {"ok": False, "error_code": code, "error": error}

    async def pause_sleep(self, seconds, node):
        for _ in range(max(1, int(seconds) + 1)):
            if node.is_stop_transmission:
                raise asyncio.CancelledError()
            await asyncio.sleep(1)

    async def run(self, task_id, source, request, node):
        try:
            async with self.semaphore:
                await self.scan(task_id, source, request, node)
                self.store.update(task_id, status="running")
                failure_reason = ""
                while not node.is_stop_transmission:
                    row = self.store.db.execute(
                        "SELECT * FROM items WHERE job=? AND status='pending' ORDER BY id LIMIT 1",
                        (task_id,),
                    ).fetchone()
                    if not row:
                        break
                    if request["destination"] and row["group_id"]:
                        rows = self.store.db.execute(
                            "SELECT * FROM items WHERE job=? AND group_id=? AND status='pending' ORDER BY id",
                            (task_id, row["group_id"]),
                        ).fetchall()
                    else:
                        rows = [row]
                    node.transfer_claimed_at = time.time()
                    try:
                        await self.process(task_id, source, request, node, rows)
                        failure_reason = next(
                            (
                                node.download_reasons.get(item["id"]) or failure_reason
                                for item in rows
                                if node.download_status.get(item["id"])
                                is DownloadStatus.FailedDownload
                            ),
                            failure_reason,
                        )
                    except FLOOD_WAIT_EXCEPTIONS as exc:
                        self.store.mark(task_id, [r["id"] for r in rows], "pending")
                        wait = exc.value + self.owner.app.flood_wait_extra
                        self.store.update(
                            task_id,
                            status="waiting",
                            error=f"Telegram 要求等待 {exc.value} 秒，任务将在 {wait} 秒后继续。",
                        )
                        await self.pause_sleep(wait, node)
                        self.store.update(task_id, status="running", error="")
                counts = self.store.counts(task_id)
                status = (
                    "paused"
                    if node.is_stop_transmission
                    else "failed"
                    if counts.get("failed") or counts.get("uncertain")
                    else "completed"
                )
                error = failure_reason if status == "failed" else ""
                if status == "paused":
                    self._mark_paused(task_id)
                    return
                self.store.update(
                    task_id,
                    status=status,
                    error=error or ("部分媒体失败，请恢复任务重试。" if status == "failed" else ""),
                )
        except asyncio.CancelledError:
            self._mark_paused(task_id)
        except Exception as exc:
            with self.store.db:
                self.store.db.execute(
                    "UPDATE items SET status='failed' WHERE job=? AND status='downloading'",
                    (task_id,),
                )
                self.store.db.execute(
                    "UPDATE items SET status='uncertain' WHERE job=? AND status='forwarding'",
                    (task_id,),
                )
            code, error = describe_error(exc)
            logging.getLogger(__name__).warning(
                "Telegram link task %s failed: %s", task_id, code, exc_info=True
            )
            self.store.update(task_id, status="failed", error=code + ": " + error)
            node.last_download_reason = error
        finally:
            node.is_running = False
            node.completed_at = time.time()
            self.owner._active_tasks.pop(task_id, None)

    async def scan(self, task_id, source, request, node):
        job = self.store.job(task_id)
        if job["scanned"]:
            return
        self.store.update(task_id, status="scanning")
        cursor, upper = job["cursor"], job["upper_id"] or request["end_id"]
        first_page = not job["upper_id"]
        while not node.is_stop_transmission:
            try:
                if source.scope in ("message", "album"):
                    messages = await self._bounded(
                        selected_messages(self.owner.client, source)
                    )
                    next_cursor, highest = 0, max((m.id for m in messages), default=0)
                else:
                    messages, next_cursor, highest = await self._bounded(
                        thread_page(self.owner.client, source, cursor, upper)
                    )
                if first_page:
                    upper = (
                        min(upper, highest) if upper and highest else upper or highest
                    )
                    first_page = False
                messages = [
                    m
                    for m in messages
                    if m.id <= upper
                    and (not request["start_id"] or m.id >= request["start_id"])
                    and (not request["end_id"] or m.id <= request["end_id"])
                ]
                self.store.page(task_id, messages, next_cursor, upper)
                if (
                    source.scope in ("message", "album")
                    or not next_cursor
                    or (cursor and next_cursor >= cursor)
                    or (request["start_id"] and next_cursor <= request["start_id"])
                ):
                    self.store.update(task_id, scanned=1)
                    return
                cursor = next_cursor
            except Exception as exc:
                if "Flood" in type(exc).__name__ and hasattr(exc, "value"):
                    await self.pause_sleep(exc.value, node)
                else:
                    raise
        raise asyncio.CancelledError()

    async def process(self, task_id, source, request, node, rows):
        client = self.owner.client
        ids = [r["id"] for r in rows]
        messages = await self._bounded(
            client.get_messages(chat_id=source.chat_id, message_ids=ids)
        )
        kept = []
        from module.pyrogram_extension import set_meta_data

        for message in messages:
            if not message or message.empty or message.service or not message.media:
                if message:
                    self.store.mark(task_id, [message.id], "skipped")
                continue
            if request["filter"]:
                meta = MetaData()
                set_meta_data(meta, message, message.caption)
                self.owner.app.download_filter.set_meta_data(meta)
                if not self.owner.app.download_filter.exec(request["filter"]):
                    self.store.mark(task_id, [message.id], "skipped")
                    continue
            kept.append(message)
        kept_ids = [m.id for m in kept]
        self.store.mark(
            task_id,
            [mid for mid in ids if mid not in [m.id for m in messages if m]],
            "skipped",
        )
        if not kept:
            return
        node.total_task += len(kept)
        if request["destination"]:
            if (
                source.protected
                or any(getattr(m, "has_protected_content", False) for m in kept)
                or self.store.job(task_id)["transfer_mode"] == "download_upload"
            ):
                await self.reupload(task_id, request, node, kept)
                return
            source_peer = await self._bounded(client.resolve_peer(source.chat_id))
            destination_peer = await self._bounded(
                client.resolve_peer(request["destination"])
            )
            self.store.mark(task_id, kept_ids, "forwarding")
            try:
                random_by_id = {r["id"]: r["random_id"] for r in rows}
                size = sum(
                    getattr(getattr(m, getattr(m.media, "value", ""), None), "file_size", 0) or 0
                    for m in kept
                )
                with transfer_attempt(node, "forward", kept_ids, size):
                    await run_with_timeout(
                        client.invoke(
                            raw.functions.messages.ForwardMessages(
                                from_peer=source_peer,
                                to_peer=destination_peer,
                                id=kept_ids,
                                random_id=[random_by_id[mid] for mid in kept_ids],
                                top_msg_id=request["target_topic"]
                                if request["target_topic"] != 1
                                else None,
                            ),
                            sleep_threshold=0,
                            retries=0,
                            timeout=35,
                        ),
                        timeout=self.owner.app.rpc_timeout,
                        pending=self.owner.app.unresponsive_operations,
                        deadline_error=OperationDeadlineExceeded,
                    )
            except (OSError, StopTransmission) as exc:
                self.store.mark(task_id, kept_ids, "uncertain")
                reason = (
                    "转发超过总时限"
                    if isinstance(exc, OperationDeadlineExceeded)
                    else f"转发未获确认（{type(exc).__name__}）"
                )
                raise LinkError(
                    "FORWARD_UNCERTAIN", f"{reason}。发送结果待核对，请检查目标。"
                ) from exc
            except Exception as exc:
                if type(exc).__name__ == "ChatForwardsRestricted":
                    self.store.mark(task_id, kept_ids, "pending")
                    await self.reupload(task_id, request, node, kept)
                    return
                self.store.mark(
                    task_id,
                    kept_ids,
                    "pending" if isinstance(exc, FLOOD_WAIT_EXCEPTIONS) else "failed",
                )
                raise
            self.store.mark(task_id, kept_ids, "done")
            node.stat_forward(ForwardStatus.SuccessForward, len(kept))
        else:
            from media_downloader import download_media

            for message in kept:
                if node.is_stop_transmission:
                    return
                self.store.mark(task_id, [message.id], "downloading")
                status, path = await download_media(
                    client,
                    message,
                    self.owner.app.media_types,
                    self.owner.app.file_formats,
                    node,
                )
                if status is DownloadStatus.Downloading:
                    raise LinkError("MEDIA_BUSY", "同一来源媒体正在另一任务下载，请稍后恢复。")
                node.download_status[message.id] = status
                node.last_message_id = message.id
                node.stat(status)
                outcome = (
                    "done"
                    if status is DownloadStatus.SuccessDownload
                    else "skipped"
                    if status is DownloadStatus.SkipDownload
                    else "failed"
                )
                self.store.mark(task_id, [message.id], outcome, path or "")

    async def reupload(self, task_id, request, node, messages):
        """Retain the existing download/upload fallback, with explicit delivery state."""
        from media_downloader import download_media
        from module.pyrogram_extension import (
            _upload_signal_message, get_media_obj, upload_media_attempt,
        )

        client = self.owner.client
        self.store.update(task_id, transfer_mode="download_upload")
        ids = [m.id for m in messages]
        uploads = []
        for message in messages:
            if node.is_stop_transmission:
                raise asyncio.CancelledError()
            self.store.mark(task_id, [message.id], "downloading")
            media_type = message.media.value
            status, path = await download_media(
                client, message, [media_type], {media_type: ["all"]}, node
            )
            if (
                status
                not in (DownloadStatus.SuccessDownload, DownloadStatus.SkipDownload)
                or not path
            ):
                self.store.mark(task_id, [message.id], "failed")
                raise LinkError(
                    "FALLBACK_DOWNLOAD_FAILED",
                    f"回传下载失败。{node.download_reasons.get(message.id, '所需文件不可用。')}",
                )
            self.store.mark(task_id, [message.id], "pending", path)
            uploads.append((message, path))
        self.store.mark(task_id, ids, "forwarding")
        try:
            if len(uploads) == 1:
                message, path = uploads[0]
                await _upload_signal_message(
                    client, client, self.owner.app, node, request["destination"],
                    message, path, caption=message.caption,
                )
            else:
                media = [
                    get_media_obj(m, path, caption=m.caption) for m, path in uploads
                ]
                if any(m is None for m in media):
                    raise LinkError("UNSUPPORTED_ALBUM", "媒体组包含不支持上传的类型。")
                await upload_media_attempt(
                    lambda: client.send_media_group(
                        request["destination"],
                        media,
                        message_thread_id=request["target_topic"]
                        if request["target_topic"] != 1
                        else None,
                    ),
                    self.owner.app, node, ids, tuple(path for _, path in uploads),
                )
        except (OSError, StopTransmission) as exc:
            self.store.mark(task_id, ids, "uncertain")
            reason = (
                "上传超过总时限"
                if isinstance(exc, OperationDeadlineExceeded)
                else f"上传未获确认（{type(exc).__name__}）"
            )
            raise LinkError(
                "UPLOAD_UNCERTAIN", f"{reason}。发送结果待核对，请检查目标。"
            ) from exc
        except Exception as exc:
            self.store.mark(
                task_id, ids, "pending" if isinstance(exc, FLOOD_WAIT_EXCEPTIONS) else "failed"
            )
            raise
        for message, path in uploads:
            self.store.mark(task_id, [message.id], "done", path)
        node.stat_forward(ForwardStatus.SuccessForward, len(messages))

    def snapshot(self):
        # Flask renders from another thread. Use its own read-only connection,
        # never the event-loop writer connection or its live transaction.
        with closing(self._read_connection()) as db:
            return self._snapshot(db)

    def _read_connection(self):
        uri = Path(self.store.path).as_uri() + "?mode=ro"
        db = sqlite3.connect(uri, uri=True)
        db.row_factory = sqlite3.Row
        return db

    def item_page(self, task_id, after, status):
        with closing(self._read_connection()) as db:
            if (
                db.execute("SELECT 1 FROM jobs WHERE id=?", (task_id,)).fetchone()
                is None
            ):
                return None
            query = "SELECT id,status,path FROM items WHERE job=? AND id>?"
            params = [task_id, after]
            if status:
                statuses = ITEM_STATUS_FILTERS[status]
                query += " AND status IN (" + ",".join("?" for _ in statuses) + ")"
                params.extend(statuses)
            rows = db.execute(
                query + " ORDER BY id LIMIT ?", (*params, ITEM_PAGE_SIZE + 1)
            ).fetchall()
        return {
            "items": [
                {
                    "message_id": row["id"],
                    "status": row["status"],
                    "file_name": os.path.basename(row["path"]),
                }
                for row in rows[:ITEM_PAGE_SIZE]
            ],
            "next_after": rows[ITEM_PAGE_SIZE - 1]["id"]
            if len(rows) > ITEM_PAGE_SIZE
            else None,
        }

    def _snapshot(self, db):
        results = []
        download_result = get_download_result()
        running_ids = set(self.running)
        pausing_ids = set(self._pausing)
        resuming_ids = set(self._resuming)
        for job in db.execute(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT 200"
        ).fetchall():
            source = json.loads(job["source"])
            request = json.loads(job["request"])
            counts = dict(
                db.execute(
                    "SELECT status,COUNT(*) FROM items WHERE job=? GROUP BY status",
                    (job["id"],),
                )
            )
            forward = bool(request["destination"])
            running = job["id"] in running_ids
            progress = []
            if running and counts.get("downloading"):
                messages = download_result.get(source["chat_id"], {})
                progress = [
                    dict(
                        message_id=row["id"],
                        file_name=os.path.basename(entry.get("file_name") or ""),
                        downloaded_bytes=entry.get("down_byte", 0),
                        total_bytes=entry.get("total_size", 0),
                        speed_bps=entry.get("download_speed", 0),
                    )
                    for row in db.execute(
                        "SELECT id FROM items WHERE job=? AND status='downloading'",
                        (job["id"],),
                    )
                    if (entry := messages.get(row["id"]))
                    and entry.get("task_id") == job["id"]
                ]
            downloaded = sum(e["downloaded_bytes"] for e in progress)
            total_bytes = sum(e["total_bytes"] for e in progress)
            speed = sum(e["speed_bps"] for e in progress)
            results.append(
                dict(
                    task_id=job["id"],
                    chat_id=str(source["chat_id"]),
                    type="Forward" if forward else "Download",
                    total=sum(counts.values()),
                    downloaded=0 if forward else counts.get("done", 0),
                    forwarded=counts.get("done", 0) if forward else 0,
                    failed=counts.get("failed", 0) + counts.get("uncertain", 0),
                    skipped=counts.get("skipped", 0),
                    running=running,
                    stopped=job["status"] == "paused",
                    status=job["status"],
                    pausing=job["id"] in pausing_ids,
                    resuming=job["id"] in resuming_ids,
                    created_at=job["created_at"],
                    updated_at=job["updated_at"],
                    last_progress_at=job["last_progress_at"],
                    last_reason=job["error"],
                    scope=source["scope"],
                    link=request.get("link", ""),
                    scanned=bool(job["scanned"]),
                    item_counts=counts,
                    active_downloads=progress,
                    transfer_mode=job["transfer_mode"],
                    source_topic_id=source["root_id"],
                    resumable=job["status"] in ("paused", "failed")
                    and not counts.get("uncertain"),
                    downloaded_bytes=downloaded,
                    total_bytes=total_bytes,
                    speed_bps=speed,
                    eta_seconds=max(0, int((total_bytes - downloaded) / speed))
                    if speed > 0
                    else 0,
                )
            )
        return results

    async def pause_all(self):
        self._generation += 1
        tasks = [self.request_pause(task_id) for task_id in list(self.running)]
        pending = set()
        if tasks:
            _, pending = await asyncio.wait(
                tasks, timeout=min(3, self.owner.app.shutdown_timeout)
            )
        for task in pending:
            self.owner.app.unresponsive_operations.add(task)
            task.add_done_callback(self.owner.app.unresponsive_operations.discard)
        # A task cancelled before its first instruction cannot run its finally block.
        if not pending:
            with self.store.db:
                self.store.db.execute(
                    "UPDATE jobs SET status='paused',updated_at=? WHERE status IN ('scanning','running','waiting')",
                    (time.time(),),
                )
                self.store.db.execute(
                    "UPDATE items SET status='uncertain' WHERE status='forwarding'"
                )
                self.store.db.execute(
                    "UPDATE items SET status='pending' WHERE status='downloading'"
                )
        else:
            raise UnresponsiveOperation("Link tasks did not stop")

    async def close(self):
        self._closing = True
        await self.pause_all()
        self.store.db.close()
