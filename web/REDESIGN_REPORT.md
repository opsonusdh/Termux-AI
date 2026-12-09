# Termux-AI shared browser interface — design and verification report

Updated: 2026-12-09

## Current update: CSS-only motion and slash commands as chat

This correction removes the document-level View Transition implementation rather than replacing it with another animation system. All seven files under the requested Ponytail `skills/` path were read, along with the supplied Hallmark anti-slop file. Ponytail full mode guided the patch: native HTML/CSS first, no dependency, no parallel renderer, and deletion before addition.

### Composer motion without page snapshots

- `document.startViewTransition`, its utility, state field, callers, and all `::view-transition-*` CSS are gone. Theme changes also apply directly.
- Compact/expanded layout uses an ordinary CSS `grid-template-rows` transition. Textarea maximize/restore uses native CSS intrinsic-size interpolation with `interpolate-size: allow-keywords`.
- Unsupported browsers retain immediate, functional size changes. Reduced-motion removes all the new transitions.
- The empty state and header stayed visible at every measured focus frame. Maximize measured **263 → 280.55 → 330.55 → 390.31 → 432.17 → 486.03 → 503.80 → 517.27 → 544.53px**; restore returned through intermediate frames to **263px**, and clearing returned to **52px**.

### Native top-layer entry and exit

Settings uses its existing popover; attachment, rename, and delete use native dialogs. Existing `@starting-style`, `transition-behavior: allow-discrete`, display/overlay, scale, and opacity rules provide both directions. Dialogs now declare `closedby="any"`, so outside dismissal uses HTML rather than another JavaScript handler.

Chromium verified cross-button and outside-pointer exits. The outside click was at **(8,8)** while the fully open attachment dialog occupied **x=300–980, y=62–751**. A separate probe removed the opener before `dialog.close()` and confirmed no exception. No blanket `try/catch`, duplicate light-dismiss listener, or animation library was added.

### Slash direction and command transcript

The slash panel now starts at **`translateY(100%)`**, reaches zero, and reverses toward positive 100%. It remains above the composer and inside a tested **640×180** landscape viewport.

Successful session-scoped slash commands now create ordinary user/assistant transcript entries instead of a success toast or inline command notice:

- both entries are marked `display_only` in the same `logs/session_<id>.json` record;
- assistant HTML still comes from the existing Python Mistune/Bleach renderer;
- `history()` excludes these entries from later model prompts;
- `last_message_display_only` prevents false reply-ready/unread notifications;
- the normal `chat-message` component renders the response and reload restores it;
- Mistune `hard_wrap=True` preserves command-output line breaks as `<br>` rather than collapsing the help list into one visual paragraph.

`POST /api/commands` remains as the existing draft/compatibility API. The browser uses the session-scoped route because a submitted command is itself a chat exchange.

### Independent full-request review loop

| Round | Score | Outcome |
|---|---:|---|
| 1 | **76/100** | FIX — proposed dialog guards, ARIA changes, and viewport repairs required evidence |
| 2 | **96/100** | **SHIP — stopping condition met; every explicit requirement passed** |

Both reviewers received the complete original request. The second independently verified the disputed cases and refuted unnecessary blanket exception handling, redundant outside-click JavaScript, an ARIA rewrite, and a slash-position patch. Reports and dispositions: `workspace/web_css_simplification/review_round1.md` and `review_round2.md`.

### Verification

| Check | Result |
|---|---:|---|
| Focused web suites | **68 passed** |
| Node utility tests | **5 passed** |
| Real Chromium checks | **11/11 passed, zero console/runtime errors** |
| Python compilation/import and JavaScript syntax | Passed |
| Full project suite | **1,206 passed, 1 skipped, 11 unrelated pre-existing failures** |

The 11 full-suite failures remain in permission-context, model-tier/tool-calling evidence, version/changelog, and OpenRouter vision-registry expectations. No web test failed. Evidence, screenshots, logs, source diffs, and the complete pre-edit checkpoint are in `workspace/web_css_simplification/`. Browser checks used deterministic local fixtures and emulated viewports; Firefox, Safari, and physical-device rendering are not claimed. No live inference was needed for these UI and command-path changes.


