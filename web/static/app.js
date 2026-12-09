import { api, completedSessionIds, copyText, errorMessage, fileIcon, icon, iconButton, isBlankSession, node, sortedSessions } from "./js/utils.js";
import { ChatMessage, ChatTranscript, SessionList } from "./js/components.js";
import { SpeechController, SpeechPlayer } from "./js/speech.js";
import { syncLivePreviewThemes } from "./js/rich_text.js";

const WS_CONNECTING = window.WebSocket?.CONNECTING ?? 0;
const WS_OPEN = window.WebSocket?.OPEN ?? 1;
const WS_CLOSING = window.WebSocket?.CLOSING ?? 2;

const DEFAULT_SETTINGS = {
  speak: false,
  autolisten: false,
  notify: true,
  show_details: false,
  autonomous: "off",
};

class OrionApp extends HTMLElement {
  #state = {
    sessions: [],
    active: null,
    settings: { ...DEFAULT_SETTINGS },
    generating: false,
  };
  #elements = {};
  #emptyState = null;
  #selectionRevision = 0;
  #speech = null;
  #player = null;
  #pendingDeleteId = null;
  #commands = [];
  #attachments = [];
  #slashMatches = [];
  #slashIndex = -1;
  #desktopQuery = matchMedia("(min-width: 841px)");
  #sidebarWidth = 296;
  #remoteAttachments = false;
  #maxUploadBytes = 10 * 1024 * 1024;
  #noticeTimer = null;
  #deviceRoots = [];
  #remoteFiles = [];
  #liveSocket = null;
  #liveReconnectTimer = null;
  #liveConnectTimer = null;
  #liveStableTimer = null;
  #liveReconnectAttempts = 0;
  #liveStopped = false;
  #pendingActivity = null;
  #speechDirty = false;
  #speechOptionSignature = "";
  #voiceOptionSignature = "";
  #freshReplies = new Map();
  #visibleFreshReply = null;
  #runs = new Map();
  #serverActive = new Set();
  #stoppingSessions = new Set();
  #unreadSessions = new Set();
  #activitySyncing = false;
  #deviceRoot = "home";
  #devicePath = "";
  #deviceParent = null;
  #deviceSelection = new Set();
  #headerLastScroll = 0;
  #headerFrame = null;

  connectedCallback() {
    if (this.#speech) return;
    const ids = [
      "session-list", "session-search", "session-count", "new-chat-button",
      "connection-label", "conversation-title", "conversation-scroll", "transcript",
      "composer", "composer-input", "composer-expand", "send-button", "listen-button", "listening-label",
      "input-mode-hint", "mode-label", "mode-button", "mode-button-label", "session-state",
      "rename-button", "delete-button", "theme-button", "theme-setting", "settings-panel", "autonomy-setting",
      "voice-setting", "delete-dialog", "rename-dialog", "rename-form", "rename-input",
      "rename-cancel", "toast-region", "inline-notice", "jump-latest", "sidebar-backdrop",
      "sidebar-open", "sidebar-close", "sidebar", "sidebar-resizer", "app",
      "attachment-button", "attachment-list", "attachment-dialog", "attachment-cancel", "attachment-root", "attachment-up", "attachment-current-path", "device-file-list", "attachment-picker-status", "attachment-selection-count", "attachment-confirm", "attachment-upload", "attachment-source-label", "attachment-intro", "remote-upload-panel", "remote-upload-help", "slash-button", "slash-menu", "remote-file-input", "speech-model-setting", "speech-voice-setting", "edge-voice-setting", "speech-save-button", "upload-cap-label",
    ];
    for (const id of ids) this.#elements[id] = document.getElementById(id);
    this.#emptyState = document.getElementById("empty-state");
    this.#player = new SpeechPlayer((message) => this.#toast(message, "error"));
    this.#speech = new SpeechController({
      canListen: () => !this.#state.generating,
      onListening: (active, mode) => this.#listeningChanged(active, mode),
      onTranscript: (text) => this.#setComposerText(text),
      onAutoSend: () => { if (!this.#state.generating) this.#elements.composer.requestSubmit(); },
      onError: (message, fatal) => this.#speechError(message, fatal),
    });
    this.#bindEvents();
    this.#initializeTheme();
    this.#initializeSidebar();
    this.#initializeSidebarResizer();
    this.#resizeComposer();
    this.#syncSettings();
    if (!this.#speech.recognitionSupported) {
      this.#elements["listen-button"].disabled = true;
      this.#elements["listen-button"].title = "Speech recognition is not available in this browser";
    }
    this.#load().finally(() => { this.dataset.loadSettled = "true"; this.#connectLive(); });
  }

  disconnectedCallback() {
    this.#stopLive();
    clearTimeout(this.#noticeTimer);
    this.#player?.stop();
    this.#speech?.stop();
  }

  #bindEvents() {
    const el = this.#elements;
    el["new-chat-button"].addEventListener("click", () => this.#newConversation());
    el["session-list"].addEventListener("click", (event) => {
      const item = event.target.closest("[data-session-id]");
      if (item) this.#selectSession(item.dataset.sessionId);
    });
    el["session-search"].addEventListener("input", () => this.#renderSessions());
    el.composer.addEventListener("submit", (event) => {
      event.preventDefault();
      this.#sendCurrentMessage();
    });
    el["composer-input"].addEventListener("input", () => {
      el["inline-notice"].hidden = true;
      this.#resizeComposer();
      this.#syncSlashMenu();
    });
    el.composer.addEventListener("focusin", () => this.#syncComposerState());
    el.composer.addEventListener("focusout", () => {
      requestAnimationFrame(() => this.#syncComposerState());
    });
    el["composer-expand"].addEventListener("click", () => this.#toggleComposerMaximized());
    el["composer-input"].addEventListener("keydown", (event) => {
      if (this.#elements["slash-menu"].hidden === false) {
        if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
          event.preventDefault();
          this.#moveSlashSelection(event.key);
          return;
        }
        if (event.key === "Tab" || (event.key === "Enter" && !event.shiftKey)) {
          event.preventDefault();
          const selected = this.#slashMatches[this.#slashIndex];
          if (event.key === "Enter" && selected && el["composer-input"].value.trim() === `/${selected.name}`) {
            this.#closeSlashMenu();
            el.composer.requestSubmit();
          } else {
            this.#chooseSlashCommand(selected?.name);
          }
          return;
        }
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          this.#closeSlashMenu();
          return;
        }
      }
      if (event.key === "Escape" && el.composer.dataset.maximized === "true") {
        event.preventDefault();
        this.#toggleComposerMaximized(false);
        return;
      }
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        if (event.isComposing || event.keyCode === 229) return;
        el.composer.requestSubmit();
      }
    });
    el["attachment-button"].addEventListener("click", () => this.#pickAttachments());
    el["remote-file-input"].addEventListener("change", (event) => {
      this.#remoteFiles = Array.from(event.target.files || []);
      this.#updateRemoteSelection();
    });
    el["attachment-upload"].addEventListener("click", () => this.#uploadRemoteAttachments(this.#remoteFiles));
    el["attachment-cancel"].addEventListener("click", () => el["attachment-dialog"].close());
    el["attachment-root"].addEventListener("change", () => {
      this.#deviceRoot = el["attachment-root"].value;
      this.#devicePath = "";
      this.#browseDeviceFiles();
    });
    el["attachment-up"].addEventListener("click", () => {
      if (this.#deviceParent) this.#browseDeviceFiles(this.#deviceRoot, this.#deviceParent);
    });
    el["attachment-confirm"].addEventListener("click", () => this.#confirmDeviceFiles());
    el["attachment-list"].addEventListener("click", (event) => this.#attachmentAction(event));
    el["slash-button"].addEventListener("click", () => this.#slashButton());
    el["slash-menu"].addEventListener("pointerdown", (event) => event.preventDefault());
    el["slash-menu"].addEventListener("click", (event) => {
      const option = event.target.closest("[data-command]");
      if (option) this.#chooseSlashCommand(option.dataset.command);
    });
    document.addEventListener("pointerdown", (event) => {
      if (!event.target.closest("#slash-menu, #slash-button, #composer-input")) this.#closeSlashMenu();
    });
    el.transcript.addEventListener("orion-speech", (event) => {
      this.#player.speak(event.detail.message, event.detail.button);
    });
    this.addEventListener("orion-toast", (event) => {
      this.#toast(event.detail.message, event.detail.kind);
    });
    el["listen-button"].addEventListener("click", () => this.#toggleListening());
    el["mode-button"].addEventListener("click", () => this.#toggleMode());
    el["delete-button"].addEventListener("click", () => this.#confirmDelete());
    el["delete-dialog"].addEventListener("close", () => {
      if (el["delete-dialog"].returnValue === "delete" && this.#pendingDeleteId) {
        this.#deleteSession(this.#pendingDeleteId);
      }
      this.#pendingDeleteId = null;
    });
    el["rename-button"].addEventListener("click", () => this.#openRename());
    el["rename-cancel"].addEventListener("click", () => el["rename-dialog"].close());
    el["rename-form"].addEventListener("submit", (event) => this.#renameSession(event));
    el["rename-input"].addEventListener("input", () => el["rename-input"].setCustomValidity(""));
    el["theme-button"].addEventListener("click", () => this.#toggleTheme());
    el["theme-setting"].addEventListener("change", () => this.#selectTheme(el["theme-setting"].value));
    el["settings-panel"].querySelectorAll("[data-setting]").forEach((button) => {
      button.addEventListener("click", () => {
        const key = button.dataset.setting;
        this.#changeSetting(key, !this.#state.settings[key], button);
      });
    });
    el["autonomy-setting"].addEventListener("change", () => {
      this.#changeSetting("autonomous", el["autonomy-setting"].value, el["autonomy-setting"]);
    });
    el["speech-model-setting"].addEventListener("change", () => {
      this.#speechDirty = true;
      this.#syncSpeechVoices("", true);
    });
    el["speech-voice-setting"].addEventListener("change", () => { this.#speechDirty = true; });
    el["edge-voice-setting"].addEventListener("input", () => { this.#speechDirty = true; });
    el["speech-save-button"].addEventListener("click", () => this.#changeSpeech());
    el["settings-panel"].addEventListener("toggle", (event) => {
      if (event.newState === "closed" && !this.#speechDirty) this.#syncSpeechSettings(true);
    });
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) return;
      if (this.#liveSocket?.readyState === WS_OPEN) {
        this.#liveSocket.send(JSON.stringify({ type: "resync" }));
      } else {
        this.#liveReconnectAttempts = 0;
        this.#connectLive();
      }
    });
    window.addEventListener("pagehide", (event) => { if (!event.persisted) this.#stopLive(); });
    window.addEventListener("pageshow", () => {
      this.#liveStopped = false;
      this.#connectLive();
    });
    el["jump-latest"].addEventListener("click", () => this.#scrollToLatest());
    el["conversation-scroll"].addEventListener("scroll", () => this.#onConversationScroll(), { passive: true });
    document.querySelector(".topbar").addEventListener("focusin", () => this.#setHeaderHidden(false));
    el["sidebar-open"].addEventListener("click", () => this.#sidebar(this.dataset.sidebarOpen !== "true"));
    el["sidebar-close"].addEventListener("click", () => this.#sidebar(false));
    el["sidebar-backdrop"].addEventListener("click", () => this.#sidebar(false));
    window.addEventListener("online", () => {
      this.#liveReconnectAttempts = 0;
      this.#connectionStatus();
      this.#connectLive();
    });
    window.addEventListener("offline", () => this.#connectionStatus());
    this.#desktopQuery.addEventListener("change", () => this.#applySidebarPreference());
    window.addEventListener("resize", () => {
      this.#resizeSidebar(this.#sidebarWidth);
      this.#resizeComposer();
      if (!this.#elements["slash-menu"].hidden) this.#positionSlashMenu();
    });
    document.addEventListener("keydown", (event) => this.#keyboard(event));
  }

  async #load() {
    try {
      const payload = await api("/api/bootstrap");
      this.#state.sessions = sortedSessions(payload.sessions);
      this.#commands = Array.isArray(payload.commands) ? payload.commands : [];
      this.#state.settings = { ...DEFAULT_SETTINGS, ...payload.settings };
      this.#remoteAttachments = Boolean(payload.attachments?.remote);
      this.#deviceRoots = Array.isArray(payload.host_storage) ? payload.host_storage : [];
      this.#maxUploadBytes = Number(payload.attachments?.max_bytes ?? this.#maxUploadBytes);
      this.#elements["attachment-button"].title = this.#remoteAttachments
        ? "Choose files from this device to upload to the host"
        : "Add existing device file references";
      this.#syncSettings();
      this.#renderSessions();
      this.#connectionStatus(true);
      // Always land on an unsaved draft. Existing sessions stay in the library;
      // merely opening the page must not create or select a JSON conversation.
      this.#newConversation(false);
      if (payload.activity) await this.#applyActivity(payload.activity);
      if (this.#state.settings.autolisten) {
        this.#toast("Auto listen is enabled. Tap the microphone to start the loop.");
      }
    } catch (error) {
      if (error?.status === 401) return;
      this.#elements["connection-label"].textContent = "Local server unavailable";
      this.#toast(errorMessage(error), "error");
      this.#elements["session-list"].replaceChildren(
        node("p", "session-empty", "The local server did not respond. Restart python -m web and reload."),
      );
    }
  }

  #connectionStatus(ready = false) {
    const label = this.#elements["connection-label"];
    if (this.#liveSocket?.readyState === WS_OPEN) {
      this.dataset.liveState = "live";
      label.textContent = this.#remoteAttachments ? "Host live" : "Local live";
    } else if (this.dataset.liveState === "reconnecting") label.textContent = "Reconnecting live updates";
    else if (!navigator.onLine) label.textContent = "Browser offline";
    else label.textContent = ready ? (this.#remoteAttachments ? "Host connected" : "Local server connected") : "Termux-AI host";
  }

  #connectLive() {
    if (this.#liveStopped || document.hidden || !navigator.onLine || typeof WebSocket !== "function") {
      if (!this.#liveSocket) {
        this.dataset.liveState = navigator.onLine ? "paused" : "offline";
        this.#elements["connection-label"].textContent = navigator.onLine ? "Live updates paused" : "Browser offline";
      }
      return;
    }
    if (this.#liveSocket && [WS_CONNECTING, WS_OPEN].includes(this.#liveSocket.readyState)) {
      if (this.#liveSocket.readyState === WS_OPEN) this.#connectionStatus(true);
      return;
    }
    clearTimeout(this.#liveReconnectTimer);
    this.#liveReconnectTimer = null;
    this.dataset.liveState = "starting";
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    let socket;
    try {
      socket = new WebSocket(`${scheme}://${location.host}/ws`);
    } catch {
      this.#scheduleLiveReconnect();
      return;
    }
    this.#liveSocket = socket;
    this.#elements["connection-label"].textContent = "Connecting live updates";
    this.#liveConnectTimer = setTimeout(() => {
      if (socket.readyState === WS_CONNECTING) socket.close();
    }, 20000);
    socket.addEventListener("open", () => {
      if (this.#liveSocket !== socket) return;
      clearTimeout(this.#liveConnectTimer);
      clearTimeout(this.#liveStableTimer);
      // Reset backoff only after a stable connection, not after a flapping open.
      this.#liveStableTimer = setTimeout(() => { this.#liveReconnectAttempts = 0; }, 30000);
      this.dataset.liveState = "live";
      this.#elements["connection-label"].textContent = this.#remoteAttachments ? "Host live" : "Local live";
      socket.send(JSON.stringify({ type: "resync" }));
    });
    socket.addEventListener("message", (event) => {
      if (this.#liveSocket !== socket) return;
      let payload;
      try { payload = JSON.parse(event.data); } catch { return; }
      if (payload.type === "ping") {
        if (socket.readyState === WS_OPEN) socket.send(JSON.stringify({ type: "pong" }));
      } else if (payload.type === "snapshot") {
        this.#handleLiveSnapshot(payload).catch(() => {
          // A later pushed revision retries transient transcript refresh failures.
        });
      } else if (payload.type === "error" && payload.error) {
        this.#toast(payload.error, "error");
      }
    });
    socket.addEventListener("error", () => {
      if (socket.readyState < WS_CLOSING) socket.close();
    });
    socket.addEventListener("close", () => {
      if (this.#liveSocket !== socket) return;
      this.#liveSocket = null;
      clearTimeout(this.#liveConnectTimer);
      clearTimeout(this.#liveStableTimer);
      if (this.#liveStopped) return;
      this.dataset.liveState = "reconnecting";
      this.#elements["connection-label"].textContent = "Reconnecting live updates";
      this.#scheduleLiveReconnect();
    });
  }

  #scheduleLiveReconnect() {
    if (this.#liveStopped || this.#liveReconnectTimer || document.hidden || !navigator.onLine) return;
    const delay = Math.min(30000, 1000 * (2 ** Math.min(this.#liveReconnectAttempts, 5)));
    this.#liveReconnectAttempts += 1;
    this.#liveReconnectTimer = setTimeout(() => {
      this.#liveReconnectTimer = null;
      this.#connectLive();
    }, delay);
  }

  #stopLive() {
    this.dataset.liveState = "stopped";
    this.#liveStopped = true;
    clearTimeout(this.#liveReconnectTimer);
    clearTimeout(this.#liveConnectTimer);
    clearTimeout(this.#liveStableTimer);
    this.#liveReconnectTimer = null;
    const socket = this.#liveSocket;
    this.#liveSocket = null;
    if (socket && socket.readyState < WS_CLOSING) socket.close();
  }

  #requestLiveSync() {
    if (this.#liveSocket?.readyState === WS_OPEN) {
      this.#liveSocket.send(JSON.stringify({ type: "resync" }));
    } else if (!this.#liveStopped) {
      this.#liveReconnectAttempts = 0;
      this.#connectLive();
    }
  }

  async #handleLiveSnapshot(payload) {
    if (payload.settings) this.#applySettings(payload.settings);
    if (payload.activity) await this.#applyActivity(payload.activity);
  }

  #applySettings(settings) {
    const wasListening = this.#state.settings.autolisten;
    const wasSpeaking = this.#state.settings.speak;
    this.#state.settings = { ...DEFAULT_SETTINGS, ...settings };
    this.#syncSettings();
    this.#applyDetails(this.#state.settings.show_details);
    if (wasListening && !this.#state.settings.autolisten) this.#speech.setAutoListen(false);
    if (wasSpeaking && !this.#state.settings.speak) this.#player.stop();
    this.#maxUploadBytes = Number(this.#state.settings.upload_cap_bytes ?? this.#maxUploadBytes);
  }

  async #applyActivity(payload) {
    if (this.#activitySyncing) {
      this.#pendingActivity = payload;
      return;
    }
    this.#activitySyncing = true;
    const previous = this.#state.sessions;
    try {
      this.#serverActive = new Set(payload.active_sessions || []);
      for (const item of payload.active || []) {
        if (item.cancelling) this.#stoppingSessions.add(item.session_id);
      }
      for (const sessionId of [...this.#stoppingSessions]) {
        if (!this.#serverActive.has(sessionId)) this.#stoppingSessions.delete(sessionId);
      }
      for (const sessionId of completedSessionIds(previous, payload.sessions || [])) {
        const session = (payload.sessions || []).find((item) => item.id === sessionId);
        this.#freshReplies.set(sessionId, session?.last_message_id);
        if (sessionId !== this.#state.active?.id || document.hidden) {
          this.#unreadSessions.add(sessionId);
        }
        if (sessionId !== this.#state.active?.id) {
          this.#toast(`Reply ready in ${session?.title || "another conversation"}`);
          this.#browserNotification(sessionId, { content: session?.preview || "Reply ready" });
        }
      }
      this.#state.sessions = sortedSessions(payload.sessions || []);
      const activeId = this.#state.active?.id;
      const activeSummary = this.#state.sessions.find((session) => session.id === activeId);
      if (activeSummary && this.#state.active) {
        const messages = this.#state.active.messages || [];
        this.#state.active = { ...this.#state.active, ...activeSummary, messages };
      }
      this.#renderHeader();
      this.#renderSessions();
      this.#syncActivityState();
      if (
        activeSummary
        && !this.#runs.has(activeId)
        && !this.#serverActive.has(activeId)
        && Number(activeSummary.message_count || 0) !== (this.#state.active?.messages || []).length
      ) {
        await this.#refreshSessionAfterActivity(activeId, activeSummary.last_message_id);
      }
    } finally {
      this.#activitySyncing = false;
      const pending = this.#pendingActivity;
      this.#pendingActivity = null;
      if (pending) await this.#applyActivity(pending);
    }
  }

  async #refreshSessionAfterActivity(sessionId, expectedReplyId) {
    try {
      const payload = await api(`/api/sessions/${encodeURIComponent(sessionId)}`);
      if (
        this.#state.active?.id !== sessionId
        || this.#runs.has(sessionId)
        || String(payload.session.last_message_id ?? "") !== String(expectedReplyId ?? "")
      ) return;
      this.#state.active = payload.session;
      this.#visibleFreshReply = this.#freshReplies.get(sessionId) ?? null;
      this.#freshReplies.delete(sessionId);
      this.#unreadSessions.delete(sessionId);
      this.#renderHeader();
      this.#renderTranscript();
      this.#renderSessions();
      this.#syncActivityState();
    } catch {
      // The next activity pass retries a transient refresh failure.
    }
  }

  #newConversation(focus = true) {
    if (isBlankSession(this.#state.active) && this.#state.active?.draft) {
      this.#sidebar(false);
      if (focus) this.#elements["composer-input"].focus();
      return this.#state.active;
    }
    const mode = this.#state.active?.mode || "chat";
    this.#selectionRevision += 1;
    this.#player.stop();
    this.#speech.pause();
    this.#headerLastScroll = 0;
    this.#elements["conversation-scroll"].scrollTop = 0;
    this.#state.active = {
      id: null,
      draft: true,
      title: "New chat",
      mode,
      messages: [],
      message_count: 0,
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
    };
    this.#visibleFreshReply = null;
    this.#setHeaderHidden(false);
    this.#renderHeader();
    this.#renderTranscript();
    this.#renderSessions();
    this.#sidebar(false);
    if (focus) this.#elements["composer-input"].focus();
    return this.#state.active;
  }

  async #ensureSession(draft = this.#state.active) {
    if (draft?.id) return draft;
    const source = draft || this.#newConversation(false);
    const payload = await api("/api/sessions", {
      method: "POST", body: { mode: source.mode || "chat" },
    });
    this.#state.sessions = sortedSessions([payload.session, ...this.#state.sessions]);
    // A slow creation response must not pull the user away from a chat they
    // selected while the request was in flight.
    if (this.#state.active === source) {
      this.#state.active = payload.session;
      this.#renderHeader();
      this.#renderTranscript();
      this.#renderSessions();
    }
    return payload.session;
  }

  async #selectSession(sessionId, provided = null) {
    const selectionRevision = ++this.#selectionRevision;
    const freshReply = this.#freshReplies.get(sessionId) ?? null;
    this.#unreadSessions.delete(sessionId);
    this.#renderSessions();
    if (this.#state.active?.id === sessionId && !provided) {
      if (freshReply !== null) {
        this.#visibleFreshReply = freshReply;
        this.#freshReplies.delete(sessionId);
        this.#renderTranscript();
      }
      this.#sidebarAfterSelection();
      return;
    }
    try {
      const payload = provided ? { session: provided } : await api(`/api/sessions/${encodeURIComponent(sessionId)}`);
      if (selectionRevision !== this.#selectionRevision) return;
      this.#player.stop();
      this.#speech.pause();
      this.#headerLastScroll = 0;
      this.#setHeaderHidden(false);
      this.#elements["conversation-scroll"].scrollTop = 0;
      this.#state.active = payload.session;
      this.#visibleFreshReply = freshReply;
      this.#freshReplies.delete(sessionId);
      this.#unreadSessions.delete(sessionId);
      const run = this.#runs.get(sessionId);
      if (run) run.session = payload.session;
      this.#renderHeader();
      this.#renderTranscript();
      if (run && !run.replyReceived && !run.streamFailed) this.#restoreRun(sessionId, run);
      this.#renderSessions();
      this.#sidebarAfterSelection();
      this.#resizeComposer();
      this.#syncActivityState();
    } catch (error) {
      this.#toast(errorMessage(error), "error");
    }
  }

  #restoreRun(sessionId, run) {
    const messages = this.#state.active?.messages || [];
    const hasUser = messages.some((message) => String(message.id) === String(run.localUser.id)
      || (message.role === "user" && message.content === run.prompt));
    if (!hasUser) {
      messages.push(run.localUser);
      this.#appendMessage(run.localUser);
    }
    run.thinkingElement = this.#thinking(run.stopping ? "Stopping" : run.label);
    this.#elements.transcript.append(run.thinkingElement);
    this.#scrollToLatest("instant");
  }

  #renderHeader() {
    const active = this.#state.active;
    if (!active) return;
    const agent = active.mode === "agent";
    this.#elements["conversation-title"].textContent = active.title;
    document.title = `${active.title} | Orion`;
    this.#elements["mode-label"].textContent = agent ? "Direct agent" : "Conversation";
    this.#elements["mode-button"].dataset.mode = active.mode;
    this.#elements["mode-button"].setAttribute("aria-label", agent ? "Switch to chat mode" : "Switch to agent mode");
    this.#elements["mode-button-label"].textContent = agent ? "Agent" : "Chat";
    this.#elements["mode-button"].querySelector("use").setAttribute("href", agent ? "#i-agent" : "#i-chat");
    this.#elements["composer-input"].placeholder = agent ? "Give the agent a task" : "Write a message";
    this.#elements["delete-button"].hidden = !active.id;
    this.#elements["rename-button"].hidden = !active.id;
    this.#updateGeneratingLabel();
  }

  #renderTranscript() {
    const transcript = this.#elements.transcript;
    const messages = this.#state.active?.messages || [];
    if (!messages.length) {
      transcript.replaceChildren(this.#emptyState);
      return;
    }
    transcript.replaceChildren(...messages.map((message) => this.#messageElement(message)));
    if (this.#visibleFreshReply !== null) {
      const fresh = Array.from(transcript.querySelectorAll('chat-message[data-role="assistant"]')).find(
        (element) => String(element.dataset.messageId) === String(this.#visibleFreshReply),
      );
      if (fresh) {
        fresh.dataset.fresh = "true";
        fresh.setAttribute("aria-label", "New reply");
        setTimeout(() => {
          if (!fresh.isConnected) return;
          delete fresh.dataset.fresh;
          fresh.removeAttribute("aria-label");
        }, 6000);
      }
      this.#visibleFreshReply = null;
    }
    requestAnimationFrame(() => this.#scrollToLatest("instant"));
  }

  #messageElement(message) {
    const element = document.createElement("chat-message");
    element.message = {
      ...message,
      detailsOpen: this.#state.settings.show_details,
    };
    return element;
  }

  #appendMessage(message) {
    if (this.#emptyState?.isConnected) this.#emptyState.remove();
    const element = this.#messageElement(message);
    this.#elements.transcript.append(element);
    requestAnimationFrame(() => this.#scrollToLatest());
    return element;
  }

  #renderSessions() {
    const folded = this.#elements["session-search"].value.trim().toLowerCase();
    const sessions = this.#state.sessions.filter((session) =>
      `${session.title} ${session.preview}`.toLowerCase().includes(folded),
    );
    this.#elements["session-count"].textContent = String(this.#state.sessions.length);
    const activeIds = new Set([...this.#serverActive, ...this.#runs.keys()]);
    this.#elements["session-list"].render(
      sessions,
      this.#state.active?.id,
      this.#state.sessions.length,
      activeIds,
      this.#unreadSessions,
    );
  }

  #updateSession(session) {
    const index = this.#state.sessions.findIndex((item) => item.id === session.id);
    if (index >= 0) this.#state.sessions[index] = { ...this.#state.sessions[index], ...session };
    else this.#state.sessions.push(session);
    this.#state.sessions = sortedSessions(this.#state.sessions);
    if (this.#state.active?.id === session.id) {
      const messages = this.#state.active.messages;
      this.#state.active = { ...this.#state.active, ...session, messages };
      this.#renderHeader();
    }
    this.#renderSessions();
  }

  #syncSlashMenu() {
    const input = this.#elements["composer-input"];
    if (/^\/\//.test(input.value)) input.value = input.value.replace(/^\/+/, "/");
    const value = input.value;
    const match = value.match(/^\/([^\s]*)$/);
    if (!match) {
      this.#closeSlashMenu();
      return;
    }
    const query = match[1].toLowerCase();
    const matches = this.#commands.filter((command) =>
      command.name.startsWith(query) || (command.aliases || []).some((alias) => alias.startsWith(query)),
    );
    if (matches.length) this.#openSlashMenu(matches);
    else this.#closeSlashMenu();
  }

  #openSlashMenu(matches) {
    const menu = this.#elements["slash-menu"];
    this.#slashMatches = matches;
    this.#slashIndex = Math.min(Math.max(this.#slashIndex, 0), matches.length - 1);
    menu.replaceChildren(...matches.map((command, index) => {
      const option = node("div", "slash-option");
      option.id = `slash-option-${command.name}`;
      option.setAttribute("role", "option");
      option.dataset.command = command.name;
      option.setAttribute("aria-selected", String(index === this.#slashIndex));
      const copy = node("span", "slash-option-copy");
      copy.append(node("code", "slash-usage", command.usage), node("span", "slash-description", command.description));
      option.append(copy);
      return option;
    }));
    menu.hidden = false;
    this.#positionSlashMenu();
    this.#elements["composer-input"].setAttribute("aria-expanded", "true");
    this.#elements["slash-button"].setAttribute("aria-expanded", "true");
    this.#updateSlashActive();
  }

  #positionSlashMenu() {
    const menu = this.#elements["slash-menu"];
    const topSpace = Math.floor(this.#elements.composer.getBoundingClientRect().top - 24);
    const available = Math.max(48, topSpace);
    menu.style.maxHeight = `${Math.min(340, window.innerHeight * 0.52, available)}px`;
    // Tiny landscape viewports still keep every option reachable by scrolling.
    menu.style.top = topSpace < 48 ? "8px" : "auto";
    menu.style.bottom = topSpace < 48 ? "auto" : "";
  }

  #closeSlashMenu() {
    const menu = this.#elements["slash-menu"];
    if (!menu) return;
    menu.hidden = true;
    this.#slashMatches = [];
    this.#slashIndex = -1;
    this.#elements["composer-input"].setAttribute("aria-expanded", "false");
    this.#elements["composer-input"].removeAttribute("aria-activedescendant");
    this.#elements["slash-button"].setAttribute("aria-expanded", "false");
  }

  #moveSlashSelection(key) {
    if (!this.#slashMatches.length) return;
    if (key === "Home") this.#slashIndex = 0;
    else if (key === "End") this.#slashIndex = this.#slashMatches.length - 1;
    else this.#slashIndex = (this.#slashIndex + (key === "ArrowDown" ? 1 : -1) + this.#slashMatches.length) % this.#slashMatches.length;
    this.#updateSlashActive();
  }

  #updateSlashActive() {
    const options = this.#elements["slash-menu"].querySelectorAll("[data-command]");
    options.forEach((option, index) => option.setAttribute("aria-selected", String(index === this.#slashIndex)));
    const active = options[this.#slashIndex];
    if (active) {
      this.#elements["composer-input"].setAttribute("aria-activedescendant", active.id);
      active.scrollIntoView({ block: "nearest" });
    }
  }

  #chooseSlashCommand(name) {
    const command = this.#commands.find((item) => item.name === name);
    if (!command) return;
    const takesArgument = ["agent", "session", "autonomous", "speak", "autolisten", "notify", "plugin", "mcp", "uploadcap"].includes(name);
    this.#setComposerText(`/${name}${takesArgument ? " " : ""}`);
    this.#closeSlashMenu();
    this.#elements["composer-input"].focus();
    const end = this.#elements["composer-input"].value.length;
    this.#elements["composer-input"].setSelectionRange(end, end);
  }

  #slashButton() {
    if (!this.#elements["slash-menu"].hidden) {
      this.#closeSlashMenu();
      return;
    }
    const input = this.#elements["composer-input"];
    if (!input.value.startsWith("/")) input.value = `/${input.value}`;
    this.#resizeComposer();
    input.focus();
    if (input.value === "/") this.#syncSlashMenu();
    else this.#openSlashMenu(this.#commands);
  }

  #commandNotice(message, kind = "info") {
    const notice = this.#elements["inline-notice"];
    clearTimeout(this.#noticeTimer);
    notice.textContent = message;
    notice.dataset.kind = kind;
    notice.hidden = !message;
    if (message) this.#noticeTimer = setTimeout(() => { notice.hidden = true; }, 2800);
  }

  async #runCommand(command) {
    if (!this.#guardIdle()) return;
    this.#closeSlashMenu();
    this.#elements["composer-input"].setAttribute("aria-busy", "true");
    try {
      const session = await this.#ensureSession(this.#state.active || this.#newConversation(false));
      const sessionId = session.id;
      const payload = await api(`/api/sessions/${encodeURIComponent(sessionId)}/command`, {
        method: "POST", body: { command },
      });
      this.#elements["composer-input"].value = "";
      this.#resizeComposer();
      if (payload.settings) {
        this.#state.settings = payload.settings;
        this.#syncSettings();
      }
      if (payload.sessions) this.#state.sessions = sortedSessions(payload.sessions);
      if (payload.command_session) {
        if (this.#state.active?.id === sessionId) {
          this.#state.active = payload.command_session;
          this.#renderTranscript();
        }
        this.#updateSession(payload.command_session);
      }
      if (payload.session && payload.action?.type !== "select") this.#updateSession(payload.session);
      this.#renderSessions();
      const action = payload.action || {};
      if (action.type === "select") await this.#selectSession(action.session_id, payload.session || null);
      else if (action.type === "draft") this.#newConversation();
      else if (action.type === "mode") {
        this.#state.active.mode = action.mode;
        this.#renderHeader();
      } else if (action.type === "deleted" && this.#state.active?.id === action.session_id) {
        this.#state.active = null;
        if (this.#state.sessions.length) await this.#selectSession(this.#state.sessions[0].id);
        else this.#newConversation();
      } else if (action.type === "details") {
        this.#applyDetails(action.open);
      } else if (action.type === "sessions") {
        this.#sidebar(true);
      } else if (action.type === "listen") {
        this.#speech.listenOnce();
      } else if (action.type === "settings") {
        this.#elements["settings-panel"].showPopover();
      } else if (action.type === "send") {
        if (action.mode && this.#state.active) this.#state.active.mode = action.mode;
        this.#setComposerText(action.prompt || "");
        await this.#sendCurrentMessage();
      }
    } catch (error) {
      this.#toast(errorMessage(error), "error");
    } finally {
      this.#elements["composer-input"].setAttribute("aria-busy", "false");
    }
  }

  #queueAttachments(files) {
    const existing = new Set(this.#attachments.map((item) => item.path));
    let added = 0;
    for (const item of files) {
      if (!item.path || existing.has(item.path) || this.#attachments.length >= 20) continue;
      this.#attachments.push(item);
      existing.add(item.path);
      added += 1;
    }
    this.#renderAttachments();
    return added;
  }

  #updateDeviceSelection() {
    const count = this.#deviceSelection.size;
    this.#elements["attachment-selection-count"].textContent = count
      ? `${count} ${count === 1 ? "file" : "files"} selected`
      : "No files selected";
    this.#elements["attachment-confirm"].disabled = count === 0;
    this.#elements["device-file-list"].querySelectorAll("[data-file-path]").forEach((button) => {
      button.setAttribute("aria-pressed", String(this.#deviceSelection.has(button.dataset.filePath)));
    });
  }

  async #browseDeviceFiles(root = this.#deviceRoot, path = this.#devicePath) {
    const dialog = this.#elements["attachment-dialog"];
    if (!dialog.open) dialog.showModal();
    const list = this.#elements["device-file-list"];
    const status = this.#elements["attachment-picker-status"];
    const rootSelect = this.#elements["attachment-root"];
    this.#elements["attachment-source-label"].textContent = "Termux host";
    this.#elements["attachment-intro"].textContent = "Select existing files. Orion receives their locations, not another copy.";
    this.#elements["remote-upload-panel"].hidden = true;
    this.#elements["attachment-up"].hidden = false;
    this.#elements["attachment-current-path"].hidden = false;
    list.hidden = false;
    this.#elements["attachment-confirm"].hidden = false;
    this.#elements["attachment-upload"].hidden = true;
    status.textContent = "Loading device files…";
    rootSelect.disabled = true;
    this.#elements["attachment-up"].disabled = true;
    try {
      const query = new URLSearchParams({ root });
      if (path) query.set("path", path);
      const payload = await api(`/api/files/browse?${query}`);
      this.#deviceRoot = payload.root;
      this.#devicePath = payload.path;
      this.#deviceParent = payload.parent;
      const rootSignature = JSON.stringify(payload.roots || []);
      if (rootSelect.dataset.signature !== rootSignature) {
        rootSelect.replaceChildren(...(payload.roots || []).map((item) => {
          const option = node("option", "", item.name);
          option.value = item.id;
          return option;
        }));
        rootSelect.dataset.signature = rootSignature;
      }
      rootSelect.value = payload.root;
      this.#elements["attachment-current-path"].textContent = payload.path;
      this.#elements["attachment-current-path"].title = payload.path;
      const entries = (payload.entries || []).map((item) => {
        const directory = item.type === "directory";
        const button = node("button", `device-file-entry${directory ? " directory" : ""}`);
        button.type = "button";
        if (!directory) {
          button.dataset.filePath = item.path;
          button.setAttribute("aria-pressed", String(this.#deviceSelection.has(item.path)));
          button.setAttribute("aria-label", `Select ${item.name}`);
        } else {
          button.setAttribute("aria-label", `Open folder ${item.name}`);
        }
        const copy = node("span", "device-file-copy");
        copy.append(node("span", "device-file-name", item.name));
        if (!directory && Number.isFinite(Number(item.size))) {
          const bytes = Number(item.size);
          const size = bytes >= 1024 * 1024
            ? `${(bytes / (1024 * 1024)).toFixed(1)} MB`
            : bytes >= 1024 ? `${Math.ceil(bytes / 1024)} KB` : `${bytes} B`;
          copy.append(node("span", "device-file-size", size));
        }
        button.append(icon(directory ? "folder" : fileIcon(item)), copy);
        button.addEventListener("click", () => {
          if (directory) {
            this.#browseDeviceFiles(this.#deviceRoot, item.path);
            return;
          }
          if (this.#deviceSelection.has(item.path)) this.#deviceSelection.delete(item.path);
          else if (this.#deviceSelection.size < 20) this.#deviceSelection.add(item.path);
          else {
            status.textContent = "Select at most 20 files at once.";
            return;
          }
          this.#updateDeviceSelection();
        });
        return button;
      });
      if (!entries.length) list.replaceChildren(node("p", "device-file-empty", "This folder has no selectable files."));
      else list.replaceChildren(...entries);
      const notes = [];
      if (payload.truncated) notes.push("Only the first 500 entries are shown.");
      if (payload.skipped) notes.push(`${payload.skipped} unavailable ${payload.skipped === 1 ? "entry" : "entries"} skipped.`);
      status.textContent = notes.join(" ");
      this.#updateDeviceSelection();
    } catch (error) {
      status.textContent = errorMessage(error);
      list.replaceChildren(node("p", "device-file-empty", "Device files could not be listed. Choose another storage location."));
    } finally {
      rootSelect.disabled = false;
      this.#elements["attachment-up"].disabled = !this.#deviceParent;
    }
  }

  async #confirmDeviceFiles() {
    if (!this.#deviceSelection.size) return;
    const button = this.#elements["attachment-confirm"];
    const status = this.#elements["attachment-picker-status"];
    button.disabled = true;
    status.textContent = "Validating file references…";
    try {
      const payload = await api("/api/files/pick", {
        method: "POST", body: { paths: Array.from(this.#deviceSelection) },
      });
      const added = this.#queueAttachments(payload.files || []);
      this.#commandNotice(added
        ? "File references added. No file was uploaded or copied."
        : "Those files are already attached.");
      this.#elements["attachment-dialog"].close();
      this.#elements["composer-input"].focus();
    } catch (error) {
      status.textContent = errorMessage(error);
    } finally {
      this.#updateDeviceSelection();
    }
  }

  #updateRemoteSelection() {
    const count = this.#remoteFiles.length;
    this.#elements["attachment-selection-count"].textContent = count
      ? `${count} ${count === 1 ? "file" : "files"} ready to upload`
      : "No files selected";
    this.#elements["attachment-upload"].disabled = count === 0;
  }

  #showRemoteAttachmentPicker() {
    const dialog = this.#elements["attachment-dialog"];
    const rootSelect = this.#elements["attachment-root"];
    this.#remoteFiles = [];
    this.#elements["remote-file-input"].value = "";
    this.#elements["attachment-source-label"].textContent = "This device";
    this.#elements["attachment-intro"].textContent = "Choose files from this laptop or phone. Upload them to temporary host storage so Orion can access their host paths.";
    rootSelect.replaceChildren();
    const local = node("option", "", "This device (upload)");
    local.value = "upload";
    rootSelect.append(local);
    for (const root of this.#deviceRoots) {
      const option = node("option", "", `${root.name} (open Orion on the host)`);
      option.value = `host-${root.id}`;
      option.disabled = true;
      rootSelect.append(option);
    }
    rootSelect.value = "upload";
    rootSelect.disabled = false;
    this.#elements["attachment-up"].hidden = true;
    this.#elements["remote-upload-panel"].hidden = false;
    this.#elements["attachment-current-path"].hidden = true;
    this.#elements["device-file-list"].hidden = true;
    this.#elements["attachment-confirm"].hidden = true;
    this.#elements["attachment-upload"].hidden = false;
    const mib = this.#maxUploadBytes / (1024 * 1024);
    this.#elements["remote-upload-help"].textContent = this.#maxUploadBytes > 0
      ? `Up to ${mib.toFixed(mib % 1 ? 2 : 0)} MB per file, at most 20 files. Upload only files you want the host agent to access.`
      : "Remote uploads are disabled. Change the shared limit with /uploadcap.";
    this.#elements["attachment-picker-status"].textContent = "Host storage entries are listed for orientation; references are available in a browser on the host.";
    this.#updateRemoteSelection();
    if (!dialog.open) dialog.showModal();
  }

  async #pickAttachments() {
    if (!this.#guardIdle()) return;
    if (this.#remoteAttachments) {
      this.#showRemoteAttachmentPicker();
      return;
    }
    this.#deviceSelection.clear();
    this.#devicePath = "";
    this.#deviceParent = null;
    this.#updateDeviceSelection();
    await this.#browseDeviceFiles("home", "");
  }

  async #uploadRemoteAttachments(files) {
    if (!files.length || !this.#guardIdle()) return;
    const input = this.#elements["remote-file-input"];
    const button = this.#elements["attachment-upload"];
    const attachmentButton = this.#elements["attachment-button"];
    const oversized = files.find((file) => file.size > this.#maxUploadBytes);
    if (this.#maxUploadBytes <= 0 || oversized) {
      const message = this.#maxUploadBytes <= 0
        ? "Remote uploads are disabled. Change the limit with /uploadcap."
        : `${oversized.name} exceeds the ${this.#maxUploadBytes}-byte upload limit.`;
      this.#elements["attachment-picker-status"].textContent = message;
      this.#commandNotice(message, "error");
      input.value = "";
      this.#remoteFiles = [];
      this.#updateRemoteSelection();
      return;
    }
    const form = new FormData();
    for (const file of files) form.append("files", file, file.name);
    button.disabled = true;
    attachmentButton.disabled = true;
    button.setAttribute("aria-busy", "true");
    this.#elements["attachment-picker-status"].textContent = "Uploading files to the Termux-AI host…";
    try {
      const response = await fetch("/api/files/upload", {
        method: "POST", credentials: "same-origin", body: form,
      });
      const payload = await response.json().catch(() => ({}));
      if (response.status === 401) {
        window.location.assign("/auth");
        return;
      }
      if (!response.ok) throw new Error(payload.error || `Upload failed (${response.status})`);
      const added = this.#queueAttachments(payload.files || []);
      this.#maxUploadBytes = Number(payload.max_bytes || this.#maxUploadBytes);
      this.#commandNotice(added
        ? `${added} ${added === 1 ? "file" : "files"} staged on the host. Orion will receive the host paths.`
        : "No new files were added.");
      this.#remoteFiles = [];
      if (added) this.#elements["attachment-dialog"].close();
    } catch (error) {
      this.#elements["attachment-picker-status"].textContent = errorMessage(error);
      this.#toast(errorMessage(error), "error");
    } finally {
      input.value = "";
      this.#remoteFiles = [];
      attachmentButton.disabled = false;
      button.setAttribute("aria-busy", "false");
      this.#updateRemoteSelection();
      if (!this.#elements["attachment-dialog"].open) this.#elements["composer-input"].focus();
    }
  }

  #renderAttachments() {
    const list = this.#elements["attachment-list"];
    list.hidden = this.#attachments.length === 0;
    list.replaceChildren(...this.#attachments.map((item, index) => {
      const chip = node("span", "attachment-chip");
      chip.title = item.path;
      chip.append(icon(fileIcon(item)), node("span", "attachment-name", item.name || item.path));
      const copy = iconButton("copy", `Copy path: ${item.path}`, "attachment-copy");
      copy.dataset.copyPath = item.path;
      const remove = iconButton("close", `Remove ${item.name || item.path}`, "attachment-remove");
      remove.dataset.removeAttachment = String(index);
      chip.append(copy, remove);
      return chip;
    }));
  }

  async #attachmentAction(event) {
    const copy = event.target.closest("[data-copy-path]");
    const remove = event.target.closest("[data-remove-attachment]");
    if (copy) {
      try { await copyText(copy.dataset.copyPath); this.#toast("File path copied"); }
      catch { this.#toast("Clipboard access was blocked", "error"); }
    } else if (remove) {
      const index = Number(remove.dataset.removeAttachment);
      const item = this.#attachments[index];
      if (item?.temporary) {
        remove.disabled = true;
        try {
          await api("/api/files/upload", { method: "DELETE", body: { path: item.path } });
        } catch (error) {
          this.#toast(errorMessage(error), "error");
          remove.disabled = false;
          return;
        }
      }
      this.#attachments.splice(index, 1);
      this.#renderAttachments();
      this.#elements["composer-input"].focus();
    }
  }

  async #sendCurrentMessage() {
    const currentId = this.#state.active?.id;
    if (currentId && (this.#runs.has(currentId) || this.#serverActive.has(currentId))) {
      await this.#cancelCurrentMessage(currentId);
      return;
    }
    const input = this.#elements["composer-input"];
    const prompt = input.value.trim();
    if (prompt.startsWith("/")) {
      await this.#runCommand(prompt);
      return;
    }
    const attachments = this.#attachments.map((item) => ({ ...item }));
    if (!prompt && !attachments.length) {
      input.focus();
      return;
    }
    const draft = this.#state.active || this.#newConversation(false);
    let session = draft;
    if (!draft.id) {
      try {
        session = await this.#ensureSession(draft);
      } catch (error) {
        this.#toast(errorMessage(error), "error");
        return;
      }
    }
    if (!session) return;

    const sessionId = session.id;
    const localId = `local-${crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`}`;
    const localUser = {
      id: localId,
      role: "user",
      content: prompt,
      attachments,
      created_at: new Date().toISOString(),
    };
    const run = {
      session,
      localUser,
      prompt,
      attachments,
      controller: new AbortController(),
      label: "Contacting Orion",
      thinkingElement: null,
      userElement: null,
      replyReceived: false,
      streamFailed: false,
      rejected: false,
      redirecting: false,
      stopping: false,
      cancelled: false,
    };
    this.#runs.set(sessionId, run);
    run.session.messages ||= [];
    run.session.messages.push(localUser);
    if (this.#state.active?.id === sessionId) {
      run.userElement = this.#appendMessage(localUser);
      input.value = "";
      this.#attachments = [];
      this.#renderAttachments();
      this.#closeSlashMenu();
      this.#resizeComposer();
      this.#speech.pause();
      this.#player.stop();
      run.thinkingElement = this.#thinking(run.label);
      this.#elements.transcript.append(run.thinkingElement);
      this.#scrollToLatest();
    }
    this.#syncActivityState(run.label);
    this.#renderSessions();

    try {
      const response = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/messages`, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
        body: JSON.stringify({ message: prompt, attachments }),
        signal: run.controller.signal,
      });
      if (!response.ok) {
        run.rejected = true;
        const payload = await response.json().catch(() => ({}));
        if (response.status === 401) {
          run.redirecting = true;
          window.location.assign("/auth");
        }
        throw new Error(payload.error || `The server returned ${response.status}`);
      }
      if (!response.body) throw new Error("This browser did not expose the response stream");
      await this.#consumeEventStream(response, async (event) => {
        if (event.type === "status") {
          if (event.status === "received" && event.message?.role === "user") {
            Object.assign(localUser, event.message);
            if (run.userElement?.isConnected) run.userElement.message = localUser;
          }
          const labels = {
            received: "Message received",
            queued: "Waiting for the current turn",
            thinking: "Thinking",
          };
          run.label = run.stopping ? "Stopping" : (labels[event.status] || "Working");
          this.#updateThinking(run.label, sessionId);
        } else if (event.type === "message") {
          run.replyReceived = true;
          run.reply = event.message;
          run.thinkingElement?.remove();
          this.#updateSession(event.session);
          const viewing = this.#state.active?.id === sessionId;
          if (viewing) {
            run.session = this.#state.active;
            const messages = this.#state.active.messages ||= [];
            if (!messages.some((message) => String(message.id) === String(event.message.id))) {
              messages.push(event.message);
            }
            const messageElement = this.#appendMessage(event.message);
            if (this.#state.settings.speak) {
              this.#player.speak(event.message, messageElement.querySelector('[data-action="speak"]'));
            }
          } else {
            run.session = event.session;
            this.#toast(`Reply ready in ${event.session.title}`);
          }
          if (!viewing || document.hidden) {
            this.#unreadSessions.add(sessionId);
            this.#freshReplies.set(sessionId, event.message.id);
          }
          this.#renderSessions();
          this.#browserNotification(sessionId, event.message);
        } else if (event.type === "cancelled") {
          run.cancelled = true;
          run.stopping = true;
          this.#stoppingSessions.add(sessionId);
          run.thinkingElement?.remove();
          if (event.session) this.#updateSession(event.session);
          this.#showStopped(sessionId, event.message);
          if (this.#state.active?.id === sessionId) {
            this.#commandNotice("Turn stopped. No late assistant reply will be saved.");
          }
        } else if (event.type === "error") {
          run.streamFailed = true;
          if (this.#state.active?.id === sessionId) {
            this.#appendError(event.error || "Inference failed");
          }
          this.#toast(event.error || "Inference failed", "error");
        }
      });
      if (!run.replyReceived && !run.streamFailed && !run.cancelled) {
        const message = "The response stream ended without a reply. Reopen this chat to check its history.";
        if (this.#state.active?.id === sessionId) this.#appendError(message);
        else this.#toast(message, "error");
      }
    } catch (error) {
      const intentionalAbort = error?.name === "AbortError" && run.stopping;
      if (run.rejected) {
        run.session.messages = (run.session.messages || []).filter((message) => message.id !== localId);
        run.userElement?.remove();
        if (this.#state.active?.id === sessionId && !input.value.trim()) {
          input.value = prompt;
          this.#attachments = attachments;
          this.#renderAttachments();
          this.#resizeComposer();
        }
      }
      if (!run.redirecting && !intentionalAbort) {
        const detail = run.rejected
          ? errorMessage(error)
          : `${errorMessage(error)} The server may have received your message. Reopen the chat before sending it again.`;
        if (this.#state.active?.id === sessionId) this.#appendError(detail);
        this.#toast(errorMessage(error), "error");
      }
    } finally {
      run.thinkingElement?.remove();
      if (this.#runs.get(sessionId) === run) this.#runs.delete(sessionId);
      if (run.replyReceived || run.cancelled) this.#serverActive.delete(sessionId);
      this.#syncActivityState();
      this.#renderSessions();
      if (!run.redirecting && this.#state.active?.id === sessionId && !this.#state.generating) {
        this.#elements["composer-input"].focus();
        if (this.#state.settings.autolisten) this.#speech.resumeAuto();
      }
      this.#requestLiveSync();
    }
  }

  async #cancelCurrentMessage(sessionId) {
    const run = this.#runs.get(sessionId);
    if (run) {
      run.stopping = true;
      run.label = "Stopping";
      this.#updateThinking("Stopping", sessionId);
    }
    this.#stoppingSessions.add(sessionId);
    this.#syncActivityState("Stopping");
    try {
      const payload = await api(`/api/sessions/${encodeURIComponent(sessionId)}/cancel`, {
        method: "POST",
        body: {},
      });
      if (run) run.cancelled = true;
      if (payload.session) this.#updateSession(payload.session);
      this.#showStopped(sessionId, payload.message);
      run?.controller.abort();
      if (this.#state.active?.id === sessionId) {
        this.#commandNotice("Stop requested. An in-flight provider call ends at its next safe boundary; no late reply will be saved.");
      }
    } catch (error) {
      this.#stoppingSessions.delete(sessionId);
      if (run) run.stopping = false;
      if (error?.status === 409) this.#serverActive.delete(sessionId);
      this.#toast(errorMessage(error), "error");
    } finally {
      this.#syncActivityState();
      this.#renderSessions();
      this.#requestLiveSync();
    }
  }

  async #consumeEventStream(response, onEvent) {
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    const consumeBlock = async (block) => {
      const data = block.split(/\r?\n/)
        .filter((line) => line.startsWith("data:"))
        .map((line) => line.slice(5).trimStart())
        .join("\n");
      if (data) await onEvent(JSON.parse(data));
    };
    try {
      while (true) {
        const { value, done } = await reader.read();
        buffer += value || "";
        const blocks = buffer.split(/\r?\n\r?\n/);
        buffer = blocks.pop() || "";
        for (const block of blocks) await consumeBlock(block);
        if (done) break;
      }
      if (buffer.trim()) await consumeBlock(buffer);
    } finally {
      reader.releaseLock();
    }
  }

  #showStopped(sessionId, message = null) {
    const run = this.#runs.get(sessionId);
    const session = run?.session || (this.#state.active?.id === sessionId ? this.#state.active : null);
    const stopped = message || {
      id: `stopped-${crypto.randomUUID?.() || Date.now()}`,
      role: "status",
      content: "Stopped by user",
      created_at: new Date().toISOString(),
    };
    if (session) {
      session.messages ||= [];
      if (!session.messages.some((item) => String(item.id) === String(stopped.id))) {
        session.messages.push(stopped);
      }
    }
    if (this.#state.active?.id === sessionId) {
      const exists = Array.from(this.#elements.transcript.querySelectorAll('chat-message[data-role="status"]'))
        .some((element) => String(element.dataset.messageId) === String(stopped.id));
      if (!exists) this.#appendMessage(stopped);
    }
  }

  #thinking(label) {
    const wrapper = node("div", "message thinking-message");
    wrapper.dataset.role = "assistant";
    const card = node("div", "thinking-card");
    const copy = node("span", "thinking-copy", label);
    card.append(copy);
    wrapper.append(card);
    return wrapper;
  }

  #updateThinking(label, sessionId = this.#state.active?.id) {
    const run = this.#runs.get(sessionId);
    const copy = run?.thinkingElement?.querySelector(".thinking-copy");
    if (copy) copy.textContent = label;
    if (this.#state.active?.id === sessionId) this.#updateGeneratingLabel(label);
  }

  #syncActivityState(label = "") {
    const activeId = this.#state.active?.id;
    const stopping = Boolean(activeId && this.#stoppingSessions.has(activeId));
    const generating = Boolean(activeId && (this.#runs.has(activeId) || this.#serverActive.has(activeId)));
    this.#state.generating = generating;
    this.dataset.generating = String(this.#runs.size > 0 || this.#serverActive.size > 0);
    const send = this.#elements["send-button"];
    send.disabled = stopping;
    send.dataset.state = stopping ? "stopping" : (generating ? "stop" : "send");
    send.setAttribute("aria-label", stopping ? "Stopping reply" : (generating ? "Stop reply" : "Send message"));
    send.title = stopping ? "Waiting for the next safe boundary" : (generating ? "Stop reply; an in-flight provider call finishes at a safe boundary" : "Send message");
    send.querySelector("use").setAttribute("href", generating ? "#i-stop" : "#i-send");
    send.querySelector("span").textContent = stopping ? "Stopping" : (generating ? "Stop" : "Send");
    this.#elements["attachment-button"].disabled = generating;
    this.#elements["slash-button"].disabled = generating;
    this.#elements["new-chat-button"].disabled = false;
    this.#elements["composer-input"].setAttribute("aria-busy", String(generating));
    this.#updateGeneratingLabel(stopping ? "Stopping" : label);
  }

  #updateGeneratingLabel(label = "") {
    const run = this.#runs.get(this.#state.active?.id);
    this.#elements["session-state"].textContent = this.#state.generating
      ? (label || run?.label || "Working")
      : "Ready";
  }

  #appendError(message) {
    const error = node("div", "error-message", message);
    error.setAttribute("role", "alert");
    this.#elements.transcript.append(error);
    this.#scrollToLatest();
  }

  #guardIdle() {
    if (!this.#state.generating) return true;
    this.#toast("Stop the current reply before changing this chat or running a command.");
    return false;
  }

  #resizeComposer() {
    this.#syncComposerState();
  }

  #syncComposerState() {
    const input = this.#elements["composer-input"];
    const form = this.#elements.composer;
    const active = form.contains(document.activeElement) || Boolean(input.value) || this.#attachments.length > 0;
    const wasMaximized = form.dataset.maximized === "true";
    // Value-based detection cannot be inflated by the maximized element's own
    // min-height. Clearing or sending always releases the maximized state.
    const hasText = input.value.length > 0;
    const lineCount = input.value.split(/\r?\n/).length;
    const large = hasText && (
      lineCount >= 4 || input.value.length >= 220 || (!wasMaximized && input.scrollHeight > 96)
    );
    const maximized = wasMaximized && large;
    form.dataset.active = String(active);
    form.dataset.maximized = String(maximized);
    input.style.height = "auto";
    if (!CSS.supports("field-sizing", "content")) {
      const limit = maximized ? Math.round(window.innerHeight * 0.58) : (active ? 190 : 44);
      input.style.height = maximized ? `${limit}px` : `${Math.min(input.scrollHeight, limit)}px`;
    }
    const button = this.#elements["composer-expand"];
    button.hidden = !large;
    button.setAttribute("aria-expanded", String(maximized));
    button.setAttribute("aria-label", maximized ? "Restore message box" : "Maximize message box");
    button.title = maximized ? "Restore message box" : "Maximize message box";
    button.querySelector("use").setAttribute("href", maximized ? "#i-collapse" : "#i-expand");
  }

  #toggleComposerMaximized(force) {
    const form = this.#elements.composer;
    const expand = typeof force === "boolean" ? force : form.dataset.maximized !== "true";
    form.dataset.maximized = String(expand);
    this.#syncComposerState();
    this.#elements["composer-input"].focus();
  }

  #setComposerText(text) {
    this.#elements["composer-input"].value = text;
    this.#resizeComposer();
  }

  #scrollToLatest(behavior = "smooth") {
    const scroller = this.#elements["conversation-scroll"];
    const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
    scroller.scrollTo({ top: scroller.scrollHeight, behavior: reduced ? "auto" : behavior });
    this.#elements["jump-latest"].hidden = true;
  }

  #updateJumpButton() {
    const scroller = this.#elements["conversation-scroll"];
    const distance = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight;
    this.#elements["jump-latest"].hidden = distance < 280;
  }

  #setHeaderHidden(hidden) {
    this.dataset.headerHidden = String(Boolean(hidden));
    document.querySelector(".topbar").inert = Boolean(hidden);
  }

  #onConversationScroll() {
    this.#updateJumpButton();
    if (this.#headerFrame) return;
    this.#headerFrame = requestAnimationFrame(() => {
      this.#headerFrame = null;
      const scroller = this.#elements["conversation-scroll"];
      const top = Math.max(0, scroller.scrollTop);
      const delta = top - this.#headerLastScroll;
      if (top < 24 || delta < -6) this.#setHeaderHidden(false);
      else if (top > 72 && delta > 6) this.#setHeaderHidden(true);
      this.#headerLastScroll = top;
    });
  }

  #syncSettings() {
    this.#elements["settings-panel"].querySelectorAll("[data-setting]").forEach((button) => {
      button.setAttribute("aria-checked", String(Boolean(this.#state.settings[button.dataset.setting])));
    });
    this.#elements["autonomy-setting"].value = this.#state.settings.autonomous;
    const cap = Number(this.#state.settings.upload_cap_bytes || 0);
    this.#elements["upload-cap-label"].textContent = cap ? `${(cap / (1024 * 1024)).toFixed(cap % (1024 * 1024) ? 2 : 0)} MB per file` : "Uploads disabled";
    if (!this.#speechDirty && !this.#elements["settings-panel"].matches(":popover-open")) {
      this.#syncSpeechSettings();
    }
  }

  #syncSpeechSettings(force = false) {
    const model = this.#elements["speech-model-setting"];
    const edgeInput = this.#elements["edge-voice-setting"];
    if (!force && (
      this.#speechDirty
      || this.#elements["settings-panel"].matches(":popover-open")
      || document.activeElement === model
      || document.activeElement === edgeInput
    )) return;
    const speech = this.#state.settings.speech || {};
    const choices = Array.isArray(speech.choices) ? speech.choices : [];
    const signature = JSON.stringify(choices.map((choice) => [choice.id, choice.label]));
    if (force || signature !== this.#speechOptionSignature) {
      model.replaceChildren(...choices.map((choice) => {
        const option = node("option", "", choice.label || choice.id);
        option.value = choice.id;
        return option;
      }));
      const edge = node("option", "", "Edge TTS only");
      edge.value = "edge-tts";
      model.append(edge);
      this.#speechOptionSignature = signature;
    }
    model.value = speech.selected || "edge-tts";
    if (force || document.activeElement !== edgeInput) edgeInput.value = speech.edge_voice || "";
    this.#syncSpeechVoices(speech.voice || "", force);
  }

  #syncSpeechVoices(selectedVoice = "", force = false) {
    const speech = this.#state.settings.speech || {};
    const selected = this.#elements["speech-model-setting"].value;
    const choice = (speech.choices || []).find((item) => item.id === selected);
    const select = this.#elements["speech-voice-setting"];
    if (!force && document.activeElement === select) return;
    const voices = choice?.voices || [];
    const signature = JSON.stringify([selected, voices]);
    if (force || signature !== this.#voiceOptionSignature) {
      select.replaceChildren(...voices.map((voice) => {
        const option = node("option", "", voice);
        option.value = voice;
        return option;
      }));
      this.#voiceOptionSignature = signature;
    }
    if (selectedVoice && voices.includes(selectedVoice)) select.value = selectedVoice;
    select.disabled = !choice || !voices.length;
  }

  #applyDetails(open) {
    this.#elements.transcript.querySelectorAll(".trace-details").forEach((details) => {
      details.open = Boolean(open);
    });
  }

  async #changeSpeech() {
    const button = this.#elements["speech-save-button"];
    const model = this.#elements["speech-model-setting"].value;
    const voice = this.#elements["speech-voice-setting"].value;
    const edge_voice = this.#elements["edge-voice-setting"].value.trim();
    button.disabled = true;
    try {
      const payload = await api("/api/settings", {
        method: "PATCH", body: { speech: { model, voice, edge_voice } },
      });
      this.#state.settings = payload.settings;
      this.#speechDirty = false;
      this.#syncSettings();
      this.#syncSpeechSettings(true);
      this.#commandNotice("Speech settings saved for terminal and browser output.");
    } catch (error) {
      this.#toast(errorMessage(error), "error");
    } finally {
      button.disabled = false;
    }
  }

  async #changeSetting(key, value, source) {
    if (key === "autolisten" && value && !this.#speech.recognitionSupported) {
      this.#toast("Auto listen needs a browser with speech recognition support.", "error");
      return;
    }
    const previous = this.#state.settings[key];
    if (key === "notify" && value && "Notification" in window && Notification.permission === "default") {
      try {
        await Notification.requestPermission();
      } catch {
        this.#toast("Browser notification permission could not be requested.");
      }
    }
    this.#state.settings[key] = value;
    this.#syncSettings();
    source.disabled = true;
    if (key === "autolisten") this.#speech.setAutoListen(value);
    if (key === "speak" && !value) this.#player.stop();
    if (key === "show_details") this.#applyDetails(value);
    try {
      const payload = await api("/api/settings", { method: "PATCH", body: { [key]: value } });
      this.#state.settings = payload.settings;
      this.#syncSettings();
      if (key === "notify" && value && "Notification" in window && Notification.permission === "denied") {
        this.#toast("Device notifications are on; browser notifications remain blocked.");
      }
    } catch (error) {
      this.#state.settings[key] = previous;
      this.#syncSettings();
      if (key === "autolisten") this.#speech.setAutoListen(previous);
      if (key === "show_details") this.#applyDetails(previous);
      if (error?.status !== 401) this.#toast(errorMessage(error), "error");
    } finally {
      source.disabled = false;
    }
  }

  #toggleListening() {
    if (this.#speech.listening) {
      this.#speech.stop();
      return;
    }
    if (this.#state.generating) {
      this.#toast("Listening resumes after the current reply.");
      return;
    }
    if (this.#state.settings.autolisten) this.#speech.setAutoListen(true);
    else this.#speech.listenOnce();
  }

  #listeningChanged(active, mode) {
    this.#elements["listen-button"].dataset.listening = String(active);
    this.#elements["listen-button"].setAttribute("aria-label", active ? "Stop listening" : "Listen once");
    this.#elements["listening-label"].hidden = !active;
    this.#elements["input-mode-hint"].hidden = active;
    if (active) {
      this.#elements["listening-label"].textContent = mode === "auto" ? "Listening with auto send…" : "Listening…";
    }
  }

  #speechError(message, fatal) {
    this.#toast(message, "error");
    if (fatal && this.#state.settings.autolisten) {
      this.#changeSetting("autolisten", false, this.#elements["settings-panel"].querySelector('[data-setting="autolisten"]'));
    }
  }

  #browserNotification(sessionId, message) {
    if (!this.#state.settings.notify || !document.hidden) return;
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    const notification = new Notification("Orion replied", {
      body: String(message.content || "Reply ready").replace(/\s+/g, " ").slice(0, 180),
      tag: `orion-${sessionId}`,
    });
    const expiry = setTimeout(() => notification.close(), 8000);
    notification.onclick = () => {
      clearTimeout(expiry);
      window.focus();
      this.#selectSession(sessionId);
      notification.close();
    };
  }
  async #toggleMode() {
    if (!this.#guardIdle() || !this.#state.active) return;
    const active = this.#state.active;
    const mode = active.mode === "agent" ? "chat" : "agent";
    if (!active.id) {
      active.mode = mode;
      active.updated_at = new Date().toISOString();
      this.#renderHeader();
      return;
    }
    const button = this.#elements["mode-button"];
    button.disabled = true;
    try {
      const payload = await api(`/api/sessions/${encodeURIComponent(active.id)}`, {
        method: "PATCH",
        body: { mode },
      });
      this.#updateSession(payload.session);
    } catch (error) {
      this.#toast(errorMessage(error), "error");
    } finally {
      button.disabled = false;
    }
  }

  #confirmDelete() {
    if (!this.#guardIdle() || !this.#state.active) return;
    this.#pendingDeleteId = this.#state.active.id;
    this.#elements["delete-dialog"].showModal();
  }

  async #deleteSession(sessionId) {
    try {
      await api(`/api/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
      this.#state.sessions = this.#state.sessions.filter((session) => session.id !== sessionId);
      this.#state.active = null;
      this.#player.stop();
      if (this.#state.sessions.length) await this.#selectSession(this.#state.sessions[0].id);
      else this.#newConversation();
      this.#toast("Conversation deleted");
    } catch (error) {
      this.#toast(errorMessage(error), "error");
    }
  }

  #openRename() {
    if (!this.#guardIdle() || !this.#state.active) return;
    this.#elements["rename-input"].setCustomValidity("");
    this.#elements["rename-input"].value = this.#state.active.title;
    this.#elements["rename-dialog"].showModal();
    this.#elements["rename-input"].select();
  }

  async #renameSession(event) {
    event.preventDefault();
    if (!this.#state.active) return;
    const title = this.#elements["rename-input"].value.trim();
    if (!title) {
      this.#elements["rename-input"].setCustomValidity("Enter at least one non-space character.");
      this.#elements["rename-input"].reportValidity();
      this.#elements["rename-input"].focus();
      return;
    }
    try {
      const payload = await api(`/api/sessions/${encodeURIComponent(this.#state.active.id)}`, {
        method: "PATCH",
        body: { title },
      });
      this.#updateSession(payload.session);
      this.#elements["rename-dialog"].close();
      this.#toast("Conversation renamed");
    } catch (error) {
      if (error?.status !== 401) this.#toast(errorMessage(error), "error");
    }
  }

  #initializeTheme() {
    const system = matchMedia("(prefers-color-scheme: dark)");
    system.addEventListener("change", () => {
      if (document.querySelector('meta[name="color-scheme"]').content === "light dark") {
        this.#applyTheme();
      }
    });
    window.addEventListener("storage", (event) => {
      if (event.key !== "orion-theme") return;
      const selected = event.newValue === "light" || event.newValue === "dark" ? event.newValue : "light dark";
      document.querySelector('meta[name="color-scheme"]').content = selected;
      this.#applyTheme();
    });
    this.#applyTheme();
  }

  #resolvedTheme() {
    const selected = document.querySelector('meta[name="color-scheme"]').content;
    if (selected === "dark") return "dark";
    if (selected === "light") return "light";
    return matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }

  #selectTheme(preference) {
    if (!["system", "light", "dark"].includes(preference)) return;
    try {
      if (preference === "system") localStorage.removeItem("orion-theme");
      else localStorage.setItem("orion-theme", preference);
    } catch {
      // The meta override still works when storage is unavailable.
    }
    document.querySelector('meta[name="color-scheme"]').content = preference === "system" ? "light dark" : preference;
    this.#applyTheme();
  }

  #toggleTheme() {
    const target = this.#resolvedTheme() === "dark" ? "light" : "dark";
    const system = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    this.#selectTheme(target === system ? "system" : target);
  }

  #applyTheme() {
    const dark = this.#resolvedTheme() === "dark";
    const selected = document.querySelector('meta[name="color-scheme"]').content;
    this.#elements["theme-button"].setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
    this.#elements["theme-button"].querySelector("use").setAttribute("href", dark ? "#i-sun" : "#i-moon");
    this.#elements["theme-setting"].value = selected === "light dark" ? "system" : selected;
    document.querySelector('meta[name="theme-color"]').content = dark ? "#0f1114" : "#f1f3f4";
    syncLivePreviewThemes();
  }

  #desktopSidebarPreference() {
    // A fresh page opens on the conversation, not with the library covering it.
    return false;
  }

  #applySidebarPreference() {
    this.#sidebar(this.#desktopQuery.matches ? this.#desktopSidebarPreference() : false, false);
  }

  #initializeSidebar() {
    let width = 296;
    try {
      width = Number(localStorage.getItem("orion-sidebar-width")) || width;
    } catch {
      // The default width still works when storage is unavailable.
    }
    this.#resizeSidebar(width);
    this.#applySidebarPreference();
  }

  #sidebar(open, moveFocus = true) {
    const desktop = this.#desktopQuery.matches;
    const sidebar = this.#elements.sidebar;
    const backdrop = this.#elements["sidebar-backdrop"];
    const main = document.querySelector(".main-stage");
    const opener = this.#elements["sidebar-open"];
    const wasOpen = this.dataset.sidebarOpen === "true";
    const expanded = Boolean(open);
    const returnFocus = !expanded && wasOpen && (
      sidebar.contains(document.activeElement) || backdrop === document.activeElement
    );

    this.dataset.sidebarOpen = String(expanded);
    backdrop.hidden = desktop || !expanded;
    backdrop.tabIndex = !desktop && expanded ? 0 : -1;
    sidebar.inert = !expanded;
    sidebar.setAttribute("aria-hidden", String(!expanded));
    main.inert = !desktop && expanded;
    opener.setAttribute("aria-expanded", String(expanded));
    opener.setAttribute("aria-label", expanded ? "Collapse chats" : "Open chats");
    opener.title = expanded ? "Collapse chats" : "Open chats";
    if (!moveFocus) return;
    if (expanded) this.#elements["sidebar-close"].focus();
    else if (returnFocus) opener.focus();
  }

  #sidebarAfterSelection() {
    if (!this.#desktopQuery.matches) this.#sidebar(false);
  }

  #sidebarBounds() {
    return { min: 220, max: Math.min(480, Math.max(260, window.innerWidth - 360)) };
  }

  #resizeSidebar(width, persist = false) {
    const { min, max } = this.#sidebarBounds();
    const next = Math.max(min, Math.min(max, Math.round(Number(width) || 296)));
    this.#sidebarWidth = next;
    this.style.setProperty("--sidebar-width", `${next}px`);
    const handle = this.#elements["sidebar-resizer"];
    handle.setAttribute("aria-valuenow", String(next));
    handle.setAttribute("aria-valuemin", String(min));
    handle.setAttribute("aria-valuemax", String(max));
    handle.setAttribute("aria-valuetext", `${next} pixels`);
    if (persist) {
      try {
        localStorage.setItem("orion-sidebar-width", String(next));
      } catch {
        // Resizing remains available without persistent storage.
      }
    }
  }

  #initializeSidebarResizer() {
    const handle = this.#elements["sidebar-resizer"];
    let drag = null;
    const finish = (event) => {
      if (!drag || event.pointerId !== drag.id) return;
      drag = null;
      delete this.dataset.resizing;
      if (handle.hasPointerCapture(event.pointerId)) handle.releasePointerCapture(event.pointerId);
      this.#resizeSidebar(this.#sidebarWidth, true);
    };
    handle.addEventListener("pointerdown", (event) => {
      if (!this.#desktopQuery.matches || this.dataset.sidebarOpen !== "true" || event.button !== 0) return;
      drag = { id: event.pointerId, x: event.clientX, width: this.#sidebarWidth };
      this.dataset.resizing = "true";
      handle.setPointerCapture(event.pointerId);
      event.preventDefault();
    });
    handle.addEventListener("pointermove", (event) => {
      if (!drag || event.pointerId !== drag.id) return;
      this.#resizeSidebar(drag.width + event.clientX - drag.x);
    });
    handle.addEventListener("pointerup", finish);
    handle.addEventListener("pointercancel", finish);
    handle.addEventListener("dblclick", () => this.#resizeSidebar(296, true));
    handle.addEventListener("keydown", (event) => {
      let next = this.#sidebarWidth;
      const step = event.shiftKey ? 32 : 16;
      if (event.key === "ArrowLeft") next -= step;
      else if (event.key === "ArrowRight") next += step;
      else if (event.key === "Home") next = this.#sidebarBounds().min;
      else if (event.key === "End") next = this.#sidebarBounds().max;
      else return;
      event.preventDefault();
      this.#resizeSidebar(next, true);
    });
  }

  #keyboard(event) {
    if (document.querySelector("dialog[open]")) return;
    const typing = event.target.matches("input, textarea, select, [contenteditable=true]");
    if ((event.ctrlKey || event.metaKey) && event.shiftKey && event.key.toLowerCase() === "n") {
      event.preventDefault();
      this.#newConversation();
    } else if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "o") {
      event.preventDefault();
      this.#changeSetting("show_details", !this.#state.settings.show_details,
        this.#elements["settings-panel"].querySelector('[data-setting="show_details"]'));
    } else if (event.key === "/" && !typing) {
      event.preventDefault();
      this.#sidebar(true);
      this.#elements["session-search"].focus();
    } else if (event.key === "Escape") {
      this.#sidebar(false);
    }
  }

  #toast(message, kind = "info") {
    if (!message) return;
    const region = this.#elements["toast-region"];
    const toast = node("div", "toast");
    toast.dataset.kind = kind;
    toast.setAttribute("role", kind === "error" ? "alert" : "status");
    const copy = node("span", "toast-copy", message);
    const close = iconButton("close", "Dismiss notification", "toast-close");
    toast.append(copy, close);
    let timer = null;
    let exitTimer = null;
    let leaving = false;
    const finish = () => {
      clearTimeout(timer);
      clearTimeout(exitTimer);
      toast.remove();
    };
    const dismiss = (immediate = false) => {
      if (leaving) return;
      leaving = true;
      clearTimeout(timer);
      close.disabled = true;
      if (immediate || matchMedia("(prefers-reduced-motion: reduce)").matches) {
        finish();
        return;
      }
      toast.dataset.leaving = "true";
      toast.setAttribute("aria-hidden", "true");
      toast.addEventListener("animationend", (event) => {
        if (event.target === toast && event.animationName === "toast-exit") finish();
      });
      // Normal removal follows animationend. This computed-duration timer is
      // only a safety net for browsers that suppress the event.
      const exitMilliseconds = Number.parseFloat(getComputedStyle(toast).animationDuration) * 1000;
      const fallbackDelay = Number.isFinite(exitMilliseconds) && exitMilliseconds > 0
        ? exitMilliseconds + 40
        : 180;
      exitTimer = setTimeout(finish, fallbackDelay);
    };
    timer = setTimeout(() => dismiss(), 2500);
    close.addEventListener("click", () => dismiss());
    toast.dismiss = dismiss;
    region.append(toast);
    while (region.childElementCount > 4) {
      const oldest = region.firstElementChild;
      if (oldest?.dismiss) oldest.dismiss(true);
      else oldest?.remove();
    }
  }
}

customElements.define("chat-message", ChatMessage);
customElements.define("session-list", SessionList);
customElements.define("chat-transcript", ChatTranscript);
customElements.define("orion-app", OrionApp);
