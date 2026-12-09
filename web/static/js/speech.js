const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;

export class SpeechController {
  #recognition = null;
  #mode = "once";
  #auto = false;
  #active = false;
  #manualStop = true;
  #shouldSend = false;
  #restartTimer = null;
  #callbacks;

  constructor(callbacks) {
    this.#callbacks = callbacks;
  }

  get recognitionSupported() {
    return Boolean(Recognition);
  }

  get listening() {
    return this.#active;
  }

  get autoEnabled() {
    return this.#auto;
  }

  listenOnce() {
    this.#auto = false;
    this.#manualStop = false;
    this.#start("once");
  }

  setAutoListen(enabled) {
    this.#auto = Boolean(enabled);
    this.#manualStop = !enabled;
    if (!enabled) {
      this.stop();
      return;
    }
    this.#start("auto");
  }

  pause() {
    this.#manualStop = true;
    this.#stopRecognition();
  }

  resumeAuto() {
    if (!this.#auto || this.#active || !this.#callbacks.canListen()) return;
    this.#manualStop = false;
    this.#start("auto");
  }

  stop() {
    this.#manualStop = true;
    this.#shouldSend = false;
    this.#stopRecognition();
  }

  #stopRecognition() {
    clearTimeout(this.#restartTimer);
    this.#restartTimer = null;
    if (this.#recognition && this.#active) {
      try {
        this.#recognition.abort();
      } catch {
        // A recognition that already ended needs no further cleanup.
      }
    }
    this.#active = false;
    this.#callbacks.onListening(false, this.#mode);
  }

  #start(mode) {
    if (!Recognition) {
      this.#callbacks.onError("Speech recognition is not available in this browser", true);
      return;
    }
    if (this.#active || !this.#callbacks.canListen()) return;
    this.#mode = mode;
    this.#shouldSend = false;
    const recognition = new Recognition();
    this.#recognition = recognition;
    recognition.lang = navigator.language || "en-US";
    recognition.continuous = false;
    recognition.interimResults = true;
    recognition.maxAlternatives = 1;

    recognition.onstart = () => {
      this.#active = true;
      this.#callbacks.onListening(true, mode);
    };
    recognition.onresult = (event) => {
      let transcript = "";
      let final = false;
      for (const result of event.results) {
        transcript += result[0]?.transcript || "";
        final ||= result.isFinal;
      }
      this.#callbacks.onTranscript(transcript.trim());
      this.#shouldSend = Boolean(final && transcript.trim() && mode === "auto" && this.#auto);
    };
    recognition.onerror = (event) => {
      const benign = new Set(["aborted", "no-speech"]);
      const fatal = new Set(["not-allowed", "service-not-allowed", "audio-capture"]);
      if (fatal.has(event.error)) {
        this.#auto = false;
        this.#manualStop = true;
        this.#callbacks.onError(
          event.error === "audio-capture"
            ? "No working microphone was found"
            : "Microphone permission was not granted",
          true,
        );
      } else if (!benign.has(event.error)) {
        this.#callbacks.onError(`Speech recognition stopped: ${event.error}`, false);
      }
    };
    recognition.onend = () => {
      this.#active = false;
      this.#callbacks.onListening(false, mode);
      if (this.#shouldSend && !this.#manualStop) {
        this.#shouldSend = false;
        this.#callbacks.onAutoSend();
        return;
      }
      if (this.#auto && !this.#manualStop && this.#callbacks.canListen()) {
        clearTimeout(this.#restartTimer);
        this.#restartTimer = setTimeout(() => this.#start("auto"), 350);
      }
    };

    try {
      recognition.start();
    } catch (error) {
      this.#active = false;
      this.#callbacks.onListening(false, mode);
      if (error.name !== "InvalidStateError") {
        this.#callbacks.onError("The microphone could not be started", false);
      }
    }
  }
}

class SpeechAssetCache {
  #memory = new Map();
  #database = null;

