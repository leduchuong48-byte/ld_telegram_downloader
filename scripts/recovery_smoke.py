"""Check the single offline production session against an already downloaded file.

Run only when the production service and all users of this session are stopped.
This creates no Telegram message or job, and does not modify the original file.
"""
import asyncio
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile

from loguru import logger
from module.account_instance import AccountInstance
from module.account_manager import AccountManager
from module.pyrogram_extension import HookClient
from module.resumable_download import download_partial
from module.transfer_events import TransferAttempt


async def smoke(account_id):
    manager = AccountManager("/app")
    manager.load()
    account = manager.get_account(account_id)
    if not account or not account.enabled:
        raise RuntimeError("No enabled probe account")
    runtime = AccountInstance(account, manager)
    if not runtime.load_config():
        raise RuntimeError("Invalid config")
    client = HookClient(account.session_name, api_id=account.api_id,
                        api_hash=account.api_hash, proxy=runtime.app.proxy,
                        workdir=manager.sessions_dir)
    client.managed_recovery = True
    db_path = Path(manager.configs_dir) / (account_id + "_link_tasks.sqlite")
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
        rows = db.execute(
            "SELECT i.id,i.path,j.source FROM items i JOIN jobs j ON i.job=j.id "
            "WHERE i.status='done' AND i.path!='' AND j.status='completed'"
        ).fetchall()
    candidates = []
    root = Path("/app/downloads").resolve()
    for msg_id, file_name, source in rows:
        path = Path(file_name).resolve()
        if root not in path.parents or not path.is_file():
            continue
        size = path.stat().st_size
        if 0 < size <= 4 * 1024 * 1024:
            candidates.append((size, msg_id, path, json.loads(source)["chat_id"]))
    if not candidates:
        raise RuntimeError("No bounded completed-file fixture")
    try:
        async with asyncio.timeout(60):
            await client.start(require_authorized=True)
            await client.get_me()
        for size, msg_id, path, chat_id in sorted(candidates)[:3]:
            async with asyncio.timeout(100):
                message = await client.get_messages(chat_id, msg_id)
                if not message or message.empty or not message.media:
                    continue
                media = getattr(message, message.media.value, None)
                if not media or getattr(media, "file_size", None) != size:
                    continue
                expected = hashlib.sha256(path.read_bytes()).hexdigest()
                async def progress(*args, **kwargs):
                    pass
                with tempfile.TemporaryDirectory() as directory:
                    target = Path(directory) / "probe.bin"
                    await download_partial(client, media, Path(directory) / "partial",
                                           target, progress, TransferAttempt())
                    actual = hashlib.sha256(target.read_bytes()).hexdigest()
                    if expected != actual or target.stat().st_size != size:
                        raise RuntimeError("Probe file hash mismatch")
                return {"ok": True, "bytes": size, "sha256_match": True}
        raise RuntimeError("No accessible matching completed-file fixture")
    finally:
        if client.is_connected:
            async with asyncio.timeout(30):
                await client.stop()
        elif getattr(client, "session", None):
            async with asyncio.timeout(10):
                await client.session.stop()
                await client.storage.close()


if __name__ == "__main__":
    logger.remove()
    try:
        print(json.dumps(asyncio.run(smoke(sys.argv[1]))), flush=True)
    except Exception as error:
        print(json.dumps({"ok": False, "error_type": type(error).__name__}), flush=True)
        sys.exit(1)
