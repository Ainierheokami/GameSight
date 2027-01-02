import { useEffect, useMemo, useRef, useState } from "react";
import type { ExecutionStatus, GameProcessEntry } from "./App";
import { isAbort, loadFailure, request, type Loaded } from "./http";
import { commonRunnables, scriptGroup, type LinkedGame, type LinkedScript, type LinkedTask, type Links } from "./relationGraph";
import { NOT_READ, durationText, numberText, outcomeOf, statsText, timeText, type RunStats, type RunSummary } from "./runs";
import "./Overview.css";

type OverviewGame = LinkedGame & { launch_path?: string };
type Stamina = {
  game_id: string;
  stamina_name: string;
  max_stamina: number;
  estimated_stamina: number;
  seconds_to_full: number;
  last_calibrated_at: number;
  overflow_name?: string;
  overflow_max?: number;
  estimated_overflow?: number;
  overflow_known?: boolean;
  last_synced_at?: number;
  selected_target_id: string;
  target_options: { id: string; label: string; script_id: string }[];
  schedule_enabled: boolean;
  schedule_mode: "stamina_threshold" | "daily_time" | "hybrid";
  trigger_stamina: number;
  daily_time: string;
};
type History = { latest: Loaded<RunSummary | null>; stats: Loaded<RunStats> };

const LOADING: History = { latest: { state: "loading" }, stats: { state: "loading" } };

/** 每个游戏最近一次结果和近 7 天的数据；refreshKey 变了就重新取。 */
function useHistory(gameIds: string[], refreshKey: unknown): Record<string, History> {
  const [history, setHistory] = useState<Record<string, History>>({});
  const ids = gameIds.join("\n");
  useEffect(() => {
    const abort = new AbortController();
    const put = (id: string, patch: Partial<History>) => setHistory((old) => ({ ...old, [id]: { ...(old[id] ?? LOADING), ...patch } }));
    for (const id of ids ? ids.split("\n") : []) {
      const game = encodeURIComponent(id);
      request<{ runs: RunSummary[] }>(`/api/runs?game_id=${game}&limit=1`, { signal: abort.signal }).then(
        (body) => put(id, { latest: { state: "ready", data: body.runs[0] ?? null } }),
        (error) => isAbort(error) || put(id, { latest: loadFailure(error) })
      );
      request<RunStats>(`/api/runs/stats?game_id=${game}&days=7`, { signal: abort.signal }).then(
        (data) => put(id, { stats: { state: "ready", data } }),
        (error) => isAbort(error) || put(id, { stats: loadFailure(error) })
      );
    }
    return () => abort.abort();
  }, [ids, refreshKey]);
  return history;
}

const scheduleText = (stamina: Stamina): string => {
  if (!stamina.schedule_enabled) return "没开定时";
  if (stamina.schedule_mode === "daily_time") return `每天 ${stamina.daily_time} 自动清`;
  if (stamina.schedule_mode === "stamina_threshold") return `满 ${stamina.trigger_stamina} 自动清`;
  return `满 ${stamina.trigger_stamina} 或每天 ${stamina.daily_time} 自动清`;
};

const readiness = (
  game: OverviewGame,
  process: GameProcessEntry | undefined,
  processesReady: boolean
): { tone: "good" | "bad" | "warn" | "idle"; text: string; fix: boolean } => {
  if (process?.running) return { tone: "good", text: process.on_virtual_display ? "游戏开着，在虚拟屏" : "游戏开着", fix: false };
  if (process?.remote_only) return { tone: "idle", text: "只在远程电脑上玩，连上后运行", fix: false };
  if (process?.installed === false) return { tone: "bad", text: "找不到游戏程序，检查程序路径", fix: true };
  if (!game.launch_path && !game.launch_script) return { tone: "warn", text: "没填程序路径，要先手动打开游戏", fix: true };
  if (!processesReady) return { tone: "idle", text: "正在查看游戏开没开", fix: false };
  return { tone: "idle", text: "游戏没开，可以启动", fix: false };
};

function StructureMap({
  games,
  tasks,
  scripts,
  links,
  onOpen,
}: {
  games: LinkedGame[];
  tasks: LinkedTask[];
  scripts: LinkedScript[];
  links: Links;
  onOpen: (view: "游戏" | "任务" | "脚本") => void;
}) {
  const helpers = scripts.filter((script) => ["auto", "helper"].includes(scriptGroup(links.scripts.get(script.id)))).length;
  const parts = [
    { view: "游戏" as const, count: games.length, text: "要管的程序" },
    { view: "任务" as const, count: tasks.length, text: "按顺序跑几个脚本" },
    { view: "脚本" as const, count: scripts.length - helpers, text: helpers ? `各做一件事，另有 ${helpers} 个辅助` : "各做一件事" },
  ];
  return (
    <section className="structure-map" aria-label="内容是怎么组织的">
      {parts.map((part) => (
        <button type="button" key={part.view} onClick={() => onOpen(part.view)}>
          <b>{part.view} <span>{part.count}</span></b>
          <small>{part.text}</small>
        </button>
      ))}
      <div>
        <b>步骤</b>
        <small>点击、按键、找字，靠画面和素材认路</small>
      </div>
    </section>
  );
}