## Previous update: quiet motion, rounded controls, and no mobile atom handoff

This refinement preserves the Steel & Moss theme and changes only `web/static/styles.css`, `web/static/app.js`, and the focused web feature tests. Inference, shared sessions, WebSocket behavior, speech, attachments, and live previews are unchanged.

### Motion system

- Shared tokens now define **140ms**, **200ms**, and **240ms** motion plus standard and exit easing curves.
- The composer transitions its pill/expanded radius, border, background, and focus ring. Content controls use a restrained transform/opacity entrance; no height or width animation was added.
- Buttons, session rows, search, slash options, settings switches, file rows, and the existing scroll-hiding header use consistent state transitions.
- Reduced-motion removes drawer/composer/header/control transitions and explicitly disables message, thinking, composer-control, backdrop, and atom animations.

Chromium measured the composer radius at **999 → 408.96 → 28px** during expansion. Maximize, restore, clearing, and compact-state recovery still work.

### Toast lifecycle and shape

Toasts now use an **18px** radius, circular dismiss control, and right-side `toast-enter`/`toast-exit` transform/opacity keyframes. Automatic dismissal starts after **2.5 seconds**; normal removal follows `animationend`. A fallback derived from the computed animation duration protects browsers that suppress the event, rather than using the old immediate removal or an unrelated hardcoded delay.

The close button follows the same animated exit. Reduced-motion dismisses immediately. The latest complete automatic lifecycle measured **2743.6ms**, including entry, exit, and DOM removal.

### Drawer and mobile atom

Desktop and mobile sidebars have explicit symmetric open/close rules using transform, opacity, and delayed visibility. Desktop no longer removes the drawer with an immediate `display: none`.

Measured desktop frames:

- open: **x=-301.92 → -104.10 → 0**;
- close: **x=0 → -35.94 → -301.92**, then hidden.

The JavaScript mobile hero/sidebar atom handoff was removed completely. At 390px, the hero atom's before/after rectangles are exactly identical and both atom containers have **zero handoff animations**. The sidebar itself still slides normally.

### Control geometry

Icon buttons are circular, text controls use softer **8/12/18px** radius tokens, and toasts use the dedicated 18px radius. The palette, typography, focus outlines, mobile right-anchored composer actions, and 44px coarse-pointer targets remain intact. Chromium found no horizontal overflow at **320px** or **390px**.

### Independent full-request review loop

| Round | Score | Outcome |
|---|---:|---|
| 1 | **84/100** | FIX — requested explicit reduced-motion coverage, computed toast fallback timing, and desktop open symmetry |
| 2 | **94/100** | **SHIP — stopping condition met; no required fixes** |

Both reviewers received the complete original request and audited current implementation, missing requirements, defects, UI/UX, accessibility, and edge cases. Reports: `workspace/web_motion_polish/review_round1.md` and `review_round2.md`.

### Verification

| Check | Result |
|---|---:|
| `tests/test_web_live_features.py` + `tests/test_web_interface.py` | **67 passed** |
| Node utility tests | **4 passed** |
| Real Chromium motion/responsive checks | **9/9 passed** |
| Browser runtime/console errors | **0** |
| JavaScript syntax checks | Passed |
| Full project suite | **1,194 passed, 1 skipped, 11 unrelated pre-existing failures** |

The 11 full-suite failures are the same permission-context, model-tier/tool-calling evidence, version/changelog, and OpenRouter vision-registry expectations documented in earlier updates. No web test failed.

Evidence: `workspace/web_motion_polish/browser_results.json`, `browser_run.log`, `changes.diff`, screenshots, review reports, `full_suite.log`, and `pre_edit/`. Browser checks used a deterministic local fixture and emulated mobile viewports; Firefox, Safari, and physical-device rendering are not claimed. `sloplint.mjs` was not present, so the supplied anti-slop rules were checked through source scans and real Chromium behavior.


