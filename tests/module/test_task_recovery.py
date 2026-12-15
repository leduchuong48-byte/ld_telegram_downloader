"""Offline integration coverage for real durable job recovery and scheduling."""

import asyncio
import json
import sqlite3
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from module.app import Application
from module.link_tasks import JobStore, LinkTaskService
from module.pyrogram_extension import reset_download_cache
from module.telegram_links import Source
from tests.module.test_telegram_links import client, message


class DurableTaskRecoveryTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        application = Application("unused", "unused")
        application.save_path = application.temp_save_path = self.temp.name
        application.max_download_task = 1
        application.rpc_timeout = 0.02
        application.shutdown_timeout = 0.2
        application.media_types = []
        application.file_formats = {}
        self.owner = NS(
            account_id="fixture",
            manager=NS(configs_dir=self.temp.name),
            app=application,
            client=client(),
            _active_tasks={},
            _task_history={},
            _recovering=False,
        )
        self.owner.client.name = "recovery-fixture"
        self.service = LinkTaskService(self.owner)
        self.closed = False
        reset_download_cache()

    async def asyncTearDown(self):
        if not self.closed:
            await self.service.close()
        self.temp.cleanup()

    @staticmethod
    def media(mid):
        value = message(mid)
        value.chat = NS(id=1)
        return value

    def seed(self, task_id=1, status="paused", destination=0):
        source = Source(1, 11, "message")
        request = dict(
            link="https://t.me/fixture/11",
            scope="auto",
            to_chat="me" if destination else "",
            start_id=0,
            end_id=0,
            filter="",
            destination=destination,
            target_topic=0,
        )
        with self.service.store.db:
            self.service.store.db.execute(
                "INSERT INTO jobs(id,request,source,status) VALUES(?,?,?,?)",
                (task_id, json.dumps(request), json.dumps(asdict(source)), status),
            )
        return source

    async def complete(self, task_id):
        task = self.service.running.get(task_id)
        if task is not None:
            await asyncio.wait_for(task, timeout=0.5)

    async def test_concurrent_resume_launches_the_job_once(self):
        source = self.seed()
        resolving, release = asyncio.Event(), asyncio.Event()

        async def resolve(*_args):
            resolving.set()
            await release.wait()
            return source

        with patch(
            "module.link_tasks.resolve_source", new=AsyncMock(side_effect=resolve)
        ), patch.object(
            self.service, "launch", wraps=self.service.launch
        ) as launch, patch(
            "module.link_tasks.selected_messages", new=AsyncMock(return_value=[])
        ):
            first = asyncio.create_task(self.service.resume(1))
            await asyncio.wait_for(resolving.wait(), timeout=0.5)
            second = asyncio.create_task(self.service.resume(1))
            await asyncio.sleep(0)
            release.set()
            results = await asyncio.gather(first, second)
            await self.complete(1)
        self.assertEqual(sum(result["ok"] for result in results), 1)
        self.assertEqual(launch.call_count, 1)

    async def interrupted_submit(self, close=False, recovering=False):
        resolving, release = asyncio.Event(), asyncio.Event()

        async def resolve(*_args):
            resolving.set()
            await release.wait()
            return Source(1, 11, "message")

        with patch(
            "module.link_tasks.resolve_source", new=AsyncMock(side_effect=resolve)
        ), patch.object(self.service, "launch", wraps=self.service.launch) as launch:
            submitted = asyncio.create_task(
                self.service.submit("https://t.me/fixture/11")
            )
            await asyncio.wait_for(resolving.wait(), timeout=0.5)
            if recovering:
                self.owner._recovering = True
            if close:
                await self.service.close()
                self.closed = True
            else:
                await self.service.pause_all()
            release.set()
            result = await submitted
        self.assertFalse(result["ok"])
        self.assertEqual(result.get("error_code"), "ACCOUNT_UNAVAILABLE")
        launch.assert_not_called()
        if close:
            with sqlite3.connect(
                Path(self.temp.name) / "fixture_link_tasks.sqlite"
            ) as db:
                count = db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        else:
            count = self.service.store.db.execute(
                "SELECT COUNT(*) FROM jobs"
            ).fetchone()[0]
        self.assertEqual(count, 0)

    async def test_pause_during_resolution_prevents_late_job_creation(self):
        await self.interrupted_submit()

    async def test_close_during_resolution_prevents_late_job_creation(self):
        await self.interrupted_submit(close=True)

    async def test_account_recovery_during_resolution_prevents_late_job_creation(self):
        await self.interrupted_submit(recovering=True)

    async def test_resume_during_resolution_cannot_launch_after_pause(self):
        source = self.seed()
        resolving, release = asyncio.Event(), asyncio.Event()

        async def resolve(*_args):
            resolving.set()
            await release.wait()
            return source

        with patch(
            "module.link_tasks.resolve_source", new=AsyncMock(side_effect=resolve)
        ), patch.object(self.service, "launch", wraps=self.service.launch) as launch:
            resumed = asyncio.create_task(self.service.resume(1))
            await asyncio.wait_for(resolving.wait(), timeout=0.5)
            await self.service.pause_all()
            release.set()
            result = await resumed
        self.assertFalse(result["ok"])
        launch.assert_not_called()
        self.assertEqual(self.service.store.job(1)["status"], "paused")

    async def test_completed_idempotent_submission_returns_existing_job_without_replay(
        self,
    ):
        self.owner.client.get_messages.return_value = [self.media(11)]
        with patch(
            "module.link_tasks.resolve_source",
            new=AsyncMock(return_value=Source(1, 11, "message")),
        ) as resolve, patch(
            "module.link_tasks.selected_messages",
            new=AsyncMock(return_value=[self.media(11)]),
        ), patch(
            "module.link_tasks.get_chat",
            new=AsyncMock(return_value=NS(id=2, is_forum=False)),
        ), patch.object(
            self.service, "launch", wraps=self.service.launch
        ) as launch:
            first = await self.service.submit(
                "https://t.me/fixture/11", to_chat="me", idempotency_key="request-1"
            )
            await self.complete(first["task_id"])
            self.assertEqual(
                self.service.store.job(first["task_id"])["status"], "completed"
            )
            self.assertEqual(self.service.store.counts(first["task_id"]), {"done": 1})
            repeated = await self.service.submit(
                "https://t.me/fixture/11", to_chat="me", idempotency_key="request-1"
            )
        self.assertTrue(repeated["ok"])
        self.assertEqual(repeated["task_id"], first["task_id"])
        self.assertTrue(repeated.get("already_submitted"))
        resolve.assert_awaited_once()
        self.assertEqual(launch.call_count, 1)
        self.owner.client.invoke.assert_awaited_once()

    async def test_idempotency_key_rejects_changed_request_parameters(self):
        with patch(
            "module.link_tasks.resolve_source",
            new=AsyncMock(return_value=Source(1, 11, "message")),
        ), patch("module.link_tasks.selected_messages", new=AsyncMock(return_value=[])):
            first = await self.service.submit(
                "https://t.me/fixture/11", idempotency_key="request-1"
            )
            await self.complete(first["task_id"])
            conflict = await self.service.submit(
                "https://t.me/fixture/11", start_id=2, idempotency_key="request-1"
            )
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["error_code"], "REQUEST_KEY_CONFLICT")
        self.assertEqual(len(self.service.store.jobs()), 1)

    async def test_concurrent_idempotent_resolution_creates_one_job(self):
        both_resolving, release = asyncio.Event(), asyncio.Event()
        count = 0

        async def resolve(*_args):
            nonlocal count
            count += 1
            if count == 2:
                both_resolving.set()
            await release.wait()
            return Source(1, 11, "message")

        with patch(
            "module.link_tasks.resolve_source", new=AsyncMock(side_effect=resolve)
        ), patch(
            "module.link_tasks.selected_messages", new=AsyncMock(return_value=[])
        ), patch.object(
            self.service, "launch", wraps=self.service.launch
        ) as launch:
            first = asyncio.create_task(
                self.service.submit(
                    "https://t.me/fixture/11", idempotency_key="request-1"
                )
            )
            second = asyncio.create_task(
                self.service.submit(
                    "https://t.me/fixture/11", idempotency_key="request-1"
                )
            )
            await asyncio.wait_for(both_resolving.wait(), timeout=0.5)
            release.set()
            results = await asyncio.gather(first, second)
            await self.complete(results[0]["task_id"])
        self.assertTrue(all(result["ok"] for result in results))
        self.assertEqual(results[0]["task_id"], results[1]["task_id"])
        self.assertEqual(len(self.service.store.jobs()), 1)
        self.assertEqual(launch.call_count, 1)

    async def test_forward_peer_resolution_deadline_expires_before_any_send(self):
        async def blocked(*_args, **_kwargs):
            await asyncio.Future()

        self.owner.client.resolve_peer = AsyncMock(side_effect=blocked)
        self.owner.client.get_messages.return_value = [self.media(11)]
        with patch(
            "module.link_tasks.resolve_source",
            new=AsyncMock(return_value=Source(1, 11, "message")),
        ), patch(
            "module.link_tasks.selected_messages",
            new=AsyncMock(return_value=[self.media(11)]),
        ), patch(
            "module.link_tasks.get_chat",
            new=AsyncMock(return_value=NS(id=2, is_forum=False)),
        ):
            result = await self.service.submit("https://t.me/fixture/11", to_chat="me")
            await self.complete(result["task_id"])
        self.assertEqual(self.service.store.job(result["task_id"])["status"], "failed")
        self.owner.client.invoke.assert_not_awaited()
        self.assertFalse(self.service.store.counts(result["task_id"]).get("uncertain"))

    async def test_forward_send_timeout_is_uncertain_and_not_resumable(self):
        self.owner.client.get_messages.return_value = [self.media(11)]
        self.owner.client.invoke.side_effect = TimeoutError()
        with patch(
            "module.link_tasks.resolve_source",
            new=AsyncMock(return_value=Source(1, 11, "message")),
        ), patch(
            "module.link_tasks.selected_messages",
            new=AsyncMock(return_value=[self.media(11)]),
        ), patch(
            "module.link_tasks.get_chat",
            new=AsyncMock(return_value=NS(id=2, is_forum=False)),
        ):
            result = await self.service.submit("https://t.me/fixture/11", to_chat="me")
            await self.complete(result["task_id"])
            resumed = await self.service.resume(result["task_id"])
        self.assertEqual(self.service.store.counts(result["task_id"]), {"uncertain": 1})
        self.assertFalse(resumed["ok"])
        self.owner.client.invoke.assert_awaited_once()

    async def test_real_download_lookup_timeout_releases_permit_for_next_job(self):
        scalar_lookups = []

        async def get_messages(**kwargs):
            ids = kwargs["message_ids"]
            if isinstance(ids, list):
                return [self.media(mid) for mid in ids]
            scalar_lookups.append(ids)
            if ids == 11:
                await asyncio.Future()
            return self.media(ids)

        async def resolve(_client, link, _scope):
            return Source(1, int(link.rsplit("/", 1)[1]), "message")

        self.owner.client.get_messages = AsyncMock(side_effect=get_messages)
        with patch(
            "module.link_tasks.resolve_source", new=AsyncMock(side_effect=resolve)
        ), patch(
            "module.link_tasks.selected_messages",
            new=AsyncMock(
                side_effect=lambda _client, source: [self.media(source.message_id)]
            ),
        ):
            first = await self.service.submit("https://t.me/fixture/11")
            first_task = self.service.running[first["task_id"]]
            second = await self.service.submit("https://t.me/fixture/12")
            second_task = self.service.running[second["task_id"]]
            await asyncio.wait_for(asyncio.gather(first_task, second_task), timeout=0.5)
        self.assertEqual(self.service.store.job(first["task_id"])["status"], "failed")
        self.assertEqual(
            self.service.store.job(second["task_id"])["status"], "completed"
        )
        self.assertEqual(scalar_lookups, [11, 12])
        self.assertEqual(self.service.store.counts(first["task_id"]), {"failed": 1})
        self.assertEqual(self.service.store.counts(second["task_id"]), {"skipped": 1})


