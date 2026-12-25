import assert from "node:assert/strict";
import test from "node:test";
import { buildLinks, commonRunnables, groupByGame, scriptGroup } from "../src/relationGraph.ts";

const games = [{ id: "g", name: "游戏", launch_script: "launch" }];
const script = (id, steps = [], extra = {}) => ({ id, name: id, game_id: "g", scope: "game", steps, ...extra });
const custom = (expression) => ({ kind: "custom", params: { expression } });
const scripts = [
  script("daily", [
    { kind: "find_template", params: { template: "asset://ok", then_script: "" } },
    { kind: "if_text", params: { text: "x", then_script: "helper", else_script: "daily" } },
    custom('ensure_screen(screen="world", timeout_seconds=9)'),
    custom('retry_until(template="asset://icon", script_id="deep")'),
  ]),
  script("helper"),
  script("deep"),
  script("leaver"),
  script("launch", [{ kind: "run_script", params: { script_id: "daily" } }]),
  script("alone", [{ kind: "sleep", params: { seconds: "1" } }]),
];
const tasks = [{ id: "t", name: "任务", game_id: "g", scope: "game", enabled: true, scripts: [{ script_id: "daily", enabled: false }, "missing"] }];
const rules = { g: [{ id: "stage", name: "副本", kind: "page", texts: [], leave: ['run_script(script_id="leaver")'] }] };
const links = buildLinks(games, scripts, tasks, [], rules);

test("从普通步骤和自定义写法里都能找出引用", () => {
  const daily = links.scripts.get("daily");
  assert.deepEqual(daily.calls.map((item) => item.id), ["helper", "deep"]);
  assert.deepEqual(daily.assets, ["asset://ok", "asset://icon"]);
  assert.deepEqual(daily.screens, ["world"]);
  assert.deepEqual(daily.tasks, [{ id: "t", name: "任务", enabled: false }]);
  assert.deepEqual(links.assetUsers.get("asset://ok"), [{ id: "daily", name: "daily" }]);
});

test("启动、助手、单独的脚本分开", () => {
  const groups = Object.fromEntries(scripts.map((item) => [item.id, scriptGroup(links.scripts.get(item.id))]));
  assert.deepEqual(groups, { daily: "main", helper: "helper", deep: "helper", leaver: "auto", launch: "auto", alone: "loose" });
});

test("总览只在需要时才列单独的脚本", () => {
  const ids = (runs, own = tasks) => commonRunnables("g", own, scripts, links, new Map(runs)).map((item) => item.id);
  assert.deepEqual(ids([]), ["t"]);
  assert.deepEqual(ids([["alone", 3]]), ["t", "alone"]);
  assert.deepEqual(ids([], []), ["alone"]);
});

test("通用的和游戏已删除的各归一组，不会丢", () => {
  const items = [script("a"), script("b", [], { scope: "global", game_id: "" }), script("c", [], { game_id: "gone" })];
  assert.deepEqual(groupByGame(games, items).map((group) => group.items.map((item) => item.id)), [["a"], ["b"], ["c"]]);
});
