"""Official hosted-login callback validation and portable request/result files."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .wire import Message, ProtocolError

ORIGIN = "https://account.battlenet.com.cn"
FORMAT = "maibot.battlenet.login.v1"


class LoginError(ValueError):
    pass


def validate_url(url: str, *, handoff: bool = False) -> str:
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname != "account.battlenet.com.cn"
            or parsed.username or parsed.password or parsed.port not in (None, 443)
            or parsed.fragment):
        raise LoginError("只接受官方战网 HTTPS 登录地址")
    if handoff and parsed.path != "/login/flow/app":
        raise LoginError("尚未到达官方登录交接页面")
    return url


@dataclass
class LoginAttempt:
    web_url: str
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    state: bytes = field(default_factory=lambda: str(uuid.uuid4()).upper().encode())
    expires_at: float = field(default_factory=lambda: time.time() + 240)
    _consumed: bool = field(default=False, init=False, repr=False)

    def __post_init__(self):
        validate_url(self.web_url)

    @property
    def path(self) -> str:
        return "/login-callback/" + self.request_id

    def check(self) -> None:
        if time.time() >= self.expires_at:
            raise LoginError("登录请求已过期，请在插件中重新发起")

    def request(self) -> dict:
        self.check()
        return {"format": FORMAT, "web_url": self.web_url, "request_id": self.request_id,
                "state": base64.b64encode(self.state).decode(), "expires_at": self.expires_at}

    @classmethod
    def from_request(cls, data: dict) -> LoginAttempt:
        try:
            if data["format"] != FORMAT or not re.fullmatch(r"[a-f0-9]{32}", data["request_id"]):
                raise LoginError("登录请求格式错误")
            state = base64.b64decode(data["state"], validate=True)
            if not 16 <= len(state) <= 128:
                raise LoginError("无效的 state")
            attempt = cls(data["web_url"], data["request_id"], state, float(data["expires_at"]))
            attempt.check()
            if not math.isfinite(attempt.expires_at) or attempt.expires_at > time.time() + 300:
                raise LoginError("登录请求有效期异常")
            return attempt
        except (KeyError, ValueError, TypeError) as exc:
            raise LoginError("无效或过期的登录请求") from exc

    def handoff_url(self, url: str, port: int) -> str:
        self.check()
        validate_url(url, handoff=True)
        query = parse_qs(urlsplit(url).query, keep_blank_values=True)
        refs = query.get("ref", [])
        if len(refs) != 1:
            raise LoginError("交接 ref 缺失或重复")
        ref = urlsplit(refs[0])
        if (ref.scheme != "https" or ref.hostname != "oauth.g.mkey.163.com"
                or ref.port not in (None, 443) or ref.username or ref.password or ref.fragment):
            raise LoginError("交接 ref 不是预期的网易官方地址")
        if not 1 <= port <= 65535:
            raise LoginError("无效回调端口")
        return ORIGIN + "/login/flow/start?" + urlencode({
            "ref": refs[0], "return": f"http://127.0.0.1:{port}{self.path}",
            "state": base64.b64encode(self.state).decode(), "flow": "login", "secure": "true"})

    def validate_callback(self, path: str, body: bytes) -> str:
        self.check()
        if path != self.path or len(body) > 65536:
            raise LoginError("回调路径或长度错误")
        try:
            raw = base64.b64decode(body, validate=True)
            if len(raw) < 33 or raw[0] != 1 or (len(raw) - 17) % 16:
                raise LoginError("回调密文格式错误")
            decryptor = Cipher(algorithms.AES(hashlib.sha256(self.state).digest()), modes.CBC(raw[1:17])).decryptor()
            padded = decryptor.update(raw[17:]) + decryptor.finalize()
            unpadder = padding.PKCS7(128).unpadder()
            result = Message(unpadder.update(padded) + unpadder.finalize())
            if not hmac.compare_digest(result.bytes(2), self.state):
                raise LoginError("登录 state 不匹配")
            if result.string(1) != "login" or result.integer(4) != 1:
                raise LoginError("官方未返回成功的登录结果")
            values = {}
            for pair in result.messages(3):
                name, value = pair.string(1), pair.string(2)
                if not name or name in values:
                    raise LoginError("重复或无效的登录结果字段")
                values[name] = value
            ticket = values.get("ST", "")
            if not ticket or len(ticket.encode()) > 8192:
                raise LoginError("登录结果没有有效 ST")
            return ticket
        except (ValueError, ProtocolError) as exc:
            if isinstance(exc, LoginError):
                raise
            raise LoginError("无法校验官方登录回调") from exc

    def result(self, body: bytes) -> dict:
        self.validate_callback(self.path, body)
        return {"format": FORMAT, "request_id": self.request_id,
                "callback": body.decode("ascii"), "expires_at": self.expires_at}

    def consume(self, payload: str | dict) -> str:
        if self._consumed:
            raise LoginError("此登录请求已经提交，请勿重复导入")
        try:
            data = json.loads(payload) if isinstance(payload, str) else payload
            if not isinstance(data, dict):
                raise LoginError("登录结果必须是 JSON 对象")
            if data.get("format") != FORMAT or data.get("request_id") != self.request_id:
                raise LoginError("登录结果不属于当前请求")
            ticket = self.validate_callback(self.path, data["callback"].encode("ascii"))
            self._consumed = True
            return ticket
        except (KeyError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
            raise LoginError("登录结果格式错误") from exc


def handoff_path(url: str) -> bool:
    parts = urlsplit(url)
    return parts.hostname == "account.battlenet.com.cn" and parts.path == "/login/flow/app"


def redact_url(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, "", ""))
