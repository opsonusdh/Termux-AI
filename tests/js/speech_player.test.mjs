import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";

const audioBlob = new Blob(["complete-audio"], { type: "audio/wav" });
const fetchCalls = [];
const REPORTED_MATH_FOR_CACHE_TEST = String.raw`$$0°$$ $$n_1 \sin \theta = n_2 \sin\theta_2$$`;

class FakeAudio extends EventTarget {
  static instances = [];

  constructor() {
    super();
    this.currentTime = 0;
    this.paused = true;
    this.playCalls = 0;
    this.src = "";
    this.onended = null;
    FakeAudio.instances.push(this);
  }

  addEventListener(type, listener, options = {}) {
    super.addEventListener(type, listener, options);
    options.signal?.addEventListener("abort", () => this.removeEventListener(type, listener), { once: true });
  }

  async play() {
    if (!this.src) throw new DOMException("Missing audio source", "AbortError");
    this.paused = false;
    this.playCalls += 1;
    this.dispatchEvent(new Event("playing"));
  }

  pause() { this.paused = true; }
  load() {}
  removeAttribute(name) { if (name === "src") this.src = ""; }
}

class FakeGroup {
  constructor() {
    this.options = new FakeOptions(this);
    this.trigger = new FakeButton("speak", this);
    this.resume = new FakeButton("speech-resume", this);
    this.restart = new FakeButton("speech-restart", this);
  }

  querySelector(selector) {
    if (selector === '[data-action="speak"]') return this.trigger;
    if (selector === ".speech-resume-menu") return this.options;
    if (selector === '[data-action="speech-resume"]') return this.resume;
    return null;
  }
}

class FakeOptions {
  constructor(group) {
    this.hidden = true; this.id = "speech-options-1"; this.group = group;
    const classes = new Set();
    this.classList = {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      contains: (name) => classes.has(name),
    };
    this.listeners = new Map();
  }
  addEventListener(type, listener) { this.listeners.set(type, listener); }
  removeEventListener(type, listener) {
    if (this.listeners.get(type) === listener) this.listeners.delete(type);
  }
  emit(type) { this.listeners.get(type)?.(); }
  querySelector(selector) { return selector === '[data-action="speech-resume"]' ? this.group.resume : null; }
}

class FakeButton {
  constructor(action, group) {
    this.dataset = { action, defaultLabel: "Read reply aloud" };
    this.attributes = new Map();
    this.group = group;
    this.icon = { href: "#i-speaker", setAttribute: (_name, value) => { this.icon.href = value; } };
    this.isConnected = true;
    this.focused = false;
  }

  focus() { this.focused = true; }
  closest() { return this.group; }
  querySelector(selector) { return selector === "svg use" ? this.icon : this.group.querySelector(selector); }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  getAttribute(name) { return this.attributes.has(name) ? this.attributes.get(name) : null; }
  removeAttribute(name) { this.attributes.delete(name); }
}

globalThis.document = { addEventListener: () => {} };
globalThis.matchMedia = () => ({ matches: false });
globalThis.window = { Audio: FakeAudio };
globalThis.Audio = FakeAudio;
globalThis.location = { origin: "http://orion.test" };
globalThis.fetch = async (url) => {
  fetchCalls.push(String(url));
  if (url === "/api/speech") {
    return new Response(JSON.stringify({ url: "http://orion.test/audio-ticket", size: audioBlob.size }), {
      status: 200, headers: { "Content-Type": "application/json" },
    });
  }
  if (url === "http://orion.test/audio-ticket") {
    return new Response(audioBlob, { status: 200, headers: { "Content-Length": String(audioBlob.size) } });
  }
  throw new Error(`Unexpected fetch: ${url}`);
};