## Previous update: persistent WebSocket, pill composer, and adaptive live preview

This repair removes the remaining recurring browser polling and fixes the idle disconnect loop. The original defect was reproduced before editing: `LiveBroker.serve()` closed a quiet healthy connection after 55 seconds without a client frame, while the browser also had a 45-second idle close and immediately entered HTTP fallback.

### One durable connection

- One authenticated `/ws` now carries settings, activity, and session revisions for the page. The browser source contains **no `/api/live` or `/api/activity` calls** and no HTTP fallback timer.
- Initial activity rides the single bootstrap response. SSE remains one response per submitted inference turn; changed-session transcript GETs remain event-driven.
- The server sends application pings every 20 seconds and no longer treats an idle conversation as a dead connection. The browser answers pongs and has no idle-suicide timer.
- Genuine close/error triggers exponential reconnect backoff capped at 30 seconds. It never permanently gives up; backoff resets only after 30 stable seconds so flapping opens cannot reset it.
- Hidden/offline pages do not start HTTP polling. `/api/live` and `/api/activity` remain authenticated manual compatibility endpoints, not browser polling paths.

A real Chromium WSGI-entry capture measured **one bootstrap, one WebSocket, zero `/api/live`, zero `/api/activity`, and zero new requests during 75 idle seconds**. Werkzeug writes its `GET /ws` access-log line when the upgraded connection closes, so that line's timestamp is not the connection's start time.

### Composer

The empty/blurred composer is a compact pill. Focus, nonempty text, or attachments expand it. Large drafts reveal a top-right maximize/restore control. Native `field-sizing` and the JS fallback both visibly enlarge the editor. Large-draft detection is based on content rather than the maximized element's own inflated `scrollHeight`, so clearing or sending releases Maximize.

Chromium measured **52px compact → 190px normal large draft → 471.53px maximized → 190px restored → 52px after clearing**. The slash menu dynamically uses available viewport space; its top and bottom both remain visible and it stays above the form. A 390px mobile pass had no horizontal overflow and retained right-anchored actions.

### Adaptive `html-live`

The heading is exactly **Live preview**, with a maximize button on its right. Python gives each frame a random channel; the opaque sandbox measures its body through `ResizeObserver`. The parent accepts a height only from origin `null`, the exact frame `contentWindow`, and the matching channel. CSP and sandbox flags were not relaxed.

Chromium measured **144 → 498 → 144px** as content grew and shrank. Fullscreen enter/exit works, and content changed to **498px while fullscreen exits at exactly 498px**. A fixed-overlay fallback remains for browsers without the Fullscreen API.

### Independent full-request review loop

| Round | Score | Outcome |
|---|---:|---|
| 1 | **82/100** | FIX — visible Maximize, persistent reconnect, and status accessibility repairs |
| 2 | **83/100** | FIX — clear/send trap, slash top clipping, and dynamic fullscreen restoration repairs |
| 3 | **94/100** | **SHIP — stopping condition met; no required fixes** |

Reports: `workspace/web_persistent_live_refinements/review_round1.md`, `review_round2.md`, and `review_round3.md`.

### Verification

| Check | Result |
|---|---:|
| Focused web suites | **66 passed** |
| Node utility tests | **4 passed** |
| Real Chromium checks | **PASS, zero browser errors** |
| Python compile/import and JavaScript syntax | Passed |
| `git diff --check` | Passed |
| Full project suite | **1,193 passed, 1 skipped, 11 unrelated failures** |

The 11 failures are outside this patch: the original nine permission-context/model-tier/version-changelog expectations, plus `test_every_tier_model_can_call_tools` and the OpenRouter vision-provider registry expectation. No web test failed. The complete output is `workspace/web_persistent_live_refinements/full_suite.log`.