export default function Overview({
  loadState,
  games,
  tasks,
  scripts,
  links,
  processes,
  stamina,
  execStatus,
  busyGameId,
  staminaBusy,
  onReload,
  onOpen,
  onOpenGame,
  onOpenRuns,
  onRun,
  onLaunch,
  onTerminate,
  onStaminaTarget,
  onClearStamina,
}: {
  loadState: "loading" | "ready" | "failed";
  games: OverviewGame[];
  tasks: LinkedTask[];
  scripts: LinkedScript[];
  links: Links;
  processes: GameProcessEntry[];
  stamina: Stamina[];
  execStatus: ExecutionStatus;
  busyGameId: string;
  staminaBusy: boolean;
  onReload: () => void;
  onOpen: (view: "游戏" | "任务" | "脚本") => void;
  onOpenGame: (gameId: string, tab: "basic" | "stamina") => void;
  onOpenRuns: (gameId: string, runId?: string) => void;
  onRun: (kind: "tasks" | "scripts", id: string, name: string, askOptions: boolean) => void;
  onLaunch: (gameId: string, name: string) => void;
  onTerminate: (gameId: string, name: string) => void;
  onStaminaTarget: (gameId: string, targetId: string) => void;
  onClearStamina: (gameId: string) => void;
}) {
  const running = execStatus.is_running;
  // 一次运行结束后报告才写完，等一下再取
  const [finished, setFinished] = useState(0);
  const wasRunning = useRef(running);
  useEffect(() => {
    if (wasRunning.current === running) return;
    wasRunning.current = running;
    const timer = window.setTimeout(() => setFinished((old) => old + 1), 1500);
    return () => window.clearTimeout(timer);
  }, [running]);
  const gameIds = useMemo(() => games.map((game) => game.id), [games]);
  const history = useHistory(gameIds, finished);
  const outdated = games.length > 0 && games.every((game) => history[game.id]?.latest.state === "outdated");
  const sharedTasks = tasks.filter((task) => task.scope === "global" && task.enabled && task.scripts.length);

  if (loadState === "loading" && !games.length) return <p className="overview-message" role="status">正在读取游戏和任务…</p>;
  if (loadState === "failed" && !games.length) {
    return (
      <div className="overview-message" role="alert">
        <p>没读到游戏和任务，GameSight 服务可能没在运行。</p>
        <button type="button" onClick={onReload}>重新读取</button>
      </div>
    );
  }

  const runButtons = (items: { kind: "tasks" | "scripts"; id: string; name: string }[]) =>
    items.map((item) => {
      const current = running && execStatus.target_id === item.id;
      return (
        <li key={`${item.kind}-${item.id}`}>
          <span>
            {item.name}
            <small>{item.kind === "tasks" ? "任务" : "脚本"}</small>
          </span>
          <button
            type="button"
            className="secondary"
            aria-label={`运行选项：${item.name}`}
            disabled={running}
            onClick={() => onRun(item.kind, item.id, item.name, true)}
          >
            选项…
          </button>
          <button
            type="button"
            aria-label={`运行${item.name}`}
            disabled={running}
            title={running && !current ? `「${execStatus.target_name}」还在跑，跑完再启动` : undefined}
            onClick={() => onRun(item.kind, item.id, item.name, false)}
          >
            {current ? "运行中" : "运行"}
          </button>
        </li>
      );
    });

  return (
    <>
      {loadState === "failed" && <p className="overview-warning" role="alert">服务暂时没有响应，下面是之前读到的内容。</p>}
      <StructureMap games={games} tasks={tasks} scripts={scripts} links={links} onOpen={onOpen} />
      {outdated && <p className="overview-warning">后端还没更新，看不到运行结果和统计。更新 GameSight 并重启服务后就有了。</p>}
      {!games.length && (
        <div className="overview-message">
          <p>还没有游戏。先添加一个，填上程序路径，再给它做脚本和任务。</p>
          <button type="button" onClick={() => onOpen("游戏")}>去添加游戏</button>
        </div>
      )}
      <div className="game-cards">
        {games.map((game) => {
          const process = processes.find((item) => item.game_id === game.id);
          const ready = readiness(game, process, processes.length > 0);
          const own = stamina.find((item) => item.game_id === game.id);
          const known = own && (own.last_calibrated_at > 0 || (own.last_synced_at ?? 0) > 0);
          const { latest, stats } = history[game.id] ?? LOADING;
          const counts = new Map(stats.state === "ready" ? stats.data.by_target?.map((item) => [item.target_id, item.runs]) : []);
          const common = commonRunnables(game.id, tasks, scripts, links, counts);
          const run = latest.state === "ready" ? latest.data : null;
          const outcome = run && outcomeOf(run);
          const busy = busyGameId === game.id;
          return (
            <article className="game-card" key={game.id} aria-label={game.name}>
              <div className="game-card-head">
                <div>
                  <h2>{game.name}</h2>
                  <span className={`run-dot ${ready.tone}`}>{ready.text}</span>
                </div>
                {ready.fix ? (
                  <button type="button" className="secondary" onClick={() => onOpenGame(game.id, "basic")}>去设置</button>
                ) : process?.running ? (
                  <button type="button" className="secondary remove-btn" disabled={busy} onClick={() => onTerminate(game.id, game.name)}>
                    {busy ? "正在关闭…" : "关闭游戏"}
                  </button>
                ) : (
                  <button type="button" className="secondary" disabled={busy || running} onClick={() => onLaunch(game.id, game.name)}>
                    {busy ? "正在启动…" : "启动游戏"}
                  </button>
                )}
              </div>

              <h3>常用任务</h3>
              {common.length ? (
                <ul className="game-card-runs">{runButtons(common)}</ul>
              ) : (
                <p className="game-card-none">
                  还没有能直接运行的任务。<button type="button" className="link" onClick={() => onOpen("任务")}>去建一个</button>
                </p>
              )}

              <h3>{own?.stamina_name || "体力"}</h3>
              {own ? (
                <div className="game-card-stamina">
                  <div>
                    <b>{known ? `约 ${own.estimated_stamina} / ${own.max_stamina}` : NOT_READ}</b>
                    <span>
                      {own.overflow_known ? `${own.overflow_name} 约 ${own.estimated_overflow} / ${own.overflow_max} · ` : ""}
                      {known ? (own.seconds_to_full > 0 ? `${durationText(Math.round(own.seconds_to_full / 60) * 60)}后回满` : "已经回满") : "同步一次后显示"}
                      {" · "}
                      {scheduleText(own)}
                    </span>
                  </div>
                  <select
                    aria-label={`${game.name}清体力的去向`}
                    value={own.selected_target_id}
                    disabled={!own.target_options.length || staminaBusy}
                    onChange={(event) => onStaminaTarget(game.id, event.target.value)}
                  >
                    {!own.target_options.some((option) => option.id === own.selected_target_id) && (
                      <option value={own.selected_target_id}>没选去向</option>
                    )}
                    {own.target_options.map((option) => <option key={option.id} value={option.id}>{option.label}</option>)}
                  </select>
                  <button type="button" className="secondary" disabled={staminaBusy || running} onClick={() => onClearStamina(game.id)}>清体力</button>
                  {game.stamina_sync_script && (
                    <button
                      type="button"
                      className="secondary"
                      title="到游戏里读一次现在的数值，不消耗"
                      disabled={running}
                      onClick={() => onRun("scripts", game.stamina_sync_script!, "同步体力", false)}
                    >
                      同步
                    </button>
                  )}
                  <button type="button" className="secondary" onClick={() => onOpenGame(game.id, "stamina")}>定时</button>
                </div>
              ) : (
                <p className="game-card-none">{NOT_READ}</p>
              )}

              <h3>最近一次</h3>
              {latest.state === "loading" && <p className="game-card-none">正在读取…</p>}
              {latest.state === "outdated" && <p className="game-card-none">后端没有运行记录</p>}
              {latest.state === "failed" && <p className="game-card-problem" role="alert">没读到：{latest.message}</p>}
              {latest.state === "ready" && !run && <p className="game-card-none">还没有运行过</p>}
              {run && outcome && (
                <button type="button" className="game-card-last" onClick={() => onOpenRuns(game.id, run.run_id)}>
                  <span className={`run-dot ${outcome.tone}`}>{outcome.text}</span>
                  <span>{run.target_name}</span>
                  <small>
                    {timeText(run.started_at)}
                    {run.outcome === "running" ? "" : ` · 用时 ${durationText(run.duration_seconds)}`}
                  </small>
                </button>
              )}

              <h3>近 7 天</h3>
              {stats.state === "loading" && <p className="game-card-none">正在读取…</p>}
              {stats.state === "outdated" && <p className="game-card-none">后端没有统计</p>}
              {stats.state === "failed" && <p className="game-card-problem" role="alert">没读到：{stats.message}</p>}
              {stats.state === "ready" &&
                (stats.data.runs ? (
                  <p className="game-card-week">
                    {statsText(stats.data).join("，")}。共用时 {durationText(stats.data.total_seconds)}，
                    {!stats.data.stamina_spent
                      ? `没有记录到${own?.stamina_name || "体力"}消耗`
                      : `消耗${own?.stamina_name || "体力"} ${numberText(stats.data.stamina_spent)}`}
                    。
                    <button type="button" className="link" onClick={() => onOpenRuns(game.id)}>看全部记录</button>
                  </p>
                ) : (
                  <p className="game-card-none">这 7 天没有运行过</p>
                ))}
            </article>
          );
        })}
        {!!sharedTasks.length && (
          <article className="game-card" aria-label="通用任务">
            <div className="game-card-head">
              <div>
                <h2>通用任务</h2>
                <span className="game-card-none">不限某个游戏</span>
              </div>
            </div>
            <ul className="game-card-runs">
              {runButtons(sharedTasks.map((task) => ({ kind: "tasks" as const, id: task.id, name: task.name || task.id })))}
            </ul>
          </article>
        )}
      </div>
    </>
  );
}
