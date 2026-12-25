import assert from "node:assert/strict";
import test from "node:test";
import { durationText, groupMetrics, isLiveRun, mergeRuns, metricText, numberText, outcomeOf, resolutionText, timeText } from "../src/runs.ts";
import { parseQuietInfo } from "../src/quietState.ts";

test("没有的数据说没读到，真正的 0 照实显示", () => {
  for (const missing of [null, undefined, NaN]) {
    assert.equal(durationText(missing), "没读到");
    assert.equal(numberText(missing), "没读到");
  }
  assert.equal(durationText(0), "0 秒");
  assert.equal(numberText(0, "点"), "0 点");
  assert.equal(metricText({ key: "hp", label: "血量", value: null, unit: "点" }), "没读到");
  assert.equal(metricText({ key: "wins", label: "胜利", value: 0, unit: "局" }), "0 局");
});

test("用时换算进位正确", () => {
  assert.equal(durationText(6.14), "6.1 秒");
  assert.equal(durationText(119.7), "2 分钟");
  assert.equal(durationText(3600 + 59 * 60), "1 小时 59 分");
});

test("时间按今天、昨天、日期分别写", () => {
  const now = new Date(2026, 0, 2, 12, 0);
  const at = (...parts) => new Date(...parts).getTime() / 1000;
  assert.equal(timeText(at(2026, 0, 2, 9, 5), now), "今天 09:05");
  assert.equal(timeText(at(2026, 0, 1, 23, 59), now), "昨天 23:59");
  assert.equal(timeText(at(2025, 11, 30, 8, 0), now), "2025 年 12 月 30 日 08:00");
  assert.equal(timeText(null, now), "时间未知");
});

test("步骤进度只对应本服务正在跑的那一次", () => {
  const run = { outcome: "running", run_id: "daily-2" };
  assert.equal(isLiveRun(run, { is_running: true, run_id: "daily-2" }), true);
  assert.equal(isLiveRun(run, { is_running: true, run_id: "daily-1" }), false);
  assert.equal(isLiveRun(run, { is_running: true }), false);
  assert.equal(isLiveRun(run, { is_running: false, run_id: "daily-2" }), false);
  assert.equal(outcomeOf(run).text, "运行中");
});

test("合并分页去重并按时间倒序，指标按组归类", () => {
  const merged = mergeRuns([{ run_id: "a", started_at: 1, outcome: "running" }], [{ run_id: "b", started_at: 2 }, { run_id: "a", started_at: 1, outcome: "failed" }]);
  assert.deepEqual(merged.map((run) => run.run_id), ["b", "a"]);
  assert.equal(merged[1].outcome, "failed");
  assert.deepEqual(groupMetrics([{ key: "a", group: "x" }, { key: "b" }, { key: "c", group: "x" }]).map((item) => [item.group, item.items.length]), [["x", 2], ["", 1]]);
});

test("求助的处理结果写明是谁", () => {
  assert.match(resolutionText({ by: "agent", resolution: "retry" }), /^助手/);
  assert.match(resolutionText({ by: "timeout", resolution: "timeout" }), /超时/);
  assert.match(resolutionText({ by: "timeout", resolution: "interrupted" }), /中途退出/);
  assert.match(resolutionText({ by: "user", resolution: "stopped" }), /被停止/);
});

test("安静模式：没有虚拟屏的说明原样带出来", () => {
  const quiet = { enabled: true, idle_seconds: 8, max_wait_seconds: 600, restore_mouse: true };
  assert.deepEqual(parseQuietInfo({ quiet, supported: true, problem: "没有虚拟屏" }), { settings: quiet, supported: true, problem: "没有虚拟屏" });
  assert.equal(parseQuietInfo({ quiet, supported: false, problem: "" }).supported, false);
  assert.equal(parseQuietInfo({}), null);
});