Evidence and backups: `workspace/web_persistent_live_refinements/`, including `browser_results.json`, `browser_check.py`, screenshots, and `pre_edit/`. Browser inference used a deterministic fixture, not a live provider. Only Chromium was exercised; Firefox/Safari are not claimed. The reviewer left two optional non-blocking notes: author `100vh` CSS can intrinsically resist preview shrinkage, and the pre-existing regex nonce rewrite could alter a literal `<script>` string inside preview JavaScript.


## Previous update: remote uploads, WebSocket state, and live HTML

This update addresses the laptop-upload visibility problem, in-page notification lifetime, request cadence, and browser-only `html-live` rendering. It uses the real `web/server.py`, `web/sessions.py`, and `core/llm_client.py` architecture; no parallel transcript, Markdown parser, inference wrapper, or terminal-specific HTML execution path was introduced.

### Remote attachment picker

Remote clients now open the same attachment dialog with **This device (upload)** selected. The storage list also shows the available host roots, marked **open Orion on the host** and disabled because host references remain a same-device operation. A visible native multi-file input and explicit **Upload to Termux** button replace the invisible remote-only input flow.

Uploads still use the existing streamed `/api/files/upload` implementation and shared `/uploadcap` limit. They become private temporary host files and host-path attachment references. Oversized-file errors remain inside the open dialog. Same-device selection still returns original absolute paths without copying or uploading. Unreferenced crash/abandoned uploads retain the intentional 24-hour cleanup policy; staged chips can be deleted immediately and saved-session references are protected.

### Change-driven live updates

`web/live.py` implements a small authenticated `flask-sock` broker at `/ws`. One socket carries revisioned settings/activity snapshots. Web actions notify it directly; a lightweight local fingerprint watcher notices terminal-created/edited JSON sessions and shared config changes without making network requests.

- Healthy pages make **no recurring HTTP settings/activity requests**.
- Heartbeats, reconnect backoff, resync, and stale-socket cleanup are included.
- When WebSocket is unavailable, one combined `/api/live` request runs immediately and then every **10 seconds**, never alongside a healthy socket.
- Reply streaming remains on the existing SSE response; send/cancel/upload/settings actions remain ordinary HTTP actions.
- WebSocket upgrades require the existing cookie/token gate and an exact same-origin Origin header.

Real Chromium measurements:

- **12 seconds idle:** zero `/api/settings`, `/api/activity`, or `/api/live` requests.
- Terminal-created session and external `show_details` edit: both arrived over the socket.
- WebSocket disabled: bootstrap plus initial activity load, an immediate combined fallback request, and one more after 10 seconds; **zero runtime errors**.

### Dismissible short notifications

In-page toasts expire after **2.5 seconds**, include an accessible close button, and remain capped at four visible entries. Inline command notices clear after **2.8 seconds** and reset their timer when replaced. Native operating-system browser notifications retain their existing behavior.

### Browser-only prompt and `html-live`

`core/WEB_PROMPT.md` is the new browser addendum. The production `ChatRunner` prepends it as a system history message for browser chat and agent turns only. Terminal prompt files and `ask_ai()`/`ask_agent()` contracts are unchanged.

It documents the actual Steel & Moss variables, light/dark values, small utility classes, and the exact `html-live` fence. Bootstrap is not advertised because it is not installed.

Python Mistune rendering recognizes only `html-live` and emits a sandboxed iframe figure through the existing Bleach boundary. Ordinary `html` remains a code block. The terminal's existing generic code renderer already produces the requested boxed `╭── html-live` presentation and was not changed.

Preview containment:

- opaque origin: no `allow-same-origin`, parent DOM, cookies, or local storage;
- no popups, top navigation, downloads, or Orion API access;
- per-page script nonces plus a second `default-src 'none'` preview CSP;
- `connect-src 'none'` and `form-action 'none'`;
- inline scripts/styles and data/blob images only; no CDN dependency;
- Steel & Moss variables synchronized from the parent without exposing session data;
- blocks over 64 KB remain source instead of executing.

