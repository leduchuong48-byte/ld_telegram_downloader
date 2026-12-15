"""Validation shared by the web and Telegram trust management interfaces."""

import re


def parse_user_ids(value):
    """Return unique positive Telegram user IDs without numeric coercion."""
    if isinstance(value, str):
        value = value.replace("，", ",")
        value = re.split(r"[,\s]+", value.strip()) if value.strip() else []
    if not isinstance(value, list):
        raise ValueError("信任列表必须是 Telegram 用户 ID 列表。")
    result = []
    for item in value:
        if isinstance(item, bool) or not re.fullmatch(r"[0-9]+", str(item)):
            raise ValueError("请输入正整数 Telegram 用户 ID，不支持用户名或群组 ID。")
        user_id = int(item)
        if not 0 < user_id < 2**52:
            raise ValueError("Telegram 用户 ID 超出有效范围。")
        if user_id not in result:
            result.append(user_id)
    return result
