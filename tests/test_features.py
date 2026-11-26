from __future__ import annotations

import asyncio
import json
import logging
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import plugin
from bnet.backup import export_credentials, import_credentials
from bnet.client import AUTH, PRESENCE_LISTENERS, BnetClient
from bnet.notify import PresenceTracker
from bnet.rpc import RpcError
from bnet.social import Presence
from bnet.storage import Store
from bnet.wire import Frame, blob, uint


def friend(status="离线", games=(), **kwargs):
    return {"id": "9", "battle_tag": "Friend#9", "status": status, "games": list(games),
            "game": " / ".join(games), "game_known": True, "cached": False, **kwargs}


class BackupTests(unittest.TestCase):
    def test_password_backup_is_portable_without_master_key(self):
        exported = export_credentials("ST-test-only", "password123", "2", "Test#1234")
        raw = json.dumps(exported)
        self.assertNotIn("ST-test-only", raw)
        self.assertNotIn("Test#1234", raw)
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder))
            store.save_ticket(import_credentials(raw, "password123")["ticket"])
            self.assertEqual(store.ticket(), "ST-test-only")
            store.close()

    def test_wrong_password_tamper_and_unknown_format(self):
        exported = export_credentials("ticket", "password123")
        with self.assertRaisesRegex(ValueError, "密码错误"):
            import_credentials(json.dumps(exported), "wrongpassword")
        exported["ciphertext"] = exported["ciphertext"][:-4] + "AAAA"
        with self.assertRaises(ValueError):
            import_credentials(json.dumps(exported), "password123")
        for raw in ('[]', '{"format":"other"}', 'x', 'x' * 48001):
            with self.subTest(raw=raw[:30]), self.assertRaises(ValueError):
                import_credentials(raw, "password123")
        with self.assertRaises(ValueError):
            export_credentials("ticket", "short")


class TrackerTests(unittest.TestCase):
    def test_initial_duplicate_away_and_game_switch(self):
        tracker = PresenceTracker()
        self.assertEqual(tracker.observe(friend()), [])
        self.assertEqual(tracker.observe(friend("在线", ["魔兽世界"])),
                         [("bnet_online", ""), ("game_online", "魔兽世界")])
        self.assertEqual(tracker.observe(friend("离开", ["魔兽世界"])), [])
        self.assertEqual(tracker.observe(friend("忙碌", ["炉石传说"])),
                         [("game_offline", "魔兽世界"), ("game_online", "炉石传说")])
        self.assertEqual(tracker.observe(friend()), [("bnet_offline", ""), ("game_offline", "炉石传说")])
        self.assertEqual(tracker.observe(friend()), [])

    def test_cached_unknown_and_partial_games_do_not_notify(self):
        tracker = PresenceTracker()
        tracker.observe(friend("在线", ["魔兽世界"]))
        self.assertEqual(tracker.observe(friend(cached=True)), [])
        self.assertEqual(tracker.observe(friend()), [])
        tracker.observe(friend("在线", ["魔兽世界"]))
        self.assertEqual(tracker.observe(friend("在线", game_known=False)), [])
        self.assertEqual(tracker.observe(friend("在线")), [])
        self.assertEqual(tracker.observe(friend("未知")), [])
        self.assertEqual(tracker.observe(friend("在线")), [])

    def test_presence_handles_prove_game_logout(self):
        presence = Presence()
        title = int.from_bytes(b"WoW", "big")
        handle = uint(1, 10) + uint(2, title) + uint(3, 5)
        def attribute(group, number, value, version=1):
            key = uint(1, 16974) + uint(2, group) + uint(3, number)
            return blob(3, blob(1, key) + blob(2, value) + uint(4, version))
        account = uint(1, 9) + attribute(1, 22, uint(2, 1))
        presence.apply(blob(1, account))
        self.assertFalse(presence.summary("9")["game_known"])
        active = blob(1, blob(1, handle))
        account += attribute(1, 20, blob(5, active))
        game = uint(1, 9) + blob(2, handle) + attribute(2, 1, uint(1, 1))
        presence.apply(blob(1, account) + blob(1, game))
        self.assertTrue(presence.summary("9")["game_known"])
        self.assertEqual(presence.summary("9")["games"], ["魔兽世界"])
        presence.apply(blob(1, uint(1, 9) + attribute(1, 20, blob(5, b""), 2)))
        self.assertEqual(presence.summary("9")["games"], [])
        self.assertTrue(presence.summary("9")["game_known"])


class FeatureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.instance = plugin.create_plugin()
        self.config = self.instance.get_default_config()
        self.config["access"]["admin_ids"] = ["qq:123"]
        self.config["notifications"].update(bnet_targets=["qq:123"], game_targets=["qqgroup:456"])
        self.instance.set_plugin_config(self.config)
        self.instance.store = Store(Path(self.folder.name))
        self.instance.client = BnetClient(self.instance.store, event=self.instance._event)
        self.instance.client.owner = "2"
        self.instance.client.battle_tag = "Test#1234"
        self.instance.client.started = 1
        self.instance.client.rpc = types.SimpleNamespace(closed=asyncio.Event(), close=AsyncMock())
        self.instance.client.ready_event.set()
        self.instance.client.friends = {"9": friend()}
        self.instance._ctx = types.SimpleNamespace(logger=logging.getLogger("features"),
            send=types.SimpleNamespace(text=AsyncMock(return_value={"sent": True, "message_id": "1"})),
            chat=types.SimpleNamespace(open_session=AsyncMock(return_value={
                "success": True, "stream": {"stream_id": "notification-session"}})))

    async def asyncTearDown(self):
        self.instance.store.close()
        self.folder.cleanup()

    async def observe(self, item):
        self.instance.client.friends = {item["id"]: item}
        await self.instance._event("presence", {"friends": [item]})

    async def drain(self):
        while not self.instance.notify_queue.empty():
            item = self.instance.notify_queue.get_nowait()
            await self.instance._deliver_notification(item)
            self.instance.notify_queue.task_done()

    async def test_queries_default_public_and_blacklist_user_group(self):
        result = await self.instance.tool_friends()
        self.assertEqual(len(json.loads(result["content"])["friends"]), 1)
        self.config["access"]["query_blacklist"] = ["qq:10 qqgroup:20"]
        self.instance.set_plugin_config(self.config)
        for user, group in (("10", ""), ("11", "20"), ("10", "21")):
            with self.subTest(user=user, group=group), self.assertRaisesRegex(ValueError, "黑名单"):
                await self.instance.tool_friends(platform="qq", user_id=user, group_id=group)
            reply = await self.instance.command_control(platform="qq", user_id=user, group_id=group,
                stream_id="s", matched_groups={"operation": "好友"})
            self.assertIn("黑名单", reply[1])
        await self.instance.tool_friends(platform="qq", user_id="11", group_id="21")
        with self.assertRaisesRegex(ValueError, "识别"):
            await self.instance.tool_friends()

    async def test_legacy_config_migrates_and_formats_validate(self):
        self.config["access"]["control_stream_ids"] = ["old-whitelist"]
        self.config["gateway"] = {"enabled": True, "peer_ids": ["9"]}
        self.instance.set_plugin_config(self.config)
        self.assertFalse(hasattr(self.instance.config, "gateway"))
        await self.instance.tool_friends()
        self.config["access"]["query_blacklist"] = ["qq:10, qqgroup:20 qq:10"]
        self.instance.set_plugin_config(self.config)
        self.assertEqual(self.instance.config.access.query_blacklist, ["qq:10", "qqgroup:20"])
        self.config["access"]["query_blacklist"] = ["qqg:20"]
        with self.assertRaises(ValueError):
            self.instance.set_plugin_config(self.config)

    async def test_unselected_never_pushes_and_selection_api_is_account_scoped(self):
        await self.observe(friend())
        await self.observe(friend("在线", ["魔兽世界"]))
        self.assertTrue(self.instance.notify_queue.empty())
        self.assertFalse((await self.instance.web_friends())["friends"][0]["notify"])
        await self.instance.web_notify_friend("9", True)
        self.assertTrue((await self.instance.web_friends())["friends"][0]["notify"])
        self.instance.client.owner = "3"
        self.assertFalse((await self.instance.web_friends())["friends"][0]["notify"])
        with self.assertRaises(ValueError):
            await self.instance.web_notify_friend("unknown", True)

    async def test_four_categories_and_distinct_receivers(self):
        await self.instance.web_notify_friend("9", True)
        await self.observe(friend())
        await self.observe(friend("在线", ["魔兽世界"]))
        await self.drain()
        await self.observe(friend())
        await self.drain()
        calls = self.instance.ctx.chat.open_session.await_args_list
        self.assertEqual([call.kwargs["chat_type"] for call in calls], ["private", "group", "private", "group"])
        messages = [call.args[0] for call in self.instance.ctx.send.text.await_args_list]
        for word in ("战网上线", "进入游戏", "战网离线", "退出游戏"):
            self.assertTrue(any(word in message for message in messages))
        for call in self.instance.ctx.send.text.await_args_list:
            self.assertTrue(call.kwargs["return_details"])

    async def test_reconnect_baseline_and_stale_or_unselected_queue_drop(self):
        await self.instance.web_notify_friend("9", True)
        await self.observe(friend())
        await self.observe(friend("在线"))
        self.instance.client.started = 2
        await self.drain()
        self.instance.ctx.send.text.assert_not_awaited()
        await self.instance._event("state", {"state": "正在连接"})
        await self.observe(friend("在线"))
        self.assertTrue(self.instance.notify_queue.empty())
        await self.observe(friend())
        await self.instance.web_notify_friend("9", False)
        await self.drain()
        self.instance.ctx.send.text.assert_not_awaited()

    async def test_notification_type_disable_and_failure_isolated(self):
        await self.instance.web_notify_friend("9", True)
        self.config["notifications"].update(bnet_online=False, game_targets=["qq:111", "qqgroup:222"])
        self.instance.set_plugin_config(self.config)
        self.instance.ctx.chat.open_session.side_effect = [
            {"success": False}, {"success": True, "session_id": "good"}]
        await self.observe(friend())
        await self.observe(friend("在线", ["魔兽世界"]))
        await self.drain()
        self.instance.ctx.send.text.assert_awaited_once()
        self.assertEqual(self.instance.ctx.send.text.await_args.args[1], "good")
        self.assertTrue(any("通知发送失败" in event["event"] for event in self.instance.event_log))

    async def test_credential_alert_dedupe_and_network_failure_does_not_alert(self):
        await self.instance._event("state", {"state": "连接失败，等待重试"})
        self.assertTrue(self.instance.notify_queue.empty())
        await self.instance._event("credential_invalid", {})
        await self.instance._event("credential_invalid", {})
        await self.drain()
        self.instance.ctx.chat.open_session.assert_awaited_once_with(platform="qq", chat_type="private", user_id="123")
        self.assertIn("凭证", self.instance.ctx.send.text.await_args.args[0])
        await self.instance._event("state", {"state": "已连接", "ready": True})
        await self.instance._event("credential_invalid", {})
        self.assertEqual(self.instance.notify_queue.qsize(), 1)

    async def test_backup_import_validates_before_replacing_and_needs_connection(self):
        self.instance.store.save_ticket("old-ticket")
        backup = json.dumps(export_credentials("new-ticket", "password123", "3", "Other#3"))
        with self.assertRaises(ValueError):
            await self.instance.web_credentials_import(backup, "wrongpassword")
        self.assertEqual(self.instance.store.ticket(), "old-ticket")
        self.assertTrue(self.instance.client.ready)
        await self.instance.web_credentials_import(backup, "password123")
        self.assertEqual(self.instance.store.ticket(), "new-ticket")
        self.assertFalse(self.instance.client.ready)
        self.assertIn("等待连接", self.instance.client.state)
        self.assertEqual(self.instance.client.owner, "3")

    async def test_encoded_presence_notification_emits_change_once(self):
        await self.instance.web_notify_friend("9", True)
        key = uint(1, 16974) + uint(2, 1) + uint(3, 22)
        for value, version in ((0, 1), (1, 2), (1, 2)):
            body = blob(2, uint(1, 9) + blob(3, blob(1, key) + blob(2, uint(2, value)) + uint(4, version)))
            await self.instance.client._notification(Frame(0, 1, 1, body, service_hash=next(iter(PRESENCE_LISTENERS))))
        self.assertEqual(self.instance.notify_queue.qsize(), 1)
        await self.drain()
        self.assertIn("战网上线", self.instance.ctx.send.text.await_args.args[0])

    async def test_generic_auth_rpc_error_retains_ticket_without_expiry_alert(self):
        class RejectedRpc:
            def __init__(self):
                self.closed = asyncio.Event()
                self.notifications = asyncio.Queue()
            async def connect(self):
                pass
            async def call(self, service, *args, **kwargs):
                if service == AUTH:
                    raise RpcError(1)
                return Frame(254)
            async def close(self):
                self.closed.set()
        self.instance.store.save_ticket("old-ticket")
        client = BnetClient(self.instance.store, event=self.instance._event, rpc_factory=RejectedRpc)
        try:
            with self.assertRaises(RpcError):
                await client._connect()
            self.assertEqual(self.instance.store.ticket(), "old-ticket")
            self.assertTrue(self.instance.notify_queue.empty())
        finally:
            await client.stop()

    async def test_config_enable_autoconnect_and_disable_stop(self):
        self.instance.client.start = AsyncMock()
        self.instance.client.stop = AsyncMock()
        self.config["connection"]["auto_connect"] = True
        await self.instance.on_config_update("self", self.config, "1")
        self.config["plugin"]["enabled"] = False
        await self.instance.on_config_update("self", self.config, "2")
        self.instance.client.start.assert_awaited_once_with()
        self.instance.client.stop.assert_awaited_once_with()


class ReloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_ticket_restores_identity_and_reload_respects_explicit_disconnect(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            store = Store(directory)
            store.save_ticket("ST-test-only")
            store.save_setting("account", {"id": "2", "battle_tag": "Test#1234"})
            store.save_friends("2", [friend()])
            store.set_notify_friend("2", "9", True)
            store.close()
            key = (directory / "credential.key").read_bytes()
            def instance():
                result = plugin.create_plugin()
                result.set_plugin_config({})  # Old config defaults auto_connect to false.
                result._ctx = types.SimpleNamespace(paths=types.SimpleNamespace(data_dir=directory),
                    logger=logging.getLogger("reload"))
                return result
            with patch.object(BnetClient, "start", new_callable=AsyncMock) as start:
                first = instance()
                await first.on_load()
                try:
                    start.assert_awaited_once()
                    self.assertEqual(first.client.battle_tag, "Test#1234")
                    self.assertTrue(first.client.friends["9"]["cached"])
                    await first.web_connect()
                finally:
                    await first.on_unload()
                second = instance()
                await second.on_load()
                try:
                    self.assertEqual(start.await_count, 3)
                    self.assertEqual(second.store.ticket(), "ST-test-only")
                    self.assertEqual(second.store.notify_friends("2"), ["9"])
                    self.assertEqual((directory / "credential.key").read_bytes(), key)
                    await second.web_disconnect()
                finally:
                    await second.on_unload()
                third = instance()
                await third.on_load()
                try:
                    self.assertEqual(start.await_count, 3)
                    self.assertEqual(third.store.ticket(), "ST-test-only")
                    self.assertFalse(third.store.setting("resume_connection"))
                finally:
                    await third.on_unload()
