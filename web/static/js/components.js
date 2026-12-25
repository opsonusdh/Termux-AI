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

// Tool output longer than this is truncated inside the blob with a
// "show more" expander; the full output stays in the stored message.
const WORK_OUTPUT_PREVIEW_CHARS = 2000;
let speechControlId = 0;

function activityItems(message) {
  const items = Array.isArray(message.activity_items) ? message.activity_items : [];
  if (items.length) {
    return items.filter((item) => item && ["thinking", "working", "tool"].includes(item.kind));
  }
  // Legacy turns persisted only the grouped buckets; synthesize the same
  // order the old renderer used (thinking, working trace, tools).
  const synthesized = [];
  if (String(message.reasoning || "").trim()) {
    synthesized.push({ kind: "thinking", text: message.reasoning, model: message.model || "" });
  }
  if (String(message.working_trace || "").trim()) {
    synthesized.push({ kind: "working", text: message.working_trace });
  }
  for (const event of Array.isArray(message.working_events) ? message.working_events : []) {
    const item = {
      kind: "tool", name: event.name || "Tool", summary: event.summary || "",
      output: event.output || "", complete: event.complete !== false,
    };
    if (event.name === "shell" && event.command !== undefined && event.command !== null) {
      item.command = String(event.command);
    } else if (event.name === "find_replace") {
      if (event.find !== undefined && event.find !== null) item.find = String(event.find);
      if (event.replace !== undefined && event.replace !== null) item.replace = String(event.replace);
    }
    synthesized.push(item);
  }
  return synthesized;
}

function workState(message) {
  if (["working", "done", "interrupted", "error"].includes(message.work_state)) {
    return message.work_state;
  }
  if (message.role === "status") {
    return String(message.content || "").toLowerCase().includes("error") ? "error" : "interrupted";
  }
  return "done";
}

function workTextBlock(text) {
  const block = node("div", "work-item-text");
  const value = String(text || "");
  if (value.length <= WORK_OUTPUT_PREVIEW_CHARS) {
    block.textContent = value;
    return block;
  }
  block.textContent = `${value.slice(0, WORK_OUTPUT_PREVIEW_CHARS)}\n…`;
  const more = node("button", "work-show-more", "Show more");
  more.type = "button";
  more.addEventListener("click", () => {
    block.textContent = value;
    more.remove();
  });
  const wrap = node("div", "work-item-output");
  wrap.append(block, more);
  return wrap;
}

function toolBodyText(item) {
  if (item.name === "shell" && item.command !== undefined) {
    const output = item.complete === false ? "Working..." : String(item.output ?? "");
    return `COMMAND:\n${String(item.command ?? "")}\n\nOUTPUT:\n${output}`;
  }
  if (item.name === "find_replace" && (item.find !== undefined || item.replace !== undefined)) {
    return `FIND:\n${String(item.find ?? "")}\n\nREPLACE:\n${String(item.replace ?? "")}`;
  }
  return String(item.output || "") || "Waiting for output…";
}

function workItem(item, openDetails, nestedOpen) {
  // Thinking and tool calls are nested expandable blocks, like the
  // terminal's trace blocks: a left-railed <details> whose summary is the
  // label (Thinking / tool name) and whose body is the reasoning text or
  // the command summary + output.  Working narration stays plain text
  // between those blocks, exactly where it falls in the turn.
  if (item.kind === "working") {
    const section = node("section", "work-item work-item-working");
    const head = node("div", "work-item-head");
    head.append(node("span", "work-item-label", "Working"));
    section.append(head, workTextBlock(item.text || ""));
    return section;
  }
  const isTool = item.kind === "tool";
  const details = node("details", `work-item work-item-${item.kind} trace-details`);
  details.dataset.kind = isTool ? "tool" : "thinking";
  // A mid-turn re-render carries each nested block's previous open state
  // (in document order) so a manual toggle survives the next delta; a
  // block with no recorded state follows the /expand default.
  details.open = nestedOpen === undefined ? Boolean(openDetails) : Boolean(nestedOpen);
  const summary = node("summary");
  if (isTool) {
    summary.append(node("span", "trace-label work-item-label work-item-tool-name", item.name || "Tool"));
    if (item.summary) summary.append(node("span", "trace-meta work-item-meta", item.summary));
    if (item.complete === false) {
      summary.append(node("span", "work-item-state", "Running…"));
    }
  } else {
    summary.append(node("span", "trace-label work-item-label", "Thinking"));
    if (item.model) summary.append(node("span", "trace-meta work-item-meta", item.model));
  }
  summary.append(icon("chevron"));
  const content = node("div", "trace-content work-item-text");
  if (isTool) {
    content.append(workTextBlock(toolBodyText(item)));
  } else {
    content.textContent = String(item.text || "");
  }
  details.append(summary, content);
  return details;
}

