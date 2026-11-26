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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-root", type=Path, required=True)
    parser.add_argument("--sdk-root", type=Path, required=True)
    parser.add_argument("--browser", type=Path, required=True)
    parser.add_argument("--screenshots", type=Path, required=True)
    args = parser.parse_args()
    sys.path[:0] = [str(ROOT), str(args.sdk_root.resolve())]
    from playwright.async_api import async_playwright
    import plugin
    from bnet.login import LoginAttempt, ORIGIN
    from bnet.storage import Store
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
    sends = []
    async def send(peer, content):
        sends.append((peer, content))
        return {"success": True, "message_id": "new"}
    async def presence(peer):
        return friends[peer]
    async def history(peer, cursor=""):
        return {"messages": [], "cursor": "" if cursor else "99"}
    async def import_login(payload):
        json.loads(payload)
    async def refresh():
        return None
    instance.client = types.SimpleNamespace(owner="2", ready=True, started=time.time(), friends=friends,
        status=lambda: {"state": "已连接", "ready": True, "battle_tag": "Test#1234", "account_id": "2",
                        "last_error": "", "login_pending": True}, login_request=attempt.request,
        send_text=send, query_presence=presence, history=history, import_login=import_login, refresh=refresh)
    instance._ctx = types.SimpleNamespace(logger=logging.getLogger("bnet-browser"))
    instance.store.add_message("2", {"id": "old", "peer": "9", "time": 0, "direction": "in",
        "historical": True, "text": '<img src=x onerror="window.pwned=true">消息'})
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
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(f"http://127.0.0.1:{server.server_port}")
            frame = page.frame_locator("iframe")
            await frame.locator("#connection").filter(has_text="已连接").wait_for()
            await frame.locator("[data-peer='9']").wait_for()
            assert await frame.locator("#friends img").count() == 0
            await frame.locator("#search").fill("Other")
            await asyncio.sleep(0.5)
            assert await frame.locator("[data-peer]").count() == 1
            await frame.locator("#search").fill("")
            await asyncio.sleep(0.5)
            await frame.locator("[data-peer='9']").click()
            await frame.locator("#messages").filter(has_text="时间未验证").wait_for()
            assert await frame.locator("#messages img").count() == 0
            await frame.locator("#content").fill("离线测试消息")
            await frame.locator("#send").click()
            assert not sends
            await frame.locator("#send-yes").click()
            await frame.locator("#error").filter(has_text="白名单").wait_for()
            assert not sends
            config = instance.get_default_config()
            config["access"]["send_peer_ids"] = ["9"]
            instance.set_plugin_config(config)
            await frame.locator("#send").click()
            await frame.locator("#send-yes").click()
            await frame.locator("#notice").filter(has_text="已受理").wait_for()
            assert sends == [("9", "离线测试消息")]
            await frame.locator("#export-login").click()
            await frame.locator("#request-box").wait_for()
            assert json.loads(await frame.locator("#login-request").input_value())["request_id"] == attempt.request_id
            await frame.locator("#login-result").fill('{"test":true}')
            await frame.locator("#import-login").click()
            await frame.locator("#request-box").wait_for(state="hidden")
            assert not await frame.locator("#login-result").input_value()
            await frame.locator("#history").click()
            await frame.locator("#more-history").wait_for()
            await frame.locator("#more-history").click()
            await frame.locator("#more-history").wait_for(state="hidden")
            await frame.locator("#login-panel").evaluate("element => element.open = false")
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
