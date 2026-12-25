# 崩坏：星穹铁道（starrail）交互知识卡

## 1. 常用快捷键（实测均兼容 `press_scan_codes` 与 `press_chord`）
- `F4`：打开 / 关闭「星际和平指南」（**注意：`F1` 打开的是「旅情事记/活动」，不是指南！**）。推荐：`retry_until(scan_code=F4, until_text="星际和平指南", max_attempts=3, interval_seconds=1.5)`。
- `Esc`：关闭弹窗、退出「导航/地图」界面，或打开手机菜单（在「导航」等地图界面直接按 `F4` 无效，必须先按 `Esc` 回到大世界）。
- `Alt`：按住呼出鼠标指针。

## 2. 「星际和平指南」内部导航与已验证 `region`
- 打开指南默认停在第 1 个图标 Tab「每日实训」；**「拟造花萼（金）」在第 2 个纯图形 Tab「生存索引」里**，需用 `asset://guide_survival_tab` 切换过去（当已停在生存索引页时该图标变白，`if_not_text(text="生存索引", then_script="starrail_helper_survival_tab")` 可幂等跳过）。
- 「进入」按钮（拟造花萼（金）右侧列表）：`find_text(text="进入", nth=1, action=click, timeout_seconds=5)`
- 「挑战」按钮（副本详情右下角）：`find_text(text="挑战", region="0.62 0.85 0.36 0.14", action=click, timeout_seconds=10)`
- 「开始挑战」按钮（编队界面右下角）：`find_text(text="开始挑战", region="0.75 0.85 0.25 0.15", action=click, timeout_seconds=10)`
- 「退出关卡」按钮（结算界面左下偏中）：`find_text(text="退出关卡", region="0.28 0.84 0.18 0.12", action=click, timeout_seconds=90)`

## 3. 脚本衔接与裁图规范
- 不要盲写多次 `Esc` 开关菜单；确保在主世界或用 `if_not_text(text="星际和平指南", then_script="starrail_helper_open_menu")` 安全进入指南。
- 裁纯图形按钮图标时，优先使用 `detect_ui_objects` + `pick_ui_object` 精确贴边切图。

## 4. 货币战争
- 任务「星铁-货币战争」依次启动、进入、打、领奖；只想接着打没打完的一局就跑脚本「打货币战争」，它会从当前画面接着来。
- 决策和读画面由 `auto_chess` 步骤完成，数据在 `autochess/`，规则来源和校准方法见 `autochess/RULES.md`。
- 启动时用参数选模式：`start_run(params={"mode": "standard"})` 是默认的标准博弈，影响职级、能晋级（包括晋升赛）；`"overclock"` 是超频博弈，更快，不影响职级也不能晋级。`difficulty` 只对超频有效，不填打已解锁的最高难度。
- 选了哪种就只打哪种，进不去会停下说明，不会换成另一种；协助时也不要替用户换模式，不要点「结束并结算」放弃没打完的对局。
- 停下来说「还没校准」时不要反复重试，要先抓图校准；停在花星琼的界面时交给用户处理。
