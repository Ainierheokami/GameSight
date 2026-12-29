import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { defaultText, optionsOf } from "../src/runParams.ts";

test("有选项的参数用下拉，显示说明而不是内部的值", () => {
  const mode = { name: "mode", type: "text", default: "a", choices: { a: "甲模式（影响排名）", b: "乙模式" } };
  assert.deepEqual(optionsOf(mode), [["a", "甲模式（影响排名）"], ["b", "乙模式"]]);
  assert.equal(defaultText(mode), "默认：甲模式（影响排名）");
  assert.deepEqual(optionsOf({ name: "x", type: "text", choices: ["one"] }), [["one", "one"]]);
});

test("没有选项的用输入框，默认值照实写", () => {
  assert.deepEqual(optionsOf({ name: "n", type: "integer" }), []);
  assert.equal(defaultText({ name: "n", type: "integer" }), "不指定");
  assert.equal(defaultText({ name: "n", type: "integer", default: 0 }), "默认：0");
  assert.equal(defaultText({ name: "b", type: "boolean", default: false }), "默认：否");
});

test("货币战争的模式和难度排在最前，两种模式都写明影不影响职级", () => {
  const script = JSON.parse(readFileSync(new URL("../../workspace/games/starrail/scripts/starrail_script_cw_play.json", import.meta.url), "utf8"));
  assert.deepEqual(script.params.slice(0, 3).map((item) => item.name), ["mode", "goal", "difficulty"]);
  assert.match(defaultText(script.params[0]), /标准博弈.*能晋级/);
  assert.match(optionsOf(script.params[0])[1][1], /超频博弈.*不能晋级/);
});
