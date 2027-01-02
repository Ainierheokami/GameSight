import { useEffect, useMemo, useRef, useState } from "react";
import type { ExecutionStatus, GameProcessEntry, LogItem, Source } from "./App";
import type { ScreenRule } from "./relationGraph";
import { RemoteBar, shortSituation } from "./RemoteSource";
import { isRemote } from "./remoteStatus";
import "./LiveView.css";

type Channel = {
  key: string;
  gameId: string;
  name: string;
  /** 取画面的地址，还没有窗口时为空 */
  src: string | null;
  running: boolean;
  captured: boolean;
  detail: string;
};
type FrameState = "loading" | "live" | "lost";
type LogFilter = "all" | "script" | "problem";

const FRAME_RATES = [
  { label: "流畅", ms: 50 },
  { label: "较省", ms: 120 },
  { label: "标准", ms: 400 },
  { label: "省资源", ms: 2000 },
];
const CATEGORY_NAMES: Record<string, string> = {
  SCRIPT: "脚本",
  TASK: "任务",
  INPUT: "操作",
  MCP: "助手",
  CAPTURE: "画面",
  SYSTEM: "系统",
};
const LOG_FILTERS: { id: LogFilter; label: string; test: (entry: LogItem) => boolean }[] = [
  { id: "all", label: "全部", test: (entry) => entry.level !== "DEBUG" },
  {
    id: "script",
    label: "脚本",
    test: (entry) => entry.level !== "DEBUG" && ["SCRIPT", "TASK", "INPUT"].includes(entry.category),
  },
  { id: "problem", label: "异常", test: (entry) => entry.level === "WARN" || entry.level === "ERROR" },
];
const MAX_LOGS = 500;

const readPref = (key: string, fallback: string) => {
  try {
    return localStorage.getItem(key) ?? fallback;
  } catch {
    return fallback;
  }
};
const savePref = (key: string, value: string) => {
  try {
    localStorage.setItem(key, value);
  } catch {}
};

/** 一帧画完再取下一帧，慢的时候自然降速，不会堆请求。 */
export function LiveFrame({
  src,
  intervalMs,
  width,
  label,
  onState,
}: {
  src: string;
  intervalMs: number;
  width: number;
  label: string;
  onState?: (state: FrameState) => void;
}) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const stateRef = useRef(onState);
  useEffect(() => {
    stateRef.current = onState;
  });

  useEffect(() => {
    const abort = new AbortController();
    let timer = 0;
    let failures = 0;
    const next = (delay: number) => {
      if (!abort.signal.aborted) timer = window.setTimeout(() => void load(), delay);
    };
    const load = async () => {
      if (document.visibilityState !== "visible") return next(500);
      const started = performance.now();
      try {
        const response = await fetch(`${src}?width=${width}`, { signal: abort.signal });
        if (!response.ok) throw Error(String(response.status));
        const image = await createImageBitmap(await response.blob());
        const canvas = canvasRef.current;
        if (canvas && !abort.signal.aborted) {
          if (canvas.width !== image.width || canvas.height !== image.height) {
            canvas.width = image.width;
            canvas.height = image.height;
          }
          canvas.getContext("2d")?.drawImage(image, 0, 0);
          stateRef.current?.("live");
        }
        image.close();
        failures = 0;
        next(Math.max(15, intervalMs - (performance.now() - started)));
      } catch {
        if (abort.signal.aborted) return;
        failures += 1;
        if (failures > 1) stateRef.current?.("lost");
        next(1500);
      }
    };
    void load();
    return () => {
      abort.abort();
      window.clearTimeout(timer);
    };
  }, [src, intervalMs, width]);

  return <canvas ref={canvasRef} role="img" aria-label={label} />;
}

