# Termux-AI Project Structure

Run the assistant: `python core` from the project root.

---

## Directory Layout

```
Termux-AI/
│
├── paths.py                    ← Single source of truth for ALL file paths.
│                                 Every module imports from here. Never hardcode.
├── setup.sh                    ← Fresh-install bootstrap script (pkg + pip)
├── PROJECT_STRUCTURE.md        ← This file
├── memories.txt                ← Stored long-term facts, preferences, and instructions
├── indexed_memory.txt          ← RAG indexed code and document search chunks
│
├── core/                       ← Main runtime engine
│   ├── __main__.py             ← Entry point (python core or python -m core)
│   ├── interface.py            ← Terminal chat, direct-agent mode, sessions, STT/TTS
│   ├── llm_client.py           ← ask_ai(), multi-provider routing, key rotation,
│   │                             tool dispatch, run_agent_step()
│   ├── context_manager.py      ← Two-layer chunk memory (raw store + active window)
│   ├── context_compressor.py   ← Progressive context compression + on-disk archive
│   ├── tools.py                ← All LLM-callable tools, build_memory_block(),
│   │                             ask_ai_simple(), run_diagnosis(), sleep_mode()
│   ├── models.py               ← Provider/model registries, free-only + vision gates
│   ├── app_config.py           ← Canonical defaults and shared upload-limit configuration
│   ├── agent_auto.py           ← Shared legacy /agent auto runner
│   ├── slash_commands.py       ← Terminal/browser command discovery and help
│   ├── todo_store.py           ← Isolated, locked, persistent task checklists
│   ├── speech.py               ← Cloud/Edge speech, browser streams, RAM replay
│   ├── html_markdown.py        ← DOM → Markdown converter used by the browser tools
│   ├── notifier.py             ← System notifications when the runtime waits for input
│   ├── runtime_log.py          ← Append-as-it-happens session log (capped rotation)
│   ├── ui.py                   ← Terminal chrome (banner, status row, key/value grids)
│   ├── PROMPT.md               ← Shared system prompt source of truth
│   ├── AGENT_PROMPT.md         ← Direct-agent engineering addendum
│   ├── WEB_PROMPT.md           ← Browser-only rendering and live-preview addendum
│   ├── display_state.py        ← Visual status display, banners, and task formatting
│   ├── input_handler.py        ← Terminal input reading and slash-command parsing
│   ├── renderer.py             ← Markdown → terminal, TTS render helpers, ANSI colors
│   ├── permissions.py          ← Command safety validation (validate_command)
│   ├── confidential.py         ← Name+content classifier for secret-holding files
│   ├── shell_parse.py          ← Structural shell parser (AST-level command splitting)
│   ├── shell_runner.py         ← Shell execution with per-stage and total timeouts
│   ├── skill_registry.py       ← Skill catalogue + the skill(name) tool
│   ├── spill.py                ← Oversized tool results → data/spill/, head+tail inline
│   ├── mcp_client.py           ← MCP client: stdio + Streamable HTTP transports,
│   │                            server registry (config.json "mcp_servers"),
│   │                            tools/list → model schemas, tools/call dispatch
│   ├── vision.py               ← Cloud vision (Moondream): describe_image/detect,
│   │                            multi-key rotation, OCR_MODEL_SLOTS in models.py
│   ├── tool_pipeline.py        ← Shared tool-call vocabulary (error kinds, call signature)
│   ├── headless.py             ← One-shot mode: `python core -p "prompt" [--continue]`
│   │                             [--agent]; exit codes 0/1/2/130, headless fails closed
│   ├── project_instructions.py ← AGENTS.md / CLAUDE.md pickup for agent work in
│   │                             external repos (system-prompt block)
│   ├── edit_history.py         ← Pre-edit checkpoint store behind /undo
│   │                             (data/edit_history/, rolling 100-edit window)
│   ├── delegate_profiles.py    ← User-defined delegate_subtask presets in
│   │                             config/delegate_profiles/*.md
│   ├── usage_ledger.py         ← Per-day token ledger behind /usage
│   │                             (data/usage_ledger.json)
│   ├── write_detect.py         ← Shell redirect write detection for plan
│   │                             (read-only) mode
│   ├── hooks.py                ← User shell hooks around every tool call
│   │                             (config/hooks.json: pre_tool_use can veto,
│   │                             post_tool_use observes)
│   ├── cron.py                 ← Scheduled headless runs over termux-job-scheduler
│   │                             (data/cron/, /cron [list|add|remove|clear])
│   ├── session_export.py       ← /export: active conversation → Markdown,
│   │                             optional credential redaction
│   ├── mcp_oauth.py            ← OAuth 2.0 authorization for remote MCP http servers
│   ├── session_memory/         ← Session save/resume artifacts
│   │   ├── README.md
│   │   ├── integration.py
│   │   └── session_memory.py
│   ├── plugin_manager.py       ← Plugin enable/disable state, tool filtering,
│   │                            Google OAuth service map, auth-aware gating,
│   │                            runtime activation (enable → start → ready)
│   ├── plugin_runtime.py        ← Runtime bridge: starts/stops what a plugin
│   │                            needs to work (the Termux-WP node gateway)
│   ├── google_oauth.py         ← Google OAuth 2.0: client creds, device + loopback
│   │                            consent flow, token storage/refresh, setup flow
│   ├── google_api.py           ← Gmail / Calendar / Drive REST clients
│   ├── github_oauth.py         ← GitHub OAuth: built-in client + overrides,
│   │                            web + device flow, PATs, co-author trailer
│   ├── github_api.py           ← GitHub REST + GraphQL client: clone/pull/push,
│   │                             issues/PRs/comments, notifications, discussions
│   └── whatsapp_manager.py     ← WhatsApp bridge integration manager
│
├── web/                        ← Browser interface (python -m web)
│   ├── __main__.py             ← Browser package entry point
│   ├── server.py               ← Flask routes, streaming chat, auth and CLI
│   ├── sessions.py             ← Shared logs/session_*.json transcripts
│   ├── commands.py             ← Browser execution of shared slash commands
│   ├── attachments.py          ← Host references, remote uploads and cleanup
│   ├── speech.py               ← Browser audio streaming and speech assets
│   ├── live.py                 ← Authenticated WebSocket update broker
│   ├── rendering.py            ← Sanitized Markdown and sandboxed html-live
│   ├── templates/              ← Native HTML application and authentication
│   └── static/                 ← ES modules, Web Components, CSS and theme
│
├── agent/                      ← Planning, execution, validation, state
│   ├── __init__.py
│   ├── state_manager.py        ← Project/task CRUD, cursor, crash recovery,
│   │                             checkpoint writing, persona management
│   ├── planner.py              ← create_plan() / commit_plan() scaffolding
│   ├── executor.py             ← Post-execution wrapper: validates + records to reflection
│   └── validator.py            ← JSON-schema validation of execution results
│
├── orchestration/              ← Multi-process task delegation
│   ├── __init__.py             ← Exports: Manager, Worker, IPCProtocol
│   ├── manager.py              ← Sequential multi-worker task manager over IPC
│   ├── worker.py               ← Task execution: shell / python / mock
│   └── protocol.py             ← multiprocessing.Queue IPC wrapper
│
├── reflection/                 ← Self-diagnosis and correction
│   ├── __init__.py             ← Exports: ReflectionLoop, attempt_correction
│   ├── reflector.py            ← Failure analyser: produces diagnosis + suggested fix
│   └── self_correction.py      ← Reads reflection log, re-runs failed plans
│
├── tools/                      ← Termux API hardware/OS wrappers
│   ├── __init__.py             ← Package marker
│   ├── tool_wrappers.py        ← Base wrapper abstractions & command runners
│   ├── wrapper_termux_audio.py
│   ├── wrapper_termux_battery_status.py
│   ├── wrapper_termux_brightness.py
│   ├── wrapper_termux_camera.py
│   ├── wrapper_termux_clipboard.py
│   ├── wrapper_termux_contacts.py
│   ├── wrapper_termux_filepicker.py
│   ├── wrapper_termux_location.py
│   ├── wrapper_termux_sensors.py
│   ├── wrapper_termux_sms.py
│   ├── wrapper_termux_telephony.py
│   ├── wrapper_termux_torch.py
│   ├── wrapper_termux_vibrate.py
│   ├── wrapper_termux_volume.py
│   ├── wrapper_termux_wallpaper.py
│   ├── wrapper_termux_wifi_scaninfo.py
│   ├── wrapper_system_hostname.py
│   └── wrapper_system_uptime.py
│
├── config/                     ← Secrets and runtime config
│   ├── api.keys                ← JSON API keys for providers        (gitignored)
│   ├── api.keys.template       ← Template for API key configuration
│   ├── capability_registry.json← Registry for executable sub-AI capabilities
│   ├── config.json             ← Runtime settings (STT path, TTS toggles, notify)
│   ├── google_oauth.json       ← Google OAuth client id + secret  (gitignored)
│   ├── github_oauth.json       ← Optional override of the built-in GitHub
│   │                            OAuth client                          (gitignored)
│   └── whatsapp_filters.json   ← Contact/group filtering rules for WhatsApp
│
├── data/                       ← Persistent state and schemas
│   ├── state.json              ← Live agent state (written by state_manager)
│   ├── context_session.json    ← Context boundary: where the active chat starts
│   ├── google_pending_auth.json← In-flight PKCE verifier              (gitignored)
│   ├── google_tokens/          ← Per-service OAuth access+refresh tokens (gitignored)
│   ├── github_pending_auth.json← In-flight GitHub loopback state   (gitignored)
│   ├── github_tokens/          ← GitHub OAuth + PAT tokens           (gitignored)
│   ├── sessions/               ← Saved session artifacts
│   ├── spill/                  ← Oversized tool results written to disk (gitignored)
│   ├── tmp/                    ← Private temporary uploads and browser speech assets
│   ├── validator_schema.json   ← JSON schema for execution result validation
│   └── cli_history             ← Terminal prompt command history       (gitignored)
│
├── logs/                       ← Execution and chat logs
│   ├── log.txt                 ← Live session log (real-time, capped at 1M lines)
│   ├── chunks.jsonl            ← Raw conversation chunk store (append-only)
│   ├── chunk_summaries.json    ← Progressive summaries keyed by chunk ID
│   ├── context_archive.jsonl   ← Raw text of compressed context segments
│   ├── todos.json              ← Legacy single task list (one-time migration)
│   ├── todo_lists/             ← Independent task lists keyed by generated ID
│   ├── session_*.json          ← Shared terminal/browser saved conversations
│   ├── reflection.jsonl        ← Reflection loop records
│   ├── whatsapp_log.jsonl      ← WhatsApp interaction history
│   └── history.jsonl           ← Legacy turn history log
│
├── instructions/               ← System instruction manuals & modular skills
│   ├── readme.md               ← Instruction manual index
│   ├── coding.md               ← Coding guidelines and architecture rules
│   ├── communication.md        ← User tone, style, and formatting rules
│   ├── decision_making.md     ← Task prioritization and decision logic
│   ├── environment_and_tools.md← Termux API and tool execution principles
│   ├── memory_and_context.md   ← Memory management and context window rules
│   ├── orchestration_workflows.md ← Delegated task workflows & IPC patterns
│   ├── reasoning.md            ← Problem solving and diagnostic workflows
│   ├── release_and_maintenance.md ← Code updating and versioning standards
│   ├── security_and_privacy.md ← Credential protection and safe execution
│   ├── skills_manifest.json    ← Manifest listing installed skills
│   ├── tool_efficiency.md      ← Optimal tool choice and call minimisation
│   ├── troubleshooting.md      ← System diagnosis and issue resolution
│   ├── verification.md         ← Plan verification and outcome testing
│   ├── whatsapp_and_notifications.md ← Auto-reply and messaging behavior
│   └── skills/                 ← Modular skill extensions
│       ├── INDEX.md            ← Skill repository index
│       ├── core/               ← Native platform skills
│       └── imported/           ← Specialist capabilities (docx, pptx, pdf, artifacts, design, etc.)
│
├── Termux-WP/                  ← WhatsApp bot bridge (Node.js whatsapp-web.js client)
│   ├── main.py                 ← WhatsApp bridge interface python runner
│   ├── bot.js                  ← Headless Chrome / WebJS client handler
│   └── package.json            ← Node dependencies for WhatsApp client
│
├── Termux-STT/                 ← Speech-to-Text integration (whisper.cpp engine)
│   ├── main.py                 ← Local STT audio recorder & whisper handler
│   ├── download_model.sh       ← Helper script to fetch whisper models
│   └── whisper.cpp/            ← Embedded whisper C++ inference codebase
│
├── tests/                      ← Shipped test suite (pytest)
│   ├── conftest.py             ← Shared fixtures (plugin-runtime stubs)
│   ├── fixtures/               ← Evidence fixtures (e.g. sub-agent tool calling)
│   ├── js/                     ← Native browser utility tests (Node)
│   └── test_*.py               ← One module per behaviour area
│
├── workspace/                  ← Scratch space for agent execution & generated artifacts
└── docs/                       ← Documentation and historical patches
```

