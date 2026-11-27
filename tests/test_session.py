from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from bnet.client import (AUTH, AUTH_LISTENER, FRIENDS,
                         PRESENCE, SESSION, SESSION_LISTENER, BnetClient)
from bnet.rpc import Rpc
from bnet.rpc import RpcError
from bnet.login import ORIGIN
from bnet.storage import Store
from bnet.wire import Frame, Message, blob, text, uint
from test_core import callback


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
        await self.session_over_local_stream("direct")

    async def test_saved_ticket_logon_falls_back_on_new_connection(self):
        await self.session_over_local_stream("fallback")

    async def test_saved_ticket_challenge_submits_verification(self):
        await self.session_over_local_stream("challenge")

    async def test_rejected_verification_retains_ticket_and_requests_new_login(self):
        await self.session_over_local_stream("rejected")

    async def test_network_failure_during_verification_retains_ticket_without_alert(self):
        await self.session_over_local_stream("network")

    async def test_helper_login_saves_ticket_then_restores_after_store_reopen(self):
        await self.session_over_local_stream("helper-reload")

    async def test_stalled_saved_auth_automatically_generates_fresh_web_login(self):
        await self.session_over_local_stream("stalled")

    async def session_over_local_stream(self, mode):
        errors = []
        requests = []
        connections = []
        events = []
        if mode == "helper-reload":
            self.store.clear_ticket()
        async def event(kind, data):
            events.append(kind)
        async def server(reader, writer):
            connections.append(writer)
            number = len(connections)
            try:
                while True:
                    frame = await Frame.read(reader)
                    if frame.service == 254:
                        continue
                    requests.append(frame)
                    body = b""
                    status = 0
                    if frame.service_hash is None:
                        listeners = Message(frame.body).child(2).messages(3)
                        self.assertEqual([(n.integer(1), n.integer(2)) for n in listeners], [
                            (1898188341, 1), ((-1143335137) & 0xffffffff, 2),
                            ((-193816823) & 0xffffffff, 4), ((-608167287) & 0xffffffff, 5)])
                    elif frame.service_hash == AUTH:
                        fields = Message(frame.body)
                        if frame.method == 1 and mode == "fallback" and number == 1:
                            self.assertEqual(fields.string(12), "test-saved-ticket")
                            status = 3  # Cached-ticket Logon is unsupported.
                        elif frame.method == 1 and mode != "direct":
                            expected = "test-saved-ticket" if mode in ("challenge", "rejected", "network", "stalled") else ""
                            if mode == "rejected" and number > 1:
                                expected = ""
                            if mode == "stalled" and number > 1:
                                expected = ""
                            if mode == "helper-reload" and number > 1:
                                expected = "ST-test-only"
                            self.assertEqual(fields.string(12), expected)
                            challenge = text(2, "web_auth_url") + text(3, ORIGIN +
                                "/login/flow/app?ref=https%3A%2F%2Foauth.g.mkey.163.com%2Ftest")
                            writer.write(Frame(0, 1, 99, challenge, service_hash=AUTH_LISTENER).encode())
                        elif frame.method == 7 and mode == "rejected":
                            status = 6
                        elif frame.method == 7 and mode == "network":
                            writer.close()
                            return
                        elif frame.method == 7 and mode == "stalled":
                            pass  # ACK the RPC, but never send LogonComplete.
                        else:
                            if frame.method == 7:
                                self.assertEqual(fields.string(1), "ST-test-only" if mode == "helper-reload" else "test-saved-ticket")
                            else:
                                self.assertEqual(fields.string(12), "test-saved-ticket")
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
                    writer.write(Frame(254, 0, frame.token, body, status=status).encode())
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
        client = BnetClient(self.store, event=event)
        try:
            with patch("bnet.rpc.asyncio.open_connection", local_open):
                if mode == "stalled":
                    with patch("bnet.client.RESTORE_TIMEOUT", 0.08):
                        await client.start()
                        async with asyncio.timeout(3):
                            while not client.attempt:
                                await asyncio.sleep(0.01)
                        self.assertTrue(client.login_request()["request_id"])
                        self.assertEqual(self.store.ticket(), "test-saved-ticket")
                        self.assertFalse(client._credential_invalid)
                        self.assertEqual(events.count("credential_invalid"), 0)
                        self.assertIn("恢复认证", client.last_error)
                        self.assertEqual(len(connections), 2)
                        self.assertFalse(errors, errors)
                        return
                if mode in ("rejected", "network"):
                    with self.assertRaises(RpcError if mode == "rejected" else ConnectionError):
                        await asyncio.wait_for(client._connect(), 3)
                    self.assertFalse(client.ready)
                    self.assertEqual(self.store.ticket(), "test-saved-ticket")
                    self.assertEqual(events.count("credential_invalid"), int(mode == "rejected"))
                    self.assertEqual(client._needs_login, mode == "rejected")
                    if mode == "rejected":
                        await client.stop()
                        client = BnetClient(self.store, event=event)
                        self.assertTrue(client._credential_invalid)
                        task = asyncio.create_task(client._connect())
                        try:
                            async with asyncio.timeout(3):
                                while not client.attempt:
                                    await asyncio.sleep(0.01)
                            self.assertTrue(client.login_request()["request_id"])
                            self.assertEqual(self.store.ticket(), "test-saved-ticket")
                        finally:
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                    self.assertFalse(errors, errors)
                    return
                if mode == "helper-reload":
                    task = asyncio.create_task(client._connect())
                    try:
                        async with asyncio.timeout(3):
                            while not client.attempt:
                                await asyncio.sleep(0.01)
                        await client.import_login(json.dumps(client.attempt.result(callback(client.attempt))))
                        await asyncio.wait_for(task, 3)
                    finally:
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                    self.assertEqual(self.store.ticket(), "ST-test-only")
                    self.assertEqual(self.store.setting("account"), {"id": "2", "battle_tag": "Test#1234"})
                    key = (self.store.directory / "credential.key").read_bytes()
                    await client.stop()
                    self.store.close()
                    self.store = Store(Path(self.folder.name))
                    self.assertEqual((self.store.directory / "credential.key").read_bytes(), key)
                    self.assertEqual(self.store.ticket(), "ST-test-only")
                    client = BnetClient(self.store, event=event)
                await asyncio.wait_for(client._connect(), 3)
                self.assertTrue(client.ready)
                self.assertEqual(client.owner, "2")
                self.assertEqual(client.friends["9"]["status"], "在线")
                self.assertEqual(events.count("credential_invalid"), 0)
                if mode == "fallback":
                    self.assertEqual(len(connections), 2)
                    self.assertEqual([(f.method, Message(f.body).string(12)) for f in requests
                        if f.service_hash == AUTH and f.method == 1], [(1, "test-saved-ticket"), (1, "")])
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


class RpcTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_is_single_write(self):
        rpc = Rpc()
        writes = []
        async def write(frame):
            writes.append(frame)
        rpc.write = write
        with self.assertRaises(asyncio.TimeoutError):
            await rpc.call(FRIENDS, 5, b"test", timeout=0.01)
        self.assertEqual(len(writes), 1)
        self.assertEqual(rpc.pending, {})
