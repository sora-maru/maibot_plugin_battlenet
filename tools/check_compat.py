"""Check unchanged tagged Host models and Runner conversion with the real SDK."""
from __future__ import annotations

import argparse
import ast
import asyncio
import inspect
import json
import sys
import tomllib
import types
import unittest
import importlib.util
from pathlib import Path
from typing import Any, Dict, List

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-root", type=Path, required=True)
    parser.add_argument("--sdk-root", type=Path, required=True)
    parser.add_argument("--run-tests", action="store_true")
    args = parser.parse_args()
    host, sdk = args.host_root.resolve(), args.sdk_root.resolve()
    assert tomllib.loads((host / "pyproject.toml").read_text("utf-8"))["project"]["version"] == "1.4.8"
    assert tomllib.loads((sdk / "pyproject.toml").read_text("utf-8"))["project"]["version"] == "2.23.0"
    sys.path[:0] = [str(ROOT), str(sdk)]
    plugin = load_as_host_plugin()

    manifest_path = host / "src/plugin_runtime/runner/manifest_validator.py"
    manifest_models = extracted(manifest_path, "bnet_host_manifest", keep=lambda node: not (
        isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").startswith("src."))
        or isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "logger" for t in node.targets)
        or isinstance(node, ast.ClassDef) and node.name == "ManifestValidator"))
    raw_manifest = json.loads((ROOT / "_manifest.json").read_text("utf-8"))
    manifest = manifest_models.PluginManifest.model_validate(raw_manifest)
    assert manifest.id == "local.battlenet" and manifest.version == "0.1.1"
    assert manifest.plugin_type == "game"
    assert manifest.display.icon.type == "local"
    assert (ROOT / manifest.display.icon.value).is_file()
    assert manifest.host_application.min_version == manifest.host_application.max_version == "1.4.8"
    assert manifest.sdk.min_version == manifest.sdk.max_version == "2.23.0"
    assert raw_manifest["dependencies"] == [{"type": "python_package", "name": "cryptography",
                                            "version_spec": ">=50.0.0,<51"}]
    schema = extracted(host / "src/plugin_runtime/webui_schema.py", "bnet_host_webui")
    page = schema.load_webui_extension(str(ROOT)).pages[0]
    instance = plugin.create_plugin()
    assert type(instance).__module__ == "_maibot_plugin_local_battlenet"
    instance.set_plugin_config({})
    assert not instance.config.gateway.enabled and not instance.config.access.tool_send_enabled
    components = {item["name"]: item for item in instance.get_components()}
    examples = {"friends": {"query": "", "status": "all"}, "messages": {"peer": ""},
                "login_import": {"payload": "{}"}, "presence": {"peer": "2"},
                "history": {"peer": "2", "cursor": ""}, "send": {"peer": "2", "content": "test"}}
    for name, binding in {**page.queries, **page.actions}.items():
        info = components[binding.api]
        assert info["type"] == "API" and info["metadata"]["public"] is False
        method = getattr(instance, info["metadata"]["handler_name"])
        inspect.signature(method).bind(**examples.get(name, {}))
        binding.validate_args(examples.get(name, {}))
    print(f"PASS Host 1.4.8 manifest/WebUI loader and SDK 2.23.0: {len(components)} components")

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
        version=manifest.version, plugin_type=manifest.plugin_type, capabilities_required=["send.text"], dependencies=[])
    payload = asyncio.run(ns["_build_plugin_registration_payload"](harness, meta))
    gateway = next(c for c in payload.components if c.component_type == "MESSAGE_GATEWAY")
    assert gateway.metadata["route_type"] == "duplex"
    assert gateway.metadata["platform"] == "battlenet"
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
            "ComponentTypes", "ComponentEntry", "CommandEntry", "ToolEntry", "MessageGatewayEntry"},
        namespace={"normalize_component_timeout_ms": timeout.normalize_component_timeout_ms,
                   "normalize_tool_description": tooling.normalize_tool_description,
                   "ComponentChatScope": envelope.ComponentDeclaration.model_fields["chat_scope"].annotation})
    for component in payload.components:
        if component.component_type == "API":
            continue  # private APIs dispatch through Runner, not the business registry
        cls = getattr(entries, {"COMMAND": "CommandEntry", "TOOL": "ToolEntry",
                               "MESSAGE_GATEWAY": "MessageGatewayEntry"}[component.component_type])
        item = cls(component.name, component.component_type, component.plugin_id, component.metadata,
                   component.chat_scope, component.allowed_session)
        assert item.full_name.startswith(manifest.id + ".")
    registry = (host / "src/plugin_runtime/capabilities/registry.py").read_text("utf-8")
    assert all(f'"{c}"' in registry for c in manifest.capabilities)
    print("PASS unchanged Host Runner registration conversion, protocol payload and component entries")
    if args.run_tests:
        result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover(str(ROOT / "tests")))
        if not result.wasSuccessful():
            raise SystemExit(1)


if __name__ == "__main__":
    main()
