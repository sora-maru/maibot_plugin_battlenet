from __future__ import annotations

import types
import unittest
from unittest.mock import AsyncMock, Mock

import plugin


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.instance = plugin.create_plugin()
        config = self.instance.get_default_config()
        config["access"]["admin_ids"] = ["qq:123"]
        self.instance.set_plugin_config(config)
        self.instance._ctx = types.SimpleNamespace(send=types.SimpleNamespace(text=AsyncMock()))
        self.instance.client = types.SimpleNamespace(status=Mock(return_value={
            "state": "已连接", "battle_tag": "玩家#1234", "friend_count": 28}))

    async def call(self, **kwargs):
        return await self.instance.command_control(stream_id="test-session", user_id="123", platform="qq", **kwargs)

    async def test_captures_override_legacy_operation(self):
        result = await self.call(operation="状态", matched_groups={"operation": "会话"})
        self.assertEqual(result, (True, "当前会话 ID：test-session", 2))
        self.instance.ctx.send.text.assert_awaited_once_with(result[1], "test-session")
        self.instance.client.status.assert_not_called()

    async def test_no_subcommand_defaults_to_status(self):
        for groups in (None, {}, {"operation": None}):
            with self.subTest(groups=groups):
                result = await self.call(matched_groups=groups)
                self.assertEqual(result, (True, "战网：已连接；账号：玩家#1234；好友：28", 2))

    async def test_direct_operation_still_supported(self):
        self.assertEqual(await self.call(operation="会话"), (True, "当前会话 ID：test-session", 2))
        self.instance.client.status.assert_not_called()
