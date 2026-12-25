export type RunOutcome = "running" | "succeeded" | "partial" | "failed" | "cancelled";

export type RunMetric = { key: string; label: string; value: string | number | boolean | null; unit?: string; group?: string };
export type RunStamina = {
  before?: number | null;
  after?: number | null;
  spent?: number | null;
  limit?: number | null;
  name?: string | null;
};
export type RunSummary = {
  run_id: string;
  target_type: "script" | "task";
  target_id: string;
  target_name: string;
  game_id: string;
  game_name: string;
  trigger: string;
  started_at: number;
  finished_at?: number | null;
  duration_seconds?: number | null;
  outcome: RunOutcome;
  outcome_reason?: string | null;
  metrics?: RunMetric[] | null;
  stamina?: RunStamina | null;
  summary?: string | null;
  script_count?: number;
  assist_count?: number;
  recoveries?: RunRecovery[] | null;
};
export type RunScript = {
  script_id: string;
  name: string;
  status: "succeeded" | "skipped" | "failed" | "cancelled";
  duration_seconds?: number | null;
  reason?: string | null;
};
export type RunAssist = {
  id: string;
  reason?: string | null;
  step?: string | null;
  opened_at?: number | null;
  closed_at?: number | null;
  resolution?: string | null;
  by?: string | null;
  note?: string | null;
  /** result 是 ok 或没做成的原因 */
  actions?: { kind: string; detail?: string | null; at?: number | null; note?: string | null; result?: string | null }[] | null;
};
/** 任务跑到一半游戏断了，自动重新登录接着跑的一次 */
export type RunRecovery = { at?: number | null; kind?: string | null; reason?: string | null; script_id?: string; script_name?: string | null };
export type RunReport = RunSummary & {
  scripts?: RunScript[] | null;
  waits?: { user_seconds?: number | null; assist_seconds?: number | null; paused_seconds?: number | null } | null;
  assists?: RunAssist[] | null;
  issues?: { level: string; message: string }[] | null;
};
export type RunStats = {
  runs: number;
  succeeded: number;
  partial: number;
  failed: number;
  cancelled: number;
  total_seconds?: number | null;
  stamina_spent?: number | null;
  by_target?: { target_id: string; target_name: string; runs: number; succeeded: number; avg_seconds?: number | null }[];
};

export const NOT_READ = "没读到";

const isNumber = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);

