from __future__ import annotations

import asyncio
import contextlib
import logging
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from bnet.client import (AUTH, AUTH_LISTENER, CHAT, CHAT_LISTENERS, FRIENDS,
                         PRESENCE, SESSION, SESSION_LISTENER, BnetClient)
from bnet.rpc import Rpc
from bnet.storage import Store
from bnet.wire import Frame, Message, blob, text, uint
import plugin


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.folder.name))
        self.store.save_ticket("test-saved-ticket")
        self.events = []

    async def asyncTearDown(self):
        self.store.close()
        self.folder.cleanup()

    async def test_rpc_session_over_local_stream(self):
        errors = []
        requests = []
        async def server(reader, writer):
            try:
                while True:
                    frame = await Frame.read(reader)
                    if frame.service == 254:
                        continue
                    requests.append(frame)
                    body = b""
                    if frame.service_hash is None:
                        listeners = Message(frame.body).child(2).messages(3)
                        self.assertEqual([(n.integer(1), n.integer(2)) for n in listeners], [
                            (1898188341, 1), ((-1143335137) & 0xffffffff, 2), (1650548257, 3),
                            ((-193816823) & 0xffffffff, 4), ((-608167287) & 0xffffffff, 5)])
                    elif frame.service_hash == AUTH:
                        self.assertEqual(Message(frame.body).string(12), "test-saved-ticket")
                        auth = uint(1, 0) + blob(2, uint(2, 2)) + text(7, "Test#1234")
                        high = (2 << 56) | (5 << 32) | 4288624
                        auth += blob(3, uint(1, high) + uint(2, 10))
                        writer.write(Frame(0, 5, 100, auth, service_hash=AUTH_LISTENER).encode())
                    elif frame.service_hash == SESSION:
                        handle = Message(frame.body).child(1)
                        self.assertEqual([handle.integer(i) for i in (1, 2, 3)], [10, 4288624, 5])
                        writer.write(Frame(0, 1, 101, uint(1, 0), service_hash=SESSION_LISTENER).encode())
                    elif frame.service_hash == FRIENDS and frame.method == 5:
                        body = blob(1, uint(1, 9) + text(3, "Friend#9"))
                    elif frame.service_hash == PRESENCE and frame.method == 5:
                        self.assertEqual(Message(frame.body).integer(2), 0)
                        key = uint(1, 16974) + uint(2, 1) + uint(3, 22)
                        body = blob(1, uint(1, 9) + blob(3, blob(1, key) + blob(2, uint(2, 1))))
                    writer.write(Frame(254, 0, frame.token, body).encode())
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionResetError):
                pass
            except Exception as exc:
                errors.append(exc)
            finally:
                writer.close()
                await writer.wait_closed()
        listener = await asyncio.start_server(server, "127.0.0.1", 0)
        port = listener.sockets[0].getsockname()[1]
        # Only TLS transport opening is replaced; actual framing, reader,
        # pending futures, session notifications and client lifecycle run.
        real_open = asyncio.open_connection
        async def local_open(*args, **kwargs):
            return await real_open("127.0.0.1", port)
        client = BnetClient(self.store)
        try:
            with patch("bnet.rpc.asyncio.open_connection", local_open):
                await client._connect()
                self.assertTrue(client.ready)
                self.assertEqual(client.owner, "2")
                self.assertEqual(client.friends["9"]["status"], "在线")
        finally:
            await client.stop()
            listener.close()
            await listener.wait_closed()
        self.assertFalse(errors, errors)
        self.assertGreaterEqual(len(requests), 7)

    async def test_disconnection_does_not_authenticate(self):
        class ClosedRpc:
            def __init__(self):
                self.closed = asyncio.Event()
                self.notifications = asyncio.Queue()
            async def connect(self):
                pass
            async def call(self, service, *args, **kwargs):
                if service == AUTH:
                    self.closed.set()
                    await self.notifications.put(None)
                return Frame(254)
            async def close(self):
                self.closed.set()
        client = BnetClient(self.store, rpc_factory=ClosedRpc)
        try:
            with self.assertRaises(ConnectionError):
                await asyncio.wait_for(client._connect(), 2)
            self.assertFalse(client.ready)
        finally:
            await client.stop()

    async def test_history_unknown_and_duplicate_never_autoreply(self):
        async def event(kind, item):
            self.events.append((kind, item))
        client = BnetClient(self.store, event=event)
        client.owner = "2"
        client.started = time.time() - 1
        client.rpc = types.SimpleNamespace(closed=asyncio.Event())
        client.ready_event.set()
        async def notification(timestamp, content):
            mid = uint(1, int(timestamp * 1_000_000))
            item = blob(1, mid) + uint(2, 9) + uint(3, 2) + text(5, content)
            await client._notification(Frame(0, 1, 1, blob(2, item), service_hash=next(iter(CHAT_LISTENERS))))
        await notification(1, "unknown")
        await notification(time.time() - 100, "history")
        now = time.time()
        await notification(now, "new")
        await notification(now, "new")
        self.assertEqual([item["text"] for kind, item in self.events], ["new"])
        self.assertEqual(len(self.store.messages("2")), 3)

    async def test_reconnect_and_cancel_cleanly(self):
        client = BnetClient(self.store)
        connections = []
        class Link:
            def __init__(self):
                self.closed = asyncio.Event()
            async def close(self):
                self.closed.set()
        async def connect():
            connections.append(True)
            if len(connections) == 1:
                raise ConnectionError("simulated")
            client.rpc = Link()
            client.ready_event.set()
            client._last_refresh = time.monotonic()
        client._connect = connect
        await client.start()
        try:
            await asyncio.wait_for(client.ready_event.wait(), 3)
            self.assertEqual(len(connections), 2)
        finally:
            await client.stop()
        self.assertFalse(client.ready)
        self.assertIsNone(client.runner)

    async def test_send_rechecks_session_after_rate_wait(self):
        calls = []
        async def call(*args, **kwargs):
            calls.append(args)
            return Frame(254)
        client = BnetClient(self.store)
        client.owner = "2"
        client.started = 1
        client.rpc = types.SimpleNamespace(closed=asyncio.Event(), call=call)
        client.friends = {"9": {"id": "9"}}
        client.ready_event.set()
        client.last_sent = time.monotonic() - 1.97
        task = asyncio.create_task(client.send_text("9", "test"))
        await asyncio.sleep(0)
        client.owner = "different-account"
        with self.assertRaises(ConnectionError):
            await task
        self.assertEqual(calls, [])

    async def test_history_pagination_never_emits(self):
        calls = []
        async def event(*args):
            self.events.append(args)
        async def call(service, method, body, **kwargs):
            calls.append(Message(body))
            item = blob(1, uint(1, int(time.time() * 1_000_000))) + uint(2, 9) + uint(3, 2) + text(5, "history")
            return Frame(254, body=blob(1, item) + uint(2, 99))
        client = BnetClient(self.store, event=event)
        client.owner = "2"
        client.rpc = types.SimpleNamespace(closed=asyncio.Event(), call=call)
        client.friends = {"9": {"id": "9"}}
        client.ready_event.set()
        result = await client.history("9", "100")
        self.assertEqual(calls[0].integer(4), 100)
        self.assertEqual(result["cursor"], "99")
        self.assertTrue(result["messages"][0]["historical"])
        self.assertEqual(self.events, [])


class PluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.instance = plugin.create_plugin()
        config = self.instance.get_default_config()
        config["gateway"].update(enabled=True, peer_ids=["9"])
        self.instance.set_plugin_config(config)
        self.instance.store = Store(Path(self.folder.name))
        self.sent = []
        async def send(peer, content):
            self.sent.append((peer, content))
            await asyncio.sleep(0)
            return {"success": True, "message_id": "external1"}
        self.instance.client = types.SimpleNamespace(ready=True, owner="2", started=1,
            friends={"9": {"battle_tag": "Friend#9"}}, send_text=send)

    async def asyncTearDown(self):
        self.instance.store.close()
        self.folder.cleanup()

    def outgoing(self, mid="1", **kwargs):
        return {"platform": "battlenet", "account_id": "2", "message_id": mid,
                "message_info": {"additional_config": {"platform_io_target_user_id": "9"}},
                "raw_message": [{"type": "text", "data": "hello"}], **kwargs}

    async def test_concurrent_and_durable_outgoing_dedupe(self):
        a, b = await asyncio.gather(*(self.instance.gateway_send(self.outgoing()) for _ in range(2)))
        self.assertTrue(a["success"])
        self.assertEqual(len(self.sent), 1)
        self.instance.store.close()
        self.instance.store = Store(Path(self.folder.name))
        self.assertTrue((await self.instance.gateway_send(self.outgoing()))["success"])
        self.assertEqual(len(self.sent), 1)

    async def test_uncertain_send_not_retried(self):
        async def timeout(*args):
            self.sent.append(args)
            raise asyncio.TimeoutError()
        self.instance.client.send_text = timeout
        self.assertFalse((await self.instance.gateway_send(self.outgoing()))["success"])
        self.assertFalse((await self.instance.gateway_send(self.outgoing()))["success"])
        self.assertEqual(len(self.sent), 1)

    async def test_wrong_account_nontext_and_whitelist(self):
        for msg in (self.outgoing(account_id="3"), self.outgoing(raw_message=[{"type": "image", "data": "x"}]),
                    self.outgoing(message_info={"additional_config": {"target_user_id": "10"}})):
            self.assertFalse((await self.instance.gateway_send(msg))["success"])
        self.assertEqual(self.sent, [])
        with self.assertRaises(ValueError):
            await self.instance.tool_friends(stream_id="unknown")
        with self.assertRaises(ValueError):
            await self.instance.web_send("9", "hello")

    async def test_inbound_canonical_text_segment(self):
        received = []
        async def route(*args, **kwargs):
            received.append(args[1])
            return True
        self.instance._ctx = types.SimpleNamespace(gateway=types.SimpleNamespace(route_message=route),
                                                   logger=logging.getLogger("test"))
        worker = asyncio.create_task(self.instance._inbound_worker())
        await self.instance.inbound_queue.put(("2", 1, {"id": "new1", "peer": "9", "time": time.time(), "text": "hi"}))
        await self.instance.inbound_queue.join()
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        self.assertEqual(received[0]["raw_message"], [{"type": "text", "data": "hi"}])

    async def test_config_enables_autoconnect_and_disable_stops(self):
        calls = []
        async def start():
            calls.append("start")
        async def stop():
            calls.append("stop")
        async def state(*args, **kwargs):
            return True
        self.instance.client.start = start
        self.instance.client.stop = stop
        self.instance._ctx = types.SimpleNamespace(gateway=types.SimpleNamespace(update_state=state))
        config = self.instance.get_default_config()
        config["connection"]["auto_connect"] = True
        await self.instance.on_config_update("self", config, "1")
        config["plugin"]["enabled"] = False
        await self.instance.on_config_update("self", config, "2")
        self.assertEqual(calls, ["start", "stop"])


class RpcTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_is_single_write(self):
        rpc = Rpc()
        writes = []
        async def write(frame):
            writes.append(frame)
        rpc.write = write
        with self.assertRaises(asyncio.TimeoutError):
            await rpc.call(CHAT, 4, b"test", timeout=0.01)
        self.assertEqual(len(writes), 1)
        self.assertEqual(rpc.pending, {})
