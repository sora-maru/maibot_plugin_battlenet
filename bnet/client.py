"""Portable session and social client. Live compatibility remains experimental."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable

from .login import LoginAttempt
from .rpc import Rpc, RpcError
from .social import Presence, decode_chat, decode_friends
from .storage import Store
from .wire import Message, blob, fixed32, text, uint, varint

AUTH = 0x0DECFC01
SESSION = 0x7B37D770
FRIENDS = 0x5869BE8C
PRESENCE = 0x138D200C
CHAT = 0xFEE1AA14
AUTH_LISTENER = 1898188341
SESSION_LISTENER = (-1129897675) & 0xFFFFFFFF
FRIEND_LISTENERS = {(-608167287) & 0xFFFFFFFF, (-210949572) & 0xFFFFFFFF}
PRESENCE_LISTENERS = {(-193816823) & 0xFFFFFFFF, (-306236853) & 0xFFFFFFFF}
CHAT_LISTENERS = {1650548257, 711939572}


def presence_query(peer: str) -> bytes:
    return uint(1, int(peer)) + uint(2, 0) + b"".join(
        blob(3, uint(1, 16974) + uint(2, 1) + uint(3, number))
        for number in (12, 20, 22, 25))


class BnetClient:
    def __init__(self, store: Store, *, event: Callable[[str, dict], Awaitable[None]] | None = None,
                 refresh_interval: int = 120, rpc_factory=Rpc):
        self.store = store
        self.event = event
        self.refresh_interval = max(30, refresh_interval)
        self.rpc_factory = rpc_factory
        self.rpc = None
        self.runner = None
        self.dispatcher = None
        self.started = 0.0
        self.state = "未连接"
        self.last_error = ""
        self.owner = ""
        self.battle_tag = ""
        self.friends: dict[str, dict] = {}
        self.presence = Presence()
        self.attempt: LoginAttempt | None = None
        self.login_event = asyncio.Event()
        self.session_event = asyncio.Event()
        self.ready_event = asyncio.Event()
        self.refresh_lock = asyncio.Lock()
        self.send_lock = asyncio.Lock()
        self.last_sent = 0.0
        self._pending_ticket = ""
        self._needs_login = False
        self._auth_error = 0
        self._session_error = 0
        self._game_handle = None
        self._friend_dirty = asyncio.Event()

    @property
    def ready(self) -> bool:
        return self.ready_event.is_set() and self.rpc is not None and not self.rpc.closed.is_set()

    def status(self) -> dict:
        return {"state": self.state, "ready": self.ready, "account_id": self.owner,
                "battle_tag": self.battle_tag, "last_error": self.last_error,
                "friend_count": len(self.friends), "login_pending": self.attempt is not None,
                "login_expires_at": self.attempt.expires_at if self.attempt else 0,
                "experimental": True}

    async def emit(self, kind: str, data: dict) -> None:
        if self.event:
            await self.event(kind, data)

    async def set_state(self, state: str) -> None:
        self.state = state
        await self.emit("state", self.status())

    async def start(self) -> None:
        await self.stop()
        self.runner = asyncio.create_task(self._run(), name="bnet-session")

    async def stop(self) -> None:
        if self.runner and self.runner is not asyncio.current_task():
            self.runner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.runner
        self.runner = None
        await self._cleanup()
        await self.set_state("未连接")

    async def logout(self) -> None:
        await self.stop()
        self.store.clear_ticket()
        self.owner, self.battle_tag = "", ""
        self.friends.clear()
        await self.set_state("已退出")

    async def _cleanup(self) -> None:
        self.ready_event.clear()
        self.attempt = None
        self._pending_ticket = ""
        if self.dispatcher:
            self.dispatcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.dispatcher
            self.dispatcher = None
        if self.rpc:
            await self.rpc.close()
            self.rpc = None
        for friend in self.friends.values():
            friend["cached"] = True

    async def _run(self) -> None:
        delay = 1
        while True:
            try:
                self._needs_login = False
                await self._connect()
                delay = 1
                while self.ready:
                    try:
                        await asyncio.wait_for(self._friend_dirty.wait(), timeout=min(5, self.refresh_interval))
                        self._friend_dirty.clear()
                        await asyncio.sleep(1)
                        await self.refresh()
                    except asyncio.TimeoutError:
                        if time.monotonic() - self._last_refresh >= self.refresh_interval:
                            await self.refresh()
                raise ConnectionError("战网连接已断开")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc) if isinstance(exc, RpcError) else type(exc).__name__
                state = "需要重新登录" if self._needs_login else "连接失败，等待重试"
                await self._cleanup()
                await self.set_state(state)
                if self._needs_login:
                    return
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
            finally:
                if asyncio.current_task().cancelling():
                    await self._cleanup()

    async def _connect(self) -> None:
        self.login_event.clear()
        self.session_event.clear()
        self.ready_event.clear()
        self.last_error = ""
        self._pending_ticket = ""
        self.presence = Presence()
        self._game_handle = None
        self._auth_error = 0
        self._session_error = 0
        self._friend_dirty.clear()
        await self.set_state("正在连接")
        self.rpc = self.rpc_factory()
        await self.rpc.connect()
        self.dispatcher = asyncio.create_task(self._dispatch(), name="bnet-notifications")
        listeners = [(1, AUTH_LISTENER), (2, (-1143335137) & 0xFFFFFFFF), (3, 1650548257),
                     (4, (-193816823) & 0xFFFFFFFF), (5, (-608167287) & 0xFFFFFFFF)]
        binds = b"".join(blob(3, fixed32(1, value) + uint(2, number)) for number, value in listeners)
        await self.rpc.call(None, 1, blob(2, binds) + uint(3, 1))
        try:
            ticket = self.store.ticket()
        except Exception:
            self.last_error = "已保存的凭据无法解密，请重新登录"
            ticket = ""
        profile = text(1, "App") + text(2, "Mac") + text(3, "zhCN") + text(5, "17986")
        profile += uint(6, 1) + uint(10, 1) + uint(11, 1) + text(14, "Battle.net/2.53.8.17986")
        if ticket:
            profile += text(12, ticket)
        await self.set_state("正在认证")
        try:
            await self.rpc.call(AUTH, 1, profile)
        except RpcError:
            if not ticket:
                raise
            self.store.clear_ticket()
            self._needs_login = True
            raise
        try:
            await asyncio.wait_for(self.login_event.wait(), 300)
        except asyncio.TimeoutError:
            self._needs_login = True
            raise
        if self._auth_error:
            self._needs_login = True
            self.store.clear_ticket()
            raise RpcError(self._auth_error)
        if self.rpc.closed.is_set():
            raise ConnectionError("认证期间连接已断开")
        if self._game_handle is None:
            raise RuntimeError("登录结果缺少桌面应用会话句柄")
        account, title, region = self._game_handle
        handle = uint(1, account) + uint(2, title) + uint(3, region)
        await self.rpc.call(SESSION, 1, blob(1, handle))
        await asyncio.wait_for(self.session_event.wait(), 60)
        if self._session_error:
            raise RpcError(self._session_error)
        if self.rpc.closed.is_set():
            raise ConnectionError("创建会话期间连接已断开")
        self.started = time.time()
        self.attempt = None
        self.friends = {x["id"]: {**x, "cached": True} for x in self.store.friends(self.owner)}
        # Gateway only becomes available after subscriptions, avoiding historical auto-replies.
        try:
            summary = await self.rpc.call(CHAT, 1)
            self._conversation_peers = [str(item.integer(1)) for item in Message(summary.body).messages(1)]
        except RpcError:
            self._conversation_peers = []
        with contextlib.suppress(RpcError):
            await self.rpc.call(FRIENDS, 1)
        await self.refresh()
        self.ready_event.set()
        await self.set_state("已连接")

    async def _dispatch(self) -> None:
        while True:
            frame = await self.rpc.notifications.get()
            if frame is None:
                self.login_event.set()
                self.session_event.set()
                return
            try:
                await self._notification(frame)
            except Exception as exc:
                self.last_error = "通知解析失败：" + type(exc).__name__

    async def _notification(self, frame) -> None:
        data = Message(frame.body)
        if data.bytes(2) == b"web_auth_url" and data.string(3):
            self.attempt = LoginAttempt(data.string(3))
            await self.set_state("等待官方网页登录")
            return
        service = frame.service_hash
        if service == AUTH_LISTENER and frame.method == 5:
            self._auth_error = data.integer(1)
            if not self._auth_error:
                self.owner = str(data.child(2).integer(2))
                self.battle_tag = data.string(7)
                for game in data.messages(3):
                    high = game.integer(1)
                    if high >> 56 == 2 and high & 0xFFFFFFFF == 4288624:
                        self._game_handle = (game.integer(2), 4288624, (high >> 32) & 255)
                if self.owner == "0" or not self.battle_tag:
                    self._auth_error = 0xFFFFFFFF
                if not self._auth_error and self._game_handle and self._pending_ticket:
                    self.store.save_ticket(self._pending_ticket)
                    self._pending_ticket = ""
            self.login_event.set()
        elif service == SESSION_LISTENER and frame.method == 1:
            self._session_error = data.integer(1)
            self.session_event.set()
        elif service in PRESENCE_LISTENERS and frame.method == 1:
            changed = self.presence.apply(frame.body, 2)
            for peer in changed:
                if peer in self.friends:
                    self.friends[peer].update(self.presence.summary(peer))
        elif service in CHAT_LISTENERS and frame.method in (1, 2):
            item = decode_chat(data.child(2), self.owner, nickname=data.string(3))
            if item and self.store.add_message(self.owner, item):
                if (self.ready and item["direction"] == "in" and not item["historical"]
                        and self.started <= item["time"] <= time.time() + 5):
                    await self.emit("message", item)
        elif service in FRIEND_LISTENERS:
            # Do not await an RPC from a notification callback; enqueue a refresh separately.
            self._friend_dirty.set()

    def login_request(self) -> dict:
        if not self.attempt:
            raise ValueError("尚未收到官方登录请求，请先连接并稍后刷新")
        return self.attempt.request()

    async def import_login(self, payload: str) -> None:
        if not self.attempt or not self.rpc:
            raise ValueError("当前没有等待中的登录请求")
        attempt, rpc = self.attempt, self.rpc
        ticket = attempt.consume(payload)
        self._pending_ticket = ticket
        await rpc.call(AUTH, 7, text(1, ticket))
        if self.rpc is not rpc:
            raise ConnectionError("登录期间连接已改变，请重新发起")
        self.attempt = None
        if not self.login_event.is_set() and not rpc.closed.is_set():
            await self.set_state("登录结果已提交，等待战网确认")

    async def refresh(self) -> None:
        if not self.rpc or self.rpc.closed.is_set():
            raise ConnectionError("尚未连接")
        rpc, owner = self.rpc, self.owner

        def unchanged():
            if self.rpc is not rpc or self.owner != owner or rpc.closed.is_set():
                raise ConnectionError("刷新期间战网会话已改变")

        async with self.refresh_lock:
            unchanged()
            response = await rpc.call(FRIENDS, 5, blob(1, uint(1, 1)))
            unchanged()
            fresh = decode_friends(response.body)
            for peer, item in fresh.items():
                if peer in self.friends:
                    for key in ("status", "game", "details", "updated_at", "cached"):
                        item[key] = self.friends[peer].get(key, item.get(key))
            self.friends = fresh
            peers = list(fresh)
            for offset in range(0, len(peers), 40):
                chunk = peers[offset:offset + 40]
                packed = b"".join(varint(int(peer)) for peer in chunk)
                with contextlib.suppress(RpcError):
                    await rpc.call(PRESENCE, 3, blob(1, packed))
                    unchanged()
            # Subscription can omit an initial snapshot; query without making a
            # large account monopolize the connection indefinitely.
            semaphore = asyncio.Semaphore(4)

            async def snapshot(peer):
                async with semaphore:
                    with contextlib.suppress(RpcError, asyncio.TimeoutError):
                        unchanged()
                        result = await rpc.call(PRESENCE, 5, presence_query(peer), timeout=3)
                        unchanged()
                        self.presence.apply(result.body)

            unknown = [peer for peer in peers if self.presence.summary(peer)["updated_at"] == 0]
            await asyncio.gather(*(snapshot(peer) for peer in unknown[:12]))
            unchanged()
            for peer in peers:
                self.friends[peer].update(self.presence.summary(peer))
            self.store.save_friends(owner, list(self.friends.values()))
            self._last_refresh = time.monotonic()

    async def query_presence(self, peer: str) -> dict:
        self.require_friend(peer)
        rpc, owner = self.rpc, self.owner
        result = await rpc.call(PRESENCE, 5, presence_query(peer))
        if self.rpc is not rpc or self.owner != owner:
            raise ConnectionError("查询期间战网会话已改变")
        self.presence.apply(result.body)
        self.friends[peer].update(self.presence.summary(peer))
        return self.friends[peer]

    def require_friend(self, peer: str) -> None:
        if not self.ready:
            raise ConnectionError("战网尚未就绪")
        if peer not in self.friends:
            raise ValueError("目标必须是当前账号好友列表中的账号 ID")

    async def send_text(self, peer: str, content: str) -> dict:
        self.require_friend(peer)
        owner, epoch, rpc = self.owner, self.started, self.rpc
        content = content.strip()
        if not content or len(content.encode()) > 1024:
            raise ValueError("消息不能为空，UTF-8 长度不能超过 1024 字节")
        async with self.send_lock:
            await asyncio.sleep(max(0, 2 - (time.monotonic() - self.last_sent)))
            self.require_friend(peer)
            if (self.owner, self.started, self.rpc) != (owner, epoch, rpc):
                raise ConnectionError("等待发送期间战网会话已改变，请先核对账号")
            self.last_sent = time.monotonic()
            # Deliberately never retry a send: timeout could mean delivery succeeded.
            response = await rpc.call(CHAT, 4, uint(1, int(peer)) + blob(2, text(1, content)))
        identifier = Message(response.body).child(1).bytes(1)
        if identifier:
            self.store.add_message(owner, {"id": identifier.hex(), "peer": peer, "direction": "out",
                                               "text": content, "time": time.time(), "historical": False})
        return {"success": True, "message_id": identifier.hex(), "content": "战网服务端已受理"}

    async def history(self, peer: str, cursor: str = "") -> dict:
        self.require_friend(peer)
        rpc, owner = self.rpc, self.owner
        body = uint(1, int(peer)) + blob(2, uint(3, 20) + uint(4, 0))
        if cursor:
            body += uint(4, int(cursor))
        result = Message((await rpc.call(CHAT, 3, body)).body)
        if self.rpc is not rpc or self.owner != owner:
            raise ConnectionError("查询历史期间战网会话已改变")
        messages = []
        for item in result.messages(1):
            decoded = decode_chat(item, owner, historical=True)
            if decoded and decoded["peer"] == peer:
                self.store.add_message(owner, decoded)
                messages.append(decoded)
        return {"messages": messages, "cursor": str(result.integer(2)) if result.integer(2) else ""}
