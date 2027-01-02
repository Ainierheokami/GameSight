import { useEffect, useState } from "react";
import type { Source } from "./App";
import { EntryForm } from "./Entry";
import { HttpError, loadFailure, request, sendJson, type Loaded } from "./http";
import { isRemote } from "./remoteStatus";
import "./RemoteSource.css";

type RemoteView = { mode: "screen" | "window"; screen?: string; window?: string };
type RemoteSettings = { enabled: boolean; base_url: string; token_set: boolean; agent_access: boolean; identify: boolean };
type RemoteWindows = {
  screens: { id: string; primary?: boolean; rect?: number[] }[];
  windows: { id: string; title?: string; app?: string; minimized?: boolean }[];
};

const textOf = (error: unknown) => (error instanceof Error ? error.message : String(error));

/** 向对方要画面。只在用户点了以后调用，不自动重试。 */
const selectRemote = (id: string, view?: RemoteView) =>
  sendJson<{ selected: Source }>(`/api/capture/source/${encodeURIComponent(id)}`, "POST", view ? { view } : {}).then((body) => body.selected);

/** 「进程」页里的远程来源。没启用时什么都不显示。 */
export function RemoteSourceList({ selected, reloadKey, onSelected }: { selected: Source | null; reloadKey: number; onSelected: (source: Source) => void }) {
  const [sources, setSources] = useState<Source[]>([]);
  const [remote, setRemote] = useState({ enabled: false, error: "" });
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let active = true;
    let timer = 0;
    const load = async () => {
      if (document.visibilityState === "visible") {
        try {
          const body = await request<{ sources: Source[]; remote?: { enabled: boolean; error: string } }>("/api/capture/sources");
          if (!active) return;
          setSources(body.sources.filter(isRemote));
          setRemote(body.remote ?? { enabled: false, error: "" });
        } catch {
          // 本机列表那边会提示服务没响应
        }
      }
      if (active) timer = window.setTimeout(() => void load(), 5000);
    };
    void load();
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [reloadKey]);

  if (!remote.enabled) return null;

  const pick = (id: string) => {
    setBusy(true);
    setProblem("");
    selectRemote(id)
      .then(onSelected, (error: unknown) => setProblem(textOf(error)))
      .finally(() => setBusy(false));
  };

  return (
    <>
      {sources.map((item) => (
        <button key={item.id} type="button" className={selected?.id === item.id ? "selected" : ""} disabled={busy} onClick={() => pick(item.id)}>
          <b>
            <span className="remote-tag">远程</span>
            {item.label.replace(/^远程：/, "")}
          </b>
          <small>{(selected?.id === item.id && selected.status) || item.status || "只能看"}</small>
        </button>
      ))}
      {remote.error && <p className="remote-problem">没查到远程来源：{remote.error}</p>}
      {!remote.error && !sources.length && <p className="remote-hint">现在没有连着的远程协助。</p>}
      {problem && <p className="remote-problem" role="alert">{problem}</p>}
    </>
  );
}

const PAUSED: Record<string, string> = { user: "对方在用电脑，先停手", button: "对方点了暂停", secure: "对方的电脑停在管理员确认或锁屏" };

const situation = (selected: Source) => {
  const control = selected.control;
  if (selected.stopped || !control?.state) return `${selected.status || "正在连接"}。只能看，不能操作；脚本里要点击、按键的步骤会停下。`;
  if (control.state === "asking") return `${selected.status || "正在连接"}。已经申请操作，等对方同意。`;
  return control.paused
    ? `${PAUSED[control.paused] ?? "对方那边暂停了"}。对方停手后脚本会自己接着做。`
    : "能操作这个窗口。对方一动鼠标键盘就停手。脚本可以在这里启动，也可以由有权的人让 agent 启动。";
};

/** 一行放得下的说法，预览页标题下面用。 */
export const shortSituation = (selected: Source) => {
  const control = selected.control;
  if (selected.stopped) return selected.status || "已停止";
  if (control?.state === "asking") return "等对方同意操作";
  if (control?.state) return PAUSED[control.paused] ?? (control.paused ? "对方那边暂停了" : "能操作");
  return selected.live ? "只能看" : selected.status || "正在连接";
};

