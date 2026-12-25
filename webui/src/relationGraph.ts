/** 任务、脚本、素材、画面规则之间谁用了谁。只从已有的配置里推出来，不另存。 */

export type LinkedStep = { kind: string; params: Record<string, string> };
export type LinkedScript = { id: string; game_id: string; name: string; scope: "global" | "game"; steps: LinkedStep[] };
export type LinkedTask = {
  id: string;
  game_id: string;
  name: string;
  enabled: boolean;
  scope: "global" | "game";
  scripts: (string | { script_id: string; enabled: boolean })[];
};
export type LinkedGame = {
  id: string;
  name: string;
  launch_script?: string;
  stamina_sync_script?: string;
  stamina_exit_script?: string;
};
export type StaminaTargets = { game_id: string; target_options: { label: string; script_id: string }[] };
export type ScreenRule = {
  id: string;
  name: string;
  kind: "page" | "popup" | "wait" | "stop";
  reason?: string;
  forbidden?: boolean;
  texts: string[];
  leave: string[];
  /** 从这里能直接去的画面 id */
  go?: string[];
  /** 能不能当「回到……」的目标；旧后端没有这个字段 */
  destination?: boolean;
  /** false：文字还没在真机上核对过 */
  calibrated?: boolean;
};

/** 能选来当目标的画面；旧后端没说哪些能去时只给大世界。 */
export const destinationsOf = (rules: ScreenRule[]): ScreenRule[] =>
  rules.some((rule) => rule.destination !== undefined) ? rules.filter((rule) => rule.destination) : rules.filter((rule) => rule.id === "world");

export type ScriptLinks = {
  tasks: { id: string; name: string; enabled: boolean }[];
  callers: { id: string; name: string }[];
  calls: { id: string; name: string }[];
  /** 不靠任务、由系统自动用到的场合 */
  autoUses: string[];
  assets: string[];
  screens: string[];
};
export type ScriptGroup = "main" | "loose" | "auto" | "helper";
export type Links = { scripts: Map<string, ScriptLinks>; assetUsers: Map<string, { id: string; name: string }[]> };

export const scriptIdOf = (item: LinkedTask["scripts"][number]) => (typeof item === "string" ? item : item.script_id);

const ARGUMENT = /(\w+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^,)\s]+))/g;
const argumentsOf = (expression: string): [string, string][] =>
  [...expression.matchAll(ARGUMENT)].map((match) => [match[1], match[2] ?? match[3] ?? match[4] ?? ""]);

const entriesOf = (step: LinkedStep): { kind: string; entries: [string, string][] } =>
  step.kind === "custom"
    ? { kind: (step.params.expression ?? "").match(/^\w+/)?.[0] ?? "", entries: argumentsOf(step.params.expression ?? "") }
    : { kind: step.kind, entries: Object.entries(step.params) };

const isScriptKey = (key: string) => key === "script" || key === "script_id" || key.endsWith("_script");
const pushOnce = <T>(list: T[], item: T, same: (other: T) => boolean) => {
  if (!list.some(same)) list.push(item);
};

