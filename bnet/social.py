"""Semantic decoders based on the provided APK. No Android code is bundled."""

from __future__ import annotations

import time

from .wire import Message, ProtocolError

STATUS = {0: "离线", 1: "在线", 2: "离开", 3: "忙碌"}
GAMES = {"Pro": "守望先锋", "WoW": "魔兽世界", "WTCG": "炉石传说", "D3": "暗黑破坏神 III",
         "D4": "暗黑破坏神 IV", "S2": "星际争霸 II", "Hero": "风暴英雄"}


def decode_friends(data: bytes) -> dict[str, dict]:
    result = {}
    for item in Message(data).messages(1):
        identifier = str(item.integer(1))
        if identifier == "0":
            continue
        note, favorite = "", False
        for attribute in item.messages(5):
            name, value = attribute.string(1), attribute.child(2)
            if name == "friend_note":
                note = value.string(4)
            elif name == "group_membership":
                favorite = value.integer(6, value.integer(2)) == 1
        result[identifier] = {"id": identifier, "battle_tag": item.string(3, "未知好友"),
                              "note": note, "favorite": favorite, "status": "未知", "game": "",
                              "details": "", "games": [], "game_known": False, "updated_at": 0, "cached": False}
    return result


def decode_friend_of_friends(data: bytes) -> tuple[list[dict], int]:
    """FRIENDS 7 uses BattleTag field 4, unlike the owner's list (field 3)."""
    message = Message(data)
    if any(kind != 2 for kind, _ in message.fields.get(1, [])):
        raise ProtocolError("好友的好友条目类型无效")
    if any(kind != 0 for kind, _ in message.fields.get(2, [])):
        raise ProtocolError("好友的好友分页标记类型无效")
    items = []
    for item in message.messages(1):
        peer = item.integer(1)
        if not peer:
            raise ProtocolError("好友的好友条目缺少账号 ID")
        items.append({"id": str(peer), "battle_tag": item.string(4)})
    return items, message.integer(2)


def decode_value(value: Message):
    for field in (1, 2, 6):
        if field in value.fields:
            return bool(value.integer(field)) if field == 1 else value.integer(field)
    if 4 in value.fields:
        return value.string(4)
    if 5 in value.fields:
        return value.bytes(5)
    return None


class Presence:
    def __init__(self):
        self.ledger: dict[str, dict[tuple, dict[tuple, tuple[int, object]]]] = {}
        self.updated: dict[str, float] = {}

    def apply(self, data: bytes, field: int = 1) -> set[str]:
        changed = set()
        for update in Message(data).messages(field):
            owner = str(update.integer(1))
            if owner == "0":
                continue
            account = update.child(2)
            game = (account.integer(1), account.integer(2), account.integer(3)) if account.fields else ()
            values = self.ledger.setdefault(owner, {}).setdefault(game, {})
            for item in update.messages(3):
                key = item.child(1)
                key_tuple = (key.integer(1), key.integer(2), key.integer(3), key.integer(4))
                version = item.integer(4)
                old = values.get(key_tuple)
                if old and (old[0] > version or (old[0] == version and old[1] is None)):
                    continue
                value = None if item.integer(3) else decode_value(item.child(2))
                # Keep tombstone revisions to prevent late packets resurrecting deleted fields.
                values[key_tuple] = (version, value)
            changed.add(owner)
            self.updated[owner] = time.time()
        return changed

    def summary(self, owner: str) -> dict:
        ledger = self.ledger.get(owner, {})
        account = ledger.get((), {})
        def get(values, group, number):
            return values.get((16974, group, number, 0), (0, None))[1]
        status_code = get(account, 1, 22)
        status = STATUS.get(status_code, "未知")
        games, details = [], []
        active_handles = None
        handles = get(account, 1, 20)
        if isinstance(handles, bytes):
            active_handles = set()
            for entry in Message(handles).messages(1):
                handle = entry.child(1)
                active_handles.add((handle.integer(1), handle.integer(2), handle.integer(3)))
        if status_code in (1, 2, 3):
            for handle, fields in ledger.items():
                if not handle or (active_handles is not None and handle not in active_handles):
                    continue
                if get(fields, 2, 1) is not True:
                    continue
                title = get(fields, 2, 21)
                if not title:
                    title = handle[1].to_bytes(4, "big").lstrip(b"\0").decode("ascii", "replace")
                if title != "App":
                    games.append(GAMES.get(title, title))
                detail = get(fields, 2, 22)
                if isinstance(detail, str) and detail:
                    details.append(detail)
        # Empty game text in a partial snapshot does not prove a game logout.
        game_known = status_code == 0 or (active_handles is not None and all(
            handle[1] == 4288624 or get(ledger.get(handle, {}), 2, 1) is not None for handle in active_handles))
        return {"status": status, "game": " / ".join(games), "games": sorted(set(games)), "game_known": game_known,
                "details": " / ".join(details),
                "updated_at": self.updated.get(owner, 0), "cached": owner not in self.updated}
