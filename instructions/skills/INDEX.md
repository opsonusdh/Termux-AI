# Orion Skill System

This directory is the authoritative instruction/skill system for Termux-AI. The system prompt is intentionally small: this index routes work, and the selected skills contain the detailed rules.

## Mandatory reading before every task

Read this **entire file** with the file-reading tool in the current session before acting on any task. This includes **Shell Equivalents for Removed File & System Tools** below: those tool-usage instructions are mandatory operational rules, not optional reference material. Use the documented shell equivalents for searching, file discovery, directory listing, renaming, deletion, uptime, and hostname instead of expecting those removed tools to be available.

Reading only `core/bootstrap`, a partial section, the skill catalogue, or a remembered copy does not satisfy this requirement. No task is exempt, even when no additional domain skill applies.

## Precedence

1. Current user request and runtime safety constraints.
2. Mandatory core skill(s) selected below.
3. Matching imported domain skill(s).
4. Inference and remembered context are never stronger than current files or commands.

A skill is active only after its current `SKILL.md` has been read with the file tool in this session. A mention of a skill path does not count as a read.

## Mandatory core routing

| Task surface | Read first | Add when relevant |
|---|---|---|
| Every task | `core/bootstrap` | `core/communication` |
| Coding/editing/refactoring/new tools | `core/coding` | `core/verification`, `core/reasoning` for diagnosis, `core/tool_efficiency` for bulk work & context efficiency |
| Large files/repos/logs/context-efficiency | `core/tool_efficiency` | `core/memory_and_context`; full manual: `instructions/context_efficiency.md` |
| Runtime/import/tool failure | `core/troubleshooting` | `core/reasoning`, `core/verification` |
| Secrets/private data/external side effects | `core/security_and_privacy` | `core/capabilities` |
| History/context/continuation | `core/memory_and_context` | `core/reasoning` |
| Delegation/Supervisor/Worker/Critic/IPC | `core/orchestration_workflows` | `core/verification` |
| Git/release/config/template maintenance | `core/release_and_maintenance` | `core/verification`, `core/security_and_privacy` |
| Platform wrappers/packages/cross-platform behavior | `core/environment_and_tools` | `core/security_and_privacy` |
| Decision/ambiguity/autonomy | `core/decision_making` | `core/reasoning` |
| User-facing reports/style | `core/communication` | selected domain skill |
| WhatsApp/SMS/notifications | `core/whatsapp_and_notifications` | `core/security_and_privacy`, `core/capabilities` |
| External/integrated capability question | `core/capabilities` | selected domain skill |

## Hard execution gate

For a source-changing task, do not call the first mutating tool until the required core skills have been loaded in the current session — `skill("coding")` returns the manual itself, and reading the `SKILL.md` file counts too. After any change, load `core/verification` and perform the required checks.

## Imported domain skills

The imported skills are domain modules, loaded on demand through the `skill`
tool. The prompt lists only the **fifteen core skills**; the imported catalogue
stays one `skill("")` call away instead of adding every description to every
request.

**Nine of the original thirty-two stay in the registry** — the document formats,
the design guidance, the writing workflows and the skill-authoring manual. The
other twenty-three described procedures this runtime cannot carry out: p5.js
art, claude.ai artifacts, Anthropic brand work, expense reimbursements for
employers this assistant has never heard of, files that arrive at `/mnt/uploads`.
They are no longer advertised and cannot be called by accident.

**Their files stay on disk** — nothing was deleted. A skill that becomes
relevant again only has to be added back to `REGISTERED_IMPORTED_SKILLS` in
`core/skill_registry.py`. Repository compatibility is bound by
`core/capabilities`, safety by `core/security_and_privacy`, and
execution/verification by the core skills.


