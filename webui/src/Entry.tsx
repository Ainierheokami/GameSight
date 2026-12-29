import { useEffect, useState, type ReactNode } from "react";
import { request, sendJson } from "./http";
import "./Entry.css";

/** 粘贴口令或带口令的链接。进来以后这个浏览器就记住了。 */
export function EntryForm({ onEntered }: { onEntered: () => void }) {
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");

  const enter = async () => {
    setBusy(true);
    setProblem("");
    try {
      await sendJson("/api/web-session", "POST", { key: key.trim() });
      onEntered();
    } catch (error) {
      setProblem(error instanceof Error ? error.message : String(error));
      setBusy(false);
    }
  };

  return (
    <form
      className="entry-form"
      onSubmit={(event) => {
        event.preventDefault();
        void enter();
      }}
    >
      <p>重新双击 start_webui.bat，它打开的网页可以直接用。不想重启的话，打开启动窗口里带口令的链接，或者把口令粘贴到下面。</p>
      <label>
        口令
        <input type="password" autoComplete="off" required value={key} onChange={(event) => setKey(event.target.value)} />
        <small>口令也存在这台电脑的 GameSight 文件夹里：config\local\web_key.json。每个浏览器只用进一次。</small>
      </label>
      <button type="submit" disabled={busy || !key.trim()}>进入</button>
      {problem && <p className="entry-problem" role="alert">{problem}</p>}
    </form>
  );
}

/** 要口令、这个浏览器又没进来过时，先不显示控制台。 */
export function EntryGate({ children }: { children: ReactNode }) {
  const [state, setState] = useState<"loading" | "open" | "closed">("loading");

  useEffect(() => {
    let active = true;
    request<{ signed_in: boolean; required: boolean }>("/api/web-session").then(
      (session) => active && setState(session.required && !session.signed_in ? "closed" : "open"),
      () => active && setState("open"), // 服务没开，或者后端还是旧版：控制台自己会说
    );
    return () => {
      active = false;
    };
  }, []);

  if (state === "loading") return null;
  if (state === "open") return children;
  return (
    <main className="entry-page">
      <h1>GameSight</h1>
      <h2>这个浏览器还没进来过</h2>
      <EntryForm onEntered={() => setState("open")} />
    </main>
  );
}
