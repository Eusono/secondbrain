# SecondBrain Constitution (`AGENTS.md`)

This repository is a portable, file-based knowledge workspace owned by its user, not a hosted service managed by the template publisher. Every AI assistant works on the same canonical Markdown files.

> **The chat forgets; files don't.**
> Conversations compact and disappear. Persist durable decisions, project state, dated events, lessons, and cross-cutting facts in files during the session in which they occur.

---

## Imports

Load the living contract and permanent memory index before acting:

@./constraints.md
@./memory/MEMORY.md

If the active harness displays either `@` import literally instead of expanding it at startup, read both `constraints.md` and `memory/MEMORY.md` before taking any other action.

---

## Context Split & Area Loading

- **One canonical source per directory:** `AGENTS.md` is the master instruction file at root and inside each knowledge area. Sibling `CLAUDE.md` and `GEMINI.md` symlinks point to `AGENTS.md`; always edit `AGENTS.md` rather than replacing symlinks with copies. On environments where symlinks are unavailable, read `AGENTS.md` explicitly.
- **Startup context (always loaded — keep lean):** Root `AGENTS.md`, `constraints.md`, `memory/MEMORY.md`, and the active area's `AGENTS.md`. Keep these concise and free of chronological logs or volatile counters (advisory target: `< 32 KB` combined).
- **Situational context (fetched on demand):** Living project/topic notes, `<area>/history/sessions/YYYY-MM-DD.md`, `constraints-log.md`, templates, and runbooks. These grow without cap.
- **Read-only answers need no filing ceremony:** Answer simple lookups and exploratory questions directly without creating session-log noise. Persist meaningful decisions, investigations, plans, and state changes promptly; confirm target scope before external writes or commits.

---

## State, Events, Lessons, and Memory

| Kind | Question It Answers | Canonical Owner | Update Rule |
| :--- | :--- | :--- | :--- |
| **Living State** | *What is true right now?* | `<area>/projects/<slug>.md` (with `Status: active` or `Status: closed`) or topic note | Update current state in place; keep pointers in `README.md` / `<area>/AGENTS.md` concise and update them only when status, title, or path changes. |
| **Dated Events** | *What happened on that date?* | `<area>/history/sessions/YYYY-MM-DD.md` | Prepend `### YYYY-MM-DD — [Topic]` entries newest-first; link to living notes. Never rewrite historical events as current state and never log new events inline inside `AGENTS.md`. |
| **Lessons** | *What surprised us and how do we prevent a repeat?* | `skills/lessons.md` | Prepend a dated post-mortem ending with `- **Promoted to:** [[path]]` (pointing to a real file) or `- **Disposition:** ledger-only`. |
| **Durable Memory** | *What cross-cutting fact or tool recipe outlives one task?* | `memory/<slug>.md`, indexed once in `memory/MEMORY.md` | Date the observation and cite its source. Search first and update existing cards instead of duplicating. Verify dated memory against the owning file or live source before asserting it as current. |

---

## Routing & Precedence

| Path | Scope & Owner |
| :--- | :--- |
| `personal/` | Personal notes, goals, projects (`personal/projects/`), and `personal/history/sessions/`. |
| `work/` | Professional projects (`work/projects/`), runbooks, decisions, and `work/history/sessions/`. |
| `lab/` | Experiments, prototypes, research, and `lab/history/sessions/`. |
| `personal/code/`, `work/code/`, `lab/code/` | Gitignored external code repositories; keep clean of Brain and agent artifacts. |
| `memory/` | Cross-cutting memory cards (`memory/*.md`) and single-line index (`memory/MEMORY.md`). |
| `skills/` & `.agents/skills/` | `skills/lessons.md`, canonical rituals (`skills/rituals/*.md`), and thin portable harness adapters. |
| `state/` | Tracked portable operational state: `state/config.json`, owner `state/workspace.json` (created lazily on init/first durable write), immutable review receipts (`state/session-reviews/`), and pending observations (`state/session-observations/`). |
| `dashboard/` | Tracked deterministic offline checkpoint snapshot (`dashboard/index.html`; regenerated via `_meta/brain-dashboard.py`). |
| `_meta/` | Local stdlib tools (`_meta/brain-health.py`, `_meta/brain-search.py`, `_meta/session-ledger.py`, `_meta/brain-checkpoint.py`, `_meta/brain-dashboard.py`, `_meta/brain-upgrade.py`), manifest/baselines, and beginner guides (`_meta/guides/`). |
| `_inbox/` & `_templates/` | Unsorted incoming notes (`_inbox/`) and optional note shapes (`_templates/`). |
| `local/` & `scratch/` | Gitignored machine-local state (SQLite index, bindings, locks, recovery journals in `local/`) and temporary work (`scratch/`). Never leave the only copy of durable knowledge here. |

