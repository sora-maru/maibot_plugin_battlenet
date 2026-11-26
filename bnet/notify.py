"""Only compare confirmed snapshots within one connected account session."""
from __future__ import annotations

import re


def targets(values: list[str], *, private_only: bool = False) -> list[str]:
    result = []
    for value in values:
        for item in re.split(r"[\s,;，；]+", value.strip()):
            if not item:
                continue
            if not re.fullmatch(r"qq:[0-9]+" if private_only else r"qq(?:group)?:[0-9]+", item):
                raise ValueError("请填写 qq:123 私聊或 qqgroup:123 群聊" if not private_only else "管理员请填写 qq:123")
            if item not in result:
                result.append(item)
    return result


class PresenceTracker:
    def __init__(self):
        self.states: dict[str, tuple[bool | None, frozenset[str] | None]] = {}

    def observe(self, friend: dict, *, emit: bool = True) -> list[tuple[str, str]]:
        peer = friend["id"]
        status = friend.get("status", "未知")
        valid = not friend.get("cached", True) and status in ("在线", "离开", "忙碌", "离线")
        online = status != "离线" if valid else None
        games = (frozenset(friend.get("games", [])) if friend.get("game_known") else None) if valid else None
        if online is False:
            games = frozenset()
        previous = self.states.get(peer, (None, None))
        self.states[peer] = (online, games)
        events = []
        if not emit:
            return events
        old_online, old_games = previous
        if online is not None and old_online is not None and online != old_online:
            events.append(("bnet_online" if online else "bnet_offline", ""))
        if games is not None and old_games is not None:
            events.extend(("game_offline", game) for game in sorted(old_games - games))
            events.extend(("game_online", game) for game in sorted(games - old_games))
        return events
