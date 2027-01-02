
const generateCopyName = (baseName: string): string => {
  const trimmed = (baseName || "未命名").trim();
  const copyMatch = trimmed.match(/^(.*?)\s*\(副本(?:\s*(\d+))?\)$/);
  if (copyMatch) {
    const original = copyMatch[1];
    const num = copyMatch[2] ? parseInt(copyMatch[2], 10) + 1 : 2;
    return `${original} (副本 ${num})`;
  }
  return `${trimmed} (副本)`;
};

import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import "./App.css";
import LiveView, { LiveFrame } from "./LiveView";
import { RemoteBar, RemoteSettingsCard, RemoteSourceList } from "./RemoteSource";
import { isRemote, useSelectedSource } from "./remoteStatus";
import AssistCard, { type AssistStatus } from "./AssistCard";
import Overview from "./Overview";
import { GameHidden, QuietBlocked, QuietSettingsCard, QuietWaiting } from "./Quiet";
import { AssetUsage, ScreenRules, ScriptList, ScriptRelations, TaskList } from "./Relations";
import RunDialog, { type RunOptions, type RunRequest } from "./RunDialog";
import RunsView, { type RunsFocus } from "./RunsView";
import { HttpError, request, sendJson } from "./http";
import { SCRIPT_GROUPS, buildLinks, destinationsOf, scriptGroup, type ScreenRule } from "./relationGraph";
import { parseQuietInfo, type QuietStatus } from "./quietState";
import { useScreens } from "./useScreens";

type Health = { status: string; version: string };
type Game = {
  id: string;
  name: string;
  process_name: string;
  assets_dir: string;
  launch_path: string;
  launch_args: string;
  launch_cwd: string;
  launch_wait_seconds: number;
  reference_resolution: string;
  window_size: string;
  ocr_lang: string;
  virtual_display?: boolean;
  launch_script?: string;
  launcher_process?: string;
  stamina_sync_script?: string;
  stamina_exit_script?: string;
  remote_only?: boolean;
};
type ScriptParam = {
  name: string;
  type: "integer" | "number" | "text" | "boolean";
  description?: string;
  default?: string | number | boolean;
  min?: number | string;
  max?: number | string;
  choices?: Record<string, string> | string[];
  choices_from?: string;
};
type ApiScript = {
  params?: ScriptParam[];
  id: string;
  game_id: string;
  name: string;
  description: string;
  enabled: boolean;
  steps: string[];
  scope: "global" | "game";
  finish_at?: string;
};
type Step = { id: string; kind: string; params: Record<string, string> };
type Script = Omit<ApiScript, "steps"> & { steps: Step[] };

export type ToastItem = {
  id: string;
  type: "success" | "error" | "warn" | "info";
  title: string;
  description?: string;
};

type HotkeySettings = {
  enabled: boolean;
  pause_hotkey: string;
  pause_label: string;
  stop_hotkey: string;
  stop_label: string;
};


interface StepContextMenuState {
  visible: boolean;
  x: number;
  y: number;
  targetIndex: number;
  targetId: string;
}

type ManagedVddWindow = {
  hwnd: number;
  pid: number | null;
  process_name: string;
  device_name: string;
};
type VddMonitorInfo = {
  index: number;
  x: number;
  y: number;
  width: number;
  height: number;
  is_primary: boolean;
  device_name: string;
  adapter_name: string;
};
type VddStatus = {
  installed: boolean;
  driver_version: number | null;
  active_indices: number[];
  managed_windows?: ManagedVddWindow[];
  parsec_monitors?: VddMonitorInfo[];
  monitors: VddMonitorInfo[];
  driver_url?: string;
  releases_url?: string;
};
type LogArchive = {
  date: string;
  has_txt: boolean;
  has_jsonl: boolean;
  size_bytes: number;
  updated_at: number;
};
type AgentPrompt = {
  prompt_id: string;
  title: string;
  question: string;
  options: string[];
  multi_select: boolean;
  allow_custom: boolean;
  default_option?: string;
  game_id?: string;
  context?: string;
  timeout_seconds: number;
  remaining_seconds: number;
  created_at: string;
  state: "pending" | "answered" | "cancelled" | "expired";
  terminal: boolean;
  selected_options: string[];
  answer_text: string;
};
export type GameProcessEntry = {
  game_id: string;
  name: string;
  process_name: string;
  virtual_display_pref: boolean;
  running: boolean;
  remote_only?: boolean;
  /** 填的程序路径在不在；没填是 null，旧后端没有这一项 */
  installed?: boolean | null;
  pids: number[];
  memory_mb: number;
  windows: Source[];
  captured: boolean;
  on_virtual_display: boolean;
  virtual_device: string;
};

type PipelineStepItem = {
  script_id: string;
  enabled: boolean;
};

const normalizePipelineItem = (item: string | PipelineStepItem): PipelineStepItem => {
  if (typeof item === "string") {
    return { script_id: item, enabled: true };
  }
  return { script_id: item.script_id, enabled: item.enabled !== false };
};

type TaskRecover = { enabled?: boolean; limit?: number; enter?: string };
type ApiTask = {
  id: string;
  game_id: string;
  name: string;
  description: string;
  enabled: boolean;
  scripts: (string | PipelineStepItem)[];
  steps?: string[];
  scope: "global" | "game";
  finish_at?: string;
  recover?: TaskRecover;
};
type Task = ApiTask;

export type Source = {
  id: string;
  label: string;
  process_name?: string;
  hwnd?: number;
  bounds: { width: number; height: number };
  /** remote：远程协助里对方电脑的画面，只能看 */
  kind?: string;
  status?: string;
  live?: boolean;
  received_fps?: number;
  received_kbps?: number;
  stopped?: boolean;
  view?: { mode: "screen" | "window"; screen?: string; window?: string };
  /** 操作对方窗口的情况：state 空是没在操作，asking 等同意，ready 能操作 */
  control?: { state: string; paused: string; problem: string; game_id?: string; window?: string };
};
type Osd = {
  process_name: string;
  backend: string;
  enabled: boolean;
  label: string;
};
type OverlayStatus = { target_hwnd: number | null };
type CaptureStatus = { selected: Source | null; fps: number; gpu_accelerated: boolean };
type MacroStatus = {
  state: "idle" | "recording" | "playing";
  event_count: number;
  event_counts: { move: number; click: number; scroll: number; key: number };
  duration_ms: number;
  revision: number;
  hotkeys: { record: string; play: string; stop: string };
  error: string | null;
};
type MacroSteps = { revision: number; steps: string[] };
type Asset = {
  id?: string;
  name: string;
  path: string;
  relative_path: string;
  url: string;
  category?: "ui" | "character" | "hud";
  character_id?: string;
  character_name?: string;
  role?: string;
  variant?: string;
  tags?: string[];
  source_size?: string;
};
type CharacterCatalogEntry = {
  character_id: string;
  character_name: string;
  role: string;
  primary_asset_id: string;
  variants: string[];
  assets: Asset[];
};
type HudIndicatorSpec = {
  id: string;
  label: string;
  kind: "hsv_ratio" | "bar_fill" | "luma_threshold" | "template" | "ocr_text";
  region: string;
  color_preset: string;
  hsv_lower?: number[];
  hsv_upper?: number[];
  threshold: number;
  comparator: "gte" | "lte";
  pattern: string;
  check_interval_seconds: number;
  segments?: number;
};
type CombatTriggerRule = {
  id: string;
  name: string;
  indicator_id: string;
  when: "active" | "inactive";
  priority: number;
  cooldown_seconds: number;
  steps: string[];
  enabled: boolean;
  require_all?: string[];
  require_any?: string[];
  set_flags?: Record<string, number>;
  reset_flags?: string[];
};
type CombatSquadSlot = {
  slot: number;
  character_id: string;
  character_name: string;
  role: string;
  asset_id: string;
  skill_key: string;
  ultimate_key: string;
  combo_key: string;
  basic_attack_key: string;
  prefer_hold_ultimate: boolean;
  skill_name?: string;
  ultimate_name?: string;
  combo_name?: string;
};
type CombatProfile = {
  id: string;
  game_id: string;
  name: string;
  description: string;
  enabled: boolean;
  adapter: string;
  tempo: number;
  auto_identify_squad: boolean;
  squad_scan_region: string;
  squad: CombatSquadSlot[];
  opener_steps: string[];
  loop_steps: string[];
  indicators: HudIndicatorSpec[];
  triggers: CombatTriggerRule[];
  completion: {
    until_indicator_id: string;
    target_indicator_id: string;
    absent_confirmations: number;
    absent_seconds?: number;
    min_loops: number;
    max_loops: number;
    max_duration_seconds: number;
  };
};

type StaminaTargetOption = {
  id: string;
  label: string;
  category: string;
  entry_text: string;
  entry_nth: number;
  cost_per_unit: number;
  max_batch: number;
  script_id: string;
  region_hint: string;
  description: string;
};

type GameStaminaTelemetry = {
  game_id: string;
  stamina_name: string;
  max_stamina: number;
  recovery_minutes_per_point: number;
  selected_target_id: string;
  reserve_stamina: number;
  ocr_region: string;
  overflow_name?: string;
  overflow_max?: number;
  overflow_minutes_per_point?: number;
  overflow_ocr_region?: string;
  estimated_overflow?: number;
  overflow_known?: boolean;
  seconds_to_overflow_full?: number;
  target_options: StaminaTargetOption[];
  schedule_enabled: boolean;
  schedule_mode: "stamina_threshold" | "daily_time" | "hybrid";
  trigger_stamina: number;
  daily_time: string;
  task_id: string;
  quiet_hours: string;
  use_virtual_display: boolean;
  last_known_stamina: number;
  last_calibrated_at: number;
  cycle_anchor_at?: number;
  phase_locked?: boolean;
  last_synced_at?: number;
  last_prediction_error?: number | null;
  avg_abs_error?: number;
  sync_samples?: number;
  seconds_to_next_point?: number;
  offline_elapsed_seconds?: number;
  last_run_at: number;
  last_run_status: string;
  last_run_summary: string;
  estimated_stamina: number;
  seconds_to_full: number;
  full_at: number;
  seconds_to_trigger: number;
  trigger_at: number;
  next_run_at: number | null;
  seconds_to_next_run: number | null;
  in_quiet_hours: boolean;
};
type CombatAdapterInfo = {
  id: string;
  name: string;
  description: string;
  game_hints?: string[];
  default_indicators: HudIndicatorSpec[];
  default_squad: CombatSquadSlot[];
};
type CombatInspectResult = {
  frame_size: string;
  readings: Array<{
    id: string;
    label: string;
    kind: string;
    region: string;
    active: boolean;
    score: number;
    threshold: number;
    detail: string;
  }>;
  preview_data_url: string;
};
type HudSettings = {
  width: number;
  height: number;
  font_size: number;
  acrylic_opacity: number;
  background_opacity: number;
  blur_strength: number;
};
export type LogItem = {
  id: number;
  timestamp: string;
  level: "INFO" | "WARN" | "ERROR" | "DEBUG";
  category: "SYSTEM" | "SCRIPT" | "TASK" | "INPUT" | "MCP" | "CAPTURE";
  message: string;
  detail?: Record<string, any> | null;
};
type SystemGitInfo = {
  available: boolean;
  branch: string;
  commit: string;
  commit_subject: string;
  commit_time: string;
  dirty_count: number;
  remote_configured: boolean;
  remote_name: string;
  upstream: string;
  fetch_ok: boolean | null;
  fetch_error: string;
  ahead: number;
  behind: number;
  remote_commits: string[];
};
type SystemUpdateStatus = {
  version: string;
  boot_id: string;
  pid: number;
  started_at: number;
  uptime_seconds: number;
  elevated: boolean;
  managed_by_launcher: boolean;
  checked_at: number;
  fetch_remote: boolean;
  has_any_update: boolean;
  has_remote_update: boolean;
  needs_restart: boolean;
  backend_needs_restart: boolean;
  backend_changed_files: string[];
  frontend_exists: boolean;
  frontend_dist_exists: boolean;
  frontend_needs_rebuild: boolean;
  dist_updated_since_boot: boolean;
  npm_available: boolean;
  git: SystemGitInfo;
  summary: string;
};
type View = "概览" | "运行记录" | "预览" | "游戏" | "任务" | "脚本" | "进程" | "设置" | "日志";

const NAV_GROUPS: { label: string; views: View[] }[] = [
  { label: "日常使用", views: ["概览", "运行记录", "预览"] },
  { label: "编排", views: ["游戏", "任务", "脚本"] },
  { label: "系统", views: ["进程", "设置", "日志"] },
];
const VIEW_HINTS: Record<View, string> = {
  概览: "看每个游戏能不能跑、上次跑得怎么样，点一下就运行",
  运行记录: "每次运行的结果、用时和读到的数据",
  预览: "看游戏的实时画面和日志",
  游戏: "告诉 GameSight 管哪个程序，以及脚本认路用的画面和素材",
  任务: "把几个脚本排好顺序，一次跑完",
  脚本: "一串步骤，做完一件事；可以单独跑，也可以放进任务",
  进程: "选择要捕获的窗口，手动启动或关闭游戏",
  设置: "安静模式、虚拟屏、快捷键和更新",
  日志: "最细的过程记录，排查问题时看",
};

const api = async <T,>(url: string, init?: RequestInit) => {
  const r = await fetch(url, init);
  if (!r.ok) {
    const rawText = await r.text();
    let msg = rawText;
    try {
      const errJson = JSON.parse(rawText);
      msg = errJson.detail || (typeof errJson === "string" ? errJson : JSON.stringify(errJson));
    } catch {}
    throw Error(msg || `HTTP Error ${r.status}`);
  }
  return r.json() as Promise<T>;
};

const blankGame = (): Game => ({
  id: "",
  name: "",
  process_name: "",
  assets_dir: "",
  launch_path: "",
  launch_args: "",
  launch_cwd: "",
  launch_wait_seconds: 8,
  reference_resolution: "",
  window_size: "",
  ocr_lang: "",
  virtual_display: false,
  launch_script: "",
  launcher_process: "",
  stamina_sync_script: "",
  stamina_exit_script: "",
});

const blankScript = (): Script => ({
  id: "",
  game_id: "",
  name: "",
  description: "",
  enabled: true,
  scope: "game",
  steps: [],
});

const blankTask = (): Task => ({
  id: "",
  game_id: "",
  name: "",
  description: "",
  enabled: true,
  scope: "game",
  scripts: [],
  steps: [],
});

const stepTemplates = [
  // 窗口与流程控制
  {
    id: "foreground_window",
    category: "窗口与流程",
    hint: "🎯 聚焦前台窗口",
    fields: [["process_name", "进程名(可选)", "留空自动聚焦所属游戏主窗口"]],
  },
  {
    id: "wait_window",
    category: "窗口与流程",
    hint: "⏳ 等待窗口就绪",
    fields: [["process_name", "目标进程名", "留空自动等待所属游戏窗口就绪"], ["timeout_seconds", "超时秒数", "60 (留空为持续无限等待直至就绪)"], ["foreground", "是否切到前台", "true (游戏还在启动时填 false)"]],
  },
  {
    id: "sleep",
    category: "窗口与流程",
    hint: "⏱ 延时等待",
    fields: [["seconds", "等待秒数", "1.0 (留空默认1.0秒)"]],
  },
  {
    id: "launch_process",
    category: "窗口与流程",
    hint: "🚀 启动所属游戏 (用游戏设置里的程序，已运行时自动跳过)",
    fields: [
      ["skip_if_running", "已运行时跳过", "true"],
      ["then_script", "启动后执行脚本(可选)", "启动的是启动器时，选点「开始游戏」的脚本"],
    ],
  },
  {
    id: "check_process",
    category: "窗口与流程",
    hint: "🔍 检查进程运行状态",
    fields: [["process_name", "进程名(可选)", "留空自动检查所属游戏主进程"]],
  },
  {
    id: "kill_process",
    category: "窗口与流程",
    hint: "🛑 结束/关闭进程 (退出游戏)",
    fields: [
      ["process_name", "进程名(可选)", "留空自动关闭所属游戏进程"],
      ["force", "是否强制终止", "true"],
      ["tree", "结束进程树", "true"],
      ["wait_seconds", "关闭后等待(秒)", "2.0 (留空默认等待2.0秒)"],
    ],
  },
  {
    id: "close_window",
    category: "窗口与流程",
    hint: "🚪 关闭目标窗口 (WM_CLOSE)",
    fields: [["process_name", "进程名(可选)", "留空自动关闭所属游戏主窗口"]],
  },
  {
    id: "capture_and_verify",
    category: "窗口与流程",
    hint: "📸 画面校验记录点",
    fields: [["tag", "校验标签(可选)", "留空自动生成记录点标签"]],
  },

  // 叠加层与画面捕获
  {
    id: "attach_hud",
    category: "叠加层与捕获",
    hint: "🪟 附着 HUD 叠加层",
    fields: [["process_name", "目标进程名(可选)", "留空自动附着所属游戏窗口"]],
  },
  {
    id: "detach_hud",
    category: "叠加层与捕获",
    hint: "🚫 关闭 HUD 叠加层",
    fields: [],
  },
  {
    id: "bind_capture",
    category: "叠加层与捕获",
    hint: "📷 绑定游戏画面捕获源",
    fields: [["process_name", "目标进程名(可选)", "留空自动绑定所属游戏窗口"]],
  },

  // 键盘交互
  {
    id: "press_chord",
    category: "键盘交互",
    hint: "⌨️ 快捷键组合",
    fields: [["keys", "按键组合", "例如 Ctrl+L, Alt+F4, Enter"]],
  },
  {
    id: "type_text",
    category: "键盘交互",
    hint: "💬 输入文本内容",
    fields: [["text", "输入文本", "例如 https://www.baidu.com"]],
  },
  {
    id: "press_scan_codes",
    category: "键盘交互",
    hint: "🔘 敲击单个按键",
    fields: [["scan_code", "按键名或扫描码", "例如 Enter, Esc, Space, Tab"]],
  },
  {
    id: "input_key_down",
    category: "键盘交互",
    hint: "⬇️ 长按键盘按键",
    fields: [["scan_code", "按键名或扫描码", "例如 Shift, W, Ctrl"]],
  },
  {
    id: "input_key_up",
    category: "键盘交互",
    hint: "⬆️ 松开键盘按键",
    fields: [["scan_code", "按键名或扫描码", "例如 Shift, W, Ctrl"]],
  },

  // 鼠标交互
  {
    id: "click",
    category: "鼠标交互",
    hint: "🖱️ 鼠标点击坐标",
    fields: [["x", "X 坐标", "0 (留空默认为0)"], ["y", "Y 坐标", "0 (留空默认为0)"], ["button", "按键(left/right/middle)", "left"]],
  },
  {
    id: "input_move",
    category: "鼠标交互",
    hint: "📍 鼠标移动坐标",
    fields: [["x", "目标 X 坐标", "0 (留空默认为0)"], ["y", "目标 Y 坐标", "0 (留空默认为0)"]],
  },
  {
    id: "input_mouse_down",
    category: "鼠标交互",
    hint: "🔽 按住鼠标按键",
    fields: [["button", "鼠标按键(left/right/middle)", "left"]],
  },
  {
    id: "input_mouse_up",
    category: "鼠标交互",
    hint: "🔼 松开鼠标按键",
    fields: [["button", "鼠标按键(left/right/middle)", "left"]],
  },
  {
    id: "input_scroll",
    category: "鼠标交互",
    hint: "🔄 鼠标滚轮滚动",
    fields: [["dx", "水平滚动", "0 (留空默认不滚动)"], ["dy", "垂直滚动(正上负下)", "-1 (留空默认向下滚1格)"]],
  },

  // 图像识别与 OCR
  {
    id: "find_template",
    category: "图像与识别",
    hint: "🖼️ 图像素材匹配",
    fields: [
      ["path", "识别素材", "从游戏素材库选择图片路径"],
      ["confidence", "相似度阈值", "0.85 (留空默认0.85)"],
      ["action", "命中子动作", "click"],
      ["anchor", "目标对齐锚点", "center"],
      ["offset_x", "X偏移(px)", "0 (留空默认无偏移)"],
      ["offset_y", "Y偏移(px)", "0 (留空默认无偏移)"],
      ["timeout_seconds", "等待超时(秒)", "0 (留空为单次即时检查，不额外等待)"],
      ["stable_frames", "稳定帧数", "2 (连续命中多少帧后才执行动作)"],
      ["stable_tolerance_px", "位置容差(px)", "8 (连续帧位置允许的最大偏移)"],
      ["on_failure", "失败处理策略", "abort"],
    ],
  },
  {
    id: "find_text",
    category: "图像与识别",
    hint: "🔤 找文字 (OCR)",
    fields: [
      ["text", "目标文字", "例如 领取；多个候选用 | 分隔，如 领取|Claim"],
      ["match", "匹配方式", "contains (包含) / exact (完全一致) / regex"],
      ["region", "识别区域(比例)", "留空=整个画面；x y 宽 高，如 0.6 0.75 0.4 0.25 是右下角"],
      ["action", "命中子动作", "click"],
      ["anchor", "目标对齐锚点", "center"],
      ["offset_x", "X偏移(px)", "0 (留空默认无偏移)"],
      ["offset_y", "Y偏移(px)", "0 (留空默认无偏移)"],
      ["timeout_seconds", "等待超时(秒)", "0 (留空为单次即时检查)"],
      ["nth", "第几个匹配", "1 (从上到下、从左到右数)"],
      ["min_score", "最低置信度", "0.5"],
      ["lang", "OCR 语言", "留空=游戏档案设置；auto/korean/latin/cyrillic…"],
      ["on_failure", "失败处理策略", "abort"],
    ],
  },
  {
    id: "wait_ocr",
    category: "图像与识别",
    hint: "🔤 等待文字出现 (OCR)",
    fields: [["text", "目标文字", "例如 领取奖励"], ["region", "识别区域(比例)", "留空=整个画面"], ["timeout_seconds", "超时秒数", "10 (留空默认10秒)"], ["on_failure", "失败处理策略", "abort"]],
  },

  // 流程控制与子脚本
  {
    id: "run_script",
    category: "流程控制",
    hint: "🔄 嵌套调用子脚本",
    fields: [["script_id", "目标子脚本", "选择要调用的原子脚本"], ["on_failure", "失败处理策略", "abort"]],
  },
  {
    id: "run_combat",
    category: "流程控制",
    hint: "⚔️ 执行单游戏战斗配队轴",
    fields: [
      ["profile", "战斗配队档案", "选择或输入战斗档案 ID，例如 endfield_default"],
      ["adapter", "适配器覆盖(可选)", "留空使用档案设置；generic / endfield / starrail / wuwa"],
      ["timeout_seconds", "超时秒数(可选)", "留空使用档案默认（通常 90s）"],
      ["tempo", "节奏倍率(可选)", "1.0 (0.8更快 / 1.2更稳)"],
      ["on_failure", "失败处理策略", "abort"],
    ],
  },
  {
    id: "loop",
    category: "流程控制",
    hint: "🔁 循环执行脚本",
    fields: [
      ["script_id", "目标子脚本", "选择要循环调用的脚本"],
      ["count", "循环次数", "3 (留空默认循环3次)"],
      ["interval_seconds", "每次间隔(秒)", "0.5 (留空默认间隔0.5秒)"],
      ["on_failure", "失败处理策略", "abort"],
    ],
  },
  {
    id: "if_template",
    category: "流程控制",
    hint: "🔀 图像条件分支 (存在则执行)",
    fields: [
      ["path", "识别素材", "games/<游戏>/assets/button.png"],
      ["confidence", "相似度阈值", "0.85 (留空默认0.85)"],
      ["timeout", "等待超时(秒)", "0 (留空为单帧即时检查)"],
      ["on_failure", "未满足失败策略", "continue"],
      ["then_script", "命中执行脚本", "选择素材命中时执行的脚本"],
      ["else_script", "未命中执行(可选)", "留空则不执行额外动作"],
    ],
  },
  {
    id: "if_not_template",
    category: "流程控制",
    hint: "🔀 图像反向分支 (不存在则执行)",
    fields: [
      ["path", "识别素材", "games/<游戏>/assets/button.png"],
      ["confidence", "相似度阈值", "0.85 (留空默认0.85)"],
      ["timeout", "等待超时(秒)", "0 (留空为单帧即时检查)"],
      ["on_failure", "未满足失败策略", "continue"],
      ["then_script", "未命中执行脚本", "选择素材不存在时执行的脚本"],
      ["else_script", "命中执行(可选)", "留空则不执行额外动作"],
    ],
  },
  {
    id: "if_text",
    category: "流程控制",
    hint: "🔀 文字条件分支 (出现则执行)",
    fields: [
      ["text", "目标文字", "例如 领取；多个候选用 | 分隔"],
      ["region", "识别区域(比例)", "留空=整个画面"],
      ["timeout", "等待超时(秒)", "0 (留空为单帧即时检查)"],
      ["on_failure", "未满足失败策略", "continue"],
      ["then_script", "出现时执行脚本", "选择文字出现时执行的脚本"],
      ["else_script", "没出现执行(可选)", "留空则不执行额外动作"],
    ],
  },
  {
    id: "if_not_text",
    category: "流程控制",
    hint: "🔀 文字反向分支 (没出现则执行)",
    fields: [
      ["text", "目标文字", "例如 领取"],
      ["region", "识别区域(比例)", "留空=整个画面"],
      ["timeout", "等待超时(秒)", "0 (留空为单帧即时检查)"],
      ["on_failure", "未满足失败策略", "continue"],
      ["then_script", "没出现时执行脚本", "选择文字不存在时执行的脚本"],
      ["else_script", "出现时执行(可选)", "留空则不执行额外动作"],
    ],
  },
  {
    id: "ensure_screen",
    category: "流程控制",
    hint: "🧭 认清画面并退回 (关弹窗、退菜单)",
    fields: [
      ["screen", "要回到的画面", "world (大世界)"],
      ["timeout_seconds", "最长时间(秒)", "90"],
      ["on_failure", "失败策略", "abort"],
    ],
  },
  {
    id: "walk_to_glow",
    category: "流程控制",
    hint: "🧭 转视角找到光团并走过去",
    fields: [
      ["text", "走到后出现的文字", "例如 领取奖励"],
      ["region", "识别区域(比例)", "留空=整个画面"],
      ["hue", "光的色相范围", "12-27 (暗金色)"],
      ["timeout_seconds", "最长时间(秒)", "75"],
      ["on_failure", "失败策略", "abort"],
    ],
  },
  {
    id: "if_stamina_batch",
    category: "流程控制",
    hint: "🔀 按体力安排分支 (刷本脚本用)",
    fields: [
      ["min_units", "下一场至少几份", "1"],
      ["then_script", "还能刷时执行", "留空则不执行额外动作"],
      ["else_script", "不刷时执行", "留空则不执行额外动作"],
    ],
  },
  {
    id: "stamina_batch_done",
    category: "流程控制",
    hint: "⚡ 记一场已领奖 (刷本脚本用)",
    fields: [],
  },
  {
    id: "while_template",
    category: "流程控制",
    hint: "🔄 图像条件循环 (存在时持续循环)",
    fields: [
      ["path", "识别素材", "games/<游戏>/assets/button.png"],
      ["confidence", "相似度阈值", "0.85 (留空默认0.85)"],
      ["initial_wait", "初始等待(秒)", "0 (留空默认0秒，用于等待动画/弹窗加载)"],
      ["max_duration", "最大限时(秒)", "60 (留空默认60秒防死循环)"],
      ["on_failure", "失败策略", "continue"],
      ["script_id", "循环执行脚本", "选择每次循环调用的脚本"],
      ["max_iterations", "最大保底次数", "20 (留空默认最大保底20次)"],
      ["interval_seconds", "检查间隔(秒)", "1.0 (留空默认检查间隔1.0秒)"],
    ],
  },
  {
    id: "while_not_template",
    category: "流程控制",
    hint: "🔄 图像反向循环 (直到出现才停止)",
    fields: [
      ["path", "识别素材", "games/<游戏>/assets/button.png"],
      ["confidence", "相似度阈值", "0.85 (留空默认0.85)"],
      ["initial_wait", "初始等待(秒)", "0 (留空默认0秒，用于等待动画/弹窗加载)"],
      ["max_duration", "最大限时(秒)", "60 (留空默认60秒防死循环)"],
      ["on_failure", "失败策略", "continue"],
      ["script_id", "循环执行脚本", "选择每次循环调用的脚本"],
      ["max_iterations", "最大保底次数", "20 (留空默认最大保底20次)"],
      ["interval_seconds", "检查间隔(秒)", "1.0 (留空默认检查间隔1.0秒)"],
    ],
  },

  // 高级与扩展
  {
    id: "report",
    category: "高级与扩展",
    hint: "📊 记一条数据到运行记录",
    fields: [
      ["key", "数据代号", "英文，例如 rounds；重复记会覆盖"],
      ["label", "显示名称", "例如 通关次数"],
      ["value", "数值(可选)", "直接写值；留空就从画面上读"],
      ["unit", "单位(可选)", "例如 次"],
      ["text_region", "读取区域(比例)", "x y 宽 高，例如 0.8 0 0.2 0.1"],
      ["pattern", "取数规则(可选)", "正则，例如 [0-9]+"],
      ["group", "分组(可选)", "同组的数据显示在一起"],
    ],
  },
  {
    id: "smart_clear_stamina",
    category: "高级与扩展",
    hint: "⚡ 智能清体力（OCR校准 + 去向选择 + 零浪费分批）",
    fields: [
      ["target_id", "指定去向ID(可选)", "留空使用当前游戏设置中的选定材料去向"],
      ["reserve", "保底留存体力(可选)", "留空使用全局留存设置，例如 0 或 20"],
      ["calibrate", "执行前OCR识别校准", "true (true=开场识别当前体力 / false=沿用推算值)"],
      ["on_failure", "体力不足或失败策略", "skip_script (推荐: 体力不够跳过本步继续领奖)"],
    ],
  },
  {
    id: "select_capture",
    category: "高级与扩展",
    hint: "🎯 切换捕获源",
    fields: [["process_name", "进程名", "从下方建议中选择"]],
  },
  {
    id: "preview_frame",
    category: "高级与扩展",
    hint: "🖼️ 刷新预览帧",
    fields: [],
  },
  {
    id: "custom",
    category: "高级与扩展",
    hint: "⚙️ 自定义表达式调用",
    fields: [["expression", "英文调用", "tool_name(argument=\"value\")"]],
  },
];

const defaultStepParamValues: Record<string, Record<string, string>> = {
  wait_window: { timeout_seconds: "60" },
  sleep: { seconds: "1.0" },
  launch_process: { skip_if_running: "true" },
  kill_process: { force: "true", tree: "true", wait_seconds: "2.0" },
  find_template: { confidence: "0.85", action: "click", anchor: "center", offset_x: "0", offset_y: "0", timeout_seconds: "0", stable_frames: "2", stable_tolerance_px: "8", on_failure: "abort" },
  find_text: { match: "contains", action: "click", anchor: "center", offset_x: "0", offset_y: "0", timeout_seconds: "0", nth: "1", min_score: "0.5", on_failure: "abort" },
  wait_ocr: { timeout_seconds: "10", on_failure: "abort" },
  if_text: { timeout: "0", on_failure: "continue" },
  if_not_text: { timeout: "0", on_failure: "continue" },
  ensure_screen: { screen: "world", timeout_seconds: "90", on_failure: "abort" },
  walk_to_glow: { hue: "12-27", timeout_seconds: "75", on_failure: "abort" },
  if_stamina_batch: { min_units: "1" },
  run_script: { on_failure: "abort" },
  smart_clear_stamina: { calibrate: "true", on_failure: "skip_script" },
  loop: { count: "3", interval_seconds: "0.5", on_failure: "abort" },
  if_template: { confidence: "0.85", timeout: "0", on_failure: "continue" },
  if_not_template: { confidence: "0.85", timeout: "0", on_failure: "continue" },
  while_template: { confidence: "0.85", initial_wait: "0", max_duration: "60", on_failure: "continue", max_iterations: "20", interval_seconds: "1.0" },
  while_not_template: { confidence: "0.85", initial_wait: "0", max_duration: "60", on_failure: "continue", max_iterations: "20", interval_seconds: "1.0" },
  click: { x: "0", y: "0", button: "left" },
  input_move: { x: "0", y: "0" },
  input_mouse_down: { button: "left" },
  input_mouse_up: { button: "left" },
  input_scroll: { dx: "0", dy: "-1" },
};

const stepTemplate = (kind: string) => stepTemplates.find((item) => item.id === kind) || stepTemplates.at(-1)!;
const newStep = (kind = "wait_window"): Step => {
  const tpl = stepTemplate(kind);
  const defaults = defaultStepParamValues[kind] || {};
  const params: Record<string, string> = {};
  for (const [name] of tpl.fields) {
    params[name] = defaults[name] !== undefined ? defaults[name] : "";
  }
  return {
    id: `${Date.now()}-${Math.random()}`,
    kind,
    params,
  };
};

const decodeStep = (value: string): Step => {
  const trimmed = value.trim();
  const match = trimmed.match(/^(\w+)(?:\((.*)\))?$/);
  if (!match) {
    const step = newStep("custom");
    return { ...step, params: { expression: trimmed } };
  }
  const kindName = match[1];
  const rawArgs = match[2] || "";
  const tpl = stepTemplates.find((item) => item.id === kindName);
  if (!tpl) {
    const step = newStep("custom");
    return { ...step, params: { expression: trimmed } };
  }
  const step = newStep(kindName);
  if (!rawArgs) return step;

  const parts = rawArgs.split(",");
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i].trim();
    if (!part) continue;
    if (part.includes("=")) {
      const [k, ...rest] = part.split("=");
      const v = rest.join("=").trim().replace(/^["']|["']$/g, "");
      step.params[k.trim()] = v;
    } else {
      const v = part.replace(/^["']|["']$/g, "");
      const fieldDef = tpl.fields[i];
      if (fieldDef) {
        step.params[fieldDef[0]] = v;
      }
    }
  }
  return step;
};
const numericStepFields = new Set(["x", "y", "dx", "dy", "offset_x", "offset_y", "scan_code", "confidence", "timeout_seconds", "timeout", "seconds", "count", "interval_seconds", "max_iterations"]);
const noArgStepKinds = new Set(["foreground_window", "capture_and_verify", "preview_frame", "attach_hud", "detach_hud", "bind_capture", "check_process"]);
const encodeStep = (step: Step): string => {
  if (step.kind === "custom") return step.params.expression || "";
  const tpl = stepTemplate(step.kind);
  const args = tpl.fields
    .map(([key]) => {
      const val = step.params[key];
      if (val === undefined || val === "") return "";
      const isNum = numericStepFields.has(key);
      return `${key}=${isNum ? val : `"${val}"`}`;
    })
    .filter(Boolean);
  // 表单里没列出来的参数原样留着，否则打开再保存就丢了
  const listed = new Set(tpl.fields.map(([key]) => key));
  for (const [key, val] of Object.entries(step.params)) {
    if (!listed.has(key) && val !== "") args.push(`${key}="${val}"`);
  }
  if (!args.length && noArgStepKinds.has(step.kind)) {
    return step.kind;
  }
  return `${step.kind}(${args.join(", ")})`;
};
const fromApiScript = (script: ApiScript): Script => ({ ...script, scope: script.scope || "game", steps: (script.steps || []).map(decodeStep) });
const toApiScript = (script: Script): ApiScript => ({ ...script, params: script.params ?? [], steps: script.steps.map(encodeStep) });

const formatKeyboardChord = (e: React.KeyboardEvent): string | null | "clear" => {
  if ((e.key === "Backspace" || e.key === "Delete") && !e.ctrlKey && !e.altKey && !e.shiftKey && !e.metaKey) {
    return "clear";
  }
  const isModifier = ["Control", "Shift", "Alt", "Meta"].includes(e.key);
  if (isModifier) return null;

  const parts: string[] = [];
  if (e.ctrlKey) parts.push("Ctrl");
  if (e.altKey) parts.push("Alt");
  if (e.shiftKey) parts.push("Shift");
  if (e.metaKey) parts.push("Win");

  let mainKey = e.key;
  if (mainKey === "Escape") mainKey = "Esc";
  else if (mainKey === " ") mainKey = "Space";
  else if (mainKey === "ArrowUp") mainKey = "Up";
  else if (mainKey === "ArrowDown") mainKey = "Down";
  else if (mainKey === "ArrowLeft") mainKey = "Left";
  else if (mainKey === "ArrowRight") mainKey = "Right";
  else if (mainKey.length === 1) mainKey = mainKey.toUpperCase();

  parts.push(mainKey);
  return parts.join("+");
};

const formatSingleKey = (e: React.KeyboardEvent): string | null | "clear" => {
  if ((e.key === "Backspace" || e.key === "Delete") && !e.ctrlKey && !e.altKey && !e.shiftKey && !e.metaKey) {
    return "clear";
  }

  let key = e.key;
  if (key === "Escape") return "Esc";
  if (key === "Control") return "Ctrl";
  if (key === "Shift") return "Shift";
  if (key === "Alt") return "Alt";
  if (key === "Meta") return "Win";
  if (key === " ") return "Space";
  if (key === "ArrowUp") return "Up";
  if (key === "ArrowDown") return "Down";
  if (key === "ArrowLeft") return "Left";
  if (key === "ArrowRight") return "Right";
  if (key === "Enter") return "Enter";
  if (key === "Tab") return "Tab";
  if (key.length === 1) return key.toUpperCase();
  return key;
};

const emptyMacroStatus: MacroStatus = {
  state: "idle",
  event_count: 0,
  event_counts: { move: 0, click: 0, scroll: 0, key: 0 },
  duration_ms: 0,
  revision: 0,
  hotkeys: { record: "F8", play: "F9", stop: "F10" },
  error: null,
};

const formatDuration = (milliseconds: number) => {
  const totalSeconds = milliseconds / 1000;
  return totalSeconds < 60
    ? `${totalSeconds.toFixed(1)} 秒`
    : `${Math.floor(totalSeconds / 60)}:${String(Math.floor(totalSeconds % 60)).padStart(2, "0")}`;
};

const getSavedView = (): View => {
  try {
    const saved = localStorage.getItem("gamesight_active_view");
    if (saved && NAV_GROUPS.some((group) => group.views.some((item) => item === saved))) {
      return saved as View;
    }
  } catch {}
  return "概览";
};

export interface ExecutionStatus {
  is_running: boolean;
  is_paused?: boolean;
  runner_type: "script" | "task" | "step" | "idle";
  target_id: string;
  target_name: string;
  total_steps: number;
  current_step_index: number;
  current_step_hint: string;
  current_step_expr: string;
  status: "idle" | "running" | "needs_help" | "paused" | "completed" | "failed" | "stopped";
  error_message: string | null;
  stuck_at?: { screen: string; seen_text: string[] } | null;
  failed_step_index: number | null;
  failed_step_expr: string | null;
  started_at: number;
  elapsed_seconds: number;
  captured_hwnd?: number | null;
  captured_process?: string;
  error_screenshot?: string | null;
  snap_back?: boolean;
  virtual_display?: boolean;
  run_id?: string;
  /** 旧后端没有这两项，undefined 就是不支持 */
  assist?: AssistStatus | null;
  quiet?: QuietStatus | null;
}

const emptyExecStatus: ExecutionStatus = {
  is_running: false,
  is_paused: false,
  runner_type: "idle",
  target_id: "",
  target_name: "",
  total_steps: 0,
  current_step_index: 0,
  current_step_hint: "",
  current_step_expr: "",
  status: "idle",
  error_message: null,
  failed_step_index: null,
  failed_step_expr: null,
  started_at: 0,
  elapsed_seconds: 0,
  captured_hwnd: null,
  captured_process: "",
  error_screenshot: null,
  snap_back: false,
  virtual_display: false,
};

interface TemplateTestResult {
  matched: boolean;
  score: number;
  threshold: number;
  rect: { x: number; y: number; width: number; height: number } | null;
  target_point: { x: number; y: number } | null;
  preview_data_url: string;
  template_path: string;
}

const extractTemplateImageFromLog = (entry: LogItem, assets: Asset[]): { name: string; url: string } | null => {
  if (entry.detail?.template_url) {
    return { name: String(entry.detail.template_name || "素材图片"), url: String(entry.detail.template_url) };
  }
  if (entry.detail?.template_name || entry.detail?.template_path) {
    const rawName = String(entry.detail.template_name || entry.detail.template_path);
    const fileName = rawName.split(/[/\\]/).pop() || rawName;
    const stemName = fileName.replace(/\.[^/.]+$/, "");
    const gameId = String(entry.detail.game_id || "");
    const matched = assets.find((a) => a.name === fileName || a.name === stemName || a.relative_path === rawName || a.path.endsWith(fileName) || a.path.includes(stemName));
    const url = matched?.url || `/api/assets/preview?path=${encodeURIComponent(rawName)}&game_id=${encodeURIComponent(gameId)}`;
    return { name: fileName, url };
  }
  const match = entry.message.match(/(?:「|【|'|")([^「」【】'"]+?\.(?:png|jpg|jpeg|bmp|webp))(?:」|】|'|")/i);
  if (match && match[1]) {
    const rawName = match[1];
    const fileName = rawName.split(/[/\\]/).pop() || rawName;
    const stemName = fileName.replace(/\.[^/.]+$/, "");
    const matched = assets.find((a) => a.name === fileName || a.name === stemName || a.relative_path === rawName || a.path.endsWith(fileName) || a.path.includes(stemName));
    const url = matched?.url || `/api/assets/preview?path=${encodeURIComponent(rawName)}`;
    return { name: fileName, url };
  }
  return null;
};

const normalizeImageUrl = (url: string | null | undefined): string => {
  if (!url) return "";
  let clean = url.trim();
  while (clean.startsWith("data:image/jpeg;base64,data:image/jpeg;base64,")) {
    clean = clean.slice("data:image/jpeg;base64,".length);
  }
  return clean;
};

const getAssetDisplayInfo = (path: string | undefined, assets: Asset[], gameId: string) => {
  if (!path || !path.trim()) {
    return { name: "从素材库选择图片", url: "", hasImage: false };
  }
  const rawPath = path.trim();
  const fileName = rawPath.split(/[/\\]/).pop() || rawPath;
  const stemName = fileName.replace(/\.[^/.]+$/, "");
  const cleanId = rawPath.startsWith("asset://") ? rawPath.slice("asset://".length).trim() : "";

  const matched = assets.find((a) =>
    a.path === rawPath ||
    a.relative_path === rawPath ||
    a.name === fileName ||
    a.name === stemName ||
    (cleanId && (a.name === cleanId || a.name === `${cleanId}.png` || a.path.includes(cleanId))) ||
    a.path.endsWith(fileName) ||
    a.path.includes(stemName)
  );

  if (matched) {
    return {
      name: matched.relative_path || matched.name,
      url: matched.url,
      hasImage: true,
    };
  }

  const previewUrl = `/api/assets/preview?path=${encodeURIComponent(rawPath)}&game_id=${encodeURIComponent(gameId)}`;
  const displayName = fileName.endsWith(".png") || fileName.endsWith(".jpg") || fileName.endsWith(".jpeg") || fileName.endsWith(".webp")
    ? fileName
    : `${fileName}.png`;

  return {
    name: displayName,
    url: previewUrl,
    hasImage: true,
  };
};

const ROLE_LABEL_MAP: Record<string, string> = {
  main_dps: "主C",
  sub_dps: "副C",
  breaker: "破韧",
  support: "辅助",
};

const ACTION_KIND_LABEL: Record<string, string> = {
  skill: "战技",
  ultimate: "终结技",
  combo: "连携技",
};

const describeCombatStep = (
  expr: string,
  squad: CombatSquadSlot[],
  characters: CharacterCatalogEntry[],
): {
  title: string;
  subtitle: string;
  badge: string;
  tone: "skill" | "ultimate" | "combo" | "basic" | "utility";
  avatarUrl: string;
  durationSec: number | null;
  editableKind: "basic_attack" | "sleep" | null;
} => {
  const clean = expr.trim();
  const findAvatar = (slot?: CombatSquadSlot) => {
    if (!slot) return "";
    const ch =
      characters.find((c) => c.character_id && c.character_id === slot.character_id) ||
      characters.find((c) => c.character_name && c.character_name === slot.character_name);
    if (!ch) return "";
    const matchAsset = ch.assets.find((a) => a.id === slot.asset_id) || ch.assets[0];
    return matchAsset?.url || "";
  };

  const callMatch = clean.match(/^([a-zA-Z_][a-zA-Z0-9_]*)\((.*)\)$/);
  if (callMatch) {
    const fn = callMatch[1].toLowerCase();
    const rawArgs = callMatch[2].trim();
    const args = rawArgs
      ? rawArgs.split(",").map((s) => s.trim().replace(/^["']|["']$/g, ""))
      : [];

    if (fn === "cast_char" || fn === "cast_slot" || fn === "cast_role") {
      const targetArg = (args[0] || "").replace(/^(character|name|slot|role)=/i, "");
      const actArg = ((args[1] || "skill").replace(/^(kind|action)=/i, "") || "skill").toLowerCase();
      let matchedSlot: CombatSquadSlot | undefined;
      let modeTag = "槽位";
      if (fn === "cast_char") {
        matchedSlot = squad.find(
          (s) =>
            s.character_name.toLowerCase() === targetArg.toLowerCase() ||
            s.character_id.toLowerCase() === targetArg.toLowerCase(),
        );
        modeTag = "按人名跟随";
      } else if (fn === "cast_slot") {
        const sNum = Number(targetArg) || 1;
        matchedSlot = squad.find((s) => s.slot === sNum);
        modeTag = `#${sNum}号位`;
      } else {
        matchedSlot = squad.find((s) => s.role === targetArg.toLowerCase());
        modeTag = `职能:${ROLE_LABEL_MAP[targetArg.toLowerCase()] || targetArg}`;
      }
      const charDisplay = matchedSlot?.character_name || (fn === "cast_char" ? targetArg : `#${matchedSlot?.slot || targetArg}号位`);
      const actName =
        actArg === "ultimate"
          ? matchedSlot?.ultimate_name || ACTION_KIND_LABEL.ultimate
          : actArg === "combo"
          ? matchedSlot?.combo_name || ACTION_KIND_LABEL.combo
          : matchedSlot?.skill_name || ACTION_KIND_LABEL.skill;
      const keyUsed =
        actArg === "ultimate"
          ? `${matchedSlot?.prefer_hold_ultimate ? "长按 " : ""}${matchedSlot?.ultimate_key || matchedSlot?.slot || "?"}`
          : actArg === "combo"
          ? matchedSlot?.combo_key || "E"
          : matchedSlot?.skill_key || String(matchedSlot?.slot || "?");
      return {
        title: `${charDisplay} · ${actName}`,
        subtitle: `${modeTag} · 按键 ${keyUsed}`,
        badge: actArg === "ultimate" ? "终结技" : actArg === "combo" ? (matchedSlot?.combo_name ? "技能" : "连携") : "战技",
        tone: actArg === "ultimate" ? "ultimate" : actArg === "combo" ? "combo" : "skill",
        avatarUrl: findAvatar(matchedSlot),
        durationSec: null,
        editableKind: null,
      };
    }

    if (fn === "combo") {
      return {
        title: `🎹 连招 ${rawArgs.replace(/^keys=/i, "").replace(/^["']|["']$/g, "")}`,
        subtitle: "一整段按键，数字带小数点是等几秒",
        badge: "连招",
        tone: "basic",
        avatarUrl: "",
        durationSec: null,
        editableKind: null,
      };
    }

    if (fn === "switch_slot") {
      const slot = squad.find((s) => s.slot === (Number(args[0]) || 1));
      return {
        title: `🔁 切到 ${slot?.character_name || `#${args[0] || 1}号位`}`,
        subtitle: "只切人，不放技能",
        badge: "切人",
        tone: "utility",
        avatarUrl: findAvatar(slot),
        durationSec: null,
        editableKind: null,
      };
    }

    if (fn === "combo_link") {
      const key = (args[0] || "E").replace(/^key=/i, "");
      return {
        title: `⚡ 连携技触发 (${key})`,
        subtitle: `瞬发连携按键 ${key}`,
        badge: "连携",
        tone: "combo",
        avatarUrl: "",
        durationSec: null,
        editableKind: null,
      };
    }

    if (fn === "basic_attack") {
      const sec = Number((args[0] || "1.0").replace(/^seconds=/i, "")) || 1.0;
      return {
        title: `🗡️ 普攻输出 (${sec}s)`,
        subtitle: "连续左键平A填充能量/挂异常",
        badge: "普攻",
        tone: "basic",
        avatarUrl: "",
        durationSec: sec,
        editableKind: "basic_attack",
      };
    }

    if (fn === "dodge") {
      const key = (args[0] || "Shift").replace(/^key=/i, "");
      return {
        title: `🛡️ 极限闪避 (${key})`,
        subtitle: `瞬时闪避保命/取消后摇`,
        badge: "闪避",
        tone: "utility",
        avatarUrl: "",
        durationSec: null,
        editableKind: null,
      };
    }

    if (fn === "sleep") {
      const sec = Number((args[0] || "0.5").replace(/^seconds=/i, "")) || 0.5;
      return {
        title: `⏱️ 节奏等待 (${sec}s)`,
        subtitle: "等待技能动画或能量恢复",
        badge: "延时",
        tone: "utility",
        avatarUrl: "",
        durationSec: sec,
        editableKind: "sleep",
      };
    }

    if (fn === "wait_until") {
      const condM = clean.match(/cond\s*=\s*["']([^"']+)["']/i);
      const condTxt = condM?.[1] || args[0] || "条件";
      return {
        title: `⏳ 蓄力等待 [${condTxt}]`,
        subtitle: "期间持续普攻攒能量/技力，一旦就绪立即继续",
        badge: "状态等待",
        tone: "combo",
        avatarUrl: "",
        durationSec: null,
        editableKind: null,
      };
    }

    if (fn === "if_state") {
      const condM = clean.match(/cond\s*=\s*["']([^"']+)["']/i);
      const thenM = clean.match(/then\s*=\s*["']([^"']+)["']/i);
      const condTxt = condM?.[1] || args[0] || "条件";
      const thenTxt = thenM?.[1] || "执行分支";
      return {
        title: `🔋 状态门控 [${condTxt}] ➔ ${thenTxt}`,
        subtitle: "满足条件才释放该组技能，否则按 else 兜底普攻",
        badge: "门控",
        tone: "skill",
        avatarUrl: "",
        durationSec: null,
        editableKind: null,
      };
    }

    if (fn === "set_flag") {
      const nameM = clean.match(/name\s*=\s*["']([^"']+)["']/i);
      return {
        title: `🏷️ 标记战斗状态 [${nameM?.[1] || args[0] || "flag"}]`,
        subtitle: "供后续技能与协同触发规则判定",
        badge: "状态",
        tone: "utility",
        avatarUrl: "",
        durationSec: null,
        editableKind: null,
      };
    }
  }

  return {
    title: clean,
    subtitle: "底层原生动作指令",
    badge: "原生",
    tone: "utility",
    avatarUrl: "",
    durationSec: null,
    editableKind: null,
  };
};

export default function App() {
  const dragSourceId = useRef<string | null>(null);
  const macroState = useRef<MacroStatus["state"]>("idle");
  const importedMacroRevision = useRef<number | null>(null);
  const logScrollRef = useRef<HTMLDivElement | null>(null);
  const prevExecStatusRef = useRef<ExecutionStatus>(emptyExecStatus);
  const [view, setView] = useState<View>(getSavedView());
  const [execStatus, setExecStatus] = useState<ExecutionStatus>(emptyExecStatus);
  const [showErrorModal, setShowErrorModal] = useState<boolean>(false);
  const [previewingImage, setPreviewingImage] = useState<string | null>(null);
  const [testingTemplateIndex, setTestingTemplateIndex] = useState<number | null>(null);
  const [templateTestResult, setTemplateTestResult] = useState<TemplateTestResult | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const [games, setGames] = useState<Game[]>([]);
  const [scripts, setScripts] = useState<Script[]>([]);
  const [script, setScript] = useState<Script>(blankScript());
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const [hotkeys, setHotkeys] = useState<HotkeySettings>({
    enabled: true,
    pause_hotkey: "<f7>",
    pause_label: "F7",
    stop_hotkey: "<f12>",
    stop_label: "F12",
  });
  const [vddStatus, setVddStatus] = useState<VddStatus | null>(null);
  const [vddResolution, setVddResolution] = useState<string>("1920x1080");
  const [vddBusy, setVddBusy] = useState<boolean>(false);
  const [quietBlocked, setQuietBlocked] = useState<{ name: string; problem: string; skip?: () => void } | null>(null);
  const [pendingPrompts, setPendingPrompts] = useState<AgentPrompt[]>([]);
  const [promptModalMinimized, setPromptModalMinimized] = useState<boolean>(false);
  const [promptSelected, setPromptSelected] = useState<string[]>([]);
  const [promptCustomText, setPromptCustomText] = useState<string>("");
  const [promptSubmitting, setPromptSubmitting] = useState<boolean>(false);
  const [promptError, setPromptError] = useState<string>("");
  const lastNotifiedPromptIdRef = useRef<string>("");
  const defaultTitleRef = useRef<string>(typeof document !== "undefined" ? document.title : "GameSight");
  const [gameProcesses, setGameProcesses] = useState<GameProcessEntry[]>([]);
  const [gameProcBusyId, setGameProcBusyId] = useState<string>("");
  const [systemStatus, setSystemStatus] = useState<SystemUpdateStatus | null>(null);
  const [systemBusy, setSystemBusy] = useState<"checking" | "applying" | "restarting" | null>(null);
  const [restartingWaitText, setRestartingWaitText] = useState<string>("");
  const [assetCategoryFilter, setAssetCategoryFilter] = useState<string>("all");
  const [uploadCategory, setUploadCategory] = useState<"ui" | "character" | "hud">("ui");
  const [uploadCharName, setUploadCharName] = useState<string>("");
  const [uploadCharRole, setUploadCharRole] = useState<string>("main_dps");
  const [uploadCharVariant, setUploadCharVariant] = useState<string>("avatar");
  const [editingAsset, setEditingAsset] = useState<Asset | null>(null);
  const [characters, setCharacters] = useState<CharacterCatalogEntry[]>([]);
  const [charIdentifyResult, setCharIdentifyResult] = useState<{
    frame_size: string;
    squad_ids: string[];
    matched: Array<{ character_id: string; character_name: string; role: string; slot?: number; confidence: number }>;
  } | null>(null);
  const [combatAdapters, setCombatAdapters] = useState<CombatAdapterInfo[]>([]);
  const [combatProfiles, setCombatProfiles] = useState<CombatProfile[]>([]);
  const [combatProfile, setCombatProfile] = useState<CombatProfile | null>(null);
  const [combatInspect, setCombatInspect] = useState<CombatInspectResult | null>(null);
  const [combatBusy, setCombatBusy] = useState<boolean>(false);
  const [gameSubTab, setGameSubTab] = useState<"basic" | "combat" | "stamina" | "assets">("basic");
  const [combatRotationTarget, setCombatRotationTarget] = useState<"opener" | "loop">("loop");
  const [combatSubPanel, setCombatSubPanel] = useState<"timeline" | "triggers" | "hud">("timeline");
  const [combatCodeMode, setCombatCodeMode] = useState<boolean>(false);
  const [quickCharName, setQuickCharName] = useState<string>("");
  const [stealthConfig, setStealthConfig] = useState<{ mode: string; position: string; opacity: number }>({
    mode: "auto",
    position: "top_right",
    opacity: 88,
  });
  const [stealthSnap, setStealthSnap] = useState<{
    visible: boolean;
    vdd_active: boolean;
    input_controllable: boolean;
    input_status: string;
    agent_state: string;
  } | null>(null);
  const [staminaGames, setStaminaGames] = useState<GameStaminaTelemetry[]>([]);
  const [staminaSchedulerRunning, setStaminaSchedulerRunning] = useState<boolean>(false);
  const [staminaSelectedGameId, setStaminaSelectedGameId] = useState<string>("starrail");
  const [staminaBusy, setStaminaBusy] = useState<boolean>(false);
  const [staminaCalibrateInput, setStaminaCalibrateInput] = useState<string>("");
  const [previewFloating, setPreviewFloating] = useState<boolean>(false);
  const [previewMinimized, setPreviewMinimized] = useState<boolean>(false);
  const [previewSize, setPreviewSize] = useState<"sm" | "md" | "lg">("md");
  const [previewPos, setPreviewPos] = useState<{ x: number; y: number } | null>(null);
  const previewDragRef = useRef<{ startX: number; startY: number; originX: number; originY: number } | null>(null);
  const previewBusyRef = useRef<boolean>(false);
  const execSigRef = useRef<string>("");
  const promptsSigRef = useRef<string>("");
  const gameProcsSigRef = useRef<string>("");
  const staminaSigRef = useRef<string>("");
  const [newStaminaTargetOpen, setNewStaminaTargetOpen] = useState<boolean>(false);
  const [newStaminaTarget, setNewStaminaTarget] = useState<{
    id: string;
    label: string;
    category: string;
    entry_text: string;
    entry_nth: number;
    cost_per_unit: number;
    max_batch: number;
    script_id: string;
    description: string;
  }>({
    id: "",
    label: "",
    category: "拟造花萼（赤）",
    entry_text: "拟造花萼（赤）",
    entry_nth: 1,
    cost_per_unit: 10,
    max_batch: 24,
    script_id: "",
    description: "",
  });

  const formatCountdownSeconds = (sec?: number | null) => {
    if (sec === null || sec === undefined || sec < 0) return "--";
    if (sec === 0) return "已就绪";
    const totalMin = Math.floor(sec / 60);
    const hours = Math.floor(totalMin / 60);
    const mins = totalMin % 60;
    if (hours > 0) return `${hours}小时 ${mins}分`;
    return `${Math.max(1, mins)}分钟`;
  };

  const formatClockTimestamp = (ts?: number | null) => {
    if (!ts) return "--";
    try {
      const d = new Date(ts * 1000);
      const hh = String(d.getHours()).padStart(2, "0");
      const mm = String(d.getMinutes()).padStart(2, "0");
      return `${hh}:${mm}`;
    } catch {
      return "--";
    }
  };

  const refreshPreviewFrame = () => {
    if (!selected || previewBusyRef.current) return;
    const url = `/api/capture/preview?t=${Date.now()}`;
    previewBusyRef.current = true;
    const loader = new Image();
    loader.onload = () => {
      previewBusyRef.current = false;
      setPreview(url);
    };
    loader.onerror = () => {
      previewBusyRef.current = false;
    };
    loader.src = url;
  };

  const clampPipPos = (x: number, y: number, width: number, height: number) => ({
    x: Math.max(12, Math.min(window.innerWidth - Math.min(width, window.innerWidth - 24) - 12, x)),
    y: Math.max(12, Math.min(window.innerHeight - Math.min(height, window.innerHeight - 24) - 12, y)),
  });

  const startPipDrag = (e: React.PointerEvent<HTMLDivElement>) => {
    if ((e.target as HTMLElement).closest("button, select")) return;
    const box = e.currentTarget.closest(".preview-pip") as HTMLElement | null;
    if (!box) return;
    const rect = box.getBoundingClientRect();
    previewDragRef.current = {
      startX: e.clientX,
      startY: e.clientY,
      originX: rect.left,
      originY: rect.top,
    };
    e.currentTarget.setPointerCapture(e.pointerId);
  };

  const movePipDrag = (e: React.PointerEvent<HTMLDivElement>) => {
    const drag = previewDragRef.current;
    if (!drag) return;
    const box = e.currentTarget.closest(".preview-pip") as HTMLElement | null;
    const w = box ? box.offsetWidth : 420;
    const h = box ? box.offsetHeight : 260;
    const next = clampPipPos(drag.originX + (e.clientX - drag.startX), drag.originY + (e.clientY - drag.startY), w, h);
    setPreviewPos(next);
  };

  const endPipDrag = () => {
    previewDragRef.current = null;
  };

  const fetchStaminaStatus = async () => {
    try {
      const res = await api<{ games: GameStaminaTelemetry[]; scheduler_running: boolean }>("/api/stamina/status");
      const nextGames = Array.isArray(res?.games) ? res.games : [];
      const running = Boolean(res?.scheduler_running);
      const sig = `${running}|${nextGames
        .map((g) => `${g.game_id}:${g.estimated_stamina}:${g.max_stamina}:${g.selected_target_id}:${g.schedule_enabled}:${g.seconds_to_full}:${g.seconds_to_next_point}:${g.last_run_status}:${g.phase_locked}`)
        .join(";")}`;
      if (sig === staminaSigRef.current) return;
      staminaSigRef.current = sig;
      setStaminaGames(nextGames);
      if (nextGames.length && !nextGames.some((g) => g.game_id === staminaSelectedGameId)) {
        setStaminaSelectedGameId(nextGames[0].game_id);
      }
      setStaminaSchedulerRunning(running);
    } catch {}
  };

  const fetchSingleGameStamina = async (gameId: string) => {
    if (!gameId) return;
    try {
      const res = await api<{ stamina: GameStaminaTelemetry }>(`/api/games/${encodeURIComponent(gameId)}/stamina`);
      if (res?.stamina) patchStaminaLocal(res.stamina);
    } catch {}
  };

  const patchStaminaLocal = (updated: GameStaminaTelemetry) => {
    setStaminaGames((prev) => {
      const idx = prev.findIndex((item) => item.game_id === updated.game_id);
      if (idx < 0) return [...prev, updated];
      const next = [...prev];
      next[idx] = updated;
      return next;
    });
  };

  const updateGameStamina = async (gameId: string, patch: Record<string, unknown>, toastTitle = "体力策略已保存") => {
    setStaminaBusy(true);
    try {
      const res = await api<{ stamina: GameStaminaTelemetry }>(`/api/games/${encodeURIComponent(gameId)}/stamina`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      if (res?.stamina) patchStaminaLocal(res.stamina);
      showToast(toastTitle, "success");
    } catch (err: any) {
      showToast("更新体力配置失败", "error", err?.message);
    } finally {
      setStaminaBusy(false);
    }
  };

  const calibrateGameStamina = async (gameId: string, fromCapture: boolean) => {
    setStaminaBusy(true);
    try {
      const payload = fromCapture
        ? { from_capture: true }
        : { current_stamina: Math.max(0, Number(staminaCalibrateInput || 0)), from_capture: false };
      const res = await api<{
        ok: boolean;
        source: string;
        stamina: GameStaminaTelemetry;
        recognized?: { current: number; max: number; next_point_in_seconds?: number | null };
        alignment?: { predicted_before?: number | null; observed?: number; error?: number | null; phase_locked?: boolean };
      }>(
        `/api/games/${encodeURIComponent(gameId)}/stamina/calibrate`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        }
      );
      if (res?.stamina) patchStaminaLocal(res.stamina);
      setStaminaCalibrateInput("");
      const errMsg =
        res?.alignment?.error !== null && res?.alignment?.error !== undefined
          ? ` · 离线偏差 ${res.alignment.error >= 0 ? `+${res.alignment.error}` : res.alignment.error} 点`
          : "";
      const phaseMsg = res?.stamina?.phase_locked ? " · 相位已锁定" : "";
      showToast(
        fromCapture ? "OCR 校准体力成功" : "已校准当前体力读数",
        "success",
        `${res.stamina.estimated_stamina}/${res.stamina.max_stamina}${phaseMsg}${errMsg}`
      );
    } catch (err: any) {
      showToast(fromCapture ? "OCR 识别体力失败" : "校准体力失败", "error", err?.message);
    } finally {
      setStaminaBusy(false);
    }
  };

  const addStaminaTargetOption = async (gameId: string) => {
    const cleanLabel = newStaminaTarget.label.trim();
    if (!cleanLabel) {
      showToast("请填写去向名称", "error");
      return;
    }
    const cleanId =
      newStaminaTarget.id.trim() ||
      `custom_${Date.now().toString(36)}`;
    setStaminaBusy(true);
    try {
      const res = await api<{ stamina: GameStaminaTelemetry }>(`/api/games/${encodeURIComponent(gameId)}/stamina/target-options`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ...newStaminaTarget,
          id: cleanId,
          label: cleanLabel,
          select: true,
        }),
      });
      if (res?.stamina) patchStaminaLocal(res.stamina);
      setNewStaminaTargetOpen(false);
      setNewStaminaTarget((prev) => ({ ...prev, id: "", label: "", description: "" }));
      showToast("已添加并选中自定义体力去向", "success", cleanLabel);
    } catch (err: any) {
      showToast("添加体力去向失败", "error", err?.message);
    } finally {
      setStaminaBusy(false);
    }
  };

  const runStaminaNow = async (gameId: string, targetId = "") => {
    setStaminaBusy(true);
    try {
      const res = await api<{ ok: boolean; summary: string; stamina: GameStaminaTelemetry }>(
        `/api/games/${encodeURIComponent(gameId)}/stamina/run-now`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ target_id: targetId, dry_run: false }),
        }
      );
      if (res?.stamina) patchStaminaLocal(res.stamina);
      showToast(res.ok ? "开始清体力" : "没有开始清体力", res.ok ? "success" : "warn", res.summary);
    } catch (err: any) {
      showToast("触发清体力失败", "error", err?.message);
    } finally {
      setStaminaBusy(false);
    }
  };

  const fetchStealthBarStatus = async () => {
    try {
      const res = await api<{ settings: { mode: string; position: string; opacity: number }; snapshot: any }>("/api/settings/stealth-bar");
      if (res?.settings) setStealthConfig(res.settings);
      if (res?.snapshot) setStealthSnap(res.snapshot);
    } catch {}
  };

  const saveStealthBarSettings = async (nextCfg?: { mode: string; position: string; opacity: number }) => {
    const payload = nextCfg || stealthConfig;
    try {
      const res = await api<{ settings: { mode: string; position: string; opacity: number }; snapshot: any }>("/api/settings/stealth-bar", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (res?.settings) setStealthConfig(res.settings);
      if (res?.snapshot) setStealthSnap(res.snapshot);
      showToast("主屏极简状态条已更新", "success", `模式：${res.settings.mode} · 位置：${res.settings.position}`);
    } catch {
      showToast("保存主屏状态条设置失败", "error");
    }
  };

  const addCombatStep = (expr: string, targetOverride?: "opener" | "loop") => {
    if (!combatProfile) return;
    const target = targetOverride || combatRotationTarget;
    if (target === "opener") {
      setCombatProfile({ ...combatProfile, opener_steps: [...combatProfile.opener_steps, expr] });
    } else {
      setCombatProfile({ ...combatProfile, loop_steps: [...combatProfile.loop_steps, expr] });
    }
  };

  const moveCombatStep = (index: number, delta: -1 | 1) => {
    if (!combatProfile) return;
    const list = combatRotationTarget === "opener" ? [...combatProfile.opener_steps] : [...combatProfile.loop_steps];
    const targetIdx = index + delta;
    if (targetIdx < 0 || targetIdx >= list.length) return;
    const [item] = list.splice(index, 1);
    list.splice(targetIdx, 0, item);
    setCombatProfile(
      combatRotationTarget === "opener"
        ? { ...combatProfile, opener_steps: list }
        : { ...combatProfile, loop_steps: list },
    );
  };

  const removeCombatStep = (index: number) => {
    if (!combatProfile) return;
    const list = combatRotationTarget === "opener" ? [...combatProfile.opener_steps] : [...combatProfile.loop_steps];
    list.splice(index, 1);
    setCombatProfile(
      combatRotationTarget === "opener"
        ? { ...combatProfile, opener_steps: list }
        : { ...combatProfile, loop_steps: list },
    );
  };

  const updateCombatStepValue = (index: number, nextExpr: string) => {
    if (!combatProfile) return;
    const list = combatRotationTarget === "opener" ? [...combatProfile.opener_steps] : [...combatProfile.loop_steps];
    list[index] = nextExpr;
    setCombatProfile(
      combatRotationTarget === "opener"
        ? { ...combatProfile, opener_steps: list }
        : { ...combatProfile, loop_steps: list },
    );
  };

  const testRunCombatProfile = async () => {
    if (!combatProfile || !game.id) return;
    setCombatBusy(true);
    try {
      await saveCombatProfile();
      showToast("正在试跑战斗轴", "info", `档案：${combatProfile.name}（请确保游戏在战斗中）`);
      await api("/api/steps/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          game_id: game.id,
          step_expr: `run_combat(profile="${combatProfile.id}", timeout_seconds=45)`,
          snap_back: false,
        }),
      });
      showToast("战斗轴试跑结束", "success", "可在【日志】页查看完整耗时与触发次数遥测。");
    } catch (error) {
      showToast("试跑战斗轴失败", "error", error instanceof Error ? error.message : "请检查捕获窗口是否已绑定");
    } finally {
      setCombatBusy(false);
    }
  };

  const blankCombatProfile = (gid: string, adapterId = "generic"): CombatProfile => {
    const adapter = combatAdapters.find((a) => a.id === adapterId) || combatAdapters[0];
    return {
      id: `${gid || "game"}_combat_01`,
      game_id: gid,
      name: "新配队战斗轴",
      description: "",
      enabled: true,
      adapter: adapterId,
      tempo: 1.0,
      auto_identify_squad: false,
      squad_scan_region: "",
      squad: adapter?.default_squad?.length
        ? adapter.default_squad.map((s) => ({ ...s }))
        : [
            { slot: 1, character_id: "", character_name: "", role: "main_dps", asset_id: "", skill_key: "1", ultimate_key: "1", combo_key: "E", basic_attack_key: "mouse_left", prefer_hold_ultimate: true },
            { slot: 2, character_id: "", character_name: "", role: "sub_dps", asset_id: "", skill_key: "2", ultimate_key: "2", combo_key: "E", basic_attack_key: "mouse_left", prefer_hold_ultimate: true },
            { slot: 3, character_id: "", character_name: "", role: "breaker", asset_id: "", skill_key: "3", ultimate_key: "3", combo_key: "E", basic_attack_key: "mouse_left", prefer_hold_ultimate: true },
            { slot: 4, character_id: "", character_name: "", role: "support", asset_id: "", skill_key: "4", ultimate_key: "4", combo_key: "E", basic_attack_key: "mouse_left", prefer_hold_ultimate: true },
          ],
      opener_steps: ['cast_slot(1, "skill")', "combo_link()"],
      loop_steps: ['cast_slot(1, "skill")', "combo_link()", 'cast_slot(2, "skill")', "combo_link()", "basic_attack(1.0)"],
      indicators: adapter?.default_indicators ? adapter.default_indicators.map((i) => ({ ...i })) : [],
      triggers: [],
      completion: {
        until_indicator_id: "",
        target_indicator_id: "target_alive",
        absent_confirmations: 2,
        min_loops: 1,
        max_loops: 10,
        max_duration_seconds: 90,
      },
    };
  };

  const loadCombatWorkspace = async (gid: string) => {
    if (!gid) return;
    try {
      const [adRes, profRes, charRes] = await Promise.all([
        api<{ adapters: CombatAdapterInfo[] }>("/api/combat/adapters"),
        api<{ profiles: CombatProfile[] }>(`/api/games/${encodeURIComponent(gid)}/combat-profiles`),
        api<{ characters: CharacterCatalogEntry[] }>(`/api/games/${encodeURIComponent(gid)}/characters`),
      ]);
      setCombatAdapters(adRes.adapters || []);
      setCombatProfiles(profRes.profiles || []);
      setCharacters(charRes.characters || []);
      setCombatProfile((prev) => {
        if (prev && prev.game_id === gid) {
          const updated = (profRes.profiles || []).find((p) => p.id === prev.id);
          if (updated) return updated;
        }
        return profRes.profiles?.[0] || null;
      });
      setCombatInspect(null);
    } catch {}
  };

  const saveCombatProfile = async () => {
    if (!combatProfile || !game.id) return;
    setCombatBusy(true);
    try {
      const res = await api<{ profile: CombatProfile }>(`/api/games/${encodeURIComponent(game.id)}/combat-profiles`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(combatProfile),
      });
      await loadCombatWorkspace(game.id);
      setCombatProfile(res.profile);
      showToast("战斗轴档案已保存", "success", `${res.profile.name} (${res.profile.id})`);
      setNote(`已保存战斗配队轴「${res.profile.name}」。`);
    } catch (error) {
      const msg = error instanceof Error ? error.message : "保存战斗档案失败";
      showToast("保存失败", "error", msg);
    } finally {
      setCombatBusy(false);
    }
  };

  const deleteCombatProfile = async (profileId: string) => {
    if (!game.id || !window.confirm(`确认删除战斗档案「${profileId}」？`)) return;
    setCombatBusy(true);
    try {
      await api(`/api/games/${encodeURIComponent(game.id)}/combat-profiles/${encodeURIComponent(profileId)}`, { method: "DELETE" });
      setCombatProfile(null);
      await loadCombatWorkspace(game.id);
      showToast("已删除战斗档案", "info", profileId);
    } catch (error) {
      showToast("删除失败", "error", error instanceof Error ? error.message : "未知错误");
    } finally {
      setCombatBusy(false);
    }
  };

  const inspectCombatFrame = async () => {
    if (!combatProfile || !game.id) return;
    setCombatBusy(true);
    try {
      await saveCombatProfile();
      const res = await api<CombatInspectResult>(
        `/api/games/${encodeURIComponent(game.id)}/combat-profiles/${encodeURIComponent(combatProfile.id)}/inspect-frame`,
        { method: "POST" },
      );
      setCombatInspect(res);
      showToast("HUD 感知测试完成", "success", `共检测 ${res.readings.length} 个指标 (${res.frame_size})`);
    } catch (error) {
      showToast("感知测试失败", "error", error instanceof Error ? error.message : "请先绑定捕获窗口");
    } finally {
      setCombatBusy(false);
    }
  };

  const importMacroToCombatLoop = async () => {
    if (!combatProfile) return;
    setCombatBusy(true);
    try {
      const res = await api<{ source_count: number; combat_steps: string[] }>("/api/combat/quantize-macro", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ quantize_grid: 0.05 }),
      });
      if (!res.combat_steps.length) {
        showToast("暂无可用宏录制数据", "warn", "请先在【脚本】页用 Alt+F9 录制一遍战斗操作。");
        return;
      }
      setCombatProfile({ ...combatProfile, loop_steps: res.combat_steps });
      showToast("已转换宏录制为战斗轴", "success", `提取 ${res.combat_steps.length} 条循环步骤`);
    } catch (error) {
      showToast("宏转换失败", "error", error instanceof Error ? error.message : "失败");
    } finally {
      setCombatBusy(false);
    }
  };

  const identifyCharactersNow = async (gid: string) => {
    if (!gid) return;
    try {
      const res = await api<{
        frame_size: string;
        squad_ids: string[];
        matched: Array<{ character_id: string; character_name: string; role: string; slot?: number; confidence: number }>;
      }>(`/api/games/${encodeURIComponent(gid)}/characters/identify`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ threshold: 0.78 }),
      });
      setCharIdentifyResult(res);
      if (res.matched.length) {
        showToast("识别到人物角色", "success", res.matched.map((m) => m.character_name).join(" / "));
      } else {
        showToast("未匹配到人物素材", "info", "请先在素材库把角色头像归类到「人物识别」。");
      }
    } catch (error) {
      showToast("人物识别失败", "error", error instanceof Error ? error.message : "请先绑定捕获窗口");
    }
  };

  const saveAssetClassification = async () => {
    if (!editingAsset || !assetGameId) return;
    const targetId = editingAsset.id || editingAsset.path.replace(/^asset:\/\//, "");
    try {
      await api(`/api/games/${encodeURIComponent(assetGameId)}/assets/${encodeURIComponent(targetId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          category: editingAsset.category || "ui",
          name: editingAsset.name,
          character_id: editingAsset.character_id || "",
          character_name: editingAsset.character_name || "",
          role: editingAsset.role || "",
          variant: editingAsset.variant || "",
          move_to_category_dir: true,
        }),
      });
      setEditingAsset(null);
      await loadAssets(assetGameId);
      await loadCombatWorkspace(assetGameId);
      showToast("素材分类已整理更新", "success");
    } catch (error) {
      showToast("更新素材属性失败", "error", error instanceof Error ? error.message : "未知错误");
    }
  };

  const fetchSystemUpdates = async (fetchRemote = false) => {
    if (fetchRemote) setSystemBusy("checking");
    try {
      const endpoint = fetchRemote ? "/api/system/updates/check" : "/api/system/updates";
      const res = await api<SystemUpdateStatus>(endpoint, fetchRemote ? { method: "POST" } : undefined);
      setSystemStatus(res);
      if (fetchRemote) {
        if (res.has_any_update) {
          showToast("检测到可应用更新", "info", res.summary);
        } else {
          showToast("已是最新状态", "success", res.summary);
        }
        setNote(`更新检查完成：${res.summary}`);
      }
    } catch (error) {
      if (fetchRemote) {
        const msg = error instanceof Error ? error.message : "检查更新失败";
        showToast("检查更新失败", "error", msg);
        setNote(msg);
      }
    } finally {
      if (fetchRemote) setSystemBusy(null);
    }
  };

  const waitForRestartAndReload = async (previousBootId: string) => {
    setRestartingWaitText("正在等待旧服务清理资源并启动新实例...");
    const deadline = Date.now() + 35000;
    let sawDisconnect = false;
    await new Promise((r) => setTimeout(r, 700));
    while (Date.now() < deadline) {
      try {
        const resp = await fetch(`/api/system/info?_t=${Date.now()}`, { cache: "no-store" });
        if (resp.ok) {
          const info = (await resp.json()) as { boot_id?: string; version?: string };
          if ((info.boot_id && info.boot_id !== previousBootId) || sawDisconnect) {
            setRestartingWaitText("新服务已就绪，正在自动刷新控制台...");
            setTimeout(() => window.location.reload(), 350);
            return;
          }
        }
      } catch {
        sawDisconnect = true;
        setRestartingWaitText("服务正在重启过渡中，等待 8787 端口恢复...");
      }
      await new Promise((r) => setTimeout(r, 450));
    }
    setSystemBusy(null);
    setRestartingWaitText("");
    showToast("等待重启超时", "warn", "请检查本地控制台窗口或手动刷新页面。");
  };

  const restartWebUiService = async (force = false) => {
    if (!force && execStatus.is_running) {
      const confirmed = window.confirm("当前仍有脚本或任务正在执行，强制重启将立即中断执行。确认继续重启吗？");
      if (!confirmed) return;
      force = true;
    }
    setSystemBusy("restarting");
    setRestartingWaitText("已下发重启指令，正在安全退出当前实例...");
    try {
      const res = await api<{ restarting: boolean; previous_boot_id: string }>("/api/system/restart", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ force }),
      });
      setHealth(null);
      await waitForRestartAndReload(res.previous_boot_id || systemStatus?.boot_id || "");
    } catch (error) {
      setSystemBusy(null);
      setRestartingWaitText("");
      const msg = error instanceof Error ? error.message : "触发重启失败";
      if (!force && /运行|执行/.test(msg)) {
        const confirmForce = window.confirm(`${msg}\n\n是否强制重启？`);
        if (confirmForce) {
          void restartWebUiService(true);
          return;
        }
      }
      showToast("重启失败", "error", msg);
      setNote(msg);
    }
  };

  const applySystemUpdates = async (options: { pull_git?: boolean; rebuild_frontend?: boolean; restart_after?: boolean }) => {
    setSystemBusy("applying");
    setNote(options.pull_git ? "正在拉取 Git 更新并编译前端资源..." : "正在编译前端静态资源...");
    try {
      const res = await api<{
        updated: boolean;
        status: SystemUpdateStatus;
        restart?: { restarting: boolean; previous_boot_id?: string; blocked?: boolean; reason?: string };
      }>("/api/system/updates/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(options),
      });
      setSystemStatus(res.status);
      if (res.restart?.restarting) {
        setSystemBusy("restarting");
        setHealth(null);
        await waitForRestartAndReload(res.restart.previous_boot_id || res.status.boot_id || "");
        return;
      }
      if (res.restart?.blocked) {
        showToast("更新已应用，但暂未重启", "warn", res.restart.reason || "请稍后手动重启。");
      } else {
        showToast("更新已应用", "success", res.status.summary);
      }
      setNote(res.status.summary);
    } catch (error) {
      const msg = error instanceof Error ? error.message : "应用更新失败";
      showToast("应用更新失败", "error", msg);
      setNote(msg);
    } finally {
      setSystemBusy((curr) => (curr === "applying" ? null : curr));
    }
  };

  const fetchGameProcesses = async () => {
    try {
      const res = await api<{ processes: GameProcessEntry[] }>("/api/games/processes");
      const next = Array.isArray(res.processes) ? res.processes : [];
      const sig = next
        .map((p) => `${p.game_id}:${p.running}:${p.installed}:${p.pids.length}:${p.pids[0] || ""}:${Math.round(p.memory_mb)}:${p.on_virtual_display}`)
        .join("|");
      if (sig === gameProcsSigRef.current) return;
      gameProcsSigRef.current = sig;
      setGameProcesses(next);
    } catch {}
  };

  const terminateGameProcess = async (gameId: string, label: string) => {
    setGameProcBusyId(gameId);
    try {
      const res = await api<{ terminated: boolean; process_name: string }>(`/api/games/${encodeURIComponent(gameId)}/terminate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ force: true, tree: true }),
      });
      setNote(
        res.terminated
          ? `已关闭游戏「${label}」(${res.process_name}) 并清理关联虚拟屏/捕获。`
          : `游戏「${label}」(${res.process_name}) 当前已不在运行。`,
      );
      await Promise.all([fetchGameProcesses(), fetchVddStatus()]);
      const ps = await api<{ processes: Source[] }>("/api/processes");
      setSources(ps.processes);
      const cap = await api<CaptureStatus>("/api/capture/status");
      setSelected(cap.selected);
      if (!cap.selected) setPreview("");
    } catch (error) {
      setNote(error instanceof Error ? error.message : `关闭游戏「${label}」失败。`);
    } finally {
      setGameProcBusyId("");
    }
  };

  // 409 有两种：已经在跑，或安静模式没有虚拟屏。后一种要给出去处
  const quietProblemOf = async (error: unknown): Promise<string> => {
    if (!(error instanceof HttpError) || error.status !== 409) return "";
    const info = await request<unknown>("/api/settings/quiet").then(parseQuietInfo, () => null);
    return info?.supported && info.problem && info.problem === error.message ? info.problem : "";
  };

  const openVddSettings = () => {
    setQuietBlocked(null);
    switchView("设置");
    window.setTimeout(() => document.getElementById("virtual-display")?.scrollIntoView({ block: "start" }), 0);
  };

  const launchGameById = async (gameId: string, label: string) => {
    setGameProcBusyId(gameId);
    try {
      setQuietBlocked(null);
      const res = await request<{ pid: number; capture_bound?: boolean; capture_error?: string; launch_script?: string; name?: string }>(`/api/games/${encodeURIComponent(gameId)}/launch`, {
        method: "POST",
      });
      setNote(
        res.launch_script
          ? `正在用脚本「${res.name || res.launch_script}」启动「${label}」，进度看日志。`
          : `已启动「${label}」（PID ${res.pid || 0}，${res.capture_bound ? "已绑定窗口" : "还没等到游戏窗口，未绑定"}）。`,
      );
      await Promise.all([fetchGameProcesses(), fetchVddStatus()]);
      const ps = await api<{ processes: Source[] }>("/api/processes");
      setSources(ps.processes);
    } catch (error) {
      setNote(error instanceof Error ? error.message : `启动「${label}」失败。`);
      const problem = await quietProblemOf(error);
      if (problem) {
        setQuietBlocked({ name: label, problem });
        return;
      }
      showToast(`启动「${label}」失败`, "error", error instanceof Error ? error.message : undefined);
    } finally {
      setGameProcBusyId("");
    }
  };

  const gotoScreen = async (gameId: string, label: string, screen: string) => {
    try {
      setQuietBlocked(null);
      const res = await sendJson<{ name: string }>(`/api/games/${encodeURIComponent(gameId)}/goto`, "POST", { screen });
      setNote(`「${label}」正在${res.name}，进度看日志，随时可以停止。`);
    } catch (error) {
      const problem = await quietProblemOf(error);
      if (problem) {
        setQuietBlocked({ name: label, problem });
        return;
      }
      showToast("没有开始", "error", error instanceof Error ? error.message : undefined);
    }
  };

  const bindGameWindow = async (entry: GameProcessEntry) => {
    const win = entry.windows[0];
    if (!win) return;
    await selectSource(win);
    await fetchGameProcesses();
  };

  const moveGameWindowToVdd = async (entry: GameProcessEntry) => {
    const win = entry.windows[0];
    if (!win?.hwnd) return;
    setGameProcBusyId(entry.game_id);
    try {
      await api("/api/capture/auto-bind", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ game_id: entry.game_id, process_name: entry.process_name, wait_seconds: 3 }),
      });
      await api("/api/windows/move-to-monitor", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ hwnd: win.hwnd, monitor_index: 1 }),
      });
      setNote(`已将「${entry.name}」窗口移至独立虚拟屏。`);
      await Promise.all([fetchGameProcesses(), fetchVddStatus()]);
    } catch (error) {
      setNote(error instanceof Error ? error.message : `移动「${entry.name}」至虚拟屏失败，请先确保已安装/启用虚拟屏。`);
    } finally {
      setGameProcBusyId("");
    }
  };

  const fetchVddStatus = async () => {
    try {
      const res = await api<VddStatus>("/api/vdd/status");
      setVddStatus(res);
    } catch {}
  };

  const installVddDriver = async () => {
    if (vddBusy) return;
    setVddBusy(true);
    setNote("正在下载并静默安装 Parsec 独立虚拟显示器驱动，如弹出 UAC 请允许...");
    try {
      const res = await api<VddStatus & { already_installed?: boolean }>("/api/vdd/install", { method: "POST" });
      setVddStatus(res);
      const msg = res.already_installed ? "Parsec 虚拟屏驱动已处于就绪状态。" : "Parsec 独立虚拟屏驱动安装成功。";
      setNote(msg);
      showToast(msg, "success");
    } catch (e: any) {
      const msg = e?.message || String(e);
      setNote(`虚拟屏驱动安装失败: ${msg}`);
      showToast("虚拟屏驱动安装失败", "error", msg);
    } finally {
      setVddBusy(false);
    }
  };

  const addVddDisplay = async () => {
    if (vddBusy) return;
    setVddBusy(true);
    try {
      const res = await api<{ added: boolean; vdd_index: number; resolution: string; monitors: VddMonitorInfo[] }>(
        "/api/vdd/displays",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ resolution: vddResolution, refresh_rate: 60, auto_install: true }),
        },
      );
      await fetchVddStatus();
      setNote(`已挂载独立虚拟屏 (index=${res.vdd_index}, ${res.resolution})。`);
      showToast("已创建独立虚拟屏", "success", res.resolution);
    } catch (e: any) {
      const msg = e?.message || String(e);
      setNote(`创建虚拟屏失败: ${msg}`);
      showToast("创建虚拟屏失败", "error", msg);
    } finally {
      setVddBusy(false);
    }
  };

  const removeVddDisplays = async () => {
    if (vddBusy) return;
    setVddBusy(true);
    try {
      await api("/api/vdd/displays/all", { method: "DELETE" });
      await fetchVddStatus();
      setNote("已卸载全部 GameSight 托管虚拟屏。");
      showToast("已卸载虚拟屏", "info");
    } catch (e: any) {
      const msg = e?.message || String(e);
      setNote(`卸载虚拟屏失败: ${msg}`);
      showToast("卸载虚拟屏失败", "error", msg);
    } finally {
      setVddBusy(false);
    }
  };

  const toggleGlobalVirtualDisplay = async () => {
    const next = !execStatus.virtual_display;
    try {
      const res = await api<{ virtual_display: boolean; status: ExecutionStatus }>("/api/execution/virtual-display", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: next }),
      });
      setExecStatus(res.status);
      setNote(res.virtual_display ? "已开启全局独立虚拟屏隔离模式。" : "已关闭全局独立虚拟屏隔离模式。");
      showToast(res.virtual_display ? "已开启虚拟屏隔离" : "已关闭虚拟屏隔离", "info");
    } catch (e: any) {
      showToast("切换失败", "error", e?.message || String(e));
    }
  };

  const toggleSnapBack = async () => {
    const next = !execStatus.snap_back;
    try {
      const res = await api<{ snap_back: boolean; status: ExecutionStatus }>("/api/execution/snap-back", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: next }),
      });
      setExecStatus(res.status);
      setNote(res.snap_back ? "已开启瞬时借用焦点并自动归还 (Snap-Back)。" : "已关闭 Snap-Back。");
      showToast(res.snap_back ? "已开启 Snap-Back" : "已关闭 Snap-Back", "info");
    } catch (e: any) {
      showToast("切换失败", "error", e?.message || String(e));
    }
  };

  const escapeFocusToPrimary = async () => {
    try {
      await api("/api/execution/escape", { method: "POST" });
      setNote("已触发紧急逃脱：解除锁鼠并把焦点归还主屏工作窗口。");
      showToast("已解除锁鼠并归位", "success");
    } catch (e: any) {
      showToast("逃脱操作失败", "error", e?.message || String(e));
    }
  };

  const moveSelectedToVirtualDisplay = async () => {
    if (!selected) return;
    try {
      const res = await api<{ moved: boolean; monitor?: VddMonitorInfo }>("/api/windows/move-to-monitor", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ hwnd: selected.hwnd, hide_from_taskbar: true }),
      });
      await fetchVddStatus();
      setNote(`已将「${selected.label}」移至独立副屏 ${res.monitor?.device_name || ""}（关闭后自动回收托管虚拟屏）。`);
      showToast("已移至独立虚拟屏", "success", res.monitor?.device_name);
    } catch (e: any) {
      const msg = e?.message || String(e);
      setNote(`移至虚拟屏失败: ${msg}`);
      showToast("移至虚拟屏失败", "error", msg);
    }
  };

  const togglePauseCurrentExecution = async () => {
    try {
      const res = await api<{ success: boolean; status: ExecutionStatus }>("/api/execution/toggle-pause", {
        method: "POST",
      });
      setExecStatus(res.status);
      if (res.status.is_paused) {
        setNote(`⏸️ 自动化流程已暂停 (按 ${hotkeys.pause_label || "F7"} 或点击继续以恢复)`);
        showToast("执行已暂停", "warn", `按 ${hotkeys.pause_label || "F7"} 恢复`);
      } else {
        setNote("▶️ 自动化流程已恢复继续执行。");
        showToast("执行已恢复", "info");
      }
    } catch (e: any) {
      setNote(`切换暂停状态失败: ${e?.message || String(e)}`);
      showToast("操作失败", "error", e?.message || String(e));
    }
  };
  const scrollVelocityRef = useRef<number>(0);

  const showToast = (title: string, type: ToastItem["type"] = "success", description?: string) => {
    const id = `${Date.now()}-${Math.random()}`;
    setToasts((prev) => [...prev.slice(-3), { id, type, title, description }]);
    setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 2800);
  };



  const stepElementsRef = useRef<Map<string, HTMLElement>>(new Map());
  const stepsContainerRef = useRef<HTMLDivElement | null>(null);
  const [selectedStepIds, setSelectedStepIds] = useState<string[]>([]);
  const lastSelectedStepIdRef = useRef<string | null>(null);
  const [stepContextMenu, setStepContextMenu] = useState<StepContextMenuState | null>(null);
  const [clipboardSteps, setClipboardSteps] = useState<Step[]>([]);
  const [isMarqueeSelecting, setIsMarqueeSelecting] = useState<boolean>(false);
  const marqueeStartRef = useRef<{ x: number; y: number } | null>(null);
  const marqueeInitialSelectionRef = useRef<string[]>([]);
  const isDraggingMarqueeRef = useRef<boolean>(false);
  const [marqueeBox, setMarqueeBox] = useState<{ left: number; top: number; width: number; height: number } | null>(null);
  const [batchRunningIndices, setBatchRunningIndices] = useState<number[]>([]);
  const stepPositionsRef = useRef<Map<string, number>>(new Map());
  const prevStepOrderRef = useRef<string>("");

  const snapshotStepPositions = () => {
    const map = new Map<string, number>();
    stepElementsRef.current.forEach((el, id) => {
      if (el) {
        map.set(id, el.getBoundingClientRect().top);
      }
    });
    stepPositionsRef.current = map;
  };

  useLayoutEffect(() => {
    const currentOrder = script.steps.map((s) => s.id).join(",");
    const prevOrder = prevStepOrderRef.current;
    prevStepOrderRef.current = currentOrder;

    // 关键优化：如果步骤的结构顺序/数量未变（仅在编辑框中输入参数），完全跳过 FLIP 动画，避免触发滚动或输入抖动
    if (currentOrder === prevOrder) {
      snapshotStepPositions();
      return;
    }

    const prevPositions = stepPositionsRef.current;
    if (!prevPositions || prevPositions.size === 0) {
      snapshotStepPositions();
      return;
    }

    const animations: Array<() => void> = [];

    stepElementsRef.current.forEach((el, id) => {
      if (!el) return;
      const newTop = el.getBoundingClientRect().top;
      const oldTop = prevPositions.get(id);

      if (oldTop !== undefined && Math.abs(oldTop - newTop) > 1) {
        const deltaY = oldTop - newTop;
        el.style.transform = `translateY(${deltaY}px)`;
        el.style.transition = "none";

        animations.push(() => {
          el.style.transform = "";
          el.style.transition = "transform 260ms cubic-bezier(0.16, 1, 0.3, 1)";
        });
      } else if (oldTop === undefined) {
        el.style.opacity = "0";
        el.style.transform = "scale(0.96) translateY(-8px)";
        el.style.transition = "none";

        animations.push(() => {
          el.style.opacity = "1";
          el.style.transform = "";
          el.style.transition = "opacity 220ms ease, transform 260ms cubic-bezier(0.16, 1, 0.3, 1)";
        });
      }
    });

    snapshotStepPositions();

    if (animations.length > 0) {
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          animations.forEach((fn) => fn());
        });
      });
    }
  }, [script.steps]);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [task, setTask] = useState<Task>(blankTask());
  const [pipelineScriptToAdd, setPipelineScriptToAdd] = useState<string>("");
  const [sources, setSources] = useState<Source[]>([]);
  const [selected, setSelected] = useState<Source | null>(null);
  useSelectedSource(selected, setSelected);
  const [hudTarget, setHudTarget] = useState<number | null>(null);
  const [captureFps, setCaptureFps] = useState(30);
  const [note, setNote] = useState("正在连接本地服务。");
  const [preview, setPreview] = useState("");
  const [game, setGame] = useState<Game>(blankGame());
  const [assets, setAssets] = useState<Asset[]>([]);
  const [assetGameId, setAssetGameId] = useState("");
  const [assetLoading, setAssetLoading] = useState(false);
  const [assetPickerStep, setAssetPickerStep] = useState<number | null>(null);
  const [capturingChordStep, setCapturingChordStep] = useState<number | null>(null);
  const [capturingKeyStep, setCapturingKeyStep] = useState<number | null>(null);
  const [dropInsertIndex, setDropInsertIndex] = useState<number | null>(null);
  const [dropInsertSide, setDropInsertSide] = useState<"top" | "bottom" | null>(null);
  const [runningStepDebugIndex, setRunningStepDebugIndex] = useState<number | null>(null);
  const [inlineAddIndex, setInlineAddIndex] = useState<number | null>(null);
  const [draggingStep, setDraggingStep] = useState<number | null>(null);

  // 拖拽边缘自动滚动引擎 (严格限制仅在拖拽卡片时激活)
  useEffect(() => {
    let animId: number;
    const stepScroll = () => {
      if (scrollVelocityRef.current !== 0 && (draggingStep !== null || dragSourceId.current !== null)) {
        window.scrollBy(0, scrollVelocityRef.current);
        const editorForm = document.querySelector(".editor form") as HTMLElement;
        if (editorForm) {
          editorForm.scrollTop += scrollVelocityRef.current;
        }
      } else if (scrollVelocityRef.current !== 0) {
        scrollVelocityRef.current = 0;
      }
      animId = requestAnimationFrame(stepScroll);
    };
    animId = requestAnimationFrame(stepScroll);
    return () => cancelAnimationFrame(animId);
  }, [draggingStep]);

  useEffect(() => {
    const handleGlobalDragOver = (e: DragEvent) => {
      if (draggingStep === null && !dragSourceId.current) {
        scrollVelocityRef.current = 0;
        return;
      }
      const EDGE_THRESHOLD = 90;
      const MAX_SPEED = 18;
      const clientY = e.clientY;
      const vh = window.innerHeight;

      if (clientY < EDGE_THRESHOLD) {
        const ratio = 1 - clientY / EDGE_THRESHOLD;
        scrollVelocityRef.current = -Math.max(4, ratio * MAX_SPEED);
      } else if (clientY > vh - EDGE_THRESHOLD) {
        const ratio = 1 - (vh - clientY) / EDGE_THRESHOLD;
        scrollVelocityRef.current = Math.max(4, ratio * MAX_SPEED);
      } else {
        scrollVelocityRef.current = 0;
      }
    };

    const handleGlobalDragEnd = () => {
      scrollVelocityRef.current = 0;
    };

    window.addEventListener("dragover", handleGlobalDragOver);
    window.addEventListener("dragend", handleGlobalDragEnd);
    window.addEventListener("drop", handleGlobalDragEnd);
    return () => {
      window.removeEventListener("dragover", handleGlobalDragOver);
      window.removeEventListener("dragend", handleGlobalDragEnd);
      window.removeEventListener("drop", handleGlobalDragEnd);
    };
  }, [draggingStep]);
  const [macroStatus, setMacroStatus] = useState<MacroStatus>(emptyMacroStatus);
  const [logs, setLogs] = useState<LogItem[]>([]);
  const [logDate, setLogDate] = useState<string>("today");
  const [logArchives, setLogArchives] = useState<LogArchive[]>([]);
  const [logCategory, setLogCategory] = useState<string>("ALL");
  const [logLevel, setLogLevel] = useState<string>("ALL");
  const [logSearch, setLogSearch] = useState<string>("");
  const [autoScrollLogs, setAutoScrollLogs] = useState<boolean>(true);
  const [cropModalOpen, setCropModalOpen] = useState<boolean>(false);
  const [runRequest, setRunRequest] = useState<RunRequest | null>(null);
  const [runsFocus, setRunsFocus] = useState<RunsFocus>({ gameId: "", runId: "" });
  const [loadState, setLoadState] = useState<"loading" | "ready" | "failed">("loading");
  const [refreshCount, setRefreshCount] = useState(0);
  const [focusedAsset, setFocusedAsset] = useState("");
  const gameIds = useMemo(() => games.map((item) => item.id), [games]);
  const screens = useScreens(gameIds, refreshCount);
  /** 这个游戏能走到的画面；规则没读到时是空的 */
  const screenChoices = (gameId: string): ScreenRule[] => {
    const loaded = screens[gameId];
    return loaded?.state === "ready" ? destinationsOf(loaded.data) : [];
  };
  const finishField = (gameId: string, value: string | undefined, onChange: (next: string) => void, hint: string) => {
    const choices = screenChoices(gameId);
    if (!choices.length && !value) return null;
    return (
      <label>
        跑完回到（可选）
        <select value={value || ""} title={hint} onChange={(e) => onChange(e.target.value)}>
          <option value="">不动，停在哪算哪</option>
          {value && !choices.some((rule) => rule.id === value) && <option value={value}>{value}</option>}
          {choices.map((rule) => (
            <option key={rule.id} value={rule.id}>
              {rule.name}{rule.calibrated === false ? "（没在真机核对过）" : ""}
            </option>
          ))}
        </select>
        <small>{hint}</small>
      </label>
    );
  };
  const links = useMemo(() => {
    const rules: Record<string, ScreenRule[]> = {};
    for (const [id, loaded] of Object.entries(screens)) if (loaded.state === "ready") rules[id] = loaded.data;
    return buildLinks(games, scripts, tasks, staminaGames, rules);
  }, [games, scripts, tasks, staminaGames, screens]);
  const scriptNames = useMemo(() => new Map(scripts.map((item) => [item.id, item.name || item.id])), [scripts]);
  const [cropImageUrl, setCropImageUrl] = useState<string>("");
  const [cropTargetGameId, setCropTargetGameId] = useState<string>("");
  const [cropStepIndex, setCropStepIndex] = useState<number | null>(null);
  const [cropRect, setCropRect] = useState<{ x: number; y: number; w: number; h: number } | null>(null);
  const [cropDragStart, setCropDragStart] = useState<{ x: number; y: number } | null>(null);
  const [cropFilename, setCropFilename] = useState<string>("");
  const cropImageRef = useRef<HTMLImageElement | null>(null);
  const pickerFileInputRef = useRef<HTMLInputElement | null>(null);
  const toolsFileInputRef = useRef<HTMLInputElement | null>(null);
  const [osd, setOsd] = useState<Osd>({
    process_name: "msedge.exe",
    backend: "d3d11",
    enabled: false,
    label: "",
  });
  const [hud, setHud] = useState<HudSettings>({
    width: 340,
    height: 104,
    font_size: 16,
    acrylic_opacity: 10,
    background_opacity: 78,
    blur_strength: 1,
  });

  const switchView = (targetView: View) => {
    setView(targetView);
    try {
      localStorage.setItem("gamesight_active_view", targetView);
    } catch {}
    window.scrollTo({ top: 0, left: 0, behavior: "instant" });
    if (targetView === "游戏" && game.id) {
      void loadCombatWorkspace(game.id);
      void loadAssets(game.id);
      void fetchSingleGameStamina(game.id);
    }
    if (targetView === "设置" || targetView === "进程") void fetchVddStatus();
    if (targetView === "设置") void fetchSystemUpdates(false);
    if (targetView === "设置") void fetchStealthBarStatus();
    if (targetView === "概览" || targetView === "游戏") void fetchStaminaStatus();
    if (targetView === "概览" || targetView === "预览" || targetView === "游戏" || targetView === "进程") void fetchGameProcesses();
    if (targetView === "日志") void fetchLogs();
  };

  useEffect(() => {
    window.scrollTo({ top: 0, left: 0, behavior: "instant" });
  }, [view, script.id, task.id]);

  const fetchLogs = async (overrideDate?: string) => {
    const targetDate = overrideDate !== undefined ? overrideDate : logDate;
    try {
      if (targetDate === "today") {
        const res = await api<{ logs: LogItem[] }>(
          `/api/logs?limit=300&category=${encodeURIComponent(logCategory)}&level=${encodeURIComponent(logLevel)}`
        );
        setLogs(res.logs);
      } else {
        const res = await api<{ logs: LogItem[] }>(
          `/api/logs/archives/${encodeURIComponent(targetDate)}?limit=500&category=${encodeURIComponent(logCategory)}&level=${encodeURIComponent(logLevel)}&search=${encodeURIComponent(logSearch)}`
        );
        setLogs(res.logs);
      }
      void api<{ archives: LogArchive[] }>("/api/logs/archives").then((res) => {
        if (res?.archives) setLogArchives(res.archives);
      });
    } catch {}
  };

  const clearLogs = async () => {
    try {
      await api("/api/logs/clear", { method: "POST" });
      setLogs([]);
      setNote("已清空控制台日志。");
    } catch {
      setNote("清空日志失败。");
    }
  };


  // ========== 动作列表多选、框选与右键菜单相关操作 ==========
  const clearSelection = () => {
    setSelectedStepIds([]);
    lastSelectedStepIdRef.current = null;
  };

  const selectAllSteps = () => {
    setSelectedStepIds(script.steps.map((s) => s.id));
  };

  const handleStepClick = (e: React.MouseEvent, stepId: string, index: number) => {
    if (isDraggingMarqueeRef.current) return;
    const target = e.target as HTMLElement;
    const targetTag = target.tagName.toLowerCase();
    if (["input", "select", "button", "textarea", "a", "option", "kbd"].includes(targetTag) || target.closest("button, select, input, textarea, a, .step-rail")) {
      return;
    }

    if (e.ctrlKey || e.metaKey) {
      // Ctrl/Meta 多选切换
      setSelectedStepIds((prev) =>
        prev.includes(stepId) ? prev.filter((id) => id !== stepId) : [...prev, stepId]
      );
      lastSelectedStepIdRef.current = stepId;
    } else if (e.shiftKey) {
      // Shift 连续范围多选
      if (!lastSelectedStepIdRef.current) {
        setSelectedStepIds([stepId]);
        lastSelectedStepIdRef.current = stepId;
      } else {
        const lastIdx = script.steps.findIndex((s) => s.id === lastSelectedStepIdRef.current);
        const start = Math.min(lastIdx >= 0 ? lastIdx : index, index);
        const end = Math.max(lastIdx >= 0 ? lastIdx : index, index);
        const rangeIds = script.steps.slice(start, end + 1).map((s) => s.id);
        setSelectedStepIds(Array.from(new Set([...selectedStepIds, ...rangeIds])));
      }
    } else {
      // 普通点击：单选
      setSelectedStepIds([stepId]);
      lastSelectedStepIdRef.current = stepId;
    }
  };

  const handleStepContextMenu = (e: React.MouseEvent, stepId: string, index: number) => {
    e.preventDefault();
    e.stopPropagation();

    // 如果右键点击的卡片不在当前多选集合中，则将其设为唯一选中
    if (!selectedStepIds.includes(stepId)) {
      setSelectedStepIds([stepId]);
      lastSelectedStepIdRef.current = stepId;
    }

    // 智能计算菜单位置，防止超出视口右侧或底部
    const menuWidth = 200;
    const menuHeight = 280;
    const x = Math.min(e.clientX, window.innerWidth - menuWidth - 10);
    const y = Math.min(e.clientY, window.innerHeight - menuHeight - 10);

    setStepContextMenu({
      visible: true,
      x: Math.max(10, x),
      y: Math.max(10, y),
      targetIndex: index,
      targetId: stepId,
    });
  };

  // 批量执行所选动作
  const runSelectedSteps = async () => {
    const targets = script.steps
      .map((s, idx) => ({ step: s, index: idx }))
      .filter((item) => selectedStepIds.includes(item.step.id));
    if (!targets.length) {
      showToast("请先选择要执行的动作", "warn");
      return;
    }
    setStepContextMenu(null);
    showToast(`开始批量执行 ${targets.length} 项动作`, "info");

    for (let i = 0; i < targets.length; i++) {
      const item = targets[i];
      const expr = encodeStep(item.step);
      if (!expr) continue;
      setRunningStepDebugIndex(item.index);
      setBatchRunningIndices([item.index]);
      setNote(`[批量执行 ${i + 1}/${targets.length}] 运行动作: ${expr}`);
      try {
        const res = await api<{ success: boolean; step_expr: string }>("/api/scripts/step/run", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            step_expr: expr,
            game_id: script.scope === "game" ? script.game_id : "",
          }),
        });
        if (!res.success) {
          showToast(`动作 [${item.index + 1}] 执行未完成`, "warn", expr);
          break;
        }
      } catch (err: any) {
        showToast(`动作 [${item.index + 1}] 执行失败`, "error", err?.message || String(err));
        break;
      }
    }
    setRunningStepDebugIndex(null);
    setBatchRunningIndices([]);
    setNote(`批量执行已结束。`);
  };

  // 复制所选动作
  const copySelectedSteps = () => {
    const targets = script.steps.filter((s) => selectedStepIds.includes(s.id));
    if (!targets.length) return;
    setClipboardSteps(targets);
    try {
      navigator.clipboard.writeText(JSON.stringify(targets, null, 2));
    } catch {}
    setStepContextMenu(null);
    showToast(`已复制 ${targets.length} 项动作`, "success");
  };

  // 粘贴动作
  const pasteSteps = async (targetIndex?: number) => {
    let toPaste: Step[] = clipboardSteps;
    if (!toPaste.length) {
      try {
        const text = await navigator.clipboard.readText();
        const parsed = JSON.parse(text);
        if (Array.isArray(parsed) && parsed.length && parsed[0].kind) {
          toPaste = parsed;
        }
      } catch {}
    }
    if (!toPaste.length) {
      showToast("剪贴板中无有效动作", "warn");
      return;
    }

    snapshotStepPositions();
    const clonedList: Step[] = toPaste.map((s) => ({
      id: `${Date.now()}-${Math.random()}`,
      kind: s.kind,
      params: { ...s.params },
    }));

    const steps = [...script.steps];
    const insertAt = targetIndex !== undefined ? targetIndex + 1 : steps.length;
    steps.splice(insertAt, 0, ...clonedList);
    setScript({ ...script, steps });
    setSelectedStepIds(clonedList.map((s) => s.id));
    setStepContextMenu(null);
    showToast(`已成功粘贴 ${clonedList.length} 项动作`, "success");
  };

  // 克隆所选动作
  const duplicateSelectedSteps = (targetIndex?: number) => {
    const targets = script.steps.filter((s) => selectedStepIds.includes(s.id));
    if (!targets.length) return;
    snapshotStepPositions();
    const clonedList: Step[] = targets.map((s) => ({
      id: `${Date.now()}-${Math.random()}`,
      kind: s.kind,
      params: { ...s.params },
    }));

    const steps = [...script.steps];
    const maxIdx = targetIndex !== undefined
      ? targetIndex
      : Math.max(...targets.map((t) => steps.findIndex((s) => s.id === t.id)));
    steps.splice(maxIdx + 1, 0, ...clonedList);
    setScript({ ...script, steps });
    setSelectedStepIds(clonedList.map((s) => s.id));
    setStepContextMenu(null);
    showToast(`已克隆 ${clonedList.length} 项动作`, "success");
  };

  // 批量删除所选动作
  const deleteSelectedSteps = () => {
    if (!selectedStepIds.length) return;
    snapshotStepPositions();
    const count = selectedStepIds.length;
    const nextSteps = script.steps.filter((s) => !selectedStepIds.includes(s.id));
    setScript({ ...script, steps: nextSteps });
    clearSelection();
    setStepContextMenu(null);
    showToast(`已删除 ${count} 项动作`, "info");
  };

  // 批量移动所选动作
  const moveSelectedSteps = (direction: -1 | 1) => {
    if (!selectedStepIds.length) return;
    snapshotStepPositions();
    const steps = [...script.steps];
    if (direction === -1) {
      // 上移：从前向后扫描
      for (let i = 1; i < steps.length; i++) {
        if (selectedStepIds.includes(steps[i].id) && !selectedStepIds.includes(steps[i - 1].id)) {
          const temp = steps[i];
          steps[i] = steps[i - 1];
          steps[i - 1] = temp;
        }
      }
    } else {
      // 下移：从后向前扫描
      for (let i = steps.length - 2; i >= 0; i--) {
        if (selectedStepIds.includes(steps[i].id) && !selectedStepIds.includes(steps[i + 1].id)) {
          const temp = steps[i];
          steps[i] = steps[i + 1];
          steps[i + 1] = temp;
        }
      }
    }
    setScript({ ...script, steps });
    setStepContextMenu(null);
  };


  // 复制脚本为草稿（未保存自动丢弃）
  const copyScriptAsDraft = (source: Script) => {
    snapshotStepPositions();
    const newSteps: Step[] = (source.steps || []).map((s) => ({
      id: `${Date.now()}-${Math.random()}`,
      kind: s.kind,
      params: { ...s.params },
    }));

    const draftName = generateCopyName(source.name);
    const draft: Script = {
      id: "",
      name: draftName,
      description: source.description || "",
      enabled: source.enabled,
      scope: source.scope || "game",
      game_id: source.game_id || (games[0]?.id || ""),
      steps: newSteps,
    };

    setScript(draft);
    clearSelection();
    showToast(`已生成脚本草稿「${draftName}」`, "info", "未保存直接切换将自动丢弃");
    setNote(`已生成脚本草稿「${draftName}」，请在右侧调整后点击“保存脚本”（未保存切换将自动丢弃）。`);
  };

  // 复制任务为草稿（未保存自动丢弃）
  const copyTaskAsDraft = (source: Task) => {
    const newScripts = (source.scripts || []).map((s) => ({ ...normalizePipelineItem(s) }));
    const draftName = generateCopyName(source.name);
    const draft: Task = {
      id: "",
      name: draftName,
      description: source.description || "",
      enabled: source.enabled,
      scope: source.scope || "game",
      game_id: source.game_id || (games[0]?.id || ""),
      scripts: newScripts,
      finish_at: source.finish_at,
      recover: source.recover,
    };

    setTask(draft);
    showToast(`已生成任务草稿「${draftName}」`, "info", "未保存直接切换将自动丢弃");
    setNote(`已生成任务草稿「${draftName}」，请在右侧调整后点击“保存任务”（未保存切换将自动丢弃）。`);
  };

  const selectGame = (item: Game) => {
    setGame(item);
    setCombatInspect(null);
    if (item?.id) {
      setStaminaSelectedGameId(item.id);
      void loadAssets(item.id);
      void loadCombatWorkspace(item.id);
      void fetchSingleGameStamina(item.id);
    } else {
      setCombatProfiles([]);
      setCombatProfile(null);
    }
    try {
      localStorage.setItem("gamesight_active_game_id", item.id);
    } catch {}
  };

  const selectScript = (item: Script) => {
    setScript(item);
    const gid = item.scope === "game" ? item.game_id : games[0]?.id;
    if (gid) void loadAssets(gid);
    try {
      localStorage.setItem("gamesight_active_script_id", item.id);
    } catch {}
  };

  const selectTask = (item: Task) => {
    setTask(item);
    try {
      localStorage.setItem("gamesight_active_task_id", item.id);
    } catch {}
  };

  const importRecordedSteps = async (expectedRevision?: number) => {
    const recorded = await api<MacroSteps>("/api/macro/steps");
    if (expectedRevision !== undefined && recorded.revision !== expectedRevision) return false;
    if (!recorded.steps.length) {
      importedMacroRevision.current = recorded.revision;
      setNote("本次录制没有可导入的输入事件。");
      return false;
    }
    setScript((current) => ({ ...current, steps: recorded.steps.map(decodeStep) }));
    importedMacroRevision.current = recorded.revision;
    setNote(`已将 ${recorded.steps.length} 个录制事件导入脚本动作流，可逐项修改后保存。`);
    return true;
  };

  const refresh = async () => {
    try {
      const [h, gs, ss, ts, ps, status, overlayStatus, hudSettings, macro] =
        await Promise.all([
          api<Health>("/api/health"),
          api<{ games: Game[] }>("/api/games"),
          api<{ scripts: ApiScript[] }>("/api/scripts"),
          api<{ tasks: ApiTask[] }>("/api/tasks"),
          api<{ processes: Source[] }>("/api/processes"),
          api<CaptureStatus>("/api/capture/status"),
          api<OverlayStatus>("/api/overlay/status"),
          api<{ settings: HudSettings }>("/api/hud/settings"),
          api<MacroStatus>("/api/macro/status"),
        ]);
      setHealth(h);
      setLoadState("ready");
      setRefreshCount((old) => old + 1);
      setGames(gs.games);
      const parsedScripts = ss.scripts.map(fromApiScript);
      setScripts(parsedScripts);
      setTasks(ts.tasks);
      setSources(ps.processes);
      setSelected(status.selected);
      setCaptureFps(status.fps);
      setHudTarget(overlayStatus.target_hwnd);
      setHud(hudSettings.settings);
      setMacroStatus(macro);
      try {
        const hk = await api<{ hotkeys: HotkeySettings }>("/api/settings/hotkeys");
        if (hk?.hotkeys) setHotkeys(hk.hotkeys);
      } catch {}
      void fetchVddStatus();
      void fetchGameProcesses();
      void fetchSystemUpdates(false);
      void fetchStealthBarStatus();
      void fetchStaminaStatus();
      macroState.current = macro.state;
      if (importedMacroRevision.current === null) importedMacroRevision.current = macro.revision;

      const savedGameId = localStorage.getItem("gamesight_active_game_id");
      const matchedGame = (savedGameId && gs.games.find((g) => g.id === savedGameId)) || gs.games[0];
      if (matchedGame) {
        setGame(matchedGame);
        void loadCombatWorkspace(matchedGame.id);
      }

      const savedScriptId = localStorage.getItem("gamesight_active_script_id");
      const matchedScript = (savedScriptId && parsedScripts.find((s) => s.id === savedScriptId))
        // 第一次打开先给任务里的脚本，别让人一上来就看到助手脚本
        || parsedScripts.find((s) => ts.tasks.some((t) => t.scripts.some((item) => normalizePipelineItem(item).script_id === s.id)))
        || parsedScripts[0];
      if (matchedScript) setScript(matchedScript);

      const savedTaskId = localStorage.getItem("gamesight_active_task_id");
      const matchedTask = (savedTaskId && ts.tasks.find((t) => t.id === savedTaskId)) || ts.tasks[0];
      if (matchedTask) setTask(matchedTask);

      const activeGid = (matchedScript && matchedScript.scope === "game" && matchedScript.game_id)
        ? matchedScript.game_id
        : (matchedGame?.id || gs.games[0]?.id);
      if (activeGid) {
        void loadAssets(activeGid);
      }

      setNote("已同步本地配置与可见窗口。");
    } catch {
      setLoadState("failed");
      setNote("本地服务不可用。");
    }
  };

  useEffect(() => {
    void refresh();
  }, []);

  useEffect(() => {
    const targetGid = (script.scope === "game" && script.game_id) ? script.game_id : (game?.id || games[0]?.id);
    if (targetGid && targetGid !== assetGameId) {
      void loadAssets(targetGid);
    }
  }, [script.game_id, script.scope, game?.id, games]);

  useEffect(() => {
    let active = true;
    const syncMacro = async () => {
      try {
        const status = await api<MacroStatus>("/api/macro/status");
        if (!active) return;
        const completedRecording = macroState.current === "recording" && status.state === "idle";
        macroState.current = status.state;
        setMacroStatus(status);
        if (completedRecording && status.revision !== importedMacroRevision.current) {
          await importRecordedSteps(status.revision);
        }
      } catch {
        // The main service note already reports connection failures.
      }
    };
    const timer = window.setInterval(() => void syncMacro(), macroStatus.state === "idle" ? 1000 : 200);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [macroStatus.state]);

  useEffect(() => {
    let active = true;
    const playPromptDing = () => {
      try {
        const Ctx = window.AudioContext || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
        if (!Ctx) return;
        const ctx = new Ctx();
        const now = ctx.currentTime;
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.setValueAtTime(660, now);
        osc.frequency.setValueAtTime(880, now + 0.09);
        gain.gain.setValueAtTime(0.06, now);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.25);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now);
        osc.stop(now + 0.26);
        window.setTimeout(() => void ctx.close(), 400);
      } catch {}
    };
    const syncExecution = async () => {
      if (document.visibilityState !== "visible" && !execStatus.is_running) return;
      try {
        const res = await api<{ status: ExecutionStatus; pending_prompts?: AgentPrompt[] }>("/api/execution/status");
        if (!active) return;
        const s = res.status;
        const eSig = `${s.is_running}|${s.is_paused}|${s.status}|${s.target_id}|${s.current_step_index}|${s.current_step_expr}|${s.current_step_hint || ""}|${s.error_message || ""}|${s.captured_hwnd || ""}|${s.virtual_display}|${s.run_id}|${JSON.stringify(s.assist)}|${s.quiet ? `${s.quiet.enabled}:${s.quiet.waiting}:${s.quiet.reason}:${Math.floor(s.quiet.waited_seconds ?? 0)}:${JSON.stringify(s.quiet.shelter)}` : s.quiet}`;
        if (eSig !== execSigRef.current) {
          execSigRef.current = eSig;
          setExecStatus(s);
        }
        const prompts = Array.isArray(res.pending_prompts) ? res.pending_prompts : [];
        const pSig = prompts.map((p) => `${p.prompt_id}:${p.state}`).join("|");
        if (pSig !== promptsSigRef.current) {
          promptsSigRef.current = pSig;
          setPendingPrompts(prompts);
        }
        const head = prompts[0];
        if (head) {
          if (lastNotifiedPromptIdRef.current !== head.prompt_id) {
            lastNotifiedPromptIdRef.current = head.prompt_id;
            setPromptSelected([]);
            setPromptCustomText("");
            setPromptError("");
            setPromptModalMinimized(false);
            playPromptDing();
          }
          document.title = `【待确认】${head.title} - GameSight`;
        } else {
          if (lastNotifiedPromptIdRef.current) {
            lastNotifiedPromptIdRef.current = "";
            setPromptSelected([]);
            setPromptCustomText("");
            setPromptError("");
            setPromptModalMinimized(false);
          }
          document.title = s.assist ? `【脚本卡住了】${s.target_name} - GameSight` : defaultTitleRef.current;
        }
        if (s.captured_hwnd && (!selected || selected.hwnd !== s.captured_hwnd)) {
          void api<CaptureStatus>("/api/capture/status").then((cStatus) => {
            if (cStatus.selected) {
              setSelected(cStatus.selected);
              setPreview(`/api/capture/preview?t=${Date.now()}`);
            }
          });
        }
        if (s.status === "failed" && s.error_message && ["running", "needs_help", "paused"].includes(prevExecStatusRef.current.status)) {
          setShowErrorModal(true);
        }
        prevExecStatusRef.current = s;
      } catch {}
    };
    const timer = window.setInterval(
      () => void syncExecution(),
      execStatus.is_running || pendingPrompts.length > 0 ? 350 : 1200
    );
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [execStatus.is_running, pendingPrompts.length]);

  const activePrompt = pendingPrompts[0] || null;

  const togglePromptOption = (option: string) => {
    if (!activePrompt) return;
    setPromptError("");
    if (activePrompt.multi_select) {
      setPromptSelected((prev) =>
        prev.includes(option) ? prev.filter((item) => item !== option) : [...prev, option]
      );
    } else {
      setPromptSelected((prev) => (prev[0] === option ? [] : [option]));
    }
  };

  const submitAgentPromptResponse = async () => {
    if (!activePrompt || promptSubmitting) return;
    const trimmed = promptCustomText.trim();
    if (promptSelected.length === 0 && !trimmed) {
      setPromptError("请至少选择一个选项或输入回复内容。");
      return;
    }
    setPromptSubmitting(true);
    setPromptError("");
    try {
      await api(`/api/agent/prompts/${encodeURIComponent(activePrompt.prompt_id)}/respond`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          selected_options: promptSelected,
          answer_text: trimmed,
        }),
      });
      setPendingPrompts((prev) => prev.filter((item) => item.prompt_id !== activePrompt.prompt_id));
      setPromptSelected([]);
      setPromptCustomText("");
      setNote("已将您的选择回复给 Agent。");
    } catch (error) {
      setPromptError(error instanceof Error ? error.message : "提交回复失败，请重试。");
    } finally {
      setPromptSubmitting(false);
    }
  };

  const cancelAgentPrompt = async () => {
    if (!activePrompt || promptSubmitting) return;
    setPromptSubmitting(true);
    setPromptError("");
    try {
      await api(`/api/agent/prompts/${encodeURIComponent(activePrompt.prompt_id)}/cancel`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: "用户在 WebUI 取消/跳过了本次询问" }),
      });
      setPendingPrompts((prev) => prev.filter((item) => item.prompt_id !== activePrompt.prompt_id));
      setPromptSelected([]);
      setPromptCustomText("");
      setNote("已跳过本次 Agent 询问。");
    } catch (error) {
      setPromptError(error instanceof Error ? error.message : "取消失败。");
    } finally {
      setPromptSubmitting(false);
    }
  };

  const stopCurrentExecution = async () => {
    try {
      await api("/api/execution/stop", { method: "POST" });
      setNote("已请求中止自动化流程。");
    } catch {
      setNote("中止执行请求失败。");
    }
  };

  const runTemplateTest = async (stepIndex: number, step: Step) => {
    if (!step.params.path) return setNote("请先选择识别素材。");
    setTestingTemplateIndex(stepIndex);
    try {
      const gid = script.scope === "game" ? script.game_id : assetGameId || games[0]?.id;
      const res = await api<TemplateTestResult>("/api/vision/test-template", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          game_id: gid,
          path: step.params.path,
          confidence: parseFloat(step.params.confidence || "0.85") || 0.85,
          anchor: step.params.anchor || "center",
          offset_x: parseInt(step.params.offset_x || "0") || 0,
          offset_y: parseInt(step.params.offset_y || "0") || 0,
        }),
      });
      setTemplateTestResult({ ...res, template_path: step.params.path });
      if (res.matched) {
        setNote(`✅ 图像匹配成功：相似度 ${(res.score * 100).toFixed(1)}%`);
      } else {
        setNote(`⚠️ 图像未达阈值：最高相似度 ${(res.score * 100).toFixed(1)}% < ${(res.threshold * 100).toFixed(1)}%`);
      }
    } catch (e: any) {
      setNote(`测试匹配失败: ${e?.message || "请检查捕获源或素材路径"}`);
    } finally {
      setTestingTemplateIndex(null);
    }
  };

  const saveGame = async (e: FormEvent) => {
    e.preventDefault();
    try {
      const res = await api<{ game: Game }>("/api/games", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(game),
      });
      if (res?.game?.id) {
        setGame(res.game);
        localStorage.setItem("gamesight_active_game_id", res.game.id);
      }
      await refresh();
      setNote(`已保存游戏「${game.name || res?.game?.id}」。`);
      showToast(`游戏「${game.name || res?.game?.id}」已保存`, "success");
    } catch (err: any) {
      setNote(`保存失败: ${err?.message || "请检查游戏配置"}`);
      showToast("保存游戏失败", "error", err?.message);
    }
  };

  const saveScript = async (e: FormEvent) => {
    e.preventDefault();
    try {
      const payload = {
        ...toApiScript(script),
        game_id: script.scope === "global" ? "" : script.game_id || games[0]?.id || "",
      };
      const res = await api<{ script: ApiScript }>("/api/scripts", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (res?.script?.id) {
        setScript(fromApiScript(res.script));
        localStorage.setItem("gamesight_active_script_id", res.script.id);
      }
      await refresh();
      setNote(`已保存脚本「${script.name || res?.script?.id}」。`);
      showToast(`脚本「${script.name || res?.script?.id}」已保存`, "success");
    } catch (err: any) {
      setNote(`保存失败: ${err?.message || "请检查脚本 ID 和所属游戏"}`);
      showToast("保存脚本失败", "error", err?.message);
    }
  };

  const saveTask = async (e: FormEvent) => {
    e.preventDefault();
    try {
      const payload = {
        ...task,
        game_id: task.scope === "global" ? "" : task.game_id || games[0]?.id || "",
        scripts: task.scripts.map((s) => {
          if (typeof s === "string") return s;
          return { script_id: s.script_id, enabled: s.enabled !== false };
        }),
      };
      const res = await api<{ task: ApiTask }>("/api/tasks", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (res?.task?.id) {
        setTask(res.task);
        localStorage.setItem("gamesight_active_task_id", res.task.id);
      }
      await refresh();
      setNote(`已保存任务「${task.name || res?.task?.id}」。`);
      showToast(`任务「${task.name || res?.task?.id}」已保存`, "success");
    } catch (err: any) {
      setNote(`保存失败: ${err?.message || "请检查任务 ID 与关联游戏"}`);
      showToast("保存任务失败", "error", err?.message);
    }
  };

  const deleteGame = async (gameId: string, gameName: string) => {
    if (!window.confirm(`确认删除游戏「${gameName}」？底层文件将移至归档目录（可随时安全恢复）。`)) return;
    try {
      await api(`/api/games/${encodeURIComponent(gameId)}`, { method: "DELETE" });
      const remaining = games.filter((g) => g.id !== gameId);
      setGames(remaining);
      selectGame(remaining[0] || blankGame());
      setNote(`已删除游戏「${gameName}」（已归档，可从工作区恢复）。`);
      showToast(`已删除游戏「${gameName}」`, "info", "已归档，可从工作区恢复");
    } catch {
      setNote(`删除游戏「${gameName}」失败。`);
      showToast("删除游戏失败", "error");
    }
  };

  const deleteScript = async (scriptId: string, scriptName: string) => {
    if (!window.confirm(`确认删除脚本「${scriptName}」？被任务引用时系统会阻止此操作（可随时安全恢复）。`)) return;
    try {
      await api(`/api/scripts/${encodeURIComponent(scriptId)}`, { method: "DELETE" });
      const remaining = scripts.filter((s) => s.id !== scriptId);
      setScripts(remaining);
      selectScript(remaining[0] || { ...blankScript(), game_id: games[0]?.id || "" });
      setNote(`已删除脚本「${scriptName}」（已归档，可从工作区恢复）。`);
      showToast(`已删除脚本「${scriptName}」`, "info", "已归档，可从工作区恢复");
    } catch (err: any) {
      setNote(`无法删除脚本「${scriptName}」：${err?.message || "请检查任务引用"}`);
      showToast("删除脚本失败", "error", err?.message);
    }
  };

  const deleteTask = async (taskId: string, taskName: string) => {
    if (!window.confirm(`确认删除任务「${taskName}」？任务文件将移至归档目录（可随时安全恢复）。`)) return;
    try {
      await api(`/api/tasks/${encodeURIComponent(taskId)}`, { method: "DELETE" });
      const remaining = tasks.filter((t) => t.id !== taskId);
      setTasks(remaining);
      selectTask(remaining[0] || { ...blankTask(), game_id: games[0]?.id || "" });
      setNote(`已删除任务「${taskName}」（已归档，可从工作区恢复）。`);
      showToast(`已删除任务「${taskName}」`, "info", "已归档，可从工作区恢复");
    } catch {
      setNote(`删除任务「${taskName}」失败。`);
      showToast("删除任务失败", "error");
    }
  };

  const selectSource = async (source: Source) => {
    try {
      await api(`/api/capture/source/${encodeURIComponent(source.id)}`, {
        method: "POST",
      });
      setSelected(source);
      setPreview(`/api/capture/preview?t=${Date.now()}`);
      setNote(`已选择「${source.label}」作为捕获源。`);
    } catch {
      setNote("捕获源已失效，请重新扫描。");
    }
  };

  const launch = async () => {
    await launchGameById(game.id, game.name || game.id);
  };

  useEffect(() => {
    if (view !== "概览" && view !== "预览" && view !== "进程" && view !== "游戏") return;
    const tick = () => {
      if (document.visibilityState !== "visible") return;
      void fetchGameProcesses();
      if (view === "概览" || view === "游戏") void fetchStaminaStatus();
    };
    const onVisible = () => {
      if (document.visibilityState === "visible") tick();
    };
    const timer = window.setInterval(tick, 4000);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [view]);

  useEffect(() => {
    if (!selected) return;
    const shouldShowPreview = view === "进程" || (previewFloating && !previewMinimized);
    if (!shouldShowPreview) return;
    if (!preview) refreshPreviewFrame();
    const onVisible = () => {
      if (document.visibilityState === "visible") refreshPreviewFrame();
    };
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") refreshPreviewFrame();
    }, 1000);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [selected?.id, view, previewFloating, previewMinimized]);

  const attachHud = async () => {
    if (!selected) return setNote("请先在进程页选择一个窗口。");
    try {
      await api(`/api/overlay/attach/${encodeURIComponent(selected.id)}`, {
        method: "POST",
      });
      setHudTarget(selected.hwnd || null);
      setNote("HUD 已附着到当前窗口。");
    } catch {
      setNote("HUD 附着失败：当前捕获源必须是窗口。");
    }
  };

  const stopCapture = async () => {
    try {
      await api("/api/capture/stop", { method: "POST" });
      setSelected(null);
      setPreview("");
      setNote("捕获已关闭，已释放窗口捕获会话。");
    } catch {
      setNote("关闭捕获失败。");
    }
  };

  const detachHud = async () => {
    try {
      await api("/api/overlay/detach", { method: "POST" });
      setHudTarget(null);
      setNote("HUD 已关闭。");
    } catch {
      setNote("关闭 HUD 失败。");
    }
  };

  const addStep = (kind: string, insertIndex?: number) => {
    snapshotStepPositions();
    const step = newStep(kind);
    if (insertIndex !== undefined && insertIndex >= 0 && insertIndex <= script.steps.length) {
      const steps = [...script.steps];
      steps.splice(insertIndex, 0, step);
      setScript({ ...script, steps });
    } else {
      setScript({ ...script, steps: [...script.steps, step] });
    }
  };

  const runSingleStepAction = async (stepIndex: number, step: Step) => {
    const expr = encodeStep(step);
    if (!expr) return setNote("当前动作未配置完整表达式。");
    setRunningStepDebugIndex(stepIndex);
    setNote(`正在运行本步动作: ${expr}${execStatus.quiet?.enabled ? "（安静模式：最多等你停手 20 秒）" : ""}`);
    try {
      const res = await api<{ success: boolean; step_expr: string }>("/api/scripts/step/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          step_expr: expr,
          game_id: script.scope === "game" ? script.game_id : "",
        }),
      });
      if (res.success) {
        setNote(`✅ 本步动作执行成功: ${expr}`);
        showToast("本步动作执行成功", "success", expr);
      } else {
        setNote(`⚠️ 本步动作执行未完成: ${expr}`);
        showToast("本步动作执行未完成", "warn", expr);
      }
    } catch (e: any) {
      setNote(`❌ 本步动作执行失败: ${e?.message || String(e)}`);
      showToast("本步动作执行失败", "error", e?.message || String(e));
    } finally {
      setRunningStepDebugIndex(null);
    }
  };

  const cloneStep = (index: number) => {
    snapshotStepPositions();
    const target = script.steps[index];
    if (!target) return;
    const cloned: Step = {
      id: `${Date.now()}-${Math.random()}`,
      kind: target.kind,
      params: { ...target.params },
    };
    const steps = [...script.steps];
    steps.splice(index + 1, 0, cloned);
    setScript({ ...script, steps });
    setNote(`已复制动作「${stepTemplate(target.kind).hint}」。`);
    showToast(`已复制动作「${stepTemplate(target.kind).hint}」`, "success");
  };

  const loadAssets = async (gameId: string) => {
    if (!gameId) return;
    setAssetLoading(true);
    try {
      const [result, charRes] = await Promise.all([
        api<{ game_id: string; assets: Asset[] }>(`/api/games/${encodeURIComponent(gameId)}/assets`),
        api<{ game_id: string; characters: CharacterCatalogEntry[] }>(`/api/games/${encodeURIComponent(gameId)}/characters`).catch(() => ({
          game_id: gameId,
          characters: [],
        })),
      ]);
      setAssets(result.assets);
      setCharacters(charRes.characters || []);
      setAssetGameId(result.game_id);
    } catch {
      setAssets([]);
      setNote("素材库读取失败：请检查工作区配置。");
    } finally {
      setAssetLoading(false);
    }
  };

  const openAssetPicker = async (index: number) => {
    const gameId = script.scope === "game" ? script.game_id : assetGameId || games[0]?.id;
    if (!gameId) return setNote("请先创建游戏。");
    setAssetPickerStep(index);
    await loadAssets(gameId);
  };

  const chooseAsset = (asset: Asset) => {
    if (assetPickerStep === null) return;
    setScript((current) => ({
      ...current,
      steps: current.steps.map((item, index) => index === assetPickerStep ? { ...item, params: { ...item.params, path: asset.path } } : item),
    }));
    setAssetPickerStep(null);
    setNote(`已选择素材「${asset.relative_path}」。`);
  };

  const uploadAssetAndSelect = async (
    file: File | undefined,
    targetGameId?: string,
    autoSelectToStep?: number | null,
    source?: { width: number; height: number; x: number; y: number },
  ) => {
    const gid = targetGameId || assetGameId || (script.scope === "game" ? script.game_id : games[0]?.id);
    if (!file || !gid) {
      setNote("请先选择目标游戏。");
      return null;
    }
    const form = new FormData();
    form.append("file", file);
    form.append("category", uploadCategory);
    if (uploadCategory === "character") {
      if (uploadCharName.trim()) form.append("character_name", uploadCharName.trim());
      if (uploadCharRole) form.append("role", uploadCharRole);
      if (uploadCharVariant) form.append("variant", uploadCharVariant);
    }
    if (source) {
      // 记下裁剪时的画面分辨率和位置，窗口大小变了以后找图会按比例缩放
      form.append("source_width", String(source.width));
      form.append("source_height", String(source.height));
      form.append("source_x", String(source.x));
      form.append("source_y", String(source.y));
    }
    try {
      setNote(`正在上传素材「${file.name}」...`);
      const res = await api<{ asset: Asset }>(`/api/games/${encodeURIComponent(gid)}/assets`, { method: "POST", body: form });
      await loadAssets(gid);
      if (autoSelectToStep !== undefined && autoSelectToStep !== null) {
        setScript((current) => ({
          ...current,
          steps: current.steps.map((item, index) => index === autoSelectToStep ? { ...item, params: { ...item.params, path: res.asset.path } } : item),
        }));
        setAssetPickerStep(null);
      }
      setNote(`已成功上传素材「${res.asset.relative_path}」。`);
      return res.asset;
    } catch {
      setNote("素材上传失败：仅支持 PNG、JPG、BMP 或 WEBP 图片。");
      return null;
    }
  };

  const pasteFromClipboard = async (targetGameId?: string, autoSelectToStep?: number | null) => {
    const gid = targetGameId || assetGameId || (script.scope === "game" ? script.game_id : games[0]?.id);
    if (!gid) return setNote("请先选择目标游戏。");
    try {
      const items = await navigator.clipboard.read();
      for (const item of items) {
        const imageType = item.types.find((t) => t.startsWith("image/"));
        if (imageType) {
          const blob = await item.getType(imageType);
          const ext = imageType.split("/")[1] || "png";
          const file = new File([blob], `paste_${Date.now().toString().slice(-6)}.${ext}`, { type: imageType });
          await uploadAssetAndSelect(file, gid, autoSelectToStep);
          return;
        }
      }
      setNote("剪贴板中未检测到图片数据，请先截图（例如 Win+Shift+S / 微信截图）。");
    } catch {
      setNote("读取剪贴板失败，请确保浏览器允许剪贴板读取，或在页面直接按 Ctrl+V。");
    }
  };

  const openCaptureCrop = async (targetGameId?: string, stepIndex?: number | null) => {
    const gid = targetGameId || assetGameId || (script.scope === "game" ? script.game_id : games[0]?.id);
    if (!gid) return setNote("请先选择目标游戏。");
    if (!selected) return setNote("当前未选择捕获窗口，请前往【进程】页选择目标游戏窗口。");
    try {
      setNote("正在获取当前捕获帧画面...");
      const blob = await fetch(`/api/capture/frame?t=${Date.now()}`).then((r) => {
        if (!r.ok) throw Error("Failed to grab capture frame");
        return r.blob();
      });
      const url = URL.createObjectURL(blob);
      setCropImageUrl(url);
      setCropTargetGameId(gid);
      setCropStepIndex(stepIndex !== undefined ? stepIndex : null);
      setCropRect(null);
      setCropFilename(`crop_${Date.now().toString().slice(-6)}.png`);
      setCropModalOpen(true);
    } catch {
      setNote("获取捕获帧失败，请确认游戏窗口画面捕获状态正常。");
    }
  };

  const confirmCropAndUpload = async () => {
    if (!cropImageRef.current || !cropRect || cropRect.w < 6 || cropRect.h < 6) {
      setNote("请在画面上拖拽框选有效裁剪区域。");
      return;
    }
    const img = cropImageRef.current;
    const scaleX = img.naturalWidth / img.clientWidth;
    const scaleY = img.naturalHeight / img.clientHeight;
    const realX = Math.round(cropRect.x * scaleX);
    const realY = Math.round(cropRect.y * scaleY);
    const realW = Math.round(cropRect.w * scaleX);
    const realH = Math.round(cropRect.h * scaleY);

    const canvas = document.createElement("canvas");
    canvas.width = realW;
    canvas.height = realH;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.drawImage(img, realX, realY, realW, realH, 0, 0, realW, realH);

    canvas.toBlob(async (blob) => {
      if (!blob) return;
      const cleanName = cropFilename.trim() ? (cropFilename.endsWith(".png") ? cropFilename : `${cropFilename}.png`) : `crop_${Date.now().toString().slice(-6)}.png`;
      const file = new File([blob], cleanName, { type: "image/png" });
      setCropModalOpen(false);
      await uploadAssetAndSelect(file, cropTargetGameId, cropStepIndex, {
        width: img.naturalWidth,
        height: img.naturalHeight,
        x: realX,
        y: realY,
      });
    }, "image/png");
  };


  // 全局键盘快捷键与右键菜单关闭监听
  useEffect(() => {
    const handleGlobalKeyDown = (e: KeyboardEvent) => {
      // 如果焦点在输入框/文本域中，不拦截快捷键
      const activeTag = document.activeElement?.tagName.toLowerCase();
      if (["input", "textarea", "select"].includes(activeTag || "")) return;

      if (view !== "脚本") return;

      if (e.key === "Escape") {
        setStepContextMenu(null);
        clearSelection();
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "a") {
        e.preventDefault();
        selectAllSteps();
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "c") {
        if (selectedStepIds.length > 0) {
          e.preventDefault();
          copySelectedSteps();
        }
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "v") {
        e.preventDefault();
        void pasteSteps();
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "d") {
        if (selectedStepIds.length > 0) {
          e.preventDefault();
          duplicateSelectedSteps();
        }
      } else if (e.key === "Delete" || e.key === "Backspace") {
        if (selectedStepIds.length > 0) {
          e.preventDefault();
          deleteSelectedSteps();
        }
      }
    };

    const handleGlobalClick = () => {
      if (stepContextMenu?.visible) {
        setStepContextMenu(null);
      }
    };

    window.addEventListener("keydown", handleGlobalKeyDown);
    window.addEventListener("click", handleGlobalClick);
    return () => {
      window.removeEventListener("keydown", handleGlobalKeyDown);
      window.removeEventListener("click", handleGlobalClick);
    };
  }, [view, selectedStepIds, clipboardSteps, script.steps, stepContextMenu]);

  // 框选滑动多选监听 (Marquee Drag Selection)
  useEffect(() => {
    const onMouseMove = (e: MouseEvent) => {
      if (!marqueeStartRef.current) return;
      const start = marqueeStartRef.current;
      const dist = Math.hypot(e.clientX - start.x, e.clientY - start.y);

      // 拖拽移动超过 4 像素才正式激活框选矩形并彻底屏蔽浏览器文本选中
      if (dist > 4) {
        if (!isDraggingMarqueeRef.current) {
          isDraggingMarqueeRef.current = true;
          setIsMarqueeSelecting(true);
          document.body.classList.add("is-marquee-active");
          window.getSelection()?.removeAllRanges();
        }
        e.preventDefault();
        window.getSelection()?.removeAllRanges();

        const left = Math.min(start.x, e.clientX);
        const top = Math.min(start.y, e.clientY);
        const width = Math.abs(e.clientX - start.x);
        const height = Math.abs(e.clientY - start.y);

        setMarqueeBox({ left, top, width, height });

        // 计算相交的卡片
        const intersectingIds: string[] = [];
        stepElementsRef.current.forEach((el, id) => {
          const rect = el.getBoundingClientRect();
          const intersects = !(
            rect.right < left ||
            rect.left > left + width ||
            rect.bottom < top ||
            rect.top > top + height
          );
          if (intersects) intersectingIds.push(id);
        });

        const merged = Array.from(new Set([...marqueeInitialSelectionRef.current, ...intersectingIds]));
        setSelectedStepIds(merged);
      }
    };

    const onMouseUp = () => {
      if (isDraggingMarqueeRef.current) {
        setIsMarqueeSelecting(false);
        setMarqueeBox(null);
        document.body.classList.remove("is-marquee-active");
        window.getSelection()?.removeAllRanges();
        setTimeout(() => {
          isDraggingMarqueeRef.current = false;
        }, 50);
      }
      marqueeStartRef.current = null;
    };

    window.addEventListener("mousemove", onMouseMove);
    window.addEventListener("mouseup", onMouseUp);
    return () => {
      document.body.classList.remove("is-marquee-active");
      window.removeEventListener("mousemove", onMouseMove);
      window.removeEventListener("mouseup", onMouseUp);
    };
  }, []);

  useEffect(() => {
    const handlePaste = (e: ClipboardEvent) => {
      const items = e.clipboardData?.items;
      if (!items) return;
      for (let i = 0; i < items.length; i++) {
        if (items[i].type.startsWith("image/")) {
          const blob = items[i].getAsFile();
          if (blob) {
            e.preventDefault();
            const gid = assetPickerStep !== null
              ? (script.scope === "game" ? script.game_id : assetGameId || games[0]?.id)
              : assetGameId;
            if (gid) {
              void uploadAssetAndSelect(blob, gid, assetPickerStep);
            }
          }
          break;
        }
      }
    };
    window.addEventListener("paste", handlePaste);
    return () => window.removeEventListener("paste", handlePaste);
  }, [assetPickerStep, assetGameId, script.game_id, script.scope, games]);

  const deleteAsset = async (asset: Asset) => {
    if (!assetGameId || !window.confirm(`删除素材「${asset.relative_path}」？`)) return;
    try {
      await api(`/api/games/${encodeURIComponent(assetGameId)}/assets/${asset.relative_path.split("/").map(encodeURIComponent).join("/")}`, { method: "DELETE" });
      await loadAssets(assetGameId);
      setNote(`已删除素材「${asset.relative_path}」。`);
    } catch {
      setNote("素材删除失败。");
    }
  };

  const runMacroAction = async (path: string, successNote: string, payload?: object) => {
    try {
      const wasRecording = macroStatus.state === "recording";
      const status = await api<MacroStatus>(path, { method: "POST", headers: payload ? { "Content-Type": "application/json" } : undefined, body: payload ? JSON.stringify(payload) : undefined });
      setMacroStatus(status);
      macroState.current = status.state;
      if (path === "/api/macro/record/toggle" && wasRecording && status.state === "idle") {
        if (await importRecordedSteps(status.revision)) return;
      }
      setNote(successNote);
    } catch {
      setNote("宏操作不可用：请先完成录制，或等待当前操作结束。");
    }
  };

  const addScriptToPipeline = (scriptId: string) => {
    if (!scriptId) return;
    setTask((current) => ({
      ...current,
      scripts: [...current.scripts, { script_id: scriptId, enabled: true }],
    }));
    setPipelineScriptToAdd("");
  };

  const togglePipelineStep = (index: number, enabled: boolean) => {
    setTask((current) => ({
      ...current,
      scripts: current.scripts.map((item, i) => {
        if (i !== index) return item;
        const norm = normalizePipelineItem(item);
        return { ...norm, enabled };
      }),
    }));
  };

  const movePipelineScript = (index: number, direction: -1 | 1) => {
    const target = index + direction;
    if (target < 0 || target >= task.scripts.length) return;
    const nextScripts = [...task.scripts];
    const [item] = nextScripts.splice(index, 1);
    nextScripts.splice(target, 0, item);
    setTask({ ...task, scripts: nextScripts });
  };

  const removePipelineScript = (index: number) => {
    setTask({
      ...task,
      scripts: task.scripts.filter((_, i) => i !== index),
    });
  };

  const jumpToScript = (scriptId: string) => {
    const found = scripts.find((s) => s.id === scriptId);
    if (found) {
      selectScript(found);
      switchView("脚本");
    }
  };

  const jumpToTask = (taskId: string) => {
    const found = tasks.find((item) => item.id === taskId);
    if (found) {
      selectTask(found);
      switchView("任务");
    }
  };

  const openGame = (gameId: string, tab: "basic" | "stamina" | "assets") => {
    const found = games.find((item) => item.id === gameId);
    if (!found) return;
    selectGame(found);
    setGameSubTab(tab);
    switchView("游戏");
  };

  const openAsset = (gameId: string, path: string) => {
    setAssetCategoryFilter("all");
    setFocusedAsset(path);
    openGame(gameId, "assets");
  };

  const startRunnable = async (
    kind: "scripts" | "tasks",
    id: string,
    name: string,
    values: Record<string, string> = {},
    options: RunOptions = { assist: false, skipQuiet: false }
  ) => {
    const label = kind === "scripts" ? "脚本" : "任务";
    const params = Object.fromEntries(Object.entries(values).filter(([, value]) => value.trim() !== ""));
    setQuietBlocked(null);
    try {
      const res = await sendJson<{ name: string }>(`/api/${kind}/${encodeURIComponent(id)}/run`, "POST", {
        params,
        ...(options.assist ? { assist: true } : {}),
        ...(options.skipQuiet ? { quiet: false } : {}),
      });
      setRunRequest(null);
      setNote(`${label}「${res.name}」已开始执行，进度看日志。`);
      showToast(`${label}「${res.name}」开始运行`, "success");
    } catch (err: any) {
      const busy = err instanceof HttpError && err.status === 409;
      setNote(`启动${label}「${name}」失败: ${err?.message || "请检查服务状态"}`);
      const problem = await quietProblemOf(err);
      if (problem) {
        setRunRequest(null);
        setQuietBlocked({ name, problem, skip: () => void startRunnable(kind, id, name, values, { ...options, skipQuiet: true }) });
        return;
      }
      showToast(busy ? `「${name}」没有启动` : `启动${label}失败`, busy ? "warn" : "error", err?.message);
    }
  };

  // 有可调参数的先弹窗问这次的值，没有的直接跑；要改运行选项时总是弹窗
  const askAndRun = async (kind: "scripts" | "tasks", id: string, name: string, askOptions = false) => {
    try {
      const { params } = await api<{ params: ScriptParam[] }>(`/api/${kind}/${encodeURIComponent(id)}/params`);
      if (params.length || askOptions) {
        setRunRequest({ kind, id, name, params });
        return;
      }
    } catch (err: any) {
      showToast("读取运行参数失败", "error", err?.message);
      return;
    }
    await startRunnable(kind, id, name);
  };
  const runSingleScript = (scriptId: string, scriptName: string) => askAndRun("scripts", scriptId, scriptName);
  const runTaskPipeline = (taskId: string, taskName: string) => askAndRun("tasks", taskId, taskName);

  const scriptParams = script.params ?? [];
  const updateParam = (index: number, patch: Partial<ScriptParam>) =>
    setScript({ ...script, params: scriptParams.map((p, i) => (i === index ? { ...p, ...patch } : p)) });

  const normalizedPipeline = task.scripts.map(normalizePipelineItem);
  const enabledPipelineCount = normalizedPipeline.filter((item) => item.enabled).length;
  const totalTaskActions = normalizedPipeline.reduce((acc, item) => {
    if (!item.enabled) return acc;
    const s = scripts.find((script) => script.id === item.script_id);
    return acc + (s ? s.steps.length : 0);
  }, 0);

  useEffect(() => {
    if (view !== "日志") return;
    void fetchLogs();
    if (logDate !== "today") return;
    const interval = setInterval(() => {
      void fetchLogs();
    }, 1000);
    return () => clearInterval(interval);
  }, [view, logCategory, logLevel, logDate]);

  useEffect(() => {
    if (autoScrollLogs && logScrollRef.current) {
      logScrollRef.current.scrollTop = logScrollRef.current.scrollHeight;
    }
  }, [logs, autoScrollLogs]);

  const isCreatingGame = !games.some((g) => g.id === game.id);
  const isCreatingScript = !scripts.some((s) => s.id === script.id);
  const isCreatingTask = !tasks.some((t) => t.id === task.id);

  return (
    <main className="app">
      <aside>
        <div className="wordmark">
          <b>G</b>
          <span>
            GameSight<small>本地自动化控制台</small>
          </span>
        </div>
        <nav>
          {NAV_GROUPS.map((group) => (
            <div key={group.label}>
              <small>{group.label}</small>
              {group.views.map((item) => (
                <button
                  type="button"
                  className={view === item ? "active" : ""}
                  aria-current={view === item ? "page" : undefined}
                  onClick={() => switchView(item)}
                  key={item}
                >
                  {item}
                </button>
              ))}
            </div>
          ))}
        </nav>
        <div className="service">
          <div className="service-status-line">
            <i className={health ? "ok" : restartingWaitText ? "restarting" : ""} />
            <span>
              {restartingWaitText
                ? "正在重启服务..."
                : health
                ? `服务在线 · v${health.version}`
                : "服务未连接"}
            </span>
          </div>
          {execStatus.quiet && (
            <button type="button" className="service-quiet" title="安静模式：你用电脑时脚本先等着" onClick={() => switchView("设置")}>
              {execStatus.quiet.waiting ? "正在等你停手" : `安静模式：${execStatus.quiet.enabled ? "开" : "关"}`}
            </button>
          )}
          {execStatus.quiet?.shelter?.guarding && !execStatus.quiet.shelter.shown && !execStatus.quiet.shelter.hidden && (
            <button
              type="button"
              className="service-quiet"
              title="把虚拟屏上的游戏移到主屏来看；正在跑的脚本会先暂停"
              onClick={() => void request("/api/shelter/show", { method: "POST" }).then(() => setNote("游戏已移到主屏。"), (error) => setNote(String(error)))}
            >
              把游戏显示到主屏
            </button>
          )}
          {systemStatus && (systemStatus.has_any_update || systemStatus.needs_restart) && (
            <button
              type="button"
              className="service-update-pill"
              onClick={() => switchView("设置")}
              title={systemStatus.summary}
            >
              {systemStatus.has_remote_update
                ? `有 ${systemStatus.git.behind} 个远程更新`
                : systemStatus.frontend_needs_rebuild
                ? "前端待构建"
                : systemStatus.needs_restart
                ? "代码已改 · 建议重启"
                : "前端已更新 · 可刷新"}
            </button>
          )}
          <div className="service-actions">
            <button
              type="button"
              className="service-mini-btn"
              disabled={systemBusy !== null}
              onClick={() => void fetchSystemUpdates(true)}
              title="检查 Git 与本地源码/前端更新"
            >
              {systemBusy === "checking" ? "检查中..." : "检查更新"}
            </button>
            <button
              type="button"
              className="service-mini-btn danger"
              disabled={systemBusy !== null}
              onClick={() => void restartWebUiService(false)}
              title="优雅重启本地 WebUI 服务并自动刷新页面"
            >
              {systemBusy === "restarting" ? "重启中..." : "重启服务"}
            </button>
          </div>
        </div>
      </aside>
      <section className="content">
        <header>
          <div className="page-heading">
            <h1>{view}</h1>
            <p>{VIEW_HINTS[view]}</p>
          </div>
          <div className="header-actions">
            <button className="secondary" onClick={() => void refresh()}>
              重新扫描
            </button>
            {view === "游戏" && (
              <button onClick={() => selectGame(blankGame())}>新建游戏</button>
            )}
            {view === "脚本" && (
              <button
                onClick={() =>
                  selectScript({ ...blankScript(), game_id: games[0]?.id || "" })
                }
              >
                新建脚本
              </button>
            )}
            {view === "任务" && (
              <button
                onClick={() =>
                  selectTask({ ...blankTask(), game_id: games[0]?.id || "" })
                }
              >
                新建任务
              </button>
            )}
          </div>
        </header>

        {restartingWaitText && (
          <div className="system-restarting-banner" role="status" aria-live="polite">
            <span className="exec-spinner" aria-hidden="true" />
            <div>
              <strong>GameSight 服务正在重启</strong>
              <span>{restartingWaitText}</span>
            </div>
          </div>
        )}

        {activePrompt && promptModalMinimized && (
          <div className="agent-prompt-banner" role="status" aria-live="polite">
            <div className="agent-prompt-banner-left">
              <span className="agent-prompt-pulse">💬</span>
              <div>
                <strong>{activePrompt.title}</strong>
                <span>{activePrompt.question}</span>
              </div>
            </div>
            <div className="agent-prompt-banner-actions">
              <span className="agent-prompt-countdown">
                剩余 {Math.ceil(activePrompt.remaining_seconds)}s{pendingPrompts.length > 1 ? ` · 待处理 ${pendingPrompts.length}` : ""}
              </span>
              <button type="button" className="primary" onClick={() => setPromptModalMinimized(false)}>
                打开作答
              </button>
            </div>
          </div>
        )}

        {execStatus.is_running && (
          <div className="exec-progress-banner" aria-live="polite">
            <div className="exec-banner-left">
              <span className="exec-spinner" aria-hidden="true" />
              <div className="exec-banner-info">
                <strong>
                  {execStatus.assist ? "卡住了，等人处理" : execStatus.runner_type === "task" ? "正在跑任务" : "正在跑脚本"}: {execStatus.target_name}
                </strong>
                <span>
                  步骤 [{execStatus.current_step_index}/{execStatus.total_steps || 1}] · {execStatus.current_step_hint}
                  <em> ({execStatus.elapsed_seconds.toFixed(1)}s)</em>
                </span>
              </div>
            </div>
            <div className="exec-banner-center">
              <div className="exec-bar-bg">
                <div
                  className="exec-bar-fill"
                  style={{
                    width: `${Math.min(100, Math.max(10, Math.round(((execStatus.current_step_index) / (execStatus.total_steps || 1)) * 100)))}%`,
                  }}
                />
              </div>
            </div>
            <div className="exec-banner-right">
              <button
                type="button"
                className={`secondary exec-pause-btn ${execStatus.is_paused ? "is-paused" : ""}`}
                onClick={() => void togglePauseCurrentExecution()}
                title={`快捷键: ${hotkeys.pause_label || "F7"}`}
              >
                {execStatus.is_paused ? `▶️ 继续 (${hotkeys.pause_label || "F7"})` : `⏸️ 暂停 (${hotkeys.pause_label || "F7"})`}
              </button>
              <button
                type="button"
                className="secondary exec-stop-btn"
                onClick={() => void stopCurrentExecution()}
                title={`快捷键: ${hotkeys.stop_label || "F12"}`}
              >
                ⏹ 中止 ({hotkeys.stop_label || "F12"})
              </button>
            </div>
          </div>
        )}

        {execStatus.quiet?.shelter?.hidden && <GameHidden shelter={execStatus.quiet.shelter} />}
        {execStatus.quiet?.waiting && <QuietWaiting quiet={execStatus.quiet} />}
        {quietBlocked && (
          <QuietBlocked
            name={quietBlocked.name}
            problem={quietBlocked.problem}
            onInstall={openVddSettings}
            onSkip={quietBlocked.skip}
            onClose={() => setQuietBlocked(null)}
          />
        )}

        {view === "概览" && (
          <div className="overview">
            <Overview
              loadState={loadState}
              games={games}
              tasks={tasks}
              scripts={scripts}
              links={links}
              processes={gameProcesses}
              stamina={staminaGames}
              execStatus={execStatus}
              busyGameId={gameProcBusyId}
              staminaBusy={staminaBusy}
              onReload={() => void refresh()}
              onOpen={switchView}
              onOpenGame={openGame}
              onOpenRuns={(gameId, runId = "") => {
                setRunsFocus({ gameId, runId });
                switchView("运行记录");
              }}
              onRun={(kind, id, name, askOptions) => void askAndRun(kind, id, name, askOptions)}
              onLaunch={(gameId, name) => void launchGameById(gameId, name)}
              onTerminate={(gameId, name) => void terminateGameProcess(gameId, name)}
              onStaminaTarget={(gameId, targetId) => void updateGameStamina(gameId, { selected_target_id: targetId }, "已切换清体力去向")}
              onClearStamina={(gameId) => void runStaminaNow(gameId)}
            />
            <section className="quick quick-row">
              <h2>画面工具</h2>
              <button onClick={() => switchView("预览")}>看实时画面</button>
              <button className="secondary" onClick={() => switchView("进程")}>
                选择捕获窗口
              </button>
              <button className="secondary" onClick={() => void attachHud()}>
                附着屏幕 HUD
              </button>
              <button
                className="secondary"
                onClick={() => void stopCapture()}
                disabled={!selected}
              >
                关闭捕获
              </button>
              <button
                className="secondary"
                onClick={() => void detachHud()}
                disabled={!hudTarget}
              >
                关闭 HUD
              </button>
              <p>{note}</p>
            </section>
          </div>
        )}

        {view === "运行记录" && (
          <RunsView
            games={games}
            execStatus={execStatus}
            focus={runsFocus}
            onFocus={setRunsFocus}
            onOpenScript={jumpToScript}
            onOpenLogs={() => switchView("日志")}
          />
        )}

        {view === "预览" && (
          <LiveView
            onSelected={setSelected}
            processes={gameProcesses}
            selected={selected}
            execStatus={execStatus}
            busyGameId={gameProcBusyId}
            floating={previewFloating}
            onToggleFloating={() => {
              setPreviewFloating((prev) => !prev);
              setPreviewMinimized(false);
            }}
            onLaunch={(gameId, name) => void launchGameById(gameId, name)}
            onTerminate={(gameId, name) => void terminateGameProcess(gameId, name)}
            onEnlarge={setPreviewingImage}
            screensOf={screenChoices}
            onGoto={(gameId, name, screen) => void gotoScreen(gameId, name, screen)}
          />
        )}

        {view === "游戏" && (
          <div className="split">
            <section className="list">
              <div className="list-title">
                游戏档案 <span>{games.length + (isCreatingGame ? 1 : 0)}</span>
              </div>
              {isCreatingGame && (
                <button className="selected draft-item" key="draft-game" type="button">
                  <b>
                    <span className="draft-badge">＋ 新建</span>
                    {game.name || "新建游戏..."}
                  </b>
                  <small>{game.id ? `ID: ${game.id}` : "配置中..."}</small>
                </button>
              )}
              {games.map((item) => (
                <button
                  className={game.id === item.id && !isCreatingGame ? "selected" : ""}
                  onClick={() => selectGame(item)}
                  key={item.id}
                >
                  <b>{item.name}</b>
                  <small>{item.process_name || "未绑定进程"}{item.remote_only ? " · 只在远程" : ""}</small>
                </button>
              ))}
            </section>
            <div className="game-right-col">
            {game.id && !isCreatingGame && (
              <div className="game-subtabs" role="tablist">
                <button
                  type="button"
                  role="tab"
                  aria-selected={gameSubTab === "basic"}
                  className={gameSubTab === "basic" ? "active" : ""}
                  onClick={() => setGameSubTab("basic")}
                >
                  ⚙️ 基础档案与运行设置
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={gameSubTab === "combat"}
                  className={gameSubTab === "combat" ? "active" : ""}
                  onClick={() => {
                    setGameSubTab("combat");
                    if (game.id) void loadCombatWorkspace(game.id);
                  }}
                >
                  ⚔️ 配队与可视化战斗轴
                  <span className="subtab-count">{combatProfiles.length}</span>
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={gameSubTab === "stamina"}
                  className={gameSubTab === "stamina" ? "active" : ""}
                  onClick={() => {
                    setGameSubTab("stamina");
                    if (game.id) void fetchSingleGameStamina(game.id);
                  }}
                >
                  ⚡ 体力与去向定时
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={gameSubTab === "assets"}
                  className={gameSubTab === "assets" ? "active" : ""}
                  onClick={() => {
                    setGameSubTab("assets");
                    if (game.id) void loadAssets(game.id);
                  }}
                >
                  🖼️ 画面与素材（给脚本认路）
                  {assetGameId === game.id && <span className="subtab-count">{assets.length}</span>}
                </button>
              </div>
            )}
            {(gameSubTab === "basic" || isCreatingGame) && (
            <form className="editor" onSubmit={saveGame}>
              <div className="editor-title">
                <div className="panel-actions">
                  <small>游戏配置</small>
                  <h2>{game.name || "新建游戏"}</h2>
                </div>
                <div className="editor-title-actions">
                  {game.id && !isCreatingGame && (() => {
                    const procState = gameProcesses.find((p) => p.game_id === game.id);
                    return (
                    <>
                      {procState?.running && (
                        <span className="game-running-pill" title={`PID: ${procState.pids.join(", ")}`}>
                          ● 运行中 ({procState.memory_mb} MB)
                        </span>
                      )}
                      <button
                        type="button"
                        className="secondary"
                        disabled={game.remote_only}
                        title={game.remote_only ? "只在远程电脑上用的游戏，这台电脑上不启动" : undefined}
                        onClick={() => void launch()}
                      >
                        启动进程
                      </button>
                      {procState?.running && (
                        <button
                          type="button"
                          className="secondary remove-btn"
                          disabled={gameProcBusyId === game.id}
                          onClick={() => void terminateGameProcess(game.id, game.name || game.id)}
                        >
                          {gameProcBusyId === game.id ? "关闭中..." : "🛑 关闭进程"}
                        </button>
                      )}
                      <button
                        type="button"
                        className="secondary remove-btn"
                        onClick={() => void deleteGame(game.id, game.name || game.id)}
                      >
                        删除游戏
                      </button>
                    </>
                    );
                  })()}
                </div>
              </div>
              <div className="form-grid">
                <label>
                  游戏 ID (可选)
                  <input
                    value={game.id}
                    onChange={(e) => {
                      const newId = e.target.value;
                      const oldId = game.id;
                      let newProcess = game.process_name;
                      if (!newProcess || newProcess === `${oldId}.exe` || newProcess === "game.exe") {
                        newProcess = newId ? `${newId}.exe` : "";
                      }
                      setGame({ ...game, id: newId, process_name: newProcess });
                    }}
                    placeholder="留空自动生成 (如 game_01)"
                  />
                </label>
                <label>
                  显示名称
                  <input
                    value={game.name}
                    onChange={(e) => setGame({ ...game, name: e.target.value })}
                    placeholder="星铁"
                  />
                </label>
                <label>
                  绑定进程
                  <input
                    value={game.process_name}
                    onChange={(e) =>
                      setGame({ ...game, process_name: e.target.value })
                    }
                    placeholder={game.id ? `${game.id}.exe（留空自动使用）` : "StarRail.exe"}
                  />
                </label>
              </div>
              {games.some((item) => item.id === game.id && item.remote_only) && (
                <label className="remote-only-row">
                  <input type="checkbox" checked={Boolean(game.remote_only)} onChange={(e) => setGame({ ...game, remote_only: e.target.checked })} />
                  <span>只在远程电脑上用<small>从远程协助的电脑上登记的。取消后，它的脚本也能操作这台电脑上的同名程序，先看一遍脚本再取消。</small></span>
                </label>
              )}
              <p className="note">游戏素材由工作区统一管理，脚本只保存 asset:// 逻辑引用，不再填写磁盘路径。</p>
              <h3>启动项（可选）</h3>
              <label>
                可执行文件
                <input
                  value={game.launch_path}
                  onChange={(e) => {
                    const val = e.target.value;
                    let newProcess = game.process_name;
                    let newCwd = game.launch_cwd;
                    if (val.trim()) {
                      const normalized = val.replace(/\\/g, "/");
                      const filename = normalized.split("/").pop() || "";
                      const oldFilename = game.launch_path.replace(/\\/g, "/").split("/").pop() || "";
                      const followsPath = !newProcess || newProcess.toLowerCase() === oldFilename.toLowerCase();
                      if (followsPath && filename.toLowerCase().endsWith(".exe")) {
                        newProcess = filename;
                      }
                      const lastSlash = normalized.lastIndexOf("/");
                      if (lastSlash > 0) {
                        newCwd = val.slice(0, lastSlash);
                      }
                    }
                    setGame({ ...game, launch_path: val, process_name: newProcess, launch_cwd: newCwd });
                  }}
                  placeholder="C:\\Program Files\\Starward\\Games\\hkrpg_cn\\StarRail.exe"
                />
              </label>
              <div className="form-grid">
                <label>
                  启动参数
                  <input
                    value={game.launch_args}
                    onChange={(e) =>
                      setGame({ ...game, launch_args: e.target.value })
                    }
                    placeholder="例如 --windowed（可选）"
                  />
                </label>
                <label>
                  工作目录
                  <input
                    value={game.launch_cwd}
                    onChange={(e) =>
                      setGame({ ...game, launch_cwd: e.target.value })
                    }
                    placeholder="留空自动使用可执行文件所在目录"
                  />
                </label>
                <label>
                  启动后等待（秒）
                  <input
                    type="number"
                    min="0"
                    max="120"
                    value={game.launch_wait_seconds}
                    onChange={(e) =>
                      setGame({
                        ...game,
                        launch_wait_seconds: Number(e.target.value),
                      })
                    }
                  />
                </label>
                <label>
                  启动脚本
                  <select
                    value={game.launch_script ?? ""}
                    onChange={(e) => setGame({ ...game, launch_script: e.target.value })}
                    title="要先过启动器的游戏选一个脚本，点启动时改跑它"
                  >
                    <option value="">不用，直接启动程序</option>
                    {scripts
                      .filter((s) => s.game_id === game.id)
                      .map((s) => (
                        <option key={s.id} value={s.id}>
                          {s.name} ({s.id})
                        </option>
                      ))}
                  </select>
                </label>
                <label>
                  启动器进程
                  <input
                    value={game.launcher_process ?? ""}
                    onChange={(e) => setGame({ ...game, launcher_process: e.target.value })}
                    placeholder="例如 games.exe；关闭游戏时一起关掉，留空不管"
                  />
                </label>
                {(
                  [
                    ["stamina_sync_script", "体力同步脚本", "只读一次体力、不消耗；同步体力时跑它"],
                    ["stamina_exit_script", "清体力中断后脚本", "清体力打到一半失败时跑它，用来退出副本"],
                  ] as const
                ).map(([key, label, hint]) => (
                  <label key={key}>
                    {label}
                    <select value={game[key] ?? ""} onChange={(e) => setGame({ ...game, [key]: e.target.value })} title={hint}>
                      <option value="">不用</option>
                      {scripts
                        .filter((s) => s.game_id === game.id)
                        .map((s) => (
                          <option key={s.id} value={s.id}>
                            {s.name} ({s.id})
                          </option>
                        ))}
                    </select>
                  </label>
                ))}
                <label>
                  锁定窗口大小
                  <input
                    value={game.window_size ?? ""}
                    onChange={(e) =>
                      setGame({ ...game, window_size: e.target.value })
                    }
                    placeholder="例如 1920x1080；启动、绑定和每次跑脚本前把窗口内容区调到这个大小，留空不管"
                  />
                </label>
                <label>
                  素材参考分辨率
                  <input
                    value={game.reference_resolution ?? ""}
                    onChange={(e) =>
                      setGame({ ...game, reference_resolution: e.target.value })
                    }
                    placeholder="例如 1280x720；没记录来源分辨率的旧素材按这个尺寸换算缩放，留空则自动多尺度搜索"
                  />
                </label>
                <label>
                  OCR 语言
                  <select
                    value={game.ocr_lang ?? ""}
                    onChange={(e) => setGame({ ...game, ocr_lang: e.target.value })}
                  >
                    <option value="">中文 / 英文 / 日文 (默认)</option>
                    <option value="korean">韩文</option>
                    <option value="latin">拉丁字母 (法德西葡意越等)</option>
                    <option value="cyrillic">西里尔字母 (俄文等)</option>
                    <option value="eslav">东斯拉夫 (俄/乌/白俄)</option>
                    <option value="arabic">阿拉伯文</option>
                    <option value="th">泰文</option>
                    <option value="el">希腊文</option>
                    <option value="devanagari">天城文 (印地文等)</option>
                    <option value="ta">泰米尔文</option>
                    <option value="te">泰卢固文</option>
                    <option value="ka">卡纳达文</option>
                  </select>
                </label>
                <label>
                  独立虚拟屏隔离（后台测试）
                  <select
                    value={game.virtual_display ? "true" : "false"}
                    onChange={(e) => setGame({ ...game, virtual_display: e.target.value === "true" })}
                  >
                    <option value="false">关闭（正常窗口运行）</option>
                    <option value="true">开启（自动挂载/移入 Parsec 虚拟屏并退出自毁）</option>
                  </select>
                </label>
              </div>
              <footer>
                <span>{note}</span>
                <button type="submit">保存配置</button>
              </footer>
            </form>
            )}
            {game.id && !isCreatingGame && gameSubTab === "combat" && (
              <section className="combat-panel">
                <div className="asset-library-heading">
                  <div>
                    <small>COMBAT WORKBENCH · CHARACTER &amp; SKILL ROTATION</small>
                    <h2>⚔️ 配队与战斗轴工作台（{game.name || game.id}）</h2>
                  </div>
                  <div className="combat-head-actions">
                    <select
                      aria-label="选择战斗档案"
                      value={combatProfile?.id || ""}
                      onChange={(e) => {
                        const chosen = combatProfiles.find((p) => p.id === e.target.value) || null;
                        setCombatProfile(chosen);
                        setCombatInspect(null);
                      }}
                    >
                      <option value="">选择配队战斗档案...</option>
                      {combatProfiles.map((p) => (
                        <option key={p.id} value={p.id}>
                          {p.name} ({p.id})
                        </option>
                      ))}
                    </select>
                    <button
                      type="button"
                      className="secondary"
                      onClick={() => {
                        const known = `${game.id} ${game.name}`.toLowerCase();
                        const defaultAdapter = combatAdapters.find((a) => a.game_hints?.some((hint) => known.includes(hint)))?.id ?? "generic";
                        setCombatProfile(blankCombatProfile(game.id, defaultAdapter));
                        setCombatInspect(null);
                      }}
                    >
                      ＋ 新建战斗轴
                    </button>
                    <button type="button" className="secondary" onClick={() => void loadCombatWorkspace(game.id)}>
                      刷新
                    </button>
                  </div>
                </div>
                {!combatProfile ? (
                  <p className="asset-empty">
                    当前游戏尚未选中或配置战斗档案。可点击「＋ 新建战斗轴」，使用人物头像库与技能名称直接可视化编排战斗轴。
                  </p>
                ) : (
                  <div className="combat-editor-body">
                    <div className="form-grid">
                      <label>
                        档案 ID
                        <input
                          value={combatProfile.id}
                          onChange={(e) => setCombatProfile({ ...combatProfile, id: e.target.value })}
                          placeholder="例如 endfield_fire_team"
                        />
                      </label>
                      <label>
                        配队轴名称
                        <input
                          value={combatProfile.name}
                          onChange={(e) => setCombatProfile({ ...combatProfile, name: e.target.value })}
                        />
                      </label>
                      <label>
                        单游戏战斗适配器
                        <select
                          value={combatProfile.adapter}
                          onChange={(e) => setCombatProfile({ ...combatProfile, adapter: e.target.value })}
                        >
                          {combatAdapters.map((ad) => (
                            <option key={ad.id} value={ad.id}>
                              {ad.name}
                            </option>
                          ))}
                        </select>
                      </label>
                      <label>
                        节奏倍率（tempo）
                        <input
                          type="number"
                          step="0.05"
                          min="0.4"
                          max="3.0"
                          value={combatProfile.tempo}
                          onChange={(e) => setCombatProfile({ ...combatProfile, tempo: Number(e.target.value) || 1.0 })}
                        />
                      </label>
                      <label>
                        进战自动识别人物配队
                        <select
                          value={combatProfile.auto_identify_squad ? "true" : "false"}
                          onChange={(e) => setCombatProfile({ ...combatProfile, auto_identify_squad: e.target.value === "true" })}
                        >
                          <option value="false">关闭（按下方固定配队与人名）</option>
                          <option value="true">开启（用人物头像库自动校正站位）</option>
                        </select>
                      </label>
                      <label>
                        人物识别区（比例）
                        <input
                          value={combatProfile.squad_scan_region}
                          onChange={(e) => setCombatProfile({ ...combatProfile, squad_scan_region: e.target.value })}
                          placeholder="例如 0.82 0.24 0.17 0.46；留空扫描全屏"
                        />
                      </label>
                    </div>

                    <div className="combat-squad-section">
                      <div className="combat-subhead">
                        <strong>🧑‍🤝‍🧑 阵容与技能名称配置（填写人名后，组轴可自动“按人名跟随站位”）</strong>
                        <div className="combat-subhead-btns">
                          <button type="button" className="secondary" onClick={() => void identifyCharactersNow(game.id)}>
                            🔍 识别当前画面人物
                          </button>
                          <button type="button" className="secondary" onClick={() => switchView("设置")}>
                            🖼️ 管理人物识别素材 ({characters.length})
                          </button>
                        </div>
                      </div>
                      <div className="combat-squad-grid">
                        {combatProfile.squad.map((slotItem, sIdx) => {
                          const charEntry =
                            characters.find((c) => c.character_id && c.character_id === slotItem.character_id) ||
                            characters.find((c) => c.character_name && c.character_name === slotItem.character_name);
                          const avatarUrl =
                            charEntry?.assets.find((a) => a.id === slotItem.asset_id)?.url ||
                            charEntry?.assets[0]?.url ||
                            "";
                          return (
                            <div className={`combat-slot-card role-${slotItem.role || "main_dps"}`} key={slotItem.slot}>
                              <div className="combat-slot-top">
                                {avatarUrl ? (
                                  <img className="combat-slot-avatar" src={avatarUrl} alt={slotItem.character_name || `槽位${slotItem.slot}`} />
                                ) : (
                                  <div className="combat-slot-avatar-placeholder">#{slotItem.slot}</div>
                                )}
                                <div className="combat-slot-idmeta">
                                  <span className="combat-slot-title">
                                    #{slotItem.slot} 号位 · {ROLE_LABEL_MAP[slotItem.role] || "主C"}
                                  </span>
                                  <input
                                    aria-label={`${slotItem.slot}号位人物名称`}
                                    value={slotItem.character_name}
                                    onChange={(e) => {
                                      const val = e.target.value;
                                      const next = [...combatProfile.squad];
                                      next[sIdx] = { ...slotItem, character_name: val };
                                      setCombatProfile({ ...combatProfile, squad: next });
                                    }}
                                    placeholder="输入人物名，如 佩丽卡"
                                  />
                                </div>
                              </div>
                              {characters.length > 0 && (
                                <select
                                  aria-label={`${slotItem.slot}号位关联素材库人物`}
                                  value={slotItem.character_id}
                                  onChange={(e) => {
                                    const cid = e.target.value;
                                    const ch = characters.find((c) => c.character_id === cid);
                                    const next = [...combatProfile.squad];
                                    next[sIdx] = {
                                      ...slotItem,
                                      character_id: cid,
                                      character_name: ch?.character_name || slotItem.character_name,
                                      asset_id: ch?.primary_asset_id || "",
                                      role: ch?.role || slotItem.role,
                                    };
                                    setCombatProfile({ ...combatProfile, squad: next });
                                  }}
                                >
                                  <option value="">关联人物头像素材（可选）...</option>
                                  {characters.map((ch) => (
                                    <option key={ch.character_id} value={ch.character_id}>
                                      {ch.character_name} ({ch.character_id})
                                    </option>
                                  ))}
                                </select>
                              )}
                              <div className="combat-slot-role-row">
                                <select
                                  aria-label={`${slotItem.slot}号位职能`}
                                  value={slotItem.role}
                                  onChange={(e) => {
                                    const next = [...combatProfile.squad];
                                    next[sIdx] = { ...slotItem, role: e.target.value };
                                    setCombatProfile({ ...combatProfile, squad: next });
                                  }}
                                >
                                  <option value="main_dps">主C (main_dps)</option>
                                  <option value="sub_dps">副C (sub_dps)</option>
                                  <option value="breaker">破韧 (breaker)</option>
                                  <option value="support">辅助 (support)</option>
                                </select>
                                <label className="combat-hold-check">
                                  <input
                                    type="checkbox"
                                    checked={slotItem.prefer_hold_ultimate}
                                    onChange={(e) => {
                                      const next = [...combatProfile.squad];
                                      next[sIdx] = { ...slotItem, prefer_hold_ultimate: e.target.checked };
                                      setCombatProfile({ ...combatProfile, squad: next });
                                    }}
                                  />
                                  长按大招
                                </label>
                              </div>
                              <div className="combat-slot-skill-names">
                                <input
                                  value={slotItem.skill_name || ""}
                                  onChange={(e) => {
                                    const next = [...combatProfile.squad];
                                    next[sIdx] = { ...slotItem, skill_name: e.target.value };
                                    setCombatProfile({ ...combatProfile, squad: next });
                                  }}
                                  placeholder="战技名称(选填)"
                                />
                                <input
                                  className="combat-key-badge-input"
                                  value={slotItem.skill_key}
                                  onChange={(e) => {
                                    const next = [...combatProfile.squad];
                                    next[sIdx] = { ...slotItem, skill_key: e.target.value };
                                    setCombatProfile({ ...combatProfile, squad: next });
                                  }}
                                  title="战技键位"
                                  placeholder="键"
                                />
                              </div>
                              <div className="combat-slot-skill-names">
                                <input
                                  value={slotItem.ultimate_name || ""}
                                  onChange={(e) => {
                                    const next = [...combatProfile.squad];
                                    next[sIdx] = { ...slotItem, ultimate_name: e.target.value };
                                    setCombatProfile({ ...combatProfile, squad: next });
                                  }}
                                  placeholder="终结技名称(选填)"
                                />
                                <input
                                  className="combat-key-badge-input"
                                  value={slotItem.ultimate_key}
                                  onChange={(e) => {
                                    const next = [...combatProfile.squad];
                                    next[sIdx] = { ...slotItem, ultimate_key: e.target.value };
                                    setCombatProfile({ ...combatProfile, squad: next });
                                  }}
                                  title="大招键位"
                                  placeholder="键"
                                />
                              </div>
                              {combatProfile.adapter === "wuwa" && (
                                <div className="combat-slot-skill-names">
                                  <input
                                    value={slotItem.combo_name ?? ""}
                                    onChange={(e) => {
                                      const next = [...combatProfile.squad];
                                      next[sIdx] = { ...slotItem, combo_name: e.target.value };
                                      setCombatProfile({ ...combatProfile, squad: next });
                                    }}
                                    placeholder="声骸技能名称(选填)"
                                  />
                                  <input
                                    className="combat-key-badge-input"
                                    value={slotItem.combo_key}
                                    onChange={(e) => {
                                      const next = [...combatProfile.squad];
                                      next[sIdx] = { ...slotItem, combo_key: e.target.value };
                                      setCombatProfile({ ...combatProfile, squad: next });
                                    }}
                                    title="声骸技能键位"
                                    placeholder="键"
                                  />
                                </div>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    </div>

                    <div className="combat-workbench-tabs">
                      <button
                        type="button"
                        className={combatSubPanel === "timeline" ? "" : "secondary"}
                        onClick={() => setCombatSubPanel("timeline")}
                      >
                        🎼 人名/技能组轴编排 ({combatProfile.opener_steps.length}+{combatProfile.loop_steps.length})
                      </button>
                      <button
                        type="button"
                        className={combatSubPanel === "triggers" ? "" : "secondary"}
                        onClick={() => setCombatSubPanel("triggers")}
                      >
                        ⚡ 反应式插轴与结束条件 ({combatProfile.triggers.length})
                      </button>
                      <button
                        type="button"
                        className={combatSubPanel === "hud" ? "" : "secondary"}
                        onClick={() => setCombatSubPanel("hud")}
                      >
                        📡 HUD 感知点与抓帧实测 ({combatProfile.indicators.length})
                      </button>
                    </div>

                    {combatSubPanel === "timeline" && (
                      <div className="combat-timeline-workbench">
                        <div className="combat-palette-card">
                          <div className="combat-palette-header">
                            <strong>点击角色技能或战术动作，直接添加到右侧：</strong>
                            <div className="combat-target-switch">
                              <button
                                type="button"
                                className={combatRotationTarget === "opener" ? "" : "secondary"}
                                onClick={() => setCombatRotationTarget("opener")}
                              >
                                🚀 正在编排：起手轴 ({combatProfile.opener_steps.length})
                              </button>
                              <button
                                type="button"
                                className={combatRotationTarget === "loop" ? "" : "secondary"}
                                onClick={() => setCombatRotationTarget("loop")}
                              >
                                🔁 正在编排：主循环轴 ({combatProfile.loop_steps.length})
                              </button>
                            </div>
                          </div>

                          <div className="combat-char-skill-rows">
                            {combatProfile.squad.map((slotItem) => {
                              const hasName = Boolean(slotItem.character_name.trim() || slotItem.character_id.trim());
                              const charTarget = slotItem.character_name.trim() || slotItem.character_id.trim();
                              const displayLabel = charTarget || `#${slotItem.slot}号位`;
                              const chEntry = characters.find(
                                (c) => c.character_id === slotItem.character_id || c.character_name === slotItem.character_name,
                              );
                              const avatarUrl =
                                chEntry?.assets.find((a) => a.id === slotItem.asset_id)?.url || chEntry?.assets[0]?.url || "";
                              const skillExpr = hasName
                                ? `cast_char("${charTarget}", "skill")`
                                : `cast_slot(${slotItem.slot}, "skill")`;
                              const ultExpr = hasName
                                ? `cast_char("${charTarget}", "ultimate")`
                                : `cast_slot(${slotItem.slot}, "ultimate")`;
                              const skillLabel = slotItem.skill_name?.trim() || "战技";
                              const ultLabel = slotItem.ultimate_name?.trim() || "终结技";
                              return (
                                <div className="combat-palette-char-row" key={slotItem.slot}>
                                  <div className="combat-palette-char-who">
                                    {avatarUrl ? (
                                      <img src={avatarUrl} alt={displayLabel} />
                                    ) : (
                                      <span className="mini-slot-dot">#{slotItem.slot}</span>
                                    )}
                                    <b>{displayLabel}</b>
                                    <small>{ROLE_LABEL_MAP[slotItem.role] || "队员"}</small>
                                  </div>
                                  <div className="combat-palette-char-btns">
                                    <button
                                      type="button"
                                      className="skill-chip skill"
                                      onClick={() => addCombatStep(skillExpr)}
                                      title={skillExpr}
                                    >
                                      ＋ {skillLabel} ({slotItem.skill_key || slotItem.slot})
                                    </button>
                                    <button
                                      type="button"
                                      className="skill-chip ultimate"
                                      onClick={() => addCombatStep(ultExpr)}
                                      title={ultExpr}
                                    >
                                      ＋ {ultLabel} ({slotItem.prefer_hold_ultimate ? "长按" : ""}{slotItem.ultimate_key || slotItem.slot})
                                    </button>
                                    {slotItem.combo_name && (
                                      <button
                                        type="button"
                                        className="skill-chip combo"
                                        onClick={() => addCombatStep(ultExpr.replace('"ultimate"', '"combo"'))}
                                      >
                                        ＋ {slotItem.combo_name} ({slotItem.combo_key})
                                      </button>
                                    )}
                                  </div>
                                </div>
                              );
                            })}
                          </div>

                          <div className="combat-global-palette">
                            {combatProfile.adapter !== "wuwa" && <button type="button" className="skill-chip combo" onClick={() => addCombatStep("combo_link()")}>
                              ⚡ ＋ 连携技 (E)
                            </button>}
                            <button type="button" className="skill-chip basic" onClick={() => addCombatStep("basic_attack(0.8)")}>
                              🗡️ ＋ 普攻 0.8s
                            </button>
                            <button type="button" className="skill-chip basic" onClick={() => addCombatStep("basic_attack(1.5)")}>
                              🗡️ ＋ 普攻 1.5s
                            </button>
                            <button type="button" className="skill-chip utility" onClick={() => addCombatStep("dodge()")}>
                              🛡️ ＋ 闪避 (Shift)
                            </button>
                            <button type="button" className="skill-chip utility" onClick={() => addCombatStep("sleep(seconds=0.5)")}>
                              ⏱️ ＋ 等待 0.5s
                            </button>
                            {combatProfile.indicators.some((ind) => ind.id === "sp_bar") && (
                              <>
                                <button
                                  type="button"
                                  className="skill-chip combo"
                                  onClick={() => addCombatStep('wait_until(cond="sp_bar>=0.34", timeout=3.5, while_waiting="basic_attack(0.5)")')}
                                  title="边普攻攒技力边等满 1 格后释放下一技能"
                                >
                                  ⏳ ＋ 等1格技力
                                </button>
                                <button
                                  type="button"
                                  className="skill-chip combo"
                                  onClick={() => addCombatStep('wait_until(cond="sp_bar>=0.66", timeout=4.5, while_waiting="basic_attack(0.6)")')}
                                  title="攒满 2 格技力后再一起开爆发"
                                >
                                  ⏳ ＋ 等2格技力合轴
                                </button>
                                <button
                                  type="button"
                                  className="skill-chip skill"
                                  onClick={() =>
                                    addCombatStep('if_state(cond="sp_bar>=0.34", then="cast_slot(1, \\"skill\\"); combo_link()", else="basic_attack(0.8)")')
                                  }
                                  title="有技力放 1 号位技能+连携，没技力改打普攻"
                                >
                                  🔋 ＋ 条件放1号位
                                </button>
                              </>
                            )}
                            {combatProfile.adapter === "wuwa" && (
                              <button
                                type="button"
                                className="skill-chip basic"
                                onClick={() => addCombatStep('combo(keys="左键*4 E 0.5 左键*4")')}
                                title="加进去后在「源码视图」里改按键和间隔"
                              >
                                🎹 ＋ 连招
                              </button>
                            )}
                            <div className="combat-quick-char-add">
                              <input
                                value={quickCharName}
                                onChange={(e) => setQuickCharName(e.target.value)}
                                placeholder="按任意人名插入..."
                              />
                              <button
                                type="button"
                                className="secondary"
                                disabled={!quickCharName.trim()}
                                onClick={() => {
                                  addCombatStep(`cast_char("${quickCharName.trim()}", "skill")`);
                                  setQuickCharName("");
                                }}
                              >
                                插战技
                              </button>
                            </div>
                          </div>
                        </div>

                        <div className="combat-sequence-card">
                          <div className="combat-sequence-head">
                            <strong>
                              {combatRotationTarget === "opener" ? "🚀 起手轴步骤流" : "🔁 主循环轴步骤流"}
                            </strong>
                            <div className="combat-sequence-tools">
                              <button
                                type="button"
                                className="secondary"
                                disabled={combatBusy}
                                onClick={() => void importMacroToCombatLoop()}
                              >
                                🎙️ 从宏录制导入
                              </button>
                              <button
                                type="button"
                                className={combatCodeMode ? "" : "secondary"}
                                onClick={() => setCombatCodeMode((v) => !v)}
                              >
                                {combatCodeMode ? "积木视图" : "源码视图"}
                              </button>
                            </div>
                          </div>

                          {combatCodeMode ? (
                            <textarea
                              rows={8}
                              value={(combatRotationTarget === "opener" ? combatProfile.opener_steps : combatProfile.loop_steps).join("\n")}
                              onChange={(e) => {
                                const parsed = e.target.value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
                                setCombatProfile(
                                  combatRotationTarget === "opener"
                                    ? { ...combatProfile, opener_steps: parsed }
                                    : { ...combatProfile, loop_steps: parsed },
                                );
                              }}
                            />
                          ) : (
                            <div className="combat-block-list">
                              {(combatRotationTarget === "opener" ? combatProfile.opener_steps : combatProfile.loop_steps).length === 0 ? (
                                <p className="asset-empty">暂无步骤，点击上方「人名 + 技能」积木按钮即可快速组轴。</p>
                              ) : (
                                (combatRotationTarget === "opener" ? combatProfile.opener_steps : combatProfile.loop_steps).map((expr, sIdx) => {
                                  const info = describeCombatStep(expr, combatProfile.squad, characters);
                                  return (
                                    <div className={`combat-block-item tone-${info.tone}`} key={`${expr}-${sIdx}`}>
                                      <span className="combat-block-idx">{sIdx + 1}</span>
                                      {info.avatarUrl && <img className="combat-block-avatar" src={info.avatarUrl} alt="" />}
                                      <div className="combat-block-main">
                                        <div className="combat-block-title-row">
                                          <span className={`combat-block-badge tone-${info.tone}`}>{info.badge}</span>
                                          <b>{info.title}</b>
                                        </div>
                                        <small>{info.subtitle} · <code>{expr}</code></small>
                                      </div>
                                      {info.editableKind && info.durationSec !== null && (
                                        <input
                                          type="number"
                                          step="0.1"
                                          min="0.1"
                                          max="10"
                                          className="combat-block-sec-input"
                                          value={info.durationSec}
                                          onChange={(e) => {
                                            const v = Math.max(0.1, Number(e.target.value) || 0.5);
                                            const nextExpr = info.editableKind === "sleep" ? `sleep(seconds=${v})` : `basic_attack(${v})`;
                                            updateCombatStepValue(sIdx, nextExpr);
                                          }}
                                          title="调整秒数"
                                        />
                                      )}
                                      <div className="combat-block-ops">
                                        <button type="button" className="secondary" onClick={() => moveCombatStep(sIdx, -1)} title="上移">↑</button>
                                        <button type="button" className="secondary" onClick={() => moveCombatStep(sIdx, 1)} title="下移">↓</button>
                                        <button type="button" className="secondary" onClick={() => addCombatStep(expr)} title="复制">＋</button>
                                        <button type="button" className="secondary remove-btn" onClick={() => removeCombatStep(sIdx)} title="删除">✕</button>
                                      </div>
                                    </div>
                                  );
                                })
                              )}
                            </div>
                          )}
                        </div>
                      </div>
                    )}

                    {combatSubPanel === "triggers" && (
                      <div className="combat-triggers-panel">
                        <div className="combat-subhead">
                          <strong>⚡ 高优先级反应式插轴规则（检测亮起即打断平A插入技能）</strong>
                          <button
                            type="button"
                            className="secondary"
                            onClick={() => {
                              const firstInd = combatProfile.indicators[0]?.id || "combo_ready";
                              const newRule: CombatTriggerRule = {
                                id: `trig_${Date.now().toString(36).slice(-4)}`,
                                name: "新插轴规则",
                                indicator_id: firstInd,
                                when: "active",
                                priority: 100,
                                cooldown_seconds: 1.5,
                                steps: ["combo_link()"],
                                enabled: true,
                              };
                              setCombatProfile({ ...combatProfile, triggers: [...combatProfile.triggers, newRule] });
                            }}
                          >
                            ＋ 新增插轴规则
                          </button>
                        </div>
                        {combatProfile.triggers.map((rule, rIdx) => {
                          const reqAll = rule.require_all || [];
                          return (
                          <div className="combat-rule-card" key={rule.id}>
                          <div className="combat-rule-row">
                            <label className="combat-hold-check">
                              <input
                                type="checkbox"
                                checked={rule.enabled}
                                onChange={(e) => {
                                  const next = [...combatProfile.triggers];
                                  next[rIdx] = { ...rule, enabled: e.target.checked };
                                  setCombatProfile({ ...combatProfile, triggers: next });
                                }}
                              />
                              启用
                            </label>
                            <input
                              value={rule.name}
                              onChange={(e) => {
                                const next = [...combatProfile.triggers];
                                next[rIdx] = { ...rule, name: e.target.value };
                                setCombatProfile({ ...combatProfile, triggers: next });
                              }}
                              placeholder="规则名"
                            />
                            <select
                              value={rule.indicator_id}
                              onChange={(e) => {
                                const next = [...combatProfile.triggers];
                                next[rIdx] = { ...rule, indicator_id: e.target.value };
                                setCombatProfile({ ...combatProfile, triggers: next });
                              }}
                            >
                              <option value="">(使用下方合轴多条件)</option>
                              {combatProfile.indicators.map((ind) => (
                                <option key={ind.id} value={ind.id}>{ind.label || ind.id}</option>
                              ))}
                              {rule.indicator_id && !combatProfile.indicators.some((i) => i.id === rule.indicator_id) && (
                                <option value={rule.indicator_id}>{rule.indicator_id}</option>
                              )}
                            </select>
                            <select
                              value={rule.when}
                              onChange={(e) => {
                                const next = [...combatProfile.triggers];
                                next[rIdx] = { ...rule, when: e.target.value as "active" | "inactive" };
                                setCombatProfile({ ...combatProfile, triggers: next });
                              }}
                            >
                              <option value="active">满足/亮起时</option>
                              <option value="inactive">消失/不满足时</option>
                            </select>
                            <input
                              value={rule.steps.join("; ")}
                              onChange={(e) => {
                                const next = [...combatProfile.triggers];
                                next[rIdx] = {
                                  ...rule,
                                  steps: e.target.value.split(";").map((s) => s.trim()).filter(Boolean),
                                };
                                setCombatProfile({ ...combatProfile, triggers: next });
                              }}
                              placeholder="多步协同动作，如 cast_char(&quot;洁尔佩塔&quot;, &quot;ultimate&quot;); combo_link()"
                              style={{ flex: 1, minWidth: 220 }}
                            />
                            <input
                              type="number"
                              value={rule.priority}
                              onChange={(e) => {
                                const next = [...combatProfile.triggers];
                                next[rIdx] = { ...rule, priority: Number(e.target.value) || 100 };
                                setCombatProfile({ ...combatProfile, triggers: next });
                              }}
                              title="优先级（越大越先）"
                              style={{ width: 62 }}
                            />
                            <input
                              type="number"
                              step="0.2"
                              value={rule.cooldown_seconds}
                              onChange={(e) => {
                                const next = [...combatProfile.triggers];
                                next[rIdx] = { ...rule, cooldown_seconds: Number(e.target.value) || 0 };
                                setCombatProfile({ ...combatProfile, triggers: next });
                              }}
                              title="冷却秒数"
                              style={{ width: 64 }}
                            />
                            <button
                              type="button"
                              className="secondary remove-btn"
                              onClick={() =>
                                setCombatProfile({
                                  ...combatProfile,
                                  triggers: combatProfile.triggers.filter((_, idx) => idx !== rIdx),
                                })
                              }
                            >
                              ✕
                            </button>
                          </div>
                          <div className="combat-rule-sync-bar">
                            <span>🤝 协同等待前提（require_all · 全部同时就绪才一起放）：</span>
                            {combatProfile.indicators.map((ind) => {
                              const checked = reqAll.includes(ind.id);
                              return (
                                <button
                                  type="button"
                                  key={ind.id}
                                  className={`sync-cond-pill ${checked ? "active" : ""}`}
                                  onClick={() => {
                                    const nextAll = checked ? reqAll.filter((x) => x !== ind.id) : [...reqAll, ind.id];
                                    const next = [...combatProfile.triggers];
                                    next[rIdx] = { ...rule, require_all: nextAll };
                                    setCombatProfile({ ...combatProfile, triggers: next });
                                  }}
                                >
                                  {checked ? "✓ " : ""}{ind.label || ind.id}
                                </button>
                              );
                            })}
                          </div>
                          </div>
                          );
                        })}
                        <div className="combat-completion-grid">
                          <label>
                            胜利/结束指标 ID
                            <select
                              value={combatProfile.completion.until_indicator_id}
                              onChange={(e) =>
                                setCombatProfile({
                                  ...combatProfile,
                                  completion: { ...combatProfile.completion, until_indicator_id: e.target.value },
                                })
                              }
                            >
                              <option value="">不使用</option>
                              {combatProfile.indicators.map((ind) => (
                                <option key={ind.id} value={ind.id}>{ind.label || ind.id}</option>
                              ))}
                            </select>
                          </label>
                          <label>
                            目标存活指标 ID
                            <select
                              value={combatProfile.completion.target_indicator_id}
                              onChange={(e) =>
                                setCombatProfile({
                                  ...combatProfile,
                                  completion: { ...combatProfile.completion, target_indicator_id: e.target.value },
                                })
                              }
                            >
                              <option value="">不使用</option>
                              {combatProfile.indicators.map((ind) => (
                                <option key={ind.id} value={ind.id}>{ind.label || ind.id}</option>
                              ))}
                            </select>
                          </label>
                          <label title="放大招的过场会把界面文字藏起来几秒，要连续消失这么久才算打完">
                            目标消失多久算打完(秒)
                            <input
                              type="number"
                              min={0}
                              max={30}
                              step={0.5}
                              value={combatProfile.completion.absent_seconds ?? 0}
                              onChange={(e) =>
                                setCombatProfile({
                                  ...combatProfile,
                                  completion: { ...combatProfile.completion, absent_seconds: Number(e.target.value) || 0 },
                                })
                              }
                            />
                          </label>
                          <label>
                            最少循环轮数
                            <input
                              type="number"
                              value={combatProfile.completion.min_loops}
                              onChange={(e) =>
                                setCombatProfile({
                                  ...combatProfile,
                                  completion: { ...combatProfile.completion, min_loops: Number(e.target.value) || 0 },
                                })
                              }
                            />
                          </label>
                          <label>
                            最大循环轮数
                            <input
                              type="number"
                              value={combatProfile.completion.max_loops}
                              onChange={(e) =>
                                setCombatProfile({
                                  ...combatProfile,
                                  completion: { ...combatProfile.completion, max_loops: Number(e.target.value) || 1 },
                                })
                              }
                            />
                          </label>
                          <label>
                            总超时(秒)
                            <input
                              type="number"
                              value={combatProfile.completion.max_duration_seconds}
                              onChange={(e) =>
                                setCombatProfile({
                                  ...combatProfile,
                                  completion: { ...combatProfile.completion, max_duration_seconds: Number(e.target.value) || 90 },
                                })
                              }
                            />
                          </label>
                        </div>
                      </div>
                    )}

                    {combatSubPanel === "hud" && (
                      <div className="combat-hud-panel">
                        <div className="combat-subhead">
                          <strong>📡 微区视觉感知点配置（纯 OpenCV 颜色/亮度毫秒级判定，OCR 自带节流）</strong>
                          <button
                            type="button"
                            className="secondary"
                            onClick={() => {
                              const newInd: HudIndicatorSpec = {
                                id: `ind_${Date.now().toString(36).slice(-4)}`,
                                label: "新 HUD 感知区",
                                kind: "hsv_ratio",
                                region: "0.70 0.60 0.15 0.15",
                                color_preset: "gold",
                                threshold: 0.2,
                                comparator: "gte",
                                pattern: "",
                                check_interval_seconds: 0.9,
                              };
                              setCombatProfile({ ...combatProfile, indicators: [...combatProfile.indicators, newInd] });
                            }}
                          >
                            ＋ 新增 HUD 感知点
                          </button>
                        </div>
                        {combatProfile.indicators.map((ind, iIdx) => (
                          <div className="combat-ind-edit-row" key={ind.id}>
                            <input
                              value={ind.id}
                              onChange={(e) => {
                                const next = [...combatProfile.indicators];
                                next[iIdx] = { ...ind, id: e.target.value };
                                setCombatProfile({ ...combatProfile, indicators: next });
                              }}
                              placeholder="指标ID"
                            />
                            <input
                              value={ind.label}
                              onChange={(e) => {
                                const next = [...combatProfile.indicators];
                                next[iIdx] = { ...ind, label: e.target.value };
                                setCombatProfile({ ...combatProfile, indicators: next });
                              }}
                              placeholder="说明名称"
                            />
                            <select
                              value={ind.kind}
                              onChange={(e) => {
                                const next = [...combatProfile.indicators];
                                next[iIdx] = { ...ind, kind: e.target.value as HudIndicatorSpec["kind"] };
                                setCombatProfile({ ...combatProfile, indicators: next });
                              }}
                            >
                              <option value="hsv_ratio">HSV 色块占比</option>
                              <option value="bar_fill">能量/技力进度条</option>
                              <option value="luma_threshold">亮度均值</option>
                              <option value="template">图像模板</option>
                              <option value="ocr_text">节流 OCR 文字</option>
                            </select>
                            <input
                              value={ind.region}
                              onChange={(e) => {
                                const next = [...combatProfile.indicators];
                                next[iIdx] = { ...ind, region: e.target.value };
                                setCombatProfile({ ...combatProfile, indicators: next });
                              }}
                              placeholder="比例 x y w h"
                            />
                            {(ind.kind === "hsv_ratio" || ind.kind === "bar_fill") ? (
                              <>
                              <select
                                value={ind.color_preset}
                                onChange={(e) => {
                                  const next = [...combatProfile.indicators];
                                  next[iIdx] = { ...ind, color_preset: e.target.value };
                                  setCombatProfile({ ...combatProfile, indicators: next });
                                }}
                              >
                                <option value="gold">金色(gold)</option>
                                <option value="cyan">青蓝(cyan)</option>
                                <option value="green">绿色(green)</option>
                                <option value="red">红色(red)</option>
                                <option value="white">纯白(white)</option>
                                <option value="bright">高亮(bright)</option>
                              </select>
                              {ind.kind === "bar_fill" && (
                                <input
                                  type="number"
                                  min="0"
                                  max="12"
                                  value={ind.segments || 0}
                                  onChange={(e) => {
                                    const next = [...combatProfile.indicators];
                                    next[iIdx] = { ...ind, segments: Math.max(0, Number(e.target.value) || 0) };
                                    setCombatProfile({ ...combatProfile, indicators: next });
                                  }}
                                  title="分格数（如终末地 3 格技力条填 3）"
                                  placeholder="格"
                                  style={{ width: 54 }}
                                />
                              )}
                              </>
                            ) : (
                              <input
                                value={ind.pattern}
                                onChange={(e) => {
                                  const next = [...combatProfile.indicators];
                                  next[iIdx] = { ...ind, pattern: e.target.value };
                                  setCombatProfile({ ...combatProfile, indicators: next });
                                }}
                                placeholder={ind.kind === "ocr_text" ? "关键词如 击败|敌人" : "asset://..."}
                              />
                            )}
                            <input
                              type="number"
                              step="0.05"
                              value={ind.threshold}
                              onChange={(e) => {
                                const next = [...combatProfile.indicators];
                                next[iIdx] = { ...ind, threshold: Number(e.target.value) || 0 };
                                setCombatProfile({ ...combatProfile, indicators: next });
                              }}
                              title="判定阈值"
                              style={{ width: 68 }}
                            />
                            <button
                              type="button"
                              className="secondary remove-btn"
                              onClick={() =>
                                setCombatProfile({
                                  ...combatProfile,
                                  indicators: combatProfile.indicators.filter((_, idx) => idx !== iIdx),
                                })
                              }
                            >
                              ✕
                            </button>
                          </div>
                        ))}
                      </div>
                    )}

                    <div className="combat-footer-actions">
                      <button type="button" className="secondary" disabled={combatBusy} onClick={() => void inspectCombatFrame()}>
                        📡 抓帧测试 HUD 指标
                      </button>
                      <button type="button" className="secondary" disabled={combatBusy} onClick={() => void testRunCombatProfile()}>
                        🧪 在游戏中试跑战斗轴
                      </button>
                      <button
                        type="button"
                        className="secondary danger"
                        disabled={combatBusy}
                        onClick={() => void deleteCombatProfile(combatProfile.id)}
                      >
                        删除档案
                      </button>
                      <button type="button" disabled={combatBusy} onClick={() => void saveCombatProfile()}>
                        {combatBusy ? "处理中..." : "💾 保存配队与战斗轴"}
                      </button>
                    </div>

                    {combatInspect && (
                      <div className="combat-inspect-box">
                        <div className="combat-inspect-readings">
                          {combatInspect.readings.map((r) => (
                            <div className={`combat-reading-item ${r.active ? "on" : ""}`} key={r.id}>
                              <b>{r.label}</b>
                              <span>{r.active ? "TRIGGERED" : "idle"} · score={r.score.toFixed(3)} ({r.detail})</span>
                            </div>
                          ))}
                        </div>
                        {combatInspect.preview_data_url && (
                          <img src={combatInspect.preview_data_url} alt="HUD 指标标注预览" />
                        )}
                      </div>
                    )}
                  </div>
                )}
              </section>
            )}
            {game.id && !isCreatingGame && gameSubTab === "stamina" && (
              <section className="tool-card stamina-card">
                <div className="stamina-card-head">
                  <div>
                    <small>STAMINA TARGET &amp; RECOVERY SCHEDULE</small>
                    <h2>⚡ {game.name || game.id} · 智能清体力与回复定时</h2>
                  </div>
                  <div className="stamina-game-tabs">
                    <span className="stamina-scheduler-pill">
                      {staminaSchedulerRunning ? "🟢 后台定时器巡检中" : "⚪ 后台定时待命"}
                    </span>
                  </div>
                </div>
                {(() => {
                  const activeStamina = staminaGames.find((s) => s.game_id === game.id);
                  if (!activeStamina) {
                    return <p className="asset-empty">正在读取当前游戏体力配置，点击右上角同步或稍候即可显示。</p>;
                  }
                  const pct = Math.min(100, Math.round((activeStamina.estimated_stamina / Math.max(1, activeStamina.max_stamina)) * 100));
                  return (
                    <div className="stamina-config-body">
                      <div className="stamina-live-banner">
                        <div className="stamina-live-metrics">
                          <div>
                            <span>当前推算{activeStamina.stamina_name}</span>
                            <strong>
                              {activeStamina.estimated_stamina} / {activeStamina.max_stamina}
                            </strong>
                            <small>
                              {activeStamina.last_calibrated_at > 0
                                ? `上次校准于 ${formatClockTimestamp(activeStamina.last_calibrated_at)} (${activeStamina.last_known_stamina} 点)`
                                : "尚未校准，点击右侧识别或手动输入即时数值"}
                            </small>
                          </div>
                          <div className="stamina-live-timers">
                            <span>
                              {activeStamina.seconds_to_next_point && activeStamina.seconds_to_next_point > 0
                                ? `下一点 +1：${Math.floor(activeStamina.seconds_to_next_point / 60)}分${activeStamina.seconds_to_next_point % 60}秒`
                                : "已满仓停表"}
                              {activeStamina.phase_locked ? " · 🔒 相位已锁定" : " · ⏱️ 整点推算"}
                            </span>
                            {Boolean(activeStamina.overflow_max) && (
                              <span>
                                {activeStamina.overflow_name}：
                                {activeStamina.overflow_known
                                  ? `${activeStamina.estimated_overflow} / ${activeStamina.overflow_max}（不动的话 ${formatCountdownSeconds(activeStamina.seconds_to_overflow_full ?? 0)}后攒满）`
                                  : "同步一次后显示"}
                              </span>
                            )}
                            <span>满仓预计：{formatCountdownSeconds(activeStamina.seconds_to_full)}（{formatClockTimestamp(activeStamina.full_at)}）</span>
                            <span>
                              下次定时：{activeStamina.schedule_enabled
                                ? `${formatCountdownSeconds(activeStamina.seconds_to_next_run)}（${formatClockTimestamp(activeStamina.next_run_at)}）`
                                : "未开启后台定时"}
                              {activeStamina.in_quiet_hours ? " · 🌙 免打扰时段内" : ""}
                              {activeStamina.sync_samples ? ` · 离线平均误差 ±${activeStamina.avg_abs_error} 点` : ""}
                            </span>
                          </div>
                        </div>
                        <div className="stamina-progress-track large">
                          <div className="stamina-progress-fill tone-ok" style={{ width: `${pct}%` }} />
                        </div>
                        <div className="stamina-calibrate-row">
                          <input
                            type="number"
                            min="0"
                            max={activeStamina.max_stamina}
                            placeholder={`输入当前${activeStamina.stamina_name} (0-${activeStamina.max_stamina})`}
                            value={staminaCalibrateInput}
                            onChange={(e) => setStaminaCalibrateInput(e.target.value)}
                          />
                          <button
                            type="button"
                            className="secondary"
                            disabled={staminaBusy || staminaCalibrateInput.trim() === ""}
                            onClick={() => void calibrateGameStamina(activeStamina.game_id, false)}
                          >
                            🎯 手动校准
                          </button>
                          <button
                            type="button"
                            className="secondary"
                            disabled={staminaBusy}
                            onClick={() => void calibrateGameStamina(activeStamina.game_id, true)}
                          >
                            📷 从游戏画面 OCR 校准
                          </button>
                          <button
                            type="button"
                            disabled={staminaBusy}
                            onClick={() => void runStaminaNow(activeStamina.game_id)}
                          >
                            ⚡ 按当前去向立即清体力
                          </button>
                        </div>
                      </div>

                      <div className="stamina-section-title">
                        <strong>1. 把体力花到什么地方（选择常驻刷取目标）</strong>
                        <button
                          type="button"
                          className="secondary"
                          onClick={() => setNewStaminaTargetOpen((v) => !v)}
                        >
                          {newStaminaTargetOpen ? "收起新增面板" : "+ 添加自定义材料/副本去向"}
                        </button>
                      </div>
                      <div className="stamina-target-grid">
                        {activeStamina.target_options.map((opt) => {
                          const selectedOpt = opt.id === activeStamina.selected_target_id;
                          return (
                            <button
                              key={opt.id}
                              type="button"
                              className={`stamina-target-card ${selectedOpt ? "selected" : ""}`}
                              onClick={() =>
                                void updateGameStamina(
                                  activeStamina.game_id,
                                  { selected_target_id: opt.id },
                                  `已将体力去向设为「${opt.label}」`
                                )
                              }
                            >
                              <div className="stamina-target-card-top">
                                <strong>{opt.label}</strong>
                                <span>{selectedOpt ? "✅ 已选" : `每波 ${opt.cost_per_unit} 点`}</span>
                              </div>
                              <small>
                                {opt.category === "培养目标"
                                  ? `🎯 随游戏当前培养目标 · 第${opt.entry_nth}项`
                                  : opt.category
                                    ? `${opt.category} · 第${opt.entry_nth}项`
                                    : "自定义副本"}{" "}
                                · 单场上限 {opt.max_batch} 波
                                {opt.script_id ? ` · 绑定脚本 ${opt.script_id}` : ""}
                              </small>
                              {opt.description && <p>{opt.description}</p>}
                            </button>
                          );
                        })}
                      </div>

                      {newStaminaTargetOpen && (
                        <div className="stamina-new-target-box">
                          <div className="form-grid">
                            <label>
                              显示名称
                              <input
                                placeholder="如：拟造花萼（赤）· 毁灭行迹"
                                value={newStaminaTarget.label}
                                onChange={(e) => setNewStaminaTarget({ ...newStaminaTarget, label: e.target.value })}
                              />
                            </label>
                            <label>
                              索引分类页文字
                              <input
                                placeholder="如：拟造花萼（赤）"
                                value={newStaminaTarget.category}
                                onChange={(e) => setNewStaminaTarget({ ...newStaminaTarget, category: e.target.value })}
                              />
                            </label>
                            <label>
                              目标条目查找关键字
                              <input
                                placeholder="如：拟造花萼（赤）或副本名"
                                value={newStaminaTarget.entry_text}
                                onChange={(e) => setNewStaminaTarget({ ...newStaminaTarget, entry_text: e.target.value })}
                              />
                            </label>
                            <label>
                              列表第几个「进入/传送」按钮
                              <input
                                type="number"
                                min="1"
                                value={newStaminaTarget.entry_nth}
                                onChange={(e) => setNewStaminaTarget({ ...newStaminaTarget, entry_nth: Math.max(1, Number(e.target.value || 1)) })}
                              />
                            </label>
                            <label>
                              单次消耗体力
                              <input
                                type="number"
                                min="1"
                                value={newStaminaTarget.cost_per_unit}
                                onChange={(e) => setNewStaminaTarget({ ...newStaminaTarget, cost_per_unit: Math.max(1, Number(e.target.value || 10)) })}
                              />
                            </label>
                            <label>
                              单场最大波次上限
                              <input
                                type="number"
                                min="1"
                                value={newStaminaTarget.max_batch}
                                onChange={(e) => setNewStaminaTarget({ ...newStaminaTarget, max_batch: Math.max(1, Number(e.target.value || 1)) })}
                              />
                            </label>
                            <label>
                              绑定专属清体力脚本(可选)
                              <select
                                value={newStaminaTarget.script_id}
                                onChange={(e) => setNewStaminaTarget({ ...newStaminaTarget, script_id: e.target.value })}
                              >
                                <option value="">内置生存索引自适应刷取</option>
                                {scripts
                                  .filter((s) => s.game_id === activeStamina.game_id)
                                  .map((s) => (
                                    <option key={s.id} value={s.id}>
                                      {s.name} ({s.id})
                                    </option>
                                  ))}
                              </select>
                            </label>
                          </div>
                          <button
                            type="button"
                            disabled={staminaBusy}
                            onClick={() => void addStaminaTargetOption(activeStamina.game_id)}
                          >
                            💾 保存并设为当前清体力去向
                          </button>
                        </div>
                      )}

                      <div className="stamina-section-title">
                        <strong>2. 根据体力回复时间自动定时调度 &amp; 参数</strong>
                      </div>
                      <div className="form-grid">
                        <label>
                          后台自动定时清体力
                          <select
                            value={activeStamina.schedule_enabled ? "true" : "false"}
                            onChange={(e) =>
                              void updateGameStamina(activeStamina.game_id, {
                                schedule_enabled: e.target.value === "true",
                              })
                            }
                          >
                            <option value="false">关闭（仅手动或运行每日任务时触发）</option>
                            <option value="true">开启（后台服务持续推算并自动触发）</option>
                          </select>
                        </label>
                        <label>
                          定时触发策略
                          <select
                            value={activeStamina.schedule_mode}
                            onChange={(e) =>
                              void updateGameStamina(activeStamina.game_id, {
                                schedule_mode: e.target.value,
                              })
                            }
                          >
                            <option value="stamina_threshold">仅按体力回复阈值触发（防溢出优先）</option>
                            <option value="daily_time">每天固定时间触发（例如凌晨 04:15）</option>
                            <option value="hybrid">固定时间 + 体力防溢出双保险 (推荐)</option>
                          </select>
                        </label>
                        <label>
                          达到多少体力自动开清
                          <input
                            type="number"
                            min="10"
                            max={activeStamina.max_stamina}
                            value={activeStamina.trigger_stamina}
                            onChange={(e) =>
                              patchStaminaLocal({
                                ...activeStamina,
                                trigger_stamina: Math.max(10, Number(e.target.value || 10)),
                              })
                            }
                            onBlur={(e) =>
                              void updateGameStamina(activeStamina.game_id, {
                                trigger_stamina: Math.max(10, Number(e.target.value || 10)),
                              })
                            }
                          />
                        </label>
                        <label>
                          每日定时时刻 (HH:MM)
                          <input
                            type="time"
                            value={activeStamina.daily_time}
                            onChange={(e) =>
                              void updateGameStamina(activeStamina.game_id, {
                                daily_time: e.target.value || "04:15",
                              })
                            }
                          />
                        </label>
                        <label>
                          体力上限
                          <input
                            type="number"
                            min="60"
                            value={activeStamina.max_stamina}
                            onChange={(e) =>
                              patchStaminaLocal({
                                ...activeStamina,
                                max_stamina: Math.max(60, Number(e.target.value || 240)),
                              })
                            }
                            onBlur={(e) =>
                              void updateGameStamina(activeStamina.game_id, {
                                max_stamina: Math.max(60, Number(e.target.value || 240)),
                              })
                            }
                          />
                        </label>
                        <label>
                          每恢复 1 点耗时（分钟）
                          <input
                            type="number"
                            step="0.5"
                            min="0.5"
                            value={activeStamina.recovery_minutes_per_point}
                            onChange={(e) =>
                              patchStaminaLocal({
                                ...activeStamina,
                                recovery_minutes_per_point: Math.max(0.5, Number(e.target.value || 6)),
                              })
                            }
                            onBlur={(e) =>
                              void updateGameStamina(activeStamina.game_id, {
                                recovery_minutes_per_point: Math.max(0.5, Number(e.target.value || 6)),
                              })
                            }
                          />
                        </label>
                        <label>
                          回满后另攒的名称（没有就留空）
                          <input
                            key={`${activeStamina.game_id}-${activeStamina.overflow_name}`}
                            defaultValue={activeStamina.overflow_name ?? ""}
                            placeholder="例如 结晶单质"
                            onBlur={(e) => void updateGameStamina(activeStamina.game_id, { overflow_name: e.target.value.trim() })}
                          />
                        </label>
                        <label>
                          另攒的上限（0 表示没有）
                          <input
                            type="number"
                            min="0"
                            key={`${activeStamina.game_id}-${activeStamina.overflow_max}`}
                            defaultValue={activeStamina.overflow_max ?? 0}
                            onBlur={(e) => void updateGameStamina(activeStamina.game_id, { overflow_max: Math.max(0, Number(e.target.value || 0)) })}
                          />
                        </label>
                        <label>
                          另攒 1 点耗时（分钟）
                          <input
                            type="number"
                            step="0.5"
                            min="0.5"
                            key={`${activeStamina.game_id}-${activeStamina.overflow_minutes_per_point}`}
                            defaultValue={activeStamina.overflow_minutes_per_point ?? 12}
                            onBlur={(e) => void updateGameStamina(activeStamina.game_id, { overflow_minutes_per_point: Math.max(0.5, Number(e.target.value || 12)) })}
                          />
                        </label>
                        <label>
                          另攒的数字在画面哪里（比例）
                          <input
                            key={`${activeStamina.game_id}-${activeStamina.overflow_ocr_region}`}
                            defaultValue={activeStamina.overflow_ocr_region ?? ""}
                            placeholder="例如 0.50 0.02 0.11 0.08"
                            onBlur={(e) => void updateGameStamina(activeStamina.game_id, { overflow_ocr_region: e.target.value.trim() })}
                          />
                        </label>
                        <label>
                          保底留存体力（不消耗）
                          <input
                            type="number"
                            min="0"
                            max={activeStamina.max_stamina}
                            value={activeStamina.reserve_stamina}
                            onChange={(e) =>
                              patchStaminaLocal({
                                ...activeStamina,
                                reserve_stamina: Math.max(0, Number(e.target.value || 0)),
                              })
                            }
                            onBlur={(e) =>
                              void updateGameStamina(activeStamina.game_id, {
                                reserve_stamina: Math.max(0, Number(e.target.value || 0)),
                              })
                            }
                          />
                        </label>
                        <label>
                          触发关联的完整任务链(可选)
                          <select
                            value={activeStamina.task_id}
                            onChange={(e) =>
                              void updateGameStamina(activeStamina.game_id, {
                                task_id: e.target.value,
                              })
                            }
                          >
                            <option value="">仅执行当前所选清体力动作</option>
                            {tasks
                              .filter((t) => t.game_id === activeStamina.game_id)
                              .map((t) => (
                                <option key={t.id} value={t.id}>
                                  {t.name} ({t.id})
                                </option>
                              ))}
                          </select>
                        </label>
                        <label>
                          夜间免打扰区间 (如 01:00-07:30)
                          <input
                            placeholder="留空不限制"
                            value={activeStamina.quiet_hours}
                            onChange={(e) =>
                              patchStaminaLocal({ ...activeStamina, quiet_hours: e.target.value })
                            }
                            onBlur={(e) =>
                              void updateGameStamina(activeStamina.game_id, {
                                quiet_hours: e.target.value.trim(),
                              })
                            }
                          />
                        </label>
                        <label>
                          定时任务自动进虚拟屏运行
                          <select
                            value={activeStamina.use_virtual_display ? "true" : "false"}
                            onChange={(e) =>
                              void updateGameStamina(activeStamina.game_id, {
                                use_virtual_display: e.target.value === "true",
                              })
                            }
                          >
                            <option value="true">开启（后台执行不遮挡主屏工作）</option>
                            <option value="false">关闭（使用当前默认显示器）</option>
                          </select>
                        </label>
                      </div>
                      {activeStamina.last_run_summary && (
                        <div className="stamina-last-run-note">
                          最近调度记录（{activeStamina.last_run_status || "info"}）：{activeStamina.last_run_summary}
                        </div>
                      )}
                    </div>
                  );
                })()}
              </section>
            )}
            {game.id && !isCreatingGame && gameSubTab === "assets" && (
              <>
              <ScreenRules
                gameName={game.name || game.id}
                screens={screens[game.id]}
                links={links}
                scriptNames={scriptNames}
                onOpenScript={jumpToScript}
              />
              <section className="tool-card asset-library">
                <div className="asset-library-heading">
                  <div>
                    <h2>🖼️ {game.name || game.id} · 图片素材</h2>
                  </div>
                  <span>{assets.length} 个素材 · {characters.length} 位人物</span>
                </div>
                <p>脚本拿这些小图在画面里找位置，找到了才点。每张图下面写着谁在用，删除前先看一眼。</p>
                <div className="asset-category-tabs">
                  {[
                    { id: "all", label: `全部 (${assets.length})` },
                    { id: "ui", label: `🧩 界面图标 (${assets.filter((a) => (a.category || "ui") === "ui").length})` },
                    { id: "character", label: `🧑 人物识别 (${assets.filter((a) => a.category === "character").length})` },
                    { id: "hud", label: `📊 HUD 状态 (${assets.filter((a) => a.category === "hud").length})` },
                  ].map((tab) => (
                    <button
                      type="button"
                      key={tab.id}
                      className={assetCategoryFilter === tab.id ? "" : "secondary"}
                      onClick={() => setAssetCategoryFilter(tab.id)}
                    >
                      {tab.label}
                    </button>
                  ))}
                  <button
                    type="button"
                    className="secondary"
                    disabled={!game.id || !selected}
                    onClick={() => void identifyCharactersNow(game.id)}
                    title={!selected ? "请先在【进程】页选择捕获窗口" : "在当前画面匹配已录入的人物素材"}
                  >
                    🔍 测试画面人物识别
                  </button>
                </div>
                <div className="asset-library-actions">
                  <select aria-label="新素材归类" value={uploadCategory} onChange={(e) => setUploadCategory(e.target.value as "ui" | "character" | "hud")}>
                    <option value="ui">上传为：界面图标 (ui)</option>
                    <option value="character">上传为：人物识别 (character)</option>
                    <option value="hud">上传为：HUD 状态 (hud)</option>
                  </select>
                  {uploadCategory === "character" && (
                    <>
                      <input
                        aria-label="人物名称"
                        value={uploadCharName}
                        onChange={(e) => setUploadCharName(e.target.value)}
                        placeholder="角色名（如 陈千语）"
                      />
                      <select aria-label="人物定位" value={uploadCharRole} onChange={(e) => setUploadCharRole(e.target.value)}>
                        <option value="main_dps">定位：主C</option>
                        <option value="sub_dps">定位：副C</option>
                        <option value="breaker">定位：破韧</option>
                        <option value="support">定位：辅助</option>
                      </select>
                      <select aria-label="素材部位" value={uploadCharVariant} onChange={(e) => setUploadCharVariant(e.target.value)}>
                        <option value="avatar">部位：小头像</option>
                        <option value="portrait">部位：立绘</option>
                        <option value="skill">部位：战技</option>
                        <option value="ultimate">部位：终结技</option>
                        <option value="nameplate">部位：名称牌</option>
                      </select>
                    </>
                  )}
                  <button
                    type="button"
                    className="secondary upload-btn"
                    onClick={() => toolsFileInputRef.current?.click()}
                    disabled={!game.id}
                  >
                    ＋ 上传图片
                  </button>
                  <input
                    type="file"
                    ref={toolsFileInputRef}
                    style={{ display: "none" }}
                    accept=".png,.jpg,.jpeg,.bmp,.webp,image/png,image/jpeg,image/bmp,image/webp"
                    onChange={(event) => {
                      void uploadAssetAndSelect(event.target.files?.[0], game.id);
                      event.currentTarget.value = "";
                    }}
                  />
                  <button
                    type="button"
                    className="secondary"
                    onClick={() => void pasteFromClipboard(game.id)}
                    disabled={!game.id}
                  >
                    📋 粘贴截图
                  </button>
                  <button
                    type="button"
                    className="secondary"
                    onClick={() => void openCaptureCrop(game.id)}
                    disabled={!game.id || !selected}
                    title={!selected ? "请先在【进程】页选择捕获窗口" : "从当前游戏窗口画面框选截图"}
                  >
                    ✂️ 捕获裁剪
                  </button>
                  <button type="button" className="secondary" onClick={() => void loadAssets(game.id)} disabled={!game.id || assetLoading}>
                    刷新
                  </button>
                </div>
                {charIdentifyResult && (
                  <div className="char-identify-result">
                    <strong>人物识别结果（{charIdentifyResult.frame_size}）：</strong>
                    {charIdentifyResult.matched.length
                      ? charIdentifyResult.matched.map((m) => `#${m.slot || "?"} ${m.character_name} (${(m.confidence * 100).toFixed(1)}%)`).join(" · ")
                      : "未识别到已录入人物头像"}
                  </div>
                )}
                {editingAsset && (
                  <div className="asset-organize-bar">
                    <strong>整理素材：{editingAsset.name}</strong>
                    <select
                      value={editingAsset.category || "ui"}
                      onChange={(e) => setEditingAsset({ ...editingAsset, category: e.target.value as "ui" | "character" | "hud" })}
                    >
                      <option value="ui">界面图标 (ui)</option>
                      <option value="character">人物识别 (character)</option>
                      <option value="hud">HUD 状态 (hud)</option>
                    </select>
                    {editingAsset.category === "character" && (
                      <>
                        <input
                          value={editingAsset.character_name || ""}
                          onChange={(e) => setEditingAsset({ ...editingAsset, character_name: e.target.value })}
                          placeholder="角色名称（如 佩丽卡）"
                        />
                        <select
                          value={editingAsset.role || "main_dps"}
                          onChange={(e) => setEditingAsset({ ...editingAsset, role: e.target.value })}
                        >
                          <option value="main_dps">主C</option>
                          <option value="sub_dps">副C</option>
                          <option value="breaker">破韧</option>
                          <option value="support">辅助</option>
                        </select>
                        <select
                          value={editingAsset.variant || "avatar"}
                          onChange={(e) => setEditingAsset({ ...editingAsset, variant: e.target.value })}
                        >
                          <option value="avatar">头像</option>
                          <option value="portrait">立绘</option>
                          <option value="skill">战技</option>
                          <option value="ultimate">终结技</option>
                          <option value="nameplate">名称牌</option>
                        </select>
                      </>
                    )}
                    <button type="button" onClick={() => void saveAssetClassification()}>保存并归档</button>
                    <button type="button" className="secondary" onClick={() => setEditingAsset(null)}>取消</button>
                  </div>
                )}
                <div className="asset-grid" aria-live="polite">
                  {assetLoading ? <p className="asset-empty">正在读取素材…</p> : (() => {
                    const filteredAssets = assets.filter((a) => assetCategoryFilter === "all" || (a.category || "ui") === assetCategoryFilter);
                    return filteredAssets.length ? filteredAssets.map((asset) => (
                      <article className="asset-card" key={asset.path}>
                        <img src={asset.url} alt={asset.name} />
                        <div>
                          <b title={asset.relative_path}>{asset.name}</b>
                          <small>{asset.relative_path}</small>
                          <div className="asset-meta-tags">
                            <span className={`asset-cat-pill cat-${asset.category || "ui"}`}>
                              {asset.category === "character" ? "人物" : asset.category === "hud" ? "HUD" : "UI"}
                            </span>
                            {asset.character_name && <span className="asset-char-pill">{asset.character_name}</span>}
                          </div>
                          <AssetUsage
                            asset={asset}
                            links={links}
                            combatUsers={combatProfiles
                              .filter((profile) => JSON.stringify(profile).includes(asset.path) || profile.squad.some((slot) => slot.asset_id && slot.asset_id === asset.id))
                              .map((profile) => profile.name)}
                            focused={focusedAsset === asset.path}
                            onOpenScript={jumpToScript}
                          />
                        </div>
                        <div className="asset-card-btns">
                          <button type="button" className="secondary asset-org-btn" onClick={() => setEditingAsset({ ...asset })}>归类</button>
                          <button type="button" className="asset-delete" onClick={() => void deleteAsset(asset)}>删除</button>
                        </div>
                      </article>
                    )) : <p className="asset-empty">当前分类下暂无素材，可直接点击上方「捕获裁剪」或「上传图片」录入。</p>;
                  })()}
                </div>
              </section>
              </>
            )}
            </div>
          </div>
        )}

        {view === "脚本" && (
          <div className="split">
            <section className="list">
              <div className="list-title">
                脚本库 <span>{scripts.length + (isCreatingScript ? 1 : 0)}</span>
              </div>
              {isCreatingScript && (
                <button className="selected draft-item" key="draft-script" type="button">
                  <b>
                    <span className="draft-badge">草稿 (未保存)</span>
                    {script.name || "新建脚本..."}
                  </b>
                  <small>
                    {script.scope === "global" ? "通用脚本" : games.find((g) => g.id === script.game_id)?.name || script.game_id || "未选游戏"} · {script.steps.length} 个动作
                  </small>
                </button>
              )}
              <ScriptList
                games={games}
                scripts={scripts}
                links={links}
                selectedId={isCreatingScript ? "" : script.id}
                onSelect={selectScript}
                onCopy={copyScriptAsDraft}
              />
            </section>
            <form className="editor" onSubmit={saveScript}>
              <div className="editor-title">
                <div>
                  <h2>{script.name || "新建脚本"}</h2>
                </div>
                <div className="editor-title-actions">
                  {script.id && !isCreatingScript && (
                    <>
                      {script.steps.length > 0 && (
                        <button
                          type="button"
                          className="secondary run-script-btn"
                          onClick={() => void runSingleScript(script.id, script.name || script.id)}
                        >
                          ▶ 执行此脚本
                        </button>
                      )}
                      {script.steps.length > 0 && (
                        <button
                          type="button"
                          className="secondary"
                          onClick={() => void askAndRun("scripts", script.id, script.name || script.id, true)}
                        >
                          运行选项…
                        </button>
                      )}
                      <button
                        type="button"
                        className="secondary copy-draft-btn"
                        title="将当前脚本另存为一个新副本草稿"
                        onClick={() => copyScriptAsDraft(script)}
                      >
                        📋 复制为草稿
                      </button>
                      <button
                        type="button"
                        className="secondary remove-btn"
                        onClick={() => void deleteScript(script.id, script.name || script.id)}
                      >
                        删除脚本
                      </button>
                    </>
                  )}
                  <label className="switch">
                    <input
                      type="checkbox"
                      checked={script.enabled}
                      onChange={(e) =>
                        setScript({ ...script, enabled: e.target.checked })
                      }
                    />
                    启用
                  </label>
                </div>
              </div>
              <div className="form-grid">
                <label>脚本分类<select value={script.scope} onChange={(e) => setScript({ ...script, scope: e.target.value as Script["scope"], game_id: e.target.value === "global" ? "" : games[0]?.id || "" })}><option value="global">通用脚本（不绑定游戏）</option><option value="game">游戏专用脚本</option></select></label>
                <label>
                  脚本 ID (可选)
                  <input
                    value={script.id}
                    onChange={(e) => setScript({ ...script, id: e.target.value })}
                    placeholder="留空自动生成 (如 starrail_script_01)"
                  />
                </label>
                {script.scope === "game" && <label>
                  所属游戏
                  <select
                    value={script.game_id}
                    onChange={(e) =>
                      setScript({ ...script, game_id: e.target.value })
                    }
                  >
                    {games.map((item) => (
                      <option key={item.id} value={item.id}>
                        {item.name}
                      </option>
                    ))}
                  </select>
                </label>}
              </div>
              <label>
                脚本名称
                <input
                  value={script.name}
                  onChange={(e) => setScript({ ...script, name: e.target.value })}
                  placeholder="例如：打开游戏主程序并就绪"
                />
              </label>
              <label>
                功能说明
                <textarea
                  value={script.description}
                  onChange={(e) =>
                    setScript({ ...script, description: e.target.value })
                  }
                  placeholder="这个脚本做什么，从哪个画面开始、到哪个画面结束"
                />
              </label>
              {finishField(
                script.scope === "game" ? script.game_id : "",
                script.finish_at,
                (finish_at) => setScript({ ...script, finish_at }),
                "单独运行这个脚本时，跑完自动走到这个画面。放在任务里跑时不管用，由任务自己决定。"
              )}
              {!isCreatingScript && (
                <ScriptRelations
                  scriptId={script.id}
                  gameId={script.game_id}
                  links={links}
                  assets={assets}
                  screens={screens}
                  onOpenTask={jumpToTask}
                  onOpenScript={jumpToScript}
                  onOpenAsset={(path) => openAsset(script.game_id || games[0]?.id || "", path)}
                />
              )}
              <div className="script-params">
                <div className="script-params-head">
                  <div>
                    <h3>运行参数</h3>
                    <small>每次启动时可以临时改的值，步骤里用 {"{参数名}"} 取用。不填就用默认值。</small>
                  </div>
                  <button
                    type="button"
                    className="secondary"
                    onClick={() => setScript({ ...script, params: [...scriptParams, { name: "", type: "text" }] })}
                  >
                    添加参数
                  </button>
                </div>
                {scriptParams.map((param, index) => {
                  const numeric = param.type === "integer" || param.type === "number";
                  return (
                    <div className="script-param-row" key={index}>
                      <input
                        aria-label="参数名"
                        value={param.name}
                        onChange={(e) => updateParam(index, { name: e.target.value })}
                        placeholder="参数名，如 times"
                      />
                      <select
                        aria-label="参数类型"
                        value={param.type}
                        onChange={(e) =>
                          updateParam(index, { type: e.target.value as ScriptParam["type"], min: undefined, max: undefined, default: undefined })
                        }
                      >
                        <option value="integer">整数</option>
                        <option value="number">小数</option>
                        <option value="text">文字</option>
                        <option value="boolean">是 / 否</option>
                      </select>
                      <input
                        aria-label="参数说明"
                        className="script-param-desc"
                        value={param.description ?? ""}
                        onChange={(e) => updateParam(index, { description: e.target.value })}
                        placeholder="说明，agent 靠它判断什么时候填"
                      />
                      <input
                        aria-label="默认值"
                        value={param.default === undefined ? "" : String(param.default)}
                        onChange={(e) => updateParam(index, { default: e.target.value })}
                        placeholder="默认值"
                      />
                      <input
                        aria-label="最小值"
                        disabled={!numeric}
                        value={param.min ?? ""}
                        onChange={(e) => updateParam(index, { min: e.target.value })}
                        placeholder="最小"
                      />
                      <input
                        aria-label="最大值"
                        disabled={!numeric}
                        value={param.max ?? ""}
                        onChange={(e) => updateParam(index, { max: e.target.value })}
                        placeholder="最大"
                      />
                      <button
                        type="button"
                        className="secondary"
                        onClick={() => setScript({ ...script, params: scriptParams.filter((_, i) => i !== index) })}
                      >
                        删除
                      </button>
                    </div>
                  );
                })}
              </div>
              <div className="steps">
                <div className="steps-toolbar">
                  <div className="steps-heading">
                    <div>
                      <h3>执行步骤</h3>
                      <span>{script.steps.length} 个动作</span>
                    </div>
                  </div>
                  <label className="step-add">
                    <span>添加动作</span>
                    <select
                      aria-label="添加执行步骤"
                      onChange={(event) => {
                        if (event.target.value) addStep(event.target.value);
                        event.target.value = "";
                      }}
                      defaultValue=""
                    >
                      <option value="">选择要插入的动作类型…</option>
                      {Array.from(new Set(stepTemplates.map((t) => t.category))).map((cat) => (
                        <optgroup label={cat} key={cat}>
                          {stepTemplates
                            .filter((t) => t.category === cat)
                            .map((template) => (
                              <option key={template.id} value={template.id}>
                                {template.hint}
                              </option>
                            ))}
                        </optgroup>
                      ))}
                    </select>
                  </label>
                </div>
                <div className="step-shortcuts" aria-label="常用步骤">
                  <span>常用动作</span>
                  {[
                    "foreground_window",
                    "press_chord",
                    "type_text",
                    "press_scan_codes",
                    "click",
                    "sleep",
                    "find_template",
                    "find_text",
                    "wait_window",
                  ].map((tplId) => {
                    const tpl = stepTemplates.find((t) => t.id === tplId);
                    if (!tpl) return null;
                    return (
                      <button type="button" key={tpl.id} onClick={() => addStep(tpl.id)}>
                        + {tpl.hint}
                      </button>
                    );
                  })}
                </div>
                <section className={`macro-console ${macroStatus.state}`} aria-live="polite">
                  <div className="macro-status">
                    <span className="macro-state-dot" aria-hidden="true" />
                    <div>
                      <small>INPUT RECORDER</small>
                      <strong>
                        {macroStatus.state === "recording" ? "正在录制输入" : macroStatus.state === "playing" ? "正在播放宏" : macroStatus.event_count ? "录制已就绪" : "等待首次录制"}
                      </strong>
                    </div>
                  </div>
                  <div className="macro-metrics">
                    <span><b>{macroStatus.event_count}</b> 个事件</span>
                    <span><b>{formatDuration(macroStatus.duration_ms)}</b> 总时长</span>
                  </div>
                  <div className="macro-actions">
                    <button
                      type="button"
                      className={macroStatus.state === "recording" ? "record active" : "record"}
                      disabled={macroStatus.state === "playing"}
                      onClick={(event) => void runMacroAction("/api/macro/record/toggle", macroStatus.state === "recording" ? "录制已完成，延迟已拆分为独立步骤。" : "开始录制键盘和鼠标输入。", macroStatus.state === "recording" ? { screen_x: Math.round(event.screenX), screen_y: Math.round(event.screenY), device_pixel_ratio: window.devicePixelRatio } : undefined)}
                    >
                      {macroStatus.state === "recording" ? "停止录制" : "开始录制"}<kbd>{macroStatus.hotkeys.record}</kbd>
                    </button>
                    <button
                      type="button"
                      className="secondary"
                      disabled={!macroStatus.event_count || macroStatus.state !== "idle"}
                      onClick={() => void runMacroAction("/api/macro/play", "开始按原始时间间隔播放宏。")}
                    >
                      播放录制<kbd>{macroStatus.hotkeys.play}</kbd>
                    </button>
                    <button
                      type="button"
                      className="secondary"
                      disabled={macroStatus.state !== "playing"}
                      onClick={() => void runMacroAction("/api/macro/stop", "已请求停止播放。")}
                    >
                      中止<kbd>{macroStatus.hotkeys.stop}</kbd>
                    </button>
                    <button
                      type="button"
                      className="secondary import-recording"
                      disabled={!macroStatus.event_count || macroStatus.state !== "idle"}
                      onClick={() => void importRecordedSteps()}
                    >
                      导入动作流
                    </button>
                  </div>
                  <p>{macroStatus.error || <>
                    录制后会把时间间隔拆成独立“延时”步骤；如目标程序以管理员身份运行，请也以管理员身份启动 GameSight。
                    <span className="macro-breakdown">实时计数：移动 {macroStatus.event_counts.move} · 点击 {macroStatus.event_counts.click} · 滚轮 {macroStatus.event_counts.scroll} · 键盘 {macroStatus.event_counts.key}</span>
                  </>}</p>
                </section>
                {/* 批量操作浮条 */}
                {selectedStepIds.length > 0 && (
                  <div className="selection-action-bar">
                    <div className="selection-info">
                      <span className="selection-count">已选中 <strong>{selectedStepIds.length}</strong> 项动作</span>
                      <small className="selection-tip">（右键可呼出操作菜单，支持 Ctrl+C / Ctrl+V / Del）</small>
                    </div>
                    <div className="selection-actions">
                      <button type="button" className="primary btn-sm" onClick={() => void runSelectedSteps()}>
                        ▶️ 执行所选 ({selectedStepIds.length})
                      </button>
                      <button type="button" className="secondary btn-sm" onClick={copySelectedSteps}>
                        📋 复制
                      </button>
                      <button type="button" className="secondary btn-sm" onClick={() => duplicateSelectedSteps()}>
                        📑 克隆
                      </button>
                      <button type="button" className="secondary btn-sm remove-btn" onClick={deleteSelectedSteps}>
                        🗑️ 删除
                      </button>
                      <button type="button" className="secondary btn-sm" onClick={clearSelection}>
                        ✕ 取消
                      </button>
                    </div>
                  </div>
                )}
                <div
                  className="step-list"
                  ref={stepsContainerRef}
                  onMouseDown={(e) => {
                    // 只要点击在动作列表内部（非输入控件或排序把手），均可启动框选
                    if (e.button !== 0) return;
                    const target = e.target as HTMLElement;
                    const targetTag = target.tagName.toLowerCase();
                    if (["input", "select", "button", "textarea", "a", "option", "kbd"].includes(targetTag) || target.closest("button, select, input, textarea, a, .step-rail")) {
                      return;
                    }
                    if (!e.ctrlKey && !e.shiftKey && !e.metaKey) {
                      // 普通拖拽：如果点击在未选中的卡片或空白处，预备清空并重新框选
                      marqueeInitialSelectionRef.current = [];
                    } else {
                      // 按住 Ctrl/Shift：累加框选
                      marqueeInitialSelectionRef.current = [...selectedStepIds];
                    }
                    marqueeStartRef.current = { x: e.clientX, y: e.clientY };
                    isDraggingMarqueeRef.current = false;
                  }}
                  onDragOver={(event) => {
                    event.preventDefault();
                    event.dataTransfer.dropEffect = event.altKey ? "copy" : "move";
                  }}
                  onDrop={(event) => {
                    event.preventDefault();
                    const draggedId = dragSourceId.current || event.dataTransfer.getData("text/plain");
                    if (!draggedId) return;
                    snapshotStepPositions();
                    const steps = [...script.steps];
                    const from = steps.findIndex((item) => item.id === draggedId);
                    if (from >= 0 && dropInsertIndex === null) {
                      // 兜底拖到末尾
                      const [moved] = steps.splice(from, 1);
                      steps.push(moved);
                      setScript({ ...script, steps });
                    }
                    dragSourceId.current = null;
                    setDropInsertIndex(null);
                    setDropInsertSide(null);
                    setDraggingStep(null);
                  }}
                >
                {/* 顶部首行就地插入点 */}
                <div className={`inline-step-inserter top-inserter ${inlineAddIndex === 0 ? "active" : ""}`}>
                  <button
                    type="button"
                    className="inline-insert-btn"
                    title="在此处（第一步前）插入动作"
                    onClick={() => setInlineAddIndex(inlineAddIndex === 0 ? null : 0)}
                  >
                    <span>+ 插入步骤</span>
                  </button>
                  {inlineAddIndex === 0 && (
                    <div className="inline-quick-picker">
                      <select
                        autoFocus
                        defaultValue=""
                        onChange={(e) => {
                          if (e.target.value) {
                            addStep(e.target.value, 0);
                            setInlineAddIndex(null);
                          }
                        }}
                      >
                        <option value="">选择要插入的动作类型…</option>
                        {Array.from(new Set(stepTemplates.map((t) => t.category))).map((cat) => (
                          <optgroup label={cat} key={cat}>
                            {stepTemplates
                              .filter((t) => t.category === cat)
                              .map((template) => (
                                <option key={template.id} value={template.id}>
                                  {template.hint}
                                </option>
                              ))}
                          </optgroup>
                        ))}
                      </select>
                      <button type="button" className="inline-cancel-btn" onClick={() => setInlineAddIndex(null)}>✕</button>
                    </div>
                  )}
                </div>

                {script.steps.length ? (
                  script.steps.map((step, index) => {
                    const isExecutingThisScript = execStatus.target_id === script.id && execStatus.is_running;
                    const isCurrentStep = isExecutingThisScript && execStatus.current_step_index === index + 1;
                    const isCompletedStep = isExecutingThisScript && execStatus.current_step_index > index + 1;
                    const isFailedStep = execStatus.target_id === script.id && execStatus.status === "failed" && execStatus.failed_step_index === index + 1;
                    const isDebugging = runningStepDebugIndex === index;
                    const isDragOverThis = dropInsertIndex === index;

                    const isShiftTarget = isDragOverThis && draggingStep !== index;
                    const shiftClass = isShiftTarget ? (dropInsertSide === "top" ? "shift-down" : "shift-up") : "";

                    return (
                    <div
                      key={step.id}
                      ref={(el) => {
                        if (el) stepElementsRef.current.set(step.id, el);
                        else stepElementsRef.current.delete(step.id);
                      }}
                      className={`step-card-wrapper ${shiftClass} ${selectedStepIds.includes(step.id) ? "selected-step-wrapper" : ""}`}
                      onClick={(e) => handleStepClick(e, step.id, index)}
                      onContextMenu={(e) => handleStepContextMenu(e, step.id, index)}
                      onDragOver={(event) => {
                        event.preventDefault();
                        event.stopPropagation();
                        const isCopy = event.altKey;
                        event.dataTransfer.dropEffect = isCopy ? "copy" : "move";
                        const rect = event.currentTarget.getBoundingClientRect();
                        const isTopHalf = event.clientY < rect.top + rect.height / 2;
                        setDropInsertIndex(index);
                        setDropInsertSide(isTopHalf ? "top" : "bottom");
                      }}
                      onDragLeave={(event) => {
                        // 仅当真正离开当前 wrapper 时才清除（防止子元素抖动）
                        const rect = event.currentTarget.getBoundingClientRect();
                        if (
                          event.clientY < rect.top ||
                          event.clientY >= rect.bottom ||
                          event.clientX < rect.left ||
                          event.clientX >= rect.right
                        ) {
                          if (dropInsertIndex === index) {
                            setDropInsertIndex(null);
                            setDropInsertSide(null);
                          }
                        }
                      }}
                      onDrop={(event) => {
                        event.preventDefault();
                        event.stopPropagation();
                        snapshotStepPositions();
                        const draggedId = dragSourceId.current || event.dataTransfer.getData("text/plain");
                        const steps = [...script.steps];
                        const from = steps.findIndex((item) => item.id === draggedId);
                        const isCopy = event.altKey;

                        if (from >= 0) {
                          let targetIndex = dropInsertSide === "top" ? index : index + 1;
                          if (isCopy) {
                            // 按住 Alt 键复制
                            const original = steps[from];
                            const cloned: Step = {
                              id: `${Date.now()}-${Math.random()}`,
                              kind: original.kind,
                              params: { ...original.params },
                            };
                            steps.splice(targetIndex, 0, cloned);
                            setScript({ ...script, steps });
                            setNote(`已通过 Alt 拖拽复制动作「${stepTemplate(original.kind).hint}」。`);
                          } else {
                            // 普通移动
                            const [moved] = steps.splice(from, 1);
                            if (from < targetIndex) targetIndex -= 1;
                            targetIndex = Math.max(0, Math.min(steps.length, targetIndex));
                            steps.splice(targetIndex, 0, moved);
                            setScript({ ...script, steps });
                          }
                        }
                        dragSourceId.current = null;
                        setDropInsertIndex(null);
                        setDropInsertSide(null);
                        setDraggingStep(null);
                      }}
                    >
                      {/* 精致极简插入指示线 (上方插入) */}
                      {isDragOverThis && dropInsertSide === "top" && (
                        <div className="drop-indicator-line top" />
                      )}

                      <div
                        className={`step ${step.kind.startsWith("input_") ? "recorded-input-step" : ""} ${stepTemplate(step.kind).category === "流程控制" ? "flow-control-step" : ""} ${draggingStep === index ? "dragging" : ""} ${isCurrentStep || batchRunningIndices.includes(index) ? "step-running" : ""} ${isCompletedStep ? "step-done" : ""} ${isFailedStep ? "step-failed" : ""} ${selectedStepIds.includes(step.id) ? "is-selected" : ""}`}
                      >
                        <div
                          className="step-rail"
                          draggable
                          onDragStart={(event) => {
                            snapshotStepPositions();
                            event.dataTransfer.effectAllowed = event.altKey ? "copyMove" : "move";
                            if (!dragSourceId.current) {
                              dragSourceId.current = step.id;
                              event.dataTransfer.setData("text/plain", step.id);
                              setDraggingStep(index);
                            }
                          }}
                          aria-label={`步骤 ${index + 1}，拖动可排序（按住 Alt 拖动可复制）`}
                          title="拖动排序（按住 Alt 拖动可复制本动作）"
                        >
                          <span className="step-grip" aria-hidden="true">⠿</span>
                          <b>{String(index + 1).padStart(2, "0")}</b>
                        </div>
                        <div className="step-main">
                          <div className="step-summary">
                            <div className="step-summary-title">
                              <strong>{stepTemplate(step.kind).hint}</strong>
                              <code>{step.kind}</code>
                            </div>
                            <div className="step-actions-right">
                              <button
                                type="button"
                                className="step-debug-btn"
                                title="单独执行运行本步动作"
                                disabled={isDebugging || execStatus.is_running}
                                onClick={() => void runSingleStepAction(index, step)}
                              >
                                {isDebugging ? (
                                  <>
                                    <span className="spinner-mini" /> 运行中...
                                  </>
                                ) : (
                                  <>▶️ 运行本步</>
                                )}
                              </button>
                              <div className="step-status-tags">
                                {isCurrentStep && (
                                  <span className="step-running-tag">
                                    <span className="spinner-mini" /> 执行中...
                                  </span>
                                )}
                                {isCompletedStep && <span className="step-done-tag">✓ 已执行</span>}
                                {isFailedStep && <span className="step-failed-tag">✕ 执行中断</span>}
                              </div>
                            </div>
                          </div>
                          <div className="step-fields">
                            <label className="step-kind-field">
                              <span>动作类型</span>
                              <select value={step.kind} onChange={(event) => setScript({ ...script, steps: script.steps.map((item, i) => i === index ? newStep(event.target.value) : item) })}>
                                {Array.from(new Set(stepTemplates.map((t) => t.category))).map((cat) => (
                                  <optgroup label={cat} key={cat}>
                                    {stepTemplates
                                      .filter((t) => t.category === cat)
                                      .map((template) => (
                                        <option key={template.id} value={template.id}>
                                          {template.hint}
                                        </option>
                                      ))}
                                  </optgroup>
                                ))}
                              </select>
                            </label>
                            {stepTemplate(step.kind).fields.map(([key, label, placeholder]) => {
                              if (step.kind === "find_template" && key === "path" || (["if_template", "if_not_template", "while_template", "while_not_template"].includes(step.kind) && key === "path")) {
                                const targetGameId = script.scope === "game" ? script.game_id : assetGameId || games[0]?.id || "";
                                const assetInfo = getAssetDisplayInfo(step.params.path, assets, targetGameId);
                                return (
                                  <label className="asset-step-field" key={key}>
                                    <span>{label}</span>
                                    <div className="asset-select-with-test">
                                      <button type="button" className="asset-select-button" onClick={() => void openAssetPicker(index)}>
                                        {assetInfo.hasImage && assetInfo.url ? (
                                          <img
                                            src={assetInfo.url}
                                            alt=""
                                            onError={(e) => {
                                              (e.currentTarget as HTMLElement).style.display = "none";
                                            }}
                                          />
                                        ) : null}
                                        <span>{assetInfo.name}</span>
                                        <b>选择</b>
                                      </button>
                                      <button
                                        type="button"
                                        className="secondary test-template-btn"
                                        disabled={!step.params.path || testingTemplateIndex === index}
                                        onClick={() => void runTemplateTest(index, step)}
                                      >
                                        {testingTemplateIndex === index ? "测试中..." : "🔍 测试匹配"}
                                      </button>
                                    </div>
                                  </label>
                                );
                              }
                              if (step.kind === "run_combat" && key === "profile") {
                                return (
                                  <label key={key}>
                                    <span>{label}</span>
                                    <select
                                      value={step.params[key] || ""}
                                      onChange={(event) =>
                                        setScript({
                                          ...script,
                                          steps: script.steps.map((item, i) =>
                                            i === index ? { ...item, params: { ...item.params, [key]: event.target.value } } : item
                                          ),
                                        })
                                      }
                                    >
                                      <option value="">选择战斗配队档案...</option>
                                      {combatProfiles.map((p) => (
                                        <option key={p.id} value={p.id}>
                                          {p.name} ({p.id})
                                        </option>
                                      ))}
                                      {step.params[key] && !combatProfiles.some((p) => p.id === step.params[key]) && (
                                        <option value={step.params[key]}>{step.params[key]}</option>
                                      )}
                                    </select>
                                  </label>
                                );
                              }
                              if (step.kind === "ensure_screen" && key === "screen") {
                                const choices = screenChoices(script.scope === "game" ? script.game_id : "");
                                const value = step.params.screen || "world";
                                return (
                                  <label key={key}>
                                    <span>{label}</span>
                                    <select
                                      value={value}
                                      onChange={(event) =>
                                        setScript({
                                          ...script,
                                          steps: script.steps.map((item, i) =>
                                            i === index ? { ...item, params: { ...item.params, screen: event.target.value } } : item
                                          ),
                                        })
                                      }
                                    >
                                      {!choices.some((rule) => rule.id === value) && (
                                        <option value={value}>
                                          {value.split("|").map((id) => choices.find((rule) => rule.id === id)?.name || id).join(" 或 ")}
                                        </option>
                                      )}
                                      {choices.map((rule) => (
                                        <option key={rule.id} value={rule.id}>
                                          {rule.name}{rule.calibrated === false ? "（没在真机核对过）" : ""}
                                        </option>
                                      ))}
                                    </select>
                                  </label>
                                );
                              }
                              if (["script_id", "then_script", "else_script"].includes(key)) {
                                const availableScripts = scripts.filter((s) => s.id !== script.id);
                                return (
                                  <label key={key}>
                                    <span>{label}</span>
                                    <select
                                      value={step.params[key] || ""}
                                      onChange={(event) =>
                                        setScript({
                                          ...script,
                                          steps: script.steps.map((item, i) =>
                                            i === index ? { ...item, params: { ...item.params, [key]: event.target.value } } : item
                                          ),
                                        })
                                      }
                                    >
                                      <option value="">{placeholder || "选择目标脚本…"}</option>
                                      {availableScripts.map((s) => (
                                        <option key={s.id} value={s.id}>
                                          {s.name} ({s.id})
                                        </option>
                                      ))}
                                    </select>
                                  </label>
                                );
                              }
                              if (["find_template", "find_text"].includes(step.kind) && key === "action") {
                                return (
                                  <label key={key}>
                                    <span>{label}</span>
                                    <select
                                      value={step.params.action || "click"}
                                      onChange={(event) =>
                                        setScript({
                                          ...script,
                                          steps: script.steps.map((item, i) =>
                                            i === index ? { ...item, params: { ...item.params, action: event.target.value } } : item
                                          ),
                                        })
                                      }
                                    >
                                      <option value="click">🖱️ 自动点击目标 (默认)</option>
                                      <option value="double_click">✌️ 快速双击目标</option>
                                      <option value="right_click">🖱️ 右键点击目标</option>
                                      <option value="move">👆 仅移动鼠标到目标</option>
                                      <option value="none">🔍 仅校验存在性 (不执行键鼠)</option>
                                    </select>
                                  </label>
                                );
                              }
                              if (["find_template", "find_text"].includes(step.kind) && key === "anchor") {
                                return (
                                  <label key={key}>
                                    <span>{label}</span>
                                    <select
                                      value={step.params.anchor || "center"}
                                      onChange={(event) =>
                                        setScript({
                                          ...script,
                                          steps: script.steps.map((item, i) =>
                                            i === index ? { ...item, params: { ...item.params, anchor: event.target.value } } : item
                                          ),
                                        })
                                      }
                                    >
                                      <option value="center">🎯 中心点 (默认)</option>
                                      <option value="top_left">↖ 左上角</option>
                                      <option value="top_center">↑ 中上边缘</option>
                                      <option value="top_right">↗ 右上角</option>
                                      <option value="left_center">← 中左边缘</option>
                                      <option value="right_center">→ 中右边缘</option>
                                      <option value="bottom_left">↙ 左下角</option>
                                      <option value="bottom_center">↓ 中下边缘</option>
                                      <option value="bottom_right">↘ 右下角</option>
                                    </select>
                                  </label>
                                );
                              }
                              if (key === "on_failure") {
                                const defaultVal = (step.kind.startsWith("if_") || step.kind.startsWith("while_")) ? "continue" : "abort";
                                return (
                                  <label key={key}>
                                    <span>{label || "失败策略"}</span>
                                    <select
                                      value={step.params.on_failure || defaultVal}
                                      onChange={(event) =>
                                        setScript({
                                          ...script,
                                          steps: script.steps.map((item, i) =>
                                            i === index ? { ...item, params: { ...item.params, on_failure: event.target.value } } : item
                                          ),
                                        })
                                      }
                                    >
                                      {defaultVal === "continue" ? (
                                        <>
                                          <option value="continue">⏩ 正常继续 (执行分支或继续下一步)</option>
                                          <option value="skip_script">⏭️ 跳过本脚本 (提前结束本脚本，继续后续脚本)</option>
                                          <option value="abort">🛑 中断任务并报错</option>
                                          <option value="ask_agent">🙋 先求助 (停在原地等人处理，超时后中断)</option>
                                          <option value="ask_agent|skip_script">🙋 先求助 (没人处理就跳过本脚本)</option>
                                        </>
                                      ) : (
                                        <>
                                          <option value="abort">🛑 中断任务并报错 (默认)</option>
                                          <option value="skip">⏭️ 跳过此动作 (继续执行下一步)</option>
                                          <option value="skip_script">⏩ 跳过本脚本 (提前结束本脚本，继续后续脚本)</option>
                                          <option value="ask_agent">🙋 先求助 (停在原地等人处理，超时后中断)</option>
                                          <option value="ask_agent|skip_script">🙋 先求助 (没人处理就跳过本脚本)</option>
                                        </>
                                      )}
                                    </select>
                                  </label>
                                );
                              }
                              if (step.kind === "press_chord" && key === "keys") {
                                const isCapturing = capturingChordStep === index;
                                const chordValue = step.params.keys || "";
                                const keyTokens = chordValue ? chordValue.split("+") : [];
                                return (
                                  <label className="chord-step-field" key={key}>
                                    <span>按键组合 (点击直接在键盘上敲击快捷键)</span>
                                    <div
                                      tabIndex={0}
                                      role="button"
                                      aria-label="按键组合快捷键捕获框，点击后直接按下键盘按键"
                                      className={`chord-capture-box ${isCapturing ? "capturing" : ""}`}
                                      onFocus={() => setCapturingChordStep(index)}
                                      onBlur={() => setCapturingChordStep(null)}
                                      onKeyDown={(e) => {
                                        e.preventDefault();
                                        e.stopPropagation();
                                        const chord = formatKeyboardChord(e);
                                        if (chord === "cancel") {
                                          setCapturingChordStep(null);
                                          (e.target as HTMLElement).blur();
                                        } else if (chord === "clear") {
                                          setScript({
                                            ...script,
                                            steps: script.steps.map((item, i) =>
                                              i === index ? { ...item, params: { ...item.params, keys: "" } } : item
                                            ),
                                          });
                                          setNote("已清空按键组合。");
                                        } else if (chord) {
                                          setScript({
                                            ...script,
                                            steps: script.steps.map((item, i) =>
                                              i === index ? { ...item, params: { ...item.params, keys: chord } } : item
                                            ),
                                          });
                                          setCapturingChordStep(null);
                                          (e.target as HTMLElement).blur();
                                          setNote(`已捕获按键组合「${chord}」。`);
                                        }
                                      }}
                                    >
                                      <div className="chord-display">
                                        {isCapturing ? (
                                          <span className="chord-prompt">
                                            <span className="chord-rec-dot" /> 按下目标快捷键组合（按 Esc 取消）...
                                          </span>
                                        ) : keyTokens.length ? (
                                          <div className="chord-badges">
                                            {keyTokens.map((token, i) => (
                                              <span key={i} className="chord-token-wrap">
                                                {i > 0 && <b className="chord-plus">+</b>}
                                                <kbd>{token}</kbd>
                                              </span>
                                            ))}
                                          </div>
                                        ) : (
                                          <span className="chord-placeholder">点击后直接在键盘上按下快捷键（例如 Ctrl+L）</span>
                                        )}
                                      </div>
                                      {chordValue && !isCapturing && (
                                        <button
                                          type="button"
                                          className="chord-clear-btn"
                                          title="清空快捷键"
                                          onClick={(e) => {
                                            e.stopPropagation();
                                            setScript({
                                              ...script,
                                              steps: script.steps.map((item, i) =>
                                                i === index ? { ...item, params: { ...item.params, keys: "" } } : item
                                              ),
                                            });
                                          }}
                                        >
                                          ✕
                                        </button>
                                      )}
                                    </div>
                                  </label>
                                );
                              }
                              if (key === "scan_code" || ["press_scan_codes", "input_key_down", "input_key_up"].includes(step.kind)) {
                                const isCapturing = capturingKeyStep === index;
                                const keyValue = step.params[key] || "";
                                return (
                                  <label className="chord-step-field" key={key}>
                                    <span>{label} (点击直接敲击物理键，或右侧下拉选择)</span>
                                    <div className="key-capture-container">
                                      <div
                                        tabIndex={0}
                                        role="button"
                                        aria-label="按键录制框，点击后直接按下键盘按键"
                                        className={`chord-capture-box ${isCapturing ? "capturing" : ""}`}
                                        onFocus={() => setCapturingKeyStep(index)}
                                        onBlur={() => setCapturingKeyStep(null)}
                                        onKeyDown={(e) => {
                                          e.preventDefault();
                                          e.stopPropagation();
                                          const singleKey = formatSingleKey(e);
                                          if (singleKey === "clear") {
                                            setScript({
                                              ...script,
                                              steps: script.steps.map((item, i) =>
                                                i === index ? { ...item, params: { ...item.params, [key]: "" } } : item
                                              ),
                                            });
                                            setNote("已清空按键。");
                                          } else if (singleKey) {
                                            setScript({
                                              ...script,
                                              steps: script.steps.map((item, i) =>
                                                i === index ? { ...item, params: { ...item.params, [key]: singleKey } } : item
                                              ),
                                            });
                                            setCapturingKeyStep(null);
                                            (e.target as HTMLElement).blur();
                                            setNote(`已录入按键「${singleKey}」。`);
                                          }
                                        }}
                                      >
                                        <div className="chord-display">
                                          {isCapturing ? (
                                            <span className="chord-prompt">
                                              <span className="chord-rec-dot" /> 请敲击目标物理键（支持 Esc, Space, Enter, F1~F12 等）...
                                            </span>
                                          ) : keyValue ? (
                                            <div className="chord-badges">
                                              <span className="chord-token-wrap">
                                                <kbd>{keyValue}</kbd>
                                              </span>
                                            </div>
                                          ) : (
                                            <span className="chord-placeholder">点击直接按下键盘物理键（例如 Esc, W, Space, Enter）</span>
                                          )}
                                        </div>
                                        {keyValue && !isCapturing && (
                                          <button
                                            type="button"
                                            className="chord-clear-btn"
                                            title="清空按键"
                                            onClick={(e) => {
                                              e.stopPropagation();
                                              setScript({
                                                ...script,
                                                steps: script.steps.map((item, i) =>
                                                  i === index ? { ...item, params: { ...item.params, [key]: "" } } : item
                                                ),
                                              });
                                            }}
                                          >
                                            ✕
                                          </button>
                                        )}
                                      </div>
                                      <select
                                        className="key-preset-select"
                                        value=""
                                        title="快捷点选常用键"
                                        onChange={(e) => {
                                          if (e.target.value) {
                                            const selectedVal = e.target.value;
                                            setScript({
                                              ...script,
                                              steps: script.steps.map((item, i) =>
                                                i === index ? { ...item, params: { ...item.params, [key]: selectedVal } } : item
                                              ),
                                            });
                                            setNote(`已选择按键「${selectedVal}」。`);
                                          }
                                        }}
                                      >
                                        <option value="">快捷选择…</option>
                                        <optgroup label="常用控制键">
                                          <option value="Esc">Esc (退出/取消)</option>
                                          <option value="Space">Space (空格)</option>
                                          <option value="Enter">Enter (回车)</option>
                                          <option value="Tab">Tab (制表)</option>
                                          <option value="Backspace">Backspace (退格)</option>
                                          <option value="Delete">Delete (删除)</option>
                                        </optgroup>
                                        <optgroup label="方向键">
                                          <option value="Up">Up (↑)</option>
                                          <option value="Down">Down (↓)</option>
                                          <option value="Left">Left (←)</option>
                                          <option value="Right">Right (→)</option>
                                        </optgroup>
                                        <optgroup label="修饰键">
                                          <option value="Alt">Alt</option>
                                          <option value="Ctrl">Ctrl</option>
                                          <option value="Shift">Shift</option>
                                          <option value="Win">Win</option>
                                        </optgroup>
                                        <optgroup label="功能键 (F1~F12)">
                                          {Array.from({ length: 12 }, (_, i) => `F${i + 1}`).map((fk) => (
                                            <option key={fk} value={fk}>{fk}</option>
                                          ))}
                                        </optgroup>
                                      </select>
                                    </div>
                                  </label>
                                );
                              }
                              if (["force", "tree", "skip_if_running"].includes(key)) {
                                const currentVal = step.params[key] || placeholder || "true";
                                return (
                                  <label key={key}>
                                    <span>{label}</span>
                                    <select
                                      value={currentVal}
                                      onChange={(event) =>
                                        setScript({
                                          ...script,
                                          steps: script.steps.map((item, i) =>
                                            i === index ? { ...item, params: { ...item.params, [key]: event.target.value } } : item
                                          ),
                                        })
                                      }
                                    >
                                      <option value="true">是 (true)</option>
                                      <option value="false">否 (false)</option>
                                    </select>
                                  </label>
                                );
                              }
                              return (
                                <label key={key}>
                                  <span>{label}</span>
                                  <input value={step.params[key] || ""} placeholder={placeholder} list={key === "process_name" ? "process-suggestions" : undefined} onKeyDown={(e) => { if (e.key === "Enter") e.preventDefault(); }} onChange={(event) => setScript({ ...script, steps: script.steps.map((item, i) => i === index ? { ...item, params: { ...item.params, [key]: event.target.value } } : item) })} />
                                </label>
                              );
                            })}
                          </div>
                        </div>
                        <div className="step-side-actions">
                          <button
                            type="button"
                            className="step-clone"
                            title="复制本动作并插入在下方"
                            aria-label={`复制动作 ${index + 1}`}
                            onClick={() => cloneStep(index)}
                          >
                            复制
                          </button>
                          <button
                            type="button"
                            className="step-delete"
                            aria-label={`删除动作 ${index + 1}`}
                            onClick={() => {
                              snapshotStepPositions();
                              setScript({
                                ...script,
                                steps: script.steps.filter((_, i) => i !== index),
                              });
                            }}
                          >
                            删除
                          </button>
                        </div>
                      </div>

                      {/* 发光指示线 (下方插入) */}
                      {isDragOverThis && dropInsertSide === "bottom" && (
                        <div className="drop-indicator-line bottom" />
                      )}

                      {/* 卡片间就地插入分割线 */}
                      <div className={`inline-step-inserter ${inlineAddIndex === index + 1 ? "active" : ""}`}>
                        <button
                          type="button"
                          className="inline-insert-btn"
                          title={`在此处（步骤 ${index + 1} 之后）插入动作`}
                          onClick={() => setInlineAddIndex(inlineAddIndex === index + 1 ? null : index + 1)}
                        >
                          <span>+ 插入步骤</span>
                        </button>
                        {inlineAddIndex === index + 1 && (
                          <div className="inline-quick-picker">
                            <select
                              autoFocus
                              defaultValue=""
                              onChange={(e) => {
                                if (e.target.value) {
                                  addStep(e.target.value, index + 1);
                                  setInlineAddIndex(null);
                                }
                              }}
                            >
                              <option value="">选择要插入的动作类型…</option>
                              {Array.from(new Set(stepTemplates.map((t) => t.category))).map((cat) => (
                                <optgroup label={cat} key={cat}>
                                  {stepTemplates
                                    .filter((t) => t.category === cat)
                                    .map((template) => (
                                      <option key={template.id} value={template.id}>
                                        {template.hint}
                                      </option>
                                    ))}
                                </optgroup>
                              ))}
                            </select>
                            <button type="button" className="inline-cancel-btn" onClick={() => setInlineAddIndex(null)}>✕</button>
                          </div>
                        )}
                      </div>
                    </div>
                  );
                })
                ) : (
                  <div className="step-empty">
                    <b>还没有原子动作</b>
                    <span>从上方选择动作或录制鼠标键盘输入，之后可拖动左侧序号调整顺序。</span>
                  </div>
                )}
                </div>
              </div>

              {/* 悬浮操作控制条 (Sticky Floating Action Bar) */}
              {script.steps.length > 0 && (
                <aside className="floating-script-bar" aria-label="脚本快速操作栏">
                  <div className="floating-bar-info">
                    <strong>{script.name || "未命名脚本"}</strong>
                    <span>{script.steps.length} 个步骤</span>
                  </div>
                  <div className="floating-bar-actions">
                    <button
                      type="button"
                      className="floating-btn secondary"
                      onClick={() => addStep("sleep")}
                    >
                      + 延时
                    </button>
                    <button
                      type="button"
                      className="floating-btn secondary"
                      onClick={() => addStep("click")}
                    >
                      + 点击
                    </button>
                    <button
                      type="button"
                      className="floating-btn secondary"
                      onClick={() => addStep("find_template")}
                    >
                      + 找图
                    </button>
                    <button
                      type="button"
                      className="floating-btn secondary"
                      onClick={() => addStep("find_text")}
                    >
                      + 找字
                    </button>
                    <button
                      type="button"
                      className="floating-btn run-btn"
                      disabled={execStatus.is_running}
                      onClick={() => void runSingleScript(script.id, script.name)}
                    >
                      ▶️ 运行测试
                    </button>
                    {restartingWaitText && (
          <div className="system-restarting-banner" role="status" aria-live="polite">
            <span className="exec-spinner" aria-hidden="true" />
            <div>
              <strong>GameSight 服务正在重启</strong>
              <span>{restartingWaitText}</span>
            </div>
          </div>
        )}

        {activePrompt && promptModalMinimized && (
          <div className="agent-prompt-banner" role="status" aria-live="polite">
            <div className="agent-prompt-banner-left">
              <span className="agent-prompt-pulse">💬</span>
              <div>
                <strong>{activePrompt.title}</strong>
                <span>{activePrompt.question}</span>
              </div>
            </div>
            <div className="agent-prompt-banner-actions">
              <span className="agent-prompt-countdown">
                剩余 {Math.ceil(activePrompt.remaining_seconds)}s{pendingPrompts.length > 1 ? ` · 待处理 ${pendingPrompts.length}` : ""}
              </span>
              <button type="button" className="primary" onClick={() => setPromptModalMinimized(false)}>
                打开作答
              </button>
            </div>
          </div>
        )}

        {execStatus.is_running && (
                      <>
                        <button
                          type="button"
                          className={`floating-btn pause-btn ${execStatus.is_paused ? "is-paused" : ""}`}
                          onClick={() => void togglePauseCurrentExecution()}
                          title={`快捷键: ${hotkeys.pause_label || "F7"}`}
                        >
                          {execStatus.is_paused ? "▶️ 继续" : "⏸️ 暂停"}
                        </button>
                        <button
                          type="button"
                          className="floating-btn stop-btn"
                          onClick={() => void stopCurrentExecution()}
                          title={`快捷键: ${hotkeys.stop_label || "F12"}`}
                        >
                          ⏹️ 停止
                        </button>
                      </>
                    )}
                    <button
                      type="button"
                      className="floating-btn save-btn"
                      onClick={(e) => void saveScript(e as any)}
                    >
                      💾 保存脚本
                    </button>
                  </div>
                </aside>
              )}
              <datalist id="process-suggestions">{games.filter((g) => g.process_name).map((g) => <option key={g.id} value={g.process_name}>{g.name}</option>)}</datalist>
              <footer>
                <span>{note}</span>
                <button type="submit">保存脚本</button>
              </footer>
            </form>
          </div>
        )}

        {view === "任务" && (
          <div className="split">
            <section className="list">
              <div className="list-title">
                任务列表 <span>{tasks.length + (isCreatingTask ? 1 : 0)}</span>
              </div>
              {isCreatingTask && (
                <button className="selected draft-item" key="draft-task" type="button">
                  <b>
                    <span className="draft-badge">草稿 (未保存)</span>
                    {task.name || "新建任务..."}
                  </b>
                  <small>
                    {task.scope === "global" ? "通用任务" : games.find((g) => g.id === task.game_id)?.name || task.game_id || "未选游戏"} · {task.scripts.length} 个脚本
                  </small>
                </button>
              )}
              <TaskList
                games={games}
                tasks={tasks}
                selectedId={isCreatingTask ? "" : task.id}
                onSelect={selectTask}
                onCopy={copyTaskAsDraft}
              />
            </section>
            <form className="editor" onSubmit={saveTask}>
              <div className="editor-title">
                <div>
                  <h2>{task.name || "新建任务"}</h2>
                </div>
                <div className="editor-title-actions">
                  {task.id && !isCreatingTask && (
                    <>
                      <button
                        type="button"
                        className="secondary copy-draft-btn"
                        title="将当前任务另存为一个新副本草稿"
                        onClick={() => copyTaskAsDraft(task)}
                      >
                        📋 复制为草稿
                      </button>
                      <button
                        type="button"
                        className="secondary remove-btn"
                        onClick={() => void deleteTask(task.id, task.name || task.id)}
                      >
                        删除任务
                      </button>
                    </>
                  )}
                  <label className="switch">
                    <input
                      type="checkbox"
                      checked={task.enabled}
                      onChange={(e) =>
                        setTask({ ...task, enabled: e.target.checked })
                      }
                    />
                    启用
                  </label>
                </div>
              </div>
              <div className="form-grid">
                <label>任务分类<select value={task.scope} onChange={(e) => setTask({ ...task, scope: e.target.value as Task["scope"], game_id: e.target.value === "global" ? "" : games[0]?.id || "" })}><option value="global">通用任务（不绑定游戏）</option><option value="game">游戏专用任务</option></select></label>
                <label>
                  任务 ID (可选)
                  <input
                    value={task.id}
                    onChange={(e) => setTask({ ...task, id: e.target.value })}
                    placeholder="留空自动生成 (如 starrail_task_01)"
                  />
                </label>
                {task.scope === "game" && <label>
                  所属游戏
                  <select
                    value={task.game_id}
                    onChange={(e) =>
                      setTask({ ...task, game_id: e.target.value })
                    }
                  >
                    {games.map((item) => (
                      <option key={item.id} value={item.id}>
                        {item.name}
                      </option>
                    ))}
                  </select>
                </label>}
              </div>
              <label>
                任务名称
                <input
                  value={task.name}
                  onChange={(e) => setTask({ ...task, name: e.target.value })}
                  placeholder="例如：每日自动签到与清理"
                />
              </label>
              <label>
                说明
                <textarea
                  value={task.description}
                  onChange={(e) =>
                    setTask({ ...task, description: e.target.value })
                  }
                  placeholder="这个任务从头到尾做什么"
                />
              </label>
              {finishField(
                task.scope === "game" ? task.game_id : "",
                task.finish_at,
                (finish_at) => setTask({ ...task, finish_at }),
                "全部脚本跑完后自动走到这个画面。中途失败或停止时留在原地，方便看卡在哪。"
              )}
              {task.scope === "game" && (
                <fieldset className="task-recover">
                  <label className="switch">
                    <input
                      type="checkbox"
                      checked={Boolean(task.recover?.enabled)}
                      onChange={(e) => setTask({ ...task, recover: { limit: 3, ...task.recover, enabled: e.target.checked } })}
                    />
                    游戏中途断了，自动重新登录接着跑
                  </label>
                  <small>
                    游戏闪退、掉线退回标题时，重新登录，再从断掉的那个脚本接着跑，每次都记在运行记录里。
                    你自己关掉游戏、点了停止，或分不清是怎么断的，都不会重新打开；账号在别处登录、要输密码时停下来等你。
                  </small>
                  {task.recover?.enabled && (
                    <div className="form-grid">
                      <label>
                        最多恢复几次
                        <input
                          type="number"
                          min={1}
                          max={10}
                          value={task.recover.limit ?? 3}
                          onChange={(e) =>
                            setTask({ ...task, recover: { ...task.recover, limit: Math.min(10, Math.max(1, Math.round(Number(e.target.value)) || 1)) } })
                          }
                        />
                      </label>
                      <label>
                        登录后先跑（可选）
                        <select value={task.recover.enter || ""} onChange={(e) => setTask({ ...task, recover: { ...task.recover, enter: e.target.value } })}>
                          <option value="">不用，直接从断掉的脚本接着跑</option>
                          {scripts
                            .filter((item) => item.scope === "global" || item.game_id === task.game_id)
                            .map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
                        </select>
                        <small>断掉的脚本要在某个玩法里才能开始时，选「进入这个玩法」的脚本。</small>
                      </label>
                    </div>
                  )}
                </fieldset>
              )}

              <div className="pipeline-builder">
                <div className="pipeline-toolbar">
                  <div className="pipeline-heading">
                    <div>
                      <h3>按顺序跑这些脚本</h3>
                      <span>
                        已启用 {enabledPipelineCount} / {task.scripts.length} 个脚本 · 共 {totalTaskActions} 个步骤
                      </span>
                    </div>
                  </div>
                  <div className="pipeline-actions">
                    {task.id && task.scripts.length > 0 && (
                      <button
                        type="button"
                        className="pipeline-run-all-btn"
                        onClick={() => void runTaskPipeline(task.id, task.name || task.id)}
                      >
                        ▶ 运行任务
                      </button>
                    )}
                    {task.id && task.scripts.length > 0 && (
                      <button
                        type="button"
                        className="secondary"
                        onClick={() => void askAndRun("tasks", task.id, task.name || task.id, true)}
                      >
                        运行选项…
                      </button>
                    )}
                    <div className="pipeline-add">
                      <select
                        aria-label="选择要加入任务的脚本"
                        value={pipelineScriptToAdd}
                        onChange={(e) => setPipelineScriptToAdd(e.target.value)}
                      >
                        <option value="">选择要追加的脚本…</option>
                        {SCRIPT_GROUPS.map((group) => {
                          const options = scripts.filter(
                            (s) =>
                              (task.scope === "global" || s.scope === "global" || s.game_id === task.game_id) &&
                              scriptGroup(links.scripts.get(s.id)) === group.id
                          );
                          return options.length ? (
                            <optgroup label={`${group.label}（${group.hint}）`} key={group.id}>
                              {options.map((s) => (
                                <option key={s.id} value={s.id}>
                                  {s.name}（{s.steps.length} 步）
                                </option>
                              ))}
                            </optgroup>
                          ) : null;
                        })}
                      </select>
                      <button
                        type="button"
                        disabled={!pipelineScriptToAdd}
                        onClick={() => addScriptToPipeline(pipelineScriptToAdd)}
                      >
                        + 加入任务
                      </button>
                    </div>
                  </div>
                </div>

                <div className="pipeline-list">
                  {task.scripts.length ? (
                    task.scripts.map((rawItem, index) => {
                      const item = normalizePipelineItem(rawItem);
                      const matched = scripts.find((s) => s.id === item.script_id);
                      return (
                        <div className={`pipeline-step-card ${!item.enabled ? "disabled" : ""}`} key={`${item.script_id}-${index}`}>
                          <div className="pipeline-step-order">
                            <span>顺序</span>
                            <b>{String(index + 1).padStart(2, "0")}</b>
                          </div>
                          <div className="pipeline-step-body">
                            <div className="pipeline-step-title">
                              <strong>{matched?.name || item.script_id}</strong>
                              <code>{item.script_id}</code>
                              {matched ? (
                                <span className="pipeline-tag">
                                  {matched.scope === "global" ? "通用" : games.find((g) => g.id === matched.game_id)?.name || matched.game_id}
                                </span>
                              ) : (
                                <span className="pipeline-tag warning">脚本已丢失</span>
                              )}
                              {!item.enabled && <span className="pipeline-tag skipped">已跳过</span>}
                            </div>
                            <p>{matched?.description || "暂无描述"}</p>
                            <div className="pipeline-step-meta">
                              <span>包含 <b>{matched?.steps.length ?? 0}</b> 个步骤</span>
                              {matched && (
                                <button
                                  type="button"
                                  className="link-btn"
                                  onClick={() => jumpToScript(item.script_id)}
                                >
                                  编辑该脚本 →
                                </button>
                              )}
                            </div>
                          </div>
                          <div className="pipeline-step-ctrls">
                            <label className="pipeline-step-toggle" title={item.enabled ? "运行任务时跳过这个脚本" : "运行任务时带上这个脚本"}>
                              <input
                                type="checkbox"
                                checked={item.enabled}
                                onChange={(e) => togglePipelineStep(index, e.target.checked)}
                              />
                              <span>{item.enabled ? "启用" : "跳过"}</span>
                            </label>
                            <button
                              type="button"
                              className="icon-btn run-btn"
                              title="独立执行此脚本"
                              disabled={!matched}
                              onClick={() => void runSingleScript(item.script_id, matched?.name || item.script_id)}
                            >
                              ▶
                            </button>
                            <button
                              type="button"
                              className="secondary icon-btn"
                              disabled={index === 0}
                              title="上移"
                              onClick={() => movePipelineScript(index, -1)}
                            >
                              ↑
                            </button>
                            <button
                              type="button"
                              className="secondary icon-btn"
                              disabled={index === task.scripts.length - 1}
                              title="下移"
                              onClick={() => movePipelineScript(index, 1)}
                            >
                              ↓
                            </button>
                            <button
                              type="button"
                              className="step-delete"
                              title="从任务里移除"
                              onClick={() => removePipelineScript(index)}
                            >
                              移除
                            </button>
                          </div>
                        </div>
                      );
                    })
                  ) : (
                    <div className="pipeline-empty">
                      <b>这个任务里还没有脚本</b>
                      <span>从上面选一个脚本加进来，会从上到下依次运行。</span>
                    </div>
                  )}
                </div>
              </div>

              <footer>
                <span>{note}</span>
                <button type="submit">保存任务</button>
              </footer>
            </form>
          </div>
        )}

        {view === "进程" && (
          <div className="process-page">
            <section className="managed-games-panel">
              <div className="panel-title">
                <span>🎮 已配置游戏进程管理</span>
                <button className="link" onClick={() => void fetchGameProcesses()}>
                  刷新进程状态
                </button>
              </div>
              <div className="managed-games-grid">
                {gameProcesses.map((entry) => {
                  const busy = gameProcBusyId === entry.game_id;
                  const win = entry.windows[0];
                  return (
                    <article
                      className={`managed-game-card ${entry.running ? "is-running" : ""}`}
                      key={entry.game_id}
                    >
                      <div className="managed-game-head">
                        <div className="managed-game-name">
                          <i className={`managed-dot ${entry.running ? "on" : "off"}`} />
                          <div>
                            <strong>{entry.name}</strong>
                            <small>{entry.process_name || "未设置进程名"}</small>
                          </div>
                        </div>
                        <span className={`managed-state-tag ${entry.running ? "running" : "stopped"}`}>
                          {entry.running ? "运行中" : "未运行"}
                        </span>
                      </div>
                      <div className="managed-game-meta">
                        {entry.running ? (
                          <>
                            <span>PID: {entry.pids.join(", ") || "-"}</span>
                            <span>内存: {entry.memory_mb} MB</span>
                            {win && <span>窗口: {win.bounds.width}×{win.bounds.height}</span>}
                            {entry.on_virtual_display && (
                              <span className="managed-badge vdd">🖥️ 虚拟屏 ({entry.virtual_device || "已托管"})</span>
                            )}
                            {entry.captured && <span className="managed-badge cap">📡 捕获中</span>}
                          </>
                        ) : (
                          <span>{entry.remote_only ? "只在远程电脑上用，这台电脑上不启动。" : "暂无活动进程，可随时点击启动。"}</span>
                        )}
                      </div>
                      <div className="managed-game-actions">
                        {!entry.running ? (
                          <button
                            type="button"
                            className="secondary"
                            disabled={busy || entry.remote_only}
                            onClick={() => void launchGameById(entry.game_id, entry.name)}
                          >
                            {busy ? "启动中..." : "🚀 启动游戏"}
                          </button>
                        ) : (
                          <>
                            <button
                              type="button"
                              className="secondary"
                              disabled={busy || !win}
                              onClick={() => void bindGameWindow(entry)}
                            >
                              📡 绑定捕获
                            </button>
                            <button
                              type="button"
                              className="secondary"
                              disabled={busy || !win || entry.on_virtual_display}
                              onClick={() => void moveGameWindowToVdd(entry)}
                            >
                              🖥️ 移至虚拟屏
                            </button>
                            <button
                              type="button"
                              className="secondary remove-btn"
                              disabled={busy}
                              onClick={() => void terminateGameProcess(entry.game_id, entry.name)}
                            >
                              {busy ? "关闭中..." : "🛑 关闭游戏"}
                            </button>
                          </>
                        )}
                      </div>
                    </article>
                  );
                })}
                {gameProcesses.length === 0 && <p className="asset-empty">暂无已配置的游戏档案。</p>}
              </div>
            </section>

            <div className="process-layout">
            <section className="process-list">
              <div className="panel-title">
                <span>可见窗口 / 进程</span>
                <button className="link" onClick={() => void refresh()}>
                  重新扫描
                </button>
              </div>
              {sources.map((item) => (
                <button
                  className={selected?.id === item.id ? "selected" : ""}
                  onClick={() => void selectSource(item)}
                  key={item.id}
                >
                  <b>{item.label}</b>
                  <small>
                    {item.process_name || "未知进程"} · {item.bounds.width}×
                    {item.bounds.height}
                  </small>
                </button>
              ))}
              <RemoteSourceList selected={selected} reloadKey={refreshCount} onSelected={setSelected} />
            </section>
            <section className="preview large">
              <div className="panel-title">
                <span>{selected ? selected.label : "请选择窗口"}</span>
                <div className="capture-actions">
                  <button
                    type="button"
                    className="link"
                    onClick={() => refreshPreviewFrame()}
                  >
                    刷新帧
                  </button>
                  <button onClick={() => void attachHud()} disabled={!selected || isRemote(selected)}>
                    附着 HUD
                  </button>
                  <button
                    type="button"
                    className="secondary"
                    onClick={() => void moveSelectedToVirtualDisplay()}
                    disabled={!selected || isRemote(selected)}
                    title="把选中的窗口移到独立虚拟屏（避开主屏与 Sunshine 串流屏），关闭后自动回收虚拟屏"
                  >
                    🖥️ 移至独立虚拟屏
                  </button>
                  <button
                    className="secondary"
                    onClick={() => void stopCapture()}
                    disabled={!selected}
                  >
                    关闭捕获
                  </button>
                  <button
                    className="secondary"
                    onClick={() => void detachHud()}
                    disabled={!hudTarget}
                  >
                    关闭 HUD
                  </button>
                </div>
              </div>
              {selected && isRemote(selected) && <RemoteBar key={selected.id} selected={selected} onSelected={setSelected} />}
              {selected && isRemote(selected) ? (
                !selected.stopped && <LiveFrame key={selected.id} src="/api/capture/preview" intervalMs={400} width={1280} label="远程画面" />
              ) : selected ? (
                <img
                  src={preview || `/api/capture/preview?t=${Date.now()}`}
                  alt="捕获画面"
                />
              ) : (
                <p>选择后可实时预览、设为捕获源并附着 HUD。</p>
              )}
              <p className="note">{note}</p>
            </section>
          </div>
          </div>
        )}

        {view === "设置" && (
          <div className="tools">
            <QuietSettingsCard
              installed={`${vddStatus?.installed}|${vddStatus?.active_indices?.length ?? 0}`}
              onInstall={openVddSettings}
              onSaved={(settings) =>
                setExecStatus((old) => ({ ...old, quiet: { ...(old.quiet ?? { waiting: false }), enabled: settings.enabled } }))
              }
            />
            <RemoteSettingsCard onSaved={() => void refresh()} />
            <section className="tool-card system-update-card">
              <div className="asset-library-heading">
                <div>
                  <small>SYSTEM LIFECYCLE &amp; UPDATES</small>
                  <h2>检查更新与服务重启</h2>
                </div>
                <span
                  className={`vdd-badge ${
                    systemStatus?.has_any_update || systemStatus?.needs_restart ? "warn" : "ready"
                  }`}
                >
                  {systemStatus?.has_remote_update
                    ? `远程领先 ${systemStatus.git.behind} 个提交`
                    : systemStatus?.frontend_needs_rebuild
                    ? "前端源码待重新构建"
                    : systemStatus?.needs_restart
                    ? "源码已变更 · 建议重启"
                    : systemStatus?.dist_updated_since_boot
                    ? "前端已更新 · 刷新即可"
                    : "运行状态最新"}
                </span>
              </div>
              <p>
                {systemStatus?.summary || "检测本地前后端源码变化、前端静态构建一致性与 Git 仓库状态，并支持在网页端一键构建或优雅重启服务。"}
              </p>
              <div className="system-meta-grid">
                <div className="system-meta-item">
                  <small>当前实例</small>
                  <b>
                    v{systemStatus?.version || health?.version || "0.1.0"} · PID {systemStatus?.pid ?? "--"}
                  </b>
                  <span>
                    {systemStatus?.elevated ? "管理员权限" : "普通权限"} ·{" "}
                    {systemStatus?.managed_by_launcher ? "控制台托管循环" : "独立守护重启"}
                  </span>
                </div>
                <div className="system-meta-item">
                  <small>Git 仓库</small>
                  <b>
                    {systemStatus?.git?.available
                      ? `${systemStatus.git.branch || "HEAD"} @ ${systemStatus.git.commit || "--"}`
                      : "未初始化 Git"}
                  </b>
                  <span>
                    {systemStatus?.git?.available
                      ? systemStatus.git.remote_configured
                        ? `远程 ${systemStatus.git.remote_name}（落后 ${systemStatus.git.behind} / 领先 ${systemStatus.git.ahead}）`
                        : `无远程仓库 · 本地未提交 ${systemStatus.git.dirty_count} 项`
                      : "仅检查本地代码时间戳"}
                  </span>
                </div>
                <div className="system-meta-item">
                  <small>前后端同步</small>
                  <b>
                    {systemStatus?.backend_needs_restart ? "后端有新修改" : "后端代码一致"} /{" "}
                    {systemStatus?.frontend_needs_rebuild ? "前端待打包" : "前端已打包"}
                  </b>
                  <span>
                    {systemStatus?.backend_changed_files?.length
                      ? `近期改动: ${systemStatus.backend_changed_files.slice(0, 2).join(", ")}`
                      : "boot_id: " + (systemStatus?.boot_id || "--")}
                  </span>
                </div>
              </div>
              {!!systemStatus?.git?.remote_commits?.length && (
                <div className="system-remote-commits">
                  <strong>远程待拉取提交：</strong>
                  <ul>
                    {systemStatus.git.remote_commits.map((c) => (
                      <li key={c}>{c}</li>
                    ))}
                  </ul>
                </div>
              )}
              {systemStatus?.git?.fetch_error && (
                <div className="system-fetch-error">远程检查异常：{systemStatus.git.fetch_error}</div>
              )}
              <div className="system-update-actions">
                <button
                  type="button"
                  className="secondary"
                  disabled={systemBusy !== null}
                  onClick={() => void fetchSystemUpdates(true)}
                >
                  {systemBusy === "checking" ? "正在检查更新..." : "🔍 检查更新"}
                </button>
                {systemStatus?.frontend_exists && (
                  <button
                    type="button"
                    className={systemStatus.frontend_needs_rebuild ? "" : "secondary"}
                    disabled={systemBusy !== null || !systemStatus.npm_available}
                    onClick={() =>
                      void applySystemUpdates({
                        pull_git: false,
                        rebuild_frontend: true,
                        restart_after: false,
                      })
                    }
                    title={systemStatus.npm_available ? "执行 npm run build 重新构建 WebUI" : "未检测到 npm"}
                  >
                    {systemBusy === "applying" ? "正在构建..." : "📦 构建前端"}
                  </button>
                )}
                {systemStatus?.git?.remote_configured && systemStatus.has_remote_update && (
                  <button
                    type="button"
                    disabled={systemBusy !== null}
                    onClick={() =>
                      void applySystemUpdates({
                        pull_git: true,
                        rebuild_frontend: Boolean(systemStatus.frontend_exists && systemStatus.npm_available),
                        restart_after: true,
                      })
                    }
                  >
                    ⬇️ 拉取更新并重启
                  </button>
                )}
                {systemStatus?.dist_updated_since_boot && !systemStatus.needs_restart && (
                  <button
                    type="button"
                    className="secondary"
                    disabled={systemBusy !== null}
                    onClick={() => window.location.reload()}
                  >
                    ↻ 立即刷新页面
                  </button>
                )}
                <button
                  type="button"
                  className={systemStatus?.needs_restart ? "" : "secondary"}
                  disabled={systemBusy !== null}
                  onClick={() => void restartWebUiService(false)}
                >
                  {systemBusy === "restarting" ? "重启中..." : "🔄 重启 WebUI 服务"}
                </button>
              </div>
            </section>
            <section className="tool-card vdd-card" id="virtual-display">
              <div className="asset-library-heading">
                <div>
                  <small>VIRTUAL DISPLAY &amp; BACKGROUND TEST</small>
                  <h2>独立虚拟显示器 (Parsec VDD)</h2>
                </div>
                <span className={`vdd-badge ${vddStatus?.installed ? "ready" : "missing"}`}>
                  {vddStatus?.installed
                    ? `驱动已就绪${vddStatus.driver_version !== null && vddStatus.driver_version !== undefined ? ` · v${vddStatus.driver_version}` : ""}`
                    : "未安装虚拟屏驱动"}
                </span>
              </div>
              <p>
                挂载独立于 Sunshine 串流屏（Zako）的游戏测试副屏，固定分辨率供模板稳定匹配；目标进程/窗口退出后将自动卸载托管虚拟屏并解除锁鼠。
              </p>
              <div className="vdd-controls">
                <button
                  type="button"
                  onClick={() => void installVddDriver()}
                  disabled={vddBusy}
                >
                  {vddBusy ? "处理中..." : vddStatus?.installed ? "检查 / 修复 VDD 驱动" : "⬇️ 一键安装 Parsec VDD 驱动"}
                </button>
                <div className="vdd-mount-group">
                  <select
                    aria-label="虚拟屏分辨率"
                    value={vddResolution}
                    onChange={(e) => setVddResolution(e.target.value)}
                    disabled={vddBusy}
                  >
                    <option value="1920x1080">1920 × 1080 (FHD)</option>
                    <option value="1280x720">1280 × 720 (HD)</option>
                    <option value="2560x1440">2560 × 1440 (2K)</option>
                  </select>
                  <button
                    type="button"
                    className="secondary"
                    onClick={() => void addVddDisplay()}
                    disabled={vddBusy}
                  >
                    ＋ 创建虚拟屏
                  </button>
                  <button
                    type="button"
                    className="secondary"
                    onClick={() => void removeVddDisplays()}
                    disabled={vddBusy || !(vddStatus?.active_indices?.length)}
                  >
                    卸载全部 ({vddStatus?.active_indices?.length || 0})
                  </button>
                  <button
                    type="button"
                    className="secondary"
                    onClick={() => void fetchVddStatus()}
                    disabled={vddBusy}
                  >
                    刷新状态
                  </button>
                </div>
              </div>
              <div className="vdd-toggles">
                <button
                  type="button"
                  className={execStatus.virtual_display ? "" : "secondary"}
                  onClick={() => void toggleGlobalVirtualDisplay()}
                >
                  {execStatus.virtual_display ? "✅ 全局虚拟屏隔离：已开启" : "全局虚拟屏隔离：关闭"}
                </button>
                <button
                  type="button"
                  className={execStatus.snap_back ? "" : "secondary"}
                  onClick={() => void toggleSnapBack()}
                >
                  {execStatus.snap_back ? "✅ 瞬时借用归还 (Snap-Back)：已开启" : "瞬时借用归还 (Snap-Back)：关闭"}
                </button>
                <button
                  type="button"
                  className="secondary"
                  onClick={() => void escapeFocusToPrimary()}
                >
                  🆘 解除锁鼠并归位主屏
                </button>
              </div>
              <div className="vdd-monitor-list">
                {(vddStatus?.monitors || []).map((mon) => {
                  const isStreaming = /zako|sunshine|spacedesk/i.test(mon.adapter_name);
                  const isParsec = /parsec/i.test(mon.adapter_name);
                  return (
                    <div className={`vdd-monitor-item ${isParsec ? "parsec" : ""}`} key={`${mon.index}-${mon.device_name}`}>
                      <b>
                        #{mon.index} {mon.device_name || "显示器"}
                        {mon.is_primary ? " [主屏]" : isStreaming ? " [串流屏 · 跳过]" : isParsec ? " [Parsec 虚拟屏]" : " [副屏]"}
                      </b>
                      <small>{mon.width}×{mon.height} @ ({mon.x}, {mon.y}) · {mon.adapter_name || "未知适配器"}</small>
                    </div>
                  );
                })}
                {!vddStatus?.monitors?.length && <p className="asset-empty">暂无显示器信息，点击「刷新状态」读取。</p>}
              </div>
              {!!vddStatus?.managed_windows?.length && (
                <div className="vdd-managed-note">
                  <strong>正在托管守护（关闭后自动卸屏）：</strong>
                  {vddStatus.managed_windows.map((w) => `${w.process_name || "窗口"} (hwnd:${w.hwnd}, pid:${w.pid ?? "?"})`).join("，")}
                </div>
              )}
              <div className="stealth-bar-config-box">
                <div className="stealth-bar-config-head">
                  <strong>🛡️ 主屏极简状态胶囊（防窥全图标，无文字）</strong>
                  <div className="stealth-legend-pills">
                    <span className="stealth-dot-demo">
                      <i className={stealthSnap?.vdd_active ? "cyan" : "dim"} /> 虚拟屏
                    </span>
                    <span className="stealth-dot-demo">
                      <i className={stealthSnap?.input_status === "free" ? "green" : stealthSnap?.input_status === "borrowing" ? "amber" : "rose"} />{" "}
                      {stealthSnap?.input_status === "free" ? "键鼠可用" : stealthSnap?.input_status === "borrowing" ? "输入借用" : "游戏锁定"}
                    </span>
                    <span className="stealth-dot-demo">
                      <i className={stealthSnap?.agent_state === "working" ? "purple" : stealthSnap?.agent_state === "waiting_user" ? "cyan" : "dim"} />{" "}
                      {stealthSnap?.agent_state === "working" ? "Agent/脚本工作" : stealthSnap?.agent_state === "waiting_user" ? "等待作答" : stealthSnap?.agent_state === "paused" ? "已暂停" : "空闲"}
                    </span>
                  </div>
                </div>
                <div className="form-grid">
                  <label>
                    显示时机
                    <select
                      value={stealthConfig.mode}
                      onChange={(e) => {
                        const next = { ...stealthConfig, mode: e.target.value };
                        setStealthConfig(next);
                        void saveStealthBarSettings(next);
                      }}
                    >
                      <option value="auto">智能开启（虚拟屏活跃/后台工作时自动浮现）</option>
                      <option value="always">常驻主屏幕</option>
                      <option value="off">关闭提示条</option>
                    </select>
                  </label>
                  <label>
                    主屏停靠位置
                    <select
                      value={stealthConfig.position}
                      onChange={(e) => {
                        const next = { ...stealthConfig, position: e.target.value };
                        setStealthConfig(next);
                        void saveStealthBarSettings(next);
                      }}
                    >
                      <option value="top_right">右上角安全空白区 (推荐)</option>
                      <option value="top_center">顶部居中边缘</option>
                      <option value="bottom_right">右下角任务栏上方</option>
                    </select>
                  </label>
                  <label>
                    胶囊不透明度 ({stealthConfig.opacity}%)
                    <input
                      type="range"
                      min="40"
                      max="100"
                      value={stealthConfig.opacity}
                      onChange={(e) => setStealthConfig({ ...stealthConfig, opacity: Number(e.target.value) })}
                      onMouseUp={() => void saveStealthBarSettings()}
                    />
                  </label>
                </div>
              </div>
            </section>

            <section className="tool-card">
              <small>捕获性能</small><h2>实时画面</h2><p>窗口捕获优先使用 Windows Graphics Capture（GPU 硬件路径）。降低帧率可显著减少 GPU 与 CPU 占用。</p>
              <label>帧率上限（FPS）<input type="number" min="1" max="120" value={captureFps} onChange={(event) => setCaptureFps(Number(event.target.value))} /></label>
              <button onClick={async () => { try { const result = await api<{ fps: number }>("/api/capture/settings", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ fps: captureFps }) }); setCaptureFps(result.fps); setNote(`捕获帧率已限制为 ${result.fps} FPS。`) } catch { setNote("捕获设置保存失败。") } }}>应用捕获性能设置</button>
            </section>
            <section className="tool-card hotkey-card">
              <small>全局热键</small>
              <h2>执行控制快捷键</h2>
              <p>
                在游戏运行过程中，无需切换回浏览器，可直接按下全局快捷键对当前执行的脚本或流水线进行即时暂停/恢复或紧急停止。
              </p>
              <div className="form-grid">
                <label>
                  启用全局执行快捷键
                  <select
                    value={hotkeys.enabled ? "true" : "false"}
                    onChange={(e) => setHotkeys({ ...hotkeys, enabled: e.target.value === "true" })}
                  >
                    <option value="true">开启</option>
                    <option value="false">关闭</option>
                  </select>
                </label>
                <label>
                  暂停 / 恢复 热键
                  <select
                    value={hotkeys.pause_hotkey}
                    onChange={(e) => {
                      const mapping: Record<string, string> = {
                        "<f7>": "F7",
                        "<f8>": "F8",
                        "<f9>": "F9",
                        "<f10>": "F10",
                        "<f11>": "F11",
                        "<ctrl>+<shift>+p": "Ctrl+Shift+P",
                        "<ctrl>+<alt>+p": "Ctrl+Alt+P",
                      };
                      setHotkeys({
                        ...hotkeys,
                        pause_hotkey: e.target.value,
                        pause_label: mapping[e.target.value] || e.target.value,
                      });
                    }}
                  >
                    <option value="<f7>">F7</option>
                    <option value="<f8>">F8</option>
                    <option value="<f9>">F9</option>
                    <option value="<f10>">F10</option>
                    <option value="<f11>">F11</option>
                    <option value="<ctrl>+<shift>+p">Ctrl+Shift+P</option>
                    <option value="<ctrl>+<alt>+p">Ctrl+Alt+P</option>
                  </select>
                </label>
                <label>
                  紧急停止 / 中止 热键
                  <select
                    value={hotkeys.stop_hotkey}
                    onChange={(e) => {
                      const mapping: Record<string, string> = {
                        "<f12>": "F12",
                        "<f10>": "F10",
                        "<f11>": "F11",
                        "<ctrl>+<shift>+s": "Ctrl+Shift+S",
                        "<ctrl>+<alt>+s": "Ctrl+Alt+S",
                      };
                      setHotkeys({
                        ...hotkeys,
                        stop_hotkey: e.target.value,
                        stop_label: mapping[e.target.value] || e.target.value,
                      });
                    }}
                  >
                    <option value="<f12>">F12</option>
                    <option value="<f10>">F10</option>
                    <option value="<f11>">F11</option>
                    <option value="<ctrl>+<shift>+s">Ctrl+Shift+S</option>
                    <option value="<ctrl>+<alt>+s">Ctrl+Alt+S</option>
                  </select>
                </label>
              </div>
              <button
                type="button"
                onClick={async () => {
                  try {
                    await api("/api/settings/hotkeys", {
                      method: "PUT",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify(hotkeys),
                    });
                    setNote("全局执行控制快捷键已更新生效。");
                    showToast("快捷键配置已保存", "success");
                  } catch (err: any) {
                    setNote("保存快捷键配置失败。");
                    showToast("保存快捷键失败", "error", err?.message);
                  }
                }}
              >
                保存快捷键设置
              </button>
            </section>

            <section className="tool-card hud-card">
              <small>全局 HUD</small>
              <h2>叠加层外观</h2>
              <p>
                保存后立即作用于已附着
                HUD。文字背景透明度只作用于毛玻璃底层，日志文字保持清晰。
              </p>
              <div className="form-grid">
                <label>
                  最大宽度（px）
                  <input
                    type="number"
                    min="180"
                    max="640"
                    value={hud.width}
                    onChange={(e) =>
                      setHud({ ...hud, width: Number(e.target.value) })
                    }
                  />
                </label>
                <label>
                  最大高度（px）
                  <input
                    type="number"
                    min="48"
                    max="300"
                    value={hud.height}
                    onChange={(e) =>
                      setHud({ ...hud, height: Number(e.target.value) })
                    }
                  />
                </label>
                <label>
                  字体大小（px）
                  <input
                    type="number"
                    min="10"
                    max="32"
                    value={hud.font_size}
                    onChange={(e) =>
                      setHud({ ...hud, font_size: Number(e.target.value) })
                    }
                  />
                </label>
                <label>
                  文字背景透明度（%）
                  <input
                    type="number"
                    min="5"
                    max="100"
                    value={hud.background_opacity}
                    onChange={(e) =>
                      setHud({
                        ...hud,
                        background_opacity: Number(e.target.value),
                      })
                    }
                  />
                </label>
                <label>
                  毛玻璃染色透明度（%）
                  <input
                    type="number"
                    min="0"
                    max="85"
                    value={hud.acrylic_opacity}
                    onChange={(e) =>
                      setHud({
                        ...hud,
                        acrylic_opacity: Number(e.target.value),
                      })
                    }
                  />
                </label>
              </div>
              <label>
                毛玻璃等级
                <select
                  value={hud.blur_strength}
                  onChange={(e) =>
                    setHud({ ...hud, blur_strength: Number(e.target.value) })
                  }
                >
                  <option value={0}>关闭</option>
                  <option value={1}>低</option>
                  <option value={2}>中</option>
                  <option value={3}>高</option>
                </select>
              </label>
              <button
                onClick={async () => {
                  try {
                    await api("/api/hud/settings", {
                      method: "PUT",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify(hud),
                    });
                    setNote("HUD 全局外观已应用。");
                  } catch {
                    setNote("HUD 设置保存失败。");
                  }
                }}
              >
                应用 HUD 设置
              </button>
            </section>
            <section className="tool-card">
              <small>OSD 白名单</small>
              <h2>显式目标登记</h2>
              <p>
                原生 DX 注入尚未实现；此处只保存你明确选择的进程与图形后端。
              </p>
              <label>
                进程名
                <input
                  value={osd.process_name}
                  onChange={(e) =>
                    setOsd({ ...osd, process_name: e.target.value })
                  }
                />
              </label>
              <label>
                图形后端
                <select
                  value={osd.backend}
                  onChange={(e) => setOsd({ ...osd, backend: e.target.value })}
                >
                  <option>d3d11</option>
                  <option>d3d12</option>
                  <option>opengl</option>
                  <option>vulkan</option>
                </select>
              </label>
              <button
                onClick={async () => {
                  try {
                    await api("/api/osd/targets", {
                      method: "PUT",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify(osd),
                    });
                    setNote("OSD 白名单已保存。");
                  } catch {
                    setNote("OSD 保存失败。");
                  }
                }}
              >
                保存白名单
              </button>
            </section>
          </div>
        )}

        {view === "日志" && (
          <div className="logs-layout">
            <div className="logs-toolbar">
              <div className="logs-filters">
                <div className="filter-group date-group">
                  <span>留档日期</span>
                  <select
                    value={logDate}
                    onChange={(e) => {
                      const newDate = e.target.value;
                      setLogDate(newDate);
                      void fetchLogs(newDate);
                    }}
                  >
                    <option value="today">🟢 实时运行日志 (今日)</option>
                    {logArchives.map((a) => (
                      <option key={a.date} value={a.date}>
                        📁 {a.date} ({(a.size_bytes / 1024).toFixed(1)} KB)
                      </option>
                    ))}
                  </select>
                </div>
                <div className="filter-group">
                  <span>分类来源</span>
                  <select value={logCategory} onChange={(e) => setLogCategory(e.target.value)}>
                    <option value="ALL">全部来源 (ALL)</option>
                    <option value="SYSTEM">系统核心 (SYSTEM)</option>
                    <option value="SCRIPT">脚本执行 (SCRIPT)</option>
                    <option value="TASK">任务流水线 (TASK)</option>
                    <option value="INPUT">输入交互 (INPUT)</option>
                    <option value="MCP">MCP 审计 (MCP)</option>
                    <option value="CAPTURE">画面捕获 (CAPTURE)</option>
                  </select>
                </div>
                <div className="filter-group">
                  <span>日志级别</span>
                  <select value={logLevel} onChange={(e) => setLogLevel(e.target.value)}>
                    <option value="ALL">全部级别 (ALL)</option>
                    <option value="INFO">INFO (信息)</option>
                    <option value="WARN">WARN (警告)</option>
                    <option value="ERROR">ERROR (错误)</option>
                    <option value="DEBUG">DEBUG (调试)</option>
                  </select>
                </div>
                <div className="filter-group search-group">
                  <span>关键字搜索</span>
                  <input
                    value={logSearch}
                    onChange={(e) => setLogSearch(e.target.value)}
                    placeholder="输入关键词过滤日志..."
                  />
                </div>
              </div>
              <div className="logs-actions">
                <label className="autoscroll-toggle">
                  <input
                    type="checkbox"
                    checked={autoScrollLogs}
                    onChange={(e) => setAutoScrollLogs(e.target.checked)}
                  />
                  <span>自动滚动</span>
                </label>
                <button
                  type="button"
                  className="secondary"
                  onClick={() => {
                    const text = logs
                      .filter((l) => !logSearch || l.message.toLowerCase().includes(logSearch.toLowerCase()))
                      .map((l) => `[${l.timestamp}] [${l.level}] [${l.category}] ${l.message}`)
                      .join("\n");
                    navigator.clipboard.writeText(text);
                    setNote("已将可见日志复制到剪贴板。");
                  }}
                >
                  复制日志
                </button>
                <button
                  type="button"
                  className="secondary export-btn"
                  title="下载并导出当前日期的完整日志文件"
                  onClick={() => {
                    const exportUrl = `/api/logs/export${logDate !== "today" ? `?date=${logDate}` : ""}`;
                    window.open(exportUrl, "_blank");
                    showToast("日志导出已开始下载", "info");
                  }}
                >
                  📥 导出日志
                </button>
                <button type="button" className="secondary" onClick={() => void fetchLogs()}>
                  刷新
                </button>
                <button type="button" className="secondary remove-btn" onClick={() => void clearLogs()}>
                  清空日志
                </button>
              </div>
            </div>

            {logDate !== "today" && (
              <div className="log-archive-banner">
                <span className="log-archive-icon">📜</span>
                <span className="log-archive-text">
                  正在查看历史归档日志（日期：<strong>{logDate}</strong>），实时监听已暂停。
                </span>
                <button
                  type="button"
                  className="log-archive-reset-btn"
                  onClick={() => {
                    setLogDate("today");
                    void fetchLogs("today");
                  }}
                >
                  切回实时日志
                </button>
              </div>
            )}
            <div className="logs-terminal" ref={logScrollRef}>
              {logs.filter((l) => !logSearch || l.message.toLowerCase().includes(logSearch.toLowerCase())).length ? (
                logs
                  .filter((l) => !logSearch || l.message.toLowerCase().includes(logSearch.toLowerCase()))
                  .map((entry) => (
                    <div className={`log-line level-${entry.level.toLowerCase()}`} key={entry.id}>
                      <span className="log-time">{entry.timestamp}</span>
                      <span className={`log-level-badge ${entry.level.toLowerCase()}`}>{entry.level}</span>
                      <span className="log-category-badge">{entry.category}</span>
                      <span className="log-message">
                        {entry.message}
                        {(() => {
                          const tmpl = extractTemplateImageFromLog(entry, assets);
                          if (!tmpl) return null;
                          return (
                            <span className="log-template-attachment">
                              <button
                                type="button"
                                className="log-template-thumb-btn"
                                title={`点击放大查看素材「${tmpl.name}」原图`}
                                onClick={() => setPreviewingImage(tmpl.url)}
                              >
                                <img
                                  src={tmpl.url}
                                  alt={tmpl.name}
                                  loading="lazy"
                                  onError={(e) => {
                                    (e.currentTarget as HTMLElement).style.display = "none";
                                  }}
                                />
                                <span>🖼️ 素材: {tmpl.name}</span>
                              </button>
                            </span>
                          );
                        })()}
                        {entry.detail?.error_screenshot && (
                          <span className="log-screenshot-attachment">
                            <button
                              type="button"
                              className="log-screenshot-thumb-btn"
                              title="点击放大查看故障现场画面"
                              onClick={() => setPreviewingImage(String(entry.detail?.error_screenshot))}
                            >
                              <img src={String(entry.detail?.error_screenshot)} alt="故障现场缩略图" />
                              <span>📸 查看现场截图</span>
                            </button>
                          </span>
                        )}
                      </span>
                    </div>
                  ))
              ) : (
                <div className="logs-empty">
                  <b>控制台就绪</b>
                  <span>暂无符合条件的日志。执行脚本、任务或进行系统操作时，日志将实时在此输出。</span>
                </div>
              )}
            </div>
          </div>
        )}

        {assetPickerStep !== null && (
          <div className="asset-picker-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setAssetPickerStep(null); }}>
            <section className="asset-picker" role="dialog" aria-modal="true" aria-labelledby="asset-picker-title">
              <header>
                <div><small>IMAGE RECOGNITION</small><h2 id="asset-picker-title">选择识别素材</h2></div>
                <button type="button" className="secondary" onClick={() => setAssetPickerStep(null)}>关闭</button>
              </header>
              <p>从素材库选择、本地上传、直接按 Ctrl+V 粘贴截图，或从当前游戏捕获画面中快速框选裁剪。</p>
              <div className="asset-picker-controls">
                {script.scope === "global" ? (
                  <select aria-label="选择素材游戏" value={assetGameId} onChange={(event) => void loadAssets(event.target.value)}>
                    {games.map((item) => <option value={item.id} key={item.id}>{item.name}</option>)}
                  </select>
                ) : <span>当前游戏：{games.find((item) => item.id === script.game_id)?.name || script.game_id}</span>}
                <button
                  type="button"
                  className="secondary upload-btn"
                  onClick={() => pickerFileInputRef.current?.click()}
                >
                  ＋ 上传图片
                </button>
                <input
                  type="file"
                  ref={pickerFileInputRef}
                  style={{ display: "none" }}
                  accept=".png,.jpg,.jpeg,.bmp,.webp,image/png,image/jpeg,image/bmp,image/webp"
                  onChange={(event) => {
                    const targetGid = script.scope === "game" ? script.game_id : assetGameId || games[0]?.id;
                    void uploadAssetAndSelect(event.target.files?.[0], targetGid, assetPickerStep);
                    event.currentTarget.value = "";
                  }}
                />
                <button
                  type="button"
                  className="secondary"
                  onClick={() => {
                    const targetGid = script.scope === "game" ? script.game_id : assetGameId || games[0]?.id;
                    void pasteFromClipboard(targetGid, assetPickerStep);
                  }}
                >
                  📋 粘贴截图
                </button>
                <button
                  type="button"
                  className="secondary"
                  onClick={() => {
                    const targetGid = script.scope === "game" ? script.game_id : assetGameId || games[0]?.id;
                    void openCaptureCrop(targetGid, assetPickerStep);
                  }}
                  disabled={!selected}
                  title={!selected ? "请先在【进程】页选择捕获窗口" : "从当前游戏画面框选裁剪"}
                >
                  ✂️ 捕获裁剪
                </button>
                <button type="button" className="secondary" onClick={() => void loadAssets(assetGameId)} disabled={assetLoading}>重新读取</button>
              </div>
              <div className="asset-picker-grid">
                {assetLoading ? <p className="asset-empty">正在读取素材…</p> : assets.length ? assets.map((asset) => (
                  <button type="button" className={script.steps[assetPickerStep]?.params.path === asset.path ? "asset-choice selected" : "asset-choice"} key={asset.path} onClick={() => chooseAsset(asset)}>
                    <img src={asset.url} alt="" />
                    <span>{asset.relative_path}</span>
                  </button>
                )) : <p className="asset-empty">素材目录暂无图片。可点击上方按钮上传、粘贴或从画面裁剪。</p>}
              </div>
            </section>
          </div>
        )}

        {cropModalOpen && (
          <div className="crop-modal-backdrop" role="presentation" onMouseDown={(e) => { if (e.target === e.currentTarget) setCropModalOpen(false); }}>
            <section className="crop-modal" role="dialog" aria-modal="true">
              <header>
                <div>
                  <small>CAPTURE CROP TOOL</small>
                  <h2>画面框选裁剪</h2>
                </div>
                <button type="button" className="secondary" onClick={() => setCropModalOpen(false)}>关闭</button>
              </header>
              <div className="crop-toolbar">
                <label className="crop-filename-label">
                  <span>保存文件名</span>
                  <input
                    value={cropFilename}
                    onChange={(e) => setCropFilename(e.target.value)}
                    placeholder="target_button.png"
                  />
                </label>
                <div className="crop-info">
                  {cropRect && cropRect.w > 4 && cropRect.h > 4 ? (
                    <span>已选区域: <b>{Math.round(cropRect.w)} × {Math.round(cropRect.h)}</b> px</span>
                  ) : (
                    <span>按住鼠标左键在下方画面中拖拽框选识别目标</span>
                  )}
                </div>
                <div className="crop-actions">
                  <button
                    type="button"
                    className="primary"
                    disabled={!cropRect || cropRect.w < 6 || cropRect.h < 6}
                    onClick={() => void confirmCropAndUpload()}
                  >
                    确认裁剪并使用
                  </button>
                </div>
              </div>
              <div
                className="crop-canvas-wrapper"
                onMouseDown={(e) => {
                  const rect = e.currentTarget.getBoundingClientRect();
                  const startX = e.clientX - rect.left;
                  const startY = e.clientY - rect.top;
                  setCropDragStart({ x: startX, y: startY });
                  setCropRect({ x: startX, y: startY, w: 0, h: 0 });
                }}
                onMouseMove={(e) => {
                  if (!cropDragStart) return;
                  const rect = e.currentTarget.getBoundingClientRect();
                  const curX = Math.max(0, Math.min(rect.width, e.clientX - rect.left));
                  const curY = Math.max(0, Math.min(rect.height, e.clientY - rect.top));
                  const x = Math.min(cropDragStart.x, curX);
                  const y = Math.min(cropDragStart.y, curY);
                  const w = Math.abs(curX - cropDragStart.x);
                  const h = Math.abs(curY - cropDragStart.y);
                  setCropRect({ x, y, w, h });
                }}
                onMouseUp={() => {
                  setCropDragStart(null);
                }}
              >
                <img
                  ref={cropImageRef}
                  src={cropImageUrl}
                  alt="捕获画面"
                  draggable={false}
                />
                {cropRect && cropRect.w > 0 && cropRect.h > 0 && (
                  <div
                    className="crop-selection-box"
                    style={{
                      left: `${cropRect.x}px`,
                      top: `${cropRect.y}px`,
                      width: `${cropRect.w}px`,
                      height: `${cropRect.h}px`,
                    }}
                  >
                    <span className="crop-size-tag">{Math.round(cropRect.w)}×{Math.round(cropRect.h)}</span>
                  </div>
                )}
              </div>
            </section>
          </div>
        )}
        {runRequest && (
          <RunDialog
            key={`${runRequest.kind}-${runRequest.id}`}
            request={runRequest}
            assistReady={execStatus.assist !== undefined}
            quietEnabled={execStatus.quiet ? execStatus.quiet.enabled : null}
            onStart={(values, options) => void startRunnable(runRequest.kind, runRequest.id, runRequest.name, values, options)}
            onCancel={() => setRunRequest(null)}
          />
        )}
      {showErrorModal && (
          <div className="error-modal-backdrop" role="presentation" onMouseDown={(e) => { if (e.target === e.currentTarget) setShowErrorModal(false); }}>
            <section className="error-modal" role="dialog" aria-modal="true">
              <header className="error-modal-header">
                <div className="error-modal-title">
                  <span className="error-badge-icon">✕</span>
                  <div>
                    <small>EXECUTION INTERRUPTED</small>
                    <h2>自动化执行失败并中断</h2>
                  </div>
                </div>
                <button type="button" className="secondary" onClick={() => setShowErrorModal(false)}>关闭</button>
              </header>
              <div className="error-modal-body">
                <div className="error-target-card">
                  <div className="error-target-item">
                    <span>目标名称</span>
                    <b>{execStatus.runner_type === "task" ? "任务流水线" : "功能脚本"}「{execStatus.target_name}」</b>
                  </div>
                  {execStatus.failed_step_index && (
                    <div className="error-target-item">
                      <span>失败步骤</span>
                      <code>步骤 [{String(execStatus.failed_step_index).padStart(2, "0")}] {execStatus.failed_step_expr}</code>
                    </div>
                  )}
                </div>

                <div className="error-message-box">
                  <div className="error-message-label">失败原因详情</div>
                  <div className="error-message-text">
                    {execStatus.error_message || "执行遇到未捕获的错误。"}
                    {execStatus.stuck_at && `\n停在：${execStatus.stuck_at.screen}`}
                  </div>
                </div>

                {execStatus.error_screenshot && (
                  <div className="error-screenshot-box">
                    <div className="error-screenshot-header">
                      <span>📸 故障发生时的现场画面</span>
                      <small>点击查看大图</small>
                    </div>
                    <div
                      className="error-screenshot-preview"
                      role="button"
                      tabIndex={0}
                      title="点击全屏放大查看现场截图"
                      onClick={() => setPreviewingImage(execStatus.error_screenshot || null)}
                    >
                      <img src={execStatus.error_screenshot} alt="执行故障现场截图" />
                      <div className="error-screenshot-overlay-hint">🔍 点击放大查看全图</div>
                    </div>
                  </div>
                )}

                <div className="error-troubleshoot-box">
                  <b>💡 排查与处理建议：</b>
                  <ul>
                    <li>如果提示<b>“等待窗口超时”</b>：请确认游戏进程是否已被启动并拥有前台窗口。</li>
                    <li>如果游戏以<b>管理员权限运行</b>：请以管理员身份启动命令行重新执行 <code>start_webui.bat</code>。</li>
                    <li>如果提示<b>“可执行文件不存在”</b>：请在【游戏】页面检查启动路径是否准确。</li>
                  </ul>
                </div>
              </div>
              <footer className="error-modal-footer">
                <button
                  type="button"
                  className="primary"
                  onClick={() => {
                    setShowErrorModal(false);
                    switchView("日志");
                  }}
                >
                  查看完整日志
                </button>
                <button type="button" className="secondary" onClick={() => setShowErrorModal(false)}>
                  我知道了
                </button>
              </footer>
            </section>
          </div>
        )}
        {activePrompt && !promptModalMinimized && (
          <div className="agent-prompt-backdrop" role="presentation">
            <section className="agent-prompt-modal" role="dialog" aria-modal="true" aria-label={activePrompt.title}>
              <header className="agent-prompt-header">
                <div className="agent-prompt-title">
                  <span className="agent-prompt-icon">💬</span>
                  <div>
                    <small>
                      AGENT QUESTION · {activePrompt.multi_select ? "多选" : "单选"}
                      {activePrompt.game_id ? ` · ${games.find((g) => g.id === activePrompt.game_id)?.name || activePrompt.game_id}` : ""}
                      {pendingPrompts.length > 1 ? ` · 队列 1/${pendingPrompts.length}` : ""}
                    </small>
                    <h2>{activePrompt.title}</h2>
                  </div>
                </div>
                <div className="agent-prompt-header-right">
                  <span className="agent-prompt-countdown">⏳ {Math.ceil(activePrompt.remaining_seconds)}s</span>
                  <button type="button" className="secondary" onClick={() => setPromptModalMinimized(true)}>
                    收起
                  </button>
                </div>
              </header>

              <div className="agent-prompt-body">
                <div className="agent-prompt-question">{activePrompt.question}</div>
                {activePrompt.context && (
                  <div className="agent-prompt-context">{activePrompt.context}</div>
                )}

                {activePrompt.options.length > 0 && (
                  <div className="agent-prompt-options">
                    {activePrompt.options.map((opt) => {
                      const picked = promptSelected.includes(opt);
                      const isRecommended = Boolean(activePrompt.default_option && activePrompt.default_option === opt);
                      return (
                        <button
                          key={opt}
                          type="button"
                          className={`agent-prompt-option ${picked ? "selected" : ""}`}
                          onClick={() => togglePromptOption(opt)}
                          disabled={promptSubmitting}
                        >
                          <span className="agent-prompt-check">
                            {activePrompt.multi_select ? (picked ? "☑" : "☐") : (picked ? "●" : "○")}
                          </span>
                          <span className="agent-prompt-option-label">{opt}</span>
                          {isRecommended && <span className="agent-prompt-default-tag">建议默认</span>}
                        </button>
                      );
                    })}
                  </div>
                )}

                {activePrompt.allow_custom && (
                  <div className="agent-prompt-custom">
                    <label htmlFor="agent-prompt-custom-input">
                      {activePrompt.options.length > 0 ? "补充说明 / 自定义回复（可选）" : "请输入您的回复"}
                    </label>
                    <textarea
                      id="agent-prompt-custom-input"
                      rows={2}
                      value={promptCustomText}
                      onChange={(e) => {
                        setPromptError("");
                        setPromptCustomText(e.target.value);
                      }}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
                          e.preventDefault();
                          void submitAgentPromptResponse();
                        }
                      }}
                      placeholder={
                        activePrompt.default_option
                          ? `可输入具体指示（默认建议：${activePrompt.default_option}），Ctrl+Enter 提交`
                          : "可输入具体材料、保留体力上限等要求，Ctrl+Enter 提交"
                      }
                      disabled={promptSubmitting}
                    />
                  </div>
                )}

                {promptError && <div className="agent-prompt-error">{promptError}</div>}
              </div>

              <footer className="agent-prompt-footer">
                <button
                  type="button"
                  className="secondary"
                  onClick={() => void cancelAgentPrompt()}
                  disabled={promptSubmitting}
                >
                  跳过 / 取消
                </button>
                <button
                  type="button"
                  className="primary"
                  onClick={() => void submitAgentPromptResponse()}
                  disabled={promptSubmitting}
                >
                  {promptSubmitting ? "提交中..." : "确认并回复 Agent"}
                </button>
              </footer>
            </section>
          </div>
        )}

        {/* 框选矩形视觉元素 */}
        {isMarqueeSelecting && marqueeBox && (
          <div
            className="marquee-selection-box"
            style={{
              left: `${marqueeBox.left}px`,
              top: `${marqueeBox.top}px`,
              width: `${marqueeBox.width}px`,
              height: `${marqueeBox.height}px`,
            }}
          />
        )}

        {/* 动作卡片右键悬浮上下文菜单 */}
        {stepContextMenu && stepContextMenu.visible && (
          <div
            className="step-context-menu"
            style={{ left: `${stepContextMenu.x}px`, top: `${stepContextMenu.y}px` }}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="context-menu-header">
              <span>动作操作 ({selectedStepIds.length} 项)</span>
            </div>
            <button
              type="button"
              className="context-menu-item run-item"
              onClick={() => void runSelectedSteps()}
            >
              <span className="menu-icon">▶️</span>
              <span className="menu-text">执行所选动作</span>
              <kbd className="menu-kbd">Run</kbd>
            </button>
            <div className="context-menu-divider" />
            <button
              type="button"
              className="context-menu-item"
              onClick={copySelectedSteps}
            >
              <span className="menu-icon">📋</span>
              <span className="menu-text">复制所选</span>
              <kbd className="menu-kbd">Ctrl+C</kbd>
            </button>
            <button
              type="button"
              className="context-menu-item"
              onClick={() => void pasteSteps(stepContextMenu.targetIndex)}
            >
              <span className="menu-icon">📥</span>
              <span className="menu-text">粘贴到此下方</span>
              <kbd className="menu-kbd">Ctrl+V</kbd>
            </button>
            <button
              type="button"
              className="context-menu-item"
              onClick={() => duplicateSelectedSteps(stepContextMenu.targetIndex)}
            >
              <span className="menu-icon">📑</span>
              <span className="menu-text">快速克隆</span>
              <kbd className="menu-kbd">Ctrl+D</kbd>
            </button>
            <div className="context-menu-divider" />
            <button
              type="button"
              className="context-menu-item"
              onClick={() => moveSelectedSteps(-1)}
            >
              <span className="menu-icon">⬆️</span>
              <span className="menu-text">整体上移</span>
            </button>
            <button
              type="button"
              className="context-menu-item"
              onClick={() => moveSelectedSteps(1)}
            >
              <span className="menu-icon">⬇️</span>
              <span className="menu-text">整体下移</span>
            </button>
            <div className="context-menu-divider" />
            <button
              type="button"
              className="context-menu-item delete-item"
              onClick={deleteSelectedSteps}
            >
              <span className="menu-icon">🗑️</span>
              <span className="menu-text">删除所选</span>
              <kbd className="menu-kbd">Del</kbd>
            </button>
            <div className="context-menu-divider" />
            <button
              type="button"
              className="context-menu-item"
              onClick={selectAllSteps}
            >
              <span className="menu-icon">✨</span>
              <span className="menu-text">全选所有步骤</span>
              <kbd className="menu-kbd">Ctrl+A</kbd>
            </button>
          </div>
        )}

        {previewingImage && (
          <div
            className="image-viewer-backdrop"
            role="presentation"
            onMouseDown={(e) => {
              if (e.target === e.currentTarget) setPreviewingImage(null);
            }}
          >
            <section className="image-viewer-modal" role="dialog" aria-modal="true">
              <header className="image-viewer-header">
                <div>
                  <small>FAILURE SNAPSHOT</small>
                  <h2>故障发生时的现场画面捕获</h2>
                </div>
                <button type="button" className="secondary" onClick={() => setPreviewingImage(null)}>
                  关闭
                </button>
              </header>
              <div className="image-viewer-body">
                <img src={normalizeImageUrl(previewingImage)} alt="故障现场全屏截图" />
              </div>
              <footer className="image-viewer-footer">
                <a
                  href={normalizeImageUrl(previewingImage)}
                  download={`gamesight_error_${Date.now()}.jpg`}
                  className="image-download-link"
                >
                  ⬇️ 下载现场原图
                </a>
                <button type="button" className="primary" onClick={() => setPreviewingImage(null)}>
                  我知道了
                </button>
              </footer>
            </section>
          </div>
        )}

        {templateTestResult && (
          <div className="test-modal-backdrop" role="presentation" onMouseDown={(e) => { if (e.target === e.currentTarget) setTemplateTestResult(null); }}>
            <section className="test-modal" role="dialog" aria-modal="true">
              <header className="test-modal-header">
                <div>
                  <small>TEMPLATE MATCH TEST</small>
                  <h2>图像识别即时测试结果</h2>
                </div>
                <button type="button" className="secondary" onClick={() => setTemplateTestResult(null)}>关闭</button>
              </header>
              <div className="test-modal-body">
                <div className="test-stat-row">
                  <div className={`test-stat-badge ${templateTestResult.matched ? "success" : "failed"}`}>
                    {templateTestResult.matched ? "✅ 匹配成功" : "⚠️ 未达阈值"}
                  </div>
                  <div className="test-stat-info">
                    <span>当前最高相似度: <b>{(templateTestResult.score * 100).toFixed(2)}%</b></span>
                    <small>（设定阈值: {(templateTestResult.threshold * 100).toFixed(0)}%）</small>
                  </div>
                  {templateTestResult.target_point && (
                    <div className="test-point-info">
                      <span>联动目标点: <code>({templateTestResult.target_point.x}, {templateTestResult.target_point.y})</code></span>
                    </div>
                  )}
                </div>

                <div className="test-image-preview-wrapper">
                  <img src={templateTestResult.preview_data_url} alt="测试识别标注画面" />
                </div>
              </div>
              <footer className="test-modal-footer">
                <button type="button" className="primary" onClick={() => setTemplateTestResult(null)}>
                  确定
                </button>
              </footer>
            </section>
          </div>
        )}
      </section>
      {/* 页面内可拖拽悬浮预览小窗（类视频画中画） */}
      {previewFloating && selected && (
        <aside
          className={`preview-pip size-${previewSize} ${previewMinimized ? "minimized" : ""}`}
          style={
            previewPos
              ? { left: `${previewPos.x}px`, top: `${previewPos.y}px`, right: "auto", bottom: "auto" }
              : undefined
          }
        >
          <div
            className="preview-pip-header"
            onPointerDown={startPipDrag}
            onPointerMove={movePipDrag}
            onPointerUp={endPipDrag}
            onPointerCancel={endPipDrag}
            title="按住拖动小窗位置"
          >
            <span className="preview-pip-title">
              <i>●</i> {selected.label || selected.process_name || "实时预览"}
            </span>
            <div className="preview-pip-actions">
              {!previewMinimized && (
                <>
                  <button
                    type="button"
                    className={previewSize === "sm" ? "active" : ""}
                    title="小尺寸 (300px)"
                    onClick={() => setPreviewSize("sm")}
                  >
                    S
                  </button>
                  <button
                    type="button"
                    className={previewSize === "md" ? "active" : ""}
                    title="中尺寸 (420px)"
                    onClick={() => setPreviewSize("md")}
                  >
                    M
                  </button>
                  <button
                    type="button"
                    className={previewSize === "lg" ? "active" : ""}
                    title="大尺寸 (560px)"
                    onClick={() => setPreviewSize("lg")}
                  >
                    L
                  </button>
                  <button type="button" title="刷新帧" onClick={() => refreshPreviewFrame()}>
                    ↻
                  </button>
                </>
              )}
              <button
                type="button"
                title={previewMinimized ? "展开小窗" : "折叠最小化"}
                onClick={() => setPreviewMinimized((v) => !v)}
              >
                {previewMinimized ? "□" : "—"}
              </button>
              <button
                type="button"
                title="关闭小窗"
                onClick={() => {
                  setPreviewFloating(false);
                  setPreviewMinimized(false);
                }}
              >
                ×
              </button>
            </div>
          </div>
          {!previewMinimized && (
            <div className="preview-pip-body">
              <img src={preview || "/api/capture/preview"} alt="悬浮实时预览" draggable={false} />
            </div>
          )}
        </aside>
      )}
      {execStatus.assist && (
        <AssistCard
          key={execStatus.assist.id}
          assist={execStatus.assist}
          runName={execStatus.target_name}
          onEnlarge={setPreviewingImage}
          onWatch={() => switchView("预览")}
        />
      )}
      {/* 全局浮动轻量 Toast 通知气泡 */}
      <div className="toast-container" aria-live="polite" aria-atomic="true">
        {toasts.map((t) => (
          <div key={t.id} className={`toast-item ${t.type}`} role="alert">
            <span className="toast-icon" aria-hidden="true">
              {t.type === "success" && "✓"}
              {t.type === "error" && "✕"}
              {t.type === "warn" && "!"}
              {t.type === "info" && "ℹ"}
            </span>
            <div className="toast-text">
              <strong>{t.title}</strong>
              {t.description && <span>{t.description}</span>}
            </div>
            <button
              type="button"
              className="toast-close"
              aria-label="关闭通知"
              onClick={() => setToasts((prev) => prev.filter((item) => item.id !== t.id))}
            >
              ✕
            </button>
          </div>
        ))}
      </div>
    </main>
  );
}
