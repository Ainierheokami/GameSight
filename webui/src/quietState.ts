import { durationText } from "./runs.ts";

export type QuietSettings = { enabled: boolean; idle_seconds: number; max_wait_seconds: number; restore_mouse: boolean };
export type QuietStatus = { enabled: boolean; waiting: boolean; reason?: string | null; waited_seconds?: number | null };

export const QUIET_DEFAULTS: QuietSettings = { enabled: true, idle_seconds: 8, max_wait_seconds: 600, restore_mouse: true };

const isRecord = (value: unknown): value is Record<string, unknown> => typeof value === "object" && value !== null;

export function parseQuietSettings(body: unknown): QuietSettings | null {
  const raw = isRecord(body) && isRecord(body.quiet) ? body.quiet : isRecord(body) && isRecord(body.settings) ? body.settings : body;
  if (!isRecord(raw) || typeof raw.enabled !== "boolean") return null;
  const seconds = (value: unknown, fallback: number) => (typeof value === "number" && Number.isFinite(value) ? value : fallback);
  return {
    enabled: raw.enabled,
    idle_seconds: seconds(raw.idle_seconds, QUIET_DEFAULTS.idle_seconds),
    max_wait_seconds: seconds(raw.max_wait_seconds, QUIET_DEFAULTS.max_wait_seconds),
    restore_mouse: typeof raw.restore_mouse === "boolean" ? raw.restore_mouse : QUIET_DEFAULTS.restore_mouse,
  };
}

/** problem：现在为什么用不了（没有虚拟屏），空串就是能用；supported 为 false 是这台机器没有安静模式。 */
export type QuietInfo = { settings: QuietSettings; supported: boolean; problem: string };

export function parseQuietInfo(body: unknown): QuietInfo | null {
  const settings = parseQuietSettings(body);
  if (!settings || !isRecord(body)) return null;
  return { settings, supported: body.supported !== false, problem: typeof body.problem === "string" ? body.problem : "" };
}

export const quietWaitingText = (quiet: QuietStatus): string => {
  const waited = typeof quiet.waited_seconds === "number" ? `，已等 ${durationText(Math.floor(quiet.waited_seconds))}` : "";
  return `${quiet.reason || "你正在用电脑"}${waited}`;
};
