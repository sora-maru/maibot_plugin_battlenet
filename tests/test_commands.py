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

    async def test_slash_and_ordinary_chat(self):
        for text in ("/战网", "/战网 状态", "  /战网 好友  "):
            self.assertRegex(text, plugin.COMMAND_PATTERN)
        for text in ("战网", "战网 状态", "战网 好友", "战网 今天维护吗", "战网 怎么登", "//战网 状态"):
            with self.subTest(text=text):
                self.assertNotRegex(text, plugin.COMMAND_PATTERN)
                result = await self.instance.battlenet_at_command_rewrite({"processed_plain_text": text})
                self.assertEqual(result, {"action": "continue"})

    async def test_single_line_commands_only(self):
        for space in " \t\u00a0\u3000":
            self.assertRegex(f"{space}/战网{space}状态{space}", plugin.COMMAND_PATTERN)
        for separator in "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029":
            for body in (f"战网{separator}断开", f"战网 好友的好友 名{separator}字#1",
                         f"战网 推送 游戏 开启 名{separator}字#1", f"战网 状态{separator}"):
                with self.subTest(body=body):
                    self.assertNotRegex("/" + body, plugin.COMMAND_PATTERN)
                    self.assertIsNone(plugin.BARE_COMMAND_RE.search(body))
        for text in ("/战网\n断开", "/战网 推送 游戏 开启\r\n1", "/战网 好友的好友\r1",
                     "\n/战网 状态", "/战网 状态\n", "/战网\r"):
            with self.subTest(text=text):
                self.assertNotRegex(text, plugin.COMMAND_PATTERN)
                self.assertIsNone(plugin.BARE_COMMAND_RE.search(text.removeprefix("/")))

    async def test_multiline_mentions_are_not_rewritten(self):
        bot = {"type": "at", "target_user_id": "42", "target_user_nickname": "bot"}
        cases = ["@bot \n战网 状态", "@bot /\r\n战网 状态", "@bot 战网 推送 游戏 开启\r\n1"]
        for separator in "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029":
            cases.extend((f"@bot{separator}战网 状态", f"@bot 战网{separator}断开", f"{separator}@bot 战网 状态",
                          f"@bot 战网 状态{separator}", f"@bot 战网 好友的好友 名{separator}字#1"))
        for text in cases:
            for fields in ({"raw_message": [bot]}, {"is_mentioned": True}):
                with self.subTest(text=text, fields=fields):
                    self.assertNotRegex(text, plugin.COMMAND_PATTERN)
                    message = {"processed_plain_text": text, "account_id": "42", **fields}
                    result = await self.instance.battlenet_at_command_rewrite(
                        hook_name="chat.receive.after_process", message=message)
                    self.assertEqual(result, {"action": "continue"})

    async def test_bot_mentions(self):
        bot = {"type": "at", "data": {"target_user_id": 42, "target_user_cardname": "bot",
                                      "target_user_nickname": "other"}}
        space = {"type": "text", "data": " "}
        for text, expected in (("@bot 战网 状态", "/战网 状态"), ("@bot /战网 状态", "/战网 状态"),
                               ("@bot @bot 战网 好友", "/战网 好友")):
            components = [space, bot] * text.count("@bot")
            for fields in ({"raw_message": components}, {"raw_message": {"components": components}},
                           {"is_at": True}, {"is_mentioned": True}):
                with self.subTest(text=text, fields=fields):
                    message = {"account_id": "42", "processed_plain_text": text, **fields}
                    result = await self.instance.battlenet_at_command_rewrite(message)
                    self.assertEqual(message["processed_plain_text"], text)
                    self.assertEqual(result, {"action": "continue", "modified_kwargs": {
                        "message": {**message, "processed_plain_text": expected}}})

    async def test_mention_fallbacks(self):
        bot = types.SimpleNamespace(format_name="at", target_user_id="42", target_user_nickname="my bot")
        for message in ({"processed_plain_text": "@my bot 战网 状态", "account_id": "42",
                         "raw_message": types.SimpleNamespace(components=[bot])},
                        {"processed_plain_text": "@42 战网 状态", "account_id": 42,
                         "raw_message": [{"type": "at", "target_user_id": "42"}]},
                        {"processed_plain_text": "战网 状态", "is_mentioned": True}):
            result = await self.instance.battlenet_at_command_rewrite(message)
            self.assertEqual(result["modified_kwargs"]["message"]["processed_plain_text"], "/战网 状态")

    async def test_structured_mentions_never_fall_back_to_flags(self):
        bot = {"type": "at", "target_user_id": "42", "target_user_nickname": "bot"}
        other = {"type": "at", "data": {"target_user_id": "43", "target_user_nickname": "其他群友"}}
        for text, components in (("@其他群友 战网 状态", [other]), ("@其他群友 @bot 战网 状态", [other, bot]),
                                 ("@bot 战网 状态", [{"type": "text", "data": "hi"}, bot]),
                                 ("@bot 战网 状态", [{"type": "image"}, bot]),
                                 ("@bot2 战网 状态", [bot]), ("@bot战网 状态", [bot]),
                                 ("战网 状态", [bot]), ("@bot 今天天气怎么样", [bot])):
            with self.subTest(text=text, components=components):
                message = {"processed_plain_text": text, "is_at": True, "account_id": "42", "raw_message": components}
                self.assertEqual(await self.instance.battlenet_at_command_rewrite(message), {"action": "continue"})

    async def test_reject_other_or_missing_target_anywhere(self):
        bot = {"type": "at", "target_user_id": "42", "target_user_nickname": "bot"}
        other = {"type": "at", "data": {"target_user_id": "43", "target_user_nickname": "other"}}
        status = {"type": "text", "data": " 战网 状态"}
        selector = {"type": "text", "data": " 战网 好友的好友 "}
        for text, components in (("@bot @other 战网 状态", [bot, other, status]),
                                 ("@bot 战网 状态", [bot, other, status]),
                                 ("@bot 战网 好友的好友 @other", [bot, selector, other]),
                                 ("@bot 战网 好友的好友 @other", [bot, selector, {"type": "at"}])):
            with self.subTest(text=text, components=components):
                message = {"processed_plain_text": text, "account_id": "42", "raw_message": components, "is_at": True}
                result = await self.instance.battlenet_at_command_rewrite(message)
                self.assertEqual(result, {"action": "continue"})

    async def test_invalid_or_disabled_mentions(self):
        rewrite = self.instance.battlenet_at_command_rewrite
        self.assertEqual(await rewrite(hook_name="chat.receive.after_process"), {"action": "continue"})
        for message in (None, {}, {"processed_plain_text": "  ", "is_at": True},
                        {"processed_plain_text": "@其他群友 战网 状态", "is_at": False, "is_mentioned": False},
                        {"processed_plain_text": "@bot 战网 状态", "is_at": 1, "is_mentioned": "true"},
                        {"processed_plain_text": "@bot 今天天气怎么样", "is_at": True},
                        {"processed_plain_text": "@bot //战网 状态", "is_at": True},
                        {"processed_plain_text": "//战网 状态", "is_mentioned": True}):
            self.assertEqual(await rewrite(message), {"action": "continue"})
        config = self.instance.get_default_config()
        config["plugin"]["enabled"] = False
        self.instance.set_plugin_config(config)
        self.assertEqual(await rewrite({"processed_plain_text": "@bot 战网 状态", "is_at": True}),
                         {"action": "continue"})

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