- `doc-coauthoring` → `skills/imported/doc-coauthoring/SKILL.md` — document/artifact; use when trigger matches.
- `docx` → `skills/imported/docx/SKILL.md` — document/artifact; use when trigger matches.
- `frontend-design` → `skills/imported/frontend-design/SKILL.md` — domain; use when trigger matches.
- `internal-comms` → `skills/imported/internal-comms/SKILL.md` — domain; use when trigger matches.
- `pdf` → `skills/imported/pdf/SKILL.md` — document/artifact; use when trigger matches.
- `pdf-reading` → `skills/imported/pdf-reading/SKILL.md` — document/artifact; use when trigger matches.
- `pptx` → `skills/imported/pptx/SKILL.md` — document/artifact; use when trigger matches.
- `ponytail` → `skills/imported/ponytail/SKILL.md` — coding; use for the smallest complete change, YAGNI, reuse, and over-engineering concerns.
- `ponytail-audit` → `skills/imported/ponytail-audit/SKILL.md` — read-only whole-repository quality and simplicity audit.
- `ponytail-debt` → `skills/imported/ponytail-debt/SKILL.md` — read-only ledger of deliberate `shortcut:` debt.
- `ponytail-gain` → `skills/imported/ponytail-gain/SKILL.md` — display Ponytail's published benchmark, without inventing repository savings.
- `ponytail-help` → `skills/imported/ponytail-help/SKILL.md` — Orion-specific Ponytail family reference.
- `ponytail-review` → `skills/imported/ponytail-review/SKILL.md` — read-only review of a change and its connected code.
- `skill-creator` → `skills/imported/skill-creator/SKILL.md` — domain; use when trigger matches.
- `web-login` → `skills/imported/web-login/SKILL.md` — domain; use when the user wants to sign into a website in the browser tool without exposing credentials.
- `xlsx` → `skills/imported/xlsx/SKILL.md` — document/artifact; use when trigger matches.

Ponytail family source: https://github.com/DietrichGebert/ponytail/tree/ebd8654c2c627f721eb8f9c0d1bd4090a29f9e10/skills (MIT).

## Shell Equivalents for Removed File & System Tools

Excess file and system tools (`search_in_files`, `search_files`, `list_directory`, `rename_file`, `delete_file`, `get_uptime`, `get_hostname`) are intentionally omitted from the tool schema list to save context tokens. `find_replace` is deliberately supported and registered; use it for literal replacements. Use `shell` with these standard equivalents for the removed tools:

- **Search text in files** (replaces `search_in_files`):
  ```bash
  grep -rn -i --exclude-dir={.git,node_modules,__pycache__,.venv,.pytest_cache,.wwebjs_cache} "query" path/
  # filter by filename glob:
  grep -rn -i --include="*.py" --exclude-dir={.git,node_modules,__pycache__} "query" path/
  ```

- **Find files or directories by name** (replaces `search_files`):
  ```bash
  find path/ -maxdepth 5 -not -path '*/.git/*' -not -path '*/node_modules/*' -iname '*pattern*'
  ```

- **List directory contents** (replaces `list_directory`):
  ```bash
  ls -la path/
  # recursive tree up to depth 3:
  find path/ -maxdepth 3 -not -path '*/.git/*' -not -path '*/node_modules/*'
  ```

- **Move or rename a file/directory** (replaces `rename_file`):
  ```bash
  mkdir -p "$(dirname new_path)" && mv old_path new_path
  ```

- **Delete a file or directory** (replaces `delete_file`):
  ```bash
  rm path/to/file        # single file
  rmdir path/to/dir      # empty directory
  rm -r path/to/dir      # non-empty directory (only when intended)
  ```

- **System uptime & hostname** (replaces `get_uptime`, `get_hostname`):
  ```bash
  uptime
  hostname && hostname -f 2>/dev/null || true
  ```

## Selection rules

1. Match the task against the skill description/trigger; do not load unrelated skills.
2. Read every selected skill before execution.
3. Multiple skills are allowed; unify them into one plan and one verification chain.
4. Domain skills never override core safety, permission, evidence, or verification rules.
5. When a skill names a capability the runtime does not expose, use `core/capabilities` and adapt rather than invent.
6. Keep detailed policies in skills; keep the system prompt as a compact routing and gating layer.
