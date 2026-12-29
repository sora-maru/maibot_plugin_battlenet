"""MaiBot 国服战网：好友查询、状态变动通知及登录管理。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
from collections.abc import Mapping

from maibot_sdk import API, Command, Field, HookHandler, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.types import HookMode, ToolParameterInfo
from pydantic import field_validator

HORIZONTAL_SPACE = " \t\u00a0\u3000"
LINE_BREAKS = "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"
SELECTOR_PATTERN = rf"\S[^{LINE_BREAKS}]{{0,119}}?"
COMMAND_BODY_PATTERN = (
    rf"战网(?:[{HORIZONTAL_SPACE}]+(?P<operation>状态|连接|断开|好友|会话|全部命令)"
    rf"|[{HORIZONTAL_SPACE}]+(?P<friends_operation>好友的好友)[{HORIZONTAL_SPACE}]+(?P<friends_selector>{SELECTOR_PATTERN})"
    rf"|[{HORIZONTAL_SPACE}]+(?P<push_operation>推送)[{HORIZONTAL_SPACE}]+(?P<category>游戏|战网|全部)"
    rf"[{HORIZONTAL_SPACE}]+(?P<switch>开启|打开|关闭)[{HORIZONTAL_SPACE}]+(?P<friend_selector>{SELECTOR_PATTERN}))?"
)
COMMAND_PATTERN = rf"^[{HORIZONTAL_SPACE}]*/{COMMAND_BODY_PATTERN}[{HORIZONTAL_SPACE}]*\Z"
BARE_COMMAND_RE = re.compile(rf"^{COMMAND_BODY_PATTERN}\Z")

COMMAND_HELP = """战网全部命令统一支持 /战网 ... 和 @机器人 战网 ... 两种触发方式：
/战网 或 /战网 状态 — 查看连接状态、账号和好友数量
/战网 好友 — 查看带序号的好友、在线及游戏状态
/战网 好友的好友 1 — 查看指定好友的好友列表；1 可换成完整 BattleTag
/战网 全部命令 — 显示本命令列表

以下命令仅限插件配置中的“管理员 QQ”：
/战网 连接 — 使用保存凭证连接，或发起官方登录
/战网 断开 — 断开连接，保留登录凭证
/战网 会话 — 查看当前 MaiBot 会话 ID
/战网 推送 游戏 开启 1 — 开启该好友的游戏上下线通知
/战网 推送 游戏 关闭 1 — 关闭该好友的游戏上下线通知
/战网 推送 战网 开启 1 — 开启该好友的战网上下线通知
/战网 推送 战网 关闭 1 — 关闭该好友的战网上下线通知
/战网 推送 全部 开启 1 — 开启该好友的两类通知
/战网 推送 全部 关闭 1 — 关闭该好友的两类通知