A real Chromium preview executed its button and reported `origin: null`, no parent-document access, and no cookie access. Its actual `fetch('/api/health')` was denied. Ordinary HTML remained code, and a literal nonce placeholder in user content survived intact.

### Independent review loop for this update

| Round | Score | Result |
|---|---:|---|
| 1 | **88/100** | **NO SHIP** — requested a real network-denial probe and three targeted cleanups |
| 2 | **92/100** | **SHIP** — stopping condition met; no critical/high/medium issue remained |

Reports: `workspace/web_remote_live_uploads/review_round1.md` and `review_round2.md`. Both reviewers were read-only.

### Verification for this update

| Check | Result |
|---|---:|
| Existing web suite + new focused feature tests | **61 passed** |
| Web + session + speech adjacent tests | **94 passed** |
| Node utility tests | **4 passed** |
| Full project suite | **1,189 passed, 1 skipped, 9 unrelated pre-existing failures** |
| Python compile/import and JavaScript syntax | Passed |
| Healthy/fallback WebSocket browser behavior | Passed |
| Remote upload and sandbox execution/denial browser probes | Passed |

Evidence: `workspace/web_remote_live_uploads/browser_results.json`, `fallback_browser_result.json`, review reports, and pre-edit backups. The browser used a deterministic preview runner, not a live model. Remote-only routes were exercised with WSGI `REMOTE_ADDR=192.0.2.44`; no physical laptop test is claimed. `sloplint.mjs` was not installed, so the relevant anti-slop rules were checked through source and Chromium instead.

The nine full-suite failures are the same permission-context, model-tier evidence, and version/changelog expectations listed below. No new failure was introduced.


## Previous repair outcome

The browser remains a second face of the same Termux-AI system, using the shared JSON sessions, Python Markdown and inference paths, configuration, speech registry, display state, plugin/MCP managers, vision pipeline, and agent runner.

This repair restores `find_replace` throughout the real tool-dispatch path, adds persistent stopped-turn indicators, continuous new-conversation atom motion, scroll-direction header behavior, unsaved local drafts, and a unified same-device/remote attachment flow with image-model or Mirage “eye” routing.

A fresh independent product reviewer scored the repaired implementation **92/100 — SHIP**, meeting the user's stopping condition. The previous review scored **87/100 — NO SHIP**; all four of its required findings were repaired before the second review.

## Tool-registry repair

The user deliberately reintroduced `find_replace` in `core/tools.py`. The current source has one implementation, one schema, and one worker registration; it is not duplicated.

The missing reference was the main `_dispatch_tool` route in `core/llm_client.py`. It is now present with path, find, replacement, case sensitivity, and optional segment arguments, preserving the existing permission checks.

- `tests/test_tool_registry_audit.py` treats the tool as deliberately supported rather than removed.
- A positive dispatch test performs a real replacement.
- A fresh core-first subprocess import proves `llm_client.find_replace` resolves to the shared implementation rather than the `tools/` package or an unavailable symbol.
- The registry suite is **21 passed**, and the full suite no longer contains the three registry failures.
- `instructions/skills/INDEX.md` no longer incorrectly classifies `find_replace` as removed.

## Stopped turns

`web/server.py` now persists one `status` message, **“Stopped by user”**, when cancellation is requested. The marker is written immediately and is reused by subsequent cancellation events.

- The UI renders a circle-and-cross icon with the text “Stopped by user”.
- `web/sessions.py` exposes the public status in the shared JSON transcript but excludes it from provider history.
- Queued turns stop before inference.
- An already-running synchronous provider/tool call finishes at its next safe runner boundary; its late assistant reply is discarded.
- A saved reply is marked in `ACTIVE_RUNS`, so a later cancellation cannot create a false stopped marker.
- Aborted browser streams recover the canonical marker through activity/session synchronization.
- Tests cover both pre-inference cancellation and a provider that completes after Stop.

The cancellation remains cooperative; the current synchronous provider API does not provide a safe hard-abort token.

## Drafts, sidebar, atom, and header

### Unsaved drafts