class LegacyJobSchemaMigrationTestCase(unittest.TestCase):
    def test_old_schema_migration_preserves_delivery_states_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "legacy.sqlite"
            with sqlite3.connect(path) as database:
                database.executescript(
                    """
                    CREATE TABLE jobs (
                        id INTEGER PRIMARY KEY, request TEXT NOT NULL, source TEXT NOT NULL,
                        status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
                        cursor INTEGER NOT NULL DEFAULT 0, upper_id INTEGER NOT NULL DEFAULT 0,
                        scanned INTEGER NOT NULL DEFAULT 0);
                    CREATE TABLE items (
                        job INTEGER NOT NULL, id INTEGER NOT NULL, group_id TEXT NOT NULL,
                        random_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                        path TEXT NOT NULL DEFAULT '', PRIMARY KEY(job,id));
                    INSERT INTO jobs(id,request,source,status) VALUES(1,'{}','{}','completed');
                    INSERT INTO jobs(id,request,source,status) VALUES(2,'{}','{}','failed');
                    INSERT INTO jobs(id,request,source,status) VALUES(3,'{}','{}','running');
                    INSERT INTO items(job,id,group_id,random_id,status,path) VALUES(1,11,'',11,'done','kept.bin');
                    INSERT INTO items(job,id,group_id,random_id,status) VALUES(2,21,'',21,'uncertain');
                    INSERT INTO items(job,id,group_id,random_id,status) VALUES(3,31,'',31,'downloading');
                    INSERT INTO items(job,id,group_id,random_id,status) VALUES(3,32,'',32,'forwarding');
                """
                )
            snapshots = []
            for _ in range(2):
                store = JobStore(path)
                try:
                    for job in store.jobs():
                        self.assertIsNone(job["created_at"])
                        self.assertIsNone(job["updated_at"])
                        self.assertIsNone(job["last_progress_at"])
                    self.assertEqual(store.job(1)["status"], "completed")
                    self.assertEqual(store.job(3)["status"], "paused")
                    self.assertEqual(store.counts(1), {"done": 1})
                    self.assertEqual(store.counts(2), {"uncertain": 1})
                    self.assertEqual(store.counts(3), {"pending": 1, "uncertain": 1})
                    rows = [
                        tuple(row)
                        for row in store.db.execute(
                            "SELECT * FROM items ORDER BY job,id"
                        )
                    ]
                    self.assertEqual(rows[0][-1], "kept.bin")
                    snapshots.append(rows)
                finally:
                    store.db.close()
            self.assertEqual(snapshots[0], snapshots[1])
