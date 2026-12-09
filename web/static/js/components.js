import { copyText, fileIcon, icon, iconButton, node, relativeTime, shortTime } from "./utils.js";
import { renderRichText } from "./rich_text.js";

function toast(message, kind = "info") {
  document.getElementById("app")?.dispatchEvent(new CustomEvent("orion-toast", {
    bubbles: true,
    detail: { message, kind },
  }));
}

function traceBlock(kind, text, meta, open, tool = false) {
  if (!text) return null;
  const details = node("details", "trace-details");
  details.dataset.kind = tool ? "tool" : "thinking";
  details.open = Boolean(open);
  const summary = node("summary");
  summary.append(node("span", "trace-label", kind));
  if (meta) summary.append(node("span", "trace-meta", meta));
  summary.append(icon("chevron"));
  const content = node("div", "trace-content", text);
  details.append(summary, content);
  return details;
}

function attachmentList(attachments) {
  const items = Array.isArray(attachments) ? attachments : [];
  if (!items.length) return null;
  const list = node("div", "message-attachments");
  list.setAttribute("aria-label", "Local file references");
  for (const item of items) {
    const chip = node("span", "message-attachment");
    chip.title = item.path;
    chip.append(icon(fileIcon(item)), node("span", "attachment-name", item.name || item.path));
    const copy = iconButton("copy", `Copy path: ${item.path}`, "attachment-copy");
    copy.dataset.copyPath = item.path;
    chip.append(copy);
    list.append(chip);
  }
  return list;
}

export class ChatMessage extends HTMLElement {
  #data = null;
  #clickHandler = null;

  set message(value) {
    this.#data = value ? structuredClone(value) : null;
    this.#render();
  }

  get message() {
    return this.#data ? structuredClone(this.#data) : null;
  }

  connectedCallback() {
    this.#clickHandler = (event) => this.#handleClick(event);
    this.addEventListener("click", this.#clickHandler);
    if (this.#data && !this.childElementCount) this.#render();
  }

  disconnectedCallback() {
    if (this.#clickHandler) this.removeEventListener("click", this.#clickHandler);
    this.#clickHandler = null;
  }

  #render() {
    if (!this.#data) {
      this.replaceChildren();
      return;
    }
    const message = this.#data;
    const isUser = message.role === "user";
    this.className = "message";
    this.dataset.role = message.role;
    this.dataset.messageId = String(message.id ?? "");

    if (message.role === "status") {
      this.className = "message stopped-message";
      const status = node("div", "stopped-status");
      status.setAttribute("role", "status");
      status.append(icon("stopped"), node("span", "", message.content || "Stopped by user"));
      const time = node("span", "stopped-time", shortTime(message.created_at));
      if (time.textContent) status.append(time);
      this.replaceChildren(status);
      return;
    }

    const main = node("div", "message-main");
    const meta = node("div", "message-meta");
    if (isUser) meta.append(node("span", "message-role", "You"));
    if (!isUser && message.model) meta.append(node("span", "message-model", message.model));
    meta.append(node("span", "", shortTime(message.created_at)));

    if (isUser) {
      const content = message.content ? node("div", "message-content", message.content) : null;
      const attachments = attachmentList(message.attachments);
      main.append(meta);
      if (content) main.append(content);
      if (attachments) main.append(attachments);
      main.append(this.#actions(false));
      this.replaceChildren(main);
      return;
    }

    const reasoning = traceBlock(
      "Thinking", message.reasoning, message.model, message.detailsOpen,
    );
    const working = traceBlock(
      "Working", message.working_trace, "", message.detailsOpen, true,
    );
    const tools = (Array.isArray(message.working_events) ? message.working_events : [])
      .map((event) => traceBlock(
        event.name || "Tool",
        event.output || (event.complete ? "No output was returned." : "No tool output was recorded."),
        event.summary,
        message.detailsOpen,
        true,
      ))
      .filter(Boolean);
    const content = node("div", "message-content markdown");
    renderRichText(content, message.content_html, message.content);
    if (reasoning) main.append(reasoning);
    if (working) main.append(working);
    main.append(...tools, content);
    const footer = node("div", "message-footer");
    footer.append(meta, this.#actions(true));
    main.append(footer);
    this.replaceChildren(main);
  }

  #actions(withSpeech) {
    const actions = node("div", "message-actions");
    const copy = iconButton("copy", "Copy message");
    copy.dataset.action = "copy";
    actions.append(copy);
    if (withSpeech) {
      const speak = iconButton("speaker", "Read reply aloud");
      speak.dataset.action = "speak";
      speak.dataset.defaultLabel = "Read reply aloud";
      speak.setAttribute("aria-pressed", "false");
      actions.append(speak);
    }
    return actions;
  }

  async #handleClick(event) {
    const button = event.target.closest("button");
    if (!button || !this.#data) return;
    if (button.dataset.copyPath !== undefined) {
      await this.#copy(button.dataset.copyPath, button);
    } else if (button.dataset.copyCode !== undefined) {
      const code = button.closest(".code-block")?.querySelector("code")?.textContent || "";
      await this.#copy(code, button);
    } else if (button.dataset.action === "copy") {
      await this.#copy(this.#data.content, button);
    } else if (button.dataset.action === "speak") {
      this.dispatchEvent(new CustomEvent("orion-speech", {
        bubbles: true,
        detail: { message: this.message, button },
      }));
    }
  }

  async #copy(text, button) {
    try {
      await copyText(text);
      const previous = button.innerHTML;
      button.replaceChildren(icon("check"));
      toast("Copied to clipboard");
      setTimeout(() => {
        if (button.isConnected) button.innerHTML = previous;
      }, 1400);
    } catch {
      toast("Clipboard access was blocked", "error");
    }
  }
}

export class SessionList extends HTMLElement {
  render(
    sessions,
    activeId,
    totalCount = sessions.length,
    activeIds = new Set(),
    unreadIds = new Set(),
  ) {
    if (!sessions.length) {
      const message = totalCount
        ? "No conversations match this search."
        : "No conversations yet. Start a new one.";
      this.replaceChildren(node("p", "session-empty", message));
      return;
    }
    const items = sessions.map((session) => {
      const running = activeIds.has(session.id);
      const unread = unreadIds.has(session.id);
      const button = node("button", "session-item");
      button.type = "button";
      button.dataset.sessionId = session.id;
      button.dataset.active = String(running);
      button.dataset.unread = String(unread);
      button.title = session.title;
      const accessibleState = running ? "Reply in progress" : (unread ? "New reply" : "");
      button.setAttribute("aria-label", [session.title, accessibleState].filter(Boolean).join(", "));
      if (session.id === activeId) button.setAttribute("aria-current", "page");

      const title = node("span", "session-title", session.title);
      button.append(title);
      if (running) {
        const spinner = node("span", "session-spinner");
        spinner.setAttribute("role", "status");
        spinner.setAttribute("aria-label", "Reply in progress");
        button.append(spinner);
      } else if (unread) {
        button.append(node("span", "session-unread", "New reply"));
      }

      const details = node("span", "session-details");
      const count = Number(session.message_count || 0);
      details.append(
        node("span", "session-message-count", `${count} ${count === 1 ? "message" : "messages"}`),
        node("span", "session-time", relativeTime(session.updated_at)),
      );
      button.append(node("span", "session-preview", session.preview || "No messages yet"), details);
      return button;
    });
    this.replaceChildren(...items);
  }
}

export class ChatTranscript extends HTMLElement {}
