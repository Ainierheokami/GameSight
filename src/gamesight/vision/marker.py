"""游戏里的目标图标：目标在视野里就压在它身上，不在就贴着画面中间的一圈椭圆，指着它在哪边。"""

from __future__ import annotations

import math

# 椭圆的半宽、半高占画面的比例（1920x1080 的真实画面量的：557、308 像素）
RING = (0.29, 0.285)
HALF_VIEW = 0.15  # 画面一半宽，相当于转一整圈的多少


def bearing(x: float, y: float) -> tuple[bool, float]:
    """图标在画面的哪里（0~1）→（目标在不在视野里, 还要往右转一圈的几分之几；负数往左）。

    不在视野里时只说得准往哪边，转多少是估的：越靠正下方越在身后。转完要再看一次。
    """
    across, down = (x - 0.5) / RING[0], (y - 0.5) / RING[1]
    if math.hypot(across, down) < 0.93:
        return True, (x - 0.5) * 2 * HALF_VIEW
    from_below = math.degrees(math.atan2(abs(across), down))  # 0 是正下方，90 是正侧面
    share = 0.11 if from_below > 65 else 0.22 if from_below > 30 else 0.33
    return False, share if x >= 0.5 else -share
