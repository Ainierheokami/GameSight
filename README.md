# GameSight

个人维护的多游戏视觉自动化工具箱。项目以 Python 为主，按“通用能力”和“游戏适配”分层：游戏 UI 更新时，只改对应游戏的素材、流程或配置，不改核心模块。

## 目录

```text
src/gamesight/  程序核心代码
config/local/   本机设置和游戏安装绑定（不提交）
workspace/      游戏定义、素材、脚本和任务；可独立建立 Git 仓库
var/            日志、捕获、缓存、备份和临时文件（不提交）
tests/          不依赖实际游戏窗口的单元测试
```

## 原则

- `core` 不得包含游戏名称、坐标或图片素材。
- 游戏专用素材、脚本和任务只放在 `workspace/games/<game>/`。
- 本机 EXE 路径等安装信息只放在 `config/local/installations.json`，不得写入工作区。
- 脚本通过 `asset://<素材ID>` 引用图片，不保存磁盘路径。
- 复杂判断可写 Python；可调参数应留在配置或游戏模块中。
- 不提交账号、密码、令牌、截图录像等个人数据。

## 快速开始

Python 环境和依赖由 [uv](https://docs.astral.sh/uv/) 管理，Python 3.12 也由 uv 自动下载：

```powershell
cd D:\autogame\GameSight
uv sync            # 按 pyproject.toml + uv.lock 建好 .venv（含 dev 依赖）
uv run gamesight
uv run pytest
```

依赖写在 `pyproject.toml`，版本锁在 `uv.lock`，增删用 `uv add` / `uv remove`。`start_webui.bat` 启动前会自动 `uv sync`。
`[tool.uv] override-dependencies` 屏蔽了 rapidocr 声明的 `opencv-python-headless`：它和 `opencv-python` 共用 `cv2` 目录，装上会互相覆盖。
升级 OpenCV、numpy 这类带二进制的包前先停掉 WebUI 和 MCP，否则 Windows 上文件被占用会同步失败。

当前初始化版本不会控制任何游戏；它只提供可扩展的项目边界和最小自检命令。

## 自动化基础能力

- `capture_screen()`：按绝对桌面像素捕获全屏或指定区域。
- `TemplateMatcher.locate()`：使用 OpenCV 模板匹配返回命中位置和置信度。
- `LogOverlay`：Windows 上附着目标窗口客户区的置顶、半透明、点击穿透 HUD；将 `OverlayLogHandler` 加入 Python logger 后即可显示。

## 分辨率变化与找图缩放

模板是在某个画面分辨率下裁的，游戏窗口一换大小，原尺寸匹配就会失效。GameSight 从两头处理：

- **锁定窗口大小**（游戏档案「锁定窗口大小」，如 `1920x1080`，存在本机 `installations.json`）：启动游戏、绑定窗口和每次跑脚本前，都把窗口内容区调回这个尺寸；游戏自己改回去会再调一次，调不动（全屏 / 无边框全屏）会在日志里说明。Unity 游戏也可以在启动参数里加 `-screen-width 1920 -screen-height 1080 -screen-fullscreen 0`。
- **按分辨率缩放找图**：从捕获画面裁的素材会在 `assets/index.json` 记下 `source_size`（裁剪时的画面分辨率）和 `source_rect`。找图时先按「当前帧 / 裁剪时」的高度比、宽度比换算缩放直接匹配；对不上再做一次多尺度搜索（低分辨率灰度粗搜 + 原图局部细化），找到的缩放按模板和帧尺寸记住，下一帧直接用。旧素材没记录来源分辨率时，可在游戏档案填「素材参考分辨率」（写进 `game.json`），否则自动多尺度搜索。
- 步骤参数 `scale=auto|off|wide`（`find_template` / `if_template` / `while_template`）：默认 `auto`；`off` 只按原尺寸找；`wide` 每次都允许全尺度搜索。
- 相似度始终是原图彩色 `TM_CCOEFF_NORMED`，阈值含义不变；放大的画面是缩小帧去匹配原模板，不会把模板放大糊掉。

## 找文字（OCR）

按钮上有字时，用 `find_text` 比找图更稳：不需要素材，也不受分辨率、背景和配色变化影响。引擎是 RapidOCR（PaddleOCR 模型，onnxruntime 推理），第一次用到时才加载，之后在进程里共享。

```text
find_text(text="领取|Claim", region="0.55 0.7 0.45 0.3", timeout_seconds=10, on_failure="skip_script")
if_text(text="今日已领取", then_script="starrail_script_06")
```

- `text`：要找的字，`|` 分隔多个候选；`match=contains|exact|regex`，比较时忽略空格、全半角和大小写。
- 只点匹配到的那几个字：「每日任务 领取奖励」里找「领取」，点的是「领取」两个字，不是整行中间。
- `region`：画面比例 `x y 宽 高`（0~1，空格分隔），只认这一块，快很多，也不随分辨率变化。
- `nth`：同一段字出现多次时取第几个（从上到下、从左到右）。
- 语言：默认模型一次认中文（简繁）、英文、日文；游戏档案的「OCR 语言」可切到韩文、拉丁字母、西里尔、阿拉伯、泰文等，对应模型第一次使用时自动下载。
- MCP `read_screen_text` 列出画面上认出的所有文字和位置（可传 `text` 看能不能找到、会点在哪）。
- 找不到时日志会列出画面上实际认出的文字，方便判断是没到这个界面还是字写错了。

## 游戏窗口 HUD

HUD 以窗口句柄（HWND）为目标，随游戏窗口移动和缩放，不会拦截鼠标或抢走游戏焦点。先从 Web API 的 `/api/capture/sources` 或 MCP 的 `list_capture_sources` 取得游戏窗口的 `hwnd`，然后启动：

```powershell
gamesight-overlay --hwnd 123456
```

它会将状态和 `var/logs/mcp-input.jsonl` 中的 MCP 键鼠操作显示在游戏客户端区域左上角。也可通过 `POST /api/overlay/attach/{source_id}` 附着已发现的窗口源；只支持窗口化或无边框窗口化游戏，独占全屏通常不会让普通桌面 HUD 显示在上方。

真正覆盖独占全屏的 Steam 式 OSD 必须在游戏进程内挂接 DirectX/OpenGL/Vulkan 的呈现过程。它和外置 HUD 是不同的高风险能力（也可能触发游戏反作弊），因此不会默认启用或注入；当前稳定路径是无边框窗口化 + 外置 HUD。

OSD 目标只能由用户填写并写入 `config/local/osd.json`（该文件不提交）。每一项需明确进程名、图形后端与是否启用；可参考 [osd.example.json](config/defaults/osd.example.json)。本地 API 提供 `GET/PUT /api/osd/targets` 供 WebUI 保存这份白名单。

## 通用窗口快捷操作

无需模拟鼠标拖拽。`gamesight-window` 会按窗口边框与客户区的实际差值，精确调整前台窗口的内容分辨率，并保持窗口中心位置：

```powershell
# 一次性设为 1920x1080 客户区
gamesight-window --resize 1920x1080

# 保留当前宽度，改为 16:9
gamesight-window --aspect 16:9

# 常驻全局快捷键（pynput 格式）
gamesight-window --bind '<ctrl>+<alt>+1=1920x1080' --bind '<ctrl>+<alt>+2=16:9'
```

同一能力也暴露为 MCP 的 `resize_foreground_window` 与 `set_foreground_window_aspect`，供智能体在任务中按需调用。

## 本地 Web 控制台

推荐直接双击仓库根目录的 `start_webui.bat`。启动器会先检查权限；如果当前不是管理员权限，会自动弹出一次 Windows UAC 请求并以管理员身份重新启动，从而能够向同样以管理员权限运行的游戏发送键鼠输入。取消 UAC 时不会继续启动服务。

```powershell
gamesight-web
```

直接运行 `gamesight-web` 会继承当前终端的权限级别；仅在不需要控制管理员权限程序时使用。启动后打开 [http://127.0.0.1:8787](http://127.0.0.1:8787)，服务只绑定本机回环地址。

网页凭口令认出是你本人。`start_webui.bat` 自动打开的网页已经带着口令，不用输；从旧版更新上来后第一次重启，也会自动打开一次。以后同一个浏览器直接输地址就能进。换别的浏览器时，打开启动窗口里带口令的链接，或者在页面上粘贴口令。口令存在 `config/local/web_key.json`，不进 git、不写日志；删掉这个文件再重启就换一个新的，所有浏览器都要重新进。还没填 Foxran 令牌时，不带口令也能用网页，只是看不到、改不了远程画面的设置。

GameSight 只操作在 WebUI 游戏设置里添加过的游戏（含档案里的「启动器进程」），脚本、MCP 和网页接口共用 `core/managed.py` 里的同一套核对：

- 只能启动档案里配置的程序、参数和工作目录；别的进程不能关闭、绑定、移动，也不提供画面。
- 键鼠发出前会确认最前面的窗口是游戏、鼠标落在游戏窗口上；焦点被抢走时先切回游戏，切不回就报错。
- 智能体看不到其他窗口的标题和画面；抓不到游戏画面时不会改截桌面。
- 接口只接受本机程序和 WebUI 自己的页面：其他网站发来的请求，以及 Docker / WSL 转发来的连接一律返回 403。

## MCP 智能体接入

运行 `gamesight-mcp` 可启动标准 MCP stdio Server。工具面提供工作区脚本编辑、脚本校验、执行观测和应用窗口捕获绑定能力，键鼠注入仍由 GameSight 执行器内部处理：

- `list_runnables`：列出工作区中可执行的脚本与任务（id、名称、步骤数、启用状态）。
- `step_reference`：步骤表达式写法、参数、失败策略和示例，agent 写脚本前先看。
- `inspect_script` / `validate_script`：读取脚本步骤和 revision；校验已存脚本或草稿。
- `update_script` / `create_script`：校验通过后改写或新建脚本，改写前自动备份。
- `update_task`：整体替换任务里按顺序执行的脚本（可保留但禁用），改前备份。
- `list_script_revisions` / `rollback_script`：列出和恢复 agent 留下的备份。
- `start_run` / `stop_run`：按 id 启动或停止脚本、任务；已有执行在跑时拒绝重复启动。默认 `assist=true`，步骤失败会先求助，见「步骤失败时求助」。
- `launch_game` / `close_game`：启动游戏并绑定窗口；关闭游戏和为它打开的启动器，同时撤掉虚拟屏。
- `get_run_result`：查询运行进度或结果，最多等 40 秒。结束后 `outcome` 区分 succeeded / partial（有脚本中途跳过）/ failed / cancelled，`scripts[]` 是每个脚本的结局和原因，`issues[]` 是警告和错误原文，失败现场截图作为 MCP 图片附上；`report` 是运行报告的精简版。
- `assist_act` / `assist_finish`：脚本求助时操作一下游戏，再告诉它重试、继续、跳过还是中断。
- `list_runs`：以前的运行报告，可附最近几天的合计。
- `get_logs` / `list_log_archives`：按日期、等级、分类、关键词查结构化日志；内嵌截图会省略，长文本截断。
- `list_capture_sources` / `get_capture_status` / `auto_bind_capture`：查看和绑定游戏窗口捕获源。
- `capture_snapshot`：返回当前画面（原始分辨率帧，叠加原始像素坐标网格）；可传区域只看并放大一块。
- `test_template`：用当前画面测试模板匹配（只识别不点击），返回相似度、命中框、结论和标注图。
- `list_assets` / `get_asset_image` / `crop_asset` / `capture_crop_asset`：查看模板，从模板或当前原始帧裁出新素材。

agent 修脚本的循环：`get_run_result` 找到跳过/失败的步骤和最高相似度 → `capture_snapshot` 看画面 → `capture_crop_asset` 重裁模板 → `test_template` 验证 → `update_script` 写回 → `start_run` 单跑这个脚本验证。键鼠平时只通过脚本执行；只有脚本停下来求助时，`assist_act` 才能直接操作。

启动/停止动作会写入 `var/logs/mcp-input.jsonl` 审计日志。结果产物保存在 `var/runs/<run_id>/`，由 MCP 进程内嵌的 HTTP 服务对外提供，该服务**只绑定本机回环地址 `127.0.0.1` 并使用随机端口**，链接里带随机串，且仅允许访问白名单文件名，无法遍历其他路径，也不会暴露到局域网或公网。

WebUI 的「预览」页左边放游戏画面，右边滚动实时日志，下面列出所有游戏，点一下就切换。看画面用单独的抓图会话，不会改动脚本正在用的捕获源；没人看时约 10 秒后自动停止抓图。

WebUI 按「游戏 → 任务 → 脚本 → 步骤」组织：游戏是要管的程序，任务按顺序跑几个脚本，脚本是一串步骤，画面规则（`screens.json`）和素材给脚本认路。「概览」每个游戏一张卡，能一键运行常用任务；「运行记录」看每次的结果、用时和数据；脚本页写明谁在用它、它又用了什么，素材下面写着被哪些脚本用。脚本卡住求助时，右下角会弹出处理卡片；「设置」里能调安静模式，单次运行在「选项…」里关。

`ensure_screen(screen="画面 id")` 从任意界面走到指定画面：每走一步都重新认画面，`screens.json` 里写了 `go`（从这里能直接去哪、要做哪几步）就走最短的路，没有路就按 `leave` 退一步再找，大世界是公共起点。同一条路走 3 次没到就换路；失败时写明走过哪些画面、卡在哪一步，并附截图。`screen` 用 `|` 隔开可以写几个，到任意一个就算到。二次确认框只取消；战斗中等它打完；会丢进度的页面停下说明。`"calibrated": false` 的画面还没在真机上核对过，只用 Esc 退出，不点按钮。任务和脚本的「跑完回到」（`finish_at`）、预览页的「回到这里」（`POST /api/games/{id}/goto`）都走这一套。

任务可以打开「游戏中途断了，自动重新登录接着跑」，写在任务的 `recover` 里：`{"enabled": true, "limit": 3, "enter": "进入玩法的脚本 id"}`，默认关。游戏闪退、退回标题时，重新跑启动脚本，再跑 `enter`，然后从断掉的那个脚本接着跑；次数和原因记在运行记录里。只有退出码说明是崩溃才算闪退；正常退出、手动关掉、点了停止、分不清怎么没的，都不重新打开。十分钟内第二次退回标题也停下，免得和别处的登录互相顶号。

WebUI 的“启动游戏”接口会在启动进程后按游戏档案中的进程名等待主窗口，并自动选择捕获源、聚焦窗口和附着 HUD。要先过启动器的游戏，在游戏档案选「启动脚本」（写进 `game.json`），WebUI 启动和 MCP `launch_game` 都改跑这个脚本；档案里填了「启动器进程」，关闭游戏时会一起关掉；脚本里用 `launch_process(skip_if_running=true, then_script="点开始游戏的脚本")`，游戏已在运行时不会碰启动器。用虚拟屏的游戏，脚本跑完、失败或停止后会解除锁鼠并把焦点还给主屏；串流重连或游戏卡死时也会。游戏还在启动时，等窗口用 `wait_window(..., foreground=false)`，只绑定画面、不抢焦点；游戏窗口连续 90 秒未响应，找字找图的步骤会直接报卡死。脚本中的 `launch_process(...)` 也会默认等待目标窗口并完成同样的绑定，可使用 `auto_bind=false` 关闭这一步。启动脚本（和它依次调用的脚本）也就是“启动阶段”：任务或启动脚本跑到这里时游戏窗口 90 秒没有响应，会自动关掉游戏、从打开游戏那一步重来一次；再卡死，或者进了游戏以后才卡死，就停下报告，结果里写明怎么关、怎么接着跑。

### 安静模式

默认开启：游戏一直放在虚拟屏里，看画面不需要焦点，只有要发键鼠时才把焦点借给游戏一小会儿，发完马上切回你原来的窗口、把鼠标放回原处并解除锁鼠。

- 你最近 8 秒动过键鼠（包括用串流远程操作）、正按着键、前台是全屏程序或电脑锁屏时，脚本先等着。分不清是谁在操作时，算你在用。
- 脚本操作途中你一动，它会松开自己按着的键并让出焦点，等你停手后把这一步重做；长按、打字、转视角接着做剩下的。
- 等满 600 秒仍没轮到，这次运行按失败处理，不会强抢焦点。等待的时间不算进战斗和找画面的限时。
- 战斗这类连续输入开始前要求你停手更久（2.5 倍），打的时候一直占着焦点；你动了键鼠同样会让出，但这场战斗可能因此失误。
- 需要虚拟显示器驱动。没有可用的虚拟屏时会拒绝启动并说明原因，不会退回主屏，也不会占用你的第二块真实显示器。

设置存在本机的 `config/local/quiet.json`，用 `GET/PUT /api/settings/quiet` 读写：`enabled`、`idle_seconds`、`max_wait_seconds`、`restore_mouse`，只传要改的项即可。只想这一次直接在前台跑，启动脚本或任务时在请求里带 `{"quiet": false}`。运行状态里的 `quiet` 会写明是不是在等你停手、为什么、累计等了多久；运行报告的 `waits.user_seconds` 是同一个等待时间。

手柄操作识别不到，用手柄玩窗口化游戏时请先关掉安静模式或别启动脚本。

写新的自动化时，发键鼠都放在 `with runner.input_session("tap"):` 里，一整段不能断开的连续输入用 `"burst"`。

### 远程画面

能把 Foxran 远程协助里对方电脑的画面当成画面来源。先在 Foxran 的远程协助设置里打开本机画面接口、复制令牌，再到「设置 → 远程画面」启用、填好令牌并点「测试连接」。之后「进程」页会列出带「远程」标记的来源。

- 选来源时才向对方要画面，对方可能要点同意。网络断了会自己接着取图；对方拒绝、停止或协助结束后不会自己再要，要看就点「重新要画面」。
- 对方没同意操作时只能看：截图、找图、认字、等画面能用（`find_text`、`find_template`、`find_any` 要写 `action=none`）。点击、按键、切窗口、启停游戏的步骤和接口一律拒绝，不会落到本机的窗口上。判断集中在 `core/view_only.py`，新加的步骤没有归类就当成会操作。
- 要让脚本操作对方的游戏，先在 Foxran 里勾上“也能操作对方选中的一个窗口”（默认关），再到这里选好那个游戏的窗口，点「申请操作」；聊天里有权的人也能让 agent 申请。对方每次都要亲手同意，而且只能动那一个窗口，由对方的程序把关；窗口的程序必须是「游戏」页添加过的，脚本也要是同一个游戏的。
- 操作时对方一动键鼠或点暂停就停手，等他停手后重做没做完的那一步。对方停止、窗口关了、协助结束都不会自动再申请。
- 游戏要对方自己先打开：启动、关闭游戏、移动窗口、HUD、打字、播放录制的宏对远程都不能用，要先启动游戏的任务会停在那一步，直接运行后面的脚本。`foreground_window`、`wait_window`、`bind_capture` 只确认画面在。清体力只认画面上读到的数，不写进本机的体力设置。
- 远程画面不存文件：错误截图、agent 截图不留档。只有一个例外：对方同意操作的那个游戏窗口，agent 能从上面裁小块界面图案当素材（宽高都不超过画面的 30%）。
- 对方电脑上开着、这里还没有的游戏，agent 能用 `add_remote_game` 登记，再给它写脚本，不用先到「游戏」页添加。进程名取自那个真开着的窗口，操作前对方照样要同意。这样登记的带「只在远程」标记：这台电脑上就算有同名程序，GameSight 也不碰；自己这台也要用，到「游戏」页取消标记。
- 从 Foxran 的聊天里用时，每次调用都带着是谁在用（MCP 请求的 `_meta` 里的 `foxran/caller`，只在内存里，不进日志和运行记录），WebUI 拿它问 Foxran 这个人能用什么，记 5 秒，问不到就当没有权限（还没填令牌的，按没说明是谁算）：
  - 远程电脑：给了“看”的能选来源、截图、认字；给了“操作”的还能申请操作窗口、跑脚本、处理求助。对方照样每次亲手同意。
  - 这台电脑上的游戏：只有 Foxran 里允许用这台电脑的人能看能跑；别人只能查有哪些脚本这类不带画面的内容。
  - 同一时间只对着一台电脑，先用着的人优先，停下或 5 分钟没动静才放开。跑到一半权限收回或协助结束，脚本会停下并写明原因。
  - 判断集中在 `web/agent_access.py`（放不放行）和 `web/desk.py`（谁在用）。新加的接口没归类就只给能用这台电脑的人。
- 没说明是谁在用的（别的 MCP 客户端、旧版 Foxran、直接打开 GameSight 地址的浏览器）：
  - 填了令牌以后，默认什么都不给用，只能查健康检查、版本和运行的文字状态。要让别的 MCP 客户端直接接 GameSight，到「设置 → 远程画面」关掉「必须说明是谁在用」；关掉后谁能连上，谁就能用这台电脑上的游戏。
  - 没填令牌，或者关掉了这一项：本机的游戏照旧能用；远程来源默认看不到，要在设置里另外允许；申请操作、在操作中的窗口上跑脚本、改远程画面的设置一直不行。对着远程跑的结果只给文字状态，不带画面和认出的字。
- 设置存在 `config/local/remote_source.json`，不进 git；地址只能是本机或局域网。

## 运行报告

每次运行（WebUI、MCP、定时启动都算）在 `var/runs/<run_id>/report.json` 留一份报告：结局和原因、用时、每个脚本的结果、数据、体力、等待时间、求助记录和一句总结。停止、出错、GameSight 重启也会收尾；进程被直接杀掉的，下次读列表时补记为失败。旧版本留下的运行没有报告，列表里不显示。

- 接口：`GET /api/runs?game_id=&limit=&before=`、`GET /api/runs/{run_id}`、`GET /api/runs/stats?game_id=&days=7`；MCP 用 `list_runs` 和 `get_run_result`。
- 脚本用 `report` 步骤记数据：直接写 `value`，或让它读画面。读不到只记一条警告，不影响脚本；`pattern` 里不能有逗号。

  ```text
  report(key="score", label="积分", text_region="0.6 0.1 0.3 0.1", pattern="积分(\d+)", unit="分")
  ```

- 体力的 `before` / `after` 只填画面上真的读到的数。`spent` 按打完的场次算（脚本用 `stamina_batch_done` 逐场记，或内置流程看到结算画面），不用前后相减，因为中途会自然恢复、也可能吃药；说不准时是 `null`。
- `waits` 分开记：`user_seconds` 是给用户让位，`assist_seconds` 是等协助，`paused_seconds` 是手动暂停。

## 步骤失败时求助

开了 `assist` 的运行（MCP 启动默认开，WebUI 启动默认关），原本会中断或跳过脚本的步骤失败时，脚本先停在原地等人处理，状态是 `needs_help`。也可以只给某一步写 `on_failure="ask_agent"`；`ask_agent|skip_script` 表示没人处理就跳过脚本。

- 每次最多等 180 秒（启动时可改），超时按步骤原来的失败策略继续；一次运行最多求助 5 次，一次求助最多 20 个动作。
- 处理完选一个：`retry` 重做这一步，`continue` 当这一步做完了往下走，`skip_script` 跳过任务里的当前脚本，`abort` 中断。用户也能在网页上选（`POST /api/execution/assist/{id}/finish`）。
- 子脚本和循环里失败时，由真正失败的那一步求助，外层不会重来。`retry_until`、`ensure_screen` 这类自己会反复尝试的步骤，整步失败才求助。
- 条件不成立、`on_failure="skip"`、体力不够、游戏卡死、步骤写错都不求助。
- 等待时随时能停止；停止会立刻松开按住的键。
- 付费、抽卡、账号设置这类画面，在游戏的 `screens.json` 里给对应条目加 `"forbidden": true`，求助时在这些画面上点击和按键一律拒绝；画面文字认不出来时也拒绝。

运行期间 MCP 返回的 `async_continuation` 带 `attention`：`false` 表示随时可能求助，查询别隔太久；`true` 表示正在等处理，`attention_id` 是这次求助的 id。没开求助的运行平时不带这个字段。

## 自动化工作区

默认工作区是仓库根目录的 `workspace/`。需要把脚本、任务和素材独立成另一个仓库时，可在 `config/local/app.json` 设置相对或绝对路径：

```json
{
  "workspace_path": "../GameSight-Automations"
}
```

也可以使用环境变量 `GAMESIGHT_WORKSPACE` 临时覆盖。V1 兼容导入器只用于旧版本升级；当前项目不再保留或读取旧目录作为活动数据源，迁移备份位于 `var/backups/storage-v1/`。

## 输入录制与回放

任务编辑器内置临时宏录制器，会记录键盘按下/抬起、鼠标移动/按键/滚轮，以及事件间的毫秒级时间间隔。录制内容只保存在当前进程内存中，重启 GameSight 后自动清空。

- `F8`：开始或停止录制。
- `F9`：按原始时间间隔播放最近一次录制。
- `F10`：中止正在播放的宏，并释放仍处于按下状态的按键和鼠标按钮。

全局输入监听只在用户主动开始录制后启用。使用 WebUI 按钮结束录制时，结束按钮自身产生的最后一次鼠标点击会被自动裁掉。

录制结束后，WebUI 会将键盘、鼠标移动、鼠标按键和滚轮自动导入当前任务的“执行步骤”，并将两次输入之间的间隔转换为独立的“延时”步骤。导入结果在保存前均可编辑；也可以使用“导入执行步骤”按钮重新从最近一次录制生成。若目标程序以管理员身份运行，GameSight 也需要以管理员身份运行才能接收其输入事件。

更新代码后只要重启 WebUI：`gamesight-mcp` 每 5 秒比对一次自己和 WebUI 的代码版本，不一样就等手头的调用（以及在它自己进程里跑的脚本）结束后退出，由 MCP 客户端重新拉起，换上新代码和新的工具参数。只改了代码、没重启 WebUI 时不会动，免得两边版本不一致。客户端要支持服务退出后重连。

示例 MCP 配置：

```json
{
  "mcpServers": {
    "gamesight": {
      "command": "D:\\autogame\\GameSight\\.venv\\Scripts\\gamesight-mcp.exe"
    }
  }
}
```
