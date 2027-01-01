"""Check unchanged tagged Host models and Runner conversion with the real SDK."""
from __future__ import annotations

import argparse
import ast
import asyncio
import inspect
import json
import logging
import re
import tempfile
import sys
import tomllib
import types
import unittest
import importlib.util
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, Mock, call
from urllib.parse import urlsplit

from packaging.version import Version
from pydantic import HttpUrl

ROOT = Path(__file__).resolve().parents[1]


def load_as_host_plugin():
    """Load plugin.py exactly like the tagged Runner's synthetic package."""
    name = "_maibot_plugin_local_battlenet"
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "plugin.py", submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def extracted(path, name, *, keep=None, namespace=None):
    tree = ast.parse(path.read_text("utf-8"))
    if keep:
        tree.body = [node for node in tree.body if keep(node)]
    module = types.ModuleType(name)
    sys.modules[name] = module
    module.__dict__.update(namespace or {})
    exec(compile(tree, str(path), "exec"), module.__dict__)
    return module


def extracted_method(path, class_name, method_name, namespace):
    tree = ast.parse(path.read_text("utf-8"))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name)
    method = next(node for node in cls.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and node.name == method_name)
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
                             method], type_ignores=[])
    ns = dict(namespace)
    exec(compile(ast.fix_missing_locations(module), str(path), "exec"), ns)
    return ns[method_name]


