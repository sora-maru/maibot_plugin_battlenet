"""Exercise the real plugin API in the tagged Host SDK/CSP/iframe sandbox.

The Battle.net server and parent bridge forwarding are simulated, not MaiBot
itself. Playwright and a local Chromium-family browser are development-only.
"""
from __future__ import annotations

import argparse
import asyncio
import html
import json
import logging
import re
import sys
import tempfile
import threading
import time
import types
from urllib.parse import unquote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-root", type=Path, required=True)
    parser.add_argument("--sdk-root", type=Path, required=True)
    parser.add_argument("--browser", type=Path, required=True)
    parser.add_argument("--screenshots", type=Path, required=True)
    parser.add_argument("--allow-downloads", action="store_true", help="Test the optional Host sandbox download patch")
    args = parser.parse_args()
    sys.path[:0] = [str(ROOT), str(args.sdk_root.resolve())]
    from playwright.async_api import async_playwright
    import plugin
    from bnet.login import LoginAttempt, ORIGIN
    from bnet.storage import Store
    sys.path.insert(0, str(ROOT / "tests"))
    from test_core import callback
    from check_compat import extracted

    host = args.host_root.resolve()
    schema = extracted(host / "src/plugin_runtime/webui_schema.py", "bnet_browser_schema")
    declaration = schema.load_webui_extension(str(ROOT)).pages[0]
    source = (host / "dashboard/src/lib/plugin-custom-page.ts").read_text("utf-8")
    sdk = re.search(r"const SDK = `([\s\S]*?)`\n", source)[1]
    policy_source = source.split("const POLICY =", 1)[1].split("const SDK", 1)[0]
    policy = "".join(json.loads(value) for value in re.findall(r'"(?:[^"\\]|\\.)*"', policy_source))
    sandbox_source = (host / "dashboard/src/components/plugin-custom-page.tsx").read_text("utf-8")
    sandbox = re.search(r'sandbox="([^"]+)"', sandbox_source)[1]
    if args.allow_downloads:
        sandbox += " allow-downloads"
    nonce = "bnet-offline-ui-test"
    iframe = ('<!doctype html><html><head><meta http-equiv="Content-Security-Policy" content="'
              + html.escape(policy, quote=True) + '"><meta name="referrer" content="no-referrer"><script>'
              + sdk.replace("__MAIBOT_NONCE__", json.dumps(nonce)) + "</script></head><body>"
              + (ROOT / "webui/index.html").read_text("utf-8") + "</body></html>")
    folder = tempfile.TemporaryDirectory()
    instance = plugin.create_plugin()
    instance.set_plugin_config({})
    instance.store = Store(Path(folder.name))
    attempt = LoginAttempt(ORIGIN + "/login/flow/app?ref=https%3A%2F%2Foauth.g.mkey.163.com%2Ftest")
    friends = {"9": {"id": "9", "battle_tag": '<img src=x onerror="window.pwned=true">Friend#9',
        "note": "测试好友", "status": "在线", "game": "魔兽世界", "details": "<script>test</script>",
        "cached": False}, "10": {"id": "10", "battle_tag": "Other#10", "note": "", "status": "离线",
        "game": "", "details": "", "cached": True}}
    async def presence(peer):
        return friends[peer]
    friend_friends_mode = "success"
    async def friend_friends(peer):
        if friend_friends_mode == "denied":
            raise ValueError("战网服务端拒绝查看该好友的好友列表（错误码 3）")
        items = [] if friend_friends_mode == "empty" else [
            {"id": "11", "battle_tag": '<img src=x onerror="window.pwned=true">Other#11'},
            {"id": "12", "battle_tag": ""}]
        return {"friends": items, "complete": friend_friends_mode != "partial",
            "warning": "查询超时，当前仅显示已取得的部分名单。" if friend_friends_mode == "partial" else "", "pages": 1}
    def require_friend(peer):
        if not instance.client.ready or peer not in instance.client.friends:
            raise ValueError("目标必须是已连接账号的好友")
    async def import_login(payload):
        ticket = attempt.consume(payload)
        instance.store.save_ticket(ticket)
        instance.client.ready = True
        instance.client.attempt = None
        instance.client.state = "已连接"
    async def refresh():
        return None
    async def stop():
        instance.client.ready = False
    async def set_state(state):
        instance.client.state = state
    instance.client = types.SimpleNamespace(owner="2", battle_tag="Test#1234", ready=False, started=time.time(),
        refresh_interval=60, friends=dict(friends), state="等待官方网页登录", attempt=attempt,
        status=lambda: {"state": instance.client.state, "ready": instance.client.ready,
            "battle_tag": instance.client.battle_tag, "account_id": instance.client.owner,
            "last_error": "", "login_pending": instance.client.attempt is not None,
            "login_request_id": instance.client.attempt.request_id if instance.client.attempt else "",
            "login_expires_at": instance.client.attempt.expires_at if instance.client.attempt else 0},
        login_request=attempt.request, query_presence=presence, import_login=import_login, refresh=refresh,
        stop=stop, set_state=set_state, require_friend=require_friend, query_friend_friends=friend_friends)
    instance._ctx = types.SimpleNamespace(logger=logging.getLogger("bnet-browser"))
    components = {c["name"]: c for c in instance.get_components()}
    loop = asyncio.get_running_loop()
    calls = []
    async def api(payload):
        kind, name, values = payload["kind"], payload["name"], payload["args"]
        binding = getattr(declaration, kind)[name]
        binding.validate_args(values)
        calls.append(name)
        method = getattr(instance, components[binding.api]["metadata"]["handler_name"])
        return await method(**values)
    parent_js = """
    let maximum=0,active=0;
    window.addEventListener('message',event=>{
      const frame=document.querySelector('iframe');
      if(event.source!==frame.contentWindow||event.data?.type!=='maibot:ready')return;
      const channel=new MessageChannel();
      channel.port1.onmessage=async event=>{
        const request=event.data;if(!request.id)return;
        active++;maximum=Math.max(maximum,active);
        try{const reply=await fetch('/api',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(request)});
          const data=await reply.json();channel.port1.postMessage({id:request.id,...data});}
        finally{active--;}
      };
      frame.contentWindow.postMessage({type:'maibot:connect',page:{layout:'viewport'},
        context:{theme:'light',language:'zh-CN',dashboardStyle:'default',styles:''},fonts:[]},'*',[channel.port2]);
    });
    """
    page_html = ('<!doctype html><meta charset="utf-8"><style>body{margin:0}iframe{border:0;width:100vw;height:100vh}</style>'
                 + '<script>' + parent_js + '</script><iframe sandbox="' + sandbox + '" src="/frame"></iframe>')
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def reply(self, data, content_type="text/html; charset=utf-8"):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self):
            self.reply((iframe if self.path == "/frame" else page_html).encode())
        def do_POST(self):
            try:
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                result = asyncio.run_coroutine_threadsafe(api(payload), loop).result(10)
                reply = {"result": result}
            except Exception as exc:
                reply = {"error": str(exc)}
            self.reply(json.dumps(reply, ensure_ascii=False).encode(), "application/json")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    args.screenshots.mkdir(parents=True, exist_ok=True)
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=str(args.browser), headless=True)
            page = await browser.new_page(viewport={"width": 1440, "height": 1050})
            await page.add_init_script("""window.testIntervals=[];const originalSetInterval=window.setInterval;
                window.setInterval=(fn,ms,...args)=>{window.testIntervals.push({fn,ms});
                return originalSetInterval(fn,ms,...args)};""")
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(f"http://127.0.0.1:{server.server_port}")
            frame = page.frame_locator("iframe")
            await frame.locator("#connection").filter(has_text="等待官方网页登录").wait_for()
            await frame.locator("[data-notify='9'][data-category='bnet']").wait_for()
            assert await frame.locator("#friends img").count() == 0
            assert not await frame.locator("[data-notify='9'][data-category='bnet']").is_checked()
            assert await frame.locator("#send").count() == 0
            # Edge can report the iframe DOM visible before its first composite.
            await page.frames[1].evaluate("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))")
            await asyncio.sleep(0.2)
            await page.screenshot(path=str(args.screenshots / "login-desktop.png"), full_page=True)
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.screenshot(path=str(args.screenshots / "login-mobile.png"), full_page=True)
            assert await page.frames[1].evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.set_viewport_size({"width": 1440, "height": 1050})
            await frame.locator("#search").fill("Other")
            await asyncio.sleep(0.5)
            assert await frame.locator("[data-notify]").count() == 2
            await frame.locator("#search").fill("")
            await asyncio.sleep(0.5)
            await frame.locator("#export-login").click()
            await frame.locator("#request-download-box").wait_for()
            href = await frame.locator("#request-download").get_attribute("href")
            assert json.loads(unquote(href.split(",", 1)[1]))["request_id"] == attempt.request_id
            await frame.locator("#manual-login summary").click()
            assert json.loads(await frame.locator("#login-request").input_value())["request_id"] == attempt.request_id
            if args.allow_downloads:
                async with page.expect_download() as download_event:
                    await frame.locator("#request-download").click()
                download = await download_event.value
                assert download.suggested_filename == "bnet-login-request.json"
                assert json.loads(Path(await download.path()).read_text("utf-8"))["request_id"] == attempt.request_id
            await frame.locator("#login-file").set_input_files({"name": "result.json", "mimeType": "application/json",
                "buffer": json.dumps(attempt.result(callback(attempt))).encode()})
            await frame.locator("#import-login").click()
            await frame.locator("#connection").filter(has_text="已连接").wait_for()
            assert await frame.locator("#request-download").get_attribute("href") is None
            assert not await frame.locator("#login-result").input_value()
            for mode in ("success", "empty", "partial", "denied", "success"):
                friend_friends_mode = mode
                await frame.locator("[data-friend-friends='9']").click()
                message = frame.locator("#friend-friends-message")
                await message.filter(has_text="拒绝" if mode == "denied" else "已取得").wait_for()
                assert await frame.locator("#friend-friends-list img").count() == 0
                if mode in ("success", "partial"):
                    assert "未公开 BattleTag" in await frame.locator("#friend-friends-list").inner_text()
                    assert await frame.locator("#friend-friends-list tr").count() == 2
                if mode == "partial":
                    assert "部分名单" in await message.inner_text()
                if mode == "empty":
                    assert "没有可显示" in await frame.locator("#friend-friends-list").inner_text()
                if mode == "success":
                    await frame.locator("#friend-friends-search").fill("12")
                    assert await frame.locator("#friend-friends-list tr").count() == 1
                    await frame.locator("#friend-friends-search").fill("")
            await frame.locator("#friend-friends-panel").scroll_into_view_if_needed()
            await page.frames[1].evaluate("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))")
            await asyncio.sleep(0.2)
            await page.screenshot(path=str(args.screenshots / "friend-friends-desktop.png"), full_page=True)
            await page.set_viewport_size({"width": 390, "height": 844})
            await frame.locator("#friend-friends-panel").scroll_into_view_if_needed()
            await page.frames[1].evaluate("new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))")
            await asyncio.sleep(0.2)
            await page.screenshot(path=str(args.screenshots / "friend-friends-mobile.png"), full_page=True)
            assert await page.frames[1].evaluate("document.documentElement.scrollWidth <= innerWidth")
            await page.set_viewport_size({"width": 1440, "height": 1050})
            await frame.locator("#close-friend-friends").click()
            assert not await frame.locator("#friend-friends-panel").is_visible()
            await frame.locator("[data-notify='9'][data-category='bnet']").check()
            await frame.locator("#notice").filter(has_text="已保存").wait_for()
            await frame.locator("#reload").click()
            assert await frame.locator("[data-notify='9'][data-category='bnet']").is_checked()
            assert not await frame.locator("[data-notify='9'][data-category='game']").is_checked()
            await frame.locator("[data-notify='9'][data-category='game']").check()
            await frame.locator("#notice").filter(has_text="已保存：游戏").wait_for()
            assert instance.store.notify_friends("2", "game") == ["9"]
            await frame.locator("[data-notify='9'][data-category='bnet']").uncheck()
            await frame.locator("#notice").filter(has_text="已取消：战网").wait_for()
            assert instance.store.notify_friends("2", "bnet") == []
            assert instance.store.notify_friends("2", "game") == ["9"]
            await frame.locator("[data-notify='9'][data-category='game']").uncheck()
            await frame.locator("#notice").filter(has_text="已取消：游戏").wait_for()
            await frame.locator("[data-notify='9'][data-category='bnet']").check()
            await frame.locator("#notice").filter(has_text="已保存：战网").wait_for()
            assert instance.store.notify_friends("2") == ["9"]
            await frame.locator("#backup-panel summary").first.click()
            await frame.locator("#export-password").fill("password123")
            await frame.locator("#export-backup").click()
            await frame.locator("#backup-download-box").wait_for()
            raw = await frame.locator("#backup-json").input_value()
            assert "ST-test-only" not in raw
            assert json.loads(raw)["format"] == "maibot.battlenet.credentials"
            if args.allow_downloads:
                async with page.expect_download() as download_event:
                    await frame.locator("#backup-download").click()
                download = await download_event.value
                assert download.suggested_filename == "bnet-credentials.json"
                assert json.loads(Path(await download.path()).read_text("utf-8")) == json.loads(raw)
            await frame.locator("#backup-file").set_input_files({"name": "backup.json", "mimeType": "application/json",
                                                                 "buffer": raw.encode()})
            await frame.locator("#import-password").fill("wrongpassword")
            await frame.locator("#import-backup").click()
            await frame.locator("#confirm-yes").click()
            await frame.locator("#error").filter(has_text="密码错误").wait_for()
            assert instance.store.ticket() == "ST-test-only"
            await frame.locator("#import-password").fill("password123")
            await frame.locator("#import-backup").click()
            await frame.locator("#confirm-yes").click()
            await frame.locator("#connection").filter(has_text="等待连接").wait_for()
            assert instance.store.ticket() == "ST-test-only"
            assert not await frame.locator("#import-password").input_value()
            instance.client.friends = friends
            instance.client.ready = True
            instance.client.state = "已连接"
            await frame.locator("#reload").click()
            await frame.locator("#backup-panel").evaluate("element => element.open = false")
            before = calls.count("friends")
            await page.frames[1].evaluate("testIntervals.filter(x=>x.ms===60000).forEach(x=>x.fn())")
            for _ in range(40):
                if calls.count("friends") > before:
                    break
                await asyncio.sleep(0.05)
            assert calls.count("friends") > before, "60-second automatic refresh did not run"
            await frame.locator("[data-notify='9'][data-category='bnet']").uncheck()
            await frame.locator("#notice").filter(has_text="已取消").wait_for()
            assert instance.store.notify_friends("2") == []
            await page.frames[1].evaluate("scrollTo(0, 0)")
            await page.screenshot(path=str(args.screenshots / "desktop.png"), full_page=True)
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.frames[1].evaluate("scrollTo(0, 0)")
            await page.screenshot(path=str(args.screenshots / "mobile.png"), full_page=True)
            actual_frame = page.frames[1]
            assert await actual_frame.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not await actual_frame.evaluate("Boolean(window.pwned)")
            assert await page.evaluate("maximum") == 1
            assert not errors, errors
            print(f"PASS real Host SDK/CSP sandbox={sandbox}; real plugin APIs; desktop/mobile; {len(calls)} bridge calls")
            await browser.close()
    finally:
        server.shutdown()
        server.server_close()
        instance.store.close()
        folder.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