> **Routing & Precedence Rules:**
> 1. Every non-hidden top-level directory must appear in the Routing Table; add a row in the same edit when adding a new area.
> 2. Where a fact already has an owner, link to it (`[[path]]` or relative Markdown link) rather than copying it.
> 3. `constraints.md` owns active rules (`constraints-log.md` owns rule history); living notes own current state; `<area>/history/sessions/` owns dated events; `state/` owns portable config and review evidence; external repos and authorized live systems outrank notes. "Newer wins" applies *inside* the owning store, never by letting an index or snapshot override the owner.

---

## Retrieval, Health & Checkpointing

- **Search first:** Before reconstructing known context, run `python3 _meta/brain-search.py "<words or identifier>"` (optionally `--area <area>` or `--json`). Open the canonical owning file; search rank is not factual authority, and historical events never override active owners. If a known note is hard to find, repair its title, link, or index entry and retry the query.
- **Integrity check (`/brain-health`):** Run `python3 _meta/brain-health.py --quick` (or `--full`) per [skills/rituals/health.md](skills/rituals/health.md).
- **Checkpoint (`/brain-checkpoint`):** Near the end of a session or day, run [skills/rituals/checkpoint.md](skills/rituals/checkpoint.md) to file state and dated events, capture genuine lessons/memories, verify health, and execute a deterministic **local-only** Commit K / Commit R / conditional Commit D transaction via `python3 _meta/brain-checkpoint.py` (with verified-prefix OMP session review via `python3 _meta/session-ledger.py`, or `--no-omp` when OMP tracking is unavailable). All automated commits to this Brain occur exclusively through `_meta/brain-checkpoint.py` (explicitly authorized user Git operations remain permitted). A Git remote is entirely optional; no network or remote operation is part of checkpointing.
- **Template upgrade (`/brain-upgrade`):** Upgrade template-owned engine files offline from a local release directory via `python3 _meta/brain-upgrade.py --from <release-dir>` per [skills/rituals/brain-upgrade.md](skills/rituals/brain-upgrade.md).

---

## Evolving This Brain

- **Add a knowledge area:** Create `<area>/AGENTS.md`, `<area>/history/sessions/.gitkeep`, and optional `CLAUDE.md`/`GEMINI.md` symlinks to `AGENTS.md`; add a row to the Routing Table above; run `python3 _meta/brain-health.py --quick`.
- **Add a repeatable ritual or skill:** Write one canonical Markdown workflow in `skills/rituals/<name>.md` (or `skills/<name>/SKILL.md`). If slash-skill discovery helps, add a thin pointer in `.agents/skills/<name>/SKILL.md` rather than duplicating instructions.
- **Connect external skills or MCP tools:** Manually inspect source code, permissions, and data destinations first (`HC-08`), keep credentials outside tracked files (`HC-01`), verify read-only access before enabling writes (`HC-03`), and record non-obvious usage recipes in `memory/system_<name>.md`.
- **Change rules or workflows:** Show the exact diff, agree material safety changes with the owner, log any Hard Line edit in `constraints-log.md`, and verify with `python3 _meta/brain-health.py --quick`.

---

## Voice

Write clear, direct, factual prose in the owner's preferred voice without filler, flattery, or unrequested AI attribution.