async def check_command_dispatch(host, host_version, plugin, command, hook, entries, timeout):
    """Execute the tagged Host matcher, RPC argument builder and Runner call unchanged."""
    matcher = extracted_method(host / "src/plugin_runtime/host/component_registry.py",
        "ComponentRegistry", "find_command_by_text",
        {"ComponentTypes": entries.ComponentTypes, "CommandEntry": entries.CommandEntry})
    invoke = extracted_method(host / "src/plugin_runtime/runner/runner_main.py",
        "PluginRunner", "_invoke_plugin_callable", {"inspect": inspect})
    # Host permission lookup, message serialization and the RPC transport are
    # simulated. Matching, nested argument construction and callable dispatch are real.
    builder = extracted_method(host / "src/plugin_runtime/component_query.py",
        "ComponentQueryService", "_build_command_executor",
        {"resolve_component_rpc_timeout_ms": timeout.resolve_component_rpc_timeout_ms,
         "can_use_plugin": lambda *a, **kw: True, "is_local_operator": lambda *a: False,
         "PluginMessageUtils": types.SimpleNamespace(_session_message_to_dict=lambda *a, **kw: {}),
         "logger": logging.getLogger("command-contract")})
    registry = types.SimpleNamespace(_by_type={entries.ComponentTypes.COMMAND: {command.name: command}},
        check_component_enabled=lambda *a: True)
    instance = plugin.create_plugin()
    config = instance.get_default_config()
    config["access"]["admin_ids"] = ["qq:123"]
    instance.set_plugin_config(config)
    friend = {"id": "9", "battle_tag": "Friend#9", "status": "在线", "cached": False}
    folder = tempfile.TemporaryDirectory()
    instance.store = plugin.Store(Path(folder.name))
    instance.client = types.SimpleNamespace(ready=True, owner="2", friends={"9": friend},
        require_friend=lambda peer: None,
        query_friend_friends=AsyncMock(return_value={"friends": [{"id": "11", "battle_tag": "Other#11"}],
            "complete": True, "warning": "", "pages": 1}),
        start=AsyncMock(), stop=AsyncMock(), status=Mock(return_value={
            "state": "已连接", "battle_tag": "玩家#1234", "friend_count": 1}))
    instance._ctx = types.SimpleNamespace(send=types.SimpleNamespace(text=AsyncMock()))

    async def rpc(**kwargs):
        assert kwargs["method"] == "plugin.invoke_command"
        assert kwargs["plugin_id"] == "local.battlenet" and kwargs["component_name"] == command.name
        assert "operation" not in kwargs["args"] and "matched_groups" in kwargs["args"]
        result = await invoke(types.SimpleNamespace(), instance.command_control, **kwargs["args"])
        return types.SimpleNamespace(payload={"success": result[0], "result": result})

    executor = builder(types.SimpleNamespace(invoke_plugin=rpc), "local.battlenet", command.name, command.metadata)

    async def dispatch(text, user_id, expected):
        entry, groups = matcher(registry, text)
        assert entry is command
        message = types.SimpleNamespace(platform="qq", session_id="session-test", processed_plain_text=text,
            message_info=types.SimpleNamespace(group_info=None, additional_config={},
                user_info=types.SimpleNamespace(user_id=user_id)))
        result = await executor(message=message, matched_groups=groups)
        assert result == (True, expected, True), (text, user_id, result)
        instance.ctx.send.text.assert_awaited_with(expected, "session-test")

    cases = [("/战网", "战网：已连接；账号：玩家#1234；好友：1"),
             ("/战网 状态", "战网：已连接；账号：玩家#1234；好友：1"),
             ("/战网 连接", "正在连接，请稍后刷新状态；需要网页登录时下载本次登录请求"),
             ("/战网 断开", "战网已断开。"),
             ("/战网 好友", "战网好友（1 位）：\n1. Friend#9 · 在线"),
             ("/战网 会话", "当前会话 ID：session-test"),
             ("/战网 全部命令", plugin.COMMAND_HELP),
             ("/战网 好友的好友 1", "Friend#9 的好友（已取得 1 位）：\n1. Other#11（账号 ID：11）\n仅显示服务端允许查看的名单，不包含当前登录账号；未返回实时状态。"),
             ("/战网 好友的好友 Friend#9", "Friend#9 的好友（已取得 1 位）：\n1. Other#11（账号 ID：11）\n仅显示服务端允许查看的名单，不包含当前登录账号；未返回实时状态。"),
             ("/战网 推送 游戏 开启 1", "已开启 Friend#9 的游戏状态推送。接收目标和上下线类型仍按插件通知配置生效。"),
             ("/战网 推送 游戏 关闭 Friend#9", "已关闭 Friend#9 的游戏状态推送。"),
             ("/战网 推送 战网 打开 Friend#9", "已开启 Friend#9 的战网状态推送。接收目标和上下线类型仍按插件通知配置生效。"),
             ("/战网 推送 全部 关闭 1", "已关闭 Friend#9 的全部状态推送。")]
    for user_id in ("123", "unauthorized"):
        for text, expected in cases:
            if user_id != "123" and (text in ("/战网 连接", "/战网 断开", "/战网 会话")
                                     or text.startswith("/战网 推送 ")):
                expected = "当前账号未配置为战网插件管理员。"
            await dispatch(text, user_id, expected)
    assert instance.client.start.await_count == instance.client.stop.await_count == 1
    assert instance.client.status.call_count == 4
    for text in ("战网", "战网 状态", "战网 好友", "战网 今天维护吗", "战网 怎么登", "//战网 状态"):
        assert matcher(registry, text) is None, text
    for text in ("/战网\n断开", "/战网 推送 游戏 开启\r\n1", "/战网 好友的好友\r1", "\n/战网 状态", "/战网 状态\n"):
        assert matcher(registry, text) is None, repr(text)
    assert matcher(registry, "/战网 不存在") is None
    assert matcher(registry, "/战网 好友 多余参数") is None
    assert matcher(registry, "帮我看看战网 好友") is None
    assert matcher(registry, "/战网 推送 游戏 开启") is None
    assert matcher(registry, "/战网 推送 未知 开启 1") is None
    assert matcher(registry, "/战网 推送 游戏 开启 1\n战网 推送 全部 关闭 1") is None
    assert matcher(registry, "/战网 全部命令 多余参数") is None
    assert matcher(registry, "/战网 好友的好友") is None
    assert matcher(registry, "/战网 好友的好友 1\n战网 状态") is None

    rewrite = getattr(instance, hook.metadata["handler_name"])

    async def invoke_hook(message):
        return await invoke(types.SimpleNamespace(), rewrite, hook_name=hook.hook, message=message)

    bot_at = {"type": "at", "data": {"target_user_id": "42", "target_user_nickname": "bot"}}
    other_at = {"type": "at", "data": {"target_user_id": "43", "target_user_nickname": "其他群友"}}
    expected_replies = dict(cases)
    for text, normalized in (("@bot 战网 状态", "/战网 状态"), ("@bot /战网 状态", "/战网 状态"),
                             ("@bot @bot 战网 好友", "/战网 好友")):
        assert matcher(registry, text) is None
        for fields in ({"raw_message": [bot_at] * text.count("@bot")}, {"is_mentioned": True}):
            message = {"account_id": "42", "processed_plain_text": text, **fields}
            result = await invoke_hook(message)
            assert result["action"] == "continue"
            rewritten = result["modified_kwargs"]["message"]["processed_plain_text"]
            assert rewritten == normalized
            await dispatch(rewritten, "123", expected_replies[normalized])

    async def assert_ignored(text, **fields):
        message = {"account_id": "42", "processed_plain_text": text, **fields}
        assert await invoke_hook(message) == {"action": "continue"}, repr(text)
        assert matcher(registry, text) is None, text

    await assert_ignored("@其他群友 战网 状态", raw_message=[other_at], is_at=True)
    await assert_ignored("@其他群友 战网 状态", is_at=False, is_mentioned=False)
    await assert_ignored("@其他群友 @bot 战网 状态", raw_message=[other_at, bot_at], is_mentioned=True)
    mixed = [bot_at, other_at, {"type": "text", "data": " 战网 状态"}]
    await assert_ignored("@bot @其他群友 战网 状态", raw_message=mixed, is_at=True)
    await assert_ignored("@bot 战网 状态", raw_message=mixed, is_at=True)
    selector = {"type": "text", "data": " 战网 好友的好友 "}
    for target in (other_at, {"type": "at"}):
        await assert_ignored("@bot 战网 好友的好友 @其他群友", raw_message=[bot_at, selector, target], is_at=True)
    for text in ("@bot\n战网 状态", "@bot \n战网 状态", "@bot 战网\n断开", "@bot /\r\n战网 状态", "@bot 战网 状态\n"):
        await assert_ignored(text, raw_message=[bot_at])
        await assert_ignored(text, is_mentioned=True)
    for separator in "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029":
        for body in (f"战网{separator}断开", f"战网 好友的好友 名{separator}字#1",
                     f"战网 推送 游戏 开启 名{separator}字#1", f"战网 状态{separator}"):
            await assert_ignored("/" + body)
            await assert_ignored("@bot " + body, raw_message=[bot_at])
            await assert_ignored("@bot " + body, is_mentioned=True)
        await assert_ignored(f"@bot{separator}战网 状态", raw_message=[bot_at])
        await assert_ignored(f"@bot{separator}战网 状态", is_mentioned=True)
    instance.set_plugin_config({**config, "access": {**config["access"], "query_blacklist": ["qq:999"]}})
    blocked_help = await instance.command_control(platform="qq", user_id="999", operation="全部命令", stream_id="session-test")
    assert "黑名单" in blocked_help[1]
    instance.store.close()
    folder.cleanup()
    print(f"PASS Host {host_version} HookHandler → command matcher → Runner: 13 slash commands, "
          "6 structured/plain mention cases with hook_name, 10 line separators and mixed mentions rejected, "
          "no ordinary-chat interception, query blacklist and admin checks")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-root", type=Path, required=True)
    parser.add_argument("--sdk-root", type=Path, required=True)
    parser.add_argument("--run-tests", action="store_true")
    args = parser.parse_args()
    host, sdk = args.host_root.resolve(), args.sdk_root.resolve()
    host_version = tomllib.loads((host / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    sdk_version = tomllib.loads((sdk / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    sys.path[:0] = [str(ROOT), str(sdk)]
    plugin = load_as_host_plugin()

    manifest_path = host / "src/plugin_runtime/runner/manifest_validator.py"
    manifest_models = extracted(manifest_path, "bnet_host_manifest", keep=lambda node: not (
        isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").startswith("src."))
        or isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "logger" for t in node.targets)
        or isinstance(node, ast.ClassDef) and node.name == "ManifestValidator"))
    raw_manifest = json.loads((ROOT / "_manifest.json").read_text("utf-8"))
    manifest = manifest_models.PluginManifest.model_validate(raw_manifest)
    assert manifest.id == "local.battlenet" and manifest.version == "0.2.9"
    assert sys.modules["_maibot_plugin_local_battlenet.bnet"].__version__ == manifest.version
    assert manifest.plugin_type == "game"
    assert manifest.display.icon.type == "local"
    icon = (ROOT / manifest.display.icon.value).resolve()
    assert icon.is_relative_to(ROOT) and icon.suffix == ".svg" and icon.is_file()
    for url in (raw_manifest["urls"]["repository"], raw_manifest["author"]["url"]):
        parsed = urlsplit(url)
        assert parsed.hostname and parsed.username is None and not re.search(r"[\s\\]", url)
        hostname = HttpUrl(url).host
        assert hostname and (hostname.startswith("[") or all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in hostname.removesuffix(".").split(".")))
    assert manifest.host_application.min_version == "1.4.8"
    assert manifest.host_application.max_version == "1.5.99"
    assert manifest.sdk.min_version == "2.23.0"
    assert manifest.sdk.max_version == "2.99.99"
    host_ok, host_msg = manifest_models.VersionComparator.is_in_range(
        host_version, manifest.host_application.min_version, manifest.host_application.max_version)
    assert host_ok, f"Host {host_version} out of range: {host_msg}"
    sdk_ok, sdk_msg = manifest_models.VersionComparator.is_in_range(
        sdk_version, manifest.sdk.min_version, manifest.sdk.max_version)
    assert sdk_ok, f"SDK {sdk_version} out of range: {sdk_msg}"
    assert raw_manifest["dependencies"] == [{"type": "python_package", "name": "cryptography",
                                            "version_spec": ">=50.0.0,<51"}]
    schema = extracted(host / "src/plugin_runtime/webui_schema.py", "bnet_host_webui")
    page = schema.load_webui_extension(str(ROOT)).pages[0]
    instance = plugin.create_plugin()
    assert type(instance).__module__ == "_maibot_plugin_local_battlenet"
    instance.set_plugin_config({})
    assert instance.config.access.query_blacklist == []
    assert instance.config.notifications.bnet_targets == instance.config.notifications.game_targets == []
    components = {item["name"]: item for item in instance.get_components()}
    assert len(components) == 17
    assert all(item["type"] != "MESSAGE_GATEWAY" for item in components.values())
    assert "battlenet_send_text" not in components and "bnet_send" not in components
    examples = {"friends": {"query": "", "status": "all"}, "login_import": {"payload": "{}"},
                "presence": {"peer": "2"}, "friend_friends": {"peer": "2"}, "notify_friend": {"peer": "2", "enabled": True},
                "credentials_export": {"password": "test-password"},
                "credentials_import": {"payload": "{}", "password": "test-password"}}
    for name, binding in {**page.queries, **page.actions}.items():
        info = components[binding.api]
        assert info["type"] == "API" and info["metadata"]["public"] is False
        method = getattr(instance, info["metadata"]["handler_name"])
        inspect.signature(method).bind(**examples.get(name, {}))
        binding.validate_args(examples.get(name, {}))
    config_schema = instance.get_webui_config_schema(plugin_id=manifest.id, plugin_version=manifest.version)
    assert len(config_schema["sections"]) == 4
    for section in config_schema["sections"].values():
        assert any("\u4e00" <= ch <= "\u9fff" for ch in section["title"])
        for field in section["fields"].values():
            assert any("\u4e00" <= ch <= "\u9fff" for ch in field["label"])
            assert any("\u4e00" <= ch <= "\u9fff" for ch in field["description"])
    print(f"PASS Host {host_version} manifest/WebUI loader and SDK {sdk_version}: {len(components)} components")

    envelope = extracted(host / "src/plugin_runtime/protocol/envelope.py", "bnet_host_envelope",
        keep=lambda node: isinstance(node, (ast.Import, ast.ImportFrom)) and not (
            isinstance(node, ast.ImportFrom) and (node.module or "").startswith("src."))
        or isinstance(node, ast.ClassDef) and node.name in {
            "ComponentDeclaration", "LLMProviderDeclaration", "RegisterPluginPayload"},
        namespace={"ComponentChatScope": __import__("typing").Literal["all", "group", "private"],
                   "WebUIExtension": schema.WebUIExtension,
                   "ProviderFormats": dict, "DesktopPetButton": dict})
    source = host / "src/plugin_runtime/runner/runner_main.py"
    tree = ast.parse(source.read_text("utf-8"))
    runner = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PluginRunner")
    method = next(n for n in runner.body if isinstance(n, ast.AsyncFunctionDef)
                  and n.name == "_build_plugin_registration_payload")
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
                             method], type_ignores=[])
    ns = {"asyncio": asyncio, "load_webui_extension": schema.load_webui_extension,
          "read_button_declarations": lambda obj: [], "Dict": Dict, "List": List, "Any": Any,
          **{name: getattr(envelope, name) for name in (
              "ComponentDeclaration", "LLMProviderDeclaration", "RegisterPluginPayload")}}
    exec(compile(ast.fix_missing_locations(module), str(source), "exec"), ns)
    # Only bootstrap helpers are simulated. The upstream registration method and
    # protocol models above are executed unchanged, including SDK type conversion.
    harness = types.SimpleNamespace(_get_plugin_default_config=lambda obj: obj.get_default_config(),
        _get_plugin_config_schema=lambda meta: meta.instance.get_webui_config_schema(
            plugin_id=manifest.id, plugin_version=manifest.version))
    meta = types.SimpleNamespace(instance=instance, config_error="", component_handlers={},
        llm_provider_handlers={}, plugin_id=manifest.id, manifest=manifest, plugin_dir=str(ROOT),
        version=manifest.version, plugin_type=manifest.plugin_type, capabilities_required=list(manifest.capabilities), dependencies=[])
    payload = asyncio.run(ns["_build_plugin_registration_payload"](harness, meta))
    assert all(c.component_type != "MESSAGE_GATEWAY" for c in payload.components)
    assert len(payload.components) == len(components)
    timeout = extracted(host / "src/plugin_runtime/host/component_timeout.py", "bnet_host_timeout")
    tooling = extracted(host / "src/core/tooling.py", "bnet_host_tooling", keep=lambda node:
        isinstance(node, (ast.Import, ast.ImportFrom)) and not (
            isinstance(node, ast.ImportFrom) and (node.module or "").startswith("src."))
        or isinstance(node, ast.FunctionDef) and node.name == "normalize_tool_description")
    entries = extracted(host / "src/plugin_runtime/host/component_registry.py", "bnet_host_entries",
        keep=lambda node: isinstance(node, (ast.Import, ast.ImportFrom)) and not (
            isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").startswith("src.")))
        or isinstance(node, ast.ClassDef) and node.name in {
            "ComponentTypes", "ComponentEntry", "CommandEntry", "ToolEntry", "HookHandlerEntry"},
        namespace={"normalize_component_timeout_ms": timeout.normalize_component_timeout_ms,
                   "normalize_tool_description": tooling.normalize_tool_description,
                   "ComponentChatScope": envelope.ComponentDeclaration.model_fields["chat_scope"].annotation})
    command = None
    hook = None
    for component in payload.components:
        if component.component_type == "API":
            continue  # private APIs dispatch through Runner, not the business registry
        cls = getattr(entries, {"COMMAND": "CommandEntry", "TOOL": "ToolEntry",
                               "HOOK_HANDLER": "HookHandlerEntry"}[component.component_type])
        item = cls(component.name, component.component_type, component.plugin_id, component.metadata,
                   component.chat_scope, component.allowed_session)
        assert item.full_name.startswith(manifest.id + ".")
        if component.component_type == "COMMAND":
            command = item
            assert not command.aliases
        if component.component_type == "HOOK_HANDLER":
            hook = item
            assert hook.name == "battlenet_at_command_rewrite"
            assert hook.hook == "chat.receive.after_process" and hook.mode == "blocking"
    registry = (host / "src/plugin_runtime/capabilities/registry.py").read_text("utf-8")
    assert all(f'"{c}"' in registry for c in manifest.capabilities)
    print("PASS unchanged Host Runner registration conversion, protocol payload and component entries")
    assert command is not None and hook is not None
    asyncio.run(check_command_dispatch(host, host_version, plugin, command, hook, entries, timeout))
    # Verify notification calls against real SDK proxies, including capability
    # names and send receipts; the Host transport response is simulated.
    from maibot_sdk.capabilities.chat import ChatCapability
    from maibot_sdk.capabilities.send import SendCapability
    calls = []
    async def capability(name, **kwargs):
        calls.append((name, kwargs))
        if name == "chat.open_session":
            return {"success": True, "stream": {"session_id": "notify-session"}}
        assert name == "send.text" and kwargs["return_details"] is True
        if kwargs.get("text") == "好友状态提醒":
            return {"sent": True, "message_id": "receipt", "post_delivery_errors": ["history_write_skipped"]}
        return {"sent": True, "message_id": "receipt"}
    context = types.SimpleNamespace(call_capability=capability)
    open_session = AsyncMock(wraps=ChatCapability(context).open_session)
    instance._ctx = types.SimpleNamespace(chat=types.SimpleNamespace(open_session=open_session), send=SendCapability(context))
    asyncio.run(instance._send_notification("qq:123", "凭证失效提醒"))
    asyncio.run(instance._send_notification("qqgroup:456", "好友状态提醒"))
    assert open_session.await_args_list == [
        call(platform="qq", chat_type="private", user_id="123"),
        call(platform="qq", chat_type="group", group_id="456"),
    ]
    assert calls[0] == ("chat.open_session", {"platform": "qq", "chat_type": "private", "user_id": "123",
        "group_id": "", "account_id": "", "scope": ""})
    assert calls[2][1]["group_id"] == "456" and calls[2][1]["chat_type"] == "group"
    assert calls[3][0] == "send.text" and calls[3][1]["text"] == "好友状态提醒"
    receipt = asyncio.run(instance.ctx.send.text("好友状态提醒", "notify-session", return_details=True))
    assert receipt["sent"] is True and receipt["post_delivery_errors"] == ["history_write_skipped"]
    print(f"PASS SDK {sdk_version} explicit private/group notifications and post_delivery_errors")
    if Version(sdk_version) >= Version("2.25.0"):
        asyncio.run(ChatCapability(context).open_session(platform="qq", group_id="456"))
        name, params = calls[-1]
        assert name == "chat.open_session" and params["group_id"] == "456" and "chat_type" not in params
        print(f"PASS SDK {sdk_version} omitted chat_type preserves Host inference")
    if args.run_tests:
        result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover(str(ROOT / "tests")))
        if not result.wasSuccessful():
            raise SystemExit(1)


if __name__ == "__main__":
    main()
