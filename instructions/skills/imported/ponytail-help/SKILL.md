---
name: ponytail-help
description: >
  Quick reference for Ponytail levels and skills. One-shot display.
  Use for /ponytail-help, "ponytail help", "how do I use ponytail".
---

# Ponytail Help

Display this reference card when invoked. One-shot: do not change mode, write flag files, or persist anything.

## Levels

| Level | User wording | What changes |
|-------|--------------|--------------|
| **Lite** | "ponytail lite" | Build what was asked and name the smaller option in one line. |
| **Full** | "ponytail" | The smallest complete change, a check where the logic needs one, and a reply that names skipped work and risks. Default. |
| **Ultra** | "ponytail ultra" | Also question the request and push back before building. |

A requested level remains a conversational preference until changed or the session ends.

## Skills

| Skill | Load with | What it does |
|-------|-----------|--------------|
| **ponytail** | `skill("ponytail")` | Least new code and clear replies that name skipped work and risks. |
| **ponytail-review** | `skill("ponytail-review")` | Quality review of a diff: bugs, security, load, missing tests, speed, and what to cut. |
| **ponytail-audit** | `skill("ponytail-audit")` | The same quality review for the whole repo, ranked. |
| **ponytail-debt** | `skill("ponytail-debt")` | Harvest `shortcut:` comments into a tracked ledger. |
| **ponytail-gain** | `skill("ponytail-gain")` | Display the published measured-impact scoreboard. |
| **ponytail-help** | `skill("ponytail-help")` | This card. |

## Deactivate

Say "stop ponytail" or "normal mode". Ask for Ponytail again to resume within the conversation.

## More

Full upstream docs and examples: https://github.com/DietrichGebert/ponytail

## Orion / Termux-AI integration

Load this manual with `skill("ponytail-help")`. Upstream slash-command spellings are intent examples, not newly installed terminal commands. Read `instructions/skills/core/bootstrap/SKILL.md` and the applicable core skill(s) before acting. Repository editing, verification, privacy, evidence, and safety rules take precedence over this imported domain guidance.
