// Stick-to-bottom policy for the conversation scroller.
//
// `atBottom` is the single source of truth, exactly as specified:
//  - While it is true — the user sits at the very bottom (a 48px
//    tolerance) and is not scrolling away — ANY growth of the content,
//    however large the DOM becomes, lands pinned on the very bottom in
//    the same frame: ResizeObserver fires between layout and paint, so
//    streaming text and new elements appear to slide in smoothly and
//    never jiggle (the old follow restarted a smooth scroll animation on
//    every delta, which fought itself and shook the view).
//  - Once the user scrolls anywhere above the bottom it flips false and
//    nothing moves the view again, no matter how much the DOM grows;
//    the view stays exactly where the user left it until they scroll
//    back down or press jump-to-latest.

export const AT_BOTTOM_THRESHOLD = 48;

export class BottomPinner {
  #scroller;
  #threshold;
  #smoothHoldMs;
  #smoothTimer = null;
  #observer;
  #atBottom = true;

  constructor(scroller, content, {
    atBottomThreshold = AT_BOTTOM_THRESHOLD,
    smoothHoldMs = 500,
    createResizeObserver = null,
  } = {}) {
    this.#scroller = scroller;
    this.#threshold = atBottomThreshold;
    this.#smoothHoldMs = smoothHoldMs;
    const make = createResizeObserver ?? ((callback) => new ResizeObserver(callback));
    this.#observer = make(() => this.#pinIfAtBottom());
    this.#observer?.observe?.(content);
  }

  get atBottom() {
    return this.#atBottom;
  }

  get distanceFromBottom() {
    const scroller = this.#scroller;
    return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight;
  }

  // Recompute the at-bottom state from the scroller's position. Called on
  // every scroll event: a pin lands at distance 0 and keeps the state
  // true; a user drag upward flips it false the moment they leave the
  // tolerance zone.
  handleScroll() {
    this.#atBottom = this.distanceFromBottom <= this.#threshold;
  }

  // Programmatic jump to the very bottom; marks the view at-bottom.
  // Returns true when a smooth animation was started.
  scrollToBottom({ behavior = "smooth", reducedMotion = false } = {}) {
    this.#atBottom = true;
    const smooth = behavior === "smooth" && !reducedMotion;
    this.#scroller.scrollTo({
      top: this.#scroller.scrollHeight,
      behavior: smooth ? "smooth" : "auto",
    });
    if (smooth) {
      // While this one animation runs, same-frame pins must not fight it
      // (a streaming burst would otherwise snap the animation dead).
      clearTimeout(this.#smoothTimer);
      this.#smoothTimer = setTimeout(() => { this.#smoothTimer = null; }, this.#smoothHoldMs);
    }
    return smooth;
  }

  #pinIfAtBottom() {
    if (!this.#atBottom || this.#smoothTimer) return;
    this.#scroller.scrollTop = this.#scroller.scrollHeight;
  }

  destroy() {
    clearTimeout(this.#smoothTimer);
    this.#smoothTimer = null;
    this.#observer?.disconnect?.();
  }
}
