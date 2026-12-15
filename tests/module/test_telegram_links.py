import asyncio
from datetime import datetime
from dataclasses import asdict
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from pyrogram import raw, types, enums
from pyrogram.errors import PeerIdInvalid

from module.app import Application, DownloadStatus, TaskNode
from module.bot import DownloadBot
from module.link_tasks import JobStore, LinkTaskService
from module.telegram_links import (
    LinkError,
    Source,
    discussion,
    get_chat,
    in_thread,
    resolve_source,
    thread_page,
)
from utils.format import extract_info_from_link


TOPIC = "https://t.me/c/2623236300/11/11427"
COMMENT = "https://t.me/simixiaoxue2/9296?comment=144454"


def message(mid, root=0, group=None, forum=False, media=True):
    return NS(
        id=mid,
        empty=False,
        service=None,
        media=NS(value="photo") if media else None,
        media_group_id=group,
        message_thread_id=root if forum else None,
        reply_to_top_message_id=root or None,
        reply_to_message_id=None,
        has_protected_content=False,
        caption=None,
    )


def client():
    c = Mock()
    c._link_dialog_refresh = 0
    c.get_chat = AsyncMock(
        return_value=NS(id=-1002623236300, is_forum=True, has_protected_content=False)
    )
    c.resolve_peer = AsyncMock(
        return_value=raw.types.InputPeerChannel(channel_id=2623236300, access_hash=1)
    )
    c.get_messages = AsyncMock(return_value=message(11427, 11, forum=True))
    c.get_media_group = AsyncMock()
    c.invoke = AsyncMock()
    return c


class ParseLinks(unittest.TestCase):
    def test_real_topic(self):
        value = extract_info_from_link(TOPIC)
        self.assertEqual(
            (value.group_id, value.topic_id, value.post_id), (-1002623236300, 11, 11427)
        )

    def test_comment_retains_channel_post(self):
        for url in (
            COMMENT,
            COMMENT + "&single",
            COMMENT.replace("?comment=", "?single&comment="),
        ):
            value = extract_info_from_link(url)
            self.assertEqual(
                (value.group_id, value.post_id, value.comment_id),
                ("simixiaoxue2", 9296, 144454),
            )

    def test_private_comment_and_query_topic(self):
        value = extract_info_from_link(
            "https://t.me/c/2623236300/9296?single&comment=144454&thread=11"
        )
        self.assertEqual(
            (
                value.group_id,
                value.post_id,
                value.comment_id,
                value.topic_id,
                value.single,
            ),
            (-1002623236300, 9296, 144454, 11, True),
        )

    def test_bad_fields_do_not_raise_or_select_a_chat(self):
        for url in (
            "https://t.me/c/not-id/3",
            "https://t.me/x/no",
            "https://t.me/x/3?comment=",
            "https://t.me/x/3?comment=-4",
            "https://t.me/x/3?thread=0",
            "https://t.me/x/1/3?thread=2",
            "https://t.me.attacker/x/3",
            "https://t.me/x/1/2/3",
        ):
            self.assertIsNone(extract_info_from_link(url).group_id, url)


