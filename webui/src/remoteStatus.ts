import { useEffect } from "react";
import type { Source } from "./App";
import { request } from "./http";

export const isRemote = (source: Source | null) => source?.kind === "remote";

/** 服务那边用的画面和网页上记的不一样时要换；远程的还要一直更新状态（等对方同意、在看、停了）。 */
export const shouldFollow = (known: Source | null, now: Source | null) => (known?.id ?? "") !== (now?.id ?? "") || isRemote(now);

/** 画面来源不只在这个网页上选：脚本会换窗口，agent 会选上对方的电脑，重连后编号也会变，所以一直跟着。 */
export function useSelectedSource(selected: Source | null, onChange: (source: Source | null) => void) {
  const id = selected?.id ?? "";
  const remote = isRemote(selected);
  useEffect(() => {
    let active = true;
    let timer = 0;
    const load = async () => {
      if (document.visibilityState === "visible") {
        try {
          const body = await request<{ selected: Source | null }>("/api/capture/status");
          if (active && shouldFollow(id ? ({ id } as Source) : null, body.selected)) onChange(body.selected);
        } catch {
          // 服务没响应时留着上次的状态，下一轮再看
        }
      }
      if (active) timer = window.setTimeout(() => void load(), remote ? 1500 : 2500);
    };
    timer = window.setTimeout(() => void load(), 500);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [id, remote, onChange]);
}
