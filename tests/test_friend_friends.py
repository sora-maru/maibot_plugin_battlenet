from __future__ import annotations

import asyncio
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import test_features
from bnet.client import FRIENDS, BnetClient
from bnet.rpc import Rpc, RpcError
from bnet.social import decode_friend_of_friends
from bnet.storage import Store
from bnet.wire import Frame, ProtocolError, blob, text, uint


def entry(peer, tag=""):
    return blob(1, uint(1, peer) + text(4, tag))


class FriendFriendsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.folder.name))
        self.client = BnetClient(self.store)
        self.client.owner = "2"
        self.client.friends = {"9": {"id": "9", "battle_tag": "Friend#9"}}
        self.rpc = self.client.rpc = types.SimpleNamespace(closed=asyncio.Event(), call=AsyncMock())
        self.client.ready_event.set()

    async def asyncTearDown(self):
        self.store.close()
        self.folder.cleanup()

    async def test_real_stream_request_fields_pagination_dedup_and_missing_tag(self):
        requests = []
        errors = []
        release = asyncio.Event()
        async def handler(reader, writer):
            try:
                for body in (entry(2, "Self#2") + entry(11) + uint(2, 123),
                             entry(11, "Other#11") + entry(12)):
                    request = await Frame.read(reader)
                    requests.append(request)
                    writer.write(Frame(254, 0, request.token, body).encode())
                    await writer.drain()
                await release.wait()
            except Exception as exc:
                errors.append(exc)
            finally:
                writer.close()
                await writer.wait_closed()
        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        rpc = self.client.rpc = Rpc()
        rpc.reader, rpc.writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        rpc.task = asyncio.create_task(rpc._read())
        try:
            result = await self.client.query_friend_friends("9")
            self.assertEqual(result["friends"], [{"id": "11", "battle_tag": "Other#11"}, {"id": "12", "battle_tag": ""}])
            self.assertTrue(result["complete"])
            self.assertEqual([r.service_hash for r in requests], [FRIENDS, FRIENDS])
            self.assertEqual([r.method for r in requests], [7, 7])
            self.assertEqual([r.body for r in requests], [b"\x08\x09", b"\x08\x09\x10\x7b"])
            self.assertEqual(list(self.client.friends), ["9"])
            self.assertFalse(errors)
        finally:
            release.set()
            await rpc.close()
            server.close()
            await server.wait_closed()

    async def test_denial_is_error_including_after_a_successful_page(self):
        for responses in ([RpcError(3)], [Frame(body=entry(11) + uint(2, 1)), RpcError(3)]):
            self.rpc.call.side_effect = responses
            with self.assertRaisesRegex(ValueError, "拒绝.*3"):
                await self.client.query_friend_friends("9")

    async def test_timeout_distinguishes_no_result_from_partial(self):
        self.rpc.call.side_effect = asyncio.TimeoutError
        with self.assertRaisesRegex(ValueError, "超时"):
            await self.client.query_friend_friends("9")
        self.rpc.call.side_effect = [Frame(body=entry(11) + uint(2, 1)), asyncio.TimeoutError]
        result = await self.client.query_friend_friends("9")
        self.assertFalse(result["complete"])
        self.assertIn("超时", result["warning"])
        self.assertEqual(len(result["friends"]), 1)

    async def test_repeated_cursor_and_page_limit_report_partial(self):
        self.rpc.call.return_value = Frame(body=entry(11) + uint(2, 1))
        result = await self.client.query_friend_friends("9")
        self.assertFalse(result["complete"])
        self.assertIn("重复", result["warning"])
        self.rpc.call.side_effect = [Frame(body=uint(2, i)) for i in range(1, 21)]
        result = await self.client.query_friend_friends("9")
        self.assertFalse(result["complete"])
        self.assertIn("20 页", result["warning"])

    async def test_empty_response_and_malformed_response(self):
        self.rpc.call.return_value = Frame()
        result = await self.client.query_friend_friends("9")
        self.assertEqual(result["friends"], [])
        self.assertTrue(result["complete"])
        self.rpc.call.return_value = Frame(body=entry(0))
        with self.assertRaisesRegex(ValueError, "解析"):
            await self.client.query_friend_friends("9")
        for body in (uint(1, 9), text(2, "bad")):
            with self.assertRaises(ProtocolError):
                decode_friend_of_friends(body)

    async def test_session_switch_and_nonfriend_never_return_stale_data(self):
        with self.assertRaises(ValueError):
            await self.client.query_friend_friends("10")
        self.rpc.call.assert_not_awaited()
        async def changed(*args, **kwargs):
            self.client.owner = "3"
            return Frame(body=entry(11))
        self.rpc.call.side_effect = changed
        with self.assertRaisesRegex(ConnectionError, "改变"):
            await self.client.query_friend_friends("9")


class FriendFriendsCommandTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_features.FeatureTests.asyncSetUp
    asyncTearDown = test_features.FeatureTests.asyncTearDown

    async def test_public_command_number_battletag_blacklist_and_unchanged_own_list(self):
        self.instance.client.query_friend_friends = AsyncMock(return_value={"friends": [{"id": "11", "battle_tag": "Other#11"},
            {"id": "12", "battle_tag": ""}], "complete": True, "warning": "", "pages": 1})
        args = dict(platform="qq", user_id="456", stream_id="s")
        await self.instance.command_control(operation="好友", **args)
        for selector in ("1", "Friend#9"):
            result = await self.instance.command_control(matched_groups={"friends_operation": "好友的好友", "friends_selector": selector}, **args)
            self.assertIn("Friend#9 的好友", result[1])
            self.assertIn("1. Other#11", result[1])
            self.assertIn("未公开 BattleTag", result[1])
        self.assertEqual(list(self.instance.client.friends), ["9"])
        self.instance.client.query_friend_friends.reset_mock()
        self.config["access"]["query_blacklist"] = ["qq:456"]
        self.instance.set_plugin_config(self.config)
        result = await self.instance.command_control(operation="好友的好友", friends_selector="Friend#9", **args)
        self.assertIn("黑名单", result[1])
        self.instance.client.query_friend_friends.assert_not_awaited()

    async def test_command_displays_denial_without_empty_list(self):
        self.instance.client.query_friend_friends = AsyncMock(side_effect=ValueError("服务端拒绝查看"))
        result = await self.instance.command_control(platform="qq", user_id="456", stream_id="s",
            operation="好友的好友", friends_selector="Friend#9")
        self.assertEqual(result[1], "服务端拒绝查看")
