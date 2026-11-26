"""Password protected, portable credentials; never export the local master key."""
from __future__ import annotations

import base64
import json
import os
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

FORMAT = "maibot.battlenet.credentials"
AAD = b"maibot.battlenet.credentials.v1"


def key(password: str, salt: bytes) -> bytes:
    if not isinstance(password, str) or not 8 <= len(password) <= 128:
        raise ValueError("备份密码需要 8 至 128 个字符")
    return Scrypt(salt=salt, length=32, n=16384, r=8, p=1).derive(password.encode("utf-8"))


def export_credentials(ticket: str, password: str, owner: str = "", battle_tag: str = "") -> dict:
    if not ticket:
        raise ValueError("没有可导出的登录凭证，请先完成登录")
    salt, nonce = os.urandom(16), os.urandom(12)
    payload = json.dumps({"ticket": ticket, "account_id": owner, "battle_tag": battle_tag,
                          "exported_at": time.time()}, ensure_ascii=False).encode("utf-8")
    encrypted = AESGCM(key(password, salt)).encrypt(nonce, payload, AAD)
    return {"format": FORMAT, "version": 1, "kdf": "scrypt-16384-8-1",
            **{name: base64.b64encode(value).decode("ascii")
               for name, value in (("salt", salt), ("nonce", nonce), ("ciphertext", encrypted))}}


def import_credentials(payload: str, password: str) -> dict:
    if not isinstance(payload, str) or len(payload.encode("utf-8")) > 48000:
        raise ValueError("备份 JSON 过大或格式错误")
    try:
        data = json.loads(payload)
        if not isinstance(data, dict) or (data.get("format"), data.get("version"), data.get("kdf")) != (
                FORMAT, 1, "scrypt-16384-8-1"):
            raise ValueError("不是受支持的战网登录备份 JSON")
        salt, nonce, encrypted = (base64.b64decode(data[name], validate=True)
                                  for name in ("salt", "nonce", "ciphertext"))
        if len(salt) != 16 or len(nonce) != 12 or not 16 <= len(encrypted) <= 16000:
            raise ValueError("备份字段长度错误")
        value = json.loads(AESGCM(key(password, salt)).decrypt(nonce, encrypted, AAD))
        if (not isinstance(value, dict) or not isinstance(value.get("ticket"), str)
                or not 1 <= len(value["ticket"].encode("utf-8")) <= 8192
                or not isinstance(value.get("account_id", ""), str)
                or not isinstance(value.get("battle_tag", ""), str)):
            raise ValueError("备份中没有有效登录凭证")
        return value
    except InvalidTag as exc:
        raise ValueError("备份密码错误或文件已损坏") from exc
    except (KeyError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("备份 JSON 格式错误") from exc
