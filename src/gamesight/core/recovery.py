"""游戏中途没了以后接着跑：约定的错误类型。"""

from __future__ import annotations

from typing import Any

KINDS = ("gone", "window", "title", "left")


class GameInterrupted(RuntimeError):
    """游戏中途没了，或退出了正在做的事；重新启动登录后可以接着跑。

    kind：gone 进程没了；window 进程还在但窗口没了；title 退回了标题；
    left 游戏还在，只是不在刚才做的事情里了。
    """

    def __init__(self, reason: str, *, kind: str = "left") -> None:
        if kind not in KINDS:
            raise ValueError(f"kind 只能是 {'、'.join(KINDS)}")
        super().__init__(reason)
        self.reason = reason
        self.kind = kind


DEFAULT_LIMIT = 3
MAX_LIMIT = 10


def normalize_recover(raw: Any) -> dict[str, Any]:
    """任务里的 recover 声明：``{"enabled": true, "limit": 3, "enter": "脚本 id"}``；没写就是关。

    enter：重新登录后先跑它，回到中断前所在的玩法，再从中断的脚本接着跑。
    """
    if raw in (None, "", {}):
        return {}
    if not isinstance(raw, dict):
        raise ValueError('recover 要写成 {"enabled": true, "limit": 3, "enter": "脚本 id"}')
    limit = raw.get("limit", DEFAULT_LIMIT)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"recover 的 limit 要填 1 到 {MAX_LIMIT} 的整数，收到的是 {limit!r}")
    return {"enabled": raw.get("enabled") is True, "limit": limit, "enter": str(raw.get("enter") or "").strip()}
