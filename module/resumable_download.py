"""Sequential Telegram downloads with a persistent, media-specific partial."""

import asyncio
from contextlib import aclosing
import errno
import hashlib
import json
from pathlib import Path
from weakref import WeakValueDictionary

from pyrogram.file_id import FileId

CHUNK_SIZE = 1024 * 1024
_writers = WeakValueDictionary()


class DownloadSizeMismatch(ValueError):
    """The received bytes differ from the Telegram media size."""


class PartialInUse(RuntimeError):
    """Another task owns this partial, including any cancellation cleanup."""


def partial_path(root, account, message, media_type, media):
    """Identify bytes independently of the task, file reference and output name."""
    unique_id = getattr(media, "file_unique_id", None)
    size = getattr(media, "file_size", None)
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    if not (
        account and chat_id is not None and isinstance(unique_id, str) and unique_id
        and type(size) is int and size > 0 and getattr(media, "file_id", None)
    ):
        return None
    identity = (account, chat_id, message.id, media_type, unique_id, size)
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return Path(root).resolve() / ".resume-v1" / f"{key}.part"


async def _publish(part, target):
    """Publish atomically, including when the download directory is another mount."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        part.replace(target)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise

    staging = target.parent / f".{part.stem}.incoming"
    try:
        with part.open("rb") as source, staging.open("wb") as output:
            while chunk := source.read(CHUNK_SIZE):
                output.write(chunk)
                await asyncio.sleep(0)
        staging.replace(target)
    finally:
        staging.unlink(missing_ok=True)
    part.unlink()


async def download_partial(client, media, part, target, progress, attempt):
    """Write complete Telegram chunks and return after publishing the full file."""
    lock = _writers.setdefault(part, asyncio.Lock())
    if lock.locked():
        raise PartialInUse
    async with lock:
        size = media.file_size
        target = Path(target)
        part.parent.mkdir(parents=True, exist_ok=True)
        with part.open("a+b", buffering=0) as output:
            current = output.seek(0, 2)
            if current != size:
                current = current // CHUNK_SIZE * CHUNK_SIZE if current < size else 0
                output.truncate(current)
            await progress(current, size, resume_start=True)
            if current < size:
                # Pyrogram's get_file takes a chunk index and owns its RPC semaphore.
                # Close it directly so a timeout or stop releases the semaphore.
                file_id = FileId.decode(media.file_id)
                remaining_chunks = (size - current + CHUNK_SIZE - 1) // CHUNK_SIZE
                stream = client.get_file(
                    file_id, size, limit=remaining_chunks, offset=current // CHUNK_SIZE
                )
                async with aclosing(stream) as chunks:
                    async for chunk in chunks:
                        if asyncio.current_task().cancelling():
                            raise asyncio.CancelledError
                        expected = min(CHUNK_SIZE, size - current)
                        if len(chunk) != expected or expected == 0:
                            raise DownloadSizeMismatch(
                                f"Received an invalid chunk at byte {current} of {size}"
                            )
                        written = output.write(chunk)
                        if written != expected:
                            output.truncate(current)
                            raise OSError("Could not write a complete download chunk")
                        current += written
                        await progress(current, size)
                if attempt.source_error:
                    raise attempt.source_error
        if current != size or part.stat().st_size != size:
            raise DownloadSizeMismatch(f"Received {current} of {size} bytes")
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        await _publish(part, target)
