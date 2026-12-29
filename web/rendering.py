"""Python-owned Markdown and explicitly sandboxed live-preview rendering."""
from __future__ import annotations

from html import escape
import re
import secrets

import bleach
import mistune
from mistune.plugins.math import (
    math,
    math_in_list,
    math_in_quote,
    render_block_math,
    render_inline_math,
)


MAX_LIVE_HTML_BYTES = 128 * 1024
LIVE_LIMIT_LABEL = f"{MAX_LIVE_HTML_BYTES // 1024} KB"
LIVE_NONCE_PLACEHOLDER = "__ORION_LIVE_CSP_NONCE__"

_LIVE_TOKENS = """
:root {
  color-scheme: light dark;
  --light-primary: #2b5b84; --light-primary-dark: #1e4160; --light-secondary: #4a6b46;
  --dark-primary: #639cd9; --dark-primary-dark: #4378b0; --dark-secondary: #7fa67a;
  --primary: var(--light-primary); --primary-dark: var(--light-primary-dark); --secondary: var(--light-secondary);
  --canvas: #f1f3f4; --surface: #f8f9fa; --surface-inset: #eef0f2;
  --ink: #1a1d20; --text: #1a1d20; --muted: #5c646d;
  --line: rgb(26 29 32 / 14%); --line-strong: rgb(26 29 32 / 28%);
  --focus: #1e4160; --warning: #1e4160;
  --on-primary: #ffffff; --on-primary-dark: #ffffff; --on-dark: #ffffff;
  --font-body: "IBM Plex Sans", system-ui, sans-serif;
  --font-display: "Sofia Sans Condensed", system-ui, sans-serif;
  --font-mono: "IBM Plex Mono", ui-monospace, monospace;
  --radius-small: 4px; --radius-medium: 7px; --radius-large: 10px;
}
@media (prefers-color-scheme: dark) {
  :root {
    --primary: var(--dark-primary); --primary-dark: var(--dark-primary-dark); --secondary: var(--dark-secondary);
    --canvas: #0f1114; --surface: #1c1f24; --surface-inset: #24282e;
    --ink: #e6e8eb; --text: #e6e8eb; --muted: #9299a3;
    --line: rgb(230 232 235 / 14%); --line-strong: rgb(230 232 235 / 28%);
    --focus: #639cd9; --warning: #639cd9;
    --on-primary: #111311; --on-primary-dark: #ffffff; --on-dark: #111311;
  }
}
"""

_LIVE_BASE_CSS = """
*, *::before, *::after { box-sizing: border-box; }
html, body { margin: 0; min-height: 0; overflow-x: clip; }
body { padding: 16px; background: var(--canvas); color: var(--text); font: 16px/1.55 var(--font-body); }
button, input, textarea, select { font: inherit; }
button, select, input[type="checkbox"], input[type="radio"] { cursor: pointer; }
h1, h2, h3 { color: var(--ink); font-family: var(--font-display); line-height: 1.2; }
a { color: var(--secondary); }
:focus-visible { outline: 3px solid var(--focus); outline-offset: 3px; }
.stack { display: grid; gap: 12px; }
.row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.muted { color: var(--muted); }
.primary-button, .secondary-button { min-height: 42px; padding: 8px 14px; border: 1px solid var(--primary); border-radius: var(--radius-medium); font-weight: 600; }
.primary-button { background: var(--primary); color: var(--on-primary); }
.secondary-button { border-color: var(--line-strong); background: var(--surface-inset); color: var(--ink); }
.primary-button:hover { background: var(--primary-dark); color: var(--on-primary-dark); }
.orion-input { min-height: 42px; padding: 8px 10px; border: 1px solid var(--line-strong); border-radius: var(--radius-medium); background: var(--surface-inset); color: var(--ink); }
img, svg, canvas, video { max-width: 100%; }
table { width: 100%; border-collapse: collapse; }
th, td { padding: 8px; border-bottom: 1px solid var(--line); text-align: left; }
@media (prefers-reduced-motion: reduce) { *, *::before, *::after { animation: none !important; transition: none !important; } }
"""

