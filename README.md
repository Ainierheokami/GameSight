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

需要 Python 3.11 或更高版本：

```powershell
cd D:\autogame\GameSight
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .[dev]
python -m gamesight
pytest
```

当前初始化版本不会控制任何游戏；它只提供可扩展的项目边界和最小自检命令。

## 自动化基础能力

- `capture_screen()`：按绝对桌面像素捕获全屏或指定区域。
- `TemplateMatcher.locate()`：使用 OpenCV 模板匹配返回命中位置和置信度。
- `LogOverlay`：Windows 上附着目标窗口客户区的置顶、半透明、点击穿透 HUD；将 `OverlayLogHandler` 加入 Python logger 后即可显示。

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

## MCP 智能体接入

运行 `gamesight-mcp` 可启动标准 MCP stdio Server。工具面提供工作区脚本编辑、脚本校验、执行观测和应用窗口捕获绑定能力，键鼠注入仍由 GameSight 执行器内部处理：

- `list_runnables`：列出工作区中可执行的脚本与任务（id、名称、步骤数、启用状态）。
- `inspect_script`：读取脚本步骤、内容版本和 agent 生成的备份列表。
- `validate_script`：校验脚本步骤表达式、步骤类型、子脚本引用和素材引用。
- `update_script`：在版本匹配并通过校验后更新脚本步骤，更新前自动生成备份。
- `list_script_revisions`：列出当前版本和可回滚版本。
- `rollback_script`：恢复指定的 agent 备份。
- `start_run`：按 id 启动一个已启用的脚本或任务；已有执行在跑时拒绝重复启动。
- `stop_run`：停止当前执行中的运行。
- `get_run_result`：查询某次运行（默认最近一次）的结果，支持等待至多 120 秒。运行结束后返回成功/失败摘要，以及 `result.json`、`report.log` 与现场截图的访问 URL。
- `get_logs`：按日期、日志等级、分类、关键词和 id 游标查询结构化日志，保留日期、时间、等级、分类、消息和 detail 字段。
- `list_log_archives`：列出可查询的历史日志日期。
- `list_capture_sources`：列出显示器和可见窗口捕获源。
- `get_capture_status`：查询当前捕获源和捕获设置。
- `auto_bind_capture`：按游戏档案、进程名或窗口标题等待并绑定应用窗口。
- `capture_snapshot`：获取当前捕获源的现场截图 URL 和 MCP 图片内容。
- `list_assets`：列出游戏模板图片、`asset://` 引用和预览地址。
- `get_asset_image`：读取模板图片元数据并直接返回 MCP 图片内容。
- `crop_asset`：裁剪已有模板并注册为新的游戏素材。
- `capture_crop_asset`：裁剪当前游戏截图并注册为新的游戏素材。

启动/停止动作会写入 `var/logs/mcp-input.jsonl` 审计日志。结果产物保存在 `var/runs/<run_id>/`，由 MCP 进程内嵌的 HTTP 服务对外提供，该服务**只绑定本机回环地址 `127.0.0.1` 并使用随机端口**，且仅允许访问白名单文件名，无法遍历其他路径，也不会暴露到局域网或公网。

WebUI 的“启动游戏”接口会在启动进程后按游戏档案中的进程名等待主窗口，并自动选择捕获源、聚焦窗口和附着 HUD。脚本中的 `launch_process(...)` 也会默认等待目标窗口并完成同样的绑定，可使用 `auto_bind=false` 关闭这一步。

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
