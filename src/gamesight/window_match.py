"""判断一个窗口是不是要找的那个程序的窗口。"""

from __future__ import annotations


def window_matches(
    exe_name: str | None,
    title: str,
    *,
    process_name: str = "",
    window_title: str = "",
) -> bool:
    """给了进程名就按进程名精确比对；读不到窗口所属进程，或没给进程名时，才看标题。

    前缀匹配会让 ``games.exe`` 认到 ``gamesperf.exe``；标题优先会把标题里带游戏名的
    浏览器标签页当成游戏窗口。
    """

    wanted = process_name.strip().lower().removesuffix(".exe")
    if wanted and exe_name:
        return exe_name.strip().lower().removesuffix(".exe") == wanted
    pattern = window_title.strip().lower()
    return bool(pattern) and pattern in title.lower()