class ResolveLinks(unittest.IsolatedAsyncioTestCase):
    async def test_comment_maps_original_post_not_current_linked_chat(self):
        c = client()
        channel = NS(id=-1000000000123, has_protected_content=False)
        group = NS(id=-1000000000987, has_protected_content=False)
        c.get_chat = AsyncMock(side_effect=[channel, group])
        c.invoke.return_value = NS(
            messages=[
                NS(
                    id=144500,
                    peer_id=raw.types.PeerChannel(channel_id=987),
                    fwd_from=None,
                ),
                NS(
                    id=140000,
                    peer_id=raw.types.PeerChannel(channel_id=987),
                    fwd_from=NS(channel_post=9296),
                ),
            ]
        )
        c.get_messages.return_value = message(144454, 140000)
        result = await resolve_source(c, COMMENT)
        self.assertEqual(
            (result.chat_id, result.message_id, result.root_id),
            (-1000000000987, 144454, 140000),
        )
        query = c.invoke.await_args.args[0]
        self.assertEqual(query.msg_id, 9296)
        c.get_messages.assert_awaited_with(chat_id=-1000000000987, message_ids=144454)

    async def test_source_topic_is_not_a_separate_peer(self):
        c = client()
        value = await resolve_source(c, TOPIC)
        self.assertEqual(value.scope, "album")
        self.assertEqual(value.root_id, 11)
        c.get_messages.assert_awaited_once_with(
            chat_id=-1002623236300, message_ids=11427
        )

    async def test_topic_mismatch_is_rejected(self):
        c = client()
        c.get_messages.return_value = message(11427, 22, forum=True)
        with self.assertRaises(LinkError) as error:
            await resolve_source(c, TOPIC)
        self.assertEqual(error.exception.code, "THREAD_MISMATCH")

    async def test_single_overrides_default_album(self):
        value = await resolve_source(client(), TOPIC + "?single")
        self.assertEqual(value.scope, "message")

    async def test_empty_message_is_distinct_from_bad_link(self):
        c = client()
        c.get_messages.return_value = NS(empty=True)
        with self.assertRaises(LinkError) as error:
            await resolve_source(c, TOPIC)
        self.assertEqual(error.exception.code, "MESSAGE_MISSING")

    async def test_missing_numeric_peer_refreshes_existing_dialogs(self):
        c = client()
        chat = NS(id=-1002623236300)
        c.get_chat.side_effect = [PeerIdInvalid(), chat]

        async def dialogs():
            yield NS(chat=chat)

        c.get_dialogs = dialogs
        self.assertIs(await get_chat(c, chat.id), chat)
        self.assertEqual(c.get_chat.await_count, 2)

    async def test_thread_pagination_advances_over_non_media_and_freezes_upper(self):
        c = client()
        c.invoke.return_value = NS(messages=[NS(id=200), NS(id=100)])
        with patch(
            "module.telegram_links.utils.parse_messages",
            new=AsyncMock(
                return_value=[
                    message(199, 11, forum=True),
                    message(180, 12, forum=True),
                ]
            ),
        ):
            selected, cursor, highest = await thread_page(
                c,
                Source(-1002623236300, 11427, "topic", 11, True),
                offset=201,
                upper=200,
            )
        self.assertEqual([m.id for m in selected], [199])
        self.assertEqual((cursor, highest), (100, 200))
        query = c.invoke.await_args.args[0]
        self.assertIsInstance(query, raw.functions.messages.GetReplies)
        self.assertEqual((query.msg_id, query.offset_id, query.max_id), (11, 201, 201))

    async def test_general_keeps_ordinary_reply_threads(self):
        general = message(55, 44)
        general.raw = NS(reply_to=NS(forum_topic=False, reply_to_top_id=44))
        self.assertTrue(in_thread(general, 1, forum=True))
        self.assertFalse(in_thread(message(56, 11, forum=True), 1, forum=True))

    async def test_bounded_first_page_positions_offset_at_upper_bound(self):
        c = client()
        c.invoke.return_value = NS(messages=[])
        with patch(
            "module.telegram_links.utils.parse_messages", new=AsyncMock(return_value=[])
        ):
            await thread_page(
                c, Source(-1002623236300, 11427, "topic", 11, True), upper=11427
            )
        query = c.invoke.await_args.args[0]
        self.assertEqual((query.offset_id, query.max_id), (11428, 11428))

    async def test_comments_exclude_channel_body_root(self):
        c = client()
        c.invoke.return_value = NS(messages=[NS(id=88), NS(id=50)])
        with patch(
            "module.telegram_links.utils.parse_messages",
            new=AsyncMock(return_value=[message(50), message(88, 50)]),
        ):
            selected, _, _ = await thread_page(c, Source(-100987, 88, "comments", 50))
        self.assertEqual([m.id for m in selected], [88])


