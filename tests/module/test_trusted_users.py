"""Account-scoped trust management through the web and Bot interfaces."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from ruamel import yaml

from module.account_instance import AccountInstance
from module.account_manager import AccountConfig, AccountManager
from module.bot import DownloadBot
from module.telegram_gateway import TelegramGateway
from module.trusted_users import parse_user_ids
from module.web import get_flask_app


@pytest.fixture
def account(tmp_path):
    manager = AccountManager(base_dir=str(tmp_path))
    instance = AccountInstance(AccountConfig(account_id="test"), manager)
    path = tmp_path / "configs" / "test.yaml"
    path.parent.mkdir(exist_ok=True)
    example = Path("examples/config.example.yaml").read_text(encoding="utf-8")
    path.write_text(example.replace("/app/downloads", "/downloads"), encoding="utf-8")
    instance.app.load_config()
    bot = DownloadBot()
    bot.app = instance.app
    bot.owner_id = 10
    bot.allowed_user_ids = [10]
    # Use the actual gateway authorization predicate without opening a connection.
    bot.poller = TelegramGateway.__new__(TelegramGateway)
    bot.poller.allowed_user_ids = {"10"}
    instance.bot_instance = bot
    yield instance, bot, path
    instance.app.executor.shutdown(wait=True)


def command(bot, text, sender=10):
    client = SimpleNamespace(send_message=AsyncMock())
    message = SimpleNamespace(
        text=text, from_user=SimpleNamespace(id=sender), chat=SimpleNamespace(id=sender)
    )
    asyncio.run(bot.handle_trust_command(client, message))
    return client.send_message.await_args.args[1]


def test_bot_add_list_revoke_and_persist(account):
    instance, bot, path = account
    assert "已信任" in command(bot, "/trust@mybot 20")
    assert bot.poller._is_allowed(20)
    assert "20" in command(bot, "/trusted")
    command(bot, "/trust 20")
    assert instance.app.allowed_user_ids == [20]
    # Reload actual Application config to model restart persistence.
    instance.app.load_config()
    assert instance.app.allowed_user_ids == [20]
    assert yaml.YAML().load(path.read_text())["save_path"] == "/downloads"
    assert "已取消信任" in command(bot, "/untrust 20")
    assert not bot.poller._is_allowed(20)
    assert bot.poller._is_allowed(10)
    instance.app.load_config()
    assert instance.app.allowed_user_ids == []


def test_trusted_user_cannot_delegate_or_remove_owner(account):
    _, bot, path = account
    command(bot, "/trust 20")
    before = path.read_text()
    for text in ("/trust 30", "/untrust 10", "/trusted"):
        assert "仅账号本人" in command(bot, text, sender=20)
    assert "始终" in command(bot, "/untrust 10")
    assert "始终" in command(bot, "/trust 10")
    assert path.read_text() == before
    assert not bot.poller._is_allowed(30)


def test_restart_registers_commands_and_accepts_unknown_numeric_user(account):
    instance, bot, _ = account
    command(bot, "/trust 20")
    instance.app.load_config()
    gateway = Mock(initialize=AsyncMock(), start=AsyncMock())
    adapter = AsyncMock()
    adapter.get_me.return_value = SimpleNamespace(id=100, username="test_bot")
    user_client = Mock()
    user_client.get_me = AsyncMock(return_value=SimpleNamespace(id=10))
    user_client.get_chat = AsyncMock(side_effect=RuntimeError("unknown peer"))
    restarted = DownloadBot()
    restarted.update_reply_message = AsyncMock()

    async def start():
        instance.app.loop = asyncio.get_running_loop()
        await restarted.start(instance.app, user_client, Mock(), Mock())
        await restarted.reply_task

    with patch("module.bot.TelegramGateway", return_value=gateway), patch(
        "module.bot.TelegramBotClientAdapter", return_value=adapter
    ), patch("module.bot.pyrogram.Client", side_effect=RuntimeError("offline")), patch(
        "module.bot.send_help_str", new_callable=AsyncMock
    ), patch("module.bot._bot", bot):
        asyncio.run(start())
    assert gateway.allowed_user_ids == {"10", "20"}
    user_client.get_chat.assert_not_called()
    handlers = gateway.set_handlers.call_args.kwargs["command_handlers"]
    for name in ("trust", "untrust", "trusted"):
        assert handlers[name] == restarted.handle_trust_command
    commands = adapter.set_bot_commands.await_args.args[0]
    assert {"trust", "untrust", "trusted"} <= {item["command"] for item in commands}


@pytest.mark.parametrize("text", ["/trust", "/trust 20 30", "/trust -20", "/trust @user", "/trust 0"])
def test_bot_invalid_input_does_not_change_config(account, text):
    _, bot, path = account
    before = path.read_text()
    command(bot, text)
    assert path.read_text() == before
    assert bot.allowed_user_ids == [10]


def test_web_save_updates_live_gateway_and_bot_commands(account):
    instance, bot, path = account
    app = get_flask_app()
    with patch.dict(app.config, TESTING=True, LOGIN_DISABLED=True), patch(
        "module.web._get_instance", return_value=instance
    ), app.test_client() as client:
        response = client.post(
            "/account/test/config/save", json={"allowed_user_ids": "20，30\n20"}
        )
        assert response.get_json()["ok"]
        assert bot.poller._is_allowed(20)
        assert bot.poller._is_allowed(30)
        assert "30" in command(bot, "/trusted")
        before = path.read_text()
        response = client.post(
            "/account/test/config/save", json={"allowed_user_ids": [True], "save_path": "bad"}
        )
        assert not response.get_json()["ok"]
        assert path.read_text() == before
        assert client.post(
            "/account/test/config/save", json={"allowed_user_ids": []}
        ).get_json()["ok"]
        assert not bot.poller._is_allowed(20)
        assert bot.poller._is_allowed(10)
        page = client.get("/account/test/config").get_data(as_text=True)
        assert 'id="allowedUserIds"' in page
        assert "allowed_user_ids: getVal('allowedUserIds')" in page


def test_failed_persistence_does_not_grant_access(account):
    _, bot, _ = account
    with patch("builtins.open", side_effect=OSError("read-only")):
        assert "失败" in command(bot, "/trust 20")
    assert not bot.poller._is_allowed(20)


def test_web_requires_login(account):
    _, _, path = account
    before = path.read_text()
    app = get_flask_app()
    with patch.dict(app.config, TESTING=True, LOGIN_DISABLED=False), app.test_client() as client:
        response = client.post(
            "/account/test/config/save", json={"allowed_user_ids": [20]}
        )
    assert response.status_code == 302
    assert path.read_text() == before


def test_account_isolation(account):
    _, bot, _ = account
    other = DownloadBot()
    other.owner_id = 99
    other.allowed_user_ids = [99]
    command(bot, "/trust 20")
    assert other.allowed_user_ids == [99]


@pytest.mark.parametrize("value", [None, {}, True, [False], [1.5], [0], [-10], [2**52], ["@user"]])
def test_invalid_user_ids(value):
    with pytest.raises(ValueError):
        parse_user_ids(value)
