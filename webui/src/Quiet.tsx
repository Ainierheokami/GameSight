import { useEffect, useState } from "react";
import { HttpError, loadFailure, request, sendJson, type Loaded } from "./http";
import { QUIET_DEFAULTS, parseQuietSettings, quietWaitingText, type QuietSettings, type QuietStatus } from "./quiet";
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

export function QuietSettingsCard({ onSaved }: { onSaved: (settings: QuietSettings) => void }) {
  const [saved, setSaved] = useState<Loaded<QuietSettings>>({ state: "loading" });
  const [draft, setDraft] = useState<QuietSettings>(QUIET_DEFAULTS);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);

  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let active = true;
    request<unknown>("/api/settings/quiet")
      .then((body) => {
        const settings = parseQuietSettings(body);
        if (!settings) throw Error("设置内容看不懂");
        if (!active) return;
        setDraft(settings);
        setSaved({ state: "ready", data: settings });
      })
      .catch((error) => {
        if (active) setSaved(loadFailure(error));
      });
    return () => {
      active = false;
    };
  }, [attempt]);

  const save = async () => {
    setSaving(true);
    setMessage(null);
    try {
      const settings = parseQuietSettings(await sendJson<unknown>("/api/settings/quiet", "PUT", draft)) ?? draft;
      setDraft(settings);
      setSaved({ state: "ready", data: settings });
      setMessage({ ok: true, text: "已保存，下一次运行开始生效。" });
      onSaved(settings);
    } catch (error) {
      const outdated = error instanceof HttpError && error.missingApi;
      setMessage({ ok: false, text: outdated ? "后端还没有这个设置，更新并重启服务后再试。" : `没有保存：${error instanceof Error ? error.message : error}` });
    } finally {
      setSaving(false);
    }
  };

  const valid = draft.idle_seconds >= 1 && draft.max_wait_seconds >= 1;
  const changed = saved.state === "ready" && JSON.stringify(saved.data) !== JSON.stringify(draft);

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
                min="1"
                max="86400"
                required
                value={draft.max_wait_seconds || ""}
                onChange={(event) => setDraft({ ...draft, max_wait_seconds: Number(event.target.value) })}
              />
              <small>默认 {QUIET_DEFAULTS.max_wait_seconds} 秒。超过后不会强抢，按失败或求助处理。</small>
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
