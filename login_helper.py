"""Run locally: python login_helper.py request.json --output result.json.

Reuse the default browser for a direct handoff, or an installed Chrome/Edge
for an initial login flow. No password fields are read or credentials printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue

if __package__:
    from .bnet.login import ORIGIN, LoginAttempt, LoginError, handoff_path
    from .bnet.storage import private_write
else:
    from bnet.login import ORIGIN, LoginAttempt, LoginError, handoff_path
    from bnet.storage import private_write


class CallbackServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, attempt: LoginAttempt):
        self.attempt = attempt
        self.results = Queue(maxsize=1)
        self.callback_lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), CallbackHandler)


class CallbackHandler(BaseHTTPRequestHandler):
    server: CallbackServer

    def log_message(self, *_):
        pass

    def _headers(self, status: int, *, cors: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        if cors:
            self.send_header("Access-Control-Allow-Origin", ORIGIN)
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def do_OPTIONS(self):
        if self.headers.get("Origin") != ORIGIN or self.path != self.server.attempt.path:
            self._headers(403)
            return
        self._headers(204, cors=True)

    def do_POST(self):
        self.connection.settimeout(10)
        origin = self.headers.get("Origin")
        expected_host = f"127.0.0.1:{self.server.server_port}"
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536 or self.headers.get("Transfer-Encoding"):
                raise LoginError("回调大小错误")
            body = self.rfile.read(length)
            if len(body) != length:
                raise LoginError("回调被截断")
            # Drain the bounded request before rejecting. Closing with unread
            # POST bytes can reset the socket before the 403 reaches Windows.
            if (origin != ORIGIN or self.headers.get("Host") != expected_host
                    or self.path != self.server.attempt.path):
                self._headers(403)
                return
            with self.server.callback_lock:
                if getattr(self.server, "consumed", False):
                    self._headers(409, cors=True)
                    return
                result = self.server.attempt.result(body)
                self.server.results.put_nowait(result)
                self.server.consumed = True
            self._headers(200, cors=True)
            self.wfile.write(b"{}")
        except Exception:
            self._headers(400, cors=True)
            self.wfile.write(b'{"error":"rejected"}')


def find_browser(kind: str = "auto") -> Path | None:
    """Find installed Chrome/Edge; never download a browser or reuse its profile."""
    names = ("edge", "chrome") if kind == "auto" else (kind,)
    candidates = []
    for name in names:
        if name not in ("edge", "chrome"):
            continue
        if sys.platform == "win32":
            relative = ("Microsoft/Edge/Application/msedge.exe" if name == "edge"
                        else "Google/Chrome/Application/chrome.exe")
            for variable in ("PROGRAMFILES(X86)", "PROGRAMFILES", "LOCALAPPDATA"):
                base = os.environ.get(variable)
                if base:
                    candidates.append(Path(base) / relative)
            try:
                import winreg
                executable = "msedge.exe" if name == "edge" else "chrome.exe"
                key_name = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{executable}"
                for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                    try:
                        with winreg.OpenKey(hive, key_name) as key:
                            value, _ = winreg.QueryValueEx(key, None)
                            candidates.append(Path(value.strip('"')))
                    except OSError:
                        pass
            except ImportError:
                pass
        elif sys.platform == "darwin":
            app, executable = (("Microsoft Edge", "Microsoft Edge") if name == "edge"
                               else ("Google Chrome", "Google Chrome"))
            for base in (Path("/Applications"), Path.home() / "Applications"):
                candidates.append(base / f"{app}.app/Contents/MacOS/{executable}")
        else:
            executables = ("microsoft-edge", "microsoft-edge-stable") if name == "edge" else (
                "google-chrome", "google-chrome-stable")
            for executable in executables:
                found = shutil.which(executable)
                if found:
                    candidates.append(Path(found))
    return next((path.resolve() for path in candidates if path.is_file()), None)


def browser_launch_options(kind: str = "auto", executable: Path | None = None) -> dict:
    if executable is not None:
        path = executable.expanduser().resolve()
        if not path.is_file():
            raise LoginError("指定的浏览器程序不存在")
        return {"executable_path": str(path)}
    if kind == "chromium":
        return {}  # Explicit opt-in to the Playwright-managed browser.
    path = find_browser(kind)
    if path is None:
        raise LoginError("未找到 Chrome/Edge；请用 --browser-executable 指定浏览器，"
                         "或安装 Playwright Chromium 后使用 --browser chromium")
    return {"executable_path": str(path)}


async def browser_login(attempt: LoginAttempt, server: CallbackServer, *,
                        browser_kind: str = "auto", executable: Path | None = None) -> dict:
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise LoginError("请先安装 requirements-helper.txt 中的依赖；已有 Chrome/Edge 无需下载 Chromium") from exc
    options = browser_launch_options(browser_kind, executable)
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(headless=False, **options)
        except Exception as exc:
            raise LoginError("浏览器启动失败；请检查指定的程序是否可运行。使用 --browser chromium 时需先执行 "
                             "python -m playwright install chromium") from exc
        context = await browser.new_context(locale="zh-CN")

        async def route_request(route):
            request = route.request
            try:
                if request.is_navigation_request() and handoff_path(request.url):
                    target = attempt.handoff_url(request.url, server.server_port)
                    await route.fulfill(status=302, headers={"Location": target}, body="")
                else:
                    await route.continue_()
            except LoginError:
                await route.abort()

        await context.route("**/*", route_request)
        page = await context.new_page()
        await page.goto(attempt.web_url, wait_until="domcontentloaded")
        try:
            while time.time() < attempt.expires_at:
                try:
                    return server.results.get_nowait()
                except Empty:
                    pass
                if page.is_closed():
                    raise LoginError("登录窗口已关闭，请重新发起")
                await asyncio.sleep(0.2)
            raise LoginError("登录请求已过期")
        finally:
            await context.close()
            await browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("--output", type=Path, default=Path("bnet-login-result.json"))
    parser.add_argument("--browser", nargs="?", const="auto", default="auto",
                        choices=("auto", "system", "edge", "chrome", "chromium"),
                        help="auto：交接页直接打开默认浏览器，初始页复用 Chrome/Edge；可指定浏览器")
    parser.add_argument("--browser-executable", type=Path, help="手动指定 Chrome/Edge/Chromium 可执行文件")
    args = parser.parse_args()
    try:
        if args.request.stat().st_size > 20000:
            raise LoginError("登录请求文件过大")
        attempt = LoginAttempt.from_request(json.loads(args.request.read_text(encoding="utf-8")))
        server = CallbackServer(attempt)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            direct = args.browser == "system" or (
                args.browser == "auto" and args.browser_executable is None and handoff_path(attempt.web_url))
            if direct:
                if not handoff_path(attempt.web_url):
                    raise LoginError("初始登录页需要处理后续交接，请使用默认 auto 或指定 Chrome/Edge")
                target = attempt.handoff_url(attempt.web_url, server.server_port)
                if not webbrowser.open(target):
                    raise LoginError("未能打开系统默认浏览器")
                result = server.results.get(timeout=max(1, attempt.expires_at - time.time()))
            else:
                result = asyncio.run(browser_login(attempt, server, browser_kind=args.browser,
                                                  executable=args.browser_executable))
            private_write(args.output.resolve(), json.dumps(result, ensure_ascii=False).encode())
            print("登录结果已写入：" + str(args.output.resolve()))
            print("请立即回到插件管理页导入此文件。不要把请求或结果文件发给其他人。")
        finally:
            server.shutdown()
            server.server_close()
    except Exception as exc:
        # Known errors contain our own descriptions; never dump a callback or ticket.
        print("登录未完成：" + (str(exc) if isinstance(exc, LoginError) else type(exc).__name__))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
