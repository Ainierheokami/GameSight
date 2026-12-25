import { useEffect, useState } from "react";
import { HttpError, loadFailure, request, sendJson, type Loaded } from "./http";
import { QUIET_DEFAULTS, parseQuietInfo, quietWaitingText, shelterText, type QuietInfo, type QuietSettings, type QuietStatus, type ShelterStatus } from "./quietState";
import "./Quiet.css";

/** 运行中等用户停手时的横条。 */
export function QuietWaiting({ quiet }: { quiet: QuietStatus }) {
  return (
    <div className="quiet-waiting" role="status">
      <strong>正在等你停手</strong>
      <span>{quietWaitingText(quiet)}。放开键盘鼠标，脚本会自己接着跑。</span>
    </div>
  );
}

/** 虚拟屏没了，游戏先藏着：说明情况，随时能把游戏找回来。 */
export function GameHidden({ shelter }: { shelter: ShelterStatus }) {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const act = (path: string, done: string) => {
    setBusy(true);
    request(path, { method: "POST" })
      .then(() => setNote(done), (error: unknown) => setNote(error instanceof Error ? error.message : String(error)))
      .finally(() => setBusy(false));
  };
  return (
    <div className="quiet-waiting quiet-blocked" role="status">
      <strong>游戏先藏起来了</strong>
      <span>{shelterText(shelter)}</span>
      {note && <span>{note}</span>}
      <span className="quiet-blocked-actions">
        <button type="button" disabled={busy} onClick={() => act("/api/shelter/show", "已放到主屏，脚本先暂停。")}>把游戏显示到主屏</button>
        {shelter.problem && (
          <>
            <button type="button" className="secondary" disabled={busy} onClick={() => act("/api/shelter/retry", "正在重试。")}>再试一次</button>
            <button type="button" className="secondary" disabled={busy} onClick={() => act("/api/vdd/restart-driver", "驱动已重启，正在重建虚拟屏。")}>
              重启虚拟屏驱动
            </button>
          </>
        )}
      </span>
    </div>
  );
}

/** 没有虚拟屏，启动被拒：说明原因，给出两条出路。 */
export function QuietBlocked({
  name,
  problem,
  onInstall,
  onSkip,
  onClose,
}: {
  name: string;
  problem: string;
  onInstall: () => void;
  /** 启动游戏没有单次关闭，不传 */
  onSkip?: () => void;
  onClose: () => void;
}) {
  return (
    <div className="quiet-waiting quiet-blocked" role="alert">
      <strong>「{name}」没有启动</strong>
      <span>{problem}</span>
      <span className="quiet-blocked-actions">
        <button type="button" onClick={onInstall}>去装虚拟屏</button>
        {onSkip && <button type="button" className="secondary" onClick={onSkip}>这次在主屏上跑</button>}
        <button type="button" className="secondary" onClick={onClose}>知道了</button>
      </span>
    </div>
  );
}