export const durationText = (seconds: number | null | undefined): string => {
  if (!isNumber(seconds) || seconds < 0) return NOT_READ;
  if (seconds < 60) return `${seconds < 10 ? Math.round(seconds * 10) / 10 : Math.round(seconds)} 秒`;
  const total = Math.round(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const rest = total % 60;
  if (hours) return minutes ? `${hours} 小时 ${minutes} 分` : `${hours} 小时`;
  return rest ? `${minutes} 分 ${rest} 秒` : `${minutes} 分钟`;
};

export const numberText = (value: number | null | undefined, unit = ""): string =>
  isNumber(value) ? `${value.toLocaleString("zh-CN")}${unit ? ` ${unit}` : ""}` : NOT_READ;

export const metricText = (metric: RunMetric): string => {
  const { value, unit } = metric;
  if (value === null || value === undefined || value === "") return NOT_READ;
  const text = typeof value === "boolean" ? (value ? "是" : "否") : isNumber(value) ? value.toLocaleString("zh-CN") : String(value);
  return unit ? `${text} ${unit}` : text;
};

export const groupMetrics = (metrics: RunMetric[] | null | undefined): { group: string; items: RunMetric[] }[] => {
  const groups = new Map<string, RunMetric[]>();
  for (const metric of metrics ?? []) {
    const group = metric.group || "";
    groups.set(group, [...(groups.get(group) ?? []), metric]);
  }
  return [...groups].map(([group, items]) => ({ group, items }));
};

/** 今天只写时间，今年写月日，更早带上年份。 */
export const timeText = (seconds: number | null | undefined, now = new Date()): string => {
  if (!isNumber(seconds) || seconds <= 0) return "时间未知";
  const at = new Date(seconds * 1000);
  const clock = `${String(at.getHours()).padStart(2, "0")}:${String(at.getMinutes()).padStart(2, "0")}`;
  const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  if (at.getTime() >= midnight && at.getTime() < midnight + 86_400_000) return `今天 ${clock}`;
  if (at.getTime() >= midnight - 86_400_000 && at.getTime() < midnight) return `昨天 ${clock}`;
  const day = `${at.getMonth() + 1} 月 ${at.getDate()} 日 ${clock}`;
  return at.getFullYear() === now.getFullYear() ? day : `${at.getFullYear()} 年 ${day}`;
};

export type Tone = "good" | "warn" | "bad" | "idle" | "busy";
const OUTCOMES: Record<RunOutcome, { text: string; tone: Tone }> = {
  running: { text: "运行中", tone: "busy" },
  succeeded: { text: "完成", tone: "good" },
  partial: { text: "部分完成", tone: "warn" },
  failed: { text: "失败", tone: "bad" },
  cancelled: { text: "已中止", tone: "idle" },
};
/** 中途退出的运行由后端补记为失败，所以「运行中」就是真的还在跑（可能在另一个进程里）。 */
export const outcomeOf = (run: Pick<RunSummary, "outcome">): { text: string; tone: Tone } =>
  OUTCOMES[run.outcome] ?? { text: "结果未知", tone: "idle" };

/** 是不是本服务正在跑的那一次；是才有步骤进度可看。 */
export const isLiveRun = (run: Pick<RunSummary, "outcome" | "run_id">, status: { is_running: boolean; run_id?: string }): boolean =>
  run.outcome === "running" && status.is_running && status.run_id === run.run_id;

export const SCRIPT_STATUS: Record<RunScript["status"], { text: string; tone: Tone }> = {
  succeeded: { text: "完成", tone: "good" },
  skipped: { text: "跳过", tone: "warn" },
  failed: { text: "失败", tone: "bad" },
  cancelled: { text: "已中止", tone: "idle" },
};

export const triggerText = (trigger: string): string =>
  ({ web: "网页启动", mcp: "助手启动", schedule: "定时启动" })[trigger] ?? "启动方式未知";

export const RESOLUTIONS = [
  { id: "retry", label: "重试这一步", hint: "画面已经恢复，让脚本再试一次" },
  { id: "continue", label: "我弄好了，走下一步", hint: "这一步你已经在游戏里做完了" },
  { id: "skip_script", label: "跳过这个脚本", hint: "放弃这个脚本，任务继续跑后面的" },
  { id: "abort", label: "中止运行", hint: "整个停下来" },
] as const;
export type Resolution = (typeof RESOLUTIONS)[number]["id"];

export const resolutionText = (assist: Pick<RunAssist, "by" | "resolution">): string => {
  const who = assist.by === "agent" ? "助手" : assist.by === "user" ? "你" : "";
  const done: Record<string, string> = {
    retry: "重试了这一步",
    continue: "处理好后走了下一步",
    skip_script: "跳过了这个脚本",
    abort: "中止了运行",
  };
  if (assist.resolution === "interrupted") return "GameSight 中途退出，没有处理完";
  if (assist.resolution === "stopped") return "运行被停止，没有处理";
  if (assist.by === "timeout" || assist.resolution === "timeout") return "没人处理，超时后按原来的失败设置继续";
  if (!assist.resolution) return "没有处理结果";
  return `${who}${done[assist.resolution] ?? assist.resolution}`;
};

/** 列表里的一行补充：中途跳过、求助这些只看结果看不出来。 */
export const assistCountText = (run: RunSummary): string =>
  [run.assist_count ? `求助 ${run.assist_count} 次` : "", run.recoveries?.length ? `自动恢复 ${run.recoveries.length} 次` : ""]
    .filter(Boolean)
    .join(" · ");

/** 汇总一句话；有些数据没有就不提，不补 0。 */
export const statsText = (stats: RunStats): string[] => {
  const parts = [`${stats.runs} 次运行，${stats.succeeded} 次完成`];
  if (stats.partial) parts.push(`${stats.partial} 次部分完成`);
  if (stats.failed) parts.push(`${stats.failed} 次失败`);
  if (stats.cancelled) parts.push(`${stats.cancelled} 次中止`);
  return parts;
};

export const countdownText = (seconds: number): string => {
  const left = Math.max(0, Math.ceil(seconds));
  return `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
};

export const mergeRuns = (current: RunSummary[], incoming: RunSummary[]): RunSummary[] => {
  const byId = new Map(current.map((run) => [run.run_id, run]));
  for (const run of incoming) byId.set(run.run_id, run);
  return [...byId.values()].sort((a, b) => b.started_at - a.started_at);
};
