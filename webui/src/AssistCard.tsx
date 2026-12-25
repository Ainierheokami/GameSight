import { useEffect, useState } from "react";
import { HttpError, sendJson } from "./http";
import { RESOLUTIONS, countdownText, type Resolution } from "./runs";
import "./AssistCard.css";

export type AssistStatus = {
  id: string;
  reason?: string | null;
  step?: string | null;
  script_id?: string | null;
  script_name?: string | null;
  seen_text?: string[] | null;
  opened_at?: number | null;
  expires_at?: number | null;
  actions_left?: number | null;
  screenshot_url?: string | null;
  /** 停在付费、抽卡这类画面时是画面名，助手不能在这里操作 */
  forbidden?: string | null;
  /** 不是卡住，是请人几选一；选项从 1 编号 */
  options?: string[] | null;
};

const failureText = (error: unknown): string => {
  if (error instanceof HttpError && error.missingApi) return "后端还没有处理求助的接口，更新并重启服务后再试。";
  return `没有处理成功：${error instanceof Error ? error.message : String(error)}`;
};

/** 脚本卡住时的求助卡片。用 assist.id 当 key，换一次求助就是一张新卡。 */
export default function AssistCard({
  assist,
  runName,
  onEnlarge,
  onWatch,
}: {
  assist: AssistStatus;
  runName: string;
  onEnlarge: (url: string) => void;
  onWatch: () => void;
}) {
  const [now, setNow] = useState(() => Date.now());
  const [folded, setFolded] = useState(false);
  const [note, setNote] = useState("");
  const [sending, setSending] = useState<Resolution | null>(null);
  const [sent, setSent] = useState(false);
  const [problem, setProblem] = useState("");
  const [brokenShot, setBrokenShot] = useState<string | null>(null);

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 500);
    return () => window.clearInterval(timer);
  }, []);

  const left = assist.expires_at ? assist.expires_at - now / 1000 : null;
  const expired = left !== null && left <= 0;
  const shot = assist.screenshot_url || "";

  const options = assist.options ?? [];

  const finish = async (resolution: Resolution, choice = 0) => {
    setSending(resolution);
    setProblem("");
    try {
      await sendJson(`/api/execution/assist/${encodeURIComponent(assist.id)}/finish`, "POST", { resolution, note: note.trim(), choice });
      setSent(true);
    } catch (error) {
      setProblem(failureText(error));
    } finally {
      setSending(null);
    }
  };

  const timer = left === null ? null : expired ? "时间到" : `还剩 ${countdownText(left)}`;

  return (
    <section className={`assist-card ${folded ? "folded" : ""}`} role="region" aria-label="脚本求助">
      <div className="assist-head">
        <div>
          <strong>{options.length ? "请选一个" : "脚本卡住了，需要帮忙"}</strong>
          <span>{[runName, assist.script_name].filter((name, i, all) => name && all.indexOf(name) === i).join(" › ")}</span>
        </div>
        {timer && <b className="assist-timer">{timer}</b>}
        <button type="button" className="secondary" aria-expanded={!folded} onClick={() => setFolded(!folded)}>
          {folded ? "展开" : "收起"}
        </button>
      </div>
      {!folded && (
        <div className="assist-body">
          {shot && brokenShot !== shot ? (
            <button type="button" className="assist-shot" onClick={() => onEnlarge(shot)} aria-label="放大卡住时的画面">
              <img src={shot} alt="卡住时的游戏画面" onError={() => setBrokenShot(shot)} />
            </button>
          ) : (
            <p className="assist-noshot">{shot ? "截图没载入出来" : "这次没有截图"}</p>
          )}
          <dl>
            {!options.length && (
              <>
                <dt>卡在</dt>
                <dd>{assist.step || "没读到是哪一步"}</dd>
              </>
            )}
            <dt>{options.length ? "情况" : "原因"}</dt>
            <dd className={options.length ? "assist-question" : undefined}>{assist.reason || "没读到原因"}</dd>
            {!options.length && !!assist.seen_text?.length && (
              <>
                <dt>画面文字</dt>
                <dd className="assist-seen">{assist.seen_text.slice(0, 12).join(" · ")}</dd>
              </>
            )}
          </dl>
          {sent ? (
            <p className="assist-sent" role="status">已经告诉脚本了，正在继续…</p>
          ) : options.length ? (
            <>
              <p className="assist-tip">
                {expired ? "等待时间到了，脚本会按自己的规则选。" : "点一个，脚本会替你在游戏里选。不选的话，时间到了它按自己的规则选。"}
              </p>
              <div className="assist-options">
                {options.map((text, index) => (
                  <button
                    type="button"
                    key={index}
                    className="secondary"
                    disabled={sending !== null || expired}
                    onClick={() => void finish("continue", index + 1)}
                  >
                    {index + 1}. {text}
                  </button>
                ))}
              </div>
            </>
          ) : (
            <>
              <p className="assist-tip">
                {expired
                  ? "等待时间到了，脚本会按原来的失败设置继续。"
                  : assist.forbidden
                    ? `停在「${assist.forbidden}」，助手不能在这里操作，要你自己看一下。`
                    : "可以到游戏里手动处理，再选怎么继续。助手也可能正在处理。"}{" "}
                <button type="button" className="link" onClick={onWatch}>看实时画面</button>
              </p>
              <input
                aria-label="备注（可不填）"
                placeholder="备注，会写进运行记录（可不填）"
                value={note}
                onChange={(event) => setNote(event.target.value)}
              />
              <div className="assist-actions">
                {RESOLUTIONS.map((item) => (
                  <button
                    type="button"
                    key={item.id}
                    className={item.id === "retry" ? "" : item.id === "abort" ? "secondary remove-btn" : "secondary"}
                    title={item.hint}
                    disabled={sending !== null}
                    onClick={() => void finish(item.id)}
                  >
                    {sending === item.id ? "正在提交…" : item.label}
                  </button>
                ))}
              </div>
            </>
          )}
          {problem && <p className="assist-problem" role="alert">{problem}</p>}
        </div>
      )}
    </section>
  );
}
