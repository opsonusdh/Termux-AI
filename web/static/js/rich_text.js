import { icon, iconButton, node } from "./utils.js";

const LIVE_NONCE_PLACEHOLDER = "__ORION_LIVE_CSP_NONCE__";
const THEME_TOKENS = [
  "primary", "primary-dark", "secondary", "canvas", "surface", "surface-inset",
  "ink", "text", "muted", "line", "line-strong", "focus", "warning", "on-primary",
  "on-primary-dark", "on-dark", "font-body", "font-display", "font-mono",
  "radius-small", "radius-medium", "radius-large",
];

/** Insert HTML that was parsed and sanitized by the Python web adapter. */
export function renderRichText(container, sanitizedHtml, fallback = "") {
  container.replaceChildren();
  if (sanitizedHtml) container.innerHTML = sanitizedHtml;
  else container.append(node("p", "", String(fallback || "")));
  enhanceRichText(container);
}

export function syncLivePreviewThemes() {
  const style = getComputedStyle(document.documentElement);
  const tokens = Object.fromEntries(THEME_TOKENS.map((name) => [name, style.getPropertyValue(`--${name}`).trim()]));
  const colorScheme = document.querySelector('meta[name="color-scheme"]')?.content === "light dark"
    ? (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light")
    : document.querySelector('meta[name="color-scheme"]')?.content;
  document.querySelectorAll("iframe.html-live-frame").forEach((frame) => {
    frame.contentWindow?.postMessage({ type: "orion-theme", tokens, colorScheme }, "*");
  });
}

function syncPreviewFullscreenButtons() {
  document.querySelectorAll(".html-live").forEach((figure) => {
    const button = figure.querySelector(".html-live-maximize");
    if (!button) return;
    const active = document.fullscreenElement === figure || figure.dataset.expanded === "true";
    button.setAttribute("aria-label", active ? "Exit fullscreen preview" : "Maximize live preview");
    button.setAttribute("aria-pressed", String(active));
    button.title = active ? "Exit fullscreen" : "Fullscreen";
    button.querySelector("use").setAttribute("href", active ? "#i-collapse" : "#i-expand");
    const frame = figure.querySelector("iframe");
    if (!active && frame?.dataset.liveHeight) frame.style.height = `${frame.dataset.liveHeight}px`;
  });
}

async function togglePreviewFullscreen(button) {
  const figure = button.closest(".html-live");
  if (!figure) return;
  if (document.fullscreenElement === figure) {
    await document.exitFullscreen();
  } else if (figure.dataset.expanded === "true") {
    delete figure.dataset.expanded;
  } else if (typeof figure.requestFullscreen === "function") {
    try { await figure.requestFullscreen(); }
    catch { figure.dataset.expanded = "true"; }
  } else {
    figure.dataset.expanded = "true";
  }
  syncPreviewFullscreenButtons();
  button.focus();
}

window.addEventListener("message", (event) => {
  const data = event.data;
  if (event.origin !== "null" || !data || data.type !== "orion-live-size" || typeof data.channel !== "string") return;
  const height = Number(data.height);
  if (!Number.isFinite(height) || height <= 0) return;
  const frame = Array.from(document.querySelectorAll("iframe.html-live-frame[data-live-channel]")).find((candidate) => (
    candidate.contentWindow === event.source && candidate.dataset.liveChannel === data.channel
  ));
  if (!frame) return;
  const pixels = Math.min(Math.ceil(height), 8000000);
  frame.dataset.liveHeight = String(pixels);
  if (!frame.closest(".html-live")?.matches(":fullscreen, [data-expanded=true]")) {
    frame.style.height = `${pixels}px`;
  }
});

document.addEventListener("fullscreenchange", syncPreviewFullscreenButtons);
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  const figure = document.querySelector('.html-live[data-expanded="true"]');
  if (!figure) return;
  delete figure.dataset.expanded;
  syncPreviewFullscreenButtons();
  figure.querySelector(".html-live-maximize")?.focus();
});

function prepareLivePreviews(container) {
  const nonce = document.querySelector("script[data-orion-csp]")?.nonce || "";
  container.querySelectorAll("iframe[data-live-doc]").forEach((frame) => {
    const caption = frame.closest(".html-live")?.querySelector(".html-live-label");
    if (caption && !caption.querySelector(".html-live-maximize")) {
      const maximize = iconButton("expand", "Maximize live preview", "html-live-maximize");
      maximize.setAttribute("aria-pressed", "false");
      maximize.addEventListener("click", () => togglePreviewFullscreen(maximize));
      caption.replaceChildren(node("span", "html-live-title", "Live preview"), maximize);
    }
    if (!nonce) {
      const error = node("p", "html-live-error", "The live preview could not be authorized. Reload the page to try again.");
      error.setAttribute("role", "alert");
      frame.replaceWith(error);
      return;
    }
    // Replace only the CSP occurrence. The bootstrap and model scripts are
    // handled below, so literal placeholder text in user content is untouched.
    let documentSource = frame.dataset.liveDoc.replace(`nonce-${LIVE_NONCE_PLACEHOLDER}`, `nonce-${nonce}`);
    // Every script needs the embedding page's nonce because srcdoc inherits
    // its CSP. The sandbox and the preview's second CSP remain restrictive.
    documentSource = documentSource.replace(/<script\b([^>]*)>/gi, (_match, attributes) => {
      const clean = attributes.replace(/\snonce\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, "");
      return `<script nonce="${nonce}"${clean}>`;
    });
    frame.addEventListener("load", syncLivePreviewThemes, { once: true });
    frame.srcdoc = documentSource;
    delete frame.dataset.liveDoc;
  });
}

function prepareMath(container) {
  if (!window.katex) return;
  container.querySelectorAll(".math").forEach((element) => {
    const displayMode = element.tagName === "DIV";
    const source = displayMode
      ? element.textContent.replace(/^\$\$\n?/, "").replace(/\n?\$\$$/, "")
      : element.textContent.slice(2, -2);
    window.katex.render(source, element, { displayMode, throwOnError: false });
  });
}

function enhanceRichText(container) {
  prepareMath(container);
  prepareLivePreviews(container);
  container.querySelectorAll("a").forEach((anchor) => {
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer nofollow";
  });

  container.querySelectorAll("pre").forEach((pre) => {
    const wrapper = node("div", "code-block");
    const code = pre.querySelector("code");
    const language = [...(code?.classList || [])]
      .find((name) => name.startsWith("language-"))
      ?.replace("language-", "");
    const labelText = pre.dataset.liveLimit
      ? `${language || "code"} — preview over ${pre.dataset.liveLimit}; source only`
      : (language || "code");
    const label = node("span", "code-language", labelText);
    const copy = node("button", "copy-code");
    copy.type = "button";
    copy.dataset.copyCode = "";
    copy.setAttribute("aria-label", "Copy code");
    copy.title = "Copy code";
    copy.append(icon("copy"));
    pre.tabIndex = 0;
    pre.setAttribute("role", "region");
    pre.setAttribute("aria-label", `${language || "Code"} block`);
    pre.replaceWith(wrapper);
    wrapper.append(label, copy, pre);
  });

  container.querySelectorAll("table").forEach((table) => {
    const scroller = node("div", "table-scroll");
    scroller.tabIndex = 0;
    scroller.setAttribute("role", "region");
    scroller.setAttribute("aria-label", "Scrollable data table");
    table.replaceWith(scroller);
    scroller.append(table);
  });
}