  async key(message) {
    const identity = encodeURIComponent(String(message.id ?? "reply"));
    const bytes = new TextEncoder().encode(String(message.content || ""));
    if (globalThis.crypto?.subtle) {
      const digest = await globalThis.crypto.subtle.digest("SHA-256", bytes);
      const hex = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
      return `${identity}-${hex}`;
    }
    // Plain HTTP remote sessions may not expose Web Crypto. Message ids plus
    // this deterministic fallback still avoid regenerating an unchanged reply.
    let hash = 2166136261;
    for (const byte of bytes) {
      hash ^= byte;
      hash = Math.imul(hash, 16777619);
    }
    return `${identity}-${(hash >>> 0).toString(16)}-${bytes.length}`;
  }

  #request(key) {
    return new Request(`${location.origin}/speech-cache/${key}`, { method: "GET" });
  }

  async get(key) {
    if (this.#memory.has(key)) return this.#memory.get(key);
    if (globalThis.caches?.open) {
      try {
        const cache = await caches.open("orion-speech-v2");
        const response = await cache.match(this.#request(key));
        if (response) {
          const blob = await response.blob();
          this.#memory.set(key, blob);
          return blob;
        }
      } catch {
        // IndexedDB below also works in non-secure remote HTTP contexts.
      }
    }
    const blob = await this.#idbGet(key);
    if (blob) this.#memory.set(key, blob);
    return blob || null;
  }

  async put(key, blob) {
    this.#memory.set(key, blob);
    let persistent = false;
    if (globalThis.caches?.open) {
      try {
        const cache = await caches.open("orion-speech-v2");
        const response = new Response(blob, {
          status: 200,
          headers: {
            "Content-Type": blob.type || "application/octet-stream",
            "Content-Length": String(blob.size),
            "Cache-Control": "private, max-age=604800",
          },
        });
        await cache.put(this.#request(key), response);
        persistent = true;
      } catch {
        // Quota/privacy failures fall back to IndexedDB and then memory.
      }
    }
    if (!persistent) await this.#idbPut(key, blob);
  }

  async #openDatabase() {
    if (!globalThis.indexedDB) return null;
    if (this.#database) return this.#database;
    this.#database = new Promise((resolve, reject) => {
      const request = indexedDB.open("orion-speech", 1);
      request.onupgradeneeded = () => {
        if (!request.result.objectStoreNames.contains("assets")) {
          request.result.createObjectStore("assets");
        }
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
      request.onblocked = () => reject(new Error("Speech cache upgrade was blocked"));
    });
    try {
      return await this.#database;
    } catch {
      this.#database = null;
      return null;
    }
  }

  async #idbGet(key) {
    const database = await this.#openDatabase();
    if (!database) return null;
    return new Promise((resolve) => {
      const request = database.transaction("assets", "readonly").objectStore("assets").get(key);
      request.onsuccess = () => resolve(request.result || null);
      request.onerror = () => resolve(null);
    });
  }

  async #idbPut(key, blob) {
    const database = await this.#openDatabase();
    if (!database) return;
    await new Promise((resolve) => {
      const transaction = database.transaction("assets", "readwrite");
      transaction.objectStore("assets").put(blob, key);
      transaction.oncomplete = () => resolve();
      transaction.onerror = () => resolve();
      transaction.onabort = () => resolve();
    });
  }
}

export class SpeechPlayer {
  #activeButton = null;
  #sequence = 0;
  #abort = null;
  #audio = null;
  #objectUrl = "";
  #cache = new SpeechAssetCache();
  #onError;

  constructor(onError) {
    this.#onError = onError;
  }

  get supported() {
    return typeof fetch === "function" && Boolean(window.Audio);
  }