class DurableJobs(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        app = Application("unused", "unused")
        app.save_path = self.temp.name
        self.owner = NS(
            account_id="test",
            manager=NS(configs_dir=self.temp.name),
            app=app,
            client=client(),
            _active_tasks={},
            _task_history={},
        )
        self.service = LinkTaskService(self.owner)

    async def asyncTearDown(self):
        await self.service.close()
        self.temp.cleanup()

    def test_page_replay_does_not_duplicate_or_reset_completed_item(self):
        store = self.service.store
        store.db.execute(
            "INSERT INTO jobs(id,request,source,status) VALUES(1,'{}','{}','scanning')"
        )
        store.page(1, [message(7), message(8)], 7, 8)
        random_before = store.db.execute(
            "SELECT random_id FROM items WHERE id=7"
        ).fetchone()[0]
        store.mark(1, [7], "done", "/test/path")
        store.page(1, [message(7), message(8)], 7, 8)
        self.assertEqual(store.counts(1), {"done": 1, "pending": 1})
        self.assertEqual(
            store.db.execute("SELECT random_id FROM items WHERE id=7").fetchone()[0],
            random_before,
        )

    async def test_whole_topic_pages_and_forwards_only_selected_messages(self):
        c = self.owner.client
        c.get_messages.side_effect = lambda **kw: [
            message(mid, 11, forum=True) for mid in kw["message_ids"]
        ]
        with patch(
            "module.link_tasks.resolve_source",
            new=AsyncMock(
                return_value=Source(-1002623236300, 11427, "topic", 11, True)
            ),
        ), patch(
            "module.link_tasks.thread_page",
            new=AsyncMock(
                side_effect=[
                    ([message(9), message(8)], 8, 9),
                    ([message(7)], 7, 7),
                    ([], 0, 0),
                ]
            ),
        ) as page:
            result = await self.service.submit(TOPIC, "topic", "me")
            await self.service.running[result["task_id"]]
        self.assertEqual(
            [call.args[0].id for call in c.invoke.await_args_list], [[7], [8], [9]]
        )
        self.assertEqual(page.await_args_list[1].args[2:], (8, 9))
        summary = self.service.snapshot()[0]
        self.assertEqual((summary["status"], summary["forwarded"]), ("completed", 3))

    async def test_download_failure_is_not_completed_and_can_be_resumed(self):
        c = self.owner.client
        c.get_messages.return_value = [message(11427)]
        with patch(
            "module.link_tasks.resolve_source",
            new=AsyncMock(return_value=Source(-1002623236300, 11427, "message")),
        ), patch(
            "module.link_tasks.selected_messages",
            new=AsyncMock(return_value=[message(11427)]),
        ), patch(
            "media_downloader.download_media",
            new=AsyncMock(return_value=(DownloadStatus.FailedDownload, None)),
        ):
            result = await self.service.submit(TOPIC)
            await self.service.running[result["task_id"]]
        self.assertEqual(self.service.snapshot()[0]["status"], "failed")
        self.assertTrue(self.service.snapshot()[0]["resumable"])

    async def test_batch_pause_and_resume_keep_completed_items_and_retry_failures(self):
        task_started = asyncio.Event()
        calls = []

        async def download(_client, media, *_args):
            calls.append(media.id)
            if calls == [1, 2]:
                return DownloadStatus.FailedDownload, None
            if calls == [1, 2, 3]:
                task_started.set()
                await asyncio.Event().wait()
            return DownloadStatus.SuccessDownload, f"/private/downloads/{media.id}.mp4"

        self.owner.client.get_messages.side_effect = lambda **kw: [
            message(mid) for mid in kw["message_ids"]
        ]
        with patch(
            "module.link_tasks.resolve_source",
            new=AsyncMock(return_value=Source(-1002623236300, 1, "topic", 11, True)),
        ), patch(
            "module.link_tasks.thread_page",
            new=AsyncMock(return_value=([message(mid) for mid in range(1, 53)], 0, 52)),
        ), patch(
            "media_downloader.download_media", side_effect=download
        ):
            task_id = (await self.service.submit(TOPIC, "topic"))["task_id"]
            await asyncio.wait_for(task_started.wait(), 2)
            snapshot = self.service.snapshot()[0]
            self.assertEqual(snapshot["status"], "running")
            self.assertEqual(
                snapshot["item_counts"],
                {
                    "done": 1,
                    "failed": 1,
                    "downloading": 1,
                    "pending": 49,
                },
            )
            first = await asyncio.to_thread(self.service.item_page, task_id, 0, "")
            self.assertEqual(len(first["items"]), 50)
            self.assertEqual(
                first["items"][0],
                {
                    "message_id": 1,
                    "status": "done",
                    "file_name": "1.mp4",
                },
            )
            second = self.service.item_page(task_id, first["next_after"], "")
            self.assertEqual([item["message_id"] for item in second["items"]], [51, 52])
            self.assertIsNone(second["next_after"])
            active = self.service.item_page(task_id, 0, "active")["items"]
            self.assertEqual(
                [(item["message_id"], item["status"]) for item in active],
                [(3, "downloading")],
            )
            self.assertTrue((await self.service.pause(task_id))["ok"])
            paused = self.service.snapshot()[0]
            self.assertEqual(paused["status"], "paused")
            self.assertEqual(paused["last_reason"], "已主动暂停。")
            self.assertFalse(paused["running"])
            self.assertTrue(paused["resumable"])
            self.assertEqual(self.service.item_page(task_id, 0, "active")["items"], [])
            self.assertTrue((await self.service.resume(task_id))["ok"])
            await self.service.running[task_id]
        self.assertEqual(calls, [1, 2, 3, *range(2, 53)])
        self.assertEqual(self.service.snapshot()[0]["item_counts"], {"done": 52})
        self.assertEqual(self.service.snapshot()[0]["status"], "completed")

    async def test_pause_persists_when_job_has_not_started(self):
        with patch(
            "module.link_tasks.resolve_source",
            new=AsyncMock(return_value=Source(-1002623236300, 1, "message")),
        ):
            task_id = (await self.service.submit(TOPIC))["task_id"]
            self.assertTrue((await self.service.pause(task_id))["ok"])
        self.assertEqual(self.service.store.job(task_id)["status"], "paused")
        self.assertNotIn(task_id, self.owner._active_tasks)

    async def test_pausing_inflight_forward_blocks_resending(self):
        sending = asyncio.Event()

        async def forward(*_args, **_kwargs):
            sending.set()
            await asyncio.Event().wait()

        self.owner.client.invoke.side_effect = forward
        self.owner.client.get_messages.return_value = [message(1)]
        with patch(
            "module.link_tasks.resolve_source",
            new=AsyncMock(return_value=Source(-1002623236300, 1, "message")),
        ), patch(
            "module.link_tasks.selected_messages",
            new=AsyncMock(return_value=[message(1)]),
        ):
            task_id = (await self.service.submit(TOPIC, to_chat="me"))["task_id"]
            await asyncio.wait_for(sending.wait(), 2)
            self.assertTrue((await self.service.pause(task_id))["ok"])
            self.assertFalse((await self.service.resume(task_id))["ok"])
        self.assertFalse(self.service.snapshot()[0]["resumable"])
        self.assertEqual(
            self.service.item_page(task_id, 0, "uncertain")["items"][0]["message_id"], 1
        )
        self.owner.client.invoke.assert_awaited_once()

    async def test_ambiguous_forward_is_never_automatically_repeated(self):
        c = self.owner.client
        c.invoke.side_effect = asyncio.TimeoutError()
        c.get_messages.return_value = [message(11427)]
        with patch(
            "module.link_tasks.resolve_source",
            new=AsyncMock(return_value=Source(-1002623236300, 11427, "message")),
        ), patch(
            "module.link_tasks.selected_messages",
            new=AsyncMock(return_value=[message(11427)]),
        ):
            result = await self.service.submit(TOPIC, to_chat="me")
            await self.service.running[result["task_id"]]
        self.assertEqual(self.service.store.counts(result["task_id"]), {"uncertain": 1})
        self.assertFalse((await self.service.resume(result["task_id"]))["ok"])
        self.assertEqual(c.invoke.await_count, 1)

    async def test_upload_deadline_keeps_delivery_uncertain_and_releases_slot(self):
        c = self.owner.client
        self.owner.app.upload_timeout = 0.02
        item = message(11427)
        item.has_protected_content = True
        item.video = None
        item.photo = NS(file_size=1)
        c.get_messages.return_value = [item]
        semaphore = asyncio.Semaphore(1)

        async def send(*_args, **_kwargs):
            async with semaphore:
                await asyncio.Future()

        c.send_photo = AsyncMock(side_effect=send)
        local_file = Path(self.temp.name) / "photo.jpg"
        local_file.write_bytes(b"x")
        with patch(
            "module.link_tasks.resolve_source",
            new=AsyncMock(return_value=Source(-1002623236300, item.id, "message")),
        ), patch(
            "module.link_tasks.selected_messages", new=AsyncMock(return_value=[item]),
        ), patch(
            "media_downloader.download_media",
            new=AsyncMock(return_value=(DownloadStatus.SuccessDownload, str(local_file))),
        ):
            result = await self.service.submit(TOPIC, to_chat="me")
            task_id = result["task_id"]
            await self.service.running[task_id]
            self.assertFalse((await self.service.resume(task_id))["ok"])
        self.assertEqual(self.service.store.counts(task_id), {"uncertain": 1})
        summary = self.service.snapshot()[0]
        self.assertIn("上传超过总时限", summary["last_reason"])
        self.assertFalse(summary["resumable"])
        c.send_photo.assert_awaited_once()
        await asyncio.wait_for(semaphore.acquire(), 0.2)
        semaphore.release()

    async def test_bot_link_handler_is_bound_to_its_own_account(self):
        bot = DownloadBot()
        bot.link_task_submit = AsyncMock(return_value={"ok": True, "task_id": 123})
        bot.link_task_service = NS(running={}, snapshot=lambda: [])
        transport = NS(send_message=AsyncMock())
        await bot.handle_link_task(
            transport, NS(text=COMMENT, chat=NS(id=42), from_user=NS(id=42))
        )
        bot.link_task_submit.assert_awaited_once_with(COMMENT)

    async def test_task_snapshot_can_be_read_from_flask_thread(self):
        self.assertEqual(await asyncio.to_thread(self.service.snapshot), [])

    async def test_range_is_applied_to_first_thread_query_and_is_inclusive(self):
        self.owner.client.get_messages.side_effect = lambda **kw: [
            message(mid, 11, forum=True) for mid in kw["message_ids"]
        ]
        with patch(
            "module.link_tasks.resolve_source",
            new=AsyncMock(
                return_value=Source(-1002623236300, 11427, "topic", 11, True)
            ),
        ), patch(
            "module.link_tasks.thread_page",
            new=AsyncMock(return_value=([message(9), message(8), message(7)], 7, 9)),
        ) as page:
            result = await self.service.submit(
                TOPIC, "topic", "me", start_id=8, end_id=9
            )
            await self.service.running[result["task_id"]]
        self.assertEqual(page.await_args.args[2:], (0, 9))
        self.assertEqual(
            [
                r[0]
                for r in self.service.store.db.execute(
                    "SELECT id FROM items WHERE job=? ORDER BY id", (result["task_id"],)
                )
            ],
            [8, 9],
        )

    async def test_failed_job_resumes_without_reenumerating_completed_manifest(self):
        from module.app import DownloadStatus

        self.owner.client.get_messages.return_value = [message(11427)]
        source = Source(-1002623236300, 11427, "message")
        with patch(
            "module.link_tasks.resolve_source", new=AsyncMock(return_value=source)
        ), patch(
            "module.link_tasks.selected_messages",
            new=AsyncMock(return_value=[message(11427)]),
        ) as selected, patch(
            "media_downloader.download_media",
            new=AsyncMock(
                side_effect=[
                    (DownloadStatus.FailedDownload, None),
                    (DownloadStatus.SuccessDownload, "/test/file"),
                ]
            ),
        ) as download:
            first = await self.service.submit(TOPIC)
            await self.service.running[first["task_id"]]
            result = await self.service.resume(first["task_id"])
            self.assertTrue(result["ok"])
            await self.service.running[first["task_id"]]
        self.assertEqual(download.await_count, 2)
        selected.assert_awaited_once()
        self.assertEqual(self.service.snapshot()[0]["status"], "completed")

    async def test_protected_source_keeps_existing_download_upload_fallback(self):
        from module.app import DownloadStatus

        media = message(11427)
        self.owner.client.get_messages.return_value = [media]
        with patch(
            "module.link_tasks.resolve_source",
            new=AsyncMock(
                return_value=Source(-1002623236300, 11427, "message", protected=True)
            ),
        ), patch(
            "module.link_tasks.selected_messages", new=AsyncMock(return_value=[media])
        ), patch(
            "media_downloader.download_media",
            new=AsyncMock(return_value=(DownloadStatus.SuccessDownload, "/test/media")),
        ), patch(
            "module.pyrogram_extension._upload_signal_message", new=AsyncMock()
        ) as upload:
            result = await self.service.submit(TOPIC, to_chat="me")
            await self.service.running[result["task_id"]]
        upload.assert_awaited_once()
        self.owner.client.invoke.assert_not_awaited()
        snapshot = self.service.snapshot()[0]
        self.assertEqual(
            (snapshot["status"], snapshot["forwarded"], snapshot["transfer_mode"]),
            ("completed", 1, "download_upload"),
        )


class RestartSafety(unittest.TestCase):
    def test_restart_pauses_jobs_and_quarantines_unacknowledged_forwards(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "tasks.sqlite")
            first = JobStore(path)
            first.db.execute(
                "INSERT INTO jobs(id,request,source,status) VALUES(1,'{}','{}','running')"
            )
            first.page(1, [message(7)], 7, 7)
            first.mark(1, [7], "forwarding")
            first.db.close()
            second = JobStore(path)
            self.assertEqual(second.job(1)["status"], "paused")
            self.assertEqual(second.counts(1), {"uncertain": 1})
            second.db.close()


class DownloadEngineRegression(unittest.IsolatedAsyncioTestCase):
    async def test_incomplete_file_is_replaced_using_the_selected_account_paths(self):
        from media_downloader import _get_media_meta, download_media
        from module.app import DownloadStatus
        from module.pyrogram_extension import reset_download_cache

        reset_download_cache()
        with tempfile.TemporaryDirectory() as folder:
            app = Application("unused", "unused")
            app.save_path = str(Path(folder) / "saved")
            app.temp_save_path = str(Path(folder) / "temporary")
            video = NS(file_name="clip.mp4", mime_type="video/mp4", file_size=4)
            media = types.Message(
                id=32123,
                chat=types.Chat(
                    id=-1002623236300, type=enums.ChatType.SUPERGROUP, title="test"
                ),
                date=datetime(2026, 10, 15),
                media=enums.MessageMediaType.VIDEO,
                video=video,
            )
            path, _, _ = await _get_media_meta(
                media.chat.id,
                media,
                video,
                "video",
                temp_base_dir=app.temp_save_path,
                save_base_dir=app.save_path,
                app_override=app,
            )
            Path(path).parent.mkdir(parents=True)
            Path(path).write_bytes(b"x")
            c = NS(name="selected-account", get_messages=AsyncMock(return_value=media))

            async def save(_message, **kwargs):
                target = Path(kwargs["file_name"])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"data")
                return str(target)

            c.download_media = AsyncMock(side_effect=save)
            node = TaskNode(chat_id=media.chat.id)
            node.application = app
            status, downloaded = await download_media(
                c, media, ["video"], {"video": ["all"]}, node
            )
            self.assertIs(status, DownloadStatus.SuccessDownload)
            self.assertEqual(Path(downloaded).read_bytes(), b"data")
            self.assertTrue(str(downloaded).startswith(app.save_path))
            c.download_media.assert_awaited_once()

    async def test_cancelled_download_does_not_poison_resume_cache(self):
        from module.pyrogram_extension import (
            record_download_status,
            reset_download_cache,
        )
        from module.app import DownloadStatus

        reset_download_cache()
        c, node, media = (
            NS(name="resume-account"),
            TaskNode(chat_id=-1002623236300),
            message(1),
        )
        calls = AsyncMock(
            side_effect=[
                asyncio.CancelledError(),
                (DownloadStatus.SuccessDownload, "/test"),
            ]
        )
        wrapped = record_download_status(calls)
        with self.assertRaises(asyncio.CancelledError):
            await wrapped(c, media, [], {}, node)
        self.assertEqual(
            await wrapped(c, media, [], {}, node),
            (DownloadStatus.SuccessDownload, "/test"),
        )


