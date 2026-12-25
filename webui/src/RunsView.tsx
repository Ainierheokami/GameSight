import { useCallback, useEffect, useRef, useState } from "react";
import type { ExecutionStatus } from "./App";
import { isAbort, loadFailure, request, type Loaded } from "./http";
import {
  NOT_READ,
  SCRIPT_STATUS,
  assistCountText,
  durationText,
  groupMetrics,
  isLiveRun,
  mergeRuns,
  metricText,
  numberText,
  outcomeOf,
  resolutionText,
  statsText,
  timeText,
  triggerText,
  type RunReport,
  type RunStats,
  type RunSummary,
} from "./runs";
import "./RunsView.css";

const PAGE_SIZE = 50;
const ACTION_NAMES: Record<string, string> = {
  click: "点击",
  click_text: "点文字",
  key: "按键",
  drag: "拖动",
  scroll: "滚动",
  wait: "等待",
};

/** 运行中的那一次：一步步走到哪、已经跑了多久。 */
function Progress({ status }: { status: ExecutionStatus }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const state = status.assist
    ? "卡住了，等人处理"
    : status.quiet?.waiting
      ? "正在等你停手"
      : status.is_paused
        ? "已暂停"
        : status.current_step_hint || "正在准备";
  return (
    <p className="run-summary">
      {status.total_steps ? `第 ${status.current_step_index} / ${status.total_steps} 步，` : ""}
      {state}
      {status.started_at ? `。已经跑了 ${durationText(Math.max(0, Math.floor(now / 1000 - status.started_at)))}` : ""}
    </p>
  );
}

