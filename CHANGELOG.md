# Changelog

All notable changes to Termux-AI will be documented in this file.

---
## [Unreleased]

### Fixed

- **Browser markdown no longer polluted by CSS utility classes** (`core/html_markdown.py`): utility-first framework classes (Tailwind/Bootstrap/UnoCSS — `p-4`, `max-w-3xl`, `mx-auto`, `text-red-500`, `flex`, `object-cover`, logical properties `ps-11`/`start-0`/`me-4`, `aspect-video`, and ~40 regex patterns in `_UTILITY_CLASS_PATTERNS`) are no longer rendered as bold "label:" junk; `_label_from_class()` skips them and a probe of react.dev comes out clean while semantic classes (`price`, `article-title`) still become labels.
- **Fallback scraper handles every action type** (`core/tools.py` `_web_scrape_fallback`): `scroll`, `press`, `select` and `evaluate` — previously lumped into a generic "Unknown action type" warning — now each get a specific ignored-in-fallback note; the no-op actions are handled before the page fetch so they no longer waste a request. The `find` action, accidentally deleted by the earlier edit, is restored (it lists clickable elements so a later click can be aimed by label or index), and the `'resp' in dir()` existence check became a proper `resp = None` initialization. Regression tests in `tests/test_browser_visibility.py` pin a note (or a listing) for every action type.
- **Navigation wait after browser actions is action-aware** (`core/tools.py` `_perform_actions`): the load wait now runs only after actions that can navigate — `click`, `press` (Enter submits forms), `select` (onchange handlers) and `evaluate` (arbitrary JS can set `location`) — so `input`, `scroll`, `find` and `wait` no longer pay a fixed `_wait_for_load` round trip, while the navigation races those four can trigger are still awaited.

### Added

- **Console, exception and network-error capture in the browser tools** (`core/tools.py`): both `browse_web` and the persistent `browser` tool now surface page errors instead of silently dropping them. At session start the CDP `Runtime` and `Log` domains are enabled (`Runtime.enable` + `Log.enable`), and events arriving between commands are captured into `session["cdp_events"]` — `console.warn`/`console.error`/`console.assert` output (objects serialized via preview properties or JSON), uncaught exceptions including async/promise rejections, and `Log.entryAdded` network failures (`net::ERR_*`, CORS, failed resource loads). `_drain_cdp_events()` collects anything still pending before extraction with a short `select()`-based wait, `_format_cdp_events()` deduplicates by signature and filters out regular `console.log` noise, and the result is appended to the tool output under a `--- console / network events ---` section in one-shot browse results, persistent-session reads, and action results alike.
- **Conversation auto-naming** (`core/tools.py`, `core/models.py`, `web/sessions.py`, `web/server.py`, `web/static/app.js`): after a conversation's first assistant reply, a background thread asks the cheap fast route stack (`NAMING_MODEL_SLOTS`, cheapest provider first: Groq → NVIDIA → Google → OpenRouter, each with its own timeout and token budget) for a short title; the suggestion is cleaned (quotes/`Title:` prefixes/backticks stripped, cut at a word boundary under 48 chars) and replaces the question-as-placeholder title. If no route answers, the question stays the title. A manual rename locks the title permanently — later suggestions never overwrite it (mode-only patches don't lock). The new name is broadcast to every device as a `title` turn event; in the browser the old title is backspaced away and the suggested one typed back in character by character, with a terminal-style caret in the topbar heading and the session rows, and the animation is skipped entirely under `prefers-reduced-motion`. Snapshots arriving mid-animation keep the old title so the final name never flashes over the letters, and a rename from anywhere else (manual, another device) cancels the animation.

### Tests

