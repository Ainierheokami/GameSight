import { useEffect } from "react";
import type { Source } from "./App";
import { request } from "./http";

export const isRemote = (source: Source | null) => source?.kind === "remote";

/** 选着远程来源时，隔一会儿看一次它的状态（等对方同意、在看、停了）。 */
export function useRemoteStatus(selected: Source | null, onChange: (source: Source) => void) {
  const id = isRemote(selected) ? selected!.id : "";
  useEffect(() => {
    if (!id) return;
    let active = true;
    let timer = 0;
    const load = async () => {
      if (document.visibilityState === "visible") {
        try {
          const body = await request<{ selected: Source | null }>("/api/capture/status");
          if (active && body.selected?.id === id) onChange(body.selected);
        } catch {
          // 服务没响应时留着上次的状态，下一轮再看
        }
      }
      if (active) timer = window.setTimeout(() => void load(), 1500);
    };
    timer = window.setTimeout(() => void load(), 500);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [id, onChange]);
}