function Detail({ report, status, onOpenScript }: { report: RunReport; status: ExecutionStatus; onOpenScript: (id: string) => void }) {
  const live = isLiveRun(report, status);
  // 还没跑完的数据不是「没读到」
  const running = report.outcome === "running";
  const pending = (text: string) => (running && text === NOT_READ ? "还没有" : text);
  const outcome = outcomeOf(report);
  const stamina = report.stamina;
  const staminaName = stamina?.name || "体力";
  // 体力消耗上面已经单独列了
  const metrics = groupMetrics(report.metrics?.filter((metric) => metric.key !== "stamina_spent" || stamina?.spent == null));
  const scripts = report.scripts ?? [];
  const assists = report.assists ?? [];
  const issues = report.issues ?? [];
  const longest = Math.max(0, ...scripts.map((item) => item.duration_seconds ?? 0));
  return (
    <>
      <div className="run-title">
        <h2>{report.target_name}</h2>
        <span className={`run-dot ${outcome.tone}`}>{outcome.text}</span>
      </div>
      <p className="run-meta">
        {report.game_name ? `${report.game_name} · ` : ""}
        {report.target_type === "task" ? "任务" : "脚本"} · {timeText(report.started_at)} · {triggerText(report.trigger)}
      </p>
      {live && <Progress status={status} />}
      {!live && report.summary && <p className="run-summary">{report.summary}</p>}
      {report.outcome_reason && !report.summary?.includes(report.outcome_reason) && <p className="run-reason">{report.outcome_reason}</p>}

      <dl className="run-facts">
        <div>
          <dt>用时</dt>
          <dd>{durationText(report.duration_seconds)}</dd>
        </div>
        <div>
          <dt>消耗{staminaName}</dt>
          <dd>{pending(numberText(stamina?.spent))}</dd>
          {stamina && (stamina.before != null || stamina.after != null) && (
            <small>开始 {numberText(stamina.before)}，结束 {numberText(stamina.after)}</small>
          )}
        </div>
        <div>
          <dt>等你停手</dt>
          <dd>{report.waits?.user_seconds === 0 ? "没有等" : pending(durationText(report.waits?.user_seconds))}</dd>
        </div>
        <div>
          <dt>等人处理</dt>
          <dd>{report.waits?.assist_seconds === 0 ? "没有等" : pending(durationText(report.waits?.assist_seconds))}</dd>
        </div>
        {!!report.waits?.paused_seconds && (
          <div>
            <dt>手动暂停</dt>
            <dd>{durationText(report.waits.paused_seconds)}</dd>
          </div>
        )}
      </dl>

      <h3>问题</h3>
      {issues.length ? (
        <ul className="run-issues">
          {issues.map((issue, index) => (
            <li key={index} className={/err|fail/i.test(issue.level) ? "bad" : ""}>{issue.message}</li>
          ))}
        </ul>
      ) : (
        <p className="run-none">{report.issues ? "没有记录到问题" : pending(NOT_READ)}</p>
      )}

      <h3>这次的数据</h3>
      {metrics.length ? (
        metrics.map(({ group, items }) => (
          <div className="run-metrics" key={group}>
            {group && <h4>{group}</h4>}
            <dl>
              {items.map((metric) => (
                <div key={metric.key}>
                  <dt>{metric.label || metric.key}</dt>
                  <dd>{metricText(metric)}</dd>
                </div>
              ))}
            </dl>
          </div>
        ))
      ) : (
        <p className="run-none">{running ? "还没有" : "脚本没有记录数据"}</p>
      )}

      <h3>各脚本用时</h3>
      {scripts.length ? (
        <table className="run-scripts">
          <thead>
            <tr><th>脚本</th><th>结果</th><th>用时</th><th aria-hidden="true" /></tr>
          </thead>
          <tbody>
            {scripts.map((item, index) => {
              const state = SCRIPT_STATUS[item.status] ?? { text: "结果未知", tone: "idle" };
              return (
                <tr key={`${item.script_id}-${index}`}>
                  <th scope="row">
                    <button type="button" className="link" onClick={() => onOpenScript(item.script_id)}>{item.name || item.script_id}</button>
                    {item.reason && <small>{item.reason}</small>}
                  </th>
                  <td><span className={`run-dot ${state.tone}`}>{state.text}</span></td>
                  <td className="run-time">{durationText(item.duration_seconds)}</td>
                  <td className="run-bar" aria-hidden="true" title={`${item.name}：${durationText(item.duration_seconds)}`}>
                    {!!item.duration_seconds && longest > 0 && <i style={{ width: `${(item.duration_seconds / longest) * 100}%` }} />}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      ) : (
        <p className="run-none">{running ? "第一个脚本跑完后显示" : "没有跑完的脚本"}</p>
      )}

      {!!report.recoveries?.length && (
        <>
          <h3>自动恢复了 {report.recoveries.length} 次</h3>
          <ol className="run-assists">
            {report.recoveries.map((item, index) => (
              <li key={index}>
                <strong>{item.reason || "没读到原因"}</strong>
                <p>
                  {timeText(item.at)}，{item.kind === "left" ? "回到刚才的玩法" : "重新登录"}后从「{item.script_name || item.script_id || "没读到的脚本"}」接着跑
                </p>
              </li>
            ))}
          </ol>
        </>
      )}

      {!!assists.length && (
        <>
          <h3>求助过程</h3>
          <ol className="run-assists">
            {assists.map((assist) => (
              <li key={assist.id}>
                <strong>{assist.step || "没读到是哪一步"}</strong>
                <p>{assist.reason || "没读到原因"}</p>
                {!!assist.actions?.length && (
                  <ul>
                    {assist.actions.map((action, index) => (
                      <li key={index}>
                        {ACTION_NAMES[action.kind] ?? action.kind} {action.detail}
                        {action.note ? `（${action.note}）` : ""}
                        {action.result && action.result !== "ok" && <span className="bad">，没做成：{action.result}</span>}
                      </li>
                    ))}
                  </ul>
                )}
                <p>
                  {assist.closed_at || assist.resolution ? resolutionText(assist) : "还在等处理"}
                  {assist.opened_at && assist.closed_at ? `，用了 ${durationText(assist.closed_at - assist.opened_at)}` : ""}
                  {assist.note ? `。备注：${assist.note}` : ""}
                </p>
              </li>
            ))}
          </ol>
        </>
      )}
    </>
  );
}

export type RunsFocus = { gameId: string; runId: string };

export default function RunsView({
  games,
  execStatus,
  focus,
  onFocus,
  onOpenScript,
  onOpenLogs,
}: {
  games: { id: string; name: string }[];
  execStatus: ExecutionStatus;
  focus: RunsFocus;
  onFocus: (focus: RunsFocus) => void;
  onOpenScript: (id: string) => void;
  onOpenLogs: () => void;
}) {
  const { gameId, runId } = focus;
  const running = execStatus.is_running;
  const [list, setList] = useState<Loaded<{ gameId: string; runs: RunSummary[]; next: string | number | null }>>({ state: "loading" });
  const [stats, setStats] = useState<Loaded<RunStats> | null>(null);
  const [detail, setDetail] = useState<{ id: string; value: Loaded<RunReport> } | null>(null);
  const [more, setMore] = useState<{ busy: boolean; problem: string }>({ busy: false, problem: "" });
  const [stale, setStale] = useState("");
  const [attempt, setAttempt] = useState(0);
  const gameRef = useRef(gameId);
  useEffect(() => {
    gameRef.current = gameId;
  }, [gameId]);

  const url = useCallback(
    (before?: string | number) => {
      const query = new URLSearchParams({ limit: String(PAGE_SIZE) });
      if (gameId) query.set("game_id", gameId);
      if (before !== undefined) query.set("before", String(before));
      return `/api/runs?${query}`;
    },
    [gameId]
  );

  // 第一页：进页面、换游戏、开始/结束运行时取，运行中每 5 秒补一次
  useEffect(() => {
    const abort = new AbortController();
    const load = async () => {
      try {
        const body = await request<{ runs: RunSummary[]; next_before?: string | number | null }>(url(), { signal: abort.signal });
        setStale("");
        setList((old) => {
          const kept = old.state === "ready" && old.data.gameId === gameId ? old.data : null;
          const longer = kept && kept.runs.length > body.runs.length;
          return {
            state: "ready",
            data: {
              gameId,
              runs: longer ? mergeRuns(kept.runs, body.runs) : body.runs,
              next: longer ? kept.next : body.next_before ?? null,
            },
          };
        });
      } catch (error) {
        if (isAbort(error)) return;
        const failure = loadFailure(error);
        // 已经有内容时留着，只说这次没刷新成
        setList((old) => (old.state === "ready" && old.data.gameId === gameId ? old : failure));
        setStale(failure.state === "failed" ? failure.message : "");
      }
      const query = gameId ? `game_id=${encodeURIComponent(gameId)}&days=7` : "days=7";
      try {
        const data = await request<RunStats>(`/api/runs/stats?${query}`, { signal: abort.signal });
        setStats({ state: "ready", data });
      } catch (error) {
        if (!isAbort(error)) setStats(loadFailure(error));
      }
    };
    void load();
    const timer = running ? window.setInterval(() => void load(), 5000) : window.setTimeout(() => void load(), 1500);
    return () => {
      abort.abort();
      window.clearInterval(timer);
      window.clearTimeout(timer);
    };
  }, [url, gameId, running, attempt]);

  const current = list.state === "ready" && list.data.gameId === gameId ? list.data : null;
  const shownId = runId || current?.runs[0]?.run_id || "";

  useEffect(() => {
    if (!shownId) return;
    const abort = new AbortController();
    const load = async () => {
      try {
        const data = await request<RunReport>(`/api/runs/${encodeURIComponent(shownId)}`, { signal: abort.signal });
        setDetail({ id: shownId, value: { state: "ready", data } });
      } catch (error) {
        if (isAbort(error)) return;
        const failure = loadFailure(error);
        setDetail((old) => (old?.id === shownId && old.value.state === "ready" ? old : { id: shownId, value: failure }));
      }
    };
    void load();
    const timer = running ? window.setInterval(() => void load(), 3000) : window.setTimeout(() => void load(), 1500);
    return () => {
      abort.abort();
      window.clearInterval(timer);
      window.clearTimeout(timer);
    };
  }, [shownId, running]);

  const loadMore = async () => {
    if (!current || current.next === null) return;
    setMore({ busy: true, problem: "" });
    try {
      const body = await request<{ runs: RunSummary[]; next_before?: string | number | null }>(url(current.next));
      if (gameRef.current === gameId) {
        setList((old) =>
          old.state === "ready" && old.data.gameId === gameId
            ? { state: "ready", data: { gameId, runs: mergeRuns(old.data.runs, body.runs), next: body.next_before ?? null } }
            : old
        );
      }
      setMore({ busy: false, problem: "" });
    } catch (error) {
      setMore({ busy: false, problem: error instanceof Error ? error.message : String(error) });
    }
  };

  const shown = detail?.id === shownId ? detail.value : null;

  return (
    <div className="runs">
      <div className="runs-bar">
        <label>
          游戏
          <select value={gameId} onChange={(event) => onFocus({ gameId: event.target.value, runId: "" })}>
            <option value="">全部</option>
            {games.map((game) => <option key={game.id} value={game.id}>{game.name}</option>)}
          </select>
        </label>
        <p>
          {stats?.state === "ready" &&
            (stats.data.runs
              ? `近 7 天：${statsText(stats.data).join("，")}，共用时 ${durationText(stats.data.total_seconds)}`
              : "近 7 天没有运行过")}
          {stats?.state === "failed" && "近 7 天的统计没读到"}
        </p>
        <button type="button" className="link" onClick={onOpenLogs}>看详细日志</button>
      </div>
      {stale && current && <p className="runs-problem" role="alert">刷新失败，下面是之前读到的：{stale}</p>}

      {!current && list.state !== "outdated" && list.state !== "failed" && <p className="runs-message" role="status">正在读取运行记录…</p>}
      {list.state === "outdated" && (
        <div className="runs-message">
          <strong>后端还没有运行记录</strong>
          <p>页面已经更新，服务还是旧的。更新 GameSight 并重启服务后，新的运行会记在这里。</p>
        </div>
      )}
      {list.state === "failed" && (
        <div className="runs-message" role="alert">
          <strong>运行记录没读到</strong>
          <p>{list.message}</p>
          <button type="button" onClick={() => { setList({ state: "loading" }); setAttempt(attempt + 1); }}>重试</button>
        </div>
      )}
      {current && !current.runs.length && (
        <div className="runs-message">
          <strong>还没有运行记录</strong>
          <p>到「概览」点一个任务的「运行」，跑完就能在这里看到结果和用时。</p>
        </div>
      )}
      {current && !!current.runs.length && (
        <div className="runs-layout">
          <section className="runs-list" aria-label="运行记录列表">
            {current.runs.map((run) => {
              const outcome = outcomeOf(run);
              return (
                <button
                  type="button"
                  key={run.run_id}
                  aria-current={run.run_id === shownId || undefined}
                  onClick={() => onFocus({ gameId, runId: run.run_id })}
                >
                  <b>{run.target_name}</b>
                  <span className={`run-dot ${outcome.tone}`}>{outcome.text}</span>
                  <small>{gameId || !run.game_name ? "" : `${run.game_name} · `}{[timeText(run.started_at), assistCountText(run)].filter(Boolean).join(" · ")}</small>
                  <small>{run.outcome === "running" ? "" : durationText(run.duration_seconds)}</small>
                </button>
              );
            })}
            {current.next !== null && (
              <button type="button" className="runs-more" disabled={more.busy} onClick={() => void loadMore()}>
                {more.busy ? "正在读取…" : "看更早的"}
              </button>
            )}
            {more.problem && <p className="runs-problem" role="alert">没读到更早的：{more.problem}</p>}
          </section>
          <section className="runs-detail" aria-label="运行详情">
            {(!shown || shown.state === "loading") && <p className="run-none" role="status">正在读取详情…</p>}
            {(shown?.state === "failed" || shown?.state === "outdated") && (
              <p className="runs-problem" role="alert">这次运行的详情没读到{shown.state === "failed" ? `：${shown.message}` : "，后端还没更新"}</p>
            )}
            {shown?.state === "ready" && <Detail report={shown.data} status={execStatus} onOpenScript={onOpenScript} />}
          </section>
        </div>
      )}
    </div>
  );
}