const { SpeechPlayer, SPEECH_RENDER_REVISION } = await import("../../web/static/js/speech.js");
const settle = async () => {
  await new Promise((resolve) => setTimeout(resolve, 0));
  for (let index = 0; index < 20; index += 1) await Promise.resolve();
};
const waitFor = async (predicate) => {
  const deadline = Date.now() + 2000;
  while (!predicate() && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
};

test("pause, resume, and start over reuse the same complete audio asset", async () => {
  const errors = [];
  const player = new SpeechPlayer((message) => errors.push(message));
  const controls = new FakeGroup();
  const message = { id: 7, content: "A reply long enough to pause and resume." };

  assert.equal(player.speak(message, controls.trigger), true);
  await waitFor(() => errors.length || controls.trigger.dataset.speechState === "playing");
  const audio = FakeAudio.instances[0];
  assert.deepEqual(errors, []);
  assert.deepEqual(fetchCalls.slice(0, 2), ["/api/speech", "http://orion.test/audio-ticket"]);
  assert.ok(audio, "SpeechPlayer constructed an Audio instance");
  assert.equal(controls.trigger.dataset.speechState, "playing");
  assert.equal(controls.trigger.icon.href, "#i-pause");
  assert.equal(controls.trigger.getAttribute("aria-label"), "Pause audio");
  assert.equal(audio.playCalls, 1);

  audio.currentTime = 19.25;
  assert.equal(player.speak(message, controls.trigger), false);
  assert.equal(audio.paused, true);
  assert.equal(audio.currentTime, 19.25);
  assert.equal(controls.trigger.dataset.speechState, "paused");
  assert.equal(controls.trigger.icon.href, "#i-speaker");
  assert.equal(controls.trigger.getAttribute("aria-pressed"), null);
  assert.equal(controls.trigger.getAttribute("aria-expanded"), "false");
  assert.equal(controls.trigger.getAttribute("aria-controls"), "speech-options-1");
  assert.equal(controls.options.hidden, true);

  assert.equal(player.speak(message, controls.trigger), false);
  assert.equal(controls.options.hidden, false);
  assert.equal(controls.trigger.getAttribute("aria-expanded"), "true");
  assert.equal(controls.resume.focused, true);
  assert.equal(FakeAudio.instances.length, 1);
  assert.equal(player.speak(message, controls.resume), true);
  await settle();
  assert.equal(FakeAudio.instances.length, 1);
  assert.equal(audio.playCalls, 2);
  assert.equal(audio.currentTime, 19.25);
  assert.equal(controls.options.hidden, true);
  assert.equal(controls.trigger.dataset.speechState, "playing");

  player.speak(message, controls.trigger);
  audio.currentTime = 8.5;
  assert.equal(player.speak(message, controls.restart), true);
  await settle();
  assert.equal(FakeAudio.instances.length, 1);
  assert.equal(audio.playCalls, 3);
  assert.equal(audio.currentTime, 0);
  assert.equal(controls.trigger.dataset.speechState, "playing");
  assert.deepEqual(errors, []);

  player.stop();
  assert.equal(controls.trigger.icon.href, "#i-speaker");
  assert.equal(controls.trigger.getAttribute("aria-label"), "Read reply aloud");
  assert.equal(controls.trigger.getAttribute("aria-expanded"), null);
});


test("switching replies closes paused options and ignores stale capsule actions", async () => {
  const errors = [];
  const player = new SpeechPlayer((message) => errors.push(message));
  const first = new FakeGroup();
  const second = new FakeGroup();
  const firstMessage = { id: 10, content: "First paused reply" };
  const secondMessage = { id: 11, content: "Second active reply" };

  player.speak(firstMessage, first.trigger);
  await waitFor(() => first.trigger.dataset.speechState === "playing");
  player.speak(firstMessage, first.trigger);
  first.options.hidden = false;
  player.speak(secondMessage, second.trigger);
  await waitFor(() => second.trigger.dataset.speechState === "playing");

  assert.equal(first.options.hidden, true);
  assert.equal(first.trigger.getAttribute("aria-expanded"), null);
  assert.equal(first.trigger.getAttribute("aria-label"), "Read reply aloud");
  assert.equal(first.trigger.icon.href, "#i-speaker");
  const activeAudio = FakeAudio.instances.at(-1);
  const playCalls = activeAudio.playCalls;
  assert.equal(player.speak(firstMessage, first.resume), false);
  assert.equal(player.speak(firstMessage, first.restart), false);
  assert.equal(activeAudio.playCalls, playCalls);
  assert.deepEqual(errors, []);
  player.stop();
});

test("closing the capsule plays the enter animation in reverse", async () => {
  const errors = [];
  const player = new SpeechPlayer((message) => errors.push(message));
  const controls = new FakeGroup();
  const message = { id: 21, content: "Reverse-exit reply" };
  const originalMatchMedia = globalThis.matchMedia;
  globalThis.matchMedia = () => ({ matches: true });

  try {
    player.speak(message, controls.trigger);
    await waitFor(() => controls.trigger.dataset.speechState === "playing");
    player.speak(message, controls.trigger); // pause
    player.speak(message, controls.trigger); // open capsule
    assert.equal(controls.options.hidden, false);

    player.speak(message, controls.trigger); // close -> reversed exit starts
    assert.equal(controls.options.classList.contains("speech-capsule-exit"), true);
    assert.equal(controls.options.hidden, false);
    assert.equal(controls.trigger.getAttribute("aria-expanded"), "false");

    player.speak(message, controls.trigger); // click during exit cancels it and reopens
    assert.equal(controls.options.classList.contains("speech-capsule-exit"), false);
    assert.equal(controls.options.hidden, false);
    assert.equal(controls.trigger.getAttribute("aria-expanded"), "true");

    player.speak(message, controls.trigger); // close again
    assert.equal(controls.options.classList.contains("speech-capsule-exit"), true);
    controls.options.listeners.get("animationend")?.();
    assert.equal(controls.options.hidden, true);
    assert.equal(controls.options.classList.contains("speech-capsule-exit"), false);
    assert.deepEqual(errors, []);
  } finally {
    globalThis.matchMedia = originalMatchMedia;
    player.stop();
  }
});


test("a timeout-closed capsule ignores stale animation callbacks after reopening", async () => {
  const errors = [];
  const player = new SpeechPlayer((message) => errors.push(message));
  const controls = new FakeGroup();
  const message = { id: 31, content: "Timeout race reply" };

  try {
    player.speak(message, controls.trigger);
    await waitFor(() => controls.trigger.dataset.speechState === "playing");
    player.speak(message, controls.trigger); // pause
    player.speak(message, controls.trigger); // open
    player.speak(message, controls.trigger); // close with animation + fallback timer

    const staleFinish = controls.options.listeners.get("animationend");
    assert.equal(typeof staleFinish, "function");
    await new Promise((resolve) => setTimeout(resolve, 300));
    assert.equal(controls.options.hidden, true);

    player.speak(message, controls.trigger); // reopen before any stale callback
    assert.equal(controls.options.hidden, false);
    assert.equal(controls.trigger.getAttribute("aria-expanded"), "true");
    assert.equal(controls.options.listeners.has("animationend"), false);

    // Even an already queued stale callback is a no-op. It must not recreate
    // the real Chromium hidden-menu / expanded-trigger contradiction.
    staleFinish();
    assert.equal(controls.options.hidden, false);
    assert.equal(controls.trigger.getAttribute("aria-expanded"), "true");
    assert.deepEqual(errors, []);
  } finally {
    player.stop();
  }
});


test("renderer revision bypasses legacy cached LaTeX audio", async () => {
  const digest = async (value) => {
    if (globalThis.crypto?.subtle) {
      return createHash("sha256").update(value).digest("hex");
    }
    const bytes = new TextEncoder().encode(value);
    let hash = 2166136261;
    for (const byte of bytes) {
      hash ^= byte;
      hash = Math.imul(hash, 16777619);
    }
    return `${(hash >>> 0).toString(16)}-${bytes.length}`;
  };

  const previousCaches = globalThis.caches;
  const errors = [];
  const requests = [];
  const controls = new FakeGroup();
  const message = { id: 41, content: REPORTED_MATH_FOR_CACHE_TEST };
  const legacySuffix = await digest(String(message.content));
  const revisedSuffix = await digest(`${SPEECH_RENDER_REVISION}\n${message.content}`);
  const fetchStart = fetchCalls.length;
  globalThis.caches = {
    open: async (name) => {
      assert.equal(name, "orion-speech-v2");
      return {
        match: async (request) => {
          requests.push(request.url);
          if (request.url.endsWith(legacySuffix)) return new Response(audioBlob);
          return null;
        },
        put: async () => {},
      };
    },
  };

  const player = new SpeechPlayer((message) => errors.push(message));
  try {
    player.speak(message, controls.trigger);
    await waitFor(() => errors.length || controls.trigger.dataset.speechState === "playing");
    assert.deepEqual(errors, []);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].endsWith(revisedSuffix), true);
    assert.equal(requests[0].endsWith(legacySuffix), false);
    assert.deepEqual(fetchCalls.slice(fetchStart, fetchStart + 2), [
      "/api/speech", "http://orion.test/audio-ticket",
    ]);
  } finally {
    player.stop();
    if (previousCaches === undefined) delete globalThis.caches;
    else globalThis.caches = previousCaches;
  }
});
