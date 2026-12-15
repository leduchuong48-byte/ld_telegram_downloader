"""Emit one structured record per attempted Telegram transfer."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
from importlib import metadata
import time

from loguru import logger
import pyrogram


@dataclass
class TransferAttempt:
    requested_at: float = field(default_factory=time.time)
    first_progress_at: float | None = None
    last_growth_at: float | None = None
    bytes_by_file: dict = field(default_factory=dict)
    source_error: Exception | None = None
    upload_paths: tuple = ()

    def progress(self, current, key=None):
        now = time.time()
        if self.first_progress_at is None:
            self.first_progress_at = now
        if current > self.bytes_by_file.get(key, 0):
            self.bytes_by_file[key] = current
            self.last_growth_at = now


active_transfer = ContextVar("active_transfer", default=None)


class DownloadErrorCapture(logging.Filter):
    """Keep RPC errors that Pyrogram's get_file logs before yielding a short file."""

    def filter(self, record):
        attempt = active_transfer.get()
        if attempt and record.funcName == "get_file" and record.exc_info:
            attempt.source_error = record.exc_info[1]
        return True


logging.getLogger("pyrogram.client").addFilter(DownloadErrorCapture())


@contextmanager
def transfer_attempt(node, direction, message_ids, size, *, upload_paths=()):
    attempt = TransferAttempt(upload_paths=upload_paths)
    token = active_transfer.set(attempt)
    started = time.monotonic()
    error = None
    try:
        yield attempt
    except BaseException as exc:
        error = exc
        raise
    finally:
        active_transfer.reset(token)
        reason = type(error).__name__ if error is not None else "success"
        if isinstance(error, asyncio.CancelledError):
            reason = "paused" if node.is_stop_transmission else "cancelled"
        logger.info(
            "telegram_transfer {}",
            json.dumps(
                {
                    "account_id": getattr(node, "transfer_account_id", None),
                    "task_id": node.task_id,
                    "message_ids": message_ids,
                    "direction": direction,
                    "size_bytes": size,
                    "claimed_at": getattr(node, "transfer_claimed_at", None),
                    "requested_at": attempt.requested_at,
                    "first_progress_at": attempt.first_progress_at,
                    "last_growth_at": attempt.last_growth_at,
                    "duration_seconds": time.monotonic() - started,
                    "reason": reason,
                    "wait_seconds": (
                        error.value
                        if reason in ("FloodWait", "FloodPremiumWait")
                        else 0
                    ),
                    "observed_bytes": sum(attempt.bytes_by_file.values()),
                    "completed_bytes": size if error is None else 0,
                },
                separators=(",", ":"),
            ),
        )


def log_transfer_config(account_id, app):
    """Record effective values and an installed VCS commit when available."""
    commit = None
    try:
        direct_url = metadata.distribution("Pyrogram").read_text("direct_url.json")
        if direct_url:
            commit = json.loads(direct_url).get("vcs_info", {}).get("commit_id")
    except (OSError, metadata.PackageNotFoundError, ValueError):
        pass
    fields = (
        "max_download_task",
        "max_download_concurrent_transmissions",
        "max_upload_task",
        "max_upload_concurrent_transmissions",
        "download_timeout",
        "download_stall_timeout",
        "upload_timeout",
        "rpc_timeout",
        "flood_wait_extra",
    )
    config = {field: getattr(app, field) for field in fields}
    config.update(
        account_id=account_id,
        pyrogram_version=pyrogram.__version__,
        pyrogram_commit=commit,
    )
    logger.info(
        "telegram_transfer_config {}", json.dumps(config, separators=(",", ":"))
    )
