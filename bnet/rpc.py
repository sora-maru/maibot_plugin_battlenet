"""Async TLS RPC with a separate notification queue (never block the reader)."""

from __future__ import annotations

import asyncio
import contextlib
import ssl

from .wire import Frame

HOST = "cn.actual.battlenet.com.cn"
PORT = 1119
CLOSE_TIMEOUT = 1.0


class RpcError(RuntimeError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"战网 RPC 返回错误 {status}")


class Rpc:
    def __init__(self):
        self.reader = None
        self.writer = None
        self.task = None
        self.pending: dict[int, asyncio.Future] = {}
        self.notifications: asyncio.Queue[Frame | None] = asyncio.Queue(maxsize=2048)
        self.token = 0
        self.lock = asyncio.Lock()
        self.close_lock = asyncio.Lock()
        self.closed = asyncio.Event()
        self.error = ""

    async def connect(self) -> None:
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(HOST, PORT, ssl=ssl.create_default_context(), server_hostname=HOST), 10)
        self.task = asyncio.create_task(self._read(), name="bnet-rpc-reader")

    async def write(self, frame: Frame) -> None:
        if not self.writer or self.writer.is_closing():
            raise ConnectionError("战网连接未就绪")
        async with self.lock:
            self.writer.write(frame.encode())
            await self.writer.drain()

    async def call(self, service_hash: int | None, method: int, body: bytes = b"", timeout: float = 20) -> Frame:
        if self.closed.is_set():
            raise ConnectionError("战网连接已断开")
        self.token = (self.token % 0xFFFFFFFE) + 1
        token = self.token
        future = asyncio.get_running_loop().create_future()
        self.pending[token] = future
        try:
            await self.write(Frame(0, method, token, body, service_hash=service_hash))
            frame = await asyncio.wait_for(future, timeout)
            if frame.status:
                raise RpcError(frame.status)
            return frame
        finally:
            self.pending.pop(token, None)

    async def _read(self) -> None:
        try:
            while True:
                frame = await Frame.read(self.reader)
                if frame.service == 254:
                    future = self.pending.pop(frame.token, None)
                    if future and not future.done():
                        future.set_result(frame)
                else:
                    await self.write(Frame(254, 0, frame.token))
                    self.notifications.put_nowait(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Never copy remote payloads or exception strings (may contain credentials) to diagnostics.
            self.error = type(exc).__name__
        finally:
            self.closed.set()
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(ConnectionError("战网连接已断开"))
            self.pending.clear()
            if self.notifications.full():
                self.notifications.get_nowait()
            self.notifications.put_nowait(None)

    async def close(self) -> None:
        # A TLS peer may never acknowledge close_notify. Release callers before
        # waiting for transport shutdown, and never hold controls indefinitely.
        async with self.close_lock:
            self.closed.set()
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(ConnectionError("战网连接已关闭"))
            self.pending.clear()
            task, self.task = self.task, None
            if task and task is not asyncio.current_task():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            writer, self.writer = self.writer, None
            if writer:
                try:
                    writer.close()
                    async with asyncio.timeout(CLOSE_TIMEOUT):
                        await writer.wait_closed()
                except Exception:
                    writer.transport.abort()
                except asyncio.CancelledError:
                    writer.transport.abort()
                    raise
