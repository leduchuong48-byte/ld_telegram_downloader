"""Resolve Telegram links to real peers and enumerate one bounded thread.

Channel post IDs, discussion-root IDs and comment IDs are kept separate.
All network access uses the caller's existing user client.
"""

import asyncio
from dataclasses import dataclass
import time

from pyrogram import raw, types, utils
from pyrogram.errors import Forbidden, Unauthorized

from utils.format import extract_info_from_link


class LinkError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def describe_error(exc):
    if isinstance(exc, LinkError):
        return exc.code, str(exc)
    name = type(exc).__name__
    messages = {
        "ChannelPrivate": "下载账号无法访问源群或频道，请确认账号已加入且未被限制。",
        "PeerIdInvalid": "当前账号未能解析聊天实体，请确认可访问该群后重试。",
        "ChannelInvalid": "聊天实体不可用，请确认链接及账号访问权限。",
        "MsgIdInvalid": "消息已删除或编号无效。",
        "MessageIdInvalid": "消息已删除或编号无效。",
        "ChatForwardsRestricted": "来源开启了内容保护，服务器拒绝原生转发。",
        "ChatWriteForbidden": "账号没有向目标聊天发送消息的权限。",
        "TopicClosed": "目标话题已关闭。",
        "TopicDeleted": "话题已删除。",
        "StopTransmission": "传输意外停止，请查看任务日志。",
        "UnresponsiveOperation": "传输未响应取消，账号暂不可发起新任务。",
        "Forbidden": "Telegram 拒绝了此操作，请检查账号权限。",
        "Unauthorized": "Telegram 拒绝了当前账号的授权。",
        "OperationDeadlineExceeded": "Telegram 操作超时，可稍后恢复任务。",
        "TimeoutError": "Telegram 请求超时，可稍后恢复任务。",
        "ConnectionError": "Telegram 连接不可用，请稍后重试。",
    }
    if name in messages:
        return name, messages[name]
    if isinstance(exc, Forbidden):
        return name, messages["Forbidden"]
    if isinstance(exc, Unauthorized):
        return name, messages["Unauthorized"]
    return name, f"Telegram 操作失败（{name}），请查看任务日志。"


async def rpc(operation):
    """Bound network errors; FloodWait remains visible to the task scheduler."""
    for attempt in range(3):
        try:
            return await asyncio.wait_for(operation(), timeout=35)
        except (OSError, asyncio.TimeoutError):
            if attempt == 2:
                raise
            await asyncio.sleep(attempt + 1)


async def get_chat(client, peer):
    try:
        return await rpc(lambda: client.get_chat(peer))
    except Exception as exc:
        if not isinstance(peer, int) or type(exc).__name__ not in (
            "PeerIdInvalid",
            "ChannelInvalid",
        ):
            raise
        if time.monotonic() - getattr(client, "_link_dialog_refresh", 0) < 60:
            raise
        client._link_dialog_refresh = time.monotonic()

        async def refresh():
            async for dialog in client.get_dialogs():
                if dialog.chat.id == peer:
                    return

        await asyncio.wait_for(refresh(), timeout=35)
        return await rpc(lambda: client.get_chat(peer))


def thread_id(message):
    """Forum membership, unlike an ordinary reply thread in General."""
    value = getattr(message, "message_thread_id", None)
    if isinstance(value, int) and value > 0:
        return value
    header = getattr(getattr(message, "raw", None), "reply_to", None)
    if header and getattr(header, "forum_topic", False):
        return getattr(header, "reply_to_top_id", None) or header.reply_to_msg_id
    if getattr(message, "forum_topic_created", None):
        return message.id
    return 1


def in_thread(message, root, forum=False):
    if forum:
        return thread_id(message) == root
    return (
        message.id == root
        or (
            getattr(message, "reply_to_top_message_id", None)
            or getattr(message, "reply_to_message_id", None)
        )
        == root
    )


@dataclass
class Source:
    chat_id: int
    message_id: int
    scope: str
    root_id: int = 0
    forum: bool = False
    channel_post_id: int = 0
    channel_id: int = 0
    protected: bool = False


async def discussion(client, channel, post_id):
    # Resolve separately: raw TL objects cannot contain awaitables.
    peer = await rpc(lambda: client.resolve_peer(channel.id))
    result = await rpc(
        lambda: client.invoke(
            raw.functions.messages.GetDiscussionMessage(
                peer=peer,
                msg_id=post_id,
            )
        )
    )
    roots = [
        m
        for m in result.messages
        if isinstance(getattr(m, "peer_id", None), raw.types.PeerChannel)
        and m.peer_id.channel_id != utils.get_channel_id(channel.id)
    ]
    matching = [
        m
        for m in roots
        if getattr(getattr(m, "fwd_from", None), "channel_post", None) == post_id
    ]
    roots = matching or roots
    if not roots:
        raise LinkError("NO_DISCUSSION", "原帖没有可读取的评论区，或讨论根消息已删除。")
    root = min(roots, key=lambda m: m.id)
    return utils.get_peer_id(root.peer_id), root.id