- **`tests/test_web_naming.py`** (16 tests): the suggestion helpers (cleanup, cheapest-first fallback rotation, unusable replies skipped, question-as-title default, no call without a question, the prompt carries both texts), the store's title lock (auto titling applies repeatedly, a manual rename locks, a mode-only patch doesn't), and the server flow (first reply names, later replies don't, the broadcast reaches the broker, a manual rename during the slow suggestion wins). No network access: `tests/conftest.py` now stubs `core.tools._decision_call_chat` for every test so no unit test can reach a real naming provider; `tests/test_decision_models.py` restores the real caller for its own request-shape assertions.

## [3.8.0] - 2026-12-30

### Added

- **Headless one-shot mode** (`core/headless.py`, `core/__main__.py`): `python core -p "prompt"` answers one prompt and exits; `--continue` keeps the active session, `--agent` runs one direct-agent turn, and piped stdin counts as a prompt. Exit codes 0/1/2/130. `TERMUX_AI_HEADLESS=1` makes the permission gate fail closed instead of blocking on an unanswerable y/n — the scriptable primitive cron, CI and shell pipelines build on.
- **AGENTS.md / CLAUDE.md pickup** (`core/project_instructions.py`, `core/llm_client.py`): when the agent works inside an external repository, an `AGENTS.md` or `CLAUDE.md` at that repo root is appended to the system prompt, matching Claude Code / OpenCode / Codex / Gemini CLI conventions.
- **`/undo`** (`core/edit_history.py`, `core/interface.py`, `web/commands.py`): every structured `write_file` / `find_replace` records the file's exact pre-edit bytes first; `/undo` restores the last edit, `/undo list` shows the ledger. Created files are tombstoned (undo removes them again), restores pass the permission gate, and the window rolls at 100 edits.
- **User-defined delegate profiles** (`core/delegate_profiles.py`): Markdown presets in `config/delegate_profiles/*.md` set the intelligence tier, tools and system prompt for `delegate_subtask`; explicit call arguments still win over the profile.
- **`/usage`** (`core/usage_ledger.py`): per-day token ledger by mode and model — measured where the provider reports usage, estimated for streamed turns — with `/usage today|7d|30d|all` reports.
- **Plan (read-only) permission mode** (`core/permissions.py`, `core/write_detect.py`, `/autonomous plan`): reads run, every mutation is refused — including shell redirects the command-word gate cannot see (`>`, `>>`, `tee`, `dd of=`).
- **MCP OAuth** (`core/mcp_oauth.py`, `/mcp oauth`): OAuth 2.0 authorization (authorization-code + PKCE, dynamic client registration where offered) for remote MCP http servers, with token refresh.
- **Lifecycle hooks** (`core/hooks.py`, `config/hooks.json`): user shell commands run around every tool call — `pre_tool_use` can veto (exit 2, stdout is the deny reason), `post_tool_use` observes the redacted result. Hooks get one JSON payload on stdin, time out fail-open, and a missing or malformed config means no hooks.
- **`/cron`** (`core/cron.py`): schedules headless one-shot runs through `termux-job-scheduler` — `/cron add <job-id> <minutes> <prompt>` (15-minute Android floor), `/cron list|remove|clear`. Prompts travel via their own file so nothing is shell-interpolated; output lands in `logs/cron/job_<id>.log`.
- **`/export`** (`core/session_export.py`): writes the active conversation to a Markdown file (default `workspace/exports/session_<ts>.md`); `/export sanitize` runs every message through the credential redactor first, and existing files are never overwritten.
- **`/sitemap.xml` in the web interface** (`web/server.py`): a sitemap at `/sitemap.xml` lists the public app pages (`/`, `/expand`, `/sessions`) as absolute URLs built from the request host, served as `application/xml`; it is readable without the browser access token so crawlers can fetch it, while every linked page keeps its normal token gate.
- **GitHub plugin** (`core/github_oauth.py`, `core/github_api.py`): a `github` plugin beside the Google plugins with three login paths — OAuth web flow (PKCE + loopback callback, with a paste-the-redirect fallback), device flow, or a stored fine-grained PAT (`github_store_pat`). Tools: `github_status`, `github_list_repos`, `github_clone`, `github_pull`, `github_push`, `github_api` (generic REST) plus the collaboration set — `github_issue_create`, `github_issue_list` (pull requests hidden unless `include_prs`), `github_comment` (issues and pull requests share one thread per number), `github_pr_create` (push the branch, then open the PR), `github_notifications` (list + mark read) and `github_discussion_create` (GraphQL — the REST API can only read discussions), with `github_graphql` as the generic escape hatch. Every push carries the configured `Co-authored-by` trailer (default `Orion <orion@users.noreply.github.com>`; an empty `co_author_email` disables it). The OAuth app ships with Termux-AI itself (client id/secret embedded in `core/github_oauth.py`, the same public-native-client model as the GitHub CLI), so a fresh install connects with zero registration; `config/github_oauth.json` (0600, gitignored) and `GITHUB_CLIENT_ID`/`GITHUB_CLIENT_SECRET` env vars override the built-in app, and the built-in secret is only ever paired with the built-in id. Tokens live in `data/github_tokens/` (0600) with silent refresh; stored secrets and all GitHub token shapes (`ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`, `github_pat_`) are registered with the credential redactor.

### Fixed

- **`test_real_plugin_activation_path` is green again** (`tests/test_plugin_runtime_integration.py`): the real-plugin activation test had been failing consistently (the spawned `node bot.js` gateway's websocket refused connections); it now passes in the current environment.
- **Capabilities skill no longer names a phantom tool** (`instructions/skills/core/capabilities/SKILL.md`): the HTTP row now routes through `shell` (`python3` + `requests`/`urllib` one-liners) or `browse_web` instead of the nonexistent `http_request`.

### Changed

- **Web launch flags are independent** (`web/server.py`): non-loopback binding no longer requires `--allow-remote` (the flag is accepted for compatibility and does nothing), `--host`, `--allow-remote`, `--trust-proxy`, `--token` and `--no-token` can each be passed or omitted separately, and `--token` / `--no-token` are mutually exclusive. `--no-token` runs with no browser access token even on a remote connection (terminal prints an unauthenticated warning); it also overrides `ORION_WEB_TOKEN`.
- **Live previews can load CDN and external resources** (`web/rendering.py`, `web/server.py`, `core/WEB_PROMPT.md`): the `html-live` sandbox now allows external scripts, stylesheets, fonts, and images over HTTPS — in both its own CSP and the page CSP that `srcdoc` inherits — while scripted fetch()/XHR, form submission, and the opaque-origin isolation stay blocked; the execution limit is raised from 64 KB to 128 KB, and `WEB_PROMPT.md` now tells the model CDN libraries are available and that the live preview can display topic-related images.

## [3.7.1] - 2026-12-25

## Added

- web now supports custom tokens with --token tag: python -m web --host 0.0.0.0 --allow-remote --token 1234abcd
- **/autonomous full**: removes all permission gate and gives the model raw access over the full device. Use responsibly.
- **/histcap** & **/spill**


### Fixed

- **`/changethreshold` now works in the terminal chat** (`core/interface.py`): the command previously had no terminal handler, so `/changethreshold agent 10` (or `chat`) fell through to the model as an unrecognized slash command. It now sets `agent_failure_threshold` / `chat_failure_threshold`, reports status, validates input, and persists to `config.json` — matching the browser command in `web/commands.py`.
- **`api.keys.template` is valid JSON again** (`config/api.keys.template`): a trailing comma broke fresh installs that load the credential template.
- **Personal-memory store is no longer policy-gated** (`core/confidential.py`, `core/permissions.py`): `memory/`, `memories.txt`, and `memory/user.md` are readable and writable by the agent; a credential pasted into a memory file is still caught by the content signal. `data/state.json`, `logs/chunks.jsonl`, and `api.keys` remain protected.
- Improved the web version of this repo. Added KaTeX.
 
### Changed

- **Failure-threshold guidance is per mode** (`instructions/coding.md`, `instructions/skills/core/coding/SKILL.md`): chat tolerates 2 consecutive identical API errors, the direct agent 10, matching the `/changethreshold` command.
- **README command table now documents `/changethreshold` and `/histcap`**, and the vision reference now points to the cloud Moondream pipeline instead of a local Mirage describer (`README.md`).
- **Image generation is via NVIDIA FLUX (free-only)** (`instructions/skills/core/capabilities/SKILL.md`), not Gemini.
- Added *moondream* ocr models instead of tiny local mirage model.
- **memory** is changed wholly. instead of having one text file, it gives the model a whole folder.
- Prompt is changed a little
- a little reshuffling in models.py because of current model unavailibility.
- the logo redesigned

### Removed

- **Deprecated Gemini 2.x model routes** (`core/models.py`, `core/llm_client.py`, `core/tools.py`): `gemini-2.5-flash`, `gemini-2.5-flash-lite`, `gemini-2.5-flash-image` and the half-finished `gemini-helium` registration are gone; decision/chat/image routing now points at current free models.
- **Legacy v3.6.0 root duplicates** (`interface.py`, `input_handler.py`, `app_config.py`) and the Mirage server (`core/mirage_server.py`) were removed from the repo root; December PDF-task artifacts were moved out of the root.
- **mirage** support

### Tests

- Regression coverage for `/changethreshold` includes invalid mode, non-numeric, zero/negative, trailing-garbage, one-mode status, and persistence across reload.

## [3.7.0] - 2026-12-09

### Added

- **A shared browser interface** (`web/`, `core/WEB_PROMPT.md`, `setup.sh`): `python -m web` serves a responsive Flask interface with native Web Components, streamed chat and direct-agent turns, shared terminal/browser JSON sessions, Python-sanitized Markdown, reasoning and working traces, speech, notifications, session management, and the existing plugin/MCP controls. There is no frontend build step or separate transcript database.
- **Change-driven browser updates** (`web/live.py`, `web/server.py`, `web/static/app.js`): one authenticated WebSocket per healthy page carries settings, activity, and session revisions, with server heartbeats and capped reconnect backoff. Recurring settings/activity HTTP polling and idle disconnects are gone; inference still streams over SSE.
- **Sandboxed live HTML previews** (`web/rendering.py`, `core/WEB_PROMPT.md`, `web/static/`): `html-live` fences render in an opaque, CSP-contained iframe with adaptive height and fullscreen. Ordinary HTML remains a code block, and the terminal keeps its existing boxed source rendering.
- **Unified host references and remote uploads** (`web/attachments.py`, `core/app_config.py`, `paths.py`): same-device users select root-confined absolute file references without copying bytes. Remote browsers stream files into private temporary storage under `/uploadcap` (alias `/cap`), with a 10 MiB per-file default, an upload-disabling zero setting, and lazy cleanup of unreferenced uploads after 24 hours. Images use the existing vision pipeline or Mirage, with an explicit oversized-image fallback instead of silent omission.
- **Isolated, concurrent todo lists** (`core/todo_store.py`, `core/tools.py`, `core/llm_client.py`, `paths.py`): `manage_todos` now returns a generated `list_id` required by every later action. Independent JSON files, cross-process locks, atomic completion, configurable `auto_delete`, and one-time legacy-list migration prevent concurrent sessions from overwriting a shared checklist.
- **Replay of the latest spoken reply** (`core/speech.py`, `core/interface.py`): `/speaklatest` replays the latest completely spoken response from an in-process RAM cache, including mixed cloud/Edge chunks, without synthesis or network access. A failed or incomplete utterance never replaces the previous complete cache.
- **On-demand `/speaklatest` synthesis** (`core/speech.py`, `core/tools.py`, `core/interface.py`): `/speaklatest` no longer requires `/speak` to be on, or the latest reply to have been spoken. When the RAM cache is empty or holds an older reply, the latest assistant reply is synthesized through the normal cloud/Edge rotation, played, and kept in RAM (so a later `/speaklatest` replays it without another request). The speech pipeline records the text behind the published cache, and the interface records every completed reply, to tell a fresh cache from a stale one.
- **A shared slash-command catalogue and persistent browser command exchanges** (`core/slash_commands.py`, `web/commands.py`, `core/input_handler.py`): completion, help, terminal, and browser discovery use the same command definitions. Successful session-scoped browser commands are saved as ordinary `display_only` user/assistant messages, rendered by Python Markdown but excluded from model history and reply-ready notifications.
- **The Ponytail skill family** (`instructions/skills/imported/`, `core/skill_registry.py`): `ponytail`, `ponytail-audit`, `ponytail-debt`, `ponytail-gain`, `ponytail-help`, and `ponytail-review` are registered for minimality-focused implementation and review workflows.

### Changed

- **The browser interaction layer was refined across desktop and mobile** (`web/static/`, `web/templates/`): a compact expanding composer, viewport-aware slash menu, native dialogs/popover, responsive drawers, timed dismissible toasts, accessible stopped states, and symmetric CSS motion now share explicit reduced-motion fallbacks.
- **Terminal and browser agent execution share the legacy runner** (`core/agent_auto.py`, `core/interface.py`, `web/commands.py`): `/agent auto` uses the existing production Supervisor → Worker → Critic path in both interfaces without a parallel agent implementation.
- **Chat, agent, sub-agent, and vision registries were refreshed** (`core/models.py`, `tests/fixtures/subagent_tool_calling.json`): model rotations and tier ordering match the current registry, while additional Google, NVIDIA, and OpenRouter vision routes are recognized by the multimodal request path.
- **The operating instructions were consolidated** (`core/PROMPT.md`, `instructions/`): conversation and direct-agent behavior, mandatory skill loading, evidence discipline, verification, and tool-efficiency rules are shorter and clearer. Imported skills remain available on demand rather than crowding every prompt.
- **Browser setup installs its real dependencies** (`setup.sh`, `README.md`): Flask, Flask-Sock, simple-websocket, Mistune, and Bleach join the Python packages installed by setup.

### Fixed

- **Saved sessions resume as readable chat** (`core/interface.py`, `tests/test_session_commands.py`): `/session resume <id>` no longer dumps the session JSON. It replays `YOU`/`AI` messages, mode-appropriate thinking labels, saved reasoning, working traces, tool calls, and outputs using the current expand/collapse preference. Legacy records without full messages fall back to readable summary/activity.
- **`find_replace` is supported throughout the real tool path** (`core/tools.py`, `core/llm_client.py`, `instructions/skills/INDEX.md`): its schema, main dispatcher, delegated-worker registry, documentation, positive dispatch test, and fresh-import regression test now agree.
- **Stopped browser turns leave an honest persistent status** (`web/server.py`, `web/sessions.py`): cancellation records “Stopped by user,” suppresses late assistant replies, excludes the status from provider history, and avoids duplicate or false stopped markers.
- **Speech and prompt cleanup is safer** (`core/speech.py`, `core/permissions.py`): Edge audio streams through the shared player without temporary media files, browser speech uses the same registry and fallback policy, and spoken permission alerts strip terminal styling and quote their dialog arguments.
- **Syntax-highlighted snippets preserve blank lines** (`core/renderer.py`): Pygments no longer adds or removes line boundaries that change line numbers and displayed source.
- **Multimodal turns keep memory lookup textual** (`core/llm_client.py`): image pixels stay out of memory queries, while saved working events retain ordered tool output without copying raw call arguments into display metadata.
- **The device file-reference wrapper is bounded and quieter** (`tools/wrapper_termux_filepicker.py`): picker calls have configurable timeouts, split multiline results correctly, support quiet browser use, and no longer rely on the unsupported `termux-open --pick` path.

### Security

- **Remote browser access is explicitly gated** (`web/server.py`, `web/live.py`, `web/attachments.py`): non-loopback binding requires `--allow-remote` and a random access token; WebSocket upgrades enforce authentication and same-origin checks; host-file references are loopback-only and root-confined; forwarded IPs are ignored unless `--trust-proxy` is explicitly enabled.
- **Live previews cannot become application sessions** (`web/rendering.py`): opaque origins, sandbox flags, per-page script nonces, restrictive CSP, disabled network/forms/top navigation, and a 64 KB execution limit keep preview code separate from Orion's DOM, storage, and API.
- **Inline-code permission analysis was tightened** (`core/permissions.py`): interpreter inspection handles confidential references inside inline code while avoiding false script classification for non-code files, preserving the confidential-file gate without broadening script execution assumptions.

### Documentation

- **The release documents match the shipped tree** (`README.md`, `PROJECT_STRUCTURE.md`, `CHANGELOG.md`, `web/REDESIGN_REPORT.md`): browser setup, attachment limits, new commands, session replay, task storage, new core/web modules, and the 3.7.0 version are documented. Historical browser verification entries now identify the version/changelog failures resolved by this release.

### Upgrade notes

- Run `bash setup.sh`, or install the new browser packages with `pip install flask flask-sock simple-websocket mistune bleach`, then start the interface with `python -m web`.
- Existing configuration files need no manual migration. `browser_upload_max_bytes` receives its 10 MiB default automatically; use `/uploadcap status` to inspect it or `/uploadcap 0` to disable remote uploads.
- Remote access remains opt-in: `python -m web --host 0.0.0.0 --allow-remote`. Use the printed token URL on a trusted network, preferably through an SSH tunnel.

### Tests

- Regression coverage now includes browser interfaces and live features, isolated todo storage and concurrency, readable session replay, latest-speech replay, output purity, voice commands, tool-registry integrity, permission handling, syntax highlighting, and version/changelog consistency.
- **Final release verification (2026-12-09):** the full suite reports **1,240 passed, 1 skipped**; the focused release/web/session/todo set reports **116 passed**, and all **5** browser utility tests pass. Compilation, imports, documentation consistency, and release-file whitespace checks also pass.

## [3.6.0] - 2026-12-04

### Added

- **Independent voice input and output controls** (`core/interface.py`, `core/input_handler.py`, `core/app_config.py`, `core/permissions.py`): the historical `tts_enabled` flag no longer controls the microphone and speaker as one indivisible mode.
  - **`/listen`** captures speech once and prefills the editable input buffer with the transcript; Enter sends it only after the user has had a chance to correct it. It needs no persistent config flag.
  - **`/autolisten true · false · toggle · status`** controls the automatic listen-transcribe-send loop under the new `autolisten` config key. Ctrl+C at the prompt disables only this loop.
  - **`/speak true · false · toggle · status`** controls spoken replies, permission requests and questions under the existing `tts_enabled` key. It works without a microphone, while speech input no longer requires a speaker stack.
  - The startup status row reports `autolisten` and `speak` separately. `start voice` and `stop voice` remain as compatibility switches that change both settings together.
- **Registry-driven cloud speech and an interactive voice picker** (`core/speech.py`, `core/models.py`, `core/interface.py`, `core/tools.py`): `/setvoice` selects a registered speech model, its voice and the `edge-tts` fallback voice; `/setvoice status` reports the saved selection. Provider endpoints, request options, voices, character limits and audio format are declarative registry entries rather than provider-specific branches in the playback loop. The initial registry contains HeyGen Voice 1 Turbo through OpenRouter, with per-key/model failure handling, raw PCM playback through `mpv`, remembered per-route voices and Edge as the final fallback. Selecting **edge-tts only** disables cloud speech requests.
- **A persistent direct-agent conversation mode** (`core/interface.py`, `core/llm_client.py`, `core/AGENT_PROMPT.md`, `paths.py`): `/agent` now enters direct agent chat, and `/agent <request>` enters it and handles the request immediately. Direct mode keeps its own history and loads a dedicated engineering addendum covering inspection, implementation, verification and deliverables. `/agent auto` retains the legacy Supervisor → Worker → Critic project runner; `/normal` and `/chat` return to ordinary conversation.
- **Terminal-friendly mathematics** (`core/renderer.py`): common inline and display LaTeX is rendered as readable Unicode, including fractions, roots, scripts, Greek letters, operators, matrices and nested expressions. Display math is centred and wrapped by terminal width without dropping content. Code spans and fenced code remain literal, while escaped dollars and currency are not mistaken for math.
- **Bounded work notes in compressed-context markers** (`core/context_compressor.py`): when old turns are archived, the marker now retains a deterministic, size-capped summary of the original prompt, captured reasoning, latest progress note, tools and paths used, and the newest tool-result tail. The complete raw segment remains available through `retrieve_archive`; the notes provide continuity without requiring every archive to be read back immediately.

### Changed

- **The decision chain uses native typed answers end to end where available** (`core/models.py`, `core/tools.py`): `perplexity/pplx-decider-v1.3:free` is now the primary route and answers **noul, choice and score** questions natively. Respan remains a noul-only fallback, followed by the full-contract pplx-decider-flash model and the NVIDIA/Gemini chat routes. Choices and scales therefore retain the decision model's own distributions instead of unnecessarily going through chat emulation; if no typed model answers, a scale can still be derived from cumulative noul questions. This corrects the earlier provisional note that incorrectly classified pplx-decider as noul-only.
- **Chat, agent and sub-agent model routing was refreshed and simplified** (`core/models.py`, `core/llm_client.py`): provider-native reasoning parameters now come from one helper, with `high` as the effort floor across ordinary chat, direct agents and delegated workers. A reasoning run that exhausts its budget falls back to another route instead of retrying the same route at weaker effort or entering an endless continuation loop. The editable sub-agent registry produces the intelligence tiers from one source of truth, with explicit high → medium → low fallback ladders.
- **The model-facing tool catalogue is smaller** (`core/tools.py`, `core/llm_client.py`, `instructions/skills/INDEX.md`): eight redundant file/system tools — `find_replace`, `search_in_files`, `search_files`, `list_directory`, `rename_file`, `delete_file`, `get_uptime` and `get_hostname` — were removed from the schemas and dispatch registries. Their documented shell equivalents remain available through `shell`, reducing prompt size without adding a parallel file API.
- **Configuration defaults have one canonical definition** (`core/app_config.py`, `core/interface.py`, `core/tools.py`, `core/permissions.py`): interface, permission and sleep-mode consumers share the same defaults, including notification and voice settings. Missing keys are filled when an existing config is loaded, so the new speech and auto-listen settings do not require a manual migration.
- **The README is a usage guide again** (`README.md`, `CHANGELOG.md`): requirements, setup, commands, voice, plugins, notifications, configuration and API keys stay up front; long design narratives and historical walkthroughs remain in the changelog appendix, and `PROJECT_STRUCTURE.md` remains the canonical module map.

### Fixed

- **Long speech continues from a natural boundary instead of stopping or repeating** (`core/speech.py`, `core/tools.py`): spoken text is divided into ordered chunks within the smallest configured route limit, preferring paragraph and sentence endings, then whitespace, with a lossless hard split only when nothing natural fits. Every chunk receives a fresh cloud-model rotation. If a later chunk needs Edge, only that unplayed chunk is sent there; audio already played is never replayed. The same bounded path is used in Edge-only mode.
- **PCM playback no longer dies at a flat 30-second timeout** (`core/speech.py`): the watchdog is calculated from the audio's sample rate, channels, encoding and byte length, with a safety margin. Container-compressed audio uses a separate generous watchdog and `mpv` performs format detection.
- **`/speak` alone no longer greets the user at startup** (`core/interface.py`): the automatic greeting requires **both** `autolisten` and `tts_enabled`. Enabling spoken output still reads replies, permission requests and questions, but opening the app no longer produces an unsolicited greeting unless hands-free voice mode is active.
- **A surviving grandchild cannot wedge shell cleanup** (`core/shell_runner.py`, `core/tools.py`, `tools/wrapper_termux_battery_status.py`, `tools/wrapper_termux_wifi_scaninfo.py`): stdout/stderr streams are closed only after their reader threads finish, avoiding an uninterruptible buffered-reader lock wait. Termux diagnostic commands run in isolated process sessions, kill the whole process group on timeout and stop descendants from retaining caller pipes.
- **Startup work happens at runtime, not import time** (`core/interface.py`, `core/__main__.py`): the environment diagnosis starts inside `chat_loop()` and overlaps the startup UI, rather than running as an import side effect. Entry-point path ordering also prefers the real `core.interface` implementation over stale root-level shadow modules.
- **WhatsApp gateway restarts no longer spam expected send failures** (`core/whatsapp_manager.py`): HTTP send errors while the gateway is unavailable are printed only in debug mode. The send still reports failure to its caller.
- **Terminal rendering handles hostile and malformed input more safely** (`core/renderer.py`): untrusted control characters cannot move the cursor, ring the bell, change the title or forge internal stash tokens. Nested links, unmatched delimiters, deeply nested LaTeX and many inline spans degrade to readable text rather than leaking placeholders or failing recursively.

### Removed

- **Ollama is no longer an active inference provider** (`core/models.py`, `core/llm_client.py`): the Ollama Cloud and Ollama-local provider entries, model routes and environment-key mappings were removed from the active runtime. The README and provider examples now list the supported Google, OpenRouter, Groq and NVIDIA routes.

### Security

- **Secret-name matching avoids pathological regex backtracking** (`core/confidential.py`): the credential-prefix pattern now uses explicit identifier segments, preserving matching while preventing crafted names from causing catastrophic regex behaviour.

### Documentation

- **The 3.6.0 documentation matches the implemented interface** (`README.md`, `CHANGELOG.md`): direct agent commands, all three voice controls, `/setvoice`, speech dependencies and config keys, startup-greeting behaviour, long-reply continuation, supported providers, native decision models, math rendering and context work notes are documented. Ollama was removed from the active-provider examples, and the MCP command list now includes `connect` and `disconnect`.

### Upgrade notes

- **Existing configs need no manual key migration.** Missing speech and `autolisten` keys receive defaults automatically. Run `/setvoice` once to choose a preferred model and voices, or select **edge-tts only** to prevent cloud speech requests.
- **To retain the old hands-free startup behaviour, enable both voice flags**: `/autolisten true` and `/speak true`. An existing config with only `tts_enabled: true` will still speak responses and prompts, but will neither run the microphone loop nor play the startup greeting.
- **Ollama users need another configured provider.** Existing Ollama entries in a local key file are harmless but are not used by the active runtime; configure Google, OpenRouter, Groq or NVIDIA instead.

### Tests

- **Regression coverage tracks the changed surfaces**: voice chunking/provider rotation/playback timing and command behaviour (`tests/test_speech.py`, `tests/test_voice_commands.py`), math and renderer safety (`tests/test_renderer_math.py`), session isolation and subprocess cleanup (`tests/test_session_isolation.py`, `tests/test_shell_runner.py`), context work notes, reasoning parameters, runtime prompt loading and the reduced tool registry.

## [3.5.0] - 2026-11-24

### Added

- **Mirage eyes — a language-only model can now see** (`core/llm_client.py`, `core/mirage_server.py`, `paths.py`, `data/models/mirage/`): when the serving model cannot take images, the picture is described on-device by **Mirage** (the 21.6 MB vision-to-text model, SHA256-pinned at `data/models/mirage/mirage.cact`) and the description travels into the prompt as text instead of the old "[N image(s) omitted]" note. The pip wheel stays as the desktop path; on Termux, where the Cactus engine has no Bionic build, `core/mirage_server.py` runs the official Cactus 4.1.4 **wasm engine under Node** behind a persistent bridge and serves a real **OpenAI-compatible endpoint** on loopback (`/v1/chat/completions` with streaming, `/v1/models`, `/health`), so the SDK path is the same on every platform. The describer is lazy-loaded, failure-cached, and capped (4,000 chars); an explicit screenshot no longer swaps the conversation to a vision-capable model while Mirage is available — the language-only model the user chose keeps the turn and sees through Mirage. Covered by `tests/test_vision_and_browser.py` (endpoint tests included) with a faked describer — no network, no package needed.
- **An MCP client — Orion now speaks the Model Context Protocol** (`core/mcp_client.py`, `core/llm_client.py`, `core/tools.py`, `core/interface.py`, `paths.py`): MCP servers plug into the tool library without one line of them landing in `core/`. The client speaks the 2025-06-18 protocol revision over both standard transports — **stdio** (the server is a subprocess; newline-delimited JSON-RPC, a reader thread that matches responses by id, notifications parked, server-initiated requests declined with method-not-found so nothing deadlocks) and **Streamable HTTP** (JSON-RPC POSTed to one endpoint, answered as JSON or SSE, the `Mcp-Session-Id` and `MCP-Protocol-Version` headers echoed back). Lifecycle is the spec's: `initialize` → `notifications/initialized` → `tools/list` / `tools/call` / `ping`. Servers are defined in `config.json` under `"mcp_servers"` (`transport`, `command`+`args`+`env`+`cwd` for stdio, `url`+`headers` for http, `enabled`, `timeout`), and every tool a server exposes appears in the model's tool list automatically as `mcp__<server>__<tool>` — schemas are rebuilt from the server's own `tools/list`, cached for five minutes, invalidated on `notifications/tools/list_changed`, and a server that will not start is **cached as failed for a minute** so one broken install costs one attempt, not the whole catalogue. Tool results are normalized for the model (text blocks joined, `structuredContent` used when no text, image blocks described rather than inlined, `isError` flagged). Management: the `/mcp list|status|tools|add|remove|enable|disable|connect|disconnect|refresh` commands for the user, and a `manage_mcp` tool for the model (excluded from delegated workers, like `manage_plugin`, because connecting a server changes shared configuration). Delegated workers *can* be granted MCP tools — `_select_sub_tools` resolves their names against the live manager and rides the schemas along, and the worker's dispatch runs them through the same manager. A call during a server outage reports the outage ("[MCP ERROR] server 'dead': server exited during initialize") instead of disguising itself as an unknown tool. Transport errors and server stderr land in `logs/mcp.log`. Covered by `tests/test_mcp_client.py` (62 tests) against a real fixture server over subprocess and a threaded HTTP server — framing, handshake, session ids, SSE parsing, timeouts, a chatty-stdout server, a crashing server and a server that makes requests of its client are all exercised on the wire, not mocked.
- **`/autonomous semi` — the middle autonomy level that asks instead of refusing** (`core/permissions.py`, `core/interface.py`): full autonomy refused everything credential-shaped outright, because "nobody is at the keyboard to answer" — but the person who *chose* autonomous mode is often exactly that person. The `autonomous` config key now takes `"semi"` (booleans keep their old meaning, so old configs need no migration): routine shell commands and file writes are still auto-approved, and **a confidential file, a credential reference or a script that reads a secret now stops and asks the user**, exactly like the interactive gate — via a shared `_credential_requests()` builder, so a semi approval asks about precisely what the interactive gate would have asked about, no more, no less. `/autonomous semi` (aliases `half`, `ask`) selects it, `/autonomous status` names the level, `/autonomous toggle` cycles off → semi → full → off, and the prompt's permission line describes all three states. Unknown words in the config value resolve to **off** (a typo must not hand out autonomy silently), and the `workspace/.tmp/disable_autonomous` override flag still wins over everything. Covered by `tests/test_autonomous_modes.py` (24 tests): level detection, the snapshot text, and every gate entry point (`validate_command`, `request_file_permission`, `request_content_permission`) pinned level by level.

### Fixed

- **A dead model was burning the agent rotation** (`core/models.py`): `deepseek-ai/deepseek-v4.1-flash` — re-added to the agent rotation by an earlier session — reached **end of life on NVIDIA on 2026-11-16** and answers HTTP 410 Gone. Every pass that reached it burned ten attempts per key (~40 s of dead time) before rotating on, and the error log shows it failing all day. Removed; the rotation preamble now records the EOL.
- **The registry drift became a live suite failure** (`core/models.py`, `tests/test_subagent_tiers.py`, `tests/fixtures/subagent_tool_calling.json`): 11 tests had been red since the model edits — the guards (*free-only*, *tool-calling only*, *every agent model reachable through a tier*, the budget invariants) all rejected the unverified additions. Repaired against live probes on 2026-11-23: `gemini-4-hydrogen` is free-tier served (the Google branch of `is_free_route()` now knows the Hydrogen family) and serves the chat rotation, but it sat at 503 "high demand" all day so **no tool-call probe was possible — it stays out of the sub-agent tier** until the gate's evidence exists; `baidu/ernie-5.5-flash-preview:free` answered and emitted a real tool call through the delegate's own request builder, so it keeps its tier seat **with the standard 32768-token OpenRouter output ceiling** (it was registered budgetless, which broke the balance-refusal halving); `moonshotai/kimi-k3.1-pro` is back in NVIDIA's catalogue after answering 404 on 2026-11-06, emitted a real tool call (142 s first token), and joins the high tier near the end with the other slow routes. A duplicated `gemini-flash-latest` chat slot was dropped, and the disabled Ollama Cloud routes are gone from all six registries instead of lingering as commented-out blocks — the free-plan set is an honest empty `frozenset()` with the re-verification rule stated. Suite: **1020 passed, 2 skipped, 0 failed**.
- **The docs describe the shipped tree** (`PROJECT_STRUCTURE.md`, `CHANGELOG.md`): the deleted `orchestration/orchestrator.py` was still listed, `core/mirage_server.py` was missing, and the Mirage feature had no changelog entry.

---

## [3.4.0] - 2026-11-08

### Added

- **The permission gate now recognises confidential files, not just `api.keys`** (`core/confidential.py`, `core/permissions.py`, `core/tools.py`, `core/PROMPT.md`, `instructions/skills/core/security_and_privacy/SKILL.md`): the gate knew exactly two filenames — `api.keys` and the Google OAuth files — so a private key called `id_rsa`, a `.env`, a `credentials.json` or a token pasted into a notes file could be read without a question, and a read tool result goes straight into the model's context. A new classifier (`core/confidential.py`) decides from **two independent signals**: the **name** (`api.keys`, `credentials.json`, `.env`, `id_rsa`, `secrets.yaml`, anything inside `.ssh/`, a directory called `keys/`) and the **content** (a PEM private-key block, a provider token format, a JWT, an `Authorization: Bearer` header, a secret-shaped name bound to a real-looking value, a file that is mostly high-entropy blobs). The content signal is deliberately **not** a keyword search for "secret" or "key" — half the repository talks about credentials, and a keyword search would gate the very documents that explain the gate; what is detected is the *shape* of a credential, not the words around it. Templates (`api.keys.template`, `.env.example`), documentation examples (`--password=secret123` in a manual) and placeholders (`your-api-key-here`, `os.getenv(...)`, `AIza...`) are not credentials, and a file that calls itself *public* is not either.
  The behaviour: the gate **asks** before reading a confidential file and says *why* (which signal fired, and where) — **in every mode**; in autonomous mode there is nobody at the keyboard to answer, so the read is **refused** instead, because a gate that waits for an answer that cannot come would hang a background worker. A *write* is judged by the file's name only: overwriting a scratch file that happens to hold an old key is not a leak. Uploads and shares (`upload_drive_file`, the Android share sheet) go through the same gate, so a credential cannot leave the device unnoticed, and `search_in_files` and `index_files` **skip** confidential files rather than grepping them (the count is reported, so nothing is silently missing). The classifier sees the content in-process and never returns the matched value — a finding is a label and a line number, never the secret. Verdicts are cached by `(path, size, mtime)` so the gate stays cheap.
- **Oversized tool results are spilled to disk** (`core/spill.py`, `core/llm_client.py`, `paths.py`): a tool result that is too big for the context window — `browse_web` at up to 50,000 characters, an unbounded `shell` command, a thousand-file Drive listing — is written to `data/spill/<session>/` and the model receives **the head, the tail and a path** instead. The rest is not lost: `read_file(path=…)` and `search_in_files(path=…, query=…)` reach it, and the `[SPILLED]` notice names both. Two rules make it safe: **a read of a spill file is never spilled again** (otherwise the model would follow a pointer to another pointer and never see what it asked for — the exemption is decided from the call's arguments, because the content of a spill file is arbitrary text and cannot be recognised by looking at it), and **a failed write leaves the original result inline** (the spill is an optimisation; it must never turn a working tool call into a lost one). Spill files are private (`0700` directory, `0600` files, `O_CREAT|O_EXCL`), session-scoped, and pruned after a week; the threshold is tunable in `config.json` (`spill_trigger_tokens`, `spill_enabled`).

- **A `skill` tool, and a prompt that lists only the core skills** (`core/skill_registry.py`, `core/tools.py`, `core/llm_client.py`, `core/PROMPT.md`, `instructions/skills/INDEX.md`): the skill manuals are loaded on demand through `skill(name)` — the body it returns **is** the manual, read from disk on every call, so an edited `SKILL.md` is visible on the next call instead of the next restart. The prompt now carries the **fifteen core skills** (name and one line each) instead of a routing ritual that cost a file read per task, and the imported domain skills are one `skill("")` call away. A delegated worker gets the same tool and the same catalogue. The **imported set was pruned from 32 to 9** — the document formats (`docx`, `pdf`, `pdf-reading`, `xlsx`, `pptx`), `frontend-design`, `doc-coauthoring`, `internal-comms` and `skill-creator`. The other twenty-three described procedures this runtime cannot carry out (p5.js art, claude.ai artifacts, Anthropic brand work, Benepass/Brex expense flows, files arriving at `/mnt/uploads`), and every one of them was a candidate the model had to guess between. **Their files stay on disk** — nothing was deleted; a skill that becomes relevant again only has to be added back to `REGISTERED_IMPORTED_SKILLS`.

- **A model-visible permission line** (`core/permissions.py`, `core/tools.py`): the runtime context block at the top of every request says whether the permission gate is asking for approval — "Autonomous mode is OFF — shell commands outside the workspace, writes to core/ or Termux-STT/, confidential files (credentials, keys, tokens, personal memory) and other side effects ask the user first" — instead of the model discovering it by hitting `[PERMISSION DENIED]` and burning a turn. It is rebuilt for every request, so a `/autonomous on|off` toggle takes effect on the next turn.

- **`find_replace` is syntax-highlighted as well** (`core/llm_client.py`, `core/tools.py`): the two patterns of a replacement are code of the file they belong to, so they are now coloured with that file's lexer — and the tool reports **which lines it changed** (`Successfully replaced 2 occurrences in core/demo.py (at lines 5, 10).`), so the runtime can show those lines back in the file's own colours. An edit therefore ends with the changed code on the screen instead of a sentence about code. The substitution itself is unchanged: the case-sensitive path stays literal and the case-insensitive path keeps `re.sub`'s template expansion (`match.expand`), so a replacement string containing `\1` behaves exactly as it did before.

- **A free decision chain, and the wake check that uses it** (`core/models.py`, `core/tools.py`, `core/llm_client.py`, `core/PROMPT.md`, `instructions/`): Orion can now decide small questions instead of guessing, and the wake word is checked before it wakes anybody up. A **decision model** is not a chat model — it answers one structured question (yes/no, with a calibrated probability) instead of writing prose — and the chain lives in its own registry, `core.models.DECISION_MODEL_SLOTS`, separate from the chat and agent rotations:
  - **`is_wake_relevant(text)`** (`core/tools.py`) is called from `sleep_mode()` once the wake word is heard.  It answers "should Orion wake up and respond to this utterance?" and **fails closed** — when every route fails, Orion keeps sleeping, which is the safe reading of "I said the name but did not mean you".
  - **`make_decision(question, options?, scale?, context?, criteria?)`** is the agent-facing tool: it returns `{answer, why, model, confidence}` for a yes/no question, a pick from a set of options, or a position on an ordered scale, and it is available to delegated workers as well.  A scale question also returns the full `probabilities` distribution and the `score`.

  The chain is **OpenRouter `respan/span-01-lite:free` on the Decisions API → NVIDIA `nvidia/nemotron-3.5-bolt-e4b` → Google `gemini-2.5-flash`**.  The first route is the only free decision model that exists: it is zero-priced (the API answers `usage.cost = 0`), answers in about a second, and returns a probability in [0, 1].  **There is no NVIDIA decision model** — `/v1/decisions`, `/v1/alpha/decisions` and `/v1/decision` all answer HTTP 404, and NVIDIA's free catalogue serves chat and text models only; the NVIDIA route above is a fast text model doing the *choice* questions, because Respan answers yes/no questions only.

  Three contracts were read off the live services rather than the documentation, and each one is enforced in the code: OpenRouter **refuses decision models on `/chat/completions`** ("is a decisions model and cannot be used with the chat/completions endpoint"), so the Decisions API has its own caller; Respan accepts **noul** questions only, with `instructions` as a plain string and `criteria` as an object of plain strings keyed `true`/`false`, and answers a `choice` or `score` question with HTTP 400; and OpenRouter's free allowance is **50 requests/day per key**, so an exhausted key (429) and a dead key (401) are both rotated around instead of being retried forever.  The chain also learned two things about the fallback: Gemini's OpenAI-compatible endpoint rejects NVIDIA's `enable_thinking` switch with HTTP 400 ("Unknown name chat_template_kwargs"), and it returns no content at all when the token budget is below 64 — the two routes are not interchangeable, so the switch is sent only where it belongs and the budget has a floor.

- **The full documented question contract is now spoken by the chain** (`core/tools.py`, `core/models.py`): OpenRouter's Decisions API documents three question types — `noul`, `choice` and `score` — and a request may carry several questions at once.  The caller was generalised to that contract (`_decision_call_questions()` sends any number of questions in one request; the free model answers them in one call, which counts as one request against the daily allowance).  Measured live on 2026-11-06: **Respan answers noul questions only**, for the free model *and* for the paid `respan/span-01` — the limit belongs to the model family, not to the free tier.  The API itself does implement the typed contract (`typesafe/jev-1.13` answered a choice question and a score question, each with a full distribution), but that model is **paid** (`usage.cost = 1.29e-05`) and its `:free` alias answers HTTP 404, so the free-only rule keeps it out of the registry; it is recorded in `core.models.PAID_TYPED_DECISION_MODELS` so nobody re-adds it by accident, and the native typed path is written and tested so it starts working the moment a free typed model appears.
- **A scale question is derived from cumulative yes/no questions** (`core/tools.py`): with a noul-only model, an ordered scale is served by asking "is the level at least k?" for every level and differencing the answers (`P(0)=1−P(≥1)`, `P(k)=P(≥k)−P(≥k+1)`), all of them in **one request**.  The result is reported as a distribution rather than one confident label, because the extremes land cleanly while the middle bands are fuzzy (4/6 on a hand-labelled set, both misses mid-level).
- **The decision model is not asked to choose** (`core/tools.py`): a choice question still travels over the chat routes, and that is now a measured decision rather than an assumption.  Asking the free model one noul question per option picked the wrong option in 1 of 3 cases, and using it to verify the chat route's pick rated a wrong pick at **P=0.92** — so its opinion on a choice question is not trustworthy, and the tool reports no confidence it did not measure.

- **`make_decision` is dispatchable and tested** (`tests/test_decision_models.py`): 25 tests drive the request shapes (including the multi-question request and the documented `choice`/`score` payloads), the Gemini-specific rules, the derived scale, the fail-closed wake check, the free-only gate and the dispatch route, so a malformed decision request fails in the suite instead of in the background of a sleeping assistant.

### Changed

- **The loop guard counts the same call, not the same text** (`core/tool_pipeline.py`, `core/llm_client.py`): the failure signature was built from the raw argument string, so `{"a":1,"b":2}` and `{"b":2,"a":1}` were two different calls and the guard never saw the repetition it exists to catch; the signature is now the canonical JSON of the arguments (`sort_keys=True`). The error check moved out of the tool loop into one tested helper (`looks_like_error()`), where the known markers live — the old inline sniffing was strict about position and stays strict, but a route can now also report a failure explicitly with a `ToolError` instead of a magic prefix. What did **not** change is the point of the guard: only *failures* are counted. A successful call repeated three times is often exactly right — re-running the tests, checking `git status` again — and nagging about it would be noise, so there are no success-repeat nudges.

- **The tool viewer shows the colour without the markdown renderer's gutter box** (`core/renderer.py`, `core/llm_client.py`, `core/permissions.py`): the `╭── lang ───` / `│` / `╰──` frame was borrowed from the markdown renderer, where a fenced code block is a self-contained object and the frame says where it begins and ends. Inside the running transcript it repeated itself on **every** call — a box around every command, every file listing and every permission request — and it hid the very indentation the highlighter is there to show. The frame stays exactly where it belongs (`renderer.render_code_snippet` / `render_code_block_lines`, used by the markdown renderer); the tool viewer gets a new `renderer.render_tool_code()`, which is the colour and nothing else. The permission prompt lost its box for the same reason. The markdown path is untouched: a fenced code block still renders as `╭── python ──` … `╰──`.

- **Mistral Large 4 joined the agent and sub-agent slots** (`core/models.py`): `mistralai/mistral-large-4-1t-a52b` — 1T total / 52B active MoE — is registered in `AGENT_MODEL_SLOTS` and in the "high" sub-agent tier.  It was verified live on NVIDIA's free endpoint: it answers, and it emits a real tool call.  It reasons unconditionally, so `reasoning_content` arrives before `content` and a small token budget returns no content at all.

### Removed

- **The Poolside Laguna models are gone** (`core/models.py`): `poolside/laguna-s-2.1:free` and `poolside/laguna-xs-2.1` answered HTTP 404 ("no provider serves this model anymore") and were burning a rotation slot on every request that reached them.  They were removed from the chat rotation, the agent rotation, the sub-agent tiers and the tool-calling gate.

### Documentation

- **The tool-call display in the README shows what the terminal actually prints** (`README.md`): the examples were still drawn with the gutter box (`╭── bash ──` … `╰──`), which the markdown renderer uses but the tool viewer no longer does — and the `find_replace` example now shows the coloured patterns and the changed lines the tool reports.

- **The decision-model manuals now describe the chain that exists** (`core/PROMPT.md`, `instructions/reasoning.md`, `instructions/coding.md`, `instructions/decision_making.md` and the three mirrored core skills): the chain, the request shapes, the three documented question types and what the free model actually implements for each of them, the per-key free allowance, the Gemini-specific rules and the meaning of `confidence` (the confidence that was actually measured — the model's own probability, the derived distribution's peak, or the number the route stated; `0.0` means *not measured*, never a fabricated number).

### Fixed

- **The test suite was red on a fresh clone** (`tests/conftest.py`, `tests/test_expand_display.py`, `tests/test_syntax_highlight.py`): the expanded/collapsed display preference lives in the user's `config/config.json`, and `display_state.is_expanded()` re-reads that file on **every** call. The tests that needed the expanded view set an in-memory flag and expected it to stick — but the file overwrote it the moment it was read, so those tests silently ran against the *collapsed* view. They passed on the maintainer's device (whose `config.json` said `show_details: true`) and failed for anyone else: `setup.sh` writes `show_details: false`, so **a new clone failed three tests** (`test_a_refused_plugin_tool_call_is_shown`, `test_an_unknown_tool_call_shows_its_arguments`, `test_a_real_read_call_is_highlighted`). The tests now pin the *reader* — a shared `display_expanded` / `display_collapsed` fixture in `conftest.py` — instead of the flag, so the suite is green on a fresh clone, on a configured device, and in any order. The runtime itself was not at fault: reading the preference from the file on every call is deliberate, so that a change made by another writer is picked up.

### Tests

- **`tests/test_confidential.py`** (shipped in-repo, 65 tests): covers the name signal (credential spellings caught, `monkey.py` / `keyword.txt` / `api.py` / `tokenizer.json` left alone, templates and `*.pub` exempt, a `.ssh/` directory making its contents confidential), the content signal (a provider key, a Google API key, a PEM block, a JWT and a secret-shaped assignment caught under a harmless name; placeholders, documentation examples, a single hash in a lock file and **the repository's own source files** not caught), the promise that a finding never carries the matched value, and the gate itself (a confidential read asks and can be refused or approved, stays gated in autonomous mode, is **refused rather than asked** in autonomous mode, a write over a credential asks, a template and an ordinary file stay readable, `search_in_files` skips and reports confidential files, `index_files` leaves them out of the index, and a credential is not uploaded to Drive). The classifier was calibrated against the real repository: of 2,764 files, the only hits outside the browser profiles are the two `api.keys` files, the three Google token files, a pasted OAuth secret in `data/cli_history`, two scratch files that really do hold a Google and an NVIDIA key, and the three files the security policy protects.

## [3.3.1] - 2026-11-05

### Added

- **The code the runtime shows is syntax-highlighted** (`core/renderer.py`, `core/llm_client.py`, `core/permissions.py`, `setup.sh`): the markdown renderer already coloured fenced code blocks with Pygments, but the code the runtime runs in front of the user did not — a shell command, the content a write puts on disk and the source a read brings back were all plain text, and so was the command the permission gate asked about. The same highlighter is used now, and a snippet is drawn in the same gutter box a fenced code block gets. **The language follows the file**: a file's contents are highlighted with the lexer of *that file's* extension (`.py` → python, `.js` → javascript, `.json` → json, …; `Makefile`, `Dockerfile` and `.bashrc` are recognised by name), while a shell command and the permission prompt are always highlighted as **bash**. Two details are deliberate: the `12| ` line numbers `read_file` prefixes its output with are stripped before the code reaches the lexer and put back afterwards — fed to it, every line would start at column 0 and the indentation of the file would be lost — and a highlighted snippet is never wrapped in the dim tool colour, because the dim attribute would dull the very colours the highlighter produced. The collapsed view stays a preview: the first three lines of the command, colourised in place, without the box. `setup.sh` installs `pygments` with the rest of the packages; without it the renderer falls back to plain text (17 tests in `tests/test_syntax_highlight.py`).

### Fixed

- **A test script was sitting inside the shipped package** (`core/session_memory/test_session_memory.py`, `tests/test_session_memory.py`, `pytest.ini`): the file was committed into `core/session_memory/` by accident, and it was a script rather than a test — it imported `workspace.session_memory`, a path that **does not exist in a fresh clone**, hard-coded this device's absolute home directory, and wrote to the real `workspace/session_draft.json` every time it ran. It also broke collection for a bare `pytest` at the repository root, because the duplicate basename made pytest stop with *"import file mismatch"*. The module it exercised is real and worth testing, so the coverage was **ported, not dropped**: `tests/test_session_memory.py` (11 tests) drives the draft, the finalize → resume → delete round trip, the integration hooks and the `/session new` archiving path, with the draft and the saved sessions redirected into `tmp_path` so the real workspace is never touched. The stale script is gone, the two `workspace.session_memory` references left in the module point at `core.session_memory` now, and a new `pytest.ini` points a bare `pytest` at `tests/` so it cannot wander into the git-ignored `workspace/` scratch area again.
- **A duplicated section in `CONTRIBUTING.md`**: the whole *"Running the Tests"* block had been pasted in twice, verbatim — the docs pass that added it added it twice. One copy remains, together with a note that a bare `pytest` at the root now runs the same suite.
- **The changelog's own title was stranded in the middle of the file** (`CHANGELOG.md`): the `## [3.2.0]` release notes had been pasted in *above* the `# Changelog` heading, so the document had two H1s and the title sat between the 3.2.0 and 3.0.0 sections. The title and its preamble are back at the top, where they were before that release.
- **The test suite could not run on a fresh clone** (`tests/test_whatsapp_quiet.py`, `tests/test_plugin_runtime.py`): two test files imported the WhatsApp manager at module level, and the manager refuses to import without the Termux-WP checkout — which the README calls *optional*, and which a fresh clone does not have. The result was not a skip but a **collection error that aborted the entire suite** (`FileNotFoundError: Termux-WP is not installed or not properly configured`), so a new clone could not run the tests at all. The import is guarded now: the tests that need the real manager skip when it is absent, and everything else — the pairing behaviour, the plugin-tool wiring, the `/plugin` commands — still runs. Checked against a fresh clone with no Termux-WP, no `config/api.keys` and no `workspace/`: **709 passed, 22 skipped**.

### Documentation

- **The docs were brought back in line with the v3.3.0 code** (`README.md`, `PROJECT_STRUCTURE.md`, `CHANGELOG.md`, `SECURITY.md`, `CONTRIBUTING.md`, `setup.sh`, `config/api.keys.template`, `.gitignore`, `instructions/`): the README directory tree, the requirements table, the browser and session behaviour, the project-structure module lists and the command table had all drifted behind the release. `config/api.keys.template` was not even valid JSON (a trailing comma and a `"google: [` typo), `setup.sh` wrote a `config.json` without three of the keys the runtime expects and never installed Chromium, and the blanket `config*` rule in `.gitignore` meant the template, the capability registry and the WhatsApp filters were **not in the repository at all** — a fresh clone had no template to copy. The core skills were updated with the rules that changed in v3.3.0: the quiet WhatsApp gateway, the `/session new` context boundary, the compressed-context archive and the free-only, vision-gated sub-agent tiers.

## [3.3.0] - 2026-11-04

### Added

- **The application knows its own version** (`core/__main__.py`, `core/ui.py`, `core/interface.py`): the version lived only in the git tags, so nothing in the running program could report it — the banner said "Termux-AI" and not which build you were actually talking to. There is now a single `VERSION` constant in the entry point, and the startup header shows it between the name and the status line:

  ```
  ▌ Termux-AI
    v3.3.0
    Terminal AI ready.
  ```

  The constant is the one place the number is written down: `core/interface.py` reads it from there, and `tests/test_version.py` checks it against the release heading in this changelog, so the banner and the release notes cannot drift apart. The entry point was also made safe to import — the chat loop now starts behind a `__main__` guard — so another module can read the constant without waking the chat loop.
- **The browser tools read the page as Markdown, and can pull one element out of it** (`core/html_markdown.py`, `core/tools.py`): the page came back as `innerText` — one long run of lines with no headings, no lists and no links, so "what was in the weather box?" was guesswork. The **DOM** is read now and converted to Markdown: headings stay headings, lists stay lists, tables stay tables, links keep their target (resolved against the page they came from), and the furniture nobody reads — navigation bars, footers, cookie banners, hidden panels, scripts — is dropped before the conversion starts. A new **`search`** argument finds one element on the page and reports it **together with everything inside it**: the query may be a class name (a class written with spaces, `weather data`, matches an element carrying all of those classes), an id, a tag name (`div`, `a`) or a full CSS selector (`#results .row`). A box of values therefore arrives as a structure — `- **temperature**: 20 °C`, `- **sky state**: Clear`, `- **aqi**: 42` — instead of three loose lines, and a heading inside the box stays a heading. The no-Chromium fallback scraper answers the same way, so the two paths do not disagree.
- **`/session new` — a fresh conversation without a restart** (`core/interface.py`, `core/context_manager.py`, `core/session_memory/session_memory.py`, `paths.py`): the command family could list, save and resume sessions, but there was no way to *close* the current one — the only way to get a clean context was to kill the process and start again, which meant losing the mode, the plugins and everything else the session had set up. `/session new` is the `/clear` of Termux-AI: the chat history, the agent history and the chunk context the model is fed go away, and the next message starts from a blank slate. What it deliberately does **not** do is re-run the startup UI — no banner, no status row, no hint line — and it does not touch the mode (`/agent` stays in agent mode), the preferences, the display state or the plugins. The wipe is durable: the chunk store is not deleted, a **context boundary** is moved forward and persisted (`data/context_session.json`), so the closed conversation stops being injected into every request and does not come back after a restart — while the chunks themselves stay retrievable with `retrieve_chunk`, so the model can still dig out earlier work when the user asks about it. The session draft is *archived*, not dropped: it is written out as a normal saved session (without an LLM round trip) so nothing is lost and the new session starts with a clean one (16 tests in `tests/test_session_commands.py`, including an end-to-end run of the real chat loop that enters agent mode, wipes the context and checks that the next message still goes to the agent — with an empty history).
- **The `ask_user` prompt says what it accepts, and a typed answer reaches the AI untouched** (`core/tools.py`): the tool showed a numbered list and then asked for *"Enter number, or type your own answer"* — which never really told the user that a free-form answer was welcome, while the model-facing schema only said *"type a custom answer"*. The prompt now ends with **Type an option number or the answer you want to give the AI:**, a number inside the range picks its option (`2.` and `2)` are accepted too), and **anything else the user types is returned to the AI exactly as written** — the answer, not the option, is what the model gets. Numbers-only mode re-asks in a loop instead of recursing into itself, and the schema now tells the model that a typed answer comes back verbatim (14 tests in `tests/test_ask_user.py`).
- **`/session list` is readable** (`core/interface.py`): the command printed the raw Python list — a wall of `{'session_id': …}` dicts that says nothing at a glance and wraps badly on a phone. It is now rendered with the same terminal chrome as the rest of the interface: a heading, one aligned block per session (started, ended, steps, token estimate) and the summary underneath, with a proper "none saved yet" message when the list is empty. `/session resume` also stopped claiming *"Resumed"* when the session it was asked for does not exist — it reports the error instead.
- **The session log is written while it happens** (`core/runtime_log.py`, `core/interface.py`, `core/llm_client.py`, `core/tools.py`): the runtime writes everything it does to `logs/log.txt` *as it happens* — the user's message (logged before the model is even asked), the provider's reasoning, the model's mid-turn narration, every tool call with its full arguments *before* the tool runs, every tool result with its full output *after* it returns, the delegation traffic (the command the manager handed over, the sub-AI's reasoning, its tool calls and their results) and the final reply. Every write is flushed immediately, so `tail -f logs/log.txt` shows the work while it is happening and a session cut in the middle still leaves a trail of what it was doing. The file is capped at one million lines; past that the oldest lines are dropped, so the log keeps the recent history instead of eating the device's storage.
- **The delegation is visible in full** (`core/tools.py`): the expanded view shows the manager's complete hand-over — the task, the context, the tools, the iteration budget and the system prompt — plus the sub-AI's reasoning (including OpenRouter's `reasoning_details`, which used to leave the screen empty), every tool call the sub-AI made with its arguments, and every result it got back.
- **A terminal-chrome layer for the chat interface** (`core/ui.py`): the banner, the status row, the coloured prompt, the status notices and the key/value listings come from one module that owns the *structure* of the terminal, while `core/renderer.py` keeps owning the *content* (the model's markdown, byte-faithful). Every widget is terminal-width aware and degrades to a narrow, readable layout on a phone-sized Termux window.

- **The AI pings you when it is waiting for you** (`core/notifier.py`, `core/permissions.py`, `core/tools.py`, `core/interface.py`): three moments stop the runtime and wait for a human — the permission gate ("allow all listed actions? [y/n]"), the `confirm` tool and the `ask_user` tool. On a phone the terminal is normally in the background, so those prompts were invisible: the runtime sat on `input()` and said nothing, and the user found out minutes later that the AI had been waiting all along. With `notify: true` each of them pushes a system notification, and each kind gets its own title — "Termux-AI: Permission needed" (every command in the batch and the reason for it), "Termux-AI: Confirmation needed" (the question and what Enter answers) and "Termux-AI: Question" (the question and its options). The flag is read from `config.json` at every prompt, so `/notify false` takes effect on the very next question. The notifier never prints and never raises: a missing Termux:API package means the notification is skipped, not that the question is. The plumbing is verified against the **real** device, not only against a stub: `workspace/checks/check_notify_live.py` drives the actual permission gate, `confirm` and `ask_user` and asserts that the three notifications really reach the shade, that their bodies carry the question/command/options, and that they never leak into the terminal line (19/19).
- **`/notify true | false | status`** (`core/interface.py`): the command used to flip the flag silently — no output at all, so it looked like it had been ignored. It now confirms what it did, reports the current state on request, and sends one test notification when switched on, so the plumbing is proved instead of assumed.
- **`/notify toggle`, and a status that tells the truth** (`core/interface.py`, `tests/test_notifier.py`): `/autonomous` had a `toggle`, `/notify` did not — and the status it printed came from the copy of `config.json` read at import time, while the notifier itself re-reads the file at every prompt. Hand-edit the file while a session is running and the two disagreed: the command said "ON" while the runtime stayed silent. The status and the toggle now read the file fresh, `toggle` is there, and an unrecognised argument (`/notify wat`) shows the usage instead of falling through to the model as a chat message. The command handling moved out of the chat loop into `_handle_notify_command()`, so it can be tested instead of only being driven by hand (30 tests in `tests/test_notifier.py`).
- **One shape for `config.json`** (`core/app_config.py`, `core/permissions.py`, `core/tools.py`, `core/interface.py`): three modules each carried their own copy of the default configuration and they had drifted — the copies in `permissions.py` and `tools.sleep_mode` never learned about the `notify` flag, so a `config.json` written by either of them was missing a key the interface expected, and the interface silently patched it back on the next load. The canonical set now lives in one place (`core/app_config.py`); the I/O stays with whoever needs it, because `display_state.py` persists `show_details` on its own schedule and must not be clobbered by a shared writer.

- **Enabling a plugin now makes it *work*, not just switch a flag** (`core/plugin_runtime.py`, `core/plugin_manager.py`, `core/whatsapp_manager.py`, `core/interface.py`, `core/tools.py`): `/plugin enable whatsapp` used to write `"enabled": true` into `config.json` and stop there. The assistant was then handed the WhatsApp tools — `send_whatsapp_message` and its seventeen siblings — while the Termux-WP node gateway (`bot.js`, the process that actually owns the WhatsApp session) was still down, so **every single call failed with "connection refused"** until somebody remembered to start the gateway by hand in a second terminal. A new runtime layer (`core/plugin_runtime.py`) owns that difference: enabling a plugin now *starts what the plugin needs to run*, disabling it stops it again, and the plugin's tools enter the assistant's tool context in the very same turn — no restart, no repeat of the request. The plugin manager tool (`manage_plugin`) stays in the tool list whatever the plugins are doing (`ALWAYS_AVAILABLE_TOOLS`), because it is the only way the assistant can switch a plugin on in the first place.
- **A gateway that dies is restarted instead of leaving the plugin dead** (`core/whatsapp_manager.py`): the WhatsApp Web engine runs headless Chromium against a profile directory, and on Termux that Chromium regularly gives up during initialisation — taking the whole node gateway with it. Nothing used to restart it, so every WhatsApp tool answered "connection refused" until a human intervened. A watchdog now watches the gateway and brings it back with a growing delay (5s, 10s, 15s … capped at a minute), and it keeps retrying even when a restart attempt *fails* — that case used to leave the plugin down with no process left to watch.
- **An orphaned browser no longer blocks the next gateway** (`core/whatsapp_manager.py`, `Termux-WP/bot.js`): when the gateway died, its Chromium could survive and keep the WhatsApp profile locked. The next gateway then refused to start with *"The browser is already running for …"*, and the plugin stayed broken until somebody killed the orphan by hand. The gateway now closes its browser when the engine fails, and the plugin clears a browser that holds the profile while its gateway is gone before starting a new one. A browser that still belongs to a running gateway is left alone.
- **"Ready" means ready** (`core/whatsapp_manager.py`): the HTTP port opens *before* the WhatsApp Web engine has finished initialising, so the old check called a gateway "started" while it was already on its way out. The start now waits for the process to survive a short settle window, and a gateway that dies during it is reported as a failure — with the actual reason out of `bot_output.log`, not a bare "connection refused".
- **The assistant is told the truth about a broken runtime** (`core/interface.py`, `core/tools.py`): `/plugin enable` no longer prints "Its 17 tools are now in my tool context — say 'try again' and I can use them right away" when the runtime failed to start. It now names the reason ("node is not installed", "Termux-WP is missing", "the gateway did not open port 3000") and says that the tools are advertised but will fail until the runtime is up. `/plugin setup whatsapp` goes through the same runtime-aware activation as `/plugin enable`, so it starts the gateway too instead of only flipping the flag.
- **The session no longer dies on a device without Termux-WP** (`core/interface.py`): the startup path called `whatsapp_manager.ensure_running()` through a name that only existed when the WhatsApp library happened to import cleanly — on a device without the Termux-WP checkout that name was never bound, and the chat loop died with a `NameError` at startup. The manager is now imported explicitly and its absence is reported as a message.
- **A real-path integration test for plugin activation** (`tests/test_plugin_runtime_integration.py`): every test for plugin activation monkeypatched the runtime, so the suite stayed green even when the actual `bot.js` start path was broken. The new test captures the real runtime functions before the fixture stubs them, starts a real gateway, proves the port opens and the tool context gains the WhatsApp tools, and stops the process again — it skips (rather than fails) when the device has no Termux-WP, no `node`, or a gateway that the user started by hand.
- **A second session is called out instead of answering twice** (`core/interface.py`): two Termux-AI sessions share one WhatsApp gateway, and each opens its own WebSocket listener to it — every incoming message was then handled twice and the busy auto-reply answered twice. The sessions cannot see each other in memory, so the new session now finds the others in the process table and says so at startup.

- **Context overflow no longer throws the work away** (`core/context_compressor.py`): when the provider reports that the context does not fit, the old recovery was to shrink `max_tokens` and move on to the next model — reasonable for a model that has just started working, wrong for work that runs for days, where the thread of the task is worth more than the model that happened to be running. The oldest passes of the active context are now **compressed** instead: their reasoning details, tool-call arguments and raw tool outputs are replaced by a dense digest, and the discarded text is **archived on disk** (`logs/context_archive.jsonl`) under a stable id. A marker left in the conversation names that id, so the model can pull the raw content back, check how much work was already done, and continue from there. Compression is progressive (digest → compact → stub) and deliberately **partial**: it starts with the most distant passes and stops as soon as the payload fits, so the recent work and the live turn stay raw. The system prompt, the recent turns and the prompt being answered are never reduced to a stub, and a pass is only compressed when every tool call in it has its matching result — a half-compressed pass would leave orphan tool messages that providers reject.
- **`retrieve_archive` and `list_archives` tools** (`core/tools.py`): the model reads an archived segment back by id (`retrieve_archive('A3')`, paged with `offset`/`limit` because a segment can be far larger than the window that triggered the compression) and lists every archived segment with its id and size. The system prompt now tells the model that a digest is a summary and the archive is the evidence.
- **A real OAuth layer for the Google plugins** (`core/google_oauth.py`): Gmail, Google Calendar and Google Drive previously existed only as *placeholder* names — the plugin manager knew a plugin called `gmail` was switched on, but nothing knew how to obtain access to a mailbox. The new module owns the whole "connect the account" story: it stores the OAuth client credentials the user creates once in Google Cloud Console (`config/google_oauth.json`, mode 0600), stores per-service access+refresh tokens (`data/google_tokens/<service>.json`, mode 0600), runs the consent flow, refreshes access tokens transparently, and reports the current state.
- **Two consent flows, because the client type decides**: the **browser redirect with a local callback** (a throwaway `127.0.0.1` server catching Google's redirect) is the flow a **Desktop app** client uses, and the one that can request the Gmail/Calendar/Drive scopes. The **device-code flow** (the user opens a URL on any device, types a short code and the app polls until the token arrives) belongs to a **TVs and Limited Input devices** client and accepts only a small allowlist of scopes. Both use PKCE, which Google requires for installed applications; the usable one is picked automatically.
- **A real Google API client** (`core/google_api.py`, 17 operations): Gmail list/read/send/labels/create-label/delete, Calendar list-calendars/list/create/update/delete events, Drive list/upload/download/delete/create-folder/share. Every call goes through `get_access_token()`, which refreshes an about-to-expire token silently, so callers never think about token lifetime.
- **`/plugin` command** (`core/interface.py`): `list`, `status`, `enable`, `disable`, `setup` and `disconnect`. Enabling an account plugin no longer just flips a flag — it starts the permission request immediately and prints the URL to approve, because a switched-on plugin that cannot work is exactly the confusing state this replaces.
- **`manage_plugin` tool** (`core/tools.py`): lets the model handle "turn on Gmail" / "is Calendar connected?" without the user remembering a slash command. Actions `list`, `status`, `enable`, `disable`, `setup`, `finish`, `disconnect`. Because a *tool call* cannot sit and wait minutes for a browser click the way `/plugin setup` does, the consent flow is split: `setup` returns the URL immediately and `finish` collects the result afterwards within a bounded wait. It is deliberately **not** offered to a delegated sub-AI, since enabling a plugin mutates shared configuration.
- **A startup notice for half-configured plugins** (`core/interface.py`): a Google plugin can be switched on in `config.json` without the account ever having granted access. The session now says so at start-up, prints the exact command, and offers to run the setup when someone is actually at the terminal. In a piped or scripted session it prints the notice without prompting, so it can never swallow the next input line.

- **NVIDIA free image generation** (`core/tools.py`): `generate_image()` now supports NVIDIA's Visual Design (FLUX) endpoints alongside Google Gemini. NVIDIA serves image inference from a *different* host than its chat API — `POST https://ai.api.nvidia.com/v1/genai/{model}` — reached through the new `nvidia-images` provider entry in `core/models.py` `PROVIDERS`. Registered models:
  - `black-forest-labs/flux-3-image-klein` — newest general model, `cfg_scale` 1–20, `steps` 1–50
  - `black-forest-labs/flux.2-klein-4b` — fastest (4-step distilled), `cfg_scale` fixed at 1, `steps` 1–4
  - `black-forest-labs/flux.1-dev` — highest fidelity, `cfg_scale` >1 and ≤9, `steps` 5–100
  - Response shape is `{"artifacts": [{"base64": "<JPEG>", "finishReason": "SUCCESS", "seed": N}]}`.
- **Image model registry** (`core/models.py`): new `IMAGE_MODEL_SLOTS` list holding every image-generation model (Google + NVIDIA) with its provider, API kind and live parameter envelope. It is deliberately separate from `MODEL_SLOTS` / `AGENT_MODEL_SLOTS`, which drive the chat-completions rotation and contain text models only.
- **`generate_image()` parameters**: the tool gained `provider` (`auto` | `google` | `nvidia`), `model` (pin an exact model id), `width`, `height`, `seed`, `steps`, `cfg_scale` and `negative_prompt`. `provider="auto"` keeps Google as the first attempt and falls back to NVIDIA. An explicitly pinned `model` overrides the provider filter.
- **The full NVIDIA image catalogue** (`core/models.py`): every model from NVIDIA's image catalogue is now registered, with its parameter envelope read off the live service. The two new hosted models are `black-forest-labs/flux.1-schnell` (`cfg_scale` ≥ 0, `steps` ≤ 4) and `black-forest-labs/flux.1-kontext-dev` (an image-*editing* model: `cfg_scale` > 1 and ≤ 9, `steps` 5–100, `aspect_ratio` from a fixed set of seventeen literals). Four catalogue models — `qwen/qwen-image`, `qwen/qwen-image-edit`, `nvidia/qwen-image-edit-nvpcb-ovsl2sl` and `stabilityai/stable-diffusion-3.5-large` — are **self-hosted NIMs**: they are listed for completeness but return HTTP 404 from the hosted API, so they carry `hosted_available: False` and are skipped by the rotation instead of burning a request.
- **Per-model size grids** (`core/models.py` / `core/tools.py`): the accepted width/height literals differ per model — FLUX.3 and FLUX.2 Klein take 512–1568 in steps of 16, FLUX.1 takes 768–1344 in steps of 64, and Kontext has its own seventeen values from 672 to 1568. The registry now records the grid per slot and the request builder snaps onto it, instead of using one shared grid for every model.
- **Vision registry** (`core/models.py`): new `VISION_CAPABLE_MODELS` and `model_supports_vision()` listing the models whose chat endpoint accepts an image. Every entry was verified by sending a real PNG and checking the request was accepted. Models that were *rejected* are absent, and the rejection is the evidence: NVIDIA's `nemotron-3-ultra` / `nemotron-3.5-lightning` answer "multimodal processing is not enabled", Ollama's `gpt-oss` / `nemotron-3-ultra` answer "does not support image input", and Groq requires `content` to be a plain string. `nvidia/nemotron-3.5-super-vl-120b-a12b` was added to the agent rotation — it is a free serverless vision-language endpoint.
- **Persistent browser sessions** (`core/tools.py`): new `browser` tool with `action` = `open` | `act` | `navigate` | `screenshot` | `state` | `close` | `list`. `open` launches a real Chromium and returns a short session id (`b1`, `b2`, …); every later call passes that id back and works on the *same live page* — its scroll position, cookies and half-filled forms intact — so the model can click through a flow over several calls. `close` shuts the browser down and frees its profile. Sessions idle for five minutes are reaped, and an `atexit` hook closes them all on shutdown.
- **Browser interaction** (`core/tools.py`): the action list grew `scroll` (by a delta, to a position, or to the top/bottom), `press` (real key events — `Enter`, `Tab`, `Escape`, the arrows) and `select` (choose an option and fire its `change` event). Reading a form control back now reports its **value**, not its text content — an `<input>` has no text, so the previous extraction returned nothing for a field the model had just typed into.
- **Screenshots and image seeing** (`core/tools.py` / `core/llm_client.py`): `browse_web` and the `browser` tool now capture the viewport and attach the picture to the reply, so a multimodal model can actually look at the page. The picture is captured as JPEG, downscaled to 1024×1024 and queued as an attachment; the request builder inlines it as a data URI only for a model that can see images, and at most three images go out per request. A model that cannot see images gets a short note instead of a picture, and a provider that rejects the image payload is retried once without it rather than losing the whole model slot.
- **The picture travels in a user message** (`core/llm_client.py`): the image part is attached to a *user* message that follows the tool result, not to the tool message itself. Google rejects an image part inside a tool message ("Invalid content part type: image_url"), while a following user message works on every provider that can see images.
- **Automatic switch to a vision-capable model** (`core/llm_client.py`): when a tool captures a picture but the running model cannot see images, the turn moves to a configured vision model instead of the model receiving a note about a picture it will never see. The switch happens at most once per turn.

### Fixed

- **A screenshot is taken only when the model asks for one** (`core/tools.py`, `core/llm_client.py`): both browser tools captured the viewport on **every** call, whether the model wanted a picture or not. The picture then had to be handed to the model — and when the running model could not see images, the turn was moved to a vision-capable model (`core/llm_client.py`), so a tool call the model never asked for could **change the model underneath the conversation**. The screenshot is opt-in now (`screenshot=true`, default false, in the function signatures, in the schemas and in the dispatch route), every queued image carries an `explicit` flag, and only an *asked-for* picture is handed to the model or allowed to move the turn — an unasked-for one is neither attached nor able to switch the model. A model that asks for a picture still gets one.
- **The page is read when it is ready, not when it has loaded** (`core/tools.py`): a search engine fires its load event while the results are still on their way. Measured live on Bing: the page reported itself "complete" after 1.7 s with **69 characters** of text, and the DOM kept growing for another five seconds — the old code read the page right there and photographed it too, so the answer was an empty page. Both browser tools now wait for the page to **settle**: it has to report itself as complete **and** to stop changing for a moment (1.5 s of quiet, watched every 350 ms across the text length, the element count, the size of the DOM and the number of fetched resources), with a hard cap of **10 seconds**. After that the page is read and photographed anyway — and the answer says so, instead of pretending the content is complete. A page that never answers does not burn the whole timeout, and a page that has already settled is not waited for twice.
- **The log cap no longer costs a full file copy per removed line** (`core/runtime_log.py`): the trim dropped the oldest line and then rewrote the whole file — once per removed line. A log sitting at the cap therefore paid a complete copy of the file for *every* write: measured at 1.7 s per write for a 200 000-line file, and roughly eight seconds per write at the real one-million-line cap (~65 MB) — every tool call, every reasoning block, every reply. The overflow is now removed in a single streaming pass (oldest line first, down to 90 % of the cap), so the result is the same and the price is one copy instead of one per line.
- **A delegated worker no longer loses a tool in silence** (`core/tools.py`): `delegate_subtask(available_tools=[...])` intersected the requested names with the registry of tools a worker may run and dropped whatever did not fit — without a word. A worker could therefore run without the tool it was supposed to get, and when *every* requested name was dropped it ran with no tools at all, with nothing on screen, in the log or in the report to say so. The names that cannot be granted are now named: on screen, in the live log, and in the report the manager reads.
- **A delegated worker can read the archive** (`core/tools.py`): `retrieve_archive` and `list_archives` are read-only, and they are exactly what a worker needs when the task is "check how much of this was already done and continue" — but they were missing from the worker registry, while the comment next to it still claimed to list every deliberate exclusion. They are exposed now, and the exclusions live in one list (`_SUB_AI_EXCLUDED_TOOLS`) that the test suite checks against the registry, so the code and its documentation cannot drift apart again.
- **The tool registry is audited by the test suite** (`tests/test_tool_registry_audit.py`): every advertised schema has a dispatch route, every route resolves to something callable (including the routes that reach through a module), and the worker registry matches the documented exclusions. These invariants used to live in throwaway scripts that reported false alarms — a route through `state_manager` looked unresolved and the deliberate worker exclusions looked like gaps — which is worse than no audit at all: a check that always cries wolf is a check nobody reads.
- **The sub-agent registry had drifted away from its own evidence** (`core/models.py`, `tests/fixtures/subagent_tool_calling.json`): four routes were only half-registered, so the two guards the project runs on — *free AI only* and *tool-calling only* — rejected the very models the tiers were routing. The suite was red with `paid routes registered: [('ollama', 'nemotron-3-nano:30b')]`, `models without verified tool calling: [('medium', 'ollama', 'gemma4:31b'), ('low', 'ollama', 'nemotron-3-nano:30b')]`, `gate entries without live evidence: ['ollama/gemma4:31b-cloud']` and `agent models missing from the tiers: [('nvidia', 'nvidia/nemotron-3.5-lightning-30b-a3b')]`. The routes themselves were fine; the bookkeeping was not. `nemotron-3-nano:30b` and `gemma4:31b` had been put into the tiers before the free-plan set and the tool-calling gate learned about them; `gemma4:31b-cloud` was in the gate but its evidence file used bare model names, so the fixture writer skipped it; and the NVIDIA Lightning 30B was in the agent rotation but in no tier at all. All four were re-probed **live** on 2026-11-03 through the delegate's own request builder (`workspace/subagent_tiers/research/reprobe_gap.py`) — each answered without the Ollama 402 refusal and with a real tool call — and the registries now match that evidence instead of a stale claim.

- **The expanded tool view no longer hides a call's arguments** (`core/llm_client.py`): the expanded display (`Ctrl+O`, `/expand`) showed every argument of a call — except the ones passed as a separate list, which came out blank: `find_replace` lost its `case_sensitive` flag, and a handful of other calls showed a bare tag with nothing under it. The argument printer now walks every parameter of the call, so the expanded view really is the whole call; an audit over all 82 tools (`workspace/audit/audit_expand.py`) reports 0 calls with invisible arguments. A refused call (a plugin that is switched off) and an unknown tool now show what was attempted too — otherwise the user could not tell what the model had tried, or why it had been turned down.
- **A delegated worker's thinking reaches the screen** (`core/tools.py`): the sub-AI's reasoning was logged but not displayed when the provider reported it as `reasoning_details` (a list of typed blocks) instead of the plain `reasoning` field — which is what OpenRouter does. The delegation path now flattens both shapes, so the worker's reasoning shows in the expanded view instead of vanishing.
- **A diagnosis no longer stalls or throws** (`core/tools.py`, `tools/wrapper_termux_battery_status.py`, `tools/wrapper_termux_wifi_scaninfo.py`): `run_diagnosis` collected six device checks in parallel and gave up after ten seconds — but the collector's own cleanup step could itself raise (`TimeoutError`), and the executor it was built on waited for every wedged command to finish before returning. On a phone where the battery broadcast and the Wi-Fi query each take eight seconds, the tool therefore either crashed or took half a minute, while the two checks it retried were the very commands that had just timed out. The snapshot is bounded twice over now: a check that timed out is reported as a timeout instead of being run a second time, the network check asks the connected access point first (a full scan is slower and only says what is nearby), and the collector returns what it has — a dict, always — instead of raising. Measured on the device: 6-12s, inside the 15s the tool contract asks for.
- **The WhatsApp plugin no longer talks in the middle of a chat** (`core/whatsapp_manager.py`, `core/plugin_runtime.py`, `core/interface.py`, `core/tools.py`): three things the plugin said on its own are gone. (1) **The pairing QR.** The gateway prints the pairing code — a live secret, whoever scans it gets read/write access to the owner's account — and whatsapp-web.js rotates it every few seconds while the WebSocket replays the current status (code included) on every reconnect. The manager rendered it into the terminal every single time, so an unpaired device was buried under QR art for the whole session. It is now **captured** instead of printed and drawn only when the user asks for it. (2) **"Connected and ready. My number: …".** The `SYSTEM_READY` event printed the owner's number into the middle of the chat on every start; it is now silent, the number is still kept for the group-mention check, and `/plugin status whatsapp` reports "LINKED" on request. (3) The `Status: …` chatter on every state change is gone too. A live check drives the real manager against a real WebSocket server that replays all three events and asserts that the terminal stays empty (`workspace/checks/check_quiet_whatsapp.py`, 10/10).
- **Asking for the QR on a linked session resets the plugin instead of pretending** (`core/plugin_runtime.py`, `core/interface.py`, `core/tools.py`): `/plugin setup whatsapp` (and `manage_plugin(action='setup', plugin='whatsapp')`) is now the pairing path. When the session is **not** linked, the gateway is started and the code is put on the screen once. When it **is** already linked, a pairing code is only wanted for a re-link — so the gateway is killed (every `bot.js` process serving this checkout, not just the one this session started) and the plugin is switched off, and the user is told so. The decision waits for the gateway to report a *decided* pairing state: the HTTP port opens long before the WhatsApp engine has booted, and deciding during `INITIALIZING` would hand out a code for a session that is in fact already linked.
- **The entry point no longer starts a second gateway** (`core/__main__.py`): `python core` spawned its own `node bot` and printed the gateway's stdout into the terminal — the rotating pairing code went straight into the chat with it. It also *blocked* the chat loop until "System Connected!" appeared, so an unpaired device never reached the prompt, and it ran a second gateway next to the one the plugin runtime starts (two listeners on one WhatsApp session means every incoming message is handled twice). The runtime owns the gateway now; the entry point only starts the chat.
- **A disabled plugin stops listening** (`core/whatsapp_manager.py`): the WebSocket listener had no stop path. `/plugin disable whatsapp` stopped the gateway but left the listener thread alive, reconnecting every five seconds — so a gateway that came back later was picked up by a plugin the user had switched off, and every incoming message was handled again. The listener is now closed with the gateway.

- **The browser tool no longer makes a model guess where a button is** (`core/tools.py`): a click used to be aimed either by raw viewport coordinates or by a CSS selector, and in both cases the model had to *invent* something — pixels, or a selector like `#submit` that may or may not exist. Every guess that missed cost a tool round, so the first clicks of a task were spent finding out where the buttons were. The page itself knows, so the page is now asked: a new **`find`** action lists every visible button, link and form field with **the label a human would read** ("Submit"), a **ready-to-use CSS selector** that is unique on that page, and its live rectangle. A click can then be aimed by `text` ("the button labelled Submit"), by `index` (the 1-based number from the listing) or by `selector` — and the position is resolved against the live DOM *at the moment of the click*, so the element is scrolled into view and clicked at its centre. A `label` does the same for a form field ("Email"). A failed lookup now answers with what **is** on the page ("no element is labelled 'Purchase'. available: [1] button "Submit" (#submit); [2] …"), which turns a blind guess into a one-step recovery instead of another guess; an ambiguous label ("Save", twice) is refused rather than guessed, because clicking the wrong button is worse than asking once more. The no-JS fallback scraper understands `find` and label clicks as well, and the tool descriptions now tell the model to run `find` instead of guessing coordinates.
- **The sub-agent is chosen by intelligence level, not by model id** (`core/tools.py` / `core/models.py`): `delegate_subtask` now takes `intelligence` (`high` | `medium` | `low`) instead of `model`, and the routing table lives in `core/models.py` as `SUBAGENT_TIERS`. The old `model` parameter handed the caller a list of slugs that went stale, and the `max_tokens` parameter capped the report at a number nobody could justify — a long analysis was cut off in the middle with no way to ask for more. The tiers are ordered by measured capability, not by name: **high** holds the strongest free reasoning models (Gemini 3.8 Flash, MiniMax M3.1 Flash, Qwen3.8-27B, Nemotron 3.5 Super VL, Nemotron 3 Ultra 550B, Mistral Large 4, Step 5), **medium** the balanced workhorses (GPT-OSS 120B, Nemotron 3 Super, Poolside Laguna XS, Gemma 4 31B, Dots 3 Note Preview), **low** the cheap and fast end (Gemini 2.5 Flash, Gemini Flash-Lite, Gemma 4, North Mini Code, LFM 2.5, Flint). Every model in the registry was verified live to accept a `tools` payload and answer with a tool call; the ranking uses the published Artificial Analysis indices and the vendor model cards, and `model_supports_tools()` keeps the gate honest.
- **The sub-agent pool is free-only, and that is now enforced** (`core/models.py`): Termux-AI is built for free AI, so every route in the chat rotation, the agent rotation and the sub-agent tiers must be servable without paid credits. The paid models that used to sit in those lists — OpenRouter's Gemini 4 Argon, Kimi K3 / K3.1 Pro, GLM-5.3, MiniMax M3.1 Flash and DeepSeek V4.1 Flash, plus Ollama's minimax-m3, glm-5.3 / glm-5.2, kimi-k3 and deepseek-v4.1-flash — were removed after a live probe showed them refusing with HTTP 402 ("this model is not included in your free usage"). The rule is now machine-checked instead of a convention: `is_free_route()` decides a route by the provider's own signal (an OpenRouter slug is free only with the catalogue's `:free` marker, a Google model only in the Flash/Lite/Gemma families, an Ollama model only on the account's Free plan), `PAID_MODEL_DENYLIST` records the routes that were verified to refuse, and `free_route_violations()` reports any paid route that slips back into a registry — the test suite fails on it.
- **No output cap is imposed on the sub-agent** (`core/tools.py`): the tool sends no `max_tokens` at all for providers that answer until they are done (Google, NVIDIA, Ollama — verified with a long-answer probe), so a report is never cut in the middle. Groq (which silently truncates at 3072 tokens without the field) and OpenRouter (whose balance check rejects a request without a number) keep an explicit ceiling, and that ceiling is *lowered* — never guessed — when the account says it cannot afford it: the 402 answer "requires more credits, or fewer max_tokens" halves the budget and retries the same route. A truncated answer is never thrown away: the partial content is carried into the next model with a "continue" instruction.
- **A delegated worker gets a toolkit, not the whole arsenal** (`core/tools.py`): advertising every tool of the system (73 schemas, ~46 KB of JSON) pushed several providers over their request-size limit before the sub-AI even read the task — Groq answered "413 Request too large … on tokens per minute". The sub-AI now gets a curated core set (shell, read_file, write_file, find_replace, list_directory, search_files, search_in_files, index_files, browse_web, http_request, get_datetime) unless the caller names a different one, and a tool result that comes back too large is shortened before it is fed back into the worker's context.
- **The tier fallback ladder only goes down** (`core/models.py`): a `high` task that nobody can serve degrades to `medium` and then `low`, a `medium` task degrades to `low`, and a `low` task stays `low`. It never climbs: a "medium" request must not be served by a frontier model the caller did not ask for.

- **The model's working trace no longer leaks into the answer** (`core/llm_client.py`): the reply the interface prints after "AI >" / "Agent AI >" was stitched from *every* assistant message of the turn — including the narration a model writes next to its tool calls ("Let me look at the fallback extraction code first."). The result was an answer that opened with a paragraph of the model's running commentary, glued to the first sentence without a line break (visible in `workspace/example.txt`). `_stitch_assistant_turns()` is replaced by `_split_assistant_turns()`, which separates the narration from the answer: an assistant message that carries tool calls is working trace, everything else is answer material. The trace is printed in its own labelled block — `[Working trace]`, collapsed by default and expanded with Ctrl+O, next to the provider's native reasoning — and never inside the answer the user reads. A length-truncated answer plus its continuation still arrive as one answer, and a turn that produced only narration still says something instead of "[EMPTY RESPONSE]".
- **The context overflow is now handled by the API's answer, not by a local guess** (`core/llm_client.py` / `core/models.py` / `core/context_compressor.py`): the registry of "context limits per model" (`CONTEXT_WINDOWS`, `PROVIDER_CONTEXT_WINDOWS`, `get_context_window()`) was a guess about endpoints that enforce something else — it claimed 256K for `deepseek-ai/deepseek-v4.1-flash`, whose endpoint answers *"This model's maximum context length is 8192 tokens"*. Because the registry said the history fit, the request went out unchanged, the provider refused it, and the runtime retried the same hopeless request ten times instead of compressing the context it already had. The registry is **gone**, together with the proactive pre-flight compression it drove: the payload is sent as it is, and the compression runs **when the provider reports the context limit** — the oldest passes are compressed into a digest, the raw text is archived under a stable id, and the *same* model is retried. The window the provider states in its error ("maximum context length is 8192 tokens") is parsed and used as the compression budget, with the tool catalogue and the output cap taken off the top, and the output cap is clamped into that window so a slot cannot ask for more output tokens than the model has room for in total. A gateway that answers an oversized body with **405 / 413 / 422 / 431** and no readable message also triggers the compression; a quota, auth or rate-limit failure keeps its own handling whatever the status says. When the tool catalogue alone does not fit the stated window it cannot be compressed at all, so the model is skipped after one honest attempt instead of burning ten retries.
- **The "reduce max_tokens" fallback actually reduced it** (`core/llm_client.py`): the recovery path wrote the halved cap into the request-local `slot_max_tokens` dict but left the local variable alone — and the retry is sent from that same loop, so the request went out with the *same* output cap it had just failed with. The local value is updated now.
- **`extract_html` is no longer swallowed by the dispatcher** (`core/llm_client.py`): the `browse_web` and `browser` tool schemas advertise an `extract_html` flag, and the tools implement it — but the dispatch routes never forwarded the argument, so a model asking for the raw page HTML got the usual markdown extract instead and had no way to tell.
- **A context error no longer degrades a model for the rest of the process** (`core/llm_client.py`): the old recovery path did `slot_cfg["max_tokens"] = max_tok // 2` — and `slot_cfg` is the *shared* `MODEL_SLOTS` / `AGENT_MODEL_SLOTS` dictionary. One over-long prompt therefore permanently halved that model's output cap for every later request in the session, and the halving was never restored. The reduction is now request-local (`slot_max_tokens`), and it happens only after compression has already been tried.
- **"Rate limit exceeded" is no longer read as a context error** (`core/llm_client.py`): `_is_context_error()` matched the bare words "context", "exceed" and "window" anywhere in an error message, so a rate-limit failure ("429 rate limit exceeded") was classified as a prompt-too-large error and sent the runtime into a max_tokens halving loop instead of the key-rotation path it belonged to. The matcher now looks for the phrasings providers actually use for a prompt that does not fit ("maximum context length", "context_length_exceeded", "input length and max_tokens exceed context window", "prompt is too long", …) plus HTTP 413.
- **The Google OAuth setup can actually succeed now** (`core/google_oauth.py`): the setup guide told the user to create a **"TVs and Limited Input devices"** OAuth client — precisely the type that cannot work here. Google's device-code endpoint answers such a client with `invalid_scope` ("Invalid device flow scope: …gmail.modify"), because that flow supports only a small allowlist of scopes and Gmail, Calendar and Drive are not on it; Google's loopback-migration guide then explains that the local redirect is kept for **desktop clients only**, so the browser showed the user *"Access blocked: Termux-AI's request is invalid"*. The guide now asks for a **Desktop app** client (what Google's own Desktop-app documentation prescribes — local redirect plus PKCE), the flow that actually works is selected automatically, and a client of the wrong type is named in plain language instead of producing Google's wall.
- **The setup guide is colourised and carries a URL for every step** (`core/google_oauth.py`): `client_setup_instructions()` lists the consent screen, all three API library pages, the client page and the reference documentation — each with the link to open — and says in colour that the application type must be *Desktop app* and that the TV type must not be picked.
- **The `/plugin` hints named a command that did not exist**: every hint said `/plugin gmail setup`, but the parser only understood `/plugin setup gmail`. All hints now use the documented order, and the parser accepts both spellings (`/plugin setup gmail` and `/plugin gmail setup`).
- **A blocked consent attempt is explained instead of swallowed** (`core/google_oauth.py`): the consent URL is now checked with Google *before* the user is sent to it, so a client/redirect combination Google rejects is reported with the reason and the fix (`stage="blocked"`) instead of a bare failure. A consent approved on another device can also be completed by pasting the redirect URL — via `/plugin setup <name>` or `manage_plugin(action="finish", code=…)`.
- **Turning a Google plugin on no longer silently does nothing**: the three Google entries were names without behaviour — enabling `gmail` flipped a boolean, changed nothing visible, and left the user with no way to grant access. Enabling one now starts the permission request and shows the URL; the state is visible in `/plugin list` as `NEEDS SETUP` / `NO OAUTH CLIENT` / `CONNECTED (account)`.
- **An account plugin's tools are only advertised once the account is actually connected** (`core/plugin_manager.py`): `is_tool_allowed()` requires *enabled and connected*, so the model is never offered a Gmail tool that is guaranteed to fail. A call attempted anyway returns an explicit error naming the command to run instead of a bare failure.
- **Google credentials are gated in every permission mode, including autonomous** (`core/permissions.py`): `config/google_oauth.json` (client secret), `data/google_tokens/` (refresh tokens) and `data/google_pending_auth.json` (a live PKCE verifier) join `config/api.keys` as protected paths. The matcher is word-boundary aware, so `mygoogle_tokens` is not mistaken for the real directory.
- **The consent wait no longer measures time with the wall clock** (`core/google_oauth.py`): CLOCK_REALTIME on this device intermittently runs 38–97s *ahead* of CLOCK_MONOTONIC (Android suspend / time sync), which would end a device-flow wait the moment it began. The wait now uses `time.monotonic()`, and the bounded `finish` call sleeps only until its deadline rather than past it.
- **NVIDIA image request envelopes**: the published NVIDIA reference pages disagree with the running API, so every parameter bound was verified live rather than copied from the docs — the model slug uses a hyphen (`flux-3-image-klein`, not `flux.3-image-klein`), `mode` accepts only `"t2i"`/`"i2i"`, `flux.2-klein-4b` rejects a `mode` key outright, `flux.1-dev` returns a 500 when one is sent, and every model enforces a 1,062,400-pixel budget. The request builder clamps every knob to the model's real envelope and never sends `mode`.
- **`flux.1-schnell` and `flux.1-dev` are no longer hard-coded out of the rotation**: both endpoints are currently unhealthy on NVIDIA's free tier (a 504 gateway timeout and a 500), but they are registered like any other model and skipped by the endpoint-health cache while they are down. They come back automatically once NVIDIA restores them, instead of having to be re-added by hand.
- **`generate_image()` base URLs** are now resolved from `PROVIDERS` at call time rather than at import time, so an endpoint fix propagates without a restart.
- **Generated images are saved with an extension that matches their bytes**: NVIDIA's FLUX endpoints return JPEG while Gemini returns PNG, but every image was written as `.png`. Android then received a `.png` name for JPEG data, so `termux-open` and the share sheet picked the wrong MIME type and the file could render as broken. The saved path is now derived from the payload's magic bytes (`.png` / `.jpg` / `.webp`).
- **A hung NVIDIA endpoint no longer stalls the whole rotation**: the per-request timeout dropped from 180s to 90s, and a transport-level failure (read timeout, connection reset) now moves on to the next model instead of re-trying the same dead endpoint with the next key. A hung endpoint previously cost *keys × timeout* (6 minutes with two keys) before any fallback model was even tried. HTTP-level failures (401/403/429) still rotate keys, because those really are key-specific.
- **Content-filter rejections are reported plainly**: when every NVIDIA model returns `finishReason=CONTENT_FILTERED`, the error now states that the prompt was rejected by the safety filter and suggests rephrasing, instead of showing a wall of near-identical per-model lines that left the cause unclear.
- **A dead NVIDIA endpoint is remembered instead of retried forever**: an endpoint that fails at the transport level is skipped by the automatic rotation for a while (the cooldown grows with the number of consecutive failures), so the second call costs 0s instead of another full timeout. An explicitly pinned model is always tried — the caller asked for it by name and it may have recovered.
- **The NVIDIA request timeout dropped from 90s to 60s**: the healthy endpoints answer in 2–15s, so 60s is a comfortable margin and a dead endpoint costs less while the rotation moves on.
- **The browser profile no longer assumes `/tmp` is writable**: the Chromium profile directory and the screenshots live under `workspace/` now. `/tmp` is not writable on Termux and does not exist on Windows, so the old hardcoded path was not portable.
- **Screenshots are pruned**: only the 60 most recent are kept, because they are only useful for the turn that captured them and would otherwise fill the device storage.
- **Chromium startup no longer fails on an empty tab list**: the DevTools tab list can be briefly empty right after the debugging port opens, which used to abort the launch with "Chrome started but has no tabs". The target list is now polled for up to 12s, and a real `page` target is preferred over `devtools`/background entries.

### Security

- **A pasted OAuth client secret no longer sits in a tracked file** (`data/cli_history`, `.gitignore`): the interactive prompt history (`core/input_handler.py`) records what was typed at the permission gate, so the Google OAuth client ID and secret that were pasted during the plugin setup ended up in `data/cli_history` — a file that was **tracked in git** and would have gone out to the remote with the next commit. That file is runtime state, not source: it is now ignored and untracked, the credential has been stripped from it, and the prompt history it keeps is a local convenience only.

### Tests

- **`tests/test_google_plugins.py`** (shipped in-repo, 69 tests): covers the deferred consent split (a `setup` call returns the URL and stores the pending device code; `finish` reports `pending` instead of hanging when the user has not approved, and connects once they have), an expired pending authorization never being reused, a declined request, the `manage_plugin` tool (list/status/enable/setup/finish/disable/disconnect, the actionable error when no OAuth client exists, and that the plugin gate never blocks it), the schema and dispatch route existing, the tool being withheld from sub-AIs, and the startup notice (finds an enabled-but-unconnected plugin, ignores connected and disabled ones, and never prompts in a non-interactive session). Everything runs against a throwaway config directory and a fake Google server — no network access and no real credentials.
- **`tests/test_image_generation.py`** (shipped in-repo, 18 tests): covers format-aware saving, the NVIDIA request envelope (no `mode` key, clamped parameters, pixel budget), JPEG-vs-PNG output naming, transport-failure vs HTTP-failure handling, content-filter reporting, and artifact extraction. No network access or real API keys.
- **`tests/test_vision_and_browser.py`** (shipped in-repo, 57 tests): covers the vision registry (verified models in, rejected models out), the multimodal sanitizer, the wire-format preparation (data URI for a vision model, a note for a text-only one, the image cap, no mutation of the original messages), the attachment queue, the history persistence of a multimodal tool result, the browser tool's contract, and the extended NVIDIA registry (every catalogue model registered, the self-hosted ones flagged, the per-model size grids, the clamped `cfg_scale` / `steps`). No network access or real API keys.
- **`workspace/audit/test_browser_sessions.py`**: live test of the whole session cycle — open, click, type, select, scroll, read a field back, navigate, screenshot, close — against a real page served over HTTP, checking that the session survives between calls and that the capture is a real picture rather than a blank rectangle.
- **`workspace/audit/test_vision_pipeline.py`**: live proof that a screenshot reaches a model — a browser screenshot is queued, put into a user message and sent to `gemini-3.1-flash-lite`, `nemotron-3.5-super-vl-120b-a12b` and `minimax-m3.1-flash`, all of which read a number that exists only in the picture.
- **`workspace/audit/test_e2e_browser_screenshot.py`**: live proof through the real `ask_ai()` loop. The page paints its number onto a `<canvas>`, so it exists only in the rendered picture, and the raw HTTP shortcuts are removed for the turn — a model that reports the number has genuinely seen the screenshot.

## [3.2.0] - 2025-10-08

### Added
- **Structural shell parser** (`core/shell_parse.py`): New module that parses shell commands structurally and returns the source text of every simple command it contains — including those nested inside `for`/`while`/`until`/`if`/`case` blocks, `{ }` groups, subshells, function bodies, and `$( )` / backtick substitutions. The permission gate uses it to inspect each command individually instead of guessing from keywords.
- **Shell runner with per-stage timeouts** (`core/shell_runner.py`): New module that runs shell commands with a **per-stage timeout** and guaranteed process-tree termination. Command chains (`a && b`, `a; b`, `a | b`) are split with a quote-aware, compound-aware parser, and every external stage is wrapped in GNU `timeout` so each stage gets its own budget instead of sharing one. On expiry the whole process tree is killed via `killpg` + a `/proc` session sweep.
- **Chain-wide timeout ceiling**: The `shell` tool gained a `total_timeout` parameter — a ceiling for the **whole chain**, independent of how many stages it has. Both are now reported distinctly: a stage timeout says so, a chain ceiling says "chain-wide limit".
- **Persistent session memory** (`core/session_memory/`): New module providing persistent conversation memory across sessions with:
  - `SessionMemory` class for storing/retrieving conversation chunks with embeddings
  - Automatic embedding generation and similarity search
  - Integration with context manager for seamless memory loading
  - CLI commands: `/session list`, `/session search`, `/session load`, `/session clear`
- **UI: Color-coded tool calls** (`core/llm_client.py`): Tool calls now display with per-tool muted colors:
  - `shell` (EXEC) → Green
  - `read_file` (READING FILE) → Blue
  - `write_file` (EDITING FILE) → Cyan
  - `find_replace` (FIND REPLACE) → Magenta
  - `manage_todos` (TODO) → Yellow
  - Other tools → Gray
  In expanded mode, `[OUTPUT]` label and tool output body also use the tool's muted color; `[TOOL DONE]`/`[TOOL ERROR]` use the tool's main color.
- **New system tools** (`tools/wrapper_*.py`):
  - `get_hostname` / `get_uptime` → system hostname and uptime
  - `list_sensors` / `get_sensor_data` → Termux sensor access (accelerometer, gyroscope, light, proximity, etc.)
- **New model slots** (`core/models.py`): Added NVIDIA `minimax-m3.1-flash` and `deepseek-v4.1-flash` model entries.
- **Comprehensive test suites** (shipped in-repo):
  - `tests/test_shell_parse.py` (194 tests) — structural parser coverage
  - `tests/test_shell_runner.py` (293 tests) — shell runner behavior, timeouts, pipelines
  - `tests/test_permissions.py` (160 tests) — permission gate edge cases
  - `core/session_memory/test_session_memory.py` — session memory unit tests

### Changed
- **Shell timeout semantics**: The `shell` tool's `timeout` is now applied per command in a chain rather than to the chain as a whole, and every process spawned by a command is terminated with it. The tool description and the dispatch default (`30` instead of `0`) were updated to match.
- **Permission gate: structural instead of textual**: The gate used to cut a command at every `;`, `&&`, `||` and newline, which tore compound blocks apart — the cut landed inside the block and the segment's command word became a shell keyword (`do`, `then`, …) instead of the command that runs. It now parses the command and checks every simple command it contains.
- **Single permission-module instance**: `core/tools.py` imported the gate as a top-level `permissions` module while three other call sites used `from core import permissions`, so the running app loaded **two** independent copies of the same file with separate module state. The import is now consistent.
- **Monotonic clocks for durations and deadlines**: `core/tools.py` (port/CDP wait loops) and `orchestration/worker.py` now measure elapsed time with `time.monotonic()` instead of `time.time()`. The wall clock can jump on Android (system suspend / time sync), which made deadlines fire early and inflated reported durations.
- **Provider URLs**: `ask_ai_simple()` and `delegate_subtask()` read their base URL from `core/models.py` `PROVIDERS` instead of hardcoding them, so provider fixes propagate.
- **Tab completion**: Now only offers commands that actually exist.

### Fixed
- **Permission gate blind to compound blocks**: `for i in 1 2 3; do rm -rf $HOME/x; done`, `if true; then rm -rf /tmp/y; fi`, `while read l; do rm -rf $l; done`, `case $x in a) rm -rf /tmp/c ;; esac`, `{ rm -rf /tmp/g; }` and `( rm -rf /tmp/s )` all bypassed the gate. The destructive command inside the block is now inspected, and the gate reports the offending command rather than the keyword.
- **Four more permission bypasses of the same class**: Leading `NAME=value` assignments hid the command (`FOO=1 rm -rf /tmp/env`); wrapper commands ran another command behind the gate (`command rm -rf …`, `env FOO=1 rm -rf …`, `xargs rm -rf …`, `nohup rm -rf …`, `timeout 30 rm -rf …`); command substitutions executed unchecked (`echo $(rm -rf /tmp/x)`, `` echo `rm -rf /tmp/x` ``); and the right-hand side of a pipe or background job was never inspected (`ls | tee /tmp/out`, `sleep 1 & rm -rf /tmp/x`).
- **`$VAR` in a path was never resolved**: `rm -rf $HOME/x` looked like a relative path inside the project root and was waved through; paths are now expanded before the location check.
- **`api.keys` could be smuggled past the gate**: The reference was only looked for in the individual segments, so `for f in config/api.keys; do cat $f; done` slipped through. The reference is now checked against the whole command, in every mode.
- **Inline interpreter code was only pattern-matched**: `bash -c "rm /tmp/x"` passed because the pattern list only looked for the recursive form; the inline code is now parsed and each command in it is checked.
- **Parser could be used as a denial-of-service vector**: Every nesting level re-parsed the text inside it, so a deeply nested command substitution was quadratic in the length of the command (7s for 3,200 levels). Delimiters are now matched in a single pass and substitution depth is limited — 246ms for the same input.
- **Orphaned shell processes**: On timeout the old `shell()` called `Popen.kill()`, which signalled only the `bash` process — every process it spawned survived, reparented to init, burning battery and still writing files. The whole tree (process group + a `/proc` session sweep) is now terminated.
- **Shell tool hanging past its timeout**: The old `shell()` called `communicate()` after the kill, which blocks until every pipe holder exits, so a grandchild could keep the tool call alive for minutes. Output is now read on background threads and the call always returns on time.
- **A stage timeout could be silently swallowed**: GNU `timeout` exits with 124, but the chain's exit status hid it — `sleep 300 || echo recovered`, `sleep 300 ; echo after` and `sleep 300 | cat` all finished with status 0, so the tool reported success for a command it had actually killed. A DEBUG trap now observes every command's status (and `${PIPESTATUS[0]}` for the left stage of a pipeline), so a timeout is reported no matter which operator follows it.
- **Orchestration worker could hang forever**: `orchestration/worker.py` ran tasks with `subprocess.run()` and no timeout; a stuck command blocked the orchestrator indefinitely. Tasks are now bounded by `TASK_TIMEOUT` and report a `timeout` status.
- **`sleep_mode()` crashed on every call** with `NameError: BASE_DIR` (it used an undefined name instead of `paths.ROOT`).
- **11 advertised tools always raised `NameError`**: `get_contacts`, `get_contact_by_id`, `list_sensors`, `get_sensor_data`, `set_wallpaper`, `take_photo`, `record_video`, `record_audio`, `pick_file`, `share_file` and `share_text` were in the tool schema and the dispatch table but were never importable.
- **Phantom `tools_core` module**: Five call sites imported a module that never existed, and the bare `except ImportError` swallowed it — silently disabling progressive chunk summarisation, all WhatsApp auto-replies and the WhatsApp log.
- **HTTP 400 exhausted the whole key pool**: An invalid request was retried against every key and marked healthy keys as exhausted. It now skips the model immediately.
- **`generate_image()` always failed**: 4 of the 6 model IDs returned 404 (hiding the real error behind a bogus "model not found"), and the response parser only handled one of the two response shapes the API returns.
- **Piped stdin crashed the CLI** with `termios.error`; a corrupt `config.json` killed the chat loop every turn; `list_sensors` returned garbage; the WhatsApp log stored sender id and name in swapped fields.
- **Permissions duration regex**: Now accepts `MM:SS` / `HH:MM:SS` formats in addition to bare seconds.

## [3.0.0]

### Added
- **`core/shell_runner.py`**: new module that runs shell commands with a **per-stage timeout** and guaranteed process-tree termination. Command chains (`a && b`, `a; b`, `a | b`) are split with a quote-aware, compound-aware parser, and every external stage is wrapped in GNU `timeout` so each stage gets its own budget instead of sharing one.
- **`core/shell_parse.py`**: new module that parses a shell command *structurally* and returns the source text of every **simple command** it contains — including the ones nested inside `for`/`while`/`until`/`if`/`case` blocks, `{ }` groups, subshells, function bodies and `$( )` / backtick substitutions. The permission gate uses it to inspect each command on its own instead of guessing from a keyword.
- **Chain-wide timeout ceiling**: the `shell` tool gained a `total_timeout` parameter — a ceiling for the **whole chain**, independent of how many stages it has. Without it the ceiling is derived from the per-stage budget (one budget per stage, capped), and both are now reported distinctly: a stage timeout says so, a chain ceiling says "chain-wide limit".
- **In-repo test suites**: `tests/test_shell_parse.py` and `tests/test_permissions.py` ship with the repository, so the shell parser and the permission gate are covered by the code that is actually pushed to git.
- **Agent Notifications**: New `notify` config option in `config/config.json` (default: `true`). When enabled, sends a system notification via `termux-notification` after agent tasks complete:
  - `/agent auto` loop completion
  - `/agent [prompt]` inline agent task completion
  - Persistent agent mode task completion
- **Status bar cleanup**: added the status bar. format: `EXP | AUTO | VOICE | 0 msg | OFF | 11:53:40`
- **Config validation**: Added automatic validation and migration of config keys on startup
- **Config update helper**: New `_update_config()` function for atomic config writes with fresh reads
- **Platform wrapper re-exports**: `core/tools.py` now re-exports the `tools/wrapper_*.py` functions explicitly, so every advertised tool route resolves to a real callable.
- **Sub-AI tool registry**: a single `_SUB_TOOL_FUNCS` registry now drives both the tools advertised to a delegated sub-AI and the tools it can actually execute, so a sub-AI can no longer be offered a tool whose dispatch would reject it.
- **Regression suites**: `workspace/audit/test_shell_timeout.py` (21 checks) and `workspace/audit/test_shell_semantics.py` (14 checks), both runnable under pytest and standalone.
- **In-repo test suite**: `tests/test_shell_runner.py` (25 checks, pytest) now ships with the repository, so the new shell runner is covered by the code that is actually pushed to git.

### Changed
- **Shell timeout semantics**: the `shell` tool's `timeout` is now applied per command in a chain rather than to the chain as a whole, and every process spawned by a command is terminated with it. The tool description and the dispatch default (`30` instead of `0`) were updated to match.
- **Permission gate: structural instead of textual**: the gate used to cut a command at every `;`, `&&`, `||` and newline, which tore compound blocks apart — the cut landed inside the block and the segment's command word became a shell keyword (`do`, `then`, …) instead of the command that runs. It now parses the command and checks every simple command it contains.
- **Single permission-module instance**: `core/tools.py` imported the gate as a top-level `permissions` module while three other call sites in the same file used `from core import permissions`, so the running app loaded **two** independent copies of the same file with separate module state. The import is now consistent.
- **Monotonic clocks for durations and deadlines**: `core/tools.py` (port/CDP wait loops) and `orchestration/worker.py` now measure elapsed time with `time.monotonic()` instead of `time.time()`. The wall clock can jump on Android (system suspend / time sync), which made deadlines fire early and inflated reported durations.
- **Status bar**: Simplified from `EXP | AUTO | VOICE | 0 msg | OFF | 11:53:40`
- **Config writes**: All config updates now use `_update_config()` for atomic operations and race condition prevention
- **Provider URLs**: `ask_ai_simple()` and `delegate_subtask()` read their base URL from `core/models.py` `PROVIDERS` instead of hardcoding them, so provider fixes propagate.
- **Tab completion**: now only offers commands that actually exist.

### Fixed
- **The permission gate was blind to compound blocks**: `for i in 1 2 3; do rm -rf $HOME/x; done`, `if true; then rm -rf /tmp/y; fi`, `while read l; do rm -rf $l; done`, `case $x in a) rm -rf /tmp/c ;; esac`, `{ rm -rf /tmp/g; }` and `( rm -rf /tmp/s )` all bypassed the gate, because the segment's command word was the block keyword. The destructive command inside the block is now inspected, and the gate reports the offending command rather than the keyword.
- **Four more permission bypasses of the same class**: a leading `NAME=value` assignment hid the command (`FOO=1 rm -rf /tmp/env`); wrapper commands ran another command behind the gate (`command rm -rf …`, `env FOO=1 rm -rf …`, `xargs rm -rf …`, `nohup rm -rf …`, `timeout 30 rm -rf …`); a command substitution executed unchecked (`echo $(rm -rf /tmp/x)`, `` echo `rm -rf /tmp/x` ``); and the right-hand side of a pipe or a background job was never inspected (`ls | tee /tmp/out`, `sleep 1 & rm -rf /tmp/x`).
- **`$VAR` in a path was never resolved**: `rm -rf $HOME/x` looked like a relative path inside the project root and was waved through; paths are now expanded before the location check.
- **`api.keys` could be smuggled past the gate**: the reference was only looked for in the individual segments, so `for f in config/api.keys; do cat $f; done` slipped through — the word list is not a command of its own. The reference is now checked against the whole command, in every mode.
- **Inline interpreter code was only pattern-matched**: `bash -c "rm /tmp/x"` passed because the pattern list only looked for the recursive form; the inline code is now parsed and each command in it is checked.
- **The parser could be used as a denial-of-service vector**: every nesting level re-parsed the text inside it, so a deeply nested command substitution was quadratic in the length of the command (7s for 3 200 levels). Delimiters are now matched in a single pass and the substitution depth is limited — 246ms for the same input.
- **Orphaned shell processes**: on timeout the old `shell()` called `Popen.kill()`, which signalled only the `bash` process — every process it spawned survived, reparented to init, burning battery and still writing files. The whole tree (process group + a `/proc` session sweep) is now terminated.
- **Shell tool hanging past its timeout**: the old `shell()` called `communicate()` after the kill, which blocks until every pipe holder exits, so a grandchild could keep the tool call alive for minutes. Output is now read on background threads and the call always returns on time.
- **A stage timeout could be silently swallowed**: GNU `timeout` exits with 124, but the chain's exit status hid it — `sleep 300 || echo recovered`, `sleep 300 ; echo after` and `sleep 300 | cat` all finished with status 0, so the tool reported success for a command it had actually killed. A DEBUG trap now observes every command's status (and `${PIPESTATUS[0]}` for the left stage of a pipeline), so a timeout is reported no matter which operator follows it.
- **Orchestration worker could hang forever**: `orchestration/worker.py` ran tasks with `subprocess.run()` and no timeout; a stuck command blocked the orchestrator indefinitely. Tasks are now bounded by `TASK_TIMEOUT` and report a `timeout` status.
- **`sleep_mode()` crashed on every call** with `NameError: BASE_DIR` (it used an undefined name instead of `paths.ROOT`).
- **11 advertised tools always raised `NameError`**: `get_contacts`, `get_contact_by_id`, `list_sensors`, `get_sensor_data`, `set_wallpaper`, `take_photo`, `record_video`, `record_audio`, `pick_file`, `share_file` and `share_text` were in the tool schema and the dispatch table but were never importable.
- **Phantom `tools_core` module**: five call sites imported a module that never existed, and the bare `except ImportError` swallowed it — silently disabling progressive chunk summarisation, all WhatsApp auto-replies and the WhatsApp log.
- **HTTP 400 exhausted the whole key pool**: an invalid request was retried against every key and marked healthy keys as exhausted. It now skips the model immediately.
- **`generate_image()` always failed**: 4 of the 6 model IDs returned 404 (hiding the real error behind a bogus "model not found"), and the response parser only handled one of the two response shapes the API returns.
- **Piped stdin crashed the CLI** with `termios.error`; a corrupt `config.json` killed the chat loop every turn; `list_sensors` returned garbage; the WhatsApp log stored sender id and name in swapped fields.
- Config persistence race conditions between different modules

---

## [1.0.0] - 2024-XX-XX

### Added
- Initial release of Termux-AI (Orion)
- Multi-provider LLM fallback (Google Gemini, OpenRouter, Groq, NVIDIA)
- Tool use: `run_code`, `read_file`, `write_file`, `web_scrape`, `save_memory`, `retrieve_memory`, `index_files`, `intermediate_print`, `sleep_mode`
- Enhanced tool suite: `search_in_files`, `list_directory`, `search_files`, `rename_file`, `delete_file`, `http_request`, `get_datetime`
- Chunk-based context memory with progressive compression
- Persistent two-tier RAG memory system
- Agentic execution layer (Supervisor → Worker → Critic)
- Orchestration framework (multi-process task delegation)
- Self-correction with automatic retry
- Voice I/O (STT via Termux-STT, TTS via edge-tts)
- WhatsApp integration (via Termux-WP)
- Autonomous mode (opt-in)
- Advanced LLM client with model slots, error handling, reasoning budget management

---

## Template for Future Releases

## [X.Y.Z] - YYYY-MM-DD

### Added
- Feature descriptions

### Changed
- Changes to existing functionality

### Deprecated
- Soon-to-be removed features

### Removed
- Removed features

### Fixed
- Bug fixes

### Security
- Security improvements

---

## Appendix — Guides moved from the README

The README carries the general description, the usage guide and the license.
The detailed guides below were moved here from it and describe how the
current release behaves.

**Index**

- [Notifications](#notifications)
- [Permissions](#permissions)
- [Autonomous mode](#autonomous-mode)
- [Tool call display](#tool-call-display)
- [Browser & web](#browser--web)
- [Session log](#session-log)
- [Sessions](#sessions)
- [Context memory](#context-memory)
- [Plugins](#plugins)
  - [Pairing WhatsApp](#pairing-whatsapp)
  - [Connecting a Google account](#connecting-a-google-account)
  - [Where the credentials live](#where-the-credentials-live)

### Notifications

When `notify: true` in `config/config.json`, a system notification is sent via `termux-notification`.

**When the AI waits for you** — the runtime blocks on `input()`, and on a phone
the terminal is usually in the background, so nothing on screen says that
something is being asked. Each of those moments pushes its own notification:

| The AI is… | Notification title | The body carries |
|---|---|---|
| asking for permission to run something | `Termux-AI: Permission needed` | every command in the batch and the reason for it |
| waiting for a yes/no confirmation | `Termux-AI: Confirmation needed` | the question and which key Enter answers |
| waiting for an answer to a question | `Termux-AI: Question` | the question and the options, if there are any |

The permission prompt, the `confirm` tool and the `ask_user` tool are the three
places that block, so those are the three places that notify.

**When an agent task finishes** — after `/agent auto` completes its loop,
`/agent [prompt]` finishes an inline task, or persistent agent mode completes
a task, the notification says "Termux-AI Agent — Agent task completed".

Switch it without touching the file:

```
YOU > /notify true      # on — and a test notification proves the plumbing
YOU > /notify false     # off — the AI stops pinging you while it waits
YOU > /notify toggle    # flip it (reads the current state from disk first)
YOU > /notify status    # what is it doing right now?
```

`/notify status` reads `config/config.json` at that moment, so it reports the
state the runtime is actually in — even if the file was edited by hand while
the session was running. An unrecognised argument (`/notify wat`) shows the
usage instead of being sent to the model as a chat message.

To disable it permanently: set `"notify": false` in `config/config.json`.
A missing Termux:API package is not an error — the notification is simply
skipped, and the runtime carries on.

### Permissions

Every shell command is checked before it runs, and anything the checker is not sure about is put to you first:

```
[PERMISSION] The AI wants to run:
  cd /tmp
  Reason: working-directory change via 'cd' requires explicit permission
  Allow all listed actions? [y/n]
```

The gate knows two kinds of thing:

**Commands.** Writes into `core/` or `Termux-STT/`, changes of working directory, commands on the forbidden list, and anything else the checker flags.

**Files that hold a secret.** `core/confidential.py` decides this from two independent signals — the **name** (`api.keys`, `credentials.json`, `.env`, `id_rsa`, `secrets.yaml`, anything inside `.ssh/` or a folder called `keys/`) and the **content** (a PEM private-key block, a provider token format, a JWT, an `Authorization: Bearer` header, a secret-shaped name bound to a real value, a file that is mostly high-entropy blobs). The gate tells you *which* signal fired and where, so the question is answerable:

```
[PERMISSION] Reading core/secret-notes.txt needs approval:
  its content holds a Google API key (line 97)
```

The content signal detects the **shape** of a credential, not the words around it — a manual that mentions `--password=secret123`, a template with `your-api-key-here`, and a file that calls itself *public* are all left alone.

Two rules keep it honest:

- **In autonomous mode the gate refuses instead of asking.** There is nobody at the keyboard to answer, and a prompt that waits forever would hang a background worker. A refusal is the same answer without the trap.
- **A *write* is judged by the file's name only.** Overwriting a scratch file that happens to hold an old key is not a leak.

`search_in_files` and `index_files` skip confidential files and report how many they skipped, so a grep is not a way around the gate — and uploads and shares go through it too, so a credential cannot leave the device unnoticed.

The mode is stated at the top of every request ("Autonomous mode is OFF — the gate is active"), so the model knows the rules before it hits them.

### Autonomous mode

```
YOU > /autonomous on       # bypass the permission layer entirely
YOU > /autonomous off      # restore normal permission gating (default)
YOU > /autonomous status   # check which mode is currently active
```

While autonomous mode is on, `run_code` never asks for approval — not for writes into `core/`, not for commands on the forbidden list, nothing. It's **off by default**, and the setting persists in `config/config.json`. Turn it on only when you trust what you're about to have the agent do: there's no per-action confirmation left to catch a mistake once it's on.

### Tool call display

Every tool call prints to the terminal as it runs. Collapsed (the default) gives a one-line status per call; `Ctrl+O` / `/expand` reveals the full command or path plus the complete output.

The code a call shows is **syntax-highlighted**, with the same Pygments highlighter the markdown renderer uses for code blocks. A file's contents are highlighted with the lexer of *that file's* extension; a shell command — and the permission prompt — are always highlighted as **bash**.

The colour comes **without** the gutter box a fenced code block gets. That frame (`╭── lang ──` … `╰──`) belongs to the markdown renderer, where a code block is a self-contained object and the frame says where it begins and ends. Inside the running transcript it would repeat itself on every single call — and it would hide the very indentation the highlighter is there to show.

Running a command (`shell`) — collapsed:

```
[EXEC]
echo "step 1"
echo "step 2"
echo "step 3"
[TOOL DONE] (0.34s)
```

only the first three lines of the command are shown, and expanded shows the rest plus the full output:

```
[EXEC] | timeout=30
echo "step 1"
echo "step 2"
echo "step 3"
[OUTPUT]
step 1
step 2
step 3
[TOOL DONE] (0.34s)
```

Editing a file (`write_file`) / reading one (`read_file`) — collapsed shows nothing but the bare tag:

```
[EDITING FILE]
[TOOL DONE] (0.08s)
```

expanded — the content that is about to be written is highlighted with the lexer of the **target file**:

```
[EDITING FILE] core/llm_client.py | mode: overwrite | lines: 10-25
content:
def ask_ai(prompt):
    return client.chat(...)
[OUTPUT]
Successfully wrote 42 characters to core/llm_client.py.
[TOOL DONE] (0.08s)
```

A read brings the file's own source back, highlighted with the lexer of **that file**. The line numbers stay outside the colouring, so the indentation of the source survives the highlighter:

```
[READING FILE] core/llm_client.py | lines: all
[OUTPUT]
10| def ask_ai(prompt):
11|     return client.chat(...)
[TOOL DONE] (0.08s)
```

Replacing text in a file (`find_replace`) is coloured the same way: the two patterns are highlighted with the lexer of the **target file**, and the lines the edit actually changed come back in colour underneath the result:

```
[FIND REPLACE] core/llm_client.py | case-sensitive: True
find:
old_name = 1
replace:
new_name = 1
[OUTPUT]
Successfully replaced 1 occurrence in core/llm_client.py (at lines 42).
42| new_name = 1
[TOOL DONE] (0.08s)
```

The permission prompt highlights the command it is asking about the same way:

```
[PERMISSION] The AI wants to run:
  cd /tmp
  Reason: working-directory change via 'cd' requires explicit permission
  Allow all listed actions? [y/n]
```

Every other tool follows the same shape — `[TOOL_NAME]` collapsed, every one of its arguments plus a full `[OUTPUT]` block expanded — and a failed call closes with `[TOOL ERROR] (Xs)` instead of `[TOOL DONE]`. This is presentation only: the model always receives the complete tool output regardless of what the terminal happens to be showing.

Expanded shows **all** of a call, not a summary:

- `write_file` shows the path, the mode, the affected line range **and the content being written**.
- `find_replace` shows the path, the **complete** find and replace text, and the changed lines.
- `shell` shows the whole command and the timeout budget.
- Every other tool shows all of its arguments, one per line.

#### Delegation

A delegated sub-task shows the whole hand-over in expanded mode — the manager's command, the context it supplied, the tools the sub-AI may use, the iteration budget and the system prompt — followed by every tool call the sub-AI makes (with its arguments) and the output each call returned:

```
[DELEGATE COMMAND] intelligence=high iterations=5
[DELEGATE TASK]
    Audit the shell parser
[DELEGATE CONTEXT]
    core/shell_parse.py holds the parser
[DELEGATE TOOLS] read_file, search_in_files, shell
[DELEGATE TOOL] shell
    {
      "bash": "grep -n parse core/shell_parse.py"
    }
[DELEGATE RESULT] shell
    42:def parse(command):
```

### Browser & web

Two tools read the web:

| Tool | What it does |
|---|---|
| `browse_web` | One-shot: open a URL, read it, close it. |
| `browser` | A **persistent session** — `open` returns a short id (`b1`), and every later call works on the same live page (scroll position, cookies, half-filled forms). |

The page comes back as **Markdown**, not a wall of text: headings stay headings, lists stay lists, tables stay tables, links keep their target, and the furniture nobody reads — nav bars, footers, cookie banners, hidden panels — is dropped before the conversion starts.

The `search` argument finds **one** element and returns it together with everything inside it. The query may be a class name (a class written with spaces, `weather data`, matches an element carrying all of those classes), an id, a tag name (`div`, `a`) or a full CSS selector (`#results .row`).

**The page is read when it is ready.** Both tools wait for the DOM to settle (1.5 s of quiet, hard cap 10 s) instead of trusting the load event — a search engine reports "loaded" while the results are still arriving.

**Screenshots are opt-in.** `screenshot=true` (default false) captures the viewport. An unasked-for screenshot is never taken, never attached to the reply, and can never move the turn to a different model.

**Never guess where a button is.** The `find` action lists every visible button, link and form field with the label a human would read and a ready-to-use CSS selector. A click is then aimed by `text`, `index` or `selector`, and the position is resolved against the live DOM at the moment of the click.

Requires Chromium (`pkg install chromium`). Without it the tools fall back to a no-JS scraper that answers in the same Markdown shape.

The Chromium profile and the screenshots live under `workspace/` (`.browser/`, `screenshots/`) — `/tmp` is not writable on Termux. Only the 60 most recent screenshots are kept.

### Session log

Everything the runtime does is appended to `logs/log.txt` **as it happens** — the user's message, the model's reasoning, every tool call with its full arguments, every tool result with its full output, the delegation traffic and the final replies.

Each write is flushed immediately, so a tool call is in the log *while it is still running*, not after the turn ends:

```
$ tail -f logs/log.txt
[2026-11-03 16:57:19] [session]
    session started (pid 24460) — live log: .../logs/log.txt
[2026-11-03 16:57:19] [user] input | chat
    Use the get_datetime tool to tell me the current date and time
[2026-11-03 16:57:26] [reasoning] ollama/beam:cloud
    I need to call the get_datetime tool to find out the current date and time.
[2026-11-03 16:57:26] [tool:call] get_datetime
[2026-11-03 16:57:26] [tool:result] get_datetime (0.00s)
    Local Time : 2026-11-03 16:57:26
    Day of Week: Tuesday
[2026-11-03 16:57:28] [reply] final
    It's Tuesday, November 03, 2026 at 4:57 PM IST.
```

If the session is cut short mid-turn, the log still shows exactly what was being done — the last tool call is on disk with its arguments, and the result is simply missing.

The file is capped at **1,000,000 lines**. When it grows past that, the oldest lines are dropped, oldest first, so the log keeps the most recent history instead of eating the device's storage. The trim streams the file through a temporary copy and swaps it in atomically, so a reader tailing the log never sees a half-written file.

### Sessions

```
YOU > /session list         # saved sessions, rendered as a readable list
YOU > /session save         # save the current conversation
YOU > /session resume <id>  # continue a saved session
YOU > /session new          # close the current conversation, keep everything else
YOU > /session delete <id>  # remove a saved session
```

`/session new` is the `/clear` of Termux-AI: the chat history, the agent history and the chunk context the model is fed go away, and the next message starts from a blank slate. It deliberately does **not** re-run the startup UI (no banner, no status row) and does not touch the mode (`/agent` stays in agent mode), the preferences, the display state or the plugins.

The wipe is durable: the chunk store is not deleted, a **context boundary** is moved forward and persisted (`data/context_session.json`), so the closed conversation stops being injected into every request and does not come back after a restart — while the chunks themselves stay retrievable with `retrieve_chunk`, so the model can still dig out earlier work when you ask about it. The session draft is archived as a normal saved session rather than dropped.

### Context memory

Every conversation turn is stored as a numbered chunk in `logs/chunks.jsonl`. The active context window always stays small:

```
[system] Chunk 1: <one-line summary>
[system] Chunk 2: <micro summary>
[system] Chunk 3: <short summary>
[user / assistant / tool]  ← raw chunk N-1
[user / assistant / tool]  ← raw chunk N  (most recent)
```

Older chunks are compressed progressively in a background thread. The model can call `list_chunks` and `retrieve_chunk` to pull full raw history when needed.

When the assembled context no longer fits the model's window, the oldest passes are compressed into a digest and the **raw text is archived on disk** (`logs/context_archive.jsonl`). A marker in the conversation names the archive id, so the model can pull the original back with `retrieve_archive` and `list_archives` — the digest is a summary, the archive is the evidence.

### Plugins

Plugins add whole capability groups, and each one can be switched on or off
independently. Two kinds exist:

- **Local plugins** — `whatsapp` pairs on the device, so it needs no account
  handshake. Enabling it also **starts what it needs to run**: the Termux-WP
  node gateway (`bot.js`) is launched for you, so the WhatsApp tools work
  right away instead of failing with "connection refused". A gateway that
  dies is restarted automatically, and an orphaned browser holding the
  WhatsApp profile is cleared before the next start.
- **Account plugins** — `gmail`, `google_calendar`, `google_drive`. Enabling
  one is only *half* the job: the account still has to grant access before the
  tools become usable.

```bash
/plugin                      # show every plugin and its state
/plugin status gmail         # one plugin in detail
/plugin status whatsapp      # …including whether this device is paired
/plugin setup gmail          # connect the account (shows the URL to approve)
/plugin setup whatsapp       # pair this device (shows the QR — once)
/plugin enable gmail         # enable — and start the permission request
/plugin enable whatsapp      # enable — and start the Termux-WP gateway
/plugin disable gmail        # stop offering its tools
/plugin disconnect gmail     # revoke the stored Google access
```

The plugin manager itself (`manage_plugin`) is always in the assistant's tool
list, and a plugin's tools join that list the moment it is enabled — no
restart, no repeat of the request.

You can also just ask: *"turn on Gmail"* — the assistant calls `manage_plugin`
and hands you the link.

#### Pairing WhatsApp

The WhatsApp session is paired by scanning a QR code, and that code is a live
secret — whoever scans it gets read/write access to your account. So the
plugin never prints it on its own: it is captured, and drawn **only** when you
ask for it.

```bash
/plugin setup whatsapp       # the pairing code appears on your screen, once
```

If the device is **already paired** and you ask for the code again, there is no
code to give — a re-pair is what you are after — so the plugin stops the
gateway and switches itself off instead. Run `/plugin enable whatsapp` to bring
it back.

An unpaired gateway is silent: it does not reprint the code while you are
chatting, and it does not announce that it connected or print your number.
`/plugin status whatsapp` tells you the pairing state when you ask for it.

#### Connecting a Google account

```bash
/plugin setup gmail
```

That prints a URL. Open it **in the browser on this device**, sign in with the
account you want to connect, and approve the permissions:

```
┌─ Gmail setup — Google OAuth ─────────────┐
  Open this URL in the browser on this device —
  the approval is sent straight back to Termux-AI:
  https://accounts.google.com/o/oauth2/v2/auth?...
  Sign in and approve the requested permissions.
  (waiting for the approval… press Ctrl+C to abort)
```

Termux-AI runs a throwaway local web server and Google sends the approval
straight back to it, so nothing has to be copied. If you approve on another
device instead, the redirect cannot reach this one — copy the address-bar URL
(it contains `?code=…`) and paste it back; that works too.

Once you approve, the token is stored and the Gmail tools become visible to
the model.

**You need a Google OAuth client first (about 2 minutes, one time):**

1. **OAuth consent screen** — <https://console.cloud.google.com/auth/overview>.
   Choose **External**, fill in the app name and a support email, and add your
   own Google account as a **test user** (test users can approve sensitive
   scopes without waiting for a review).
2. **Enable the API** in the API library:
   - Gmail — <https://console.cloud.google.com/apis/library/gmail.googleapis.com>
   - Drive — <https://console.cloud.google.com/apis/library/drive.googleapis.com>
   - Calendar — <https://console.cloud.google.com/apis/library/calendar-json.googleapis.com>
3. **Create the client** — <https://console.cloud.google.com/auth/clients> →
   *Create credentials → OAuth client ID* → application type **Desktop app**.
   > **Do not pick "TVs and Limited Input devices".** That client type only
   > supports the device-code flow, which cannot request the Gmail, Calendar or
   > Drive scopes, and Google blocks the local redirect for it — you get
   > *"Access blocked: … request is invalid"*. A **Desktop app** client is the
   > one that supports the local redirect Termux-AI uses.
4. **Copy the Client ID and Client secret** from the same page
   (<https://console.cloud.google.com/auth/clients>). The next
   `/plugin setup gmail` asks for them, or you can export them instead so they
   never touch the repo:

```bash
export GOOGLE_CLIENT_ID="..."
export GOOGLE_CLIENT_SECRET="..."
```

Reference: [Desktop app flow](https://developers.google.com/identity/protocols/oauth2/native-app) ·
[device flow for TVs](https://developers.google.com/identity/protocols/oauth2/limited-input-device) ·
[all scopes](https://developers.google.com/identity/protocols/oauth2/scopes) ·
[why the local redirect works for Desktop clients only](https://developers.google.com/identity/protocols/oauth2/resources/loopback-migration)

#### Where the credentials live

| File | Contents | Permissions |
|---|---|---|
| `config/google_oauth.json` | OAuth client id + secret | `0600`, permission-gated |
| `data/google_tokens/<service>.json` | access + refresh tokens | `0600`, permission-gated |
| `data/google_pending_auth.json` | in-flight PKCE verifier | `0600`, permission-gated |

All three are treated like `config/api.keys`: they are protected in every
permission mode, including autonomous, and are git-ignored. Tokens are never
printed — `/plugin status` reports the connected *account*, not the token.

If a plugin is enabled but the account is not connected, the tools stay hidden
from the model and a call returns an explicit message naming the command to
run — instead of failing in a way that looks like a bug.