/** 选着远程来源时的状态、范围选择和操作申请。compact：只有按钮，状态由外面写。 */
export function RemoteBar({ selected, compact, onSelected }: { selected: Source; compact?: boolean; onSelected: (source: Source) => void }) {
  const [options, setOptions] = useState<RemoteWindows | null>(null);
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);

  const act = async (work: () => Promise<void>) => {
    setBusy(true);
    setProblem("");
    try {
      await work();
    } catch (error) {
      setProblem(textOf(error));
    } finally {
      setBusy(false);
    }
  };
  const control = async (path: string, body: object = {}) =>
    onSelected((await sendJson<{ selected: Source }>(`/api/capture/remote/control${path}`, "POST", body)).selected);
  const view = selected.view;
  const current = view?.mode === "window" ? `window:${view.window}` : view?.screen ? `screen:${view.screen}` : "screen:";
  const known =
    current === "screen:" ||
    options?.screens.some((item) => `screen:${item.id}` === current) ||
    options?.windows.some((item) => `window:${item.id}` === current);

  const change = (value: string) => {
    const mode = value.startsWith("window:") ? "window" : "screen";
    const id = value.slice(mode.length + 1);
    void act(async () => onSelected(await selectRemote(selected.id, { mode, ...(id ? { [mode]: id } : {}) })));
  };

  return (
    <div className={compact ? "remote-bar compact" : "remote-bar"}>
      {!compact && (
        <p role="status">
          <span className="remote-tag">远程</span>
          {situation(selected)}
        </p>
      )}
      {selected.stopped ? (
        <button type="button" disabled={busy} onClick={() => void act(async () => onSelected(await selectRemote(selected.id)))}>
          重新要画面
        </button>
      ) : selected.control?.state ? (
        <button type="button" className="secondary" disabled={busy} title={situation(selected)} onClick={() => void act(() => control("/stop"))}>
          停止操作
        </button>
      ) : (
        <>
          <select aria-label="看哪里" value={current} disabled={busy} onChange={(event) => change(event.target.value)}>
            <option value="screen:">整个主屏</option>
            {!known && <option value={current}>{view?.mode === "window" ? "选好的窗口" : "选好的屏幕"}</option>}
            {options?.screens.map((item, index) => (
              <option key={item.id} value={`screen:${item.id}`}>
                屏幕 {index + 1}
                {item.primary ? "（主屏）" : ""}
              </option>
            ))}
            {options?.windows.map((item) => (
              <option key={item.id} value={`window:${item.id}`} disabled={item.minimized}>
                {item.title || item.app || item.id}
                {item.minimized ? "（最小化了）" : ""}
              </option>
            ))}
          </select>
          <button
            type="button"
            className="secondary"
            disabled={busy || !selected.live}
            title={selected.live ? "查对方电脑上有哪些屏幕和窗口" : "画面来了才能查"}
            onClick={() => void act(async () => setOptions(await request<RemoteWindows>("/api/capture/remote/windows")))}
          >
            {options ? "刷新窗口" : "选窗口"}
          </button>
          {view?.mode === "window" && (
            <button
              type="button"
              disabled={busy || !selected.live}
              title="让对方同意后，脚本就能操作这个窗口。只能是在「游戏」页添加过的游戏；对方每次都要亲手同意"
              onClick={() => void act(() => control("", { window: view.window }))}
            >
              申请操作
            </button>
          )}
        </>
      )}
      {!problem && !selected.control?.state && selected.control?.problem && <p className="remote-problem">没在操作：{selected.control.problem}</p>}
      {problem && <p className="remote-problem" role="alert">{problem}</p>}
    </div>
  );
}

