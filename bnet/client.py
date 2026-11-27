"""Portable session and social client. Live compatibility remains experimental."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable

from .login import LoginAttempt
from .rpc import Rpc, RpcError
from .social import Presence, decode_friend_of_friends, decode_friends
from .storage import Store
from .wire import Message, ProtocolError, blob, fixed32, text, uint, varint

AUTH = 0x0DECFC01
SESSION = 0x7B37D770
FRIENDS = 0x5869BE8C
PRESENCE = 0x138D200C
AUTH_LISTENER = 1898188341
SESSION_LISTENER = (-1129897675) & 0xFFFFFFFF
FRIEND_LISTENERS = {(-608167287) & 0xFFFFFFFF, (-210949572) & 0xFFFFFFFF}
PRESENCE_LISTENERS = {(-193816823) & 0xFFFFFFFF, (-306236853) & 0xFFFFFFFF}
RESTORE_TIMEOUT = 30


class RestoreTimeout(TimeoutError):
    """Saved authentication stalled; retry with a fresh official challenge."""


def presence_query(peer: str) -> bytes:
    return uint(1, int(peer)) + uint(2, 0) + b"".join(
        blob(3, uint(1, 16974) + uint(2, 1) + uint(3, number))
        for number in (12, 20, 22, 25))


class BnetClient:
    def __init__(self, store: Store, *, event: Callable[[str, dict], Awaitable[None]] | None = None,
                 refresh_interval: int = 60, rpc_factory=Rpc):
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
        self._pending_ticket = ""
        self._needs_login = False
        self._auth_error = 0
        self._session_error = 0
        self._game_handle = None
        self._friend_dirty = asyncio.Event()
        self._credential_invalid = self.store.setting("credential_rejected", False)
        self._using_saved_ticket = False
        self._restore_ticket = ""
        self._ticket_verification_started = False
        self.restore_task = None
        self._restore_failure = None
        self._fresh_login = False
        self.control_lock = asyncio.Lock()

    @property
    def ready(self) -> bool:
        return self.ready_event.is_set() and self.rpc is not None and not self.rpc.closed.is_set()

    def status(self) -> dict:
        return {"state": self.state, "ready": self.ready, "account_id": self.owner,
                "battle_tag": self.battle_tag, "last_error": self.last_error,
                "friend_count": len(self.friends), "login_pending": self.attempt is not None,
                "login_expires_at": self.attempt.expires_at if self.attempt else 0,
                "login_request_id": self.attempt.request_id if self.attempt else "",
                "credentials_invalid": self._credential_invalid,
                "experimental": True}

    async def emit(self, kind: str, data: dict) -> None:
        if self.event:
            await self.event(kind, data)

    async def _invalid_credentials(self) -> None:
        if not self._credential_invalid:
            self._credential_invalid = True
            self.store.save_setting("credential_rejected", True)
            await self.emit("credential_invalid", {})

    async def set_state(self, state: str) -> None:
        self.state = state
        await self.emit("state", self.status())

    async def start(self, *, fresh_login: bool = False) -> None:
        async with self.control_lock:
            await self._stop()
            self._fresh_login = fresh_login
            self.runner = asyncio.create_task(self._run(), name="bnet-session")

    async def stop(self) -> None:
        async with self.control_lock:
            await self._stop()

    async def _stop(self) -> None:
        if self.runner and self.runner is not asyncio.current_task():
            self.runner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.runner
        self.runner = None
        await self._cleanup()
        await self.set_state("未连接")

    async def logout(self) -> None:
        async with self.control_lock:
            await self._stop()
            self.store.clear_ticket()
            self.store.save_setting("credential_rejected", False)
            self._credential_invalid = False
            self.owner, self.battle_tag = "", ""
            self.friends.clear()
            await self.set_state("已退出")

    async def _cleanup(self) -> None:
        self.ready_event.clear()
        self.attempt = None
        self._pending_ticket = ""
        self._restore_ticket = ""
        if self.restore_task:
            self.restore_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.restore_task
            self.restore_task = None
        await self._close_rpc()
        for friend in self.friends.values():
            friend["cached"] = True

    async def _close_rpc(self) -> None:
        if self.dispatcher:
            self.dispatcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.dispatcher
            self.dispatcher = None
        if self.rpc:
            await self.rpc.close()
            self.rpc = None

    async def _open_rpc(self) -> None:
        self.rpc = self.rpc_factory()
        await self.rpc.connect()
        self.dispatcher = asyncio.create_task(self._dispatch(), name="bnet-notifications")
        listeners = [(1, AUTH_LISTENER), (2, (-1143335137) & 0xFFFFFFFF),
                     (4, (-193816823) & 0xFFFFFFFF), (5, (-608167287) & 0xFFFFFFFF)]
        binds = b"".join(blob(3, fixed32(1, value) + uint(2, number)) for number, value in listeners)
        await self.rpc.call(None, 1, blob(2, binds) + uint(3, 1))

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
                phase = self.state
                self.last_error = (str(exc) if isinstance(exc, RpcError) else
                    "恢复认证在 30 秒内未完成，已保留凭证并改为官方网页登录" if isinstance(exc, RestoreTimeout)
                    else f"{phase}：{type(exc).__name__}")
                state = "需要重新登录" if self._needs_login else "连接失败，等待重试"
                await self._cleanup()
                if isinstance(exc, RestoreTimeout):
                    self._fresh_login = True
                    await self.set_state("恢复认证超时，正在重新发起网页登录")
                    continue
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
        self._using_saved_ticket = False
        self._restore_ticket = ""
        self._ticket_verification_started = False
        self._restore_failure = None
        self._pending_ticket = ""
        self.presence = Presence()
        self._game_handle = None
        self._auth_error = 0
        self._session_error = 0
        self._friend_dirty.clear()
        await self.set_state("正在连接")
        await self._open_rpc()
        try:
            ticket = "" if self._fresh_login or self._credential_invalid else self.store.ticket()
        except Exception:
            self.last_error = "已保存的凭据无法解密，请重新登录"
            ticket = ""
            await self._invalid_credentials()
        profile = text(1, "App") + text(2, "Mac") + text(3, "zhCN") + text(5, "17986")
        profile += uint(6, 1) + uint(10, 1) + uint(11, 1) + text(14, "Battle.net/2.53.8.17986")
        if ticket:
            self._using_saved_ticket = True
            self._restore_ticket = ticket
        try:
            async with asyncio.timeout(RESTORE_TIMEOUT if ticket else 330):
                await self._authenticate(profile, ticket)
        except asyncio.TimeoutError:
            self._needs_login = not bool(ticket)
            if ticket:
                raise RestoreTimeout from None
            raise
        if self._auth_error:
            self._needs_login = True
            if ticket and self._auth_error != 0xFFFFFFFF:
                await self._invalid_credentials()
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
        with contextlib.suppress(RpcError):
            await self.rpc.call(FRIENDS, 1)
        await self.refresh()
        self.ready_event.set()
        self._credential_invalid = False
        self._fresh_login = False
        self.last_error = ""
        self.store.save_setting("credential_rejected", False)
        self._restore_ticket = ""
        await self.set_state("已连接")

    async def _authenticate(self, profile: bytes, ticket: str) -> None:
        await self.set_state("正在认证")
        try:
            await self.rpc.call(AUTH, 1, profile + (text(12, ticket) if ticket else b""))
        except RpcError:
            if not ticket:
                raise
            # Athena falls back from cached-web-credentials Logon to a normal
            # Logon followed by VerifyWebCredentials (AUTH 7), using the same ST.
            # Failure of the first form does not establish ticket expiry.
            self._ticket_verification_started = True
            if self.restore_task:
                self.restore_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self.restore_task
                self.restore_task = None
            await self._close_rpc()
            self.login_event.clear()
            self._auth_error = 0
            self._restore_failure = None
            await self.set_state("正在使用保存的登录凭证恢复认证")
            await self._open_rpc()
            await self.rpc.call(AUTH, 1, profile)
            await self._verify_saved_ticket()
        await self.login_event.wait()
        if self._restore_failure:
            raise self._restore_failure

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
                await self.emit("diagnostic", {"message": self.last_error})

    async def _notification(self, frame) -> None:
        data = Message(frame.body)
        if data.bytes(2) == b"web_auth_url" and data.string(3):
            if self._restore_ticket:
                if not self._ticket_verification_started:
                    self._ticket_verification_started = True
                    self.restore_task = asyncio.create_task(self._verify_saved_ticket(), name="bnet-restore-ticket")
                return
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
                    self.store.save_setting("credential_rejected", False)
                    self._credential_invalid = False
                    self._pending_ticket = ""
                if not self._auth_error and self._game_handle:
                    self.store.save_setting("account", {"id": self.owner, "battle_tag": self.battle_tag})
            self.login_event.set()
        elif service == SESSION_LISTENER and frame.method == 1:
            self._session_error = data.integer(1)
            self.session_event.set()
        elif service in PRESENCE_LISTENERS and frame.method == 1:
            changed = self.presence.apply(frame.body, 2)
            for peer in changed:
                if peer in self.friends:
                    self.friends[peer].update(self.presence.summary(peer))
            await self.emit("presence", {"friends": [dict(self.friends[peer]) for peer in changed if peer in self.friends]})
        elif service in FRIEND_LISTENERS:
            # Do not await an RPC from a notification callback; enqueue a refresh separately.
            self._friend_dirty.set()

    async def _verify_saved_ticket(self) -> None:
        try:
            await self.set_state("正在使用保存的登录凭证恢复认证")
            await self.rpc.call(AUTH, 7, text(1, self._restore_ticket))
        except RpcError as exc:
            self._auth_error = exc.status
            self.login_event.set()
        except (ConnectionError, asyncio.TimeoutError) as exc:
            self._restore_failure = exc
            self.login_event.set()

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
                    for key in ("status", "game", "games", "game_known", "details", "updated_at", "cached"):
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
            await self.emit("presence", {"friends": [dict(item) for item in self.friends.values()]})

    async def query_presence(self, peer: str) -> dict:
        self.require_friend(peer)
        rpc, owner = self.rpc, self.owner
        result = await rpc.call(PRESENCE, 5, presence_query(peer))
        if self.rpc is not rpc or self.owner != owner:
            raise ConnectionError("查询期间战网会话已改变")
        self.presence.apply(result.body)
        self.friends[peer].update(self.presence.summary(peer))
        await self.emit("presence", {"friends": [dict(self.friends[peer])]})
        return self.friends[peer]

    async def query_friend_friends(self, peer: str) -> dict:
        self.require_friend(peer)
        rpc, owner = self.rpc, self.owner
        found, cursors = {}, set()
        cursor, pages, complete, warning = 0, 0, False, ""

        def unchanged():
            if self.rpc is not rpc or self.owner != owner or not self.ready or peer not in self.friends:
                raise ConnectionError("查询期间战网会话或目标好友已改变，请重新查询")

        try:
            # Bound the whole operation below the Host's 60-second bridge timeout.
            async with asyncio.timeout(20):
                for _ in range(20):
                    unchanged()
                    body = uint(1, int(peer)) + (uint(2, cursor) if cursor else b"")
                    response = await rpc.call(FRIENDS, 7, body, timeout=5)
                    unchanged()
                    items, next_cursor = decode_friend_of_friends(response.body)
                    pages += 1
                    for item in items:
                        if item["id"] != owner:
                            if item["id"] not in found or item["battle_tag"]:
                                found[item["id"]] = item
                    if not next_cursor:
                        complete = True
                        break
                    if next_cursor in cursors:
                        warning = "服务器重复返回分页标记，当前仅显示已取得的部分名单。"
                        break
                    cursors.add(next_cursor)
                    cursor = next_cursor
                else:
                    warning = "已达到 20 页查询上限，当前仅显示已取得的部分名单。"
        except RpcError as exc:
            # A denial on any page must not be presented as an empty/successful list.
            raise ValueError(f"战网服务端拒绝查看该好友的好友列表（错误码 {exc.status}）；可能受对方隐私设置、权限或服务限制。") from None
        except asyncio.TimeoutError:
            unchanged()
            if not pages:
                raise ValueError("查询对方好友列表超时，请稍后重试。") from None
            warning = "查询超时，当前仅显示已取得的部分名单。"
        except ProtocolError:
            raise ValueError("无法解析战网返回的好友列表，可能是协议已变化。") from None
        unchanged()
        items = sorted(found.values(), key=lambda item: (not bool(item["battle_tag"]), item["battle_tag"].casefold(), int(item["id"])))
        return {"friends": items, "complete": complete, "warning": warning, "pages": pages}

    def require_friend(self, peer: str) -> None:
        if not self.ready:
            raise ConnectionError("战网尚未就绪")
        if peer not in self.friends:
            raise ValueError("目标必须是当前账号好友列表中的账号 ID")