export function buildLinks(
  games: LinkedGame[],
  scripts: LinkedScript[],
  tasks: LinkedTask[],
  stamina: StaminaTargets[],
  screens: Record<string, ScreenRule[]>
): Links {
  const links = new Map<string, ScriptLinks>(
    scripts.map((script) => [script.id, { tasks: [], callers: [], calls: [], autoUses: [], assets: [], screens: [] }])
  );
  const names = new Map(scripts.map((script) => [script.id, script.name || script.id]));
  const assetUsers: Links["assetUsers"] = new Map();

  for (const script of scripts) {
    const own = links.get(script.id)!;
    for (const step of script.steps) {
      const { kind, entries } = entriesOf(step);
      for (const [key, value] of entries) {
        if (isScriptKey(key) && value !== script.id && links.has(value)) {
          pushOnce(own.calls, { id: value, name: names.get(value)! }, (other) => other.id === value);
          pushOnce(links.get(value)!.callers, { id: script.id, name: names.get(script.id)! }, (other) => other.id === script.id);
        }
        if (kind === "ensure_screen" && key === "screen") {
          for (const id of value.split("|").map((item) => item.trim()).filter(Boolean)) pushOnce(own.screens, id, (other) => other === id);
        }
        for (const [asset] of value.matchAll(/asset:\/\/[^\s"'|,]+/g)) {
          pushOnce(own.assets, asset, (other) => other === asset);
          const users = assetUsers.get(asset) ?? [];
          pushOnce(users, { id: script.id, name: names.get(script.id)! }, (other) => other.id === script.id);
          assetUsers.set(asset, users);
        }
      }
    }
  }
  for (const task of tasks) {
    for (const item of task.scripts) {
      const enabled = typeof item === "string" || item.enabled !== false;
      const target = links.get(scriptIdOf(item));
      if (target) pushOnce(target.tasks, { id: task.id, name: task.name || task.id, enabled }, (other) => other.id === task.id);
    }
  }
  const auto = (scriptId: string | undefined, text: string) => {
    const target = scriptId ? links.get(scriptId) : undefined;
    if (target) pushOnce(target.autoUses, text, (other) => other === text);
  };
  for (const game of games) {
    auto(game.launch_script, `启动${game.name}`);
    auto(game.stamina_sync_script, "同步体力");
    auto(game.stamina_exit_script, "清体力中断后退出");
  }
  for (const item of stamina) for (const option of item.target_options) auto(option.script_id, `清体力去「${option.label}」`);
  for (const rules of Object.values(screens)) {
    for (const rule of rules) {
      for (const [key, value] of rule.leave.flatMap(argumentsOf)) if (isScriptKey(key)) auto(value, `离开画面「${rule.name}」`);
    }
  }
  return { scripts: links, assetUsers };
}

/** 按谁在用来分：任务里的、单独的、系统会自动用的、只被别的脚本调用的。 */
export const scriptGroup = (links: ScriptLinks | undefined): ScriptGroup => {
  if (links?.tasks.length) return "main";
  if (!links) return "loose";
  if (links.autoUses.length) return "auto";
  return links.callers.length ? "helper" : "loose";
};

export const SCRIPT_GROUPS: { id: ScriptGroup; label: string; hint: string }[] = [
  { id: "main", label: "任务里的", hint: "任务会按顺序跑它们" },
  { id: "loose", label: "单独的", hint: "没放进任务，要用时单独运行" },
  { id: "auto", label: "自动用到", hint: "启动游戏、清体力时系统会跑" },
  { id: "helper", label: "助手脚本", hint: "只被别的脚本调用，平时不用管" },
];

/** 按游戏归类，不属于任何游戏的放最后。 */
export function groupByGame<T extends { game_id: string; scope: "global" | "game" }>(
  games: LinkedGame[],
  items: T[]
): { id: string; name: string; items: T[] }[] {
  const known = new Set(games.map((game) => game.id));
  const groups = games.map((game) => ({
    id: game.id,
    name: game.name || game.id,
    items: items.filter((item) => item.scope !== "global" && item.game_id === game.id),
  }));
  const shared = items.filter((item) => item.scope === "global");
  const orphans = items.filter((item) => item.scope !== "global" && !known.has(item.game_id));
  if (shared.length) groups.push({ id: ":global", name: "通用（不限游戏）", items: shared });
  if (orphans.length) groups.push({ id: ":orphan", name: "所属游戏已删除", items: orphans });
  return groups.filter((group) => group.items.length);
}

/** 总览上的常用任务：最近跑得多的排前面。单独的脚本只有最近跑过、或一个任务都没有时才列。 */
export function commonRunnables(
  gameId: string,
  tasks: LinkedTask[],
  scripts: LinkedScript[],
  links: Links,
  runsByTarget: Map<string, number>,
  limit = 4
): { kind: "tasks" | "scripts"; id: string; name: string }[] {
  const often = (a: { id: string }, b: { id: string }) => (runsByTarget.get(b.id) ?? 0) - (runsByTarget.get(a.id) ?? 0);
  const ownTasks = tasks.filter((task) => task.scope !== "global" && task.game_id === gameId && task.enabled && task.scripts.length);
  const loose = scripts.filter((script) => {
    const usable = script.scope !== "global" && script.game_id === gameId && script.steps.length > 0;
    return usable && scriptGroup(links.scripts.get(script.id)) === "loose" && (!ownTasks.length || runsByTarget.has(script.id));
  });
  return [
    ...ownTasks.sort(often).map((task) => ({ kind: "tasks" as const, id: task.id, name: task.name || task.id })),
    ...loose.sort(often).map((script) => ({ kind: "scripts" as const, id: script.id, name: script.name || script.id })),
  ].slice(0, limit);
}
