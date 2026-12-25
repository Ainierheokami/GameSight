"""游戏中途没了以后接着跑：约定的错误类型。"""

from __future__ import annotations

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