function LogFeed({ onEnlarge }: { onEnlarge: (url: string) => void }) {
  const [logs, setLogs] = useState<LogItem[]>([]);
  const [connected, setConnected] = useState(true);
  const [filter, setFilter] = useState<LogFilter>(
    () => LOG_FILTERS.find((item) => item.id === readPref("gamesight_live_log_filter", "all"))?.id ?? "all"
  );
  const [seenId, setSeenId] = useState<number | null>(null);
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let active = true;
    let timer = 0;
    let lastId = 0;
    const load = async () => {
      if (document.visibilityState === "visible") {
        try {
          const response = await fetch(`/api/logs?since_id=${lastId}&limit=${MAX_LOGS}`);
          if (!response.ok) throw Error();
          const fresh = ((await response.json()) as { logs: LogItem[] }).logs;
          if (!active) return;
          const restart = lastId === 0;
          setConnected(true);
          if (fresh.length) {
            lastId = fresh[fresh.length - 1].id;
            setLogs((old) => (restart ? fresh : [...old, ...fresh]).slice(-MAX_LOGS));
          }
        } catch {
          if (!active) return;
          // 服务重启后日志编号从头开始，重新整批取
          lastId = 0;
          setConnected(false);
        }
      }
      if (active) timer = window.setTimeout(() => void load(), 800);
    };
    void load();
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, []);

  const shown = useMemo(() => {
    const test = LOG_FILTERS.find((item) => item.id === filter)!.test;
    return logs.filter(test);
  }, [logs, filter]);
  const unseen = seenId === null ? 0 : shown.filter((entry) => entry.id > seenId).length;

  useEffect(() => {
    const list = listRef.current;
    if (list && seenId === null) list.scrollTop = list.scrollHeight;
  }, [shown, seenId]);

  const onScroll = () => {
    const list = listRef.current;
    if (!list) return;
    const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
    setSeenId((old) => (atEnd ? null : old ?? (shown.at(-1)?.id ?? 0)));
  };

  return (
    <section className="live-chat" aria-label="实时日志">
      <header>
        <strong>实时日志</strong>
        <div className="live-segments" role="group" aria-label="筛选日志">
          {LOG_FILTERS.map((item) => (
            <button
              type="button"
              key={item.id}
              aria-pressed={filter === item.id}
              onClick={() => {
                setFilter(item.id);
                savePref("gamesight_live_log_filter", item.id);
                setSeenId(null);
              }}
            >
              {item.label}
            </button>
          ))}
        </div>
      </header>
      <div className="live-chat-list" ref={listRef} onScroll={onScroll} tabIndex={0}>
        {shown.map((entry) => (
          <div className={`live-log ${entry.level.toLowerCase()}`} key={entry.id}>
            <span className={`live-log-who ${entry.category.toLowerCase()}`}>
              {CATEGORY_NAMES[entry.category] ?? entry.category}
            </span>
            <span className="live-log-text">{entry.message}</span>
            <time>{entry.timestamp.split(" ").pop()?.slice(0, 8)}</time>
            {entry.detail?.error_screenshot && (
              <button type="button" onClick={() => onEnlarge(String(entry.detail?.error_screenshot))}>
                <img src={String(entry.detail.error_screenshot)} alt="出错时的画面，点击放大" loading="lazy" />
              </button>
            )}
          </div>
        ))}
        {!shown.length && (
          <p className="live-chat-empty">{filter === "problem" ? "没有异常。" : "还没有日志，脚本一跑起来就会出现在这里。"}</p>
        )}
      </div>
      {!connected && <p className="live-chat-notice">服务没有响应，正在重连…</p>}
      {unseen > 0 && (
        <button type="button" className="live-chat-jump" onClick={() => setSeenId(null)}>
          {unseen} 条新日志 ↓
        </button>
      )}
    </section>
  );
}

const windowFrame = (hwnd: number | undefined) => (hwnd ? `/api/live/${hwnd}/frame` : null);

const channelsFrom = (processes: GameProcessEntry[], selected: Source | null): Channel[] => {
  const channels = processes.map((item): Channel => {
    const windows = [...item.windows].sort(
      (a, b) => b.bounds.width * b.bounds.height - a.bounds.width * a.bounds.height
    );
    const facts = item.running
      ? [item.on_virtual_display ? "虚拟屏" : "", item.memory_mb ? `${(item.memory_mb / 1024).toFixed(1)} GB 内存` : ""]
      : ["没在运行"];
    return {
      key: item.game_id,
      gameId: item.game_id,
      name: item.name,
      src: windowFrame(windows[0]?.hwnd),
      running: item.running,
      captured: item.captured,
      detail: facts.filter(Boolean).join(" · ") || "运行中",
    };
  });
  const isGameWindow = processes.some((item) => item.windows.some((win) => win.hwnd === selected?.hwnd));
  if (selected?.hwnd && !isGameWindow) {
    channels.push({
      key: `window:${selected.hwnd}`,
      gameId: "",
      name: selected.label,
      src: windowFrame(selected.hwnd),
      running: true,
      captured: true,
      detail: "手动选的捕获窗口",
    });
  }
  if (selected && isRemote(selected)) {
    channels.unshift({
      key: selected.id,
      gameId: "",
      name: selected.label,
      src: selected.stopped ? null : "/api/capture/preview",
      running: true,
      captured: true,
      detail: [
        processes.find((item) => item.game_id === selected.control?.game_id)?.name,
        shortSituation(selected),
      ]
        .filter(Boolean)
        .join(" · "),
    });
  }
  return channels.sort((a, b) => Number(b.running) - Number(a.running));
};

