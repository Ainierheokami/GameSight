export class HttpError extends Error {
  status: number;
  /** 接口本身不存在：页面比后端新，后端还没更新或没重启 */
  missingApi: boolean;

  constructor(status: number, message: string, missingApi: boolean) {
    super(message);
    this.status = status;
    this.missingApi = missingApi;
  }
}

const errorText = (detail: unknown, fallback: string): string => {
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail)) {
    const lines = detail.map((item) => (item && typeof item === "object" && "msg" in item ? String(item.msg) : "")).filter(Boolean);
    if (lines.length) return lines.join("；");
  }
  return fallback;
};

export async function request<T>(url: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(url, init);
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new HttpError(0, "连不上 GameSight 服务", false);
  }
  const text = await response.text();
  let body: unknown;
  try {
    body = JSON.parse(text);
  } catch {
    body = undefined;
  }
  if (!response.ok) {
    const detail = body && typeof body === "object" && "detail" in body ? body.detail : undefined;
    // FastAPI 对不存在的路径固定回 Not Found / Method Not Allowed；业务上的 404 会带自己的说明
    const missing =
      (response.status === 404 && (detail === "Not Found" || detail === undefined)) ||
      (response.status === 405 && (detail === "Method Not Allowed" || detail === undefined));
    throw new HttpError(response.status, errorText(detail, `服务返回错误 ${response.status}`), missing);
  }
  if (body === undefined) throw new HttpError(response.status, "服务返回的内容看不懂", false);
  return body as T;
}

export const sendJson = <T>(url: string, method: "POST" | "PUT", body: unknown) =>
  request<T>(url, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

/** 一次读取的结果：读取中、读到了、后端没有这个接口、读取失败，四种要分开说。 */
export type Loaded<T> =
  | { state: "loading" }
  | { state: "ready"; data: T }
  | { state: "outdated" }
  | { state: "failed"; message: string };

export const loadFailure = (error: unknown): { state: "outdated" } | { state: "failed"; message: string } =>
  error instanceof HttpError && error.missingApi
    ? { state: "outdated" }
    : { state: "failed", message: error instanceof Error ? error.message : String(error) };

export const isAbort = (error: unknown) => error instanceof DOMException && error.name === "AbortError";