“打开”与“开启”等效；1 可换成好友序号或完整 BattleTag（昵称#编号）。
使用序号前先在当前会话发送“/战网 好友”，序号 30 分钟有效；插件重载后需重新查询。
推送仍需配置对应通知接收白名单和上下线开关，命令与 WebUI 选择同步。
公开命令受查询黑名单限制。登录请求、导入/导出凭证和退出账号请在 WebUI 操作。"""

if __package__:
    from .bnet.backup import export_credentials, import_credentials
    from .bnet.client import BnetClient
    from .bnet.notify import PresenceTracker, targets
    from .bnet.storage import Store
else:
    from bnet.backup import export_credentials, import_credentials
    from bnet.client import BnetClient
    from bnet.notify import PresenceTracker, targets
    from bnet.storage import Store


def _field(obj, key):
    return obj.get(key) if isinstance(obj, Mapping) else getattr(obj, key, None)


def _component_type(component):
    return _field(component, "type") or _field(component, "format_name")


def _component_field(component, key):
    data = _field(component, "data")
    if key == "text" and isinstance(data, str):
        return data
    value = _field(data, key)
    return _field(component, key) if value is None else value


def ui(label: str) -> dict:
    return {"label": label}


class PluginSection(PluginConfigBase):
    __ui_label__ = "插件"
    enabled: bool = Field(default=True, description="插件总开关", json_schema_extra=ui("启用插件"))
    config_version: str = Field(default="1.0.0", description="配置结构版本，请勿修改",
                                json_schema_extra={"label": "配置版本", "hidden": True})


class ConnectionSection(PluginConfigBase):
    __ui_label__ = "战网连接"
    auto_connect: bool = Field(default=False, description="尚无连接记录时启动连接；已有登录会恢复上次连接状态，主动断开后保持断开",
                               json_schema_extra=ui("启动时自动连接"))
    refresh_seconds: int = Field(default=60, ge=30, le=3600, description="后台好友刷新间隔（秒），默认一分钟",
                                 json_schema_extra=ui("好友刷新间隔"))


class AccessSection(PluginConfigBase):
    __ui_label__ = "查询与管理权限"
    admin_ids: list[str] = Field(default_factory=list, description="可连接、断开、管理好友推送和查看会话 ID 的管理员；也接收凭证失效通知。格式 qq:123",
                                json_schema_extra=ui("管理员 QQ"))
    query_blacklist: list[str] = Field(default_factory=list, description="默认所有会话可查询；屏蔽 QQ 用户或群。格式 qq:123、qqgroup:123，支持空格分隔",
                                      json_schema_extra=ui("查询黑名单"))

    @field_validator("admin_ids")
    @classmethod
    def validate_admins(cls, value):
        return targets(value, private_only=True)

    @field_validator("query_blacklist")
    @classmethod
    def validate_blacklist(cls, value):
        return targets(value)


class NotificationSection(PluginConfigBase):
    __ui_label__ = "好友状态通知"
    bnet_targets: list[str] = Field(default_factory=list, description="战网上下线通知接收白名单；qq:123 私聊、qqgroup:123 群聊。还需在战网管理页勾选好友",
                                    json_schema_extra=ui("战网通知接收白名单"))
    game_targets: list[str] = Field(default_factory=list, description="游戏上下线通知接收白名单；qq:123 私聊、qqgroup:123 群聊。还需在战网管理页勾选好友",
                                    json_schema_extra=ui("游戏通知接收白名单"))
    bnet_online: bool = Field(default=True, description="已勾选好友上线战网时通知", json_schema_extra=ui("战网上线通知"))
    bnet_offline: bool = Field(default=True, description="已勾选好友离线战网时通知", json_schema_extra=ui("战网离线通知"))
    game_online: bool = Field(default=True, description="已勾选好友进入游戏时通知", json_schema_extra=ui("游戏上线通知"))
    game_offline: bool = Field(default=True, description="已勾选好友退出游戏时通知", json_schema_extra=ui("游戏离线通知"))
    credential_invalid: bool = Field(default=True, description="保存的凭证被战网拒绝或无法解密时，私聊通知管理员 QQ；网络断线不触发",
                                     json_schema_extra=ui("凭证失效通知管理员"))

    @field_validator("bnet_targets", "game_targets")
    @classmethod
    def validate_targets(cls, value):
        return targets(value)


class Config(PluginConfigBase):
    plugin: PluginSection = Field(default_factory=PluginSection)
    connection: ConnectionSection = Field(default_factory=ConnectionSection)
    access: AccessSection = Field(default_factory=AccessSection)
    notifications: NotificationSection = Field(default_factory=NotificationSection)


class BattleNetPlugin(MaiBotPlugin):
    config_model = Config

    def __init__(self):
        super().__init__()
        self.store: Store | None = None
        self.client: BnetClient | None = None
        self.tracker = PresenceTracker()
        self.event_log: list[dict] = []
        self.notify_queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self.notify_task = None
        self.credential_notified = False
        self.friend_lists: dict[tuple, tuple[str, list[str], float]] = {}

    async def on_load(self):
        self.store = Store(self.ctx.paths.data_dir, os.environ.get("BNET_MASTER_KEY", ""))
        self.client = BnetClient(self.store, event=self._event,
                                 refresh_interval=self.config.connection.refresh_seconds)
        saved = self.store.setting("account", {})
        if (self.store.directory / "credential.bin").exists():
            self.client.owner, self.client.battle_tag = saved.get("id", ""), saved.get("battle_tag", "")
            self.client.friends = {item["id"]: {**item, "cached": True}
                                   for item in self.store.friends(self.client.owner)}
            self.client.state = "已保存登录凭证，尚未连接"
        self.notify_task = asyncio.create_task(self._notification_worker(), name="bnet-status-notifications")
        resume = self.store.setting("resume_connection")
        # Upgrade old installs with saved credentials even if old auto_connect was false.
        # An explicit disconnect is remembered and takes precedence over auto-connect.
        should_resume = resume if resume is not None else (
            self.config.connection.auto_connect or (self.store.directory / "credential.bin").exists())
        if self.config.plugin.enabled and should_resume:
            await self.client.start()

    async def on_unload(self):
        if self.client:
            await self.client.stop()
        if self.notify_task:
            self.notify_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.notify_task
        if self.store:
            self.store.close()

    async def on_config_update(self, scope: str, config_data: dict, version: str):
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

    def require_client(self, *, enabled: bool = True):
        if not self.client:
            raise RuntimeError("插件尚未加载")
        if enabled and not self.config.plugin.enabled:
            raise ValueError("插件已停用")
        return self.client

    def _enqueue(self, item: dict):
        try:
            self.notify_queue.put_nowait(item)
        except asyncio.QueueFull:
            self.ctx.logger.warning("战网状态通知队列已满，本次通知跳过")

    async def _event(self, kind: str, item: dict):
        if kind == "state":
            self.ctx.logger.info("战网连接状态：%s%s", item["state"],
                "；" + item["last_error"] if item.get("last_error") else "")
            self.event_log.append({"time": time.time(), "event": item["state"], "error": item.get("last_error", "")})
            del self.event_log[:-100]
            if item["state"] == "正在连接":
                self.tracker.states.clear()
            if item.get("ready"):
                self.credential_notified = False
                self.store.save_setting("resume_connection", True)
        elif kind == "diagnostic":
            self.ctx.logger.warning("战网诊断：%s", item["message"])
            self.event_log.append({"time": time.time(), "event": item["message"], "error": ""})
            del self.event_log[:-100]
        elif kind == "credential_invalid":
            if not self.credential_notified:
                self.credential_notified = True
                self._enqueue({"kind": kind, "message": "战网插件：登录凭证已失效或无法解密，请到战网管理页重新登录。"})
        elif kind == "presence":
            client = self.require_client(enabled=False)
            selected = set(self.store.notify_friends(client.owner))
            for friend in item["friends"]:
                for event, game in self.tracker.observe(friend, emit=client.ready and self.config.plugin.enabled):
                    if friend["id"] in selected:
                        self._enqueue({"kind": event, "game": game, "friend": dict(friend),
                                       "owner": client.owner, "epoch": client.started})
            current = set(client.friends)
            self.tracker.states = {peer: state for peer, state in self.tracker.states.items() if peer in current}

    async def _send_notification(self, target: str, content: str):
        mode, identifier = target.split(":", 1)
        session = await self.ctx.chat.open_session(platform="qq", chat_type="group" if mode == "qqgroup" else "private",
            **({"group_id": identifier} if mode == "qqgroup" else {"user_id": identifier}))
        if not isinstance(session, Mapping) or session.get("success") is not True:
            raise RuntimeError("无法打开通知接收会话")
        stream = session.get("stream") or session
        stream_id = str(stream.get("stream_id") or stream.get("session_id") or "")
        if not stream_id:
            raise RuntimeError("通知接收会话缺少 ID")
        result = await self.ctx.send.text(content, stream_id, return_details=True)
        if not isinstance(result, Mapping) or result.get("sent") is not True:
            raise RuntimeError("通知未成功发送")

    async def _deliver_notification(self, item: dict):
        if not self.config.plugin.enabled:
            return
        config, kind = self.config.notifications, item["kind"]
        if kind == "credential_invalid":
            if not config.credential_invalid:
                return
            receivers, content = self.config.access.admin_ids, item["message"]
        else:
            client = self.require_client()
            if (not client.ready or (client.owner, client.started) != (item["owner"], item["epoch"])
                    or item["friend"]["id"] not in self.store.notify_friends(client.owner, kind.split("_", 1)[0])
                    or not getattr(config, kind)):
                return
            friend = item["friend"]
            name = friend.get("note") or friend.get("battle_tag") or friend["id"]
            tag = friend.get("battle_tag") or friend["id"]
            label = name if name == tag else f"{name}（{tag}）"
            action = {"bnet_online": "战网上线", "bnet_offline": "战网离线",
                      "game_online": "进入游戏", "game_offline": "退出游戏"}[kind]
            content = f"{label}：{action}" + (f" · {item['game']}" if item.get("game") else "")
            receivers = config.bnet_targets if kind.startswith("bnet_") else config.game_targets
        for target in receivers:
            try:
                await self._send_notification(target, content)
            except Exception:
                self.event_log.append({"time": time.time(), "event": f"通知发送失败：{target}", "error": "请检查 QQ 路由和适配器"})
                del self.event_log[:-100]
                self.ctx.logger.warning("战网通知发送失败，不自动重发：%s", target)

    async def _notification_worker(self):
        while True:
            item = await self.notify_queue.get()
            try:
                await self._deliver_notification(item)
            except Exception:
                self.ctx.logger.warning("战网状态通知处理失败")
            finally:
                self.notify_queue.task_done()

    def _query_access(self, platform: str, user_id: str, group_id: str):
        blacklist = self.config.access.query_blacklist
        if blacklist and not platform:
            raise ValueError("无法识别查询来源，请通过正常聊天会话查询")
        keys = {f"{platform}:{user_id}", f"{platform}group:{group_id}"}
        if keys.intersection(blacklist):
            raise ValueError("当前用户或群在战网查询黑名单中")

    @API("bnet_status", description="战网连接及登录状态")
    async def web_status(self):
        client = self.require_client(enabled=False)
        return {**client.status(), "events": self.event_log[-20:],
                "has_credentials": (self.store.directory / "credential.bin").exists(),
                "refresh_seconds": client.refresh_interval}

    @API("bnet_connect", description="使用已保存凭证连接或发起官方登录")
    async def web_connect(self):
        self.store.save_setting("resume_connection", True)
        await self.require_client().start()
        return {"success": True, "message": "正在连接，请稍后刷新状态；需要网页登录时下载本次登录请求"}

    @API("bnet_relogin", description="跳过保存凭证并重新发起官方网页登录；保留原凭证直到新登录成功")
    async def web_relogin(self):
        client = self.require_client()
        self.store.save_setting("resume_connection", True)
        await client.start(fresh_login=True)
        return {"success": True, "message": "正在重新发起官方网页登录，收到请求后即可生成 JSON；原凭证保留"}

    @API("bnet_disconnect", description="断开连接，保留登录凭证")
    async def web_disconnect(self):
        self.store.save_setting("resume_connection", False)
        await self.require_client(enabled=False).stop()
        return {"success": True}

    @API("bnet_logout", description="退出并删除保存的登录凭证")
    async def web_logout(self):
        self.store.save_setting("resume_connection", False)
        await self.require_client(enabled=False).logout()
        self.tracker.states.clear()
        return {"success": True}

    @API("bnet_login_request", description="生成电脑辅助程序使用的本次登录请求")
    async def web_login_request(self):
        return self.require_client().login_request()

    @API("bnet_login_import", description="校验并提交电脑辅助程序生成的登录结果")
    async def web_login_import(self, payload: str):
        if len(payload.encode()) > 48000:
            raise ValueError("登录结果过长")
        await self.require_client().import_login(payload)
        return {"success": True}

    @API("bnet_credentials_export", description="导出密码加密的可迁移登录凭证 JSON")
    async def web_credentials_export(self, password: str):
        client = self.require_client(enabled=False)
        ticket = self.store.ticket()
        return await asyncio.to_thread(export_credentials, ticket, password, client.owner, client.battle_tag)

    @API("bnet_credentials_import", description="导入加密登录备份，覆盖现有凭证；连接后由战网验证有效性")
    async def web_credentials_import(self, payload: str, password: str):
        value = await asyncio.to_thread(import_credentials, payload, password)
        client = self.require_client()
        await client.stop()
        self.store.save_ticket(value["ticket"])
        self.store.save_setting("credential_rejected", False)
        client._credential_invalid = False
        self.store.save_setting("account", {"id": value.get("account_id", ""), "battle_tag": value.get("battle_tag", "")})
        self.store.save_setting("resume_connection", True)
        client.owner, client.battle_tag = value.get("account_id", ""), value.get("battle_tag", "")
        client.friends.clear()
        self.tracker.states.clear()
        await client.set_state("已导入登录凭证，等待连接")
        return {"success": True, "message": "已导入，请点击连接；导入成功不代表凭证仍然有效"}

    @API("bnet_friends", description="查询当前账号好友和已选择的通知好友")
    async def web_friends(self, query: str = "", status: str = "all"):
        client = self.require_client()
        needle = query.strip().casefold()
        selected = set(self.store.notify_friends(client.owner))
        bnet_selected = set(self.store.notify_friends(client.owner, "bnet"))
        game_selected = set(self.store.notify_friends(client.owner, "game"))
        items = [{**item, "notify": item["id"] in selected, "notify_bnet": item["id"] in bnet_selected,
                  "notify_game": item["id"] in game_selected} for item in client.friends.values()
                 if (not needle or needle in json.dumps(item, ensure_ascii=False).casefold())
                 and (status == "all" or item["status"] == status)]
        items.sort(key=lambda item: (item.get("cached", True), item["status"] in ("离线", "未知"), item["battle_tag"]))
        return {"friends": items, "connected": client.ready}

    @API("bnet_notify_friend", description="为当前账号选择或取消一位好友的战网/游戏推送；默认不勾选")
    async def web_notify_friend(self, peer: str, enabled: bool, category: str = "all"):
        client = self.require_client()
        if not client.owner or peer not in client.friends:
            raise ValueError("请先登录并从当前账号好友列表选择")
        self.store.set_notify_friend(client.owner, peer, enabled, category)
        return {"success": True}

    @API("bnet_refresh", description="重新获取战网好友名单")
    async def web_refresh(self):
        client = self.require_client()
        if not client.ready:
            raise ValueError("连接尚未就绪")
        await client.refresh()
        return {"success": True}

    @API("bnet_presence", description="补查单个好友状态")
    async def web_presence(self, peer: str):
        return await self.require_client().query_presence(peer)

    @API("bnet_friend_friends", description="查询指定好友的好友列表，仅返回战网服务端允许查看的数据")
    async def web_friend_friends(self, peer: str):
        client = self.require_client()
        client.require_friend(peer)
        target = {"id": peer, "battle_tag": client.friends[peer]["battle_tag"]}
        result = await client.query_friend_friends(peer)
        return {**result, "target": target}

    @Tool("battlenet_friends", description="查询我的国服战网好友及在线/游戏状态，默认允许查询，受用户和群黑名单限制",
          parameters=[ToolParameterInfo(name="query", description="昵称、备注、BattleTag 或账号 ID；空为全部",
                                        required=False, default="")])
    async def tool_friends(self, query: str = "", platform: str = "", user_id: str = "", group_id: str = "", **kwargs):
        self._query_access(platform, user_id, group_id)
        return {"content": json.dumps(await self.web_friends(query), ensure_ascii=False)}

    def _resolve_friend(self, selector: str, context: tuple) -> dict:
        client = self.require_client()
        if selector.isdecimal():
            saved = self.friend_lists.get(context)
            if not saved or saved[0] != client.owner or time.monotonic() - saved[2] > 1800:
                raise ValueError("请先在当前会话发送“/战网 好友”，再使用其中的序号（30 分钟有效）。")
            index = int(selector)
            if not 1 <= index <= len(saved[1]):
                raise ValueError("好友序号超出范围，请重新查询“/战网 好友”。")
            peer = saved[1][index - 1]
            if peer not in client.friends:
                raise ValueError("该好友已不在当前名单，请重新查询“/战网 好友”。")
            return client.friends[peer]
        matches = [friend for friend in client.friends.values() if friend.get("battle_tag", "").casefold() == selector.casefold()]
        if len(matches) != 1:
            raise ValueError("未找到唯一好友，请使用完整 BattleTag（昵称#编号），或先查询名单后使用序号。")
        return matches[0]

    @HookHandler("chat.receive.after_process", name="battlenet_at_command_rewrite",
                 description="将明确提及机器人的战网命令重写为斜杠命令", mode=HookMode.BLOCKING)
    async def battlenet_at_command_rewrite(self, message: Mapping | None = None, **kwargs) -> dict:
        unchanged = {"action": "continue"}
        if not self.config.plugin.enabled or not isinstance(message, Mapping):
            return unchanged
        raw_text = message.get("processed_plain_text")
        if not isinstance(raw_text, str) or any(char in raw_text for char in LINE_BREAKS):
            return unchanged
        text = raw_text.strip(HORIZONTAL_SPACE)
        if not text:
            return unchanged

        raw_message = message.get("raw_message")
        components = raw_message if isinstance(raw_message, list) else _field(raw_message, "components")
        if not isinstance(components, (list, tuple)):
            components = ()
        account_id = str(message.get("account_id") or "")
        has_at = False
        for component in components:
            if _component_type(component) == "at":
                if not account_id or str(_component_field(component, "target_user_id") or "") != account_id:
                    return unchanged
                has_at = True
        if has_at:
            stripped_bot_at = False
            for component in components:
                kind = _component_type(component)
                if kind == "text" and not str(_component_field(component, "text") or "").strip(HORIZONTAL_SPACE):
                    continue
                if kind != "at":
                    break
                name = (_component_field(component, "target_user_cardname")
                        or _component_field(component, "target_user_nickname") or account_id)
                prefix = f"@{name}"
                if not text.startswith(prefix):
                    break
                remainder = text[len(prefix):]
                if remainder and remainder[0] not in HORIZONTAL_SPACE:
                    break
                text = remainder.lstrip(HORIZONTAL_SPACE)
                stripped_bot_at = True
            if not stripped_bot_at:
                return unchanged
        elif message.get("is_at") is True or message.get("is_mentioned") is True:
            text = re.sub(rf"^(?:@\S+[{HORIZONTAL_SPACE}]+)+", "", text)
        else:
            return unchanged

        bare_cmd = text[1:].lstrip(HORIZONTAL_SPACE) if text.startswith("/") and not text.startswith("//") else text
        if not BARE_COMMAND_RE.fullmatch(bare_cmd):
            return unchanged
        updated = dict(message)
        updated["processed_plain_text"] = "/" + bare_cmd
        return {"action": "continue", "modified_kwargs": {"message": updated}}

    @Command("battlenet_control", pattern=COMMAND_PATTERN, aliases=[])
    async def command_control(self, operation: str = "状态", stream_id: str = "", user_id: str = "",
                              platform: str = "", group_id: str = "", matched_groups: dict | None = None,
                              category: str = "", switch: str = "", friend_selector: str = "", friends_selector: str = "", **kwargs):
        groups = matched_groups or {}
        operation = groups.get("friends_operation") or groups.get("push_operation") or groups.get("operation") or operation or "状态"
        context = (platform, stream_id, user_id, group_id)
        try:
            if operation in ("状态", "好友", "全部命令", "好友的好友"):
                self._query_access(platform, user_id, group_id)
            elif f"{platform}:{user_id}" not in self.config.access.admin_ids:
                raise ValueError("当前账号未配置为战网插件管理员。")
            if operation == "全部命令":
                reply = COMMAND_HELP
            elif operation == "好友的好友":
                selector = (groups.get("friends_selector") or friends_selector).strip()
                friend = self._resolve_friend(selector, context)
                result = await self.web_friend_friends(friend["id"])
                rows = [f"{number}. {item['battle_tag'] or '未公开 BattleTag'}（账号 ID：{item['id']}）"
                        for number, item in enumerate(result["friends"], 1)]
                reply = f"{result['target']['battle_tag']} 的好友（已取得 {len(rows)} 位{'，部分名单' if not result['complete'] else ''}）：\n"
                reply += "\n".join(rows) or "服务端未返回可显示的好友。"
                if len(reply) > 5600:
                    reply = reply[:5600] + "\n名单过长，完整查询结果请到战网管理页查看。"
                reply += "\n" + (result["warning"] or "仅显示服务端允许查看的名单，不包含当前登录账号；未返回实时状态。")
            elif operation == "推送":
                category = groups.get("category") or category
                switch = groups.get("switch") or switch
                selector = (groups.get("friend_selector") or friend_selector).strip()
                if category not in ("游戏", "战网", "全部") or switch not in ("开启", "打开", "关闭") or not selector:
                    raise ValueError("用法：战网 推送 游戏/战网/全部 开启/关闭 好友序号或完整BattleTag")
                friend = self._resolve_friend(selector, context)
                enabled = switch != "关闭"
                await self.web_notify_friend(friend["id"], enabled, {"游戏": "game", "战网": "bnet", "全部": "all"}[category])
                reply = f"已{'开启' if enabled else '关闭'} {friend['battle_tag']} 的{category}状态推送。"
                if enabled:
                    reply += "接收目标和上下线类型仍按插件通知配置生效。"
            elif operation == "连接":
                reply = (await self.web_connect())["message"]
            elif operation == "断开":
                await self.web_disconnect()
                reply = "战网已断开。"
            elif operation == "会话":
                reply = "当前会话 ID：" + stream_id
            elif operation == "好友":
                items = (await self.web_friends())["friends"]
                rows = [f"{number}. {f['battle_tag']} · {f['status']}" + (f" · {f['game']}" if f.get("game") else "")
                        + ("（缓存）" if f.get("cached", True) else "") for number, f in enumerate(items, 1)]
                reply = f"战网好友（{len(items)} 位）：\n" + ("\n".join(rows) or "暂无好友")
                if len(reply) > 5800:
                    reply = reply[:5800] + "\n名单过长，完整内容请到战网管理页查看。"
                self.friend_lists = {key: value for key, value in self.friend_lists.items()
                                     if time.monotonic() - value[2] <= 1800}
                self.friend_lists.pop(context, None)
                if len(self.friend_lists) >= 200:
                    self.friend_lists.pop(next(iter(self.friend_lists)))
                self.friend_lists[context] = (self.client.owner, [friend["id"] for friend in items], time.monotonic())
            else:
                state = self.require_client(enabled=False).status()
                reply = f"战网：{state['state']}；账号：{state['battle_tag'] or '未登录'}；好友：{state['friend_count']}"
        except (ValueError, ConnectionError) as exc:
            reply = str(exc)
        await self.ctx.send.text(reply, stream_id)
        return True, reply, 2


def create_plugin():
    return BattleNetPlugin()
