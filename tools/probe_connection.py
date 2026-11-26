"""Optional unauthenticated probe; never opens a browser or reads saved tickets."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bnet.client import BnetClient
from bnet.storage import Store


async def main():
    with tempfile.TemporaryDirectory() as folder:
        store = Store(Path(folder))
        client = BnetClient(store)
        connect = asyncio.create_task(client._connect())
        result = {"authenticated": False}
        try:
            async with asyncio.timeout(25):
                while not client.attempt:
                    if connect.done():
                        await connect
                        break
                    await asyncio.sleep(0.1)
            result.update(tls_connected=client.rpc is not None and client.rpc.writer is not None,
                          login_challenge=client.attempt is not None,
                          official_origin=bool(client.attempt and
                              urlsplit(client.attempt.web_url).hostname == "account.battlenet.com.cn"))
        except Exception as exc:
            result["error"] = type(exc).__name__
            if client.rpc:
                result["reader_error"] = client.rpc.error
        finally:
            connect.cancel()
            try:
                await connect
            except (asyncio.CancelledError, Exception):
                pass
            await client.stop()
            store.close()
        print(json.dumps(result))


if __name__ == "__main__":
    asyncio.run(main())
