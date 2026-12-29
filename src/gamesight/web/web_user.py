"""认出「网页上的用户」：浏览器带着用口令换来的 cookie。

口令随机生成，存在本机的 config/local/web_key.json，不写日志。启动时自动打开的浏览器用一次性的码进来，
别的浏览器用启动窗口里的链接，或者在页面上粘贴口令。没有口令的请求绝不发 cookie：agent 的浏览器也能打开这个地址。
"""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path
import re
import secrets
import threading
import time

from fastapi import Response

from gamesight.storage import app_paths, read_json, write_json

COOKIE = "gamesight_web"
_COOKIE_SECONDS = 400 * 86400  # 浏览器最多给这么久；每次打开网页都会续
_CODE_SECONDS = 300.0
_KEY = re.compile(r"[\w-]{32,128}", re.ASCII)


class WebKey:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or app_paths.config_dir / "web_key.json"
        self.fresh = False  # 口令是这次刚生成的：还没有哪个浏览器进来过
        self._lock = threading.Lock()
        self._key = ""
        self._codes: dict[str, float] = {}

    def __repr__(self) -> str:
        return "WebKey()"

    @property
    def key(self) -> str:
        with self._lock:
            if not self._key:
                raw = read_json(self.path, {})
                kept = raw.get("key") if isinstance(raw, dict) else None
                if isinstance(kept, str) and _KEY.fullmatch(kept):
                    self._key = kept
                else:
                    self._key, self.fresh = secrets.token_urlsafe(32), True
                    write_json(self.path, {"key": self._key})
            return self._key

    @property
    def cookie(self) -> str:
        return hmac.new(self.key.encode(), b"gamesight web cookie", hashlib.sha256).hexdigest()

    def once(self) -> str:
        """给自动打开的浏览器的码，用一次就作废。它会出现在浏览器的命令行和历史里，所以不直接用口令。"""
        code = secrets.token_urlsafe(32)
        with self._lock:
            self._codes[code] = time.monotonic() + _CODE_SECONDS
        return code

    def opens(self, given: str) -> bool:
        """给的是口令、还没用过的码，或者整条带口令的链接。"""
        text = given.strip().rpartition("key=")[2].encode("utf-8", "replace")
        if hmac.compare_digest(text, self.key.encode()):
            return True
        with self._lock:
            code = next((item for item in self._codes if hmac.compare_digest(text, item.encode())), None)
            return code is not None and self._codes.pop(code) > time.monotonic()

    def carried(self, scope: dict) -> bool:
        """这个请求带没带对的 cookie。"""
        name, right = COOKIE.encode(), self.cookie.encode()
        pairs = (part.strip().partition(b"=") for key, value in scope["headers"] if key.lower() == b"cookie" for part in value.split(b";"))
        return any(key == name and hmac.compare_digest(value, right) for key, _, value in pairs)

    def give(self, response: Response) -> None:
        response.set_cookie(COOKIE, self.cookie, max_age=_COOKIE_SECONDS, path="/api", httponly=True, samesite="strict")
        response.headers["Cache-Control"] = "no-store"


web_key = WebKey()