function workBlob(message) {
  const items = activityItems(message);
  const state = workState(message);
  if (!items.length && state !== "working") return null;
  const details = node("details", "work-blob");
  details.dataset.state = state;
  // detailsOpen is pre-scoped by the app to the LATEST assistant response:
  // /expand opens the newest blob; every earlier one stays collapsed.
  details.open = Boolean(message.detailsOpen);
  const summary = node("summary", "work-blob-summary");
  summary.append(node("span", "work-blob-label", state === "working" ? "Working…" : "Work done"));
  if (state === "interrupted") summary.append(node("span", "work-blob-state", "Interrupted"));
  if (state === "error") summary.append(node("span", "work-blob-state", "Error"));
  summary.append(icon("chevron"));
  const body = node("div", "work-blob-body");
  const nestedOpen = Array.isArray(message.nestedOpen) ? message.nestedOpen : [];
  let nestedIndex = 0;
  body.append(...items.map((item) => (
    item.kind === "working"
      ? workItem(item, message.detailsOpen)
      : workItem(item, message.detailsOpen, nestedOpen[nestedIndex++])
  )));
  details.append(summary, body);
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
      const blob = workBlob(message);
      if (blob) this.replaceChildren(blob, status);
      else this.replaceChildren(status);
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

    const blob = workBlob(message);
    const content = node("div", "message-content markdown");
    renderRichText(content, message.content_html, message.content);
    // Live Working trace: while state=working, #syncLiveBlob carries the
    // newest segment on this field; it renders here, inside message-content,
    // as plain text (never as the answer), and is flushed out the moment the
    // authoritative final content arrives (work_state leaves "working").
    const liveNote = String(message.live_working_note || "").trim();
    if (liveNote && message.work_state === "working") content.append(node("div", "live-working-note", liveNote));
    if (blob) main.append(blob);
    main.append(content);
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
      const playback = node("span", "speech-playback");
      const anchorName = `--speech-${++speechControlId}`;
      const speak = iconButton("speaker", "Read reply aloud");
      speak.dataset.action = "speak";
      speak.dataset.defaultLabel = "Read reply aloud";
      speak.setAttribute("aria-pressed", "false");
      speak.style.setProperty("anchor-name", anchorName);

      const options = node("div", "speech-resume-menu");
      options.id = `speech-options-${speechControlId}`;
      options.hidden = true;
      options.setAttribute("role", "group");
      options.setAttribute("aria-label", "Playback options");
      options.style.setProperty("position-anchor", anchorName);
      const resume = node("button", "speech-choice");
      resume.type = "button";
      resume.dataset.action = "speech-resume";
      resume.title = "Resume";
      resume.setAttribute("aria-label", "Resume");
      resume.append(icon("play"));
      const restart = node("button", "speech-choice");
      restart.type = "button";
      restart.dataset.action = "speech-restart";
      restart.title = "Start over";
      restart.setAttribute("aria-label", "Start over");
      restart.append(icon("restart"));
      options.append(resume, restart);
      playback.append(speak, options);
      actions.append(playback);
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
    } else if (["speak", "speech-resume", "speech-restart"].includes(button.dataset.action)) {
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
    manageable = false,
    selectionIds = null,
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
      // The sidebar list is open-only (one big button per row). The
      // dedicated library page passes manageable=true: the row becomes a
      // container with an open button plus quiet icon actions (pencil
      // rename, semi-red trash delete — no interactive control nested
      // inside another). Passing selectionIds switches the rows to
      // select mode: the whole row toggles selection instead. App-level
      // delegated clicks route by data-action or data-session-id.
      const item = node("div", manageable ? "session-item session-item-manage" : "session-item");
      if (manageable) item.dataset.manageable = "true";
      item.dataset.sessionId = session.id;
      item.dataset.active = String(running);
      item.dataset.unread = String(unread);

      const open = node("button", "session-open");
      open.type = "button";
      open.dataset.action = "open";
      open.dataset.sessionId = session.id;
      open.title = manageable ? `${session.title}\nHold to select · Ctrl+Space` : session.title;
      if (manageable) open.setAttribute("aria-keyshortcuts", "Control+Space Meta+Space");
      const accessibleState = running ? "Reply in progress" : (unread ? "New reply" : "");
      open.setAttribute("aria-label", [session.title, accessibleState].filter(Boolean).join(", "));
      if (session.id === activeId) open.setAttribute("aria-current", "page");

      const title = node("span", "session-title", session.title);
      open.append(title);
      if (running) {
        const spinner = node("span", "session-spinner");
        spinner.setAttribute("role", "status");
        spinner.setAttribute("aria-label", "Reply in progress");
        open.append(spinner);
      } else if (unread) {
        open.append(node("span", "session-unread", "New reply"));
      }

      const details = node("span", "session-details");
      const count = Number(session.message_count || 0);
      details.append(
        node("span", "session-message-count", `${count} ${count === 1 ? "message" : "messages"}`),
        node("span", "session-time", relativeTime(session.updated_at)),
      );
      open.append(node("span", "session-preview", session.preview || "No messages yet"), details);

      if (manageable && selectionIds) {
        // Select mode: the row toggles membership instead of opening;
        // rename/delete stay out of the way until the mode ends.
        const selected = selectionIds.has(session.id);
        item.dataset.selecting = "true";
        item.dataset.selected = String(selected);
        open.dataset.action = "toggle";
        open.setAttribute("aria-pressed", String(selected));
        open.setAttribute("aria-label", `${selected ? "Deselect" : "Select"} “${session.title}”`);
        const mark = node("span", "session-select-mark");
        mark.append(icon("check"));
        open.prepend(mark);
        item.append(open);
      } else if (manageable) {
        const actions = node("span", "session-actions");
        const rename = iconButton("edit", `Rename “${session.title}”`, "session-action session-rename");
        rename.dataset.action = "rename";
        rename.dataset.sessionId = session.id;
        const remove = iconButton("trash", `Delete “${session.title}”`, "session-action session-delete");
        remove.dataset.action = "delete";
        remove.dataset.sessionId = session.id;
        actions.append(rename, remove);
        item.append(open, actions);
      } else {
        item.append(open);
      }
      return item;
    });
    this.replaceChildren(...items);
  }
}

export class ChatTranscript extends HTMLElement {}