---

## Sys.path Convention

Every module sets up sys.path the same way — **core/ first, root second**:

```python
_CORE = os.path.dirname(os.path.abspath(__file__))   # wherever this file lives
_ROOT = os.path.dirname(_CORE)                        # project root
if _CORE not in sys.path: sys.path.insert(0, _CORE)
if _ROOT not in sys.path: sys.path.insert(1, _ROOT)
```

This ensures:
- `import tools` → resolves to `core/tools.py` (not `tools/` package)
- `import paths` → resolves to `paths.py` at project root
- `from agent import state_manager` → resolves via root
- `from orchestration import Manager` → resolves via root

---

## Key Data Flows

### Normal chat turn
```
interface.py
  → cm.open_chunk(user_input)
  → cm.build_history()  → [summaries of old chunks] + [raw recent chunks]
  → ask_ai(prompt, history=...)
      → tools.build_memory_block()  → RAG on memories.txt / indexed_memory.txt
      → LLM call (Google / OpenRouter / NVIDIA / Groq) → tool loop → final reply
  → cm.close_chunk(reply)
  → cm.maybe_summarize_async()   ← background thread, post-reply only
```

### Legacy project-agent step (/agent auto)
```
interface.py → llm_client.run_agent_step()
  Supervisor: state_manager  →  resolve next task (active_task_id → cursor → first pending)
  Worker:     ask_ai(worker_prompt)  →  persist worker_output
  Critic:     ask_ai(critic_prompt)  →  persist critic_output
  If FAILED and retry_count < 1:
    retry: ask_ai again  →  critic again  →  mark completed or failed
  state_manager.update_subtask(...)  →  _update_cursor_and_active_task(advance=True)
```