export function QuietSettingsCard({ installed, onInstall, onSaved }: {
  /** 虚拟屏装好或卸掉后要重新看能不能用 */
  installed: string;
  onInstall: () => void;
  onSaved: (settings: QuietSettings) => void;
}) {
  const [saved, setSaved] = useState<Loaded<QuietInfo>>({ state: "loading" });
  const [draft, setDraft] = useState<QuietSettings>(QUIET_DEFAULTS);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);

  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let active = true;
    request<unknown>("/api/settings/quiet")
      .then((body) => {
        const info = parseQuietInfo(body);
        if (!info) throw Error("设置内容看不懂");
        if (!active) return;
        setDraft(info.settings);
        setSaved({ state: "ready", data: info });
      })
      .catch((error) => {
        if (active) setSaved(loadFailure(error));
      });
    return () => {
      active = false;
    };
  }, [attempt]);

  // 只更新「能不能用」，不动正在改的内容
  useEffect(() => {
    let active = true;
    request<unknown>("/api/settings/quiet")
      .then((body) => {
        const info = parseQuietInfo(body);
        if (active && info) setSaved((old) => (old.state === "ready" ? { state: "ready", data: info } : old));
      })
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, [installed]);

  const save = async () => {
    setSaving(true);
    setMessage(null);
    try {
      const info = parseQuietInfo(await sendJson<unknown>("/api/settings/quiet", "PUT", draft));
      if (!info) throw Error("服务返回的内容看不懂");
      const { settings } = info;
      setDraft(settings);
      setSaved({ state: "ready", data: info });
      setMessage({ ok: true, text: "已保存，下一次运行开始生效。" });
      onSaved(settings);
    } catch (error) {
      const outdated = error instanceof HttpError && error.missingApi;
      setMessage({ ok: false, text: outdated ? "后端还没有这个设置，更新并重启服务后再试。" : `没有保存：${error instanceof Error ? error.message : error}` });
    } finally {
      setSaving(false);
    }
  };

  const valid = draft.idle_seconds >= 1 && draft.max_wait_seconds >= 5;
  const changed = saved.state === "ready" && JSON.stringify(saved.data.settings) !== JSON.stringify(draft);

  return (
    <section className="tool-card quiet-card">
      <h2>安静模式</h2>
      <p>游戏放在后台虚拟屏里跑。脚本要点鼠标、按键盘时，先等你停手，用完马上把焦点还给你。</p>
      {saved.state === "loading" && <p role="status">正在读取设置…</p>}
      {saved.state === "outdated" && <p className="quiet-problem">后端还没有这个设置。更新 GameSight 并重启服务后就能用。</p>}
      {saved.state === "failed" && (
        <p className="quiet-problem" role="alert">
          设置没读到：{saved.message}{" "}
          <button type="button" className="link" onClick={() => setAttempt(attempt + 1)}>重试</button>
        </p>
      )}
      {saved.state === "ready" && !saved.data.supported && <p className="quiet-problem">这台电脑上没有安静模式可用，下面的设置不会生效。</p>}
      {saved.state === "ready" && saved.data.supported && saved.data.problem && (
        <p className="quiet-problem" role="alert">
          {draft.enabled ? "现在启动脚本会被拒绝：没有可用的虚拟屏。" : "还没有可用的虚拟屏，打开安静模式前要先装好。"}{" "}
          <button type="button" className="link" onClick={onInstall}>去装虚拟屏</button>
          <small>{saved.data.problem}</small>
        </p>
      )}
      {saved.state === "ready" && (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            void save();
          }}
        >
          <label className="quiet-check">
            <input type="checkbox" checked={draft.enabled} onChange={(event) => setDraft({ ...draft, enabled: event.target.checked })} />
            <span>
              打开安静模式
              <small>默认打开。虚拟屏用不了时不会启动，也不会退回主屏。</small>
            </span>
          </label>
          <fieldset disabled={!draft.enabled}>
            <label>
              停手多久算空闲（秒）
              <input
                type="number"
                min="1"
                max="600"
                required
                value={draft.idle_seconds || ""}
                onChange={(event) => setDraft({ ...draft, idle_seconds: Number(event.target.value) })}
              />
              <small>默认 {QUIET_DEFAULTS.idle_seconds} 秒。调大更不容易打断你，但脚本等得更久。</small>
            </label>
            <label>
              最多等多久（秒）
              <input
                type="number"
                min="5"
                max="86400"
                required
                value={draft.max_wait_seconds || ""}
                onChange={(event) => setDraft({ ...draft, max_wait_seconds: Number(event.target.value) })}
              />
              <small>默认 {QUIET_DEFAULTS.max_wait_seconds} 秒。超过后不会强抢焦点，这次运行按失败处理。</small>
            </label>
            <label className="quiet-check">
              <input
                type="checkbox"
                checked={draft.restore_mouse}
                onChange={(event) => setDraft({ ...draft, restore_mouse: event.target.checked })}
              />
              <span>
                用完把鼠标放回原处
                <small>默认打开。</small>
              </span>
            </label>
          </fieldset>
          <div className="quiet-save">
            <button type="submit" disabled={saving || !valid || !changed}>{saving ? "正在保存…" : "保存"}</button>
            <button type="button" className="secondary" disabled={saving} onClick={() => setDraft(QUIET_DEFAULTS)}>恢复默认值</button>
          </div>
        </form>
      )}
      {message && <p className={message.ok ? "quiet-ok" : "quiet-problem"} role={message.ok ? "status" : "alert"}>{message.text}</p>}
    </section>
  );
}
