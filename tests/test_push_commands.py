from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from bnet.storage import Store
import test_features
from test_features import friend


class MigrationTests(unittest.TestCase):
    def test_legacy_selection_migrates_once_and_remains_account_scoped(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            db = sqlite3.connect(path / "cache.sqlite3")
            db.execute("CREATE TABLE notify_friends (owner TEXT, peer TEXT, PRIMARY KEY(owner,peer))")
            db.execute("INSERT INTO notify_friends VALUES ('2','9')")
            db.commit()
            db.close()
            store = Store(path)
            self.assertEqual(store.notify_friends("2", "bnet"), ["9"])
            self.assertEqual(store.notify_friends("2", "game"), ["9"])
            store.set_notify_friend("2", "9", False, "game")
            store.close()
            store = Store(path)
            self.assertEqual(store.notify_friends("2", "bnet"), ["9"])
            self.assertEqual(store.notify_friends("2", "game"), [])
            self.assertEqual(store.notify_friends("3"), [])
            store.set_notify_friend("2", "9", False)
            self.assertEqual(store.notify_friends("2"), [])
            store.close()


# Reuse the fixture without inheriting its unrelated test methods.
class PushCommandTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_features.FeatureTests.asyncSetUp
    asyncTearDown = test_features.FeatureTests.asyncTearDown

    async def command(self, operation="推送", selector="Friend#9", category="游戏", switch="开启", **kwargs):
        args = dict(platform="qq", user_id="123", stream_id="s", group_id="", operation=operation,
                    category=category, switch=switch, friend_selector=selector)
        args.update(kwargs)
        return (await self.instance.command_control(**args))[1]

    async def test_independent_categories_all_switch_and_webui_sync(self):
        self.assertIn("已开启", await self.command())
        state = (await self.instance.web_friends())["friends"][0]
        self.assertTrue(state["notify_game"])
        self.assertFalse(state["notify_bnet"])
        await self.command(category="战网", switch="打开")
        await self.command(category="游戏", switch="关闭")
        self.assertEqual(self.instance.store.notify_friends("2", "bnet"), ["9"])
        self.assertEqual(self.instance.store.notify_friends("2", "game"), [])
        await self.command(category="全部", switch="关闭")
        self.assertEqual(self.instance.store.notify_friends("2"), [])
        await self.command(category="全部")
        await self.instance.web_notify_friend("9", False, "game")
        self.assertEqual(self.instance.store.notify_friends("2", "bnet"), ["9"])
        self.assertEqual(self.instance.store.notify_friends("2", "game"), [])
        with self.assertRaises(ValueError):
            await self.instance.web_notify_friend("9", True, "invalid")

    async def test_numeric_selection_uses_last_list_despite_reordering(self):
        other = {**friend("离线"), "id": "10", "battle_tag": "Other#10"}
        self.instance.client.friends["10"] = other
        self.assertIn("1. Friend#9", await self.command(operation="好友"))
        self.instance.client.friends["9"]["status"] = "离线"
        other["status"] = "在线"
        await self.command(selector="1")
        self.assertEqual(self.instance.store.notify_friends("2", "game"), ["9"])
        self.assertIn("超出范围", await self.command(selector="3"))
        del self.instance.client.friends["9"]
        self.assertIn("已不在当前名单", await self.command(selector="1"))

    async def test_number_requires_same_user_session_account_and_unexpired_list(self):
        self.assertIn("请先", await self.command(selector="1"))
        await self.command(operation="好友")
        self.assertIn("请先", await self.command(selector="1", stream_id="another"))
        self.config["access"]["admin_ids"].append("qq:456")
        self.instance.set_plugin_config(self.config)
        self.assertIn("请先", await self.command(selector="1", user_id="456"))
        self.instance.client.owner = "3"
        self.assertIn("请先", await self.command(selector="1"))
        self.instance.client.owner = "2"
        self.instance.friend_lists[("qq", "s", "123", "")] = ("2", ["9"], time.monotonic() - 1801)
        self.assertIn("请先", await self.command(selector="1"))
        self.assertEqual(self.instance.store.notify_friends("2"), [])

    async def test_non_admin_cannot_modify_and_invalid_selector_is_safe(self):
        self.assertIn("管理员", await self.command(user_id="456"))
        for selector in ("Friend", "Missing#9"):
            self.assertIn("未找到唯一好友", await self.command(selector=selector))
        self.assertEqual(self.instance.store.notify_friends("2"), [])

    async def test_delivery_rechecks_category_after_event_was_queued(self):
        await self.instance.web_notify_friend("9", True)
        event = {"kind": "game_online", "owner": "2", "epoch": 1, "friend": friend(), "game": "守望先锋"}
        await self.command(switch="关闭")
        self.instance.ctx.send.text.reset_mock()
        await self.instance._deliver_notification(event)
        self.instance.ctx.send.text.assert_not_awaited()
        await self.instance._deliver_notification({**event, "kind": "bnet_online", "game": ""})
        self.instance.ctx.send.text.assert_awaited_once()
        await self.command()
        self.instance.ctx.send.text.reset_mock()
        await self.instance._deliver_notification(event)
        self.instance.ctx.send.text.assert_awaited_once()
