"""Run locally: python login_helper.py request.json --output result.json.

Optional --browser uses an installed Playwright Chromium and intercepts the
official app handoff. No password fields are read or credentials printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue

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


async def browser_login(attempt: LoginAttempt, server: CallbackServer) -> dict:
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise LoginError("请先安装 playwright 并执行 python -m playwright install chromium") from exc
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False)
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
    parser.add_argument("--browser", action="store_true", help="在隔离的 Playwright 浏览器中完成整个交接")
    args = parser.parse_args()
    try:
        if args.request.stat().st_size > 20000:
            raise LoginError("登录请求文件过大")
        attempt = LoginAttempt.from_request(json.loads(args.request.read_text(encoding="utf-8")))
        server = CallbackServer(attempt)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            if args.browser:
                result = asyncio.run(browser_login(attempt, server))
            elif handoff_path(attempt.web_url):
                target = attempt.handoff_url(attempt.web_url, server.server_port)
                webbrowser.open(target)
                result = server.results.get(timeout=max(1, attempt.expires_at - time.time()))
            else:
                raise LoginError("服务器返回了初始登录页面，请加 --browser 让辅助程序处理官方交接")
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
