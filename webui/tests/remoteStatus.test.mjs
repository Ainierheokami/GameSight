import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { stripTypeScriptTypes } from "node:module";

// 只取判断那几行：整个文件要在浏览器里跑
const code = readFileSync(new URL("../src/remoteStatus.ts", import.meta.url), "utf8");
const part = stripTypeScriptTypes(code.slice(code.indexOf("export const isRemote"), code.indexOf("/** 画面来源不只")));
const { shouldFollow } = await import(`data:text/javascript,${encodeURIComponent(part)}`);

const local = { id: "window:1", kind: "window" };
const remote = (id) => ({ id: `remote:${id}`, kind: "remote" });

test("别处选上了对方的电脑，网页跟着换过去", () => {
  assert.equal(shouldFollow(null, remote("a")), true);
  assert.equal(shouldFollow(local, remote("a")), true);
});

test("重连后编号变了、用完放开了，都不留在旧画面上", () => {
  assert.equal(shouldFollow(remote("a"), remote("b")), true);
  assert.equal(shouldFollow(remote("a"), null), true);
});

test("同一台的状态一直更新，本机窗口没换就不动", () => {
  assert.equal(shouldFollow(remote("a"), remote("a")), true);
  assert.equal(shouldFollow(local, local), false);
  assert.equal(shouldFollow(null, null), false);
});