class LinkWebApi(unittest.TestCase):
    def test_account_scoped_item_details_and_pause(self):
        import module.web as web

        owner = NS(
            web_link_task_items=Mock(return_value={"items": [], "next_after": None}),
            web_pause_link_task=AsyncMock(return_value={"ok": True}),
        )
        app = web.get_flask_app()
        with asyncio.Runner() as runner, patch.dict(
            app.config, TESTING=True, LOGIN_DISABLED=True
        ), patch.object(
            web, "_get_instance", side_effect={"test": owner}.get
        ), patch.object(
            web, "_run_async", side_effect=runner.run
        ):
            with app.test_client() as http:
                url = "/account/test/tasks/link/1795878324878806/items"
                self.assertTrue(http.get(url + "?after=50&status=failed").json["ok"])
                owner.web_link_task_items.assert_called_once_with(
                    1795878324878806, 50, "failed"
                )
                self.assertEqual(http.get(url + "?after=-1").status_code, 400)
                self.assertEqual(http.get(url + "?status=bad").status_code, 400)
                self.assertEqual(
                    http.get(url.replace("/test/", "/other/")).status_code, 404
                )
                pause_url = "/account/test/tasks/pause_link"
                self.assertEqual(
                    http.post(pause_url, json={"task_id": True}).status_code, 400
                )
                self.assertTrue(
                    http.post(pause_url, json={"task_id": "1795878324878806"}).json[
                        "ok"
                    ]
                )
                owner.web_pause_link_task.assert_awaited_once_with(1795878324878806)

    def test_download_and_forward_scope_reach_the_shared_service(self):
        import module.web as web

        loop = asyncio.new_event_loop()
        owner = NS(
            web_download_link=AsyncMock(return_value={"ok": True, "task_id": 1}),
            web_link_task=AsyncMock(return_value={"ok": True, "task_id": 2}),
        )
        app = web.get_flask_app()
        with patch.dict(app.config, TESTING=True, LOGIN_DISABLED=True), patch.object(
            web, "_get_instance", return_value=owner
        ), patch.object(web, "_run_async", side_effect=loop.run_until_complete):
            with app.test_client() as http:
                result = http.post(
                    "/account/test/tasks/download_link",
                    json={"link": COMMENT, "scope": "comments"},
                )
                self.assertTrue(result.json["ok"])
                owner.web_download_link.assert_awaited_once_with(COMMENT, "comments")
                result = http.post(
                    "/account/test/tasks/forward_link",
                    json={"link": TOPIC, "to_chat": "me", "scope": "topic"},
                )
                self.assertTrue(result.json["ok"])
                owner.web_link_task.assert_awaited_once_with(
                    TOPIC, "topic", "me", 0, 0, ""
                )
                self.assertEqual(
                    http.post(
                        "/account/test/tasks/forward_link", json={"link": TOPIC}
                    ).status_code,
                    400,
                )
        loop.close()

    def test_resume_requires_valid_task_id(self):
        import module.web as web

        app = web.get_flask_app()
        with patch.dict(app.config, TESTING=True, LOGIN_DISABLED=True), patch.object(
            web, "_get_instance", return_value=NS()
        ):
            with app.test_client() as http:
                self.assertEqual(
                    http.post(
                        "/account/test/tasks/resume_link", json={"task_id": "bad"}
                    ).status_code,
                    400,
                )
