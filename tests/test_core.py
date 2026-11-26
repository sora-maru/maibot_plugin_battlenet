from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
import tempfile
import threading
import time
import unittest
from pathlib import Path

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from bnet.login import LoginAttempt, LoginError, ORIGIN
from bnet.social import Presence, decode_chat
from bnet.storage import Store
from bnet.wire import Frame, Message, ProtocolError, blob, fixed32, read_varint, text, uint
from login_helper import CallbackServer


def callback(attempt, ticket="ST-test-only"):
    body = text(1, "login") + blob(2, attempt.state) + blob(3, text(1, "ST") + text(2, ticket)) + uint(4, 1)
    pad = padding.PKCS7(128).padder()
    padded = pad.update(body) + pad.finalize()
    iv = bytes(range(16))
    encrypt = Cipher(algorithms.AES(hashlib.sha256(attempt.state).digest()), modes.CBC(iv)).encryptor()
    return base64.b64encode(b"\x01" + iv + encrypt.update(padded) + encrypt.finalize())


class WireTests(unittest.IsolatedAsyncioTestCase):
    def test_fixed_external_bytes(self):
        self.assertEqual(uint(1, 150), bytes.fromhex("089601"))
        self.assertEqual(fixed32(11, 0x0DECFC01), bytes.fromhex("5d01fcec0d"))
        self.assertEqual(Frame(0, 7, 1, b"a", service_hash=0x0DECFC01).encode(),
                         bytes.fromhex("000d08001007180128015d01fcec0d61"))

    def test_invalid_wire(self):
        for value in (b"\x80", b"\xff" * 10, b"\x00", b"\x0a\xff\x01", b"\x0d\x00"):
            with self.subTest(value=value), self.assertRaises(ProtocolError):
                Message(value)
        self.assertEqual(read_varint(bytes.fromhex("ffffffffffffffffff01"))[0], 2**64 - 1)

    async def test_partial_and_coalesced(self):
        reader = asyncio.StreamReader()
        packet = Frame(254, 0, 1, b"abc").encode() + Frame(254, 0, 2).encode()
        task = asyncio.create_task(Frame.read(reader))
        reader.feed_data(packet[:3])
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        reader.feed_data(packet[3:])
        self.assertEqual((await task).body, b"abc")
        self.assertEqual((await Frame.read(reader)).token, 2)
        reader.feed_eof()
        with self.assertRaises(asyncio.IncompleteReadError):
            await Frame.read(reader)


class LoginTests(unittest.TestCase):
    def setUp(self):
        self.attempt = LoginAttempt(ORIGIN + "/login/flow/app?ref=https%3A%2F%2Foauth.g.mkey.163.com%2Ftest")

    def test_offline_encrypted_callback(self):
        body = callback(self.attempt)
        self.assertEqual(self.attempt.validate_callback(self.attempt.path, body), "ST-test-only")
        copy = LoginAttempt.from_request(self.attempt.request())
        self.assertEqual(copy.consume(self.attempt.result(body)), "ST-test-only")
        with self.assertRaises(LoginError):
            copy.consume(self.attempt.result(body))

    def test_foreign_result_and_nonobject_rejected(self):
        other = LoginAttempt(self.attempt.web_url)
        with self.assertRaises(LoginError):
            self.attempt.consume(other.result(callback(other)))
        with self.assertRaises(LoginError):
            self.attempt.consume("[]")

    def test_path_state_expiry(self):
        body = callback(self.attempt)
        with self.assertRaises(LoginError):
            self.attempt.validate_callback("/wrong", body)
        self.attempt.state = b"different-state-value"
        with self.assertRaises(LoginError):
            self.attempt.validate_callback(self.attempt.path, body)
        self.attempt.expires_at = time.time() - 1
        with self.assertRaises(LoginError):
            self.attempt.request()

    def test_url_and_expiry_restrictions(self):
        for url in ("http://account.battlenet.com.cn/login", "https://account.battlenet.com.cn.evil/login",
                    "https://x@account.battlenet.com.cn/login", "https://account.battlenet.com.cn:444/login"):
            with self.subTest(url=url), self.assertRaises(LoginError):
                LoginAttempt(url)
        with self.assertRaises(LoginError):
            self.attempt.handoff_url(ORIGIN + "/login/flow/app?ref=https://evil.example/", 12345)
        request = self.attempt.request()
        request["expires_at"] = float("nan")
        with self.assertRaises(LoginError):
            LoginAttempt.from_request(request)
        self.assertIn("127.0.0.1%3A12345", self.attempt.handoff_url(self.attempt.web_url, 12345))

    def test_real_loopback_server_restrictions(self):
        server = CallbackServer(self.attempt)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def post(path, origin=ORIGIN):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            conn.request("POST", path, callback(self.attempt), {"Origin": origin})
            response = conn.getresponse()
            status = response.status
            response.read()
            conn.close()
            return status
        try:
            self.assertEqual(post("/wrong"), 403)
            self.assertEqual(post(self.attempt.path, "https://evil.example"), 403)
            self.assertEqual(post(self.attempt.path), 200)
            server.results.get_nowait()
            self.assertEqual(post(self.attempt.path), 409)
        finally:
            server.shutdown()
            server.server_close()


class StoreTests(unittest.TestCase):
    def test_credentials_isolation_retention_and_durable_send(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder))
            store.save_ticket("ST-test-only")
            self.assertNotIn(b"ST-test-only", (Path(folder) / "credential.bin").read_bytes())
            self.assertEqual(store.ticket(), "ST-test-only")
            item = {"id": "1", "peer": "9", "time": 10, "text": "test"}
            self.assertTrue(store.add_message("a", item))
            self.assertFalse(store.add_message("a", item))
            self.assertEqual(store.messages("b"), [])
            store.save_friends("a", [{"id": "9"}])
            self.assertEqual(store.friends("b"), [])
            self.assertTrue(store.reserve_send("a", "host-1")[0])
            store.close()
            store = Store(Path(folder))
            self.assertFalse(store.reserve_send("a", "host-1")[0])
            store.finish_send("a", "host-1", {"success": True})
            self.assertTrue(store.reserve_send("a", "host-1")[1]["success"])
            store.clear_history("a")
            self.assertEqual(store.messages("a"), [])
            self.assertFalse(store.reserve_send("a", "host-1")[0])
            store.clear_ticket()
            self.assertEqual(store.ticket(), "")
            store.close()


class SocialTests(unittest.TestCase):
    def test_presence_tombstone_and_unknown(self):
        p = Presence()
        self.assertEqual(p.summary("9")["updated_at"], 0)
        key = blob(1, uint(1, 16974) + uint(2, 1) + uint(3, 22))
        def update(value, version, deleted=False):
            return blob(1, uint(1, 9) + blob(3, key + blob(2, uint(2, value))
                                           + uint(4, version) + uint(3, int(deleted))))
        p.apply(update(1, 1))
        self.assertEqual(p.summary("9")["status"], "在线")
        p.apply(update(0, 3, True))
        p.apply(update(1, 2))
        self.assertEqual(p.summary("9")["status"], "未知")

    def test_chat_missing_timestamp_never_new(self):
        item = Message(blob(1, b"\x08\x01") + uint(2, 9) + uint(3, 2) + text(5, "old"))
        self.assertEqual(decode_chat(item, "2")["time"], 0)
        self.assertIsNone(decode_chat(item, "3"))
        self.assertTrue(decode_chat(item, "2", historical=True)["historical"])


if __name__ == "__main__":
    unittest.main()
