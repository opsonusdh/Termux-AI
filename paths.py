"""
paths.py — Single source of truth for all absolute paths in Termux-AI and Windows-AI.

Every module imports from here. Never hardcode absolute paths.
"""
import os

# Project root is the directory that contains this file.
ROOT = os.path.dirname(os.path.abspath(__file__))

# ── Sub-package directories ────────────────────────────────────────────────
CORE_DIR          = os.path.join(ROOT, "core")
AGENT_DIR         = os.path.join(ROOT, "agent")
ORCHESTRATION_DIR = os.path.join(ROOT, "orchestration")
REFLECTION_DIR    = os.path.join(ROOT, "reflection")
TOOLS_DIR         = os.path.join(ROOT, "tools")
INSTRUCTIONS_DIR  = os.path.join(ROOT, "instructions")
WORKSPACE_DIR     = os.path.join(ROOT, "workspace")

# ── Data / config / logs ──────────────────────────────────────────────────
DATA_DIR   = os.path.join(ROOT, "data")
CONFIG_DIR = os.path.join(ROOT, "config")
LOGS_DIR   = os.path.join(ROOT, "logs")
DOCS_DIR   = os.path.join(ROOT, "docs")

# ── Specific files ────────────────────────────────────────────────────────
STATE_FILE            = os.path.join(DATA_DIR,   "state.json")
# Installation-local chat route health, latency and provider-reported quota.
VALIDATOR_SCHEMA_FILE = os.path.join(DATA_DIR,   "validator_schema.json")
CONFIG_FILE           = os.path.join(CONFIG_DIR, "config.json")
API_KEYS_FILE         = os.path.join(CONFIG_DIR, "api.keys")
# Google OAuth client credentials for the Gmail / Calendar / Drive plugins.
# Kept out of api.keys on purpose: api.keys holds *provider API keys* and is
# gated in every permission mode, while this file holds an OAuth *client* id
# and secret that the user generates once in Google Cloud Console.
GOOGLE_OAUTH_FILE     = os.path.join(CONFIG_DIR, "google_oauth.json")
# Per-service OAuth tokens (access + refresh). Directory mode 0700, files 0600.
GOOGLE_TOKENS_DIR     = os.path.join(DATA_DIR,   "google_tokens")
# Pending authorization state (PKCE verifier + redirect URI) so a consent
# code can be pasted in later, from another device, if the browser handoff
# did not happen on this machine.
GOOGLE_PENDING_FILE   = os.path.join(DATA_DIR,   "google_pending_auth.json")
# GitHub OAuth client credentials for the GitHub plugin.  Same posture as the
# Google files: an OAuth client id and secret the user creates once on GitHub,
# kept out of api.keys on purpose (api.keys holds provider API keys).
GITHUB_OAUTH_FILE     = os.path.join(CONFIG_DIR, "github_oauth.json")
# GitHub tokens (access + refresh, or a pasted PAT). Directory 0700, files 0600.
GITHUB_TOKENS_DIR     = os.path.join(DATA_DIR,   "github_tokens")
# Pending authorization state (PKCE verifier + redirect URI + flow) so a
# consent that was approved elsewhere can still be finished here.
GITHUB_PENDING_FILE   = os.path.join(DATA_DIR,   "github_pending_auth.json")
# Oversized tool results are written here instead of being pushed into the
# model's context.  A tool that returns 50 KB of web page does not have to
# spend 50 KB of context window: the head, the tail and a path are enough,
# and the rest stays on disk where read_file or a shell grep can reach it.
# Directory mode 0700, files 0600 — the same posture as google_tokens/.
SPILL_DIR             = os.path.join(DATA_DIR,   "spill")
# Short-lived browser assets and remote uploads.  These stay inside the
# project on every platform and are never used for credentials.
TEMP_DIR              = os.path.join(DATA_DIR,   "tmp")
BROWSER_UPLOAD_DIR    = os.path.join(TEMP_DIR,   "uploads")
SPEECH_ASSET_DIR      = os.path.join(TEMP_DIR,   "speech")
CAPABILITY_REGISTRY   = os.path.join(CONFIG_DIR, "capability_registry.json")
# The retired one-line-per-fact store.  Superseded by the memory/ folder
# below; kept as a readable legacy backup and retrieval fallback.
MEMORY_FILE           = os.path.join(ROOT,       "memories.txt")
# Long-term memory as one Markdown file per topic, read and written through
# the `memory` tool.  README.md holds the rules; the other files hold the
# actual memories (user.md carries the user profile and open inferences).
MEMORY_DIR            = os.path.join(ROOT,       "memory")
MEMORY_README_FILE    = os.path.join(MEMORY_DIR, "README.md")
INDEXED_MEMORY_FILE   = os.path.join(ROOT,       "indexed_memory.txt")
PROMPT_FILE           = os.path.join(CORE_DIR,   "PROMPT.md")
AGENT_PROMPT_FILE     = os.path.join(CORE_DIR,   "AGENT_PROMPT.md")
REFLECTION_LOG_FILE   = os.path.join(LOGS_DIR,   "reflection.jsonl")
# Legacy machine log (turn/tool bookkeeping).  Nothing reads it any more —
# the live session log is LOG_FILE below — but the constant stays so an
# external script that points at it keeps working.
HISTORY_FILE          = os.path.join(LOGS_DIR,   "history.jsonl")
# The live session log.  Everything the runtime does — user input, reasoning,
# tool calls, tool results, delegation traffic, replies — is appended here
# and flushed immediately, so `tail -f logs/log.txt` shows the work in
# progress even if the process is killed mid-turn.  Capped at 1,000,000
# lines; the oldest lines are dropped when it grows past that.
LOG_FILE              = os.path.join(LOGS_DIR,   "log.txt")
# Todo-list storage.  TODO_FILE is the legacy single-list file kept only so an
# existing installation can be migrated once.  New lists live independently in
# TODO_DIR, one JSON file per generated list ID.
TODO_FILE             = os.path.join(LOGS_DIR,   "todos.json")
TODO_DIR              = os.path.join(LOGS_DIR,   "todo_lists")
CHUNKS_FILE           = os.path.join(LOGS_DIR,   "chunks.jsonl")
CHUNK_SUMMARIES_FILE  = os.path.join(LOGS_DIR,   "chunk_summaries.json")
# Where the active conversation context starts.  "/session new" moves this
# marker forward: the chunks before it stay on disk (and stay retrievable
# with retrieve_chunk) but are no longer injected into the model's context.
# It is persisted so a restart does not bring the old conversation back.
CONTEXT_SESSION_FILE  = os.path.join(DATA_DIR,   "context_session.json")
# Compressed context segments.  When the assembled history no longer fits the
# model's context window, the oldest passes (reasoning details, tool calls and
# tool outputs) are replaced by a digest and the raw text is written here.
# Append-only; the model pulls the raw text back with retrieve_archive(id).
CONTEXT_ARCHIVE_FILE  = os.path.join(LOGS_DIR,   "context_archive.jsonl")

# ── Local model store (predownloaded on-device engines and weights) ──────
# The on-device Mirage vision engine is retired: seeing is a cloud call to
# Moondream served by core/vision.py.  The directory is kept for any weights
# already downloaded (data/models/), but nothing in the runtime reads it.
MODELS_DIR        = os.path.join(DATA_DIR, "models")
# MCP (Model Context Protocol) client.  Server definitions live in
# config/config.json under the "mcp_servers" key; this log holds the
# stderr of stdio servers and the client-side transport errors, so a
# server that fails to start can be diagnosed from one file.
MCP_LOG           = os.path.join(LOGS_DIR, "mcp.log")