_LIVE_BOOTSTRAP = """
(function () {
  const names = ['primary', 'primary-dark', 'secondary', 'canvas', 'surface', 'surface-inset',
    'ink', 'text', 'muted', 'line', 'line-strong', 'focus', 'warning', 'on-primary',
    'on-primary-dark', 'on-dark', 'font-body', 'font-display', 'font-mono',
    'radius-small', 'radius-medium', 'radius-large'];
  const channel = '__ORION_LIVE_CHANNEL__';
  let lastHeight = 0;
  function reportSize() {
    if (!document.body) return;
    const height = Math.ceil(Math.max(document.body.scrollHeight, document.body.offsetHeight));
    if (height > 0 && height !== lastHeight) {
      lastHeight = height;
      window.parent.postMessage({ type: 'orion-live-size', channel, height }, '*');
    }
  }
  function observeSize() {
    reportSize();
    if (typeof ResizeObserver === 'function') {
      const observer = new ResizeObserver(reportSize);
      observer.observe(document.body);
    }
    window.addEventListener('resize', reportSize);
    window.addEventListener('load', reportSize, { once: true });
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(reportSize);
    requestAnimationFrame(reportSize);
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', observeSize, { once: true });
  } else {
    observeSize();
  }
  window.addEventListener('message', function (event) {
    if (event.source !== window.parent || !event.data || event.data.type !== 'orion-theme') return;
    for (const name of names) {
      const value = event.data.tokens && event.data.tokens[name];
      if (typeof value === 'string') document.documentElement.style.setProperty('--' + name, value);
    }
    if (event.data.colorScheme === 'light' || event.data.colorScheme === 'dark') {
      document.documentElement.style.colorScheme = event.data.colorScheme;
    }
    requestAnimationFrame(reportSize);
  });
}());
"""

_LIVE_CSP = (
    # External subresources over HTTPS (CDN scripts, stylesheets, fonts,
    # images) are deliberately allowed; scripted fetch()/XHR and form
    # submission stay blocked, and the sandbox keeps the origin opaque.
    "default-src 'none'; "
    f"script-src 'nonce-{LIVE_NONCE_PLACEHOLDER}' https:; "
    "style-src 'unsafe-inline' https:; img-src data: blob: https:; font-src data: https:; "
    "connect-src 'none'; form-action 'none'; object-src 'none'; base-uri 'none'"
)


def _live_document(source: str, channel: str = "preview") -> str:
    """Wrap untrusted markup with restrictive CSP and Orion's theme bridge."""
    bootstrap = _LIVE_BOOTSTRAP.replace("__ORION_LIVE_CHANNEL__", channel)
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<meta http-equiv=\"Content-Security-Policy\" content=\"{escape(_LIVE_CSP, quote=True)}\">"
        f"<style>{_LIVE_TOKENS}{_LIVE_BASE_CSS}</style>"
        f"<script nonce=\"{LIVE_NONCE_PLACEHOLDER}\">{bootstrap}</script>"
        "</head><body>"
        + str(source or "")
        + "</body></html>"
    )


class _OrionRenderer(mistune.HTMLRenderer):
    def block_code(self, code: str, info=None) -> str:
        language = (str(info or "").strip().split(maxsplit=1) or [""])[0].casefold()
        if language != "html-live":
            return super().block_code(code, info)
        if len(code.encode("utf-8")) > MAX_LIVE_HTML_BYTES:
            # Oversized source remains visible but is never executed.
            return (
                f'<pre data-live-limit="{LIVE_LIMIT_LABEL}"><code class="language-html-live">'
                + escape(code)
                + "</code></pre>"
            )
        channel = secrets.token_urlsafe(12)
        document = _live_document(code, channel)
        return (
            '<figure class="html-live">'
            '<figcaption class="html-live-label">Live preview</figcaption>'
            '<iframe class="html-live-frame" title="Sandboxed live HTML preview" '
            'sandbox="allow-scripts allow-forms allow-modals" loading="lazy" '
            f'referrerpolicy="no-referrer" data-live-channel="{channel}" '
            f'data-live-doc="{escape(document, quote=True)}"></iframe>'
            '</figure>'
        )


