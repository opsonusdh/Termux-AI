export class ApiError extends Error {
  constructor(message, status = 0) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export async function api(path, options = {}) {
  const request = { ...options };
  request.headers = { Accept: "application/json", ...(options.headers || {}) };
  if (request.body !== undefined && typeof request.body !== "string") {
    request.headers["Content-Type"] = "application/json";
    request.body = JSON.stringify(request.body);
  }
  let fallbackController = null;
  let timeout = null;
  if (!request.signal) {
    if (typeof AbortSignal.timeout === "function") {
      request.signal = AbortSignal.timeout(15_000);
    } else if (typeof AbortController === "function") {
      fallbackController = new AbortController();
      request.signal = fallbackController.signal;
      timeout = setTimeout(() => fallbackController.abort(), 15_000);
    }
  }
  let response;
  try {
    response = await fetch(path, request);
  } finally {
    if (timeout) clearTimeout(timeout);
  }
  if (response.status === 204) return null;
  const contentType = response.headers.get("content-type") || "";
  const payload = contentType.includes("application/json")
    ? await response.json()
    : { error: await response.text() };
  if (response.status === 401 && typeof window !== "undefined") {
    window.location.assign("/auth");
  }
  if (!response.ok) {
    throw new ApiError(payload.error || `Request failed (${response.status})`, response.status);
  }
  return payload;
}

export function node(tag, className = "", text = undefined) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

export function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

export function iconButton(name, label, className = "") {
  const button = node("button", `icon-button ${className}`.trim());
  button.type = "button";
  button.setAttribute("aria-label", label);
  button.title = label;
  button.append(icon(name));
  return button;
}

const relativeFormatter = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
const timeFormatter = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });

export function relativeTime(timestamp) {
  const value = new Date(timestamp).getTime();
  if (!Number.isFinite(value)) return "";
  const seconds = Math.round((value - Date.now()) / 1000);
  const ranges = [
    [60, 1, "second"],
    [3600, 60, "minute"],
    [86400, 3600, "hour"],
    [604800, 86400, "day"],
    [Infinity, 604800, "week"],
  ];
  for (const [limit, divisor, unit] of ranges) {
    if (Math.abs(seconds) < limit) return relativeFormatter.format(Math.round(seconds / divisor), unit);
  }
  return "";
}

export function shortTime(timestamp) {
  const date = new Date(timestamp);
  return Number.isNaN(date.getTime()) ? "" : timeFormatter.format(date);
}

export async function copyText(text) {
  await navigator.clipboard.writeText(text);
}

export function errorMessage(error) {
  if (error?.name === "TimeoutError") return "The local server took too long to respond.";
  if (error instanceof ApiError) return error.message;
  return error?.message || "The local server could not be reached.";
}


export function sortedSessions(sessions) {
  return [...sessions].sort((a, b) => String(b.updated_at).localeCompare(String(a.updated_at)));
}

export function isBlankSession(session) {
  if (!session) return false;
  const messages = Array.isArray(session.messages) ? session.messages : [];
  return messages.length === 0 && Number(session.message_count || 0) === 0;
}


export function fileIcon(reference) {
  const path = String(reference?.path || reference || "").split(/[?#]/, 1)[0].toLowerCase();
  return /\.(?:avif|bmp|gif|heic|heif|jpe?g|png|svg|webp)$/.test(path) ? "image" : "file";
}


export function completedSessionIds(previousSessions, nextSessions) {
  const previous = new Map((previousSessions || []).map((session) => [session.id, session]));
  return (nextSessions || []).filter((session) => {
    const before = previous.get(session.id);
    if (!before || session.last_message_role !== "assistant" || session.last_message_display_only) return false;
    const newReply = String(before.last_message_id ?? "") !== String(session.last_message_id ?? "");
    const grew = Number(session.message_count || 0) > Number(before.message_count || 0);
    return newReply || grew;
  }).map((session) => session.id);
}
