import { useEffect, useState } from "react";
import { loadFailure, request, type Loaded } from "./http";
import type { ScreenRule } from "./relationGraph";

export type ScreensByGame = Record<string, Loaded<ScreenRule[]>>;

type ApiScreen = {
  id: string;
  name: string;
  kind: ScreenRule["kind"];
  reason?: string;
  forbidden?: boolean;
  texts?: string[];
  leave?: string[];
  go?: string[];
  destination?: boolean;
  calibrated?: boolean;
};

/** 每个游戏的画面规则。规则只在工作区文件里改，进页面读一次、重新扫描时再读。 */
export function useScreens(gameIds: string[], refreshKey: unknown): ScreensByGame {
  const [screens, setScreens] = useState<ScreensByGame>({});
  const ids = gameIds.join("\n");
  useEffect(() => {
    let active = true;
    for (const id of ids ? ids.split("\n") : []) {
      request<{ screens: ApiScreen[] }>(`/api/games/${encodeURIComponent(id)}/screens`)
        .then(
          (body): Loaded<ScreenRule[]> => ({
            state: "ready",
            data: body.screens.map((rule) => ({ ...rule, texts: rule.texts ?? [], leave: rule.leave ?? [] })),
          }),
          loadFailure
        )
        .then((next) => {
          if (active) setScreens((old) => ({ ...old, [id]: next }));
        });
    }
    return () => {
      active = false;
    };
  }, [ids, refreshKey]);
  return screens;
}