_BRACKET_BLOCK_MATH_PATTERN = (
    r"^ {0,3}\\\[(?P<bracket_math_single>[^\n]*?)\\\][ \t]*(?:\n|$)|"
    r"^ {0,3}\\\[[ \t]*\n(?P<bracket_math_multi>[\s\S]*?)\n\\\][ \t]*(?:\n|$)"
)
_DOLLAR_INLINE_MATH_PATTERN = (
    r"\$\$(?P<display_math_text>(?:[^$\\]|\\.)*?)\$\$|"
    r"\$(?P<backtick_math_marker>`+)(?P<backtick_math_text>[\s\S]*?)(?P=backtick_math_marker)\$|"
    r"\$(?!\$)(?!\s)(?P<math_text>(?:[^$\\\n]|\\.)+?)(?<!\s)\$(?!\d)"
)
_BRACKET_INLINE_MATH_PATTERN = (
    r"\\\((?P<bracket_inline_math>(?:[^\\\n]|\\.)+?)\\\)|"
    r"\\\[(?P<bracket_display_math>(?:[^\\]|\\.)+?)\\\]"
)


def _parse_bracket_block_math(block, match, state):
    text = match.group("bracket_math_single")
    if text is None:
        text = match.group("bracket_math_multi")
    state.append_token({"type": "block_math", "raw": text})
    return match.end()


def _parse_bracket_inline_math(inline, match, state):
    text = match.group("bracket_inline_math")
    kind = "inline_math"
    if text is None:
        text = match.group("bracket_display_math")
        kind = "block_math"
    state.append_token({"type": kind, "raw": text})
    return match.end()


def _math(md):
    """Support dollar and backslash LaTeX delimiters in Markdown containers."""
    math(md)
    md.inline.specification["inline_math"] = _DOLLAR_INLINE_MATH_PATTERN
    math_in_list(md)
    math_in_quote(md)
    md.block.register(
        "bracket_block_math", _BRACKET_BLOCK_MATH_PATTERN,
        _parse_bracket_block_math, before="list",
    )
    md.block.insert_rule(md.block.list_rules, "bracket_block_math", before="list")
    md.block.insert_rule(md.block.block_quote_rules, "bracket_block_math", before="list")
    md.inline.register(
        "backslash_math", _BRACKET_INLINE_MATH_PATTERN,
        _parse_bracket_inline_math, before="escape",
    )
    md.renderer.register("block_math", render_block_math)
    md.renderer.register("inline_math", render_inline_math)


_MARKDOWN = mistune.create_markdown(
    renderer=_OrionRenderer(escape=True),
    escape=True,
    hard_wrap=True,
    plugins=("table", "strikethrough", _math),
)
_ALLOWED_TAGS = {
    "p", "br", "hr", "blockquote", "pre", "code", "div", "span",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "ul", "ol", "li", "strong", "em", "del", "a",
    "table", "thead", "tbody", "tr", "th", "td",
    "figure", "figcaption", "iframe",
}
_LANGUAGE_CLASS = re.compile(r"^language-[A-Za-z0-9_+#.-]{1,48}$")


def _attribute_filter(tag: str, name: str, value: str) -> bool:
    if tag in {"div", "span"}:
        return name == "class" and value == "math"
    if tag == "a":
        return name in {"href", "title"}
    if tag == "code" and name == "class":
        return bool(_LANGUAGE_CLASS.fullmatch(value))
    if tag in {"th", "td"}:
        return name in {"align", "colspan", "rowspan"}
    if tag == "pre":
        return name == "data-live-limit" and value == LIVE_LIMIT_LABEL
    if tag == "figure" and name == "class":
        return value == "html-live"
    if tag == "figcaption" and name == "class":
        return value == "html-live-label"
    if tag == "iframe":
        if name == "data-live-doc":
            return True
        if name == "data-live-channel":
            return bool(re.fullmatch(r"[A-Za-z0-9_-]{12,64}", value))
        if name == "class":
            return value == "html-live-frame"
        if name == "sandbox":
            return value == "allow-scripts allow-forms allow-modals"
        if name == "title":
            return value == "Sandboxed live HTML preview"
        if name == "loading":
            return value == "lazy"
        if name == "referrerpolicy":
            return value == "no-referrer"
    return False


def render_markdown_html(source: str) -> str:
    """Return sanitized HTML; only explicit html-live fences become previews."""
    rendered = _MARKDOWN(str(source or ""))
    return bleach.clean(
        rendered,
        tags=_ALLOWED_TAGS,
        attributes=_attribute_filter,
        protocols={"http", "https", "mailto"},
        strip=True,
        strip_comments=True,
    ).strip()
