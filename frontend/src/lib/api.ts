/**
 * fetch 封装。统一处理:
 *  - JWT token(localStorage 持久化)
 *  - 候选人侧 verified session(``X-Candidate-Session`` header,opt-in)
 *  - JSON Content-Type
 *  - 401 自动登出
 *  - 错误归一化为 ApiError
 *
 * FormData 不强制 JSON header,以支持 .lic 文件上传 / 语音录音上传。
 *
 * 候选人侧 session 是 opt-in 的:HR / 内部页面 fetchJSON 不带它,只有候选人侧
 * 接口在 init.candidateSession 显式传入。401 时的处理也分两种:
 *  - 带了 candidateSession 的请求:不清 JWT、不跳 /login,留给调用者处理
 *    (CandidateSession / VoiceSession 会清掉本地 session 并回到 invite 页)
 *  - 普通请求:沿用历史行为,清 JWT + 跳 /login
 */

const TOKEN_KEY = "shiguang-hr-token";

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function setToken(token: string | null) {
  if (token) localStorage.setItem(TOKEN_KEY, token);
  else localStorage.removeItem(TOKEN_KEY);
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public detail?: unknown,
  ) {
    super(message);
  }
}

export interface FetchJSONInit extends RequestInit {
  /** 候选人侧 verified session token —— 进 ``X-Candidate-Session`` header */
  candidateSession?: string;
}

export async function fetchJSON<T = unknown>(
  url: string,
  init: FetchJSONInit = {},
): Promise<T> {
  const { candidateSession, ...rest } = init;
  const token = getToken();
  const headers = new Headers(rest.headers);
  if (
    !headers.has("Content-Type") &&
    rest.body &&
    !(rest.body instanceof FormData)
  ) {
    headers.set("Content-Type", "application/json");
  }
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (candidateSession) headers.set("X-Candidate-Session", candidateSession);

  const res = await fetch(url, { ...rest, headers });
  if (res.status === 401) {
    // 候选人侧 401(session 过期 / 缺失)由调用方自己处理 —— 不能踢到 /login,
    // 候选人没有账号。
    if (!candidateSession) {
      setToken(null);
      if (location.pathname !== "/login") location.href = "/login";
    }
    throw new ApiError(401, "未授权");
  }
  if (!res.ok) {
    let detail: unknown = undefined;
    try {
      detail = await res.json();
    } catch {
      // 忽略解析失败,detail 保持 undefined
    }
    const msg =
      typeof detail === "object" && detail && "detail" in detail
        ? String((detail as { detail: unknown }).detail)
        : `HTTP ${res.status}`;
    throw new ApiError(res.status, msg, detail);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

/**
 * 触发简历原文件下载。
 *
 * 后端返回 ``Content-Disposition: attachment; filename*=UTF-8''...``,
 * 前端用 fetch + blob + a[download] 是因为我们的 token 在 localStorage
 * (Bearer header),不能像 cookie 那样靠浏览器自动带上 — 直接 a.href
 * 链到 /api/... 会丢 Authorization 头被 401 弹回登录。
 */
/**
 * 拉取简历原文件字节流。
 *
 * 按用途调用独立下载或预览接口；预览由后端校正 PDF MIME，避免
 * iframe 把 octet-stream 当作附件下载。fetch 本身不触发浏览器下载。
 * 用 fetch + Bearer header 而不是直接 a.href 链到 /api/...,是因为 token 在
 * localStorage,浏览器不会自动带上,直接链会被 401 弹回登录。
 */
async function fetchResumeBlob(id: string, purpose: "download" | "preview" = "download"): Promise<Blob> {
  const token = getToken();
  const res = await fetch(`/api/resumes/${id}/${purpose}`, {
    headers: token ? { Authorization: `Bearer ${token}` } : {},
  });
  if (res.status === 401) {
    setToken(null);
    if (location.pathname !== "/login") location.href = "/login";
    throw new ApiError(401, "未授权");
  }
  if (!res.ok) {
    let detail: unknown = undefined;
    try {
      detail = await res.json();
    } catch {
      // 二进制响应失败时通常没有 JSON body
    }
    const msg =
      typeof detail === "object" && detail && "detail" in detail
        ? String((detail as { detail: unknown }).detail)
        : `HTTP ${res.status}`;
    throw new ApiError(res.status, msg, detail);
  }
  return await res.blob();
}

/** 触发简历原文件下载。 */
export async function downloadResumeFile(
  id: string,
  filename: string,
): Promise<void> {
  const blob = await fetchResumeBlob(id);
  const url = URL.createObjectURL(blob);
  try {
    const a = document.createElement("a");
    a.href = url;
    a.download = filename || "resume";
    document.body.appendChild(a);
    a.click();
    a.remove();
  } finally {
    URL.revokeObjectURL(url);
  }
}

/**
 * 取简历原文件的 object URL,用于在线预览(iframe 内嵌)。
 * 调用方负责在关闭预览时 ``URL.revokeObjectURL(url)`` 释放。
 */
export async function fetchResumeBlobUrl(id: string): Promise<string> {
  const blob = await fetchResumeBlob(id, "preview");
  // 未知二进制类型进入 iframe 会触发下载，预览只允许已确认的 PDF。
  if (blob.type !== "application/pdf") {
    throw new ApiError(415, "该文件暂不支持在线预览，请使用下载按钮");
  }
  return URL.createObjectURL(blob);
}