### Reflection + self-correction
```
agent.executor.execute_plan(plan)
  → agent.validator.validate_execution(result)
  → reflection.ReflectionLoop.record(plan, result, success)

reflection.attempt_correction()
  → ReflectionLoop.latest_entry()
  → if result.validation == 'Failure':
      → agent.executor.execute_plan(plan)   ← re-runs
```

---

## Commands & Controls

| Command | Behaviour |
|---------|-----------|
| `/autonomous on` | Enable full autonomous shell operation; confidential files stay gated |
| `/autonomous semi` | Allow routine shell/file work but ask before confidential-file access |
| `/autonomous off` | Disable autonomous mode (restores interactive permission prompts) |
| `/autonomous status` / `/autonomous toggle` | Report or flip the autonomous flag |
| `/expand` / `/collapse` | Toggle detailed tool/reasoning outputs in the terminal |
| `/notify true\|false\|status\|toggle` | Configure notifications; test ping when switched on |
| `/agent` | Enter persistent direct-agent conversation mode |
| `/agent auto` | Run the legacy Supervisor → Worker → Critic project loop |
| `/agent [prompt]` | Enter direct-agent mode and handle the prompt immediately |
| `/normal` / `/chat` | Leave agent mode for ordinary chat |
| `/session new` | Close the current conversation context; keep mode/plugins |
| `/session list\|new\|resume\|save\|delete\|draft` | Manage persisted sessions; resume prints readable chat |
| `/uploadcap size\|status` | Set or inspect the remote browser per-file upload cap |
| `/speaklatest` | Speak the latest reply — replay from RAM when cached, synthesize on demand otherwise |
| `/plugin list\|status\|setup\|enable\|disable\|disconnect` | Plugin state and activation |
| `/help` / `/commands` | The command list |

Agent state lives in `data/state.json`. Initialize a project and add subtasks via
the `initialize_project` and `add_subtask` LLM tools.