  speak(message, button = null) {
    if (!this.supported) {
      this.#onError("Audio playback is not available in this browser");
      return false;
    }
    if (this.#activeButton && this.#activeButton === button) {
      this.stop();
      return false;
    }
    this.stop();
    const sequence = this.#sequence;
    this.#activeButton = button;
    if (button) {
      button.setAttribute("aria-pressed", "true");
      button.setAttribute("aria-busy", "true");
      button.setAttribute("aria-label", "Preparing audio");
      button.title = "Preparing audio";
      button.dataset.speechState = "preparing";
    }
    this.#play(message, sequence).catch((error) => {
      if (sequence !== this.#sequence || error.name === "AbortError") return;
      this.#onError(error.message || "Speech playback failed");
      this.stop();
    });
    return true;
  }

  stop() {
    this.#sequence += 1;
    this.#abort?.abort();
    this.#abort = null;
    if (this.#audio) {
      this.#audio.pause();
      this.#audio.onended = null;
      this.#audio.removeAttribute("src");
      this.#audio.load();
      this.#audio = null;
    }
    if (this.#objectUrl) URL.revokeObjectURL(this.#objectUrl);
    this.#objectUrl = "";
    if (this.#activeButton?.isConnected) {
      this.#activeButton.setAttribute("aria-pressed", "false");
      this.#activeButton.setAttribute("aria-busy", "false");
      this.#activeButton.setAttribute("aria-label", this.#activeButton.dataset.defaultLabel || "Read reply aloud");
      this.#activeButton.title = this.#activeButton.dataset.defaultLabel || "Read reply aloud";
      delete this.#activeButton.dataset.speechState;
    }
    this.#activeButton = null;
  }

  #markPlaying(sequence) {
    if (sequence !== this.#sequence || !this.#activeButton) return;
    this.#activeButton.setAttribute("aria-busy", "false");
    this.#activeButton.setAttribute("aria-label", "Stop audio");
    this.#activeButton.title = "Stop audio";
    this.#activeButton.dataset.speechState = "playing";
  }

  async #play(message, sequence) {
    const key = await this.#cache.key(message);
    let blob = await this.#cache.get(key);
    if (sequence !== this.#sequence) return;
    if (!blob) blob = await this.#download(message, key, sequence);
    if (!blob?.size) throw new Error("The speech server returned no audio");
    if (sequence !== this.#sequence) return;
    await this.#playBlob(blob, sequence);
  }

  async #download(message, key, sequence) {
    this.#abort = new AbortController();
    const signal = this.#abort.signal;
    const prepared = await fetch("/api/speech", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ message: message.content, transport: "asset" }),
      signal,
    });
    if (prepared.status === 401) {
      window.location.assign("/auth");
      throw new DOMException("Authentication required", "AbortError");
    }
    if (!prepared.ok) {
      const payload = await prepared.json().catch(() => ({}));
      throw new Error(payload.error || `Speech server returned ${prepared.status}`);
    }
    const ticket = await prepared.json();
    if (!ticket.url || !Number.isInteger(ticket.size) || ticket.size <= 0) {
      throw new Error("The speech server did not provide a complete audio asset");
    }
    const response = await fetch(ticket.url, {
      credentials: "same-origin",
      headers: { Accept: "audio/*" },
      signal,
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(payload.error || `Audio download returned ${response.status}`);
    }
    const blob = await response.blob();
    const declared = Number(response.headers.get("content-length") || ticket.size);
    if (blob.size !== ticket.size || blob.size !== declared) {
      throw new Error(`Audio download was incomplete (${blob.size} of ${ticket.size} bytes)`);
    }
    if (sequence !== this.#sequence) return null;
    await this.#cache.put(key, blob);
    return blob;
  }

  async #playBlob(blob, sequence) {
    const audio = new Audio();
    this.#audio = audio;
    this.#objectUrl = URL.createObjectURL(blob);
    const signal = this.#abort?.signal;
    audio.preload = "auto";
    if (signal) audio.addEventListener("playing", () => this.#markPlaying(sequence), { signal });
    else audio.addEventListener("playing", () => this.#markPlaying(sequence));
    audio.onended = () => {
      if (sequence === this.#sequence) this.stop();
    };
    const failure = new Promise((_resolve, reject) => {
      audio.addEventListener("error", () => reject(new Error(
        `The browser could not play this audio${audio.error?.code ? ` (${audio.error.code})` : ""}`,
      )), { once: true, signal });
    });
    audio.src = this.#objectUrl;
    await Promise.race([audio.play(), failure]);
    if (sequence === this.#sequence) this.#markPlaying(sequence);
  }
}
