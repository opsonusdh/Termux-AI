import test from "node:test";
import assert from "node:assert/strict";
import { BottomPinner, AT_BOTTOM_THRESHOLD } from "../../web/static/js/scroll.js";

// Minimal scroller double: scrollTop clamps like a browser element, and
// scrollTo() records its behavior. Smooth scrolls do NOT land instantly
// (a real browser animates them), instant pins do.
function makeScroller({ scrollHeight = 1000, clientHeight = 400 } = {}) {
  return {
    scrollHeight,
    clientHeight,
    _top: scrollHeight - clientHeight,
    scrollToCalls: [],
    scrollTo({ top, behavior }) {
      this.scrollToCalls.push({ top, behavior });
      if (behavior !== "smooth") this._top = Math.max(0, Math.min(top, this.scrollHeight - this.clientHeight));
    },
    get scrollTop() { return this._top; },
    set scrollTop(value) { this._top = Math.max(0, Math.min(value, this.scrollHeight - this.clientHeight)); },
  };
}

// ResizeObserver double: the test fires growth events manually, exactly
// when the real observer would (after layout, before paint).
function captureResizeObserver() {
  let callback = null;
  let disconnected = 0;
  const createResizeObserver = (cb) => {
    callback = cb;
    return { observe() {}, disconnect() { disconnected += 1; } };
  };
  return { createResizeObserver, fire: () => callback?.([]), get disconnected() { return disconnected; } };
}

const grow = (scroller, to) => { scroller.scrollHeight = to; };

test("while at the bottom, any content growth is pinned to the very bottom in the same frame", () => {
  const scroller = makeScroller();
  const ro = captureResizeObserver();
  new BottomPinner(scroller, {}, { createResizeObserver: ro.createResizeObserver });
  assert.equal(scroller.scrollTop, 600, "starts at the bottom");
  grow(scroller, 1400);
  ro.fire();
  assert.equal(scroller.scrollTop, 1000, "pinned to 1400 - 400");
  assert.deepEqual(scroller.scrollToCalls, [], "pin is a direct scrollTop set, not an animated scroll");
});

test("once the user scrolls away, the view stays exactly where they left it", () => {
  const scroller = makeScroller();
  const ro = captureResizeObserver();
  const pinner = new BottomPinner(scroller, {}, { createResizeObserver: ro.createResizeObserver });
  scroller.scrollTop = 300;
  pinner.handleScroll();
  assert.equal(pinner.atBottom, false);
  grow(scroller, 2400);
  ro.fire();
  ro.fire();
  assert.equal(scroller.scrollTop, 300, "generation growth must not move the reading position");
});

test("scrolling back to the bottom resumes the pin", () => {
  const scroller = makeScroller();
  const ro = captureResizeObserver();
  const pinner = new BottomPinner(scroller, {}, { createResizeObserver: ro.createResizeObserver });
  scroller.scrollTop = 300;
  pinner.handleScroll();
  assert.equal(pinner.atBottom, false);
  scroller.scrollTop = 600;
  pinner.handleScroll();
  assert.equal(pinner.atBottom, true);
  grow(scroller, 1800);
  ro.fire();
  assert.equal(scroller.scrollTop, 1400);
});

test("positions within the tolerance still count as at the bottom", () => {
  const scroller = makeScroller();
  const ro = captureResizeObserver();
  const pinner = new BottomPinner(scroller, {}, { createResizeObserver: ro.createResizeObserver });
  scroller.scrollTop = 600 - AT_BOTTOM_THRESHOLD;
  pinner.handleScroll();
  assert.equal(pinner.atBottom, true);
  scroller.scrollTop = 600 - AT_BOTTOM_THRESHOLD - 1;
  pinner.handleScroll();
  assert.equal(pinner.atBottom, false);
});

test("scrollToBottom lands on the very bottom and shields one smooth animation from pins", async () => {
  const scroller = makeScroller();
  scroller.scrollTop = 100;
  const ro = captureResizeObserver();
  const pinner = new BottomPinner(scroller, {}, {
    createResizeObserver: ro.createResizeObserver,
    smoothHoldMs: 25,
  });
  const smooth = pinner.scrollToBottom({ behavior: "smooth" });
  assert.equal(smooth, true);
  assert.equal(pinner.atBottom, true);
  assert.equal(scroller.scrollToCalls[0].behavior, "smooth");
  grow(scroller, 1600);
  ro.fire(); // burst arriving mid-animation must not snap the animation
  assert.equal(scroller.scrollTop, 100, "pin suppressed while the animation runs");
  await new Promise((resolve) => setTimeout(resolve, 40));
  grow(scroller, 1800);
  ro.fire();
  assert.equal(scroller.scrollTop, 1400, "pinning resumes once the animation window closes");
});

test("reduced motion disables both the animation and the shield", () => {
  const scroller = makeScroller();
  scroller.scrollTop = 100;
  const ro = captureResizeObserver();
  const pinner = new BottomPinner(scroller, {}, { createResizeObserver: ro.createResizeObserver });
  const smooth = pinner.scrollToBottom({ behavior: "smooth", reducedMotion: true });
  assert.equal(smooth, false);
  assert.equal(scroller.scrollToCalls[0].behavior, "auto");
  grow(scroller, 1500);
  ro.fire();
  assert.equal(scroller.scrollTop, 1100, "instant jumps never suppress the pin");
});

test("a pin keeps the at-bottom state true across its own scroll event", () => {
  const scroller = makeScroller();
  const ro = captureResizeObserver();
  const pinner = new BottomPinner(scroller, {}, { createResizeObserver: ro.createResizeObserver });
  grow(scroller, 1500);
  ro.fire();
  pinner.handleScroll(); // the scroll event caused by the pin itself
  assert.equal(pinner.atBottom, true, "distance is 0 after a pin");
});

test("destroy disconnects the observer and clears the smooth shield", async () => {
  const scroller = makeScroller();
  const ro = captureResizeObserver();
  const pinner = new BottomPinner(scroller, {}, {
    createResizeObserver: ro.createResizeObserver,
    smoothHoldMs: 500,
  });
  pinner.scrollToBottom({ behavior: "smooth" });
  pinner.destroy();
  assert.equal(ro.disconnected, 1);
  grow(scroller, 1600);
  ro.fire();
  assert.equal(scroller.scrollTop, 1200, "smooth shield cleared by destroy — instant pin applies");
});
