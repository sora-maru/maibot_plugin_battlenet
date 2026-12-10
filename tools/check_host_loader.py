"""Run the unchanged tagged Host loader in a clean, isolated subprocess.

Only logging, disabled-config detection and diagnostic bootstrapping are
substituted; module loading, factory validation and cache purge are upstream.
"""
from __future__ import annotations

import argparse
import ast
import asyncio
import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


async def lifecycle(instance, directory):
    instance.set_plugin_config({})
    instance._ctx = types.SimpleNamespace(
        paths=types.SimpleNamespace(data_dir=directory),
        logger=logging.getLogger("bnet_loader_lifecycle"))
    await instance.on_load()
    assert instance.store is not None and instance.client is not None
    assert instance.client.runner is None  # default load performs no network IO
    await instance.on_unload()


def child(host, sdk):
    sys.path.insert(0, str(sdk))
    source = host / "src/plugin_runtime/runner/plugin_loader.py"
    tree = ast.parse(source.read_text("utf-8"))
    tree.body = [node for node in tree.body if not (
        isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").startswith("src."))
        or isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "logger" for t in node.targets))]
    module = types.ModuleType("bnet_tagged_host_loader")
    sys.modules[module.__name__] = module
    module.__dict__.update(PluginManifest=object,
        diagnostic_stage=lambda *args, **kwargs: contextlib.nullcontext(),
        is_plugin_disabled=lambda directory: False,
        logger=logging.getLogger("bnet_tagged_host_loader"))
    exec(compile(tree, str(source), "exec"), module.__dict__)
    # Avoid ManifestValidator bootstrapping; the compatibility checker exercises
    # its unchanged models separately. Keep loader and contract methods intact.
    loader = module.PluginLoader.__new__(module.PluginLoader)
    loader._compat_hook_installed = True
    host_version = tomllib.loads((host / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    raw_manifest = json.loads((ROOT / "_manifest.json").read_text("utf-8"))
    manifest = types.SimpleNamespace(version=raw_manifest["version"], plugin_type=raw_manifest["plugin_type"],
                                     capabilities=list(raw_manifest["capabilities"]), plugin_dependency_ids=[])
    with tempfile.TemporaryDirectory() as folder:
        temporary = Path(folder)
        parent = temporary / "plugins"
        parent.mkdir()
        # A top-level bnet must never be used or modified by the plugin.
        unrelated = types.ModuleType("bnet")
        sys.modules["bnet"] = unrelated
        original_path = list(sys.path)
        previous_cwd = Path.cwd()
        os.chdir(temporary)
        try:
            for name in ("local_battlenet", "renamed_plugin"):
                directory = parent / name
                shutil.copytree(ROOT, directory, ignore=shutil.ignore_patterns(".git", "__pycache__", ".ruff_cache"))
                assert str(directory) not in sys.path and str(ROOT) not in sys.path
                for _ in range(2):
                    meta = loader._load_single_plugin("local.battlenet", directory, manifest, directory / "plugin.py")
                    assert meta is not None
                    assert meta.instance.__class__.__module__ == "_maibot_plugin_local_battlenet"
                    assert meta.instance.__class__.__module__ + ".bnet.client" in sys.modules
                    assert sys.modules["bnet"] is unrelated
                    assert list(sys.path) == original_path
                    asyncio.run(lifecycle(meta.instance, temporary / "data"))
                    removed = loader.purge_plugin_modules("local.battlenet", str(directory))
                    assert "_maibot_plugin_local_battlenet.bnet.client" in removed
                    assert sys.modules["bnet"] is unrelated
            print(f"PASS unchanged Host {host_version} loader: isolated import, 2 directory names, 4 load/unload cycles, reload purge, no global bnet collision")
        finally:
            os.chdir(previous_cwd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-root", type=Path, required=True)
    parser.add_argument("--sdk-root", type=Path, required=True)
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    host, sdk = args.host_root.resolve(), args.sdk_root.resolve()
    if args.child:
        child(host, sdk)
    else:
        subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()),
                        "--host-root", str(host), "--sdk-root", str(sdk), "--child"], check=True)


if __name__ == "__main__":
    main()