async def resolve_source(client, url, scope="auto"):
    link = extract_info_from_link(url)
    if not link.group_id or not link.post_id:
        raise LinkError("INVALID_LINK", "请输入完整消息链接；批量话题也可使用话题根链接。")
    if scope not in ("auto", "message", "album", "comments", "topic"):
        raise LinkError("INVALID_SCOPE", "下载范围无效。")
    chat = await get_chat(client, link.group_id)
    source = Source(
        chat.id,
        link.comment_id or link.post_id,
        scope,
        protected=bool(chat.has_protected_content),
    )
    if link.comment_id or scope == "comments":
        source.channel_id, source.channel_post_id = chat.id, link.post_id
        source.chat_id, source.root_id = await discussion(client, chat, link.post_id)
        chat = await get_chat(client, source.chat_id)
        source.protected = bool(chat.has_protected_content)
    elif link.topic_id or scope == "topic":
        source.root_id = link.topic_id or link.post_id
        source.forum = True
        if not getattr(chat, "is_forum", False):
            raise LinkError("NOT_FORUM", "该聊天不是话题群。")
    if scope == "comments" and not source.channel_id:
        raise LinkError("NO_DISCUSSION", "无法解析原帖评论区。")
    if scope == "topic" and (not source.forum or link.comment_id):
        raise LinkError("NOT_TOPIC", "整个话题模式需要群内话题链接。")
    if scope in ("topic", "comments"):
        return source
    message = await rpc(
        lambda: client.get_messages(
            chat_id=source.chat_id, message_ids=source.message_id
        )
    )
    if not message or message.empty:
        raise LinkError("MESSAGE_MISSING", "消息已删除，或下载账号无法读取该消息。")
    if source.root_id and not in_thread(message, source.root_id, source.forum):
        raise LinkError("THREAD_MISMATCH", "目标消息不属于链接指定的话题或评论区。")
    source.protected = source.protected or bool(
        getattr(message, "has_protected_content", False)
    )
    if scope == "auto":
        source.scope = "message" if link.single else "album"
    elif link.single and scope == "album":
        source.scope = "message"
    if message.service:
        raise LinkError("SERVICE_MESSAGE", "此链接指向话题入口，请选择“整个话题”。")
    if not message.media:
        raise LinkError("NO_MEDIA", "指定消息没有媒体；可选择“全部评论”或“整个话题”查找其他媒体。")
    return source


async def selected_messages(client, source):
    message = await rpc(
        lambda: client.get_messages(
            chat_id=source.chat_id, message_ids=source.message_id
        )
    )
    if not message or message.empty:
        raise LinkError("MESSAGE_MISSING", "消息已删除或不可访问。")
    if source.scope == "album" and message.media_group_id:
        messages = await rpc(lambda: client.get_media_group(source.chat_id, message.id))
    else:
        messages = [message]
    return [
        m
        for m in messages
        if not m.empty
        and (not source.root_id or in_thread(m, source.root_id, source.forum))
    ]


async def thread_page(client, source, offset=0, upper=0):
    peer = await rpc(lambda: client.resolve_peer(source.chat_id))
    # A max_id alone can yield an empty forum page when newer messages exist.
    # Position the first page at the inclusive upper bound, then advance by IDs.
    offset = offset or (upper + 1 if upper else 0)
    if source.forum and source.root_id == 1:
        query = raw.functions.messages.GetHistory(
            peer=peer,
            offset_id=offset,
            offset_date=0,
            add_offset=0,
            limit=100,
            max_id=upper + 1 if upper else 0,
            min_id=0,
            hash=0,
        )
    else:
        query = raw.functions.messages.GetReplies(
            peer=peer,
            msg_id=source.root_id,
            offset_id=offset,
            offset_date=0,
            add_offset=0,
            limit=100,
            max_id=upper + 1 if upper else 0,
            min_id=0,
            hash=0,
        )
    result = await rpc(lambda: client.invoke(query, sleep_threshold=0))
    messages = await utils.parse_messages(client, result, replies=0)
    # Pagination advances over all returned IDs, including service/empty messages.
    ids = [m.id for m in result.messages if getattr(m, "id", 0) > 0]
    selected = [
        m
        for m in messages
        if not m.empty
        and not m.service
        and m.media
        and (source.forum or m.id != source.root_id)
        and in_thread(m, source.root_id, source.forum)
    ]
    return selected, min(ids) if ids else 0, max(ids) if ids else 0
