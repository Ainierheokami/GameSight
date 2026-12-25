import { useState } from "react";

type Param = {
  name: string;
  type: "integer" | "number" | "text" | "boolean";
  description?: string;
  default?: string | number | boolean;
  min?: number | string;
  max?: number | string;
  choices?: Record<string, string> | string[];
};
export type RunRequest = { kind: "scripts" | "tasks"; id: string; name: string; params: Param[] };
export type RunOptions = { assist: boolean; skipQuiet: boolean };

const optionsOf = (param: Param): [string, string][] => {
  if (param.type === "boolean") return [["true", "是"], ["false", "否"]];
  return Array.isArray(param.choices) ? param.choices.map((item) => [item, item]) : Object.entries(param.choices ?? {});
};

export default function RunDialog({
  request,
  assistReady,
  quietEnabled,
  onStart,
  onCancel,
}: {
  request: RunRequest;
  /** 后端认不认得「卡住先求助」；不认得就不给选，免得选了没用 */
  assistReady: boolean;
  /** null 表示后端没有安静模式 */
  quietEnabled: boolean | null;
  onStart: (values: Record<string, string>, options: RunOptions) => void;
  onCancel: () => void;
}) {
  const [values, setValues] = useState<Record<string, string>>({});
  const [assist, setAssist] = useState(false);
  const [skipQuiet, setSkipQuiet] = useState(false);

  return (
    <div className="test-modal-backdrop" role="presentation" onMouseDown={(e) => { if (e.target === e.currentTarget) onCancel(); }}>
      <section
        className="test-modal run-params-modal"
        role="dialog"
        aria-modal="true"
        aria-label={`运行 ${request.name}`}
        onKeyDown={(e) => { if (e.key === "Escape") onCancel(); }}
      >
        <header className="test-modal-header">
          <h2>运行「{request.name}」</h2>
        </header>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            onStart(values, { assist: assistReady && assist, skipQuiet: Boolean(quietEnabled) && skipQuiet });
          }}
        >
          <div className="run-params-fields">
            <p className="run-params-tip">这里的选择只对这一次运行有效。</p>
            {request.params.map((param) => {
              const options = optionsOf(param);
              const value = values[param.name] ?? "";
              const fallback = param.default === undefined ? "不指定" : `默认 ${param.default}`;
              const change = (next: string) => setValues({ ...values, [param.name]: next });
              return (
                <label key={param.name}>
                  {param.description || param.name}
                  {options.length ? (
                    <select value={value} onChange={(e) => change(e.target.value)}>
                      <option value="">{fallback}</option>
                      {options.map(([id, text]) => (
                        <option key={id} value={id}>{text}</option>
                      ))}
                    </select>
                  ) : (
                    <input
                      type={param.type === "text" ? "text" : "number"}
                      step={param.type === "number" ? "any" : undefined}
                      min={param.min}
                      max={param.max}
                      value={value}
                      onChange={(e) => change(e.target.value)}
                      placeholder={fallback}
                    />
                  )}
                </label>
              );
            })}
            <label className="run-option">
              <input type="checkbox" checked={assistReady && assist} disabled={!assistReady} onChange={(e) => setAssist(e.target.checked)} />
              <span>
                卡住时先求助
                <small>{assistReady ? "停在原地等你或助手处理，超时再按原来的失败设置继续" : "后端还没更新，暂时不能用"}</small>
              </span>
            </label>
            <label className="run-option">
              <input type="checkbox" checked={Boolean(quietEnabled) && skipQuiet} disabled={!quietEnabled} onChange={(e) => setSkipQuiet(e.target.checked)} />
              <span>
                这次不用安静模式
                <small>
                  {quietEnabled === null
                    ? "后端还没更新，暂时没有安静模式"
                    : quietEnabled
                      ? "不等你停手，脚本需要时直接操作键鼠"
                      : "安静模式本来就关着，可以在「设置」里打开"}
                </small>
              </span>
            </label>
          </div>
          <footer className="test-modal-footer">
            <button type="button" className="secondary" onClick={onCancel}>取消</button>
            <button type="submit" className="primary">开始运行</button>
          </footer>
        </form>
      </section>
    </div>
  );
}
