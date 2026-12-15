"""Exercise the download entry point with Pyrogram and an offline Telegram RPC."""

import asyncio
from datetime import datetime
import errno
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from tempfile import TemporaryDirectory

from pyrogram import enums, errors, raw, types
from pyrogram.file_id import FileId, FileType

from media_downloader import download_media
from module.app import Application, DownloadStatus, TaskNode, TaskType
from module.download_stat import get_download_result
from module.pyrogram_extension import HookClient, reset_download_cache
from module.resumable_download import CHUNK_SIZE, partial_path


PAYLOAD = b"".join(bytes([i]) * CHUNK_SIZE for i in range(5))
BREAK_AT = 2 * CHUNK_SIZE


def message(media_id=1, reference=b"original"):
    return types.Message(
        id=32123,
        chat=types.Chat(id=-1002623236300, type=enums.ChatType.SUPERGROUP, title="test"),
        date=datetime(2026, 10, 15),
        document=SimpleNamespace(
            file_id=FileId(
                file_type=FileType.DOCUMENT,
                dc_id=1,
                media_id=media_id,
                access_hash=2,
                file_reference=reference,
            ).encode(),
            file_unique_id=str(media_id),
            file_size=len(PAYLOAD),
            file_name="clip.bin",
            mime_type="application/octet-stream",
        ),
    )


class DownloadResumeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.app = Application("unused", "unused")
        self.app.save_path = str(root / "saved")
        self.app.temp_save_path = str(root / "temporary")
        self.source = message()
        self.client = self.make_client("resume-fixture")
        self.offsets = []
        self.session = SimpleNamespace(invoke=AsyncMock())
        self.enterContext(patch(
            "pyrogram.client.get_session", new=AsyncMock(return_value=self.session)
        ))
        self.enterContext(patch("media_downloader.RETRY_TIME_OUT", 0))
        reset_download_cache()
        self.addCleanup(get_download_result().pop, self.source.chat.id, None)

    def make_client(self, name):
        client = HookClient(name, in_memory=True)
        client.get_messages = AsyncMock(return_value=self.source)
        return client

    def node(self, task_id=1):
        node = TaskNode(chat_id=self.source.chat.id, task_id=task_id)
        node.application = self.app
        node.transfer_account_id = "stable-account"
        return node

    def part(self):
        return partial_path(
            self.app.temp_save_path, "stable-account", self.source, "document",
            self.source.document,
        )

    async def run_download(self, node, client=None):
        return await download_media(
            client or self.client, self.source, ["document"], {"document": ["all"]}, node
        )

    def reply(self, request, payload=PAYLOAD):
        self.offsets.append(request.offset)
        self.assertEqual(request.limit, CHUNK_SIZE)
        return raw.types.upload.File(
            type=raw.types.storage.FileUnknown(), mtime=0,
            bytes=payload[request.offset:request.offset + request.limit],
        )

    def assert_download(self, result, payload=PAYLOAD):
        status, target = result
        self.assertIs(status, DownloadStatus.SuccessDownload)
        self.assertEqual(sha256(Path(target).read_bytes()).digest(), sha256(payload).digest())

    async def test_retries_from_disk_after_rpc_timeout_or_stall(self):
        self.app.download_stall_timeout = 0.03
        failures = iter((TimeoutError("test RPC timeout"), None))
        blocked_offsets = []

        async def invoke(request, **_):
            if request.offset == BREAK_AT:
                try:
                    failure = next(failures)
                except StopIteration:
                    pass
                else:
                    blocked_offsets.append(request.offset)
                    if failure is not None:
                        raise failure
                    await asyncio.Future()
            return self.reply(request)

        self.session.invoke.side_effect = invoke
        self.assert_download(await self.run_download(self.node()))
        self.assertEqual(blocked_offsets, [BREAK_AT, BREAK_AT])
        self.assertEqual(self.offsets, list(range(0, len(PAYLOAD), CHUNK_SIZE)))
        self.assertFalse(self.part().exists())

    async def test_pause_and_new_task_reuse_progress_and_truncate_partial_chunk(self):
        waiting = asyncio.Event()

        async def invoke(request, **_):
            if request.offset == BREAK_AT:
                waiting.set()
                await asyncio.Future()
            return self.reply(request)

        self.session.invoke.side_effect = invoke
        node = self.node()
        node.managed_link_task = True
        task = asyncio.create_task(self.run_download(node))
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            self.assertEqual(self.part().stat().st_size, BREAK_AT)
        finally:
            node.is_stop_transmission = True
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        # A process terminated during a write can leave an incomplete trailing chunk.
        with self.part().open("ab") as output:
            output.write(b"interrupted")
        self.offsets.clear()
        self.session.invoke.side_effect = lambda request, **_: self.reply(request)
        node = self.node(task_id=2)
        progress = []
        node.progress_checkpoint = lambda: progress.append(
            get_download_result()[node.chat_id][self.source.id].copy()
        )
        self.assert_download(await self.run_download(node, self.make_client("after-restart")))
        self.assertEqual(self.offsets[0], BREAK_AT)
        self.assertEqual(progress[0]["down_byte"], BREAK_AT)
        self.assertEqual(progress[0]["download_speed"], 0)
        self.assertEqual(progress[0]["task_id"], 2)

    async def test_reference_refresh_revalidates_media_identity(self):
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                self.source = message(media_id=10 + int(replaced))
                fresh = message(media_id=20 if replaced else 10, reference=b"fresh")
                payload = PAYLOAD[::-1] if replaced else PAYLOAD
                self.client.get_messages.side_effect = [self.source, fresh]
                self.offsets.clear()

                async def invoke(request, **_):
                    if request.location.file_reference == b"fresh":
                        return self.reply(request, payload)
                    if request.offset == BREAK_AT:
                        raise errors.FileReferenceExpired()
                    return self.reply(request)

                self.session.invoke.side_effect = invoke
                node = self.node()
                node.managed_link_task = True
                node.task_type = TaskType.Forward
                node.link_save_base = str(Path(self.app.save_path) / str(replaced))
                self.assert_download(await self.run_download(node), payload)
                self.assertEqual(self.offsets[2], 0 if replaced else BREAK_AT)

    async def test_deadline_preserves_prefix_and_resume_accepts_short_final_chunk(self):
        payload = PAYLOAD[:2 * CHUNK_SIZE] + b"last chunk"
        self.source.document.file_size = len(payload)
        self.app.download_timeout = 0.2

        async def invoke(request, **_):
            if request.offset == BREAK_AT:
                await asyncio.Future()
            return self.reply(request, payload)

        self.session.invoke.side_effect = invoke
        node = self.node()
        self.assertEqual(await self.run_download(node), (DownloadStatus.FailedDownload, None))
        self.assertIn("download timeout", node.last_download_reason)
        self.assertEqual(self.part().stat().st_size, BREAK_AT)
        self.assertEqual(self.offsets, [0, CHUNK_SIZE])

        self.app.download_timeout = 5
        self.offsets.clear()
        self.session.invoke.side_effect = lambda request, **_: self.reply(request, payload)
        self.assert_download(await self.run_download(self.node(task_id=2)), payload)
        self.assertEqual(self.offsets, [BREAK_AT])

    async def test_concurrent_task_does_not_open_second_stream(self):
        waiting, release = asyncio.Event(), asyncio.Event()

        async def invoke(request, **_):
            if request.offset == BREAK_AT:
                waiting.set()
                await release.wait()
            return self.reply(request)

        self.session.invoke.side_effect = invoke
        task = asyncio.create_task(self.run_download(self.node()))
        other = self.make_client("other-session-name")
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            self.assertEqual(
                await self.run_download(self.node(task_id=2), other),
                (DownloadStatus.Downloading, None),
            )
        finally:
            release.set()
            self.assert_download(await task)
        status, _ = await self.run_download(self.node(task_id=2), other)
        self.assertIs(status, DownloadStatus.SkipDownload)
        self.assertEqual(self.offsets.count(0), 1)

    async def test_failed_cross_mount_publication_retains_complete_partial(self):
        self.session.invoke.side_effect = lambda request, **_: self.reply(request)
        replace = Path.replace
        targets = []

        def cross_mount(source, dest):
            if source == self.part():
                raise OSError(errno.EXDEV, "different mounts")
            targets.append(dest)
            self.assertFalse(dest.exists())
            raise PermissionError("test publish failure")

        with patch.object(Path, "replace", cross_mount):
            result = await self.run_download(self.node())
        self.assertIs(result[0], DownloadStatus.FailedDownload)
        self.assertEqual(self.part().stat().st_size, len(PAYLOAD))
        self.assertFalse(targets[0].exists())
        self.assertEqual(list(targets[0].parent.iterdir()), [])

        def cross_mount_retry(source, dest):
            if source == self.part():
                raise OSError(errno.EXDEV, "different mounts")
            return replace(source, dest)

        self.offsets.clear()
        with patch.object(Path, "replace", cross_mount_retry):
            self.assert_download(await self.run_download(self.node(task_id=2)))
        self.assertEqual(self.offsets, [])
        self.assertFalse(self.part().exists())
