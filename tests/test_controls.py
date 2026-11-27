from __future__ import annotations

import asyncio
import logging
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import plugin
from bnet.client import BnetClient
from bnet.login import LoginAttempt, ORIGIN
from bnet.rpc import Rpc
from bnet.storage import Store


class StalledTLSWriter:
    """TLS peer never acknowledges shutdown; only abort finishes the transport."""
    def __init__(self):
        self.closing = False
        self.aborted = False
        self.transport = self
        self.finished = asyncio.Event()

    def close(self):
        self.closing = True

    def abort(self):
        self.aborted = True
        self.finished.set()

    def is_closing(self):
        return self.closing

    async def wait_closed(self):
        await self.finished.wait()


class ShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_stalled_tls_shutdown_releases_pending_calls_and_aborts(self):
        rpc = Rpc()
        writer = rpc.writer = StalledTLSWriter()
        pending = asyncio.get_running_loop().create_future()
        rpc.pending[1] = pending
        rpc.task = asyncio.create_task(asyncio.Event().wait())
        with patch("bnet.rpc.CLOSE_TIMEOUT", 0.03, create=True):
            task = asyncio.create_task(rpc.close())
            try:
                done, _ = await asyncio.wait([task], timeout=0.3)
                self.assertIn(task, done, "RPC close waits forever for TLS shutdown acknowledgement")
                await task
                self.assertTrue(writer.aborted)
                self.assertTrue(rpc.closed.is_set())
                self.assertIsNone(rpc.task)
                self.assertEqual(rpc.pending, {})
                with self.assertRaises(ConnectionError):
                    await pending
            finally:
                writer.abort()
                task.cancel()
                rpc.task and rpc.task.cancel()
                await asyncio.gather(task, *([rpc.task] if rpc.task else []), return_exceptions=True)
                if not pending.done():
                    pending.cancel()

    async def test_cancellation_aborts_tls_transport(self):
        rpc = Rpc()
        writer = rpc.writer = StalledTLSWriter()
        task = asyncio.create_task(rpc.close())
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(writer.aborted)
        self.assertTrue(rpc.closed.is_set())


class ControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.plugin = plugin.create_plugin()
        self.plugin.set_plugin_config({})
        self.plugin.store = Store(Path(self.folder.name))
        self.plugin.store.save_ticket("ST-test-only")
        self.plugin._ctx = types.SimpleNamespace(logger=logging.getLogger("controls"))
        self.client = self.plugin.client = BnetClient(self.plugin.store, event=self.plugin._event)
        self.rpc = self.client.rpc = Rpc()
        self.writer = self.rpc.writer = StalledTLSWriter()
        self.rpc.task = asyncio.create_task(asyncio.Event().wait())
        self.client.state = "正在使用保存的登录凭证恢复认证"
        async def stalled():
            try:
                await asyncio.Event().wait()
            finally:
                await self.client._cleanup()
        self.client.runner = asyncio.create_task(stalled())
        await asyncio.sleep(0)

    async def asyncTearDown(self):
        self.writer.abort()
        await self.client.stop()
        self.plugin.store.close()
        self.folder.cleanup()

    async def operate(self, name):
        async def connect():
            if self.client._fresh_login:
                self.client.attempt = LoginAttempt(ORIGIN +
                    "/login/flow/app?ref=https%3A%2F%2Foauth.g.mkey.163.com%2Ftest")
                await self.client.set_state("等待官方网页登录")
            await asyncio.Event().wait()
        self.client._connect = connect
        with patch("bnet.rpc.CLOSE_TIMEOUT", 0.03):
            async with asyncio.timeout(3):
                result = await getattr(self.plugin, name)()
        self.assertTrue(result["success"])
        self.assertTrue(self.writer.aborted)
        self.assertTrue(self.rpc.closed.is_set())
        return result

    async def test_connect_returns_while_previous_tls_shutdown_is_stalled(self):
        await self.operate("web_connect")
        self.assertEqual(self.plugin.store.ticket(), "ST-test-only")
        self.assertFalse(self.client.runner.done())

    async def test_disconnect_returns_and_preserves_credentials(self):
        await self.operate("web_disconnect")
        self.assertIsNone(self.client.runner)
        self.assertIsNone(self.client.rpc)
        self.assertEqual(self.plugin.store.ticket(), "ST-test-only")

    async def test_logout_returns_and_deletes_credentials(self):
        await self.operate("web_logout")
        self.assertEqual(self.plugin.store.ticket(), "")
        self.assertEqual(self.client.state, "已退出")

    async def test_relogin_bypasses_saved_ticket_without_deleting_it(self):
        await self.operate("web_relogin")
        await asyncio.sleep(0)
        self.assertTrue((await self.plugin.web_login_request())["request_id"])
        self.assertEqual(self.plugin.store.ticket(), "ST-test-only")

    async def test_concurrent_disconnects_complete_without_double_cleanup(self):
        with patch("bnet.rpc.CLOSE_TIMEOUT", 0.03):
            async with asyncio.timeout(3):
                results = await asyncio.gather(self.plugin.web_disconnect(), self.plugin.web_disconnect())
        self.assertTrue(all(result["success"] for result in results))
        self.assertIsNone(self.client.rpc)
        self.assertEqual(self.plugin.store.ticket(), "ST-test-only")
