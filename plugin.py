"""MaiBot 国服战网：实验性协议插件，自动回复默认关闭。"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Mapping

from maibot_sdk import API, Command, Field, MaiBotPlugin, MessageGateway, PluginConfigBase, Tool
from maibot_sdk.types import ToolParameterInfo, ToolParamType

if __package__:
    # MaiBot Runner loads plugin.py as a synthetic package so sibling modules
    # must be imported relatively. The fallback keeps direct local test runs
    # and older standalone launchers working.
    from .bnet.client import BnetClient
    from .bnet.storage import Store
else:
    from bnet.client import BnetClient
    from bnet.storage import Store

GATEWAY = "battlenet.gateway"


def ui(label: str) -> dict:
    return {"label": label}


class PluginSection(PluginConfigBase):
    __ui_label__ = "插件"
    enabled: bool = Field(default=True, description="插件总开关", json_schema_extra=ui("启用插件"))
    config_version: str = Field(default="1.0.0", description="配置结构版本，请勿修改",
                                json_schema_extra={"label": "配置版本", "hidden": True})


class ConnectionSection(PluginConfigBase):
    __ui_label__ = "战网连接"
    auto_connect: bool = Field(default=False, description="启动后自动连接；首次请在管理页面发起登录",
                               json_schema_extra=ui("启动时自动连接"))
    refresh_seconds: int = Field(default=120, ge=30, le=3600, description="好友名单刷新间隔（秒）",
                                  json_schema_extra=ui("好友刷新间隔"))


class AccessSection(PluginConfigBase):
    __ui_label__ = "聊天访问权限"
    admin_ids: list[str] = Field(default_factory=list, description="可使用 /战网 管理命令的用户，格式 qq:用户ID",
                                  json_schema_extra=ui("管理员账号"))
    control_stream_ids: list[str] = Field(default_factory=list, description="允许模型查询战网信息的 MaiBot 会话 ID",
                                          json_schema_extra=ui("查询会话白名单"))
    send_peer_ids: list[str] = Field(default_factory=list, description="允许通过管理页或工具主动发消息的战网好友账号 ID",
                                      json_schema_extra=ui("主动发送好友白名单"))
    tool_send_enabled: bool = Field(default=False, description="允许模型调用战网发消息工具，仍受双重白名单限制",
                                     json_schema_extra=ui("允许模型主动发送"))


class GatewaySection(PluginConfigBase):
    __ui_label__ = "战网自动回复"
    enabled: bool = Field(default=False, description="将新的战网私聊交给麦麦并允许回复；历史记录不会触发回复",
                          json_schema_extra=ui("启用战网聊天"))
    peer_ids: list[str] = Field(default_factory=list, description="仅接入这些战网好友账号 ID，空列表不接入任何人",
                                json_schema_extra=ui("自动回复好友白名单"))
    minimum_interval: int = Field(default=5, ge=2, le=300, description="同一好友自动回复的最短间隔（秒）",
                                  json_schema_extra=ui("自动回复最短间隔"))


class Config(PluginConfigBase):
    plugin: PluginSection = Field(default_factory=PluginSection)
    connection: ConnectionSection = Field(default_factory=ConnectionSection)
    access: AccessSection = Field(default_factory=AccessSection)
    gateway: GatewaySection = Field(default_factory=GatewaySection)


class BattleNetPlugin(MaiBotPlugin):
    config_model = Config

    def __init__(self):
        super().__init__()
        self.store: Store | None = None
        self.client: BnetClient | None = None
        self.last_replies: dict[str, float] = {}
        self.inbound_queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self.inbound_task = None
        self.event_log: list[dict] = []

    async def on_load(self) -> None:
        self.store = Store(self.ctx.paths.data_dir, os.environ.get("BNET_MASTER_KEY", ""))
        self.client = BnetClient(self.store, event=self._event,
                                 refresh_interval=self.config.connection.refresh_seconds)
        self.inbound_task = asyncio.create_task(self._inbound_worker(), name="bnet-maibot-inbound")
        if self.config.plugin.enabled and self.config.connection.auto_connect:
            await self.client.start()

    async def on_unload(self) -> None:
        if self.client:
            await self.client.stop()
        if self.inbound_task:
            import contextlib
            self.inbound_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.inbound_task
        if self.store:
            self.store.close()

    async def on_config_update(self, scope: str, config_data: dict, version: str) -> None:
        if scope != "self":
            return
        was_auto = self.config.plugin.enabled and self.config.connection.auto_connect
        self.set_plugin_config(config_data)
        if self.client:
            self.client.refresh_interval = self.config.connection.refresh_seconds
            if not self.config.plugin.enabled:
                await self.client.stop()
            elif self.config.connection.auto_connect and not was_auto:
                await self.client.start()
            await self._gateway_state()

    def require_client(self, *, enabled: bool = True) -> BnetClient:
        if not self.client:
            raise RuntimeError("插件尚未加载")
        if enabled and not self.config.plugin.enabled:
            raise ValueError("插件已停用")
        return self.client

    async def _gateway_state(self) -> None:
        client = self.require_client(enabled=False)
        await self.ctx.gateway.update_state(GATEWAY,
            ready=client.ready and self.config.plugin.enabled and self.config.gateway.enabled,
            platform="battlenet", account_id=client.owner,
            metadata={"text_only": True, "experimental": True})

    async def _event(self, kind: str, item: dict) -> None:
        if kind == "state":
            self.event_log.append({"time": time.time(), "event": item["state"], "error": item.get("last_error", "")})
            del self.event_log[:-100]
            try:
                await self._gateway_state()
            except Exception:
                self.ctx.logger.warning("战网网关状态上报失败，连接状态仍可在管理页查看")
        elif kind == "message":
            if self.config.gateway.enabled and item["peer"] in self.config.gateway.peer_ids:
                try:
                    self.inbound_queue.put_nowait((self.client.owner, self.client.started, item))
                except asyncio.QueueFull:
                    self.ctx.logger.warning("战网消息接入队列已满，消息保留在本地，不触发自动回复")

    async def _inbound_worker(self) -> None:
        while True:
            owner, epoch, item = await self.inbound_queue.get()
            try:
                client = self.require_client()
                if (not client.ready or client.owner != owner or client.started != epoch
                        or not self.config.gateway.enabled or item["peer"] not in self.config.gateway.peer_ids):
                    continue
                friend = client.friends.get(item["peer"], {})
                nickname = friend.get("battle_tag") or item.get("nickname") or item["peer"]
                message = {"message_id": item["id"], "timestamp": str(item["time"]),
                    "platform": "battlenet", "account_id": owner, "scope": None,
                    "message_info": {"user_info": {"user_id": item["peer"], "user_nickname": nickname,
                        "user_cardname": friend.get("note", "")},
                        "additional_config": {"platform_io_target_user_id": item["peer"]}},
                    "raw_message": [{"type": "text", "data": item["text"]}],
                    "processed_plain_text": item["text"], "display_message": item["text"],
                    "is_mentioned": False, "is_at": False, "is_emoji": False, "is_picture": False,
                    "is_command": False, "is_notify": False, "session_id": ""}
                accepted = await self.ctx.gateway.route_message(GATEWAY, message,
                    external_message_id=item["id"], dedupe_key=f"{owner}:{item['id']}")
                if not accepted:
                    self.ctx.logger.warning("MaiBot 未接受战网新消息，消息保留在本地")
            except asyncio.CancelledError:
                raise
            except Exception:
                self.ctx.logger.warning("战网新消息接入失败，消息保留在本地")
            finally:
                self.inbound_queue.task_done()

    def _control(self, stream_id: str) -> None:
        if not stream_id or stream_id not in self.config.access.control_stream_ids:
            raise ValueError("当前会话不在战网查询白名单")

    @API("bnet_status", description="战网连接状态（管理页专用）")
    async def web_status(self) -> dict:
        return {**self.require_client(enabled=False).status(), "gateway_enabled": self.config.gateway.enabled,
                "events": self.event_log[-20:]}

    @API("bnet_connect", description="连接或重新发起登录")
    async def web_connect(self) -> dict:
        await self.require_client().start()
        return {"success": True, "message": "正在连接，请稍后刷新状态并导出登录请求"}

    @API("bnet_disconnect", description="断开连接但保留登录")
    async def web_disconnect(self) -> dict:
        await self.require_client(enabled=False).stop()
        return {"success": True}

    @API("bnet_logout", description="退出并删除保存的登录凭据")
    async def web_logout(self) -> dict:
        await self.require_client(enabled=False).logout()
        return {"success": True}

    @API("bnet_login_request", description="导出当前官方登录请求")
    async def web_login_request(self) -> dict:
        return self.require_client().login_request()

    @API("bnet_login_import", description="校验并导入辅助程序的登录结果")
    async def web_login_import(self, payload: str) -> dict:
        if len(payload.encode()) > 48000:
            raise ValueError("登录结果过长")
        await self.require_client().import_login(payload)
        return {"success": True}

    @API("bnet_friends", description="查询当前账号好友缓存")
    async def web_friends(self, query: str = "", status: str = "all") -> dict:
        client = self.require_client()
        needle = query.strip().casefold()
        items = [dict(item) for item in client.friends.values()
                 if (not needle or needle in json.dumps(item, ensure_ascii=False).casefold())
                 and (status == "all" or item["status"] == status)]
        items.sort(key=lambda item: (item.get("cached", True), item["status"] in ("离线", "未知"), item["battle_tag"]))
        return {"friends": items, "connected": client.ready}

    @API("bnet_refresh", description="重新获取好友名单")
    async def web_refresh(self) -> dict:
        client = self.require_client()
        if not client.ready:
            raise ValueError("连接尚未就绪")
        await client.refresh()
        return {"success": True}

    @API("bnet_presence", description="补查单个好友状态")
    async def web_presence(self, peer: str) -> dict:
        return await self.require_client().query_presence(peer)

    @API("bnet_messages", description="查看本地消息记录")
    async def web_messages(self, peer: str = "") -> dict:
        client = self.require_client()
        return {"messages": self.store.messages(client.owner, peer)}

    @API("bnet_history", description="从战网补拉一页历史，不触发自动回复")
    async def web_history(self, peer: str, cursor: str = "") -> dict:
        return await self.require_client().history(peer, cursor)

    @API("bnet_send", description="手动发送战网文本")
    async def web_send(self, peer: str, content: str) -> dict:
        if peer not in self.config.access.send_peer_ids:
            raise ValueError("请先在配置的主动发送好友白名单中添加该账号 ID")
        return await self.require_client().send_text(peer, content)

    @API("bnet_clear_history", description="清空当前账号本地消息，不删除战网服务端记录")
    async def web_clear_history(self) -> dict:
        self.store.clear_history(self.require_client().owner)
        return {"success": True}

    @Tool("battlenet_friends", description="查询战网好友及在线状态，仅允许配置白名单内会话",
          parameters=[ToolParameterInfo(name="query", description="好友昵称、BattleTag 或账号 ID；空为全部",
                                        required=False, default="")])
    async def tool_friends(self, query: str = "", stream_id: str = "", **kwargs) -> dict:
        self._control(stream_id)
        result = await self.web_friends(query)
        return {"content": json.dumps(result, ensure_ascii=False)}

    @Tool("battlenet_send_text", description="向明确指定的战网好友发送文本；需要发送开关及白名单，不能猜测收件人",
          parameters=[ToolParameterInfo(name="peer", description="查询好友得到的战网账号 ID"),
                      ToolParameterInfo(name="content", param_type=ToolParamType.STRING, description="明确要发送的文本")])
    async def tool_send(self, peer: str, content: str, stream_id: str = "", **kwargs) -> dict:
        self._control(stream_id)
        if not self.config.access.tool_send_enabled:
            raise ValueError("未允许模型主动发送战网消息")
        return await self.web_send(peer, content)

    @Command("battlenet_control", pattern=r"^/战网(?:\s+(?P<operation>状态|连接|断开|好友|会话))?\s*$")
    async def command_control(self, operation: str = "状态", stream_id: str = "", user_id: str = "",
                              platform: str = "", matched_groups: dict | None = None, **kwargs):
        # Host sends named regex captures inside matched_groups, not as keyword arguments.
        operation = (matched_groups or {}).get("operation") or operation or "状态"
        if f"{platform}:{user_id}" not in self.config.access.admin_ids:
            reply = "当前账号未配置为战网插件管理员。"
        elif operation == "连接":
            reply = (await self.web_connect())["message"]
        elif operation == "断开":
            await self.web_disconnect()
            reply = "战网已断开。"
        elif operation == "会话":
            reply = "当前会话 ID：" + stream_id
        elif operation == "好友":
            reply = json.dumps(await self.web_friends(), ensure_ascii=False)[:6000]
        else:
            state = self.require_client(enabled=False).status()
            reply = f"战网：{state['state']}；账号：{state['battle_tag'] or '未登录'}；好友：{state['friend_count']}"
        await self.ctx.send.text(reply, stream_id)
        return True, reply, 2

    @MessageGateway("duplex", name=GATEWAY, platform="battlenet", protocol="bnet-rpc",
                    description="国服战网文本私聊网关（实验性）")
    async def gateway_send(self, message: dict, route: dict | None = None, **kwargs) -> dict:
        try:
            client = self.require_client()
            if not self.config.gateway.enabled or not client.ready:
                raise ValueError("战网自动回复未开启或连接未就绪")
            if message.get("platform") != "battlenet" or str(message.get("account_id", "")) != client.owner:
                raise ValueError("拒绝不属于当前战网账号的路由")
            route = route or {}
            info = message.get("message_info") or {}
            extra = info.get("additional_config") or {}
            if info.get("group_info") or route.get("group_id"):
                raise ValueError("首版仅支持战网私聊")
            peer = str(extra.get("platform_io_target_user_id") or extra.get("target_user_id")
                       or route.get("user_id") or route.get("target_user_id") or "")
            if peer not in self.config.gateway.peer_ids:
                raise ValueError("收件人不在战网自动回复白名单")
            segments = message.get("raw_message", [])
            if not isinstance(segments, list) or not segments:
                raise ValueError("没有可发送的文本")
            parts = []
            for segment in segments:
                if not isinstance(segment, Mapping) or segment.get("type") != "text":
                    raise ValueError("首版只支持文本，拒绝静默丢弃非文本消息段")
                data = segment.get("data", {})
                parts.append(data.get("text", "") if isinstance(data, Mapping) else str(data))
            internal_id = str(message.get("message_id", ""))
            if not internal_id:
                raise ValueError("出站消息缺少唯一 ID")
            prior = self.store.db.execute("SELECT payload FROM outgoing WHERE owner=? AND request_id=?",
                                          (client.owner, internal_id)).fetchone()
            if prior:
                return json.loads(prior[0])
            if time.monotonic() - self.last_replies.get(peer, -1e9) < self.config.gateway.minimum_interval:
                raise ValueError("战网自动回复发送过于频繁")
            self.last_replies[peer] = time.monotonic()
            # Cache uncertain outcomes too. A Host retry must not duplicate delivery.
            reserved, previous = self.store.reserve_send(client.owner, internal_id)
            if not reserved:
                return previous
            owner = client.owner
            result = await client.send_text(peer, "".join(parts))
            external_id = result.get("message_id", "")
            callbacks = []
            if external_id:
                callbacks.append({"name": "message_id_echo", "payload": {"content": {
                    "type": "echo", "echo": internal_id, "actual_id": external_id}}})
            response = {"success": True, "message_id": external_id, "adapter_callbacks": callbacks}
            self.store.finish_send(owner, internal_id, response)
            return response
        except Exception as exc:
            safe = str(exc) if isinstance(exc, (ValueError, ConnectionError)) else type(exc).__name__
            return {"success": False, "error": safe}


def create_plugin():
    return BattleNetPlugin()