Opening the page always lands on a new local draft with the sidebar closed. Existing sessions remain available in the library but are not automatically selected.

Clicking **New conversation** or changing draft mode creates no JSON record. The shared `logs/session_<id>.json` record is created for the first actual chat message or submitted slash-command exchange. The later command-transcript update supersedes the earlier ephemeral command display.

`POST /api/commands` remains available for global/draft API compatibility without a session ID. The browser uses the session-scoped command route so command exchanges can be rendered and retained as normal chat messages.

### Atom

The new-conversation shell-and-nucleus atom animates continuously while idle, not only during inference. Existing activity spinning remains intact. The later motion refinement removed the mobile hero/sidebar handoff; reduced-motion preferences disable animation.

### Header

The top header uses transform-only motion:

- scrolling down hides it above the conversation;
- scrolling up reveals it;
- near the top it remains visible.

Selection resets scroll/header state. There is no width, height, top, or left animation, and reduced-motion removes the transition.

## Unified attachment behavior

### Same device

The old **Add file references** text area and the web call to `termux-dialog` are gone.

The + button opens a real host-file picker with storage roots, folder navigation, file metadata, multi-select, and reference confirmation. It returns absolute host paths only. It does not upload, copy, or return file bytes.

This is deliberately a host-file browser, not a browser `File` object pretending to expose a path and not `termux-storage-get`, which would copy the document. Same-device reference endpoints are available only to loopback clients and restrict selection to configured host roots. Out-of-root paths and remote calls are rejected.

### Remote device

Remote browsers use the normal file input. Files are streamed to private host-temp storage under `data/tmp/uploads`, subject to `/uploadcap` (alias `/cap`), and the model receives the staged host reference.

Remote upload is rejected on loopback; same-device reference browsing/selection is rejected for non-loopback clients. Forwarded IP headers are ignored by default. A deployment behind a controlled reverse proxy can opt into Werkzeug `ProxyFix` with:

```bash
python -m web --host 0.0.0.0 --allow-remote --trust-proxy
```

`--trust-proxy` must only be used when that proxy strips and rewrites forwarding headers. The review notes that `trusted_hosts` is not separately wired into `ProxyFix`; this is residual opt-in deployment polish, not a default-path defect.

Unreferenced regular upload files older than **24 hours** are lazily reaped during activity checks and new uploads. Every temporary path referenced by a saved session is protected. Ordinary same-device references are never deleted. Removing a saved session retains the existing cleanup of its staged remote files.

### Images and the local eye

`web/attachments.py` converts image references to the existing `orion_image` marker while retaining path-based session history. `core/llm_client.py` accepts multimodal prompt content without changing the string return contract; only text parts feed memory lookup.

- Vision-capable models receive the image through the existing wire-time data-URI path.
- Text-only models receive Mirage's description through the existing local-eye sanitizer.
- Follow-up history preserves the same image marker rather than reducing the turn to path text.
- Ordinary non-image attachments retain their original text-only behavior.

Images above the existing **900,000-byte inline limit** are no longer silently dropped. The shared pipeline explicitly reports the size problem and uses Mirage when available. If Mirage cannot describe the image, the model receives a clear “image not sent” reason. Direct provider delivery above that limit is not claimed.

## Anti-slop and accessibility

The supplied `/data/data/com.termux/files/home/thing.txt` guidance was read and applied to the changed components:

- existing Steel & Moss tokens, no new literal palette outside token blocks;
- quiet uniform selection surfaces rather than heavy left rails;
- no gradients, decorative status dots, `transition: all`, `100vw`, or horizontal `hidden` overflow;
- instant keyboard focus styling and native dialog/button semantics;
- transform-only header/atom motion and reduced-motion fallbacks;
- mobile picker and composer remain within the viewport;
- stopped status has text and an icon rather than color alone.

No `sloplint.mjs` executable was present in the expected skill locations, so no fabricated lint result is reported. Static contract tests and real Chromium checks cover the applicable rules.

## Independent review loop