export function RemoteSettingsCard({ onSaved }: { onSaved: () => void }) {
  const [saved, setSaved] = useState<Loaded<RemoteSettings>>({ state: "loading" });
  const [enabled, setEnabled] = useState(false);
  const [agentAccess, setAgentAccess] = useState(false);
  const [identify, setIdentify] = useState(true);
  const [locked, setLocked] = useState(false);
  const [baseUrl, setBaseUrl] = useState("");
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let active = true;
    request<{ remote: RemoteSettings }>("/api/settings/remote-source")
      .then(({ remote }) => {
        if (!active) return;
        setSaved({ state: "ready", data: remote });
        setLocked(false);
        setEnabled(remote.enabled);
        setIdentify(remote.identify);
        setAgentAccess(remote.agent_access);
        setBaseUrl(remote.base_url);
      })
      .catch((error: unknown) => {
        if (!active) return;
        setLocked(error instanceof HttpError && error.status === 403);
        setSaved(loadFailure(error));
      });
    return () => {
      active = false;
    };
  }, [attempt]);

  // 令牌没重新填就不带，后端接着用存好的
  const draft = { enabled, base_url: baseUrl, agent_access: agentAccess, identify, ...(token.trim() ? { token: token.trim() } : {}) };

  const act = async (work: () => Promise<{ ok: boolean; text: string }>) => {
    setBusy(true);
    setMessage(null);
    try {
      setMessage(await work());
    } catch (error) {
      const outdated = error instanceof HttpError && error.missingApi;
      setMessage({ ok: false, text: outdated ? "后端还没有这个设置，更新并重启服务后再试。" : textOf(error) });
    } finally {
      setBusy(false);
    }
  };
  const save = (body: object, text: string) =>
    act(async () => {
      const { remote } = await sendJson<{ remote: RemoteSettings }>("/api/settings/remote-source", "PUT", body);
      setSaved({ state: "ready", data: remote });
      setEnabled(remote.enabled);
      setIdentify(remote.identify);
      setAgentAccess(remote.agent_access);
      setBaseUrl(remote.base_url);
      setToken("");
      onSaved();
      return { ok: true, text };
    });
  const test = () =>
    act(async () => {
      const result = await sendJson<{ ok: boolean; message: string }>("/api/settings/remote-source/test", "POST", draft);
      return { ok: result.ok, text: result.message };
    });

  return (
    <section className="tool-card remote-card">
      <h2>远程画面</h2>
      <p>把 Foxran 远程协助里对方电脑的画面当成画面来源。对方可能会看到弹窗，同意后才有画面；要操作他的游戏窗口，每次都要他再亲手同意。</p>
      <p>
        在聊天里让 agent 用时，Foxran 会说明是谁在用：每个人只能看、操作自己的电脑和别人分享给他的电脑，这台电脑上的游戏只给 Foxran
        里允许的人用。谁能用、怎么收回，都在 Foxran 的远程协助里改。同一时间只对着一台电脑，别人正在用时要等他用完，或者 5 分钟没动静。
      </p>
      {saved.state === "loading" && <p role="status">正在读取设置…</p>}
      {saved.state === "outdated" && <p className="remote-problem">后端还没有这个设置。更新 GameSight 并重启服务后就能用。</p>}
      {saved.state === "failed" && locked && (
        <>
          <p>这里能改谁有权限，只给用口令进来过的浏览器看。</p>
          <EntryForm onEntered={() => setAttempt(attempt + 1)} />
        </>
      )}
      {saved.state === "failed" && !locked && (
        <p className="remote-problem" role="alert">
          设置没读到：{saved.message}{" "}
          <button type="button" className="link" onClick={() => setAttempt(attempt + 1)}>重试</button>
        </p>
      )}
      {saved.state === "ready" && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void save(draft, "已保存。");
          }}
        >
          <label className="remote-check">
            <input type="checkbox" checked={enabled} onChange={(event) => setEnabled(event.target.checked)} />
            <span>启用远程画面</span>
          </label>
          <label>
            Foxran 地址
            <input type="text" required spellCheck={false} value={baseUrl} onChange={(event) => setBaseUrl(event.target.value)} />
            <small>只能填这台电脑或局域网里的地址，写到端口为止。</small>
          </label>
          <label>
            令牌
            <input
              type="password"
              autoComplete="off"
              value={token}
              placeholder={saved.data.token_set ? "已设置，不改就留空" : "从 Foxran 的远程协助设置里复制"}
              onChange={(event) => setToken(event.target.value)}
            />
            <small>只存在这台电脑上。取画面和核对是谁在用都靠它，没填就认不出人，谁能连上 GameSight，谁就能用这台电脑上的游戏。</small>
          </label>
          <label className="remote-check">
            <input type="checkbox" checked={identify} onChange={(event) => setIdentify(event.target.checked)} />
            <span>
              必须说明是谁在用
              <small>
                填了令牌才起作用。给直接接 GameSight 的其他 MCP 客户端用时才关：关掉后谁能连上，谁就能用这台电脑上的游戏。
              </small>
            </span>
          </label>
          <label className="remote-check">
            <input type="checkbox" checked={agentAccess} disabled={identify} onChange={(event) => setAgentAccess(event.target.checked)} />
            <span>
              允许没说明是谁在用的 agent 看远程画面
              <small>
                默认关，要先关掉上面那项。打开后，谁能让它们用 GameSight，谁就能看到对方的画面，但还是不能操作。
              </small>
            </span>
          </label>
          <div className="remote-actions">
            <button type="submit" disabled={busy}>保存</button>
            <button type="button" className="secondary" disabled={busy} onClick={() => void test()}>测试连接</button>
            {saved.data.token_set && (
              <button type="button" className="secondary" disabled={busy} onClick={() => void save({ enabled: false, token: "" }, "令牌已清除，远程画面已关闭。")}>
                清除令牌
              </button>
            )}
          </div>
          {message && <p className={message.ok ? "remote-ok" : "remote-problem"} role={message.ok ? "status" : "alert"}>{message.text}</p>}
        </form>
      )}
    </section>
  );
}
