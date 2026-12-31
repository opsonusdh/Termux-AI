# Termux-AI - Orion

A modular, self-correcting autonomous AI agent for Termux. Orion runs entirely on-device, uses free cloud LLM APIs for inference, and exposes a terminal chat loop with tool use, persistent memory, voice I/O and a full agentic execution layer.

**Version: 3.8.0.** The [changelog](CHANGELOG.md) covers headless one-shot mode (`python core -p`), scheduled `/cron` jobs, the built-in GitHub plugin, MCP OAuth, `/undo`, `/usage` and `/export`, read-only plan mode, lifecycle hooks and delegate profiles — on top of the existing browser interface, live previews and voice I/O.

## Star History

<a href="https://www.star-history.com/?repos=opsonusdh%2Ftermux-ai&type=date&legend=bottom-right">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=opsonusdh/termux-ai&type=date&theme=dark&legend=bottom-right" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=opsonusdh/termux-ai&type=date&legend=bottom-right" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=opsonusdh/termux-ai&type=date&legend=bottom-right" />
 </picture>
</a>

---

## Index

1. [Requirements](#requirements)
2. [Setup](#setup)
3. [Usage](#usage)
   - [Chat & agent mode](#chat--agent-mode)
   - [Browser interface](#browser-interface)
   - [Commands](#commands)
   - [Voice mode](#voice-mode)
   - [WhatsApp](#whatsapp)
   - [Plugins](#plugins)
   - [Notifications](#notifications)
   - [Configuration](#configuration)
   - [API keys](#api-keys)
4. [Features at a glance](#features-at-a-glance)
5. [Documentation & history](#documentation--history)
6. [License](#license)

---

## Requirements

| Dependency | Install |
|---|---|
| Python 3.10+ | `pkg install python` |
| Rust / cmake / clang | `pkg install rust cmake clang which` |
| `openai` SDK | `pip install openai` |
| `httpx` | `pip install httpx` |
| `beautifulsoup4` | `pip install beautifulsoup4` |
| `requests` | `pip install requests` |
| `jsonschema` | `pip install jsonschema` |
| `pygments` | `pip install pygments` |
| Flask, Flask-Sock, simple-websocket, Mistune, Bleach (browser interface) | `pip install flask flask-sock simple-websocket mistune bleach` |
| Node.js (WhatsApp) | `pkg install nodejs` |
| Chromium (browser tools) | `pkg install chromium` |
| `prompt_toolkit` (optional) | `pip install prompt_toolkit` |
| `edge-tts` + `mpv` (spoken output, optional) | `pip install edge-tts` · `pkg install mpv` |
| [Termux-STT](https://github.com/opsonusdh/Termux-STT) (speech input, optional) | see repo |
| [Termux-WP](https://github.com/opsonusdh/Termux-WP) (WhatsApp, optional) | see repo |

---

## Setup

```bash
git clone https://github.com/opsonusdh/Termux-AI ~/Termux-AI
cd ~/Termux-AI
bash setup.sh
cp config/api.keys.template config/api.keys
nano config/api.keys   # fill in the providers you want to use
python core   # For terminal interface
python -m web   # For web interface
```

Free API keys: [Google AI Studio](https://aistudio.google.com/) • [Groq Console](https://console.groq.com/) • [NVIDIA NIM](https://build.nvidia.com/) • [OpenRouter](https://openrouter.ai/)

---

## Usage

### Chat & agent mode

`python core` starts the chat loop. `/agent` enables a persistent direct-agent conversation for coding, debugging, research and other multi-step work:

```text
YOU > /agent                 # enter direct agent mode
YOU > /agent fix the bug     # enter agent mode and handle this request now
YOU > /agent auto            # run the legacy Supervisor → Worker → Critic loop
YOU > /normal                # return to ordinary chat (/chat also works)
```

Direct agent mode keeps its own conversation history and adds engineering-specific instructions for inspection, implementation and verification. `/agent auto` is the project-task runner: tasks are initialized in normal chat with `initialize_project` and `add_subtask`, and persist across restarts.

When the agent works inside an external repository, an `AGENTS.md` or `CLAUDE.md` at that repo's root is picked up and appended to the system prompt (same convention as Claude Code, OpenCode, Codex and the rest).

### Headless one-shot

```bash
python core -p "summarize the changelog"        # one fresh turn, then exit
echo "task" | python core                       # piped stdin is a prompt too
python core --continue -p "and now the tests?"  # continue the active session
python core -p "fix the failing test" --agent   # one direct-agent turn
```

Exit codes: `0` answered, `1` the model call failed, `2` no prompt, `130` interrupted. A headless run sets `TERMUX_AI_HEADLESS=1`, so the permission gate refuses gated actions instead of waiting on a prompt nobody can answer. This is the primitive scripts, CI and `/cron` jobs build on.

### Automation hooks and schedules

`config/hooks.json` runs your shell commands around every tool call — `pre_tool_use` can veto a call (exit 2, stdout becomes the deny reason the model sees), `post_tool_use` observes results. The hook gets one JSON object (`event`, `tool`, `args`, and `result` for post hooks) on stdin.

`/cron add <job-id> <minutes> <prompt>` schedules the same headless one-shot through `termux-job-scheduler` (Android's JobScheduler does the waking; 15-minute minimum, survives reboots with `--persisted`). Output lands in `logs/cron/job_<id>.log`. `/cron list`, `/cron remove <id>` and `/cron clear` manage jobs.

### Browser interface

Run the Flask interface alongside or instead of the terminal UI:

```bash
cd ~/Termux-AI
python -m web
# Optional: choose another port
python -m web --port 5050
```

Open the printed loopback URL (normally `http://127.0.0.1:5000/`). The browser UI uses native Web Components, ES modules, dialogs, Popover, and streaming fetch. Python parses and sanitizes Markdown with Mistune and Bleach; there is no React, npm install, frontend build step, or browser Markdown library. Responses stream over SSE, while one authenticated WebSocket carries settings, activity, and session revisions without recurring HTTP polling.

- **Conversations:** The sidebar lists every `logs/session_*.json` record used by terminal session memory. Terminal and browser chats share the same IDs and JSON transcripts, with no Web/Terminal source labels or separate SQLite transcript. Sessions support resume, automatic titles (the question at first, then a short model-suggested name typed in over it after the first reply — a manual rename locks the title), rename, delete, and chat/agent mode.
- **Navigation and reading:** Desktop conversation and composer gutters are 10%, mobile gutters are 5%, and short user messages shrink to fit. The sidebar collapses on desktop and mobile, and its desktop width is resizable with a pointer or keyboard.
- **Answers and thinking:** Python-rendered Markdown, code blocks, tables, copy buttons, native reasoning, and working traces render in distinct channels. Expand thinking controls the default trace state.
- **Voice and notifications:** Listen once and Auto listen use browser speech recognition. Speak and speaker buttons use Termux-AI's configured cloud speech rotation with Edge TTS fallback, streamed to browser audio rather than MPV. Raw PCM uses Web Audio; compressed audio uses media playback. Notifications use the Notification API when the page is in the background.
- **Shared controls:** Speak, Auto listen, Notify, Expand thinking, speech provider, and Permission mode use the same configuration as the terminal.
- **Attachments:** On the host device, select existing files by absolute path without copying them. Remote browsers upload to private temporary storage under the shared `/uploadcap` limit. Images use a vision-capable model or the cloud vision describer (Moondream); oversized-image fallback is reported explicitly.
- **Live previews and motion:** `html-live` fences become sandboxed, network-isolated previews with adaptive height and fullscreen. The responsive composer, drawers, dialogs, toasts, and slash menu have reduced-motion fallbacks.

The server binds to loopback by default. To reach it from another device on a trusted network, use `python -m web --host 0.0.0.0`; the terminal prints a random token-protected launch URL. To choose the token yourself and include it in that URL, run:

```bash
python -m web --host 0.0.0.0 --token 1234abcd
```

Every flag is independent: `--host`, `--allow-remote`, `--trust-proxy`, `--token` and `--no-token` can be passed or omitted separately, and non-loopback binding no longer requires `--allow-remote` (the flag is accepted for compatibility and does nothing). Token precedence is `--token` > `ORION_WEB_TOKEN` > the default behavior (a random token for remote binding, no token on loopback). A non-empty `ORION_WEB_TOKEN` also enables authentication on loopback; pass `--no-token` to run with no token at all — even on a remote connection, which is unauthenticated and warned about in the terminal (`--token` and `--no-token` cannot be combined). Environment-configured tokens are never printed or added to the launch URL: open the printed URL and enter the configured token on the authentication page. Prefer the environment variable to keep a custom token out of shell history and the printed URL. Add `--trust-proxy` only behind a controlled reverse proxy that strips and rewrites forwarding headers. This is a lightweight local interface, not a public deployment server—an SSH tunnel is recommended for remote access.

Saved chats have canonical `/sessions/<id>/` links, `/sessions` opens the session library, and `/` starts an unsaved draft. Permission requests and questions wait in a per-chat FIFO; only the chat you are viewing displays its next prompt.

### Commands

| Command | Action |
|---|---|
| `/session list · save · resume <id> · new · delete <id> · draft` | Manage saved conversations; `new` starts a clean context |
| `/notify true · false · toggle · status` | Push a notification when the AI waits for you |
| `/autonomous on · off · semi · plan · full · full-trust · status · toggle` | Control the permission gate; `plan` is read-only (reads run, every mutation refused), `full` selects full-trust |
| `/uploadcap <size> · status` (or `/cap`) | Set or inspect the per-file remote-upload limit; `0` disables uploads |
| `/changethreshold <agent\|chat> <value> · status` | Set or inspect how many consecutive identical API errors a mode tolerates before switching models (chat 2, agent 10) |
| `/histcap <number> · status` (or `/hcap`) | Set or inspect how many entries the CLI history keeps; `0` keeps everything |
| `/spill <days> · status` | Set spilled-output retention; `0` disables age-based cleanup (the size cap still applies) |
| `/agent`, `/agent <request>` | Enter persistent direct agent mode, optionally with an immediate request |
| `/agent auto` | Run the project Supervisor → Worker → Critic loop |
| `/normal` / `/chat` | Return to ordinary conversation |
| `/listen` | Listen once, prefill the input with the transcript, then edit and press Enter |
| `/autolisten true · false · toggle · status` | Control the automatic listen-and-send microphone loop |
| `/speak true · false · toggle · status` | Control spoken replies, permission requests and questions |
| `/setvoice`, `/setvoice status` | Choose the speech model and voices, or inspect the current selection |
| `/speaklatest` | Speak the latest reply — replay it from RAM when cached, or synthesize it on demand (works even when `/speak` is off and nothing was spoken) |
| `start voice` / `stop voice` | Legacy switch: auto-listen + speak together |
| `/expand` / `/collapse` (or `Ctrl+O`) | Toggle full tool/reasoning detail |
| `/plugin list · status · enable · disable · setup · disconnect` | Manage plugins |
| `/mcp list · status · tools · add · remove · enable · disable · connect · disconnect · refresh · oauth` | Manage MCP servers; `oauth` starts the OAuth flow for a remote http server |
| `/undo [list]` | Restore the file changed by the last structured edit (`/undo list` shows recorded edits) |
| `/usage today · 7d · 30d · all` | Token report by mode and model |
| `/cron list · add <id> <minutes> <prompt> · remove <id> · clear` | Schedule headless one-shot runs through `termux-job-scheduler` |
| `/export [sanitize] [path]` | Write the active conversation to a Markdown file; `sanitize` redacts credential-shaped values first |
| `/help` / `/commands` | Show the in-app command list |

`/autonomous full` (also `/autonomous full-trust`) selects **full-trust**: shell commands skip `permissions.py`, direct file gates approve without scanning, and credential output redaction is disabled. `/autonomous on` keeps the legacy full-autonomous behavior, which still refuses confidential files. The ordinary toggle cycles only through off, semi, and legacy full; full-trust must be selected explicitly. Use it only when you trust every model-generated command and tool result.

Keys: `Enter` sends · `Ctrl+N` inserts a newline · `Ctrl+O` toggles expanded tool detail.

`/session resume <id>` prints the saved conversation as ordinary `YOU`/`AI` chat, including saved reasoning, working traces, and tool results with the current expand/collapse preference. Older records without full messages use a readable activity summary instead of dumping raw JSON.

### Voice mode

Speech input and output have separate dependencies and switches:

| Capability | Requirements |
|---|---|
| `/listen`, `/autolisten` | [Termux-STT](https://github.com/opsonusdh/Termux-STT) |
| `/speak` | `mpv`; `edge-tts` for the final speech fallback |
| Registered cloud speech | An OpenRouter API key and `mpv` |

Install the speech-input and fallback components:

```bash
cd ~/Termux-AI
git clone https://github.com/opsonusdh/Termux-STT
cd Termux-STT && bash setup.sh
cd ~/Termux-AI
pip install edge-tts
pkg install mpv
```

The three voice controls are independent — turn on only what you need:

```text
YOU > /listen           # one-shot: speak, edit the transcript, Enter sends
YOU > /autolisten true  # mic loop: listen and send automatically
YOU > /speak true       # read replies, permission requests and questions aloud
YOU > /setvoice         # choose a cloud model/voice and the edge-tts voice
```

`/setvoice status` shows the active route and voices. In `auto` mode, speech starts with your preferred registered cloud model, tries the remaining registered routes after a failure, and finally uses `edge-tts`. Choose **edge-tts only** in `/setvoice` to disable cloud speech requests. Voice selections are remembered per model.

Long replies are split at the latest suitable paragraph or sentence boundary within the model's character limit, with whitespace and hard-split fallbacks when necessary. Each chunk gets a fresh cloud-model attempt; if a later chunk falls back to Edge, already-played audio is not repeated. Playback waits for the actual audio duration instead of a flat 30-second cutoff. `/speaklatest` speaks the latest complete reply: when the in-process RAM cache holds exactly that reply's audio it is replayed without synthesis or network access (an incomplete or failed reply does not replace the previous complete cache); when nothing was spoken — or `/speak` is off — the latest reply is synthesized on demand through the same cloud/Edge rotation, played, and kept in RAM so the next `/speaklatest` replays it without another request.

The startup greeting belongs to hands-free voice mode: it plays only when **both** `/autolisten` and `/speak` are enabled. `/speak` by itself never greets you when the app opens.

The corresponding config keys are `"autolisten"` and `"tts_enabled"`. `start voice` still works and turns both on at once; Ctrl+C at the auto-listen prompt disables only the microphone loop.

### WhatsApp

Requires [Termux-WP](https://github.com/opsonusdh/Termux-WP) and Node.js:

```bash
cd ~/Termux-AI
git clone https://github.com/opsonusdh/Termux-WP
cd Termux-WP && bash setup.sh
```

Then: `/plugin setup whatsapp` (pairs this device), `/plugin enable whatsapp`. After that, plain requests work — *"Enable busy mode on WhatsApp for the next hour."*

### Plugins

`/plugin list` shows every plugin. `whatsapp` pairs on the device; the Google plugins (`gmail`, `google_calendar`, `google_drive`) need a one-time OAuth client — `/plugin setup gmail` prints the full walkthrough and the approval link. `github` needs no registration at all — Termux-AI ships with its own OAuth app, so `/plugin setup github` just opens the approval link in the browser; approve it and Orion clones, pulls and pushes with a `Co-authored-by: Orion` trailer on every commit — and works the repos as a co-author: raises and lists issues, comments on issues and pull requests, opens pull requests, starts discussions and reads your notifications (generic REST and GraphQL calls are there for everything else). A fine-grained PAT can be stored instead (`github_store_pat`), your own OAuth app can override the built-in one via `config/github_oauth.json` or `GITHUB_CLIENT_ID`/`GITHUB_CLIENT_SECRET`, and device flow covers browsers on other devices once it is enabled on the app.

### Notifications

```text
YOU > /notify true      # on — and a test notification proves the plumbing
YOU > /notify false     # off
```

With `"notify": true` (the default), a system notification is pushed whenever the AI stops to wait — a permission request, a confirmation, a question — and when an agent task completes.

### Configuration

`config/config.json` is backward-compatible: missing keys receive their defaults when the configuration is loaded.

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `stt_path` | string | `~/Termux-AI/Termux-STT` | Path to Termux-STT |
| `autolisten` | boolean | `false` | Listen and send automatically |
| `tts_enabled` | boolean | `false` | Speak replies, permission requests and questions |
| `speech_provider` | `"auto"` \| `"edge-tts"` | `"auto"` | Use the cloud registry with Edge fallback, or Edge only |
| `speech_model` | string | `""` | Preferred `provider/model` speech route; blank uses registry order |
| `speech_voices` | object | `{}` | Saved voice selection for each speech route |
| `edge_tts_voice` | string | `"en-US-AndrewNeural"` | Voice used by the Edge fallback |
| `use_groq` | boolean | `false` | Use Groq for speech-to-text |
| `show_details` | boolean | `false` | Expanded tool output by default |
| `autonomous` | `false` \| `"semi"` \| `true` \| `"full-trust"` | `false` | Permission-gate level (`false` = ask, `"semi"` = ask on secrets, `true` = legacy full with secrets refused, `"full-trust"` = all checks and output redaction off) |
| `notify` | boolean | `true` | Notify when the AI waits for you |
| `spill_trigger_tokens` | integer | `4000` | Tool results above this go to `data/spill/` |
| `spill_enabled` | boolean | `true` | Set `false` to keep every result inline |
| `spill_retention_days` | integer | `7` | Days to keep spilled output (`/spill`); `0` disables age-based cleanup |
| `spill_max_mb` | integer | `100` | Total spill footprint cap; `0` disables size-based cleanup |
| `browser_upload_max_bytes` | integer | `10485760` | Maximum bytes per remote browser upload (`10 MiB`); `0` disables uploads |
| `mcp_servers` | list | `[]` | MCP servers to connect (stdio or HTTP) |

Prefer `/setvoice` for speech settings: it validates model and voice selections and preserves existing choices.

### API keys

`config/api.keys` supports multiple keys per provider, rotated round-robin; an empty list skips the provider. Cloud speech uses the `openrouter` key list. Keep this file local and never commit real keys.

```json
{
  "google":     ["key1", "key2"],
  "openrouter": ["key1"],
  "groq":       ["key1"],
  "nvidia":     ["key1"]
}
```

---

## Features at a glance

- **Multi-provider fallback** — Google Gemini, OpenRouter, Groq and NVIDIA; keys rotate on rate limits, and transient failures move to another route.
- **Provider-native reasoning** — chat, direct agents and delegated workers share centralized high-effort reasoning settings; a route that exhausts its reasoning budget falls back instead of looping or silently weakening the next attempt.
- **Decision model chain** — `make_decision` and wake-word relevance use free decision models for native yes/no, choice and scale questions, with measured probabilities where the provider supplies them.
- **Direct agent mode** — persistent engineering conversations with a dedicated prompt, plus the legacy Supervisor → Worker → Critic project runner under `/agent auto`.
- **Tool use** — shell with per-stage and chain-wide timeouts, file editing, web browsing, image generation, device sensors, camera, WhatsApp, Google plugins, GitHub and MCP servers.
- **Permission gate** — shell commands and confidential files are checked in ordinary, semi, and legacy full modes; explicit full-trust disables those checks and credential output redaction.
- **Browser interface** — Flask + native Web Components, shared JSON sessions, Python-sanitized Markdown, streamed responses and audio, authenticated WebSocket updates, attachments, sandboxed live previews, notifications, and separate reasoning/working traces; no frontend build step.
- **Terminal rendering** — Markdown, syntax highlighting, tables, links and common LaTeX math rendered as Unicode; code and currency stay literal, and untrusted terminal control characters are neutralized.
- **Context memory** — chunked, progressively compressed history with bounded work notes; raw archived text remains retrievable by id.
- **Isolated task checklists** — generated list IDs, independent JSON storage, cross-process locking, one-time legacy migration, and configurable cleanup after completion.
- **Persistent memory** — two-tier RAG (`memories.txt` + indexed code/docs).
- **Voice I/O** — independent speech input/output controls, registry-driven cloud speech, Edge fallback and natural continuation for long replies.
- **Skills** — fifteen core operational manuals loaded on demand via `skill(name)`.

Detailed feature and design notes live in [CHANGELOG.md](CHANGELOG.md#appendix--guides-moved-from-the-readme); the module map is in [PROJECT_STRUCTURE.md](PROJECT_STRUCTURE.md).

---

## Documentation & history

| Document | Contents |
|---|---|
| [CHANGELOG.md](CHANGELOG.md) | Release history + the detailed guides moved out of this README |
| [PROJECT_STRUCTURE.md](PROJECT_STRUCTURE.md) | Directory and module map |
| [CONTRIBUTING.md](CONTRIBUTING.md) | How to contribute and run the tests |
| [SECURITY.md](SECURITY.md) | Security policy |

---

## License

MITNC — see [LICENSE.md](LICENSE.md).