| Round | Score | Outcome |
|---|---:|---|
| 1 | **87/100** | **NO SHIP** — abandoned upload cleanup, proxy handling, oversized-image behavior, and fresh-import coverage required repair |
| 2 | **92/100** | **SHIP** — stopping condition met; only optional/residual polish remains |

Reports:

- `workspace/web_shared_attachments/review_round1.md`
- `workspace/web_shared_attachments/review_round2.md`

The second reviewer independently verified the four repairs and found every explicit requirement satisfied. It did not modify production files.

## Verification

| Check | Result |
|---|---:|
| `tests/test_web_interface.py` | **51 passed** |
| Web + registry + vision focused suites | **150 passed** |
| `tests/js/utils.test.mjs` | **4 passed** |
| Main Chromium interaction harness | **36/36 passed** |
| Browser console/runtime errors | **0** |
| Full project suite | **1,179 passed, 1 skipped, 9 pre-existing failures** |
| Python compile/import checks | Passed |
| JavaScript syntax checks | Passed |
| Patch whitespace checks | Passed |

The Chromium harness verifies:

- closed-sidebar unsaved landing and zero records for draft/global actions;
- draft mode without a session request;
- continuous idle atom transform changes and reduced-motion fallback;
- above-composer slash commands;
- same-device multi-select path references with no copies/uploads;
- exactly one session on first chat and none on New Chat alone;
- active spinners and background unread highlighting;
- stopped circle-cross status and late-reply suppression;
- timed toasts and notifications;
- both header scroll directions;
- stable speech selectors;
- mobile action anchoring, slash placement, and picker geometry;
- hero/sidebar atom geometry (the later motion refinement removes the handoff).

Evidence:

- `workspace/web_shared_attachments/browser_final.log`
- `workspace/web_shared_attachments/browser_results.json`
- `workspace/web_shared_attachments/full_suite_final.log`
- `workspace/web_shared_attachments/screenshots/`
- `workspace/web_shared_attachments/pre_edit/`
- `workspace/web_shared_attachments/browser_check.py`

## Historical full-suite failures

The earlier full-suite run recorded these nine failures outside the browser patch. Release preparation resolves items 6–9. The final 3.7.0 release run reports **1,240 passed, 1 skipped**, so none of the nine remains a current suite failure:

1. Autonomous confidential-file permission test calls `input()` under pytest capture.
2. Credential-redaction test expects an autonomous block but receives the simulated user's explicit denial.
3. Runtime-context snapshot expects `Autonomous mode is ON`; current text says `Autonomous semi mode is ON`.
4. Missing live tool-calling evidence for `google/gemini-4-hydrogen`.
5. Subagent ordering expects Gemini 3.8 Flash first; Gemini 4 Hydrogen is currently first.
6. Version-test expectations were stale. **Resolved in 3.7.0:** the entry point and test expectations now agree.
7. The latest changelog heading was stale. **Resolved in 3.7.0:** the new release heading matches the entry point.
8. Changelog lacked `## [Unreleased]`. **Resolved:** the next-release section is present.
9. Entry-point import expectation was stale. **Resolved in 3.7.0:** the subprocess check now expects **3.7.0**.

The three separate `find_replace` failures from the earlier run are fixed and are not hidden in this list.

## Remaining limitations

- Stop is cooperative; in-flight synchronous provider/tool work cannot be forcibly killed through the current API.
- Direct image inlining retains the existing 900,000-byte limit; larger images use the eye or an explicit warning.
- `--trust-proxy` is explicit deployment configuration, not automatic proxy detection; `trusted_hosts` is not separately wired into `ProxyFix`.
- Abandoned remote uploads are reaped lazily after 24 hours, not by a dedicated background scheduler.
- Physical sound was not independently heard in this headless environment. Existing audio asset completion/caching behavior was not changed by this patch.
- Browser inference and Mirage browser tests use deterministic fakes rather than paid/live provider calls.

Start or restart the interface with:

```bash
python -m web
```