export default function LiveView({
  processes,
  selected,
  execStatus,
  busyGameId,
  floating,
  onToggleFloating,
  onLaunch,
  onTerminate,
  onEnlarge,
  screensOf,
  onGoto,
  onSelected,
}: {
  processes: GameProcessEntry[];
  selected: Source | null;
  execStatus: ExecutionStatus;
  busyGameId: string | null;
  floating: boolean;
  onToggleFloating: () => void;
  onLaunch: (gameId: string, name: string) => void;
  onTerminate: (gameId: string, name: string) => void;
  onEnlarge: (url: string) => void;
  screensOf: (gameId: string) => ScreenRule[];
  onGoto: (gameId: string, name: string, screen: string) => void;
  onSelected: (source: Source) => void;
}) {
  const [goal, setGoal] = useState("world");
  const [picked, setPicked] = useState<string | null>(null);
  const [rate, setRate] = useState(() => {
    const saved = Number(readPref("gamesight_live_rate", "50"));
    return FRAME_RATES.some((item) => item.ms === saved) ? saved : 120;
  });
  const [frame, setFrame] = useState<{ src: string; state: FrameState } | null>(null);
  const [fullscreen, setFullscreen] = useState(false);
  const roomRef = useRef<HTMLDivElement>(null);

  const channels = useMemo(() => channelsFrom(processes, selected), [processes, selected]);
  // 换成远程画面（或换了一台）时跳过去看，之后想看别的还能自己挑
  const remoteId = isRemote(selected) ? selected!.id : "";
  useEffect(() => {
    if (remoteId) setPicked(null);
  }, [remoteId]);
  // 没手动挑过就跟着脚本正在用的窗口走
  const current =
    channels.find((item) => item.key === picked) ??
    channels.find((item) => item.captured) ??
    channels.find((item) => item.src) ??
    channels[0];
  const state: FrameState = frame && frame.src === current?.src ? frame.state : "loading";

  useEffect(() => {
    const onChange = () => setFullscreen(document.fullscreenElement === roomRef.current);
    document.addEventListener("fullscreenchange", onChange);
    return () => document.removeEventListener("fullscreenchange", onChange);
  }, []);

  if (!current) {
    return <div className="live-empty">还没有游戏。先到「游戏」页建一个档案，或到「进程」页选一个窗口。</div>;
  }

  const remote = isRemote(selected) && current.key === selected!.id ? selected : null;
  const goals = current.gameId ? screensOf(current.gameId) : [];
  const chosen = goals.find((item) => item.id === goal) ?? goals.find((item) => item.id === "world") ?? goals[0];
  const busy = busyGameId !== null && busyGameId === current.gameId;
  const badge = !current.running
    ? { tone: "off", text: "未运行" }
    : remote?.stopped
    ? { tone: "off", text: "已停止" }
    : !current.src
    ? { tone: "wait", text: "等待窗口" }
    : state === "live"
    ? { tone: "live", text: "实时" }
    : state === "lost"
    ? { tone: "wait", text: "画面中断" }
    : { tone: "wait", text: "连接中" };

  return (
    <div className="live">
      <div className="live-room" ref={roomRef}>
        <section className="live-stage" aria-label={`${current.name} 的画面`}>
          <div className="live-screen" onDoubleClick={() => void (fullscreen ? document.exitFullscreen() : roomRef.current?.requestFullscreen())}>
            {current.src ? (
              <LiveFrame
                key={current.src}
                src={current.src}
                intervalMs={rate}
                width={fullscreen ? 1920 : 1280}
                label={`${current.name} 实时画面`}
                onState={(next) =>
                  setFrame((old) =>
                    old?.src === current.src && old.state === next ? old : { src: current.src!, state: next }
                  )
                }
              />
            ) : (
              <div className="live-offline">
                <strong>{remote ? `远程画面停了：${remote.status}` : current.running ? "游戏窗口还没出来" : `${current.name} 没在运行`}</strong>
                {!current.running && (
                  <button type="button" onClick={() => onLaunch(current.gameId, current.name)}>
                    启动游戏
                  </button>
                )}
              </div>
            )}
            {current.src && state === "lost" && (
              <p className="live-lost">{remote ? remote.status || "还没有画面" : "暂时取不到画面，窗口可能最小化或没有响应，正在重试…"}</p>
            )}
            {fullscreen && execStatus.is_running && (
              <p className="live-step">
                {execStatus.target_name} · 第 {execStatus.current_step_index}/{execStatus.total_steps || 1} 步 {execStatus.current_step_hint}
              </p>
            )}
          </div>
          <footer>
            <span
              className={`live-state ${badge.tone}`}
              title={remote?.received_fps !== undefined ? `最近两秒实际收到的新画面，画面不动时对方不发。每秒约 ${remote.received_kbps ?? 0} KB` : undefined}
            >
              {badge.text}{remote?.live && remote.received_fps !== undefined ? ` · ${Math.round(remote.received_fps)} 帧/秒` : ""}
            </span>
            <div className="live-title">
              <strong>{current.name}</strong>
              <span>{current.captured && current.gameId ? `${current.detail} · 捕获中` : current.detail}</span>
            </div>
            <div className="live-controls">
              {remote && <RemoteBar key={remote.id} compact selected={remote} onSelected={onSelected} />}
              <div className="live-segments" role="group" aria-label="画面流畅度">
                {FRAME_RATES.map((item) => (
                  <button
                    type="button"
                    key={item.ms}
                    aria-pressed={rate === item.ms}
                    onClick={() => {
                      setRate(item.ms);
                      savePref("gamesight_live_rate", String(item.ms));
                    }}
                  >
                    {item.label}
                  </button>
                ))}
              </div>
              {current.running && chosen && (
                <div className="live-goto">
                  <select aria-label="要回到的画面" value={chosen.id} onChange={(e) => setGoal(e.target.value)}>
                    {goals.map((item) => (
                      <option key={item.id} value={item.id}>
                        {item.name}{item.calibrated === false ? "（没在真机核对过）" : ""}
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    disabled={execStatus.is_running}
                    title={execStatus.is_running ? "有脚本在跑，等它结束或先停止" : "让游戏自己走到选好的画面"}
                    onClick={() => onGoto(current.gameId, current.name, chosen.id)}
                  >
                    回到这里
                  </button>
                </div>
              )}
              <button
                type="button"
                disabled={!selected}
                title={selected ? "切到别的页面也能继续看捕获中的窗口" : "先有捕获中的窗口才能悬浮"}
                onClick={onToggleFloating}
              >
                {floating ? "收回小窗" : "悬浮小窗"}
              </button>
              <button
                type="button"
                onClick={() => void (fullscreen ? document.exitFullscreen() : roomRef.current?.requestFullscreen())}
              >
                {fullscreen ? "退出全屏" : "全屏"}
              </button>
              {current.running && current.gameId && (
                <button type="button" className="danger" disabled={busy} onClick={() => onTerminate(current.gameId, current.name)}>
                  {busy ? "关闭中…" : "关闭游戏"}
                </button>
              )}
            </div>
          </footer>
        </section>
        <LogFeed onEnlarge={onEnlarge} />
      </div>

      <section className="live-channels" aria-label="预览列表">
        <h2>预览列表</h2>
        <div>
          {channels.map((item) => (
            <button
              type="button"
              key={item.key}
              className={item.running ? "" : "off"}
              aria-pressed={item.key === current.key}
              onClick={() => setPicked(item.key)}
            >
              <span className="live-thumb">
                {item.src ? (
                  <LiveFrame key={item.src} src={item.src} intervalMs={3000} width={320} label={`${item.name} 缩略图`} />
                ) : (
                  <i>{item.key.startsWith("remote:") ? "已停止" : item.running ? "等待窗口" : "未运行"}</i>
                )}
              </span>
              <b>{item.name}</b>
              <small>{item.detail}</small>
            </button>
          ))}
        </div>
      </section>
    </div>
  );
}
