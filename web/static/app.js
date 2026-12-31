import { api, completedSessionIds, copyText, errorMessage, fileIcon, icon, iconButton, isBlankSession, node, sortedSessions } from "./js/utils.js";
import { ChatMessage, ChatTranscript, SessionList } from "./js/components.js";
import { SpeechController, SpeechPlayer } from "./js/speech.js";
import { syncLivePreviewThemes } from "./js/rich_text.js";
import { BottomPinner } from "./js/scroll.js";

const WS_CONNECTING = window.WebSocket?.CONNECTING ?? 0;
const WS_OPEN = window.WebSocket?.OPEN ?? 1;
const WS_CLOSING = window.WebSocket?.CLOSING ?? 2;
const FOLLOW_LATEST_THRESHOLD = 420;
const LIBRARY_LONG_PRESS_MS = 500;
const LIBRARY_DRAG_THRESHOLD = 10;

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
  #pendingDeleteIds = null;
  #librarySelecting = false;
  #librarySelected = new Set();
  #libraryGesture = null;
  #libraryClickSuppressed = false;
  #pendingRenameId = null;
  #view = "chat";
  #pendingPermission = null;
  #pendingQuestion = null;
  #spokenAskIds = new Set();
  #commands = [];
  #attachments = [];
  #slashMatches = [];
  #slashIndex = -1;
  #desktopQuery = matchMedia("(min-width: 841px)");
  #sidebarWidth = 296;
  #remoteAttachments = false;
  #maxUploadBytes = 10 * 1024 * 1024;
  #noticeTimer = null;
  #titleAnim = null;
  #titleAnimToken = 0;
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
  #remoteSeq = new Map();
  #openingSessionId = null;
  #openingRevision = 0;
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
  #historySessionId = null;
  #historyHasOlder = false;
  #historyBefore = null;
  #historyLoading = false;
  #historyReady = false;
  #pinner = null;

  connectedCallback() {
    if (this.#speech) return;
    const ids = [
      "session-list", "session-search", "session-count", "session-library-toggle", "new-chat-button",
      "session-library-page", "library-session-list", "library-search", "library-back-button",
      "library-select-bar", "library-select-count", "library-delete-selected", "library-select-cancel",
      "connection-label", "conversation-title", "conversation-scroll", "transcript",
      "session-open-loading", "session-loading-label", "session-state",
      "composer", "composer-input", "composer-expand", "send-button", "listen-button", "listening-label",
      "input-mode-hint", "mode-label", "mode-button", "mode-button-label",
      "rename-button", "delete-button", "theme-button", "theme-setting", "settings-panel", "autonomy-setting",
      "voice-setting", "delete-dialog", "rename-dialog", "rename-form", "rename-input",
      "permission-dialog", "permission-list", "permission-allow", "permission-deny",
      "question-dialog", "question-form", "question-kind", "question-text", "question-options",
      "question-custom-label", "question-custom", "question-hint", "question-cancel", "question-send",
      "rename-cancel", "delete-description", "toast-region", "inline-notice", "jump-latest", "sidebar-backdrop",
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
    this.#view = location.pathname === "/sessions" ? "library" : "chat";
    this.#syncView();
    if (!this.#speech.recognitionSupported) {
      this.#elements["listen-button"].disabled = true;
      this.#elements["listen-button"].title = "Speech recognition is not available in this browser";
    }
    // Paint the session-loading atom before the first network round trip
    // whenever the boot target is knowable now: a saved-chat deep link
    // (the server also renders this state, but a bfcache/back-forward
    // restore may not) or a reply this browser still owes
    // (orion-resume-reply). #load() confirms the target once
    // /api/bootstrap returns and re-runs #beginBootSession with the real
    // title; the new-chat empty state never flashes mid-boot.
    let resumeHint = "";
    try { resumeHint = localStorage.getItem("orion-resume-reply") || ""; } catch {}
    const bootHint = this.#sessionIdFromPath()
      || (this.#view === "chat" ? resumeHint : "");
    if (bootHint) this.#beginBootSession(bootHint);
    this.#load().finally(() => { this.dataset.loadSettled = "true"; this.#connectLive(); });
  }

  disconnectedCallback() {
    this.#stopLive();
    this.#cancelLibraryGesture();
    clearTimeout(this.#noticeTimer);
    this.#player?.stop();
    this.#speech?.stop();
  }

  #bindEvents() {
    const el = this.#elements;
    el["new-chat-button"].addEventListener("click", () => this.#newConversation(true, true));
    el["session-library-toggle"].addEventListener("click", () => this.#openLibrary());
    el["library-back-button"].addEventListener("click", () => this.#backToChat());
    el["library-select-cancel"].addEventListener("click", () => this.#exitLibrarySelect());
    el["library-delete-selected"].addEventListener("click", () => this.#confirmDelete([...this.#librarySelected]));
    el["session-list"].addEventListener("click", (event) => {
      const control = event.target.closest("[data-action]");
      const item = event.target.closest("[data-session-id]");
      const sessionId = control?.dataset.sessionId || item?.dataset.sessionId;
      if (sessionId) this.#selectSession(sessionId);
    });
    const libraryList = el["library-session-list"];
    libraryList.addEventListener("click", (event) => {
      if (this.#libraryClickSuppressed) {
        const suppressed = this.#libraryClickSuppressed;
        this.#libraryClickSuppressed = false;
        const item = event.target.closest(".session-item[data-session-id]");
        if (!item || item.dataset.sessionId === suppressed.sessionId) {
          event.preventDefault();
          return;
        }
      }
      const control = event.target.closest("[data-action]");
      if (control) {
        const { action, sessionId } = control.dataset;
        if (!sessionId) return;
        if (action === "rename") this.#openRename(sessionId);
        else if (action === "delete") this.#confirmDelete(sessionId);
        else if (action === "toggle") this.#toggleLibrarySelect(sessionId);
        else if (action === "open") this.#selectSession(sessionId);
        return;
      }
      const item = event.target.closest(".session-item[data-session-id]");
      if (!item) return;
      if (this.#librarySelecting) this.#toggleLibrarySelect(item.dataset.sessionId);
      else this.#selectSession(item.dataset.sessionId);
    });
    libraryList.addEventListener("pointerdown", (event) => this.#libraryPointerDown(event));
    libraryList.addEventListener("pointermove", (event) => this.#libraryPointerMove(event));
    window.addEventListener("pointerup", (event) => this.#finishLibraryGesture(event));
    window.addEventListener("pointercancel", (event) => this.#finishLibraryGesture(event));
    libraryList.addEventListener("touchmove", (event) => {
      if (this.#libraryGesture?.activated) event.preventDefault();
    }, { passive: false });
    libraryList.addEventListener("contextmenu", (event) => {
      if (event.target.closest(".session-open")) event.preventDefault();
    });
    libraryList.addEventListener("keydown", (event) => {
      if (event.key !== " " || !(event.ctrlKey || event.metaKey)) return;
      const open = event.target.closest(".session-open[data-session-id]");
      if (!open) return;
      event.preventDefault();
      if (this.#librarySelecting) this.#toggleLibrarySelect(open.dataset.sessionId);
      else this.#enterLibrarySelect(open.dataset.sessionId);
    });
    el["session-search"].addEventListener("input", () => this.#renderSessions());
    el["library-search"].addEventListener("input", () => this.#renderLibrary());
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
      if (el["delete-dialog"].returnValue === "delete" && this.#pendingDeleteIds?.length) {
        this.#deleteSessions(this.#pendingDeleteIds);
      }
      this.#pendingDeleteIds = null;
    });
    el["permission-allow"].addEventListener("click", () => this.#answerPermission(true));
    el["permission-deny"].addEventListener("click", () => this.#answerPermission(false));
    el["permission-dialog"].addEventListener("close", () => {
      if (this.#pendingPermission && this.#pendingPermission.id) this.#answerPermission(false);
    });
    el["question-cancel"].addEventListener("click", () => this.#answerQuestion(""));
    el["question-form"].addEventListener("submit", () => this.#answerQuestion(el["question-custom"].value));
    el["question-dialog"].addEventListener("close", () => {
      if (this.#pendingQuestion?.id) this.#answerQuestion("");
    });
    el["rename-button"].addEventListener("click", () => this.#openRename());
    el["rename-cancel"].addEventListener("click", () => {
      this.#pendingRenameId = null;
      el["rename-dialog"].close();
    });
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
    window.addEventListener("popstate", () => {
      const sessionId = this.#sessionIdFromPath();
      if (sessionId) {
        this.#view = "chat";
        this.#syncView();
        this.#selectSession(sessionId, null, "none");
      } else if (location.pathname === "/sessions") {
        this.#view = "library";
        this.#syncView();
        this.#renderPromptHead();
      } else {
        this.#view = "chat";
        this.#newConversation(false);
        this.#syncView();
        this.#renderPromptHead();
      }
    });
    // Stick-to-bottom: the pinner tracks the at-bottom state and pins any
    // content growth to the very bottom in the same frame while it holds.
    this.#pinner = new BottomPinner(el["conversation-scroll"], el.transcript);
    el["jump-latest"].addEventListener("click", () => this.#scrollToLatest("instant"));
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
      // A direct saved-chat link wins over automatic resume. Otherwise keep
      // the unsaved draft (or the session library) and resume only on /.
      // The boot target is decided before the draft paints, and
      // #beginBootSession already painted the atom loader pre-bootstrap,
      // so a session deep link or resume never flashes the new-chat
      // empty state first.
      const deepLinkSession = this.#sessionIdFromPath();
      let bootTarget = deepLinkSession || null;
      if (!bootTarget && this.#view !== "library") {
        const bootRuns = payload.activity?.live?.runs || [];
        const latest = bootRuns[bootRuns.length - 1];
        let pendingReplySession = "";
        try { pendingReplySession = localStorage.getItem("orion-resume-reply") || ""; } catch {}
        if (latest?.session_id) bootTarget = latest.session_id;
        else if (pendingReplySession
            && this.#state.sessions.some((session) => session.id === pendingReplySession)) {
          bootTarget = pendingReplySession;
        }
      }
      if (bootTarget) this.#beginBootSession(bootTarget);
      this.#newConversation(false, false, Boolean(bootTarget));
      if (this.#view === "library") this.#syncView();
      if (payload.activity) await this.#applyActivity(payload.activity);
      if (bootTarget) {
        await this.#selectSession(bootTarget, null, "replace");
      }
      // No boot target: #newConversation above already dropped the boot
      // loader and painted the new chat (its quiet flag was false).
      this.#renderPromptHead();
      if (this.#state.settings.autolisten) {
        this.#toast("Auto listen is enabled. Tap the microphone to start the loop.");
      }
    } catch (error) {
      // A boot loader painted by #beginBootSession must not outlive a
      // failed bootstrap (auth redirect, server down).
      this.#hideSessionLoading(this.#openingRevision);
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
      } else if (payload.type === "turn_event") {
        this.#handleTurnEvent(payload).catch(() => {
          // A later snapshot reconciles any missed live state.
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
    const wasExpanded = this.#state.settings.show_details;
    this.#state.settings = { ...DEFAULT_SETTINGS, ...settings };
    this.#syncSettings();
    // Live snapshots repeat unchanged settings after deltas. Only a real
    // /expand or /collapse change may override manual blob toggles.
    if (wasExpanded !== this.#state.settings.show_details) {
      this.#applyDetails(this.#state.settings.show_details);
    }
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
      // While a title animation is erasing/typing, snapshots already carry
      // the new server-side title. Keep the old one until the animation
      // commits, or the final name would flash over the letters mid-flight.
      if (this.#titleAnim) {
        payload = {
          ...payload,
          sessions: (payload.sessions || []).map((session) =>
            session.id === this.#titleAnim.sessionId
              ? { ...session, title: this.#titleAnim.from }
              : session),
        };
      }
      this.#serverActive = new Set(payload.active_sessions || []);
      for (const item of payload.active || []) {
        if (item.cancelling) this.#stoppingSessions.add(item.session_id);
      }
      for (const sessionId of [...this.#stoppingSessions]) {
        if (!this.#serverActive.has(sessionId)) this.#stoppingSessions.delete(sessionId);
      }
      for (const sessionId of completedSessionIds(previous, payload.sessions || [])) {
        // The originating device's SSE stream owns its finish handling in
        // #sendCurrentMessage, which already marks the session unread when
        // the user is elsewhere (or the page is hidden).  A snapshot here
        // must not re-mark it: #selectSession deletes the unread flag on
        // open even when the fresh reply has not been applied yet, and a
        // second mark after that delete would be lost on the next render.
        const ownRun = this.#runs.get(sessionId);
        if (ownRun && !ownRun.remote) continue;
        const session = (payload.sessions || []).find((item) => item.id === sessionId);
        this.#freshReplies.set(sessionId, session?.last_message_id);
        const opening = this.#openingSessionId === sessionId;
        if (!opening && (sessionId !== this.#state.active?.id || document.hidden)) {
          this.#unreadSessions.add(sessionId);
        }
        if (!opening && sessionId !== this.#state.active?.id) {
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
      // Rebuild live blobs for runs started on other devices / before a
      // reload, and drop runs this device still tracks but the server no
      // longer does (a finished turn's snapshot pass already applied the
      // reply; a stale placeholder must not linger).
      if (payload.live?.runs) this.#reconcileLiveRuns(payload.live.runs);
      // While a saved chat is opening, active still points at the previous
      // chat/draft. A live refresh must not reset the click-time title.
      const sessionOpening = Boolean(this.#openingSessionId
        && !this.#elements["session-open-loading"]?.hidden);
      if (!sessionOpening) this.#renderHeader();
      this.#renderSessions();
      this.#syncActivityState();
      if (
        activeSummary
        && !this.#runs.has(activeId)
        && !this.#serverActive.has(activeId)
        && String(this.#state.active?.messages?.at(-1)?.id ?? "") !== String(activeSummary.last_message_id ?? "")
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
      const revision = this.#openingRevision;
      const payload = await api(`/api/sessions/${encodeURIComponent(sessionId)}`);
      if (
        this.#state.active?.id !== sessionId
        || revision !== this.#openingRevision
        || this.#runs.has(sessionId)
        || String(payload.session.last_message_id ?? "") !== String(expectedReplyId ?? "")
      ) return;
      this.#setHistoryPage(payload.session);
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

  #clearReplyResume(sessionId) {
    try {
      if (localStorage.getItem("orion-resume-reply") === sessionId) {
        localStorage.removeItem("orion-resume-reply");
      }
    } catch {}
  }

  #remoteRunFor(sessionId) {
    // A run this device did not start (other tab/device, or pre-reload):
    // same shape #sendCurrentMessage builds, minus the SSE controller.
    return {
      session: null,
      localUser: null,
      prompt: "",
      attachments: [],
      controller: null,
      label: "Working",
      thinkingElement: null,
      userElement: null,
      liveElement: null,
      remote: true,
      replyReceived: false,
      streamFailed: false,
      rejected: false,
      redirecting: false,
      stopping: false,
      cancelled: false,
      prompts: [],
    };
  }

  #reconcileLiveRuns(runs) {
    const liveIds = new Set();
    for (const snap of runs) {
      const sessionId = snap.session_id;
      if (!sessionId) continue;
      liveIds.add(sessionId);
      const seenSeq = this.#remoteSeq.get(sessionId) || 0;
      const run = this.#runs.get(sessionId);
      const snapshotPrompts = this.#snapshotPrompts(snap);
      const previousPrompts = run?.prompts || [];
      if (run) run.prompts = snapshotPrompts.map((prompt) => ({ ...prompt }));
      if (run && !run.remote) {
        this.#renderPromptHead();
        // This device's SSE stream owns the run: never overwrite its live
        // state from a snapshot (snapshot _progress can lag a delta).
        // Keep the sticky note too — an empty snapshot live_note must not
        // clear a trace the server has not flushed yet.
        continue;
      }
      // Dialogs are snapshot state, not seq-ordered deltas: even when the
      // timeline is caught up (snap.seq <= seenSeq, e.g. this device saw
      // the turn_events before a reload), a pending permission/question
      // must still (re)open, and one the server no longer reports must be
      // dismissed.  Falling through to the full restore below handles
      // both; the seq check only skips when nothing dialog-shaped is at
      // stake.
      const askChanged = JSON.stringify(snapshotPrompts) !== JSON.stringify(previousPrompts);
      if (run && run.remote && !askChanged && typeof snap.seq === "number" && snap.seq <= seenSeq) {
        // Already caught up via turn_events; only the label may need a tick.
        if (this.#state.active?.id === sessionId) this.#syncActivityState(snap.label || "");
        continue;
      }
      let target = run;
      if (!target) {
        target = this.#remoteRunFor(sessionId);
        this.#runs.set(sessionId, target);
      }
      target.remote = run ? Boolean(run.remote) : true;
      if (snap.user_message) target.sessionUser = snap.user_message;
      target.prompt = snap.prompt || target.prompt || "";
      target.label = snap.label || "Working";
      target.stopping = Boolean(snap.cancelling);
      target.liveItems = (snap.activity_items || []).map((item) => ({ ...item }));
      target.liveWorking = snap.pending_working || "";
      // Sticky: an empty live_note/pending here must not clear a note the
      // server has not flushed yet (tool boundary just classified it).
      const snapNote = snap.live_note || snap.pending_working || "";
      if (snapNote) target.liveNote = snapNote;
      else target.liveNote ||= "";
      target.liveModel = snap.live_model || "";
      if (typeof snap.seq === "number") this.#remoteSeq.set(sessionId, snap.seq);
      target.prompts = snapshotPrompts.map((prompt) => ({ ...prompt }));
      this.#renderPromptHead();
      if (this.#state.active?.id === sessionId) {
        this.#restoreRun(sessionId, target);
        this.#syncActivityState(target.stopping ? "Stopping" : target.label);
      }
    }
    // Runs the server no longer reports are finished; the completion path
    // (turn_event or the activity refresh below) already delivered the
    // outcome.  Drop remote placeholders so their session shows Send.
    for (const [sessionId, run] of [...this.#runs]) {
      if (run.remote && !liveIds.has(sessionId)) {
        this.#dismissAsks(sessionId);
        run.thinkingElement?.remove();
        run.liveElement?.remove();
        this.#runs.delete(sessionId);
        this.#stoppingSessions.delete(sessionId);
      }
    }
    this.#renderSessions();
    this.#renderPromptHead();
  }

  async #handleTurnEvent(payload) {
    const sessionId = payload.session_id;
    const event = payload.event;
    if (!sessionId || !event?.type) return;
    if (event.type === "title") {
      // Idempotent (title comparison inside), so unlike stream events it
      // applies even while this device's own SSE run is still active.
      this.#applyTitleEvent(sessionId, event);
      return;
    }
    const viewing = this.#state.active?.id === sessionId;
    const run = this.#runs.get(sessionId);
    if (run && !run.remote && payload.run_id !== undefined) {
      // Our own SSE stream drives this run; the WebSocket echo is a duplicate.
      return;
    }
    if (typeof payload.seq === "number") {
      const seen = this.#remoteSeq.get(sessionId) || 0;
      if (payload.seq <= seen) return;
      this.#remoteSeq.set(sessionId, payload.seq);
    }
    let target = run;
    if (!target) {
      target = this.#remoteRunFor(sessionId);
      this.#runs.set(sessionId, target);
    }
    if (event.type === "status") {
      const labels = {
        received: "Message received",
        queued: "Waiting for the current turn",
        thinking: "Thinking",
      };
      target.label = labels[event.status] || "Working";
      if (event.status === "received" && event.message?.role === "user") {
        target.sessionUser = event.message;
        target.prompt = event.message.content || target.prompt;
      }
      if (viewing) {
        // Make sure the user line + placeholder exist, then tick the label.
        if (!target.liveElement && !target.thinkingElement) this.#restoreRun(sessionId, target);
        this.#updateThinking(target.label, sessionId);
      }
      this.#renderSessions();
      if (viewing) this.#syncActivityState(target.label);
    } else if (event.type === "delta") {
      this.#applyDelta(target, sessionId, event, { remote: true });
    } else if (event.type === "permission" || event.type === "question") {
      this.#enqueuePrompt(sessionId, event);
    } else if (event.type === "message") {
      this.#dismissAsks(sessionId);
      target.replyReceived = true;
      target.reply = event.message;
      const session = event.session || null;
      target.thinkingElement?.remove();
      target.liveElement?.remove();
      target.liveElement = null;
      target.thinkingElement = null;
      if (session) this.#updateSession(session);
      if (viewing) {
        const messages = (this.#state.active.messages ||= []);
        if (!messages.some((message) => String(message.id) === String(event.message.id))) {
          messages.push(event.message);
        }
        this.#visibleFreshReply = String(event.message.id);
        this.#renderTranscript();
        this.#clearReplyResume(sessionId);
        if (this.#state.settings.speak) {
          const fresh = Array.from(this.#elements.transcript.querySelectorAll('chat-message[data-role="assistant"]'))
            .find((element) => String(element.dataset.messageId) === String(event.message.id));
          if (fresh) this.#player.speak(event.message, fresh.querySelector('[data-action="speak"]'));
        }
      } else {
        this.#unreadSessions.add(sessionId);
        this.#freshReplies.set(sessionId, event.message.id);
        this.#toast(`Reply ready in ${session?.title || "another conversation"}`);
        this.#browserNotification(sessionId, event.message);
      }
      this.#cleanupRun(sessionId, target);
      this.#renderSessions();
      if (viewing) this.#syncActivityState();
    } else if (event.type === "cancelled") {
      this.#dismissAsks(sessionId);
      target.cancelled = true;
      target.stopping = true;
      this.#stoppingSessions.add(sessionId);
      target.thinkingElement?.remove();
      target.liveElement?.remove();
      target.liveElement = null;
      target.thinkingElement = null;
      const sessionUser = target.sessionUser;
      const stoppedMessage = {
        id: `stopped-${payload.run_id || sessionId}`,
        role: "status",
        content: "Stopped by user",
        activity_items: target.liveItems?.length
          ? target.liveItems
          : ((target.liveNote || target.liveWorking)?.trim() ? [{ kind: "working", text: (target.liveNote || target.liveWorking).trim() }] : []),
        work_state: "interrupted",
        created_at: new Date().toISOString(),
      };
      if (sessionUser) {
        target.session = target.session || (viewing ? this.#state.active : null);
        if (target.session) {
          target.session.messages ||= [];
          if (!target.session.messages.some((message) => String(message.id) === String(sessionUser.id))) {
            target.session.messages.push(sessionUser);
          }
        }
      }
      if (viewing) this.#showStopped(sessionId, stoppedMessage);
      else this.#unreadSessions.add(sessionId);
      this.#cleanupRun(sessionId, target);
      this.#renderSessions();
      if (viewing) this.#syncActivityState();
    } else if (event.type === "error") {
      this.#dismissAsks(sessionId);
      target.streamFailed = true;
      target.thinkingElement?.remove();
      target.liveElement?.remove();
      target.liveElement = null;
      target.thinkingElement = null;
      if (event.session) this.#updateSession(event.session);
      if (viewing) {
        this.#clearReplyResume(sessionId);
        this.#appendError(event.error || "Inference failed");
      } else this.#toast(event.error || "Inference failed", "error");
      this.#cleanupRun(sessionId, target);
      this.#renderSessions();
      if (viewing) this.#syncActivityState();
    } else if (event.type === "done") {
      this.#cleanupRun(sessionId, target);
      this.#renderSessions();
      if (viewing) this.#syncActivityState();
    }
  }

  #cleanupRun(sessionId, run) {
    if (this.#runs.get(sessionId) === run) this.#runs.delete(sessionId);
    this.#serverActive.delete(sessionId);
    this.#stoppingSessions.delete(sessionId);
  }

  #newConversation(focus = true, updateHistory = false, quiet = false) {
    // NOTE: no view switch here — #load() calls this on every boot to set
    // up the draft, including on a direct /sessions load where switching
    // would push "/" and bounce the user off the library page.  User
    // intents (New button, select, slash actions) switch explicitly.
    // quiet (boot into a session): keep the draft bookkeeping but skip the
    // new-chat paint — the boot atom loader already holds the session page.
    if (isBlankSession(this.#state.active) && this.#state.active?.draft) {
      if (updateHistory) {
        this.#view = "chat";
        this.#updateSessionUrl(null);
        this.#syncView();
      }
      this.#renderPromptHead();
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
    if (!quiet) this.#hideSessionLoading(this.#openingRevision);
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
    this.#setHistoryPage(this.#state.active);
    this.#visibleFreshReply = null;
    this.#setHeaderHidden(false);
    if (!quiet) {
      this.#renderHeader();
      this.#renderTranscript();
    }
    this.#renderSessions();
    // A draft has no session id, so the run guards above pass trivially and
    // would leave this button in the previous chat's Stop state.  A draft
    // is by definition idle: force Send.
    this.#state.generating = false;
    this.#syncActivityState();
    if (updateHistory) {
      this.#view = "chat";
      this.#updateSessionUrl(null);
      this.#syncView();
    }
    this.#renderPromptHead();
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
      this.#updateSessionUrl(payload.session.id, "replace");
      this.#setHistoryPage(payload.session);
      this.#renderHeader();
      this.#renderTranscript();
      this.#renderSessions();
    }
    return payload.session;
  }

  #showSessionLoading(sessionId) {
    // Click-time feedback for opening a saved session: the old
    // transcript stays in the DOM but is swapped out in the same frame,
    // so a long history on the wire reads as "loading" (moving atom +
    // label) instead of a dead click. The clicked row also gets a
    // spinner + aria-busy and the header title switches to the target
    // session at once. Restored by #hideSessionLoading on settle.
    const revision = ++this.#openingRevision;
    // At boot the session list is not loaded yet; a server-rendered deep
    // link carries the real title in data-boot-title (see index.html).
    const title = this.#state.sessions.find((session) => session.id === sessionId)?.title
      || this.#state.active?.title
      || this.dataset.bootTitle
      || "conversation";
    this.#elements.transcript.hidden = true;
    this.#elements["session-loading-label"].textContent = `Loading ${title}…`;
    this.#elements["session-open-loading"].hidden = false;
    this.#elements["session-state"].textContent = "Loading";
    this.#elements["conversation-title"].textContent = title;
    this.#elements["conversation-scroll"].setAttribute("aria-busy", "true");
    this.#elements["conversation-scroll"].scrollTop = 0;
    this.#renderOpeningSessionRow(sessionId);
    return revision;
  }

  #renderOpeningSessionRow(sessionId) {
    // Click feedback on the row itself: spinner + aria-busy on the
    // clicked session while its history loads. A plain DOM toggle (no
    // full list re-render) so the row the user clicked doesn't jump.
    for (const item of this.#elements["session-list"].querySelectorAll("[data-session-id]")) {
      const isTarget = item.dataset.sessionId === sessionId;
      item.dataset.opening = String(isTarget);
      item.querySelector(".session-open")?.toggleAttribute("aria-busy", isTarget);
      item.querySelector(".session-spinner[data-opening]")?.remove();
      if (isTarget && !item.querySelector(".session-spinner[data-opening]")) {
        const open = item.querySelector(".session-open");
        const spinner = document.createElement("span");
        spinner.className = "session-spinner";
        spinner.dataset.opening = "";
        spinner.setAttribute("role", "status");
        spinner.setAttribute("aria-label", "Loading conversation");
        spinner.style.gridColumn = "2";
        spinner.style.gridRow = "1 / span 2";
        spinner.style.alignSelf = "center";
        // The open button is a 2-col grid (title/preview in col 1,
        // spinner/details in col 2) — insert after the title so the
        // spinner lands in the gutter cell, not before the title.
        const titleEl = open?.querySelector(".session-title");
        if (open && titleEl) titleEl.after(spinner);
        else if (open) open.append(spinner);
      }
    }
  }

  #hideSessionLoading(revision) {
    // The revision guard stops a superseded open from hiding a newer
    // loader; #newConversation passes the current revision explicitly.
    if (revision !== this.#openingRevision) return;
    this.bootLoading = false;
    this.#elements["session-open-loading"].hidden = true;
    this.#elements.transcript.hidden = false;
    this.#elements["conversation-scroll"].removeAttribute("aria-busy");
    this.#renderOpeningSessionRow(null);
    // Settle the header label to the real state now the load is done —
    // #renderHeader already ran against the target, but its label
    // update was skipped while the loader was visible.
    this.#updateGeneratingLabel();
  }

  #beginBootSession(sessionId) {
    // Boot into a saved session: the atom loading chrome of
    // #showSessionLoading (title switch, atom, busy row), painted before
    // the first network round trip when the target is knowable (deep link
    // or resume hint) and re-run once /api/bootstrap names the target —
    // so the new-chat empty state never flashes mid-boot.
    this.bootLoading = true;
    this.#showSessionLoading(sessionId);
    const session = this.#state.sessions.find((item) => item.id === sessionId);
    if (session?.mode) {
      const agent = session.mode === "agent";
      this.#elements["mode-label"].textContent = agent ? "Direct agent" : "Conversation";
      this.#elements["mode-button-label"].textContent = agent ? "Agent" : "Chat";
      this.#elements["mode-button"].dataset.mode = session.mode;
    }
  }

  async #selectSession(sessionId, provided = null, historyMode = "push") {
    if (this.#view !== "chat") this.#showChatView(false);
    if (this.#state.active?.id !== sessionId) this.#concealPrompt();
    const selectionRevision = ++this.#selectionRevision;
    const freshReply = this.#freshReplies.get(sessionId) ?? null;
    this.#unreadSessions.delete(sessionId);
    this.#renderSessions();
    // Remember that this session is being opened *now*: a finish that
    // lands while the fetch below is in flight belongs to the viewed
    // chat (it will be in the fetched payload), so it must not leave an
    // unread badge behind on the session the user is looking at.
    this.#openingSessionId = sessionId;
    if (this.#state.active?.id === sessionId && !provided) {
      this.#updateSessionUrl(sessionId, historyMode);
      if (freshReply !== null) {
        this.#visibleFreshReply = freshReply;
        this.#freshReplies.delete(sessionId);
        this.#renderTranscript();
      }
      this.#renderPromptHead();
      this.#sidebarAfterSelection();
      return;
    }
    // Show the loader immediately, before the await: a long history
    // takes long enough that the old transcript sitting still reads as
    // a dead click. Provided sessions (slash commands) skip it — the
    // payload is already in hand.
    const loadingRevision = provided ? null : this.#showSessionLoading(sessionId);
    try {
      const payload = provided ? { session: provided } : await api(`/api/sessions/${encodeURIComponent(sessionId)}`);
      if (selectionRevision !== this.#selectionRevision) return;
      this.#setHistoryPage(payload.session);
      this.#player.stop();
      this.#speech.pause();
      this.#headerLastScroll = 0;
      this.#setHeaderHidden(false);
      this.#elements["conversation-scroll"].scrollTop = 0;
      this.#state.active = payload.session;
      this.#updateSessionUrl(sessionId, historyMode);
      this.#visibleFreshReply = freshReply;
      this.#freshReplies.delete(sessionId);
      this.#unreadSessions.delete(sessionId);
      const run = this.#runs.get(sessionId);
      if (run) run.session = payload.session;
      this.#renderHeader();
      this.#renderTranscript();
      if (run && !run.replyReceived && !run.streamFailed) this.#restoreRun(sessionId, run);
      else if (["assistant", "status"].includes(payload.session.messages?.at(-1)?.role)) {
        this.#clearReplyResume(sessionId);
      }
      this.#renderSessions();
      this.#sidebarAfterSelection();
      this.#resizeComposer();
      this.#syncActivityState(run?.label || "");
      this.#renderPromptHead();
    } catch (error) {
      // The header title was switched to the target at click time;
      // restore it to the session still on screen.  A failed boot open
      // must not leave a blank transcript behind the loader.
      if (this.bootLoading) this.#renderTranscript();
      this.#renderHeader();
      this.#renderPromptHead();
      this.#toast(errorMessage(error), "error");
    } finally {
      if (loadingRevision !== null) this.#hideSessionLoading(loadingRevision);
      if (this.#openingSessionId === sessionId) this.#openingSessionId = null;
    }
  }

  #restoreRun(sessionId, run) {
    const messages = this.#state.active?.messages || [];
    const userMessage = run.sessionUser || run.localUser;
    const hasUser = messages.some((message) => String(message.id) === String(userMessage?.id)
      || (message.role === "user" && message.content === run.prompt && run.prompt));
    if (!hasUser && userMessage) {
      messages.push(userMessage);
      this.#appendMessage(userMessage);
    }
    run.thinkingElement?.remove();
    run.liveElement?.remove();
    run.liveElement = null;
    run.thinkingElement = null;
    if ((run.liveItems?.length || run.liveWorking)) {
      // Caught up mid-turn (reload / second device): rebuild the blob
      // from the snapshot instead of starting from an empty placeholder.
      this.#applyDelta(run, sessionId, { kind: "__restore__", text: "" }, { remote: true });
      return;
    }
    run.thinkingElement = this.#workPlaceholder(run.stopping ? "Stopping" : run.label);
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

  #setHistoryPage(session) {
    const messages = session?.messages || [];
    this.#historySessionId = session?.id || null;
    this.#historyHasOlder = session?.has_older === undefined
      ? messages.length < Number(session?.message_count || 0)
      : Boolean(session.has_older);
    this.#historyBefore = session?.next_before
      ?? (this.#historyHasOlder ? messages[0]?.id ?? null : null);
    this.#historyLoading = false;
    this.#historyReady = false;
  }

  #syncHistoryStatus() {
    const transcript = this.#elements.transcript;
    let status = transcript.querySelector(":scope > .history-page-status");
    if ((!this.#historyHasOlder && !this.#historyLoading) || !this.#state.active?.messages?.length) {
      status?.remove();
      return;
    }
    if (!status) {
      status = node("button", "secondary-button history-page-status");
      status.type = "button";
      status.addEventListener("click", () => this.#loadOlderMessages());
      transcript.prepend(status);
    }
    status.disabled = this.#historyLoading;
    status.setAttribute("aria-busy", String(this.#historyLoading));
    status.textContent = this.#historyLoading ? "Loading earlier messages…" : "Load earlier messages";
  }

  async #loadOlderMessages() {
    const session = this.#state.active;
    const sessionId = session?.id;
    if (!sessionId || this.#historySessionId !== sessionId || !this.#historyHasOlder
        || this.#historyLoading || this.#historyBefore == null) return;
    const before = this.#historyBefore;
    const revision = this.#selectionRevision;
    this.#historyLoading = true;
    this.#syncHistoryStatus();
    try {
      const payload = await api(`/api/sessions/${encodeURIComponent(sessionId)}?before=${encodeURIComponent(before)}`);
      if (revision !== this.#selectionRevision || this.#state.active !== session
          || String(this.#historyBefore) !== String(before)) return;
      const messages = session.messages || [];
      const known = new Set(messages.map((message) => String(message.id)));
      const older = (payload.session.messages || []).filter((message) => !known.has(String(message.id)));
      const scroller = this.#elements["conversation-scroll"];
      const previousHeight = scroller.scrollHeight;
      const previousTop = scroller.scrollTop;
      session.messages = [...older, ...messages];
      this.#historyHasOlder = Boolean(payload.session.has_older);
      this.#historyBefore = payload.session.next_before ?? null;
      this.#historyLoading = false;
      this.#syncHistoryStatus();
      if (older.length) {
        const fragment = document.createDocumentFragment();
        for (const message of older) fragment.append(this.#messageElement(message));
        const first = this.#elements.transcript.querySelector(":scope > chat-message");
        if (first) first.before(fragment);
        else this.#elements.transcript.append(fragment);
      }
      // Keep the message the user was reading anchored while height is added above it.
      scroller.scrollTop = previousTop + (scroller.scrollHeight - previousHeight);
    } catch (error) {
      if (revision === this.#selectionRevision && this.#state.active?.id === sessionId) {
        this.#toast(`Earlier messages could not be loaded: ${errorMessage(error)}`, "error");
      }
    } finally {
      if (revision === this.#selectionRevision && this.#historySessionId === sessionId) {
        this.#historyLoading = false;
        this.#syncHistoryStatus();
      }
    }
  }

  #renderTranscript() {
    const transcript = this.#elements.transcript;
    const messages = this.#state.active?.messages || [];
    if (!messages.length) {
      transcript.replaceChildren(this.#emptyState);
      if (this.#emptyState) this.#emptyState.hidden = false;
      return;
    }
    // The last assistant/status message is the latest response: only its
    // blob follows /expand; every earlier blob renders collapsed.
    let latestOwnIndex = -1;
    messages.forEach((message, index) => {
      if (message.role === "assistant" || message.role === "status") latestOwnIndex = index;
    });
    transcript.replaceChildren(...messages.map((message, index) => (
      this.#messageElement(message, { latest: index === latestOwnIndex })
    )));
    this.#syncHistoryStatus();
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
    requestAnimationFrame(() => {
      this.#scrollToLatest("instant");
      this.#historyReady = true;
    });
  }

  #messageElement(message, { latest = false, detailsOpen = undefined } = {}) {
    const element = document.createElement("chat-message");
    element.message = {
      ...message,
      detailsOpen: detailsOpen ?? Boolean(latest && this.#state.settings.show_details),
    };
    element.dataset.latestWork = String(latest
      && (message.role === "assistant" || message.role === "status"));
    return element;
  }

  #appendMessage(message, { follow = true } = {}) {
    if (this.#emptyState?.isConnected) this.#emptyState.remove();
    const element = this.#messageElement(message);
    this.#elements.transcript.append(element);
    // follow=false: a generated reply/stopped marker must not yank the
    // view while the user is reading above the bottom (the pinner only
    // follows while at-bottom; the jump-to-latest button remains).
    // Your own sent message uses the default, which always jumps to
    // the bottom.
    requestAnimationFrame(() => (follow ? this.#scrollToLatest() : this.#maybeFollowLatest()));
    return element;
  }

  #syncSessionLibrary() {
    // Retained name for call sites after a sessions re-render: the library
    // page (when visible) must reflect the same state as the sidebar.
    if (this.#view === "library") this.#renderLibrary();
  }

  #sessionIdFromPath() {
    const match = location.pathname.match(/^\/sessions\/([^/]+)\/?$/);
    if (!match) return null;
    try { return decodeURIComponent(match[1]); } catch { return null; }
  }

  #sessionPath(sessionId) {
    return `/sessions/${encodeURIComponent(sessionId)}/`;
  }

  #updateSessionUrl(sessionId, mode = "push") {
    const pathname = sessionId ? this.#sessionPath(sessionId) : "/";
    if (mode === "none" || location.pathname === pathname) return;
    const method = mode === "replace" ? "replaceState" : "pushState";
    history[method]({ orionSessionId: sessionId || null }, "", pathname);
  }

  #isLibraryPath() {
    return location.pathname === "/sessions";
  }

  #syncView() {
    const library = this.#elements["session-library-page"];
    const main = this.#elements.app?.querySelector(".main-stage") || document.querySelector(".main-stage");
    if (!library || !main) return;
    const showLibrary = this.#view === "library";
    library.hidden = !showLibrary;
    if (!showLibrary) this.#exitLibrarySelect();
    if (showLibrary) {
      main.hidden = true;
      this.#renderLibrary();
    } else {
      main.hidden = false;
    }
    this.dataset.view = this.#view;
    this.#renderPromptHead();
  }

  #openLibrary() {
    if (this.#view === "library") return;
    this.#view = "library";
    if (!this.#isLibraryPath()) history.pushState({}, "", "/sessions");
    document.title = "Session library | Orion";
    this.#syncView();
    this.#elements["library-search"]?.focus();
  }

  #backToChat() {
    this.#showChatView();
  }

  #showChatView(updateHistory = true) {
    const wasLibrary = this.#view !== "chat";
    this.#view = "chat";
    if (updateHistory) this.#updateSessionUrl(this.#state.active?.id || null);
    this.#syncView();
    if (wasLibrary) {
      const active = this.#state.active;
      document.title = active ? `${active.title} | Orion` : "Orion | Termux-AI";
    }
  }

  #renderLibrary() {
    const list = this.#elements["library-session-list"];
    if (!list) return;
    const focused = document.activeElement?.closest?.("[data-session-id]");
    const focusAction = focused?.dataset.action || "";
    const focusSessionId = focused?.dataset.sessionId || "";
    const folded = (this.#elements["library-search"]?.value || "").trim().toLowerCase();
    const sessions = this.#state.sessions.filter((session) =>
      `${session.title} ${session.preview}`.toLowerCase().includes(folded),
    );
    const activeIds = new Set([...this.#serverActive, ...this.#runs.keys()]);
    list.render(
      sessions,
      this.#state.active?.id,
      this.#state.sessions.length,
      activeIds,
      this.#unreadSessions,
      true,
      this.#librarySelecting ? this.#librarySelected : null,
    );
    this.#syncLibrarySelectBar();
    if (focusSessionId && list.contains(document.activeElement) === false) {
      const escapedId = CSS.escape(focusSessionId);
      const previousControl = focusAction
        ? list.querySelector(`[data-action="${focusAction}"][data-session-id="${escapedId}"]`)
        : null;
      const rowAction = this.#librarySelecting ? "toggle" : "open";
      const control = previousControl
        || list.querySelector(`[data-action="${rowAction}"][data-session-id="${escapedId}"]`);
      control?.focus();
    }
  }

  #enterLibrarySelect(sessionId = null) {
    if (!this.#librarySelecting) {
      this.#librarySelecting = true;
      this.#librarySelected.clear();
    }
    if (sessionId) this.#librarySelected.add(sessionId);
    this.#renderLibrary();
  }

  #exitLibrarySelect() {
    this.#cancelLibraryGesture();
    if (!this.#librarySelecting) return;
    this.#librarySelecting = false;
    this.#librarySelected.clear();
    this.#syncLibrarySelectBar();
    this.#renderLibrary();
  }

  #toggleLibrarySelect(sessionId) {
    this.#setLibrarySelected(sessionId, !this.#librarySelected.has(sessionId));
  }

  #setLibrarySelected(sessionId, selected) {
    if (!this.#librarySelecting) return;
    if (selected) this.#librarySelected.add(sessionId);
    else this.#librarySelected.delete(sessionId);
    const list = this.#elements["library-session-list"];
    const item = list.querySelector(`.session-item[data-session-id="${CSS.escape(sessionId)}"]`);
    if (item) {
      item.dataset.selected = String(selected);
      const open = item.querySelector(".session-open");
      const title = item.querySelector(".session-title")?.textContent || "conversation";
      open?.setAttribute("aria-pressed", String(selected));
      open?.setAttribute("aria-label", `${selected ? "Deselect" : "Select"} “${title}”`);
    }
    this.#syncLibrarySelectBar();
  }

  #libraryPointerDown(event) {
    if (!event.isPrimary || event.button !== 0) return;
    const open = event.target.closest(".session-open[data-session-id]");
    if (!open) return;
    this.#cancelLibraryGesture();
    const gesture = {
      id: event.pointerId,
      sessionId: open.dataset.sessionId,
      x: event.clientX,
      y: event.clientY,
      activated: false,
      visited: new Set(),
      timer: null,
    };
    gesture.timer = setTimeout(() => this.#beginLibraryDrag(gesture), LIBRARY_LONG_PRESS_MS);
    this.#libraryGesture = gesture;
  }

  #beginLibraryDrag(gesture) {
    if (this.#libraryGesture !== gesture) return;
    clearTimeout(gesture.timer);
    gesture.activated = true;
    if (!this.#librarySelecting) this.#enterLibrarySelect(gesture.sessionId);
    this.#setLibrarySelected(gesture.sessionId, true);
    gesture.visited.add(gesture.sessionId);
    this.#elements["library-session-list"].setPointerCapture(gesture.id);
  }

  #libraryPointerMove(event) {
    const gesture = this.#libraryGesture;
    if (!gesture || event.pointerId !== gesture.id) return;
    const distance = Math.hypot(event.clientX - gesture.x, event.clientY - gesture.y);
    if (!gesture.activated && distance >= LIBRARY_DRAG_THRESHOLD) {
      if (!this.#librarySelecting) {
        this.#cancelLibraryGesture();
        return;
      }
      this.#beginLibraryDrag(gesture);
    }
    if (!gesture.activated) return;
    event.preventDefault();
    this.#selectLibraryAt(gesture, event.clientX, event.clientY);
  }

  #selectLibraryAt(gesture, x, y) {
    const list = this.#elements["library-session-list"];
    const item = document.elementFromPoint(x, y)?.closest(".session-item[data-session-id]");
    if (!item || !list.contains(item) || gesture.visited.has(item.dataset.sessionId)) return;
    gesture.visited.add(item.dataset.sessionId);
    this.#setLibrarySelected(item.dataset.sessionId, true);
  }

  #finishLibraryGesture(event) {
    const gesture = this.#libraryGesture;
    if (!gesture || event.pointerId !== gesture.id) return;
    clearTimeout(gesture.timer);
    // A fast final movement can be coalesced into pointerup, especially for touch.
    if (gesture.activated) this.#selectLibraryAt(gesture, event.clientX, event.clientY);
    this.#libraryGesture = null;
    const list = this.#elements["library-session-list"];
    if (list.hasPointerCapture(gesture.id)) list.releasePointerCapture(gesture.id);
    if (!gesture.activated || event.type !== "pointerup") return;
    const suppression = { sessionId: gesture.sessionId };
    this.#libraryClickSuppressed = suppression;
    // Touch compatibility clicks can arrive a task later than mouse clicks.
    setTimeout(() => {
      if (this.#libraryClickSuppressed === suppression) this.#libraryClickSuppressed = false;
    }, 500);
  }

  #cancelLibraryGesture() {
    const gesture = this.#libraryGesture;
    if (!gesture) return;
    clearTimeout(gesture.timer);
    this.#libraryGesture = null;
    const list = this.#elements["library-session-list"];
    if (list?.hasPointerCapture(gesture.id)) list.releasePointerCapture(gesture.id);
  }

  #syncLibrarySelectBar() {
    const selecting = this.#librarySelecting;
    this.#elements["library-search"].closest(".library-search").hidden = selecting;
    this.#elements["library-select-bar"].hidden = !selecting;
    this.#elements["library-session-list"].dataset.selecting = String(selecting);
    if (!selecting) return;
    const count = this.#librarySelected.size;
    this.#elements["library-select-count"].textContent = `${count} selected`;
    this.#elements["library-delete-selected"].disabled = count === 0;
  }

  #renderSessions() {
    const list = this.#elements["session-list"];
    // Rebuilding the rows drops DOM focus; if it was on a row control,
    // restore it to the same control for the same session so keyboard
    // users don't get dumped at the top of the page on every re-render.
    const focused = document.activeElement?.closest?.("[data-session-id]");
    const focusAction = focused?.dataset.action || "";
    const focusSessionId = focused?.dataset.sessionId || "";
    const folded = this.#elements["session-search"].value.trim().toLowerCase();
    const sessions = this.#state.sessions.filter((session) =>
      `${session.title} ${session.preview}`.toLowerCase().includes(folded),
    );
    this.#elements["session-count"].textContent = String(this.#state.sessions.length);
    const activeIds = new Set([...this.#serverActive, ...this.#runs.keys()]);
    list.render(
      sessions,
      this.#state.active?.id,
      this.#state.sessions.length,
      activeIds,
      this.#unreadSessions,
    );
    // Rebuilding rows drops the click-time spinner/aria-busy marker. Restore
    // it after every render while the session detail fetch is still open.
    if (this.#openingSessionId && !this.#elements["session-open-loading"]?.hidden) {
      this.#renderOpeningSessionRow(this.#openingSessionId);
    }
    this.#syncSessionLibrary();
    if (this.#view === "library") this.#renderLibrary();
    if (focusSessionId && list.contains(document.activeElement) === false) {
      const selector = focusAction
        ? `[data-action="${focusAction}"][data-session-id="${CSS.escape(focusSessionId)}"]`
        : `[data-action="open"][data-session-id="${CSS.escape(focusSessionId)}"]`;
      list.querySelector(selector)?.focus();
    }
  }

  #updateSession(session) {
    const index = this.#state.sessions.findIndex((item) => item.id === session.id);
    const previousTitle = index >= 0 ? this.#state.sessions[index].title : null;
    if (index >= 0) this.#state.sessions[index] = { ...this.#state.sessions[index], ...session };
    else this.#state.sessions.push(session);
    this.#state.sessions = sortedSessions(this.#state.sessions);
    if (this.#state.active?.id === session.id) {
      const messages = this.#state.active.messages;
      this.#state.active = { ...this.#state.active, ...session, messages };
      this.#renderHeader();
    }
    this.#renderSessions();
    // A title arriving from anywhere other than the running animation
    // (a manual rename, a rename from another device) supersedes it.
    if (
      previousTitle && session.title && session.title !== previousTitle
      && this.#titleAnim && this.#titleAnim.target !== session.title
    ) {
      this.#cancelTitleAnimation();
    }
  }

  #cancelTitleAnimation() {
    const anim = this.#titleAnim;
    this.#titleAnim = null;
    if (anim?.timer) clearInterval(anim.timer);
    if (anim) this.#setTitleCaret(anim.sessionId, false);
  }

  #setTitleCaret(sessionId, on) {
    const header = this.#elements["conversation-title"];
    if (header && this.#state.active?.id === sessionId) {
      header.classList.toggle("title-typing", on);
    }
    document.querySelectorAll(
      `[data-session-id="${CSS.escape(sessionId)}"] .session-title`)
      .forEach((el) => el.classList.toggle("title-typing", on));
  }

  #applyTitleEvent(sessionId, event) {
    const title = String(event.title || "").trim();
    if (!title) return;
    const anim = this.#titleAnim;
    if (anim && anim.sessionId === sessionId && anim.target === title) return;
    const known = this.#state.sessions.find((session) => session.id === sessionId);
    if (!known) {
      // Unknown chat (list still loading, other filters): just merge the page.
      if (event.session) this.#updateSession(event.session);
      return;
    }
    if (known.title === title) return;
    const previous = known.title;
    // Refresh message counts/preview now, but keep rendering the old title
    // so the animation below is the first place the new name appears.
    if (event.session) this.#updateSession({ ...event.session, title: previous });
    this.#animateTitle(sessionId, previous, title);
  }

  #animateTitle(sessionId, fromTitle, targetTitle) {
    this.#cancelTitleAnimation();
    // The reduced-motion contract elsewhere in this file: same outcome, no
    // character-by-character performance.
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) {
      this.#updateSession({ id: sessionId, title: targetTitle });
      return;
    }
    const token = ++this.#titleAnimToken;
    const header = this.#elements["conversation-title"];
    const activeHere = () => this.#state.active?.id === sessionId;
    const rowTitles = () => document.querySelectorAll(
      `[data-session-id="${CSS.escape(sessionId)}"] .session-title`);
    const paint = (text) => {
      if (activeHere()) {
        header.textContent = text;
        header.classList.add("title-typing");
      }
      rowTitles().forEach((row) => {
        row.textContent = text;
        row.classList.add("title-typing");
      });
    };
    const finish = () => {
      if (this.#titleAnim?.token === token) this.#titleAnim = null;
      clearInterval(timer);
      this.#setTitleCaret(sessionId, false);
      this.#updateSession({ id: sessionId, title: targetTitle });
    };
    // Backspace the placeholder away, pause, then type the suggested name.
    let phase = "erase";
    let pos = fromTitle.length;
    let pause = 9;  // ticks of hold between erase and type (~220 ms)
    const timer = setInterval(() => {
      if (this.#titleAnim?.token !== token) {
        clearInterval(timer);
        return;
      }
      if (phase === "erase") {
        paint(fromTitle.slice(0, Math.max(0, --pos)));
        if (pos <= 0) phase = "pause";
      } else if (phase === "pause") {
        if (--pause <= 0) phase = "type";
      } else {
        paint(targetTitle.slice(0, ++pos));
        if (pos >= targetTitle.length) finish();
      }
    }, 24);
    this.#titleAnim = { token, timer, sessionId, from: fromTitle, target: targetTitle };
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
          const messages = this.#state.active.messages || [];
          const known = new Set(messages.map((message) => String(message.id)));
          for (const message of payload.command_session.messages || []) {
            if (!known.has(String(message.id))) messages.push(message);
          }
          this.#state.active = { ...this.#state.active, ...payload.command_session, messages };
          this.#renderTranscript();
        }
        this.#updateSession(payload.command_session);
      }
      if (payload.session && payload.action?.type !== "select") this.#updateSession(payload.session);
      this.#renderSessions();
      const action = payload.action || {};
      if (action.type === "select") await this.#selectSession(action.session_id, payload.session || null);
      else if (action.type === "draft") { this.#newConversation(true, true); }
      else if (action.type === "mode") {
        this.#state.active.mode = action.mode;
        this.#renderHeader();
      } else if (action.type === "deleted" && this.#state.active?.id === action.session_id) {
        this.#state.active = null;
        if (this.#state.sessions.length) await this.#selectSession(this.#state.sessions[0].id);
        else this.#newConversation(true, true);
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
    // A session created from a draft must become the viewed chat *now*:
    // the send below appends the user message + Working blob to the
    // transcript, and a later switch away must compare against this id.
    // (Without this, #state.active keeps pointing at the id-less draft
    // and off-view finish handling misfires on this session's replies.)
    this.#state.active = session;

    const sessionId = session.id;
    // If this browser closes before the reply is seen, boot returns to this
    // chat whether the server turn is still live or has already finished.
    try { localStorage.setItem("orion-resume-reply", sessionId); } catch {}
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
      prompts: [],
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
      run.thinkingElement = this.#workPlaceholder(run.label);
      this.#elements.transcript.append(run.thinkingElement);
      this.#maybeFollowLatest();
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
        } else if (event.type === "delta") {
          this.#applyDelta(run, sessionId, event);
        } else if (event.type === "permission" || event.type === "question") {
          this.#enqueuePrompt(sessionId, event);
        } else if (event.type === "message") {
          this.#dismissAsks(sessionId);
          run.replyReceived = true;
          run.reply = event.message;
          run.thinkingElement?.remove();
          run.liveElement?.remove();
          run.liveElement = null;
          this.#updateSession(event.session);
          const viewing = this.#state.active?.id === sessionId && !document.hidden;
          if (viewing) {
            run.session = this.#state.active;
            const messages = this.#state.active.messages ||= [];
            if (!messages.some((message) => String(message.id) === String(event.message.id))) {
              messages.push(event.message);
            }
            const messageElement = this.#appendMessage(event.message, { follow: false });
            if (this.#state.settings.speak) {
              this.#player.speak(event.message, messageElement.querySelector('[data-action="speak"]'));
            }
            this.#clearReplyResume(sessionId);
          } else {
            run.session = event.session;
            this.#toast(`Reply ready in ${event.session.title || "another conversation"}`);
          }
          if (!viewing) {
            this.#unreadSessions.add(sessionId);
            this.#freshReplies.set(sessionId, event.message.id);
          }
          this.#renderSessions();
          this.#browserNotification(sessionId, event.message);
        } else if (event.type === "title") {
          this.#applyTitleEvent(sessionId, event);
        } else if (event.type === "cancelled") {
          this.#dismissAsks(sessionId);
          run.cancelled = true;
          run.stopping = true;
          this.#stoppingSessions.add(sessionId);
          run.thinkingElement?.remove();
          run.liveElement?.remove();
          run.liveElement = null;
          const stoppedMessage = event.message || (event.activity_items?.length ? {
            id: `stopped-${crypto.randomUUID?.() || Date.now()}`,
            role: "status",
            content: "Stopped by user",
            activity_items: event.activity_items,
            work_state: "interrupted",
            created_at: new Date().toISOString(),
          } : null);
          if (event.session) this.#updateSession(event.session);
          this.#showStopped(sessionId, stoppedMessage);
          if (this.#state.active?.id === sessionId) {
            this.#commandNotice("Turn stopped. No late assistant reply will be saved.");
          }
        } else if (event.type === "error") {
          this.#dismissAsks(sessionId);
          run.streamFailed = true;
          run.thinkingElement?.remove();
          run.liveElement?.remove();
          run.liveElement = null;
          if (event.session) this.#updateSession(event.session);
          if (event.message) {
            const errorMessageData = { ...event.message, work_state: "error" };
            this.#showStopped(sessionId, errorMessageData);
          }
          if (this.#state.active?.id === sessionId) {
            this.#clearReplyResume(sessionId);
            this.#appendError(event.error || "Inference failed");
          } else {
            this.#toast(event.error || "Inference failed", "error");
          }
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
        this.#clearReplyResume(sessionId);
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
        else this.#toast(errorMessage(error), "error");
      }
    } finally {
      run.thinkingElement?.remove();
      run.liveElement?.remove();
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
        this.#commandNotice("Stopped. No late reply will be saved.");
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

  #parseDeltaJson(text) {
    try {
      const parsed = JSON.parse(text || "{}");
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch {
      return {};
    }
  }

  #flushRunWorking(run) {
    const text = (run.liveWorking || "").trim();
    run.liveWorking = "";
    if (text) run.liveItems.push({ kind: "working", text });
  }

  #liveBlobItems(run) {
    // Classified items only.  The newest unclassified segment
    // (run.liveWorking) is NOT part of the blob: it renders live inside
    // .message-content.markdown (see #syncLiveBlob) and joins this ordered
    // timeline only when a tool_call / reasoning burst classifies it.
    // Rendering it in both places is what duplicated traces before.
    return [...(run.liveItems || [])];
  }

  #liveWorkingNote(run) {
    // The newest working trace, shown in the chat body while streaming.
    // STICKY: flushing the pending buffer into the blob timeline at a
    // tool/reasoning boundary must NOT clear this — the trace stays in
    // .message-content.markdown until a newer working trace replaces it
    // or the final answer flushes it out (the live element is replaced
    // wholesale on completion, so nothing here can leak into the answer).
    return String(run.liveNote || run.liveWorking || "").trim();
  }

  #syncLiveBlob(run, sessionId) {
    if (!run.liveElement) return;
    const base = run.liveElement.message || {};
    const wasOpen = run.liveElement.querySelector(".work-blob")?.open;
    // Preserve each nested Thinking/tool block's open state across the
    // re-render a streaming delta triggers, so toggling one mid-turn
    // actually sticks.  Only the outer blob + nested blocks are tracked;
    // new blocks fall back to the /expand default.
    const wasNested = Array.from(
      run.liveElement.querySelectorAll(".work-blob .trace-details"),
    ).map((details) => details.open);
    run.liveElement.message = {
      ...base,
      role: "assistant",
      id: `live-${sessionId}`,
      model: run.liveModel || base.model || "",
      // Live (work_state=working): the newest working trace streams
      // inside .message-content.markdown via live_working_note.  It is
      // sticky — tool boundaries classify the pending buffer into the
      // blob but leave the note showing — and flushes out only when the
      // authoritative final content arrives (the final message event
      // replaces this element wholesale, so the note never survives as
      // answer text).
      content: "",
      live_working_note: this.#liveWorkingNote(run),
      reasoning: "", working_trace: "", working_events: [],
      activity_items: this.#liveBlobItems(run),
      work_state: "working",
      detailsOpen: wasOpen === undefined ? this.#state.settings.show_details : wasOpen,
      nestedOpen: wasNested,
    };
  }

  #applyDelta(run, sessionId, event, options = {}) {
    // DOM work only happens for the viewed session; state updates below run
    // regardless so a run started here keeps its timeline while the user
    // looks at another chat (and a remote run stays caught up).
    const viewing = this.#state.active?.id === sessionId;
    const restore = event.kind === "__restore__";
    if (!run.liveElement && !viewing && !restore) {
      // Not viewed and nothing to show yet: still classify below, but the
      // element is built lazily by #restoreRun if the user opens the chat.
      run.liveItems ||= [];
      run.liveWorking ||= "";
      run.liveNote ||= "";
      run.liveModel ||= "";
    }
    if (!run.liveElement && (viewing || restore)) {
      const placeholderOpen = run.thinkingElement?.querySelector(".work-blob")?.open;
      run.liveItems = restore ? (run.liveItems || []) : [];
      run.liveWorking = restore ? (run.liveWorking || "") : "";
      run.liveNote = restore ? (run.liveNote || run.liveWorking || "") : "";
      run.liveModel = restore ? (run.liveModel || "") : "";
      run.liveElement = this.#messageElement({
        id: `live-${sessionId}`,
        role: "assistant",
        content: "",
        reasoning: "",
        working_trace: "",
        working_events: [],
        activity_items: [],
        live_working_note: "",
        work_state: "working",
        model: "",
      }, {
        latest: true,
        detailsOpen: placeholderOpen ?? this.#state.settings.show_details,
      });
      run.thinkingElement?.remove();
      run.liveElement.setAttribute("data-live", "");
      this.#elements.transcript.append(run.liveElement);
    }
    // Narration arriving with a tool call is classified as working trace,
    // exactly like the server-side split; buffered content that never
    // reaches a tool call becomes the answer and is not shown in the blob.
    if (event.kind === "reasoning_model") {
      // Bare model name for the next Thinking segment's meta.
      run.liveModel = event.text || "";
    } else if (event.kind === "reasoning") {
      // Narration buffered before this burst precedes it; flush first so
      // the live blob keeps terminal order (see the server classifier).
      this.#flushRunWorking(run);
      const text = event.text || "";
      if (text) {
        const last = run.liveItems[run.liveItems.length - 1];
        if (last?.kind === "thinking" && last.model === (run.liveModel || "")) {
          last.text += text;
        } else {
          run.liveItems.push({ kind: "thinking", text, model: run.liveModel || "" });
        }
      }
    } else if (event.kind === "content") {
      // Tentative segment: streams live inside message-content as the
      // newest working trace (#syncLiveBlob -> live_working_note).  A
      // tool_call / reasoning burst classifies the buffer into the blob
      // timeline WITHOUT clearing the note (sticky); the next content
      // segment is a newer trace and replaces the note.  A plain-answer
      // ending supersedes the note with the final message.
      const delta = event.text || "";
      if (!run.liveWorking && run.liveNote) run.liveNote = "";
      run.liveWorking = (run.liveWorking || "") + delta;
      run.liveNote = (run.liveNote || "") + delta;
    } else if (event.kind === "tool_call") {
      this.#flushRunWorking(run);
      const detail = this.#parseDeltaJson(event.text);
      const name = detail.name || event.text || "Tool";
      run.label = `Calling ${name}`;
      if (viewing) this.#updateGeneratingLabel(run.label);
      const item = {
        kind: "tool", name, summary: String(detail.summary || ""),
        output: "", complete: false, _id: detail.id ?? null,
      };
      if (name === "shell" && detail.command !== undefined && detail.command !== null) {
        item.command = String(detail.command);
      } else if (name === "find_replace") {
        if (detail.find !== undefined && detail.find !== null) item.find = String(detail.find);
        if (detail.replace !== undefined && detail.replace !== null) item.replace = String(detail.replace);
      }
      run.liveItems.push(item);
    } else if (event.kind === "tool_result") {
      const detail = this.#parseDeltaJson(event.text);
      for (let index = run.liveItems.length - 1; index >= 0; index -= 1) {
        const item = run.liveItems[index];
        if (item.kind === "tool" && item.complete === false) {
          if (detail.id != null && item._id != null && item._id !== detail.id) continue;
          item.output = String(detail.output || "");
          item.complete = true;
          break;
        }
      }
    }
    if (run.liveElement) {
      run.liveElement.setAttribute("data-live", "");
      this.#syncLiveBlob(run, sessionId);
      if (viewing) this.#maybeFollowLatest();
    }
  }

  #snapshotPrompts(snapshot) {
    if (Array.isArray(snapshot.prompts)) {
      return snapshot.prompts.filter((prompt) =>
        prompt && ["permission", "question"].includes(prompt.type) && prompt.id,
      ).map((prompt) => ({ ...prompt }));
    }
    // Compatibility with a pre-FIFO server. New snapshots always use prompts.
    return [snapshot.permission, snapshot.question].filter(Boolean).map((prompt) => ({
      ...prompt, type: prompt.type || (prompt.requests ? "permission" : "question"),
    }));
  }

  #enqueuePrompt(sessionId, event) {
    const run = this.#runs.get(sessionId);
    if (!run || !event?.id) return;
    run.prompts ||= [];
    if (!run.prompts.some((prompt) => prompt.type === event.type && prompt.id === event.id)) {
      run.prompts.push({ ...event });
    }
    this.#renderPromptHead();
  }

  #concealPrompt() {
    if (this.#pendingPermission) {
      this.#pendingPermission = null;
      const dialog = this.#elements["permission-dialog"];
      if (dialog.open) dialog.close();
    }
    if (this.#pendingQuestion) {
      this.#pendingQuestion = null;
      const dialog = this.#elements["question-dialog"];
      if (dialog.open) dialog.close();
    }
  }

  #renderPromptHead() {
    const sessionId = this.#view === "chat" ? this.#state.active?.id : null;
    const head = sessionId ? this.#runs.get(sessionId)?.prompts?.[0] : null;
    const pending = this.#pendingPermission || this.#pendingQuestion;
    const pendingKind = this.#pendingPermission ? "permission" : (this.#pendingQuestion ? "question" : "");
    const dialog = pendingKind ? this.#elements[`${pendingKind}-dialog`] : null;
    if (pending && head && pending.sessionId === sessionId
        && pending.id === head.id && pendingKind === head.type && dialog?.open) return;

    if (pending) {
      if (this.#pendingPermission) {
        this.#pendingPermission = null;
        const permissionDialog = this.#elements["permission-dialog"];
        if (permissionDialog.open) permissionDialog.close();
      }
      if (this.#pendingQuestion) {
        this.#pendingQuestion = null;
        const questionDialog = this.#elements["question-dialog"];
        if (questionDialog.open) questionDialog.close();
      }
    }
    if (!head) return;
    if (head.type === "permission") this.#showPermission(sessionId, head);
    else if (head.type === "question") this.#showQuestion(sessionId, head);
  }

  #speakAsk(id, text) {
    if (!this.#state.settings.speak || !id || this.#spokenAskIds.has(id)) return;
    this.#spokenAskIds.add(id);
    if (!this.#player.speakText(text, "ask")) this.#spokenAskIds.delete(id);
  }

  #showPermission(sessionId, event) {
    const head = this.#runs.get(sessionId)?.prompts?.[0];
    if (this.#view !== "chat" || this.#state.active?.id !== sessionId
        || head?.type !== "permission" || head.id !== event.id) return;
    this.#pendingPermission = { sessionId, id: event.id, answering: false };
    const list = this.#elements["permission-list"];
    list.replaceChildren(...(event.requests || []).map((request) => {
      const block = node("div", "permission-request");
      block.append(node("pre", "", request.what || ""), node("p", "", request.why || ""));
      return block;
    }));
    const dialog = this.#elements["permission-dialog"];
    if (!dialog.open) dialog.showModal();
    this.#speakAsk(event.id, event.speak || "");
  }

  #showQuestion(sessionId, event) {
    const head = this.#runs.get(sessionId)?.prompts?.[0];
    if (this.#view !== "chat" || this.#state.active?.id !== sessionId
        || head?.type !== "question" || head.id !== event.id) return;
    const el = this.#elements;
    this.#pendingQuestion = {
      sessionId, id: event.id, answering: false,
      options: event.options || [],
      allowCustom: event.allow_custom !== false,
      confirm: Boolean(event.confirm),
    };
    el["question-kind"].textContent = event.confirm ? "Confirmation" : "Question";
    el["question-text"].textContent = event.question || "";
    el["question-options"].replaceChildren(
      ...(event.options || []).map((option, index) => {
        const button = node("button", "secondary-button", `${index + 1}. ${option}`);
        button.type = "button";
        button.addEventListener("click", () => this.#answerQuestion(String(option)));
        return button;
      }),
    );
    const custom = el["question-custom"];
    custom.value = "";
    custom.placeholder = event.options?.length ? "Or type your own answer" : "Your answer";
    el["question-custom-label"].hidden = !this.#pendingQuestion.allowCustom;
    custom.hidden = !this.#pendingQuestion.allowCustom;
    el["question-send"].hidden = !this.#pendingQuestion.allowCustom;
    el["question-hint"].textContent = event.options?.length
      ? "Pick an option, or type your own answer."
      : (event.confirm ? "Answer yes or no." : "Type your answer.");
    const dialog = el["question-dialog"];
    if (!dialog.open) dialog.showModal();
    (this.#pendingQuestion.allowCustom ? custom : el["question-options"].firstElementChild)?.focus();
    this.#speakAsk(event.id, event.speak || event.question || "");
  }

  #removePrompt(sessionId, kind, promptId) {
    const run = this.#runs.get(sessionId);
    if (!run?.prompts) return;
    const index = run.prompts.findIndex((prompt) => prompt.type === kind && prompt.id === promptId);
    if (index >= 0) run.prompts.splice(index, 1);
  }

  async #answerQuestion(text) {
    const pending = this.#pendingQuestion;
    if (!pending?.id || pending.answering) return;
    pending.answering = true;
    const dialog = this.#elements["question-dialog"];
    dialog.setAttribute("aria-busy", "true");
    try {
      await api(`/api/sessions/${encodeURIComponent(pending.sessionId)}/question`, {
        method: "POST", body: { id: pending.id, text: String(text ?? "") },
      });
      this.#removePrompt(pending.sessionId, "question", pending.id);
      if (this.#pendingQuestion === pending) {
        this.#pendingQuestion = null;
        if (dialog.open) dialog.close();
      }
    } catch (error) {
      pending.answering = false;
      this.#toast(errorMessage(error), "error");
      this.#requestLiveSync();
    } finally {
      dialog.removeAttribute("aria-busy");
      this.#renderPromptHead();
    }
  }

  #dismissAsks(sessionId) {
    const run = this.#runs.get(sessionId);
    if (run) run.prompts = [];
    if (this.#pendingPermission?.sessionId === sessionId) {
      this.#pendingPermission = null;
      const dialog = this.#elements["permission-dialog"];
      if (dialog.open) dialog.close();
    }
    if (this.#pendingQuestion?.sessionId === sessionId) {
      this.#pendingQuestion = null;
      const dialog = this.#elements["question-dialog"];
      if (dialog.open) dialog.close();
    }
    this.#renderPromptHead();
  }

  async #answerPermission(approved) {
    const pending = this.#pendingPermission;
    if (!pending?.id || pending.answering) return;
    pending.answering = true;
    const dialog = this.#elements["permission-dialog"];
    dialog.setAttribute("aria-busy", "true");
    try {
      await api(`/api/sessions/${encodeURIComponent(pending.sessionId)}/permission`, {
        method: "POST", body: { id: pending.id, approved },
      });
      this.#removePrompt(pending.sessionId, "permission", pending.id);
      if (this.#pendingPermission === pending) {
        this.#pendingPermission = null;
        if (dialog.open) dialog.close();
      }
    } catch (error) {
      pending.answering = false;
      this.#toast(errorMessage(error), "error");
      this.#requestLiveSync();
    } finally {
      dialog.removeAttribute("aria-busy");
      this.#renderPromptHead();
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
      this.#clearReplyResume(sessionId);
      const exists = Array.from(this.#elements.transcript.querySelectorAll('chat-message[data-role="status"]'))
        .some((element) => String(element.dataset.messageId) === String(stopped.id));
      if (!exists) this.#appendMessage(stopped, { follow: false });
    }
  }

  #workPlaceholder(label) {
    const wrapper = node("div", "message thinking-message");
    wrapper.dataset.role = "assistant";
    wrapper.setAttribute("data-live", "");
    const details = node("details", "work-blob");
    details.dataset.state = "working";
    // The in-progress blob is the latest response, so it follows /expand.
    details.open = Boolean(this.#state.settings.show_details);
    const summary = node("summary", "work-blob-summary");
    summary.append(node("span", "work-blob-label", "Working…"));
    summary.append(icon("chevron"));
    const body = node("div", "work-blob-body");
    body.append(node("div", "work-item work-item-working"));
    details.append(summary, body);
    wrapper.append(details);
    return wrapper;
  }

  #updateThinking(label, sessionId = this.#state.active?.id) {
    const run = this.#runs.get(sessionId);
    const running = run?.liveElement?.querySelector('.work-item-state');
    if (running) running.textContent = label && label !== "Working" ? `${label}…` : "Running…";
    const copy = run?.thinkingElement?.querySelector(".work-blob-label");
    if (copy) copy.textContent = label === "Stopping" ? "Stopping" : "Working…";
    if (this.#state.active?.id === sessionId) this.#updateGeneratingLabel(label);
  }

  #syncActivityState(label = "") {
    const activeId = this.#state.active?.id;
    const activeRun = activeId ? this.#runs.get(activeId) : null;
    const stopping = Boolean(activeId && (this.#stoppingSessions.has(activeId) || activeRun?.stopping));
    const generating = Boolean(activeId && (this.#runs.has(activeId) || this.#serverActive.has(activeId)));
    this.#state.generating = generating;
    this.dataset.generating = String(this.#runs.size > 0 || this.#serverActive.size > 0);
    const send = this.#elements["send-button"];
    send.disabled = stopping;
    send.dataset.state = stopping ? "stopping" : (generating ? "stop" : "send");
    send.setAttribute("aria-label", stopping ? "Stopping reply" : (generating ? "Stop reply" : "Send message"));
    send.title = stopping ? "Stopping now" : (generating ? "Stop reply now" : "Send message");
    send.querySelector("use").setAttribute("href", generating ? "#i-stop" : "#i-send");
    send.querySelector("span").textContent = stopping ? "Stopping" : (generating ? "Stop" : "Send");
    this.#elements["attachment-button"].disabled = generating;
    this.#elements["slash-button"].disabled = generating;
    this.#elements["new-chat-button"].disabled = false;
    this.#elements["composer-input"].setAttribute("aria-busy", String(generating));
    this.#updateGeneratingLabel(stopping ? "Stopping" : label);
  }

  #updateGeneratingLabel(label = "") {
    // A session open is in flight: the header already says "Loading"
    // (set by #showSessionLoading) — don't let a generating sync
    // clobber it back to "Ready" before the transcript lands.
    if (this.#openingSessionId && !this.#elements["session-open-loading"]?.hidden) return;
    const run = this.#runs.get(this.#state.active?.id);
    this.#elements["session-state"].textContent = this.#state.generating
      ? (run?.stopping ? "Stopping" : (label || run?.label || "Working"))
      : "Ready";
  }

  #appendError(message) {
    // Red left toast, auto-dismissing after a couple of seconds — the
    // same 2.5s lifetime + exit animation as #toast, anchored left.
    // #toast(error) is intentionally not also called for these call sites
    // (the SSE/WS error handlers do both today, so the message would
    // appear twice); #toast-error-msg dedupes back-to-back repeats.
    const region = this.#elements["toast-region"];
    if (region.querySelector('.error-message[data-msg]')?.dataset.msg === String(message)) return;
    const error = node("div", "error-message", message);
    error.dataset.msg = String(message);
    error.setAttribute("role", "alert");
    const finish = () => error.remove();
    const dismiss = () => {
      if (error.dataset.leaving === "true") return;
      error.dataset.leaving = "true";
      error.setAttribute("aria-hidden", "true");
      if (matchMedia("(prefers-reduced-motion: reduce)").matches) { finish(); return; }
      error.addEventListener("animationend", (event) => {
        if (event.target === error && event.animationName === "error-toast-exit") finish();
      });
      const exitMilliseconds = Number.parseFloat(getComputedStyle(error).animationDuration) * 1000;
      setTimeout(finish, Number.isFinite(exitMilliseconds) && exitMilliseconds > 0 ? exitMilliseconds + 40 : 180);
    };
    setTimeout(dismiss, 2500);
    region.append(error);
    while (region.childElementCount > 5) region.firstElementChild?.remove();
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
    const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
    this.#pinner.scrollToBottom({ behavior, reducedMotion: reduced });
    this.#elements["jump-latest"].hidden = true;
  }

  #maybeFollowLatest() {
    // The bottom pinner owns the follow: while its at-bottom state is
    // true, any content growth is pinned to the very bottom in the same
    // frame (no animation to fight, so streaming never jiggles), and once
    // the user scrolls away nothing moves the view at all. Only the jump
    // affordance needs refreshing here.
    this.#updateJumpButton();
  }

  #updateJumpButton() {
    // One tap away from the latest while a reply streams: show the jump
    // button immediately so returning is one click. Idle: show it only
    // when far from the bottom, as before.
    const show = !this.#pinner.atBottom
      && (this.#state.generating || this.#pinner.distanceFromBottom >= FOLLOW_LATEST_THRESHOLD);
    this.#elements["jump-latest"].hidden = !show;
  }

  #setHeaderHidden(hidden) {
    this.dataset.headerHidden = String(Boolean(hidden));
    document.querySelector(".topbar").inert = Boolean(hidden);
  }

  #onConversationScroll() {
    const scroller = this.#elements["conversation-scroll"];
    this.#pinner.handleScroll();
    if (this.#historyReady && scroller.scrollTop <= 80) this.#loadOlderMessages();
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
    // /expand opens ONLY the latest assistant response's blob (the live
    // in-progress blob counts as latest); every earlier blob — the
    // second-last response and older — stays/becomes collapsed.  The
    // latest blob's nested Thinking/tool blocks follow it; other blobs'
    // blocks are reset to collapsed too, so nothing older is revealed.
    const transcript = this.#elements.transcript;
    const blobs = Array.from(transcript.querySelectorAll(".work-blob"));
    // Latest = last assistant/status message that OWNS a blob (the newest
    // response with work to show), falling back to the live in-progress
    // blob mid-turn.  A plain answer after it must not steal "latest".
    let latestMessage = null;
    for (const details of blobs) {
      const owner = details.closest("chat-message");
      if (owner && (owner.dataset.role === "assistant" || owner.dataset.role === "status")) {
        latestMessage = owner;
      }
    }
    blobs.forEach((details) => {
      const owner = details.closest("chat-message");
      const isLatest = Boolean(open) && owner
        && (owner === latestMessage || owner.hasAttribute("data-live"));
      details.open = isLatest;
      details.querySelectorAll(".trace-details").forEach((nested) => {
        nested.open = isLatest;
      });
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

  #confirmDelete(target = null) {
    if (!this.#guardIdle()) return;
    const ids = (Array.isArray(target) ? target : [target || this.#state.active?.id]).filter(Boolean);
    const targets = ids.map((id) => this.#state.sessions.find((session) => session.id === id)
      || (this.#state.active?.id === id ? this.#state.active : null)).filter(Boolean);
    if (!targets.length) return;
    const single = targets.length === 1;
    const dialog = this.#elements["delete-dialog"];
    dialog.querySelector("#delete-title").textContent = single
      ? "Delete this conversation?"
      : `Delete ${targets.length} conversations?`;
    dialog.querySelector('button[value="delete"]').textContent = single
      ? "Delete chat"
      : `Delete ${targets.length} chats`;
    if (this.#elements["delete-description"]) {
      this.#elements["delete-description"].textContent = single
        ? `Delete “${targets[0].title}”? This removes the conversation from the shared session folder on this device. It cannot be undone.`
        : `Delete ${targets.length} conversations? This removes them from the shared session folder on this device. It cannot be undone.`;
    }
    this.#pendingDeleteIds = ids;
    dialog.showModal();
  }

  async #deleteSessions(ids) {
    const results = await Promise.allSettled(ids.map((sessionId) =>
      api(`/api/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" })));
    const deleted = ids.filter((_, index) => results[index].status === "fulfilled");
    const failed = ids.length - deleted.length;
    if (failed) {
      this.#toast(failed === 1
        ? "One conversation could not be deleted"
        : `${failed} conversations could not be deleted`, "error");
    }
    if (!deleted.length) return;
    const deletedSet = new Set(deleted);
    const wasActive = deletedSet.has(this.#state.active?.id);
    this.#state.sessions = this.#state.sessions.filter((session) => !deletedSet.has(session.id));
    for (const sessionId of deleted) {
      this.#unreadSessions.delete(sessionId);
      this.#freshReplies.delete(sessionId);
      this.#serverActive.delete(sessionId);
    }
    this.#exitLibrarySelect();
    // Deleted a background session from the library: the chat on
    // screen is untouched — just refresh the list in place.
    if (!wasActive) {
      this.#renderSessions();
      this.#renderLibrary();
    } else {
      this.#state.active = null;
      this.#player.stop();
      this.#showChatView(false);
      if (this.#state.sessions.length) await this.#selectSession(this.#state.sessions[0].id);
      else this.#newConversation(true, true);
    }
    this.#toast(deleted.length === 1 ? "Conversation deleted" : `${deleted.length} conversations deleted`);
  }

  #openRename(sessionId = null) {
    if (!this.#guardIdle()) return;
    const targetId = sessionId || this.#state.active?.id;
    if (!targetId) return;
    const target = this.#state.sessions.find((session) => session.id === targetId)
      || (this.#state.active?.id === targetId ? this.#state.active : null);
    if (!target) return;
    this.#pendingRenameId = targetId;
    this.#elements["rename-input"].setCustomValidity("");
    this.#elements["rename-input"].value = target.title;
    this.#elements["rename-dialog"].showModal();
    this.#elements["rename-input"].select();
  }

  async #renameSession(event) {
    event.preventDefault();
    const targetId = this.#pendingRenameId || this.#state.active?.id;
    if (!targetId) return;
    const title = this.#elements["rename-input"].value.trim();
    if (!title) {
      this.#elements["rename-input"].setCustomValidity("Enter at least one non-space character.");
      this.#elements["rename-input"].reportValidity();
      this.#elements["rename-input"].focus();
      return;
    }
    try {
      const payload = await api(`/api/sessions/${encodeURIComponent(targetId)}`, {
        method: "PATCH",
        body: { title },
      });
      this.#updateSession(payload.session);
      this.#pendingRenameId = null;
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
      this.#newConversation(true, true);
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
