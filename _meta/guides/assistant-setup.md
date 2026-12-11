# Assistant Setup

[Back to README](../../README.md)

SecondBrain stores instructions and knowledge in plain Markdown files so different AI assistants read and update the same workspace. Loading behavior varies by tool and version; confirm what your installed tool actually loads rather than assuming automatic expansion.

---

## Shared Context Convention

- `AGENTS.md` is the canonical instruction file at the repository root and in each knowledge area (`personal/`, `work/`, `lab/`, plus any area you add).
- Sibling `CLAUDE.md` and `GEMINI.md` symlinks point to the adjacent `AGENTS.md`. Edit `AGENTS.md`, never replace symlinks with separate copies. On platforms where Git symlinks are disabled, read `AGENTS.md` directly.
- Root `AGENTS.md` imports `@./constraints.md` and `@./memory/MEMORY.md`. If your assistant displays `@./...` literally instead of expanding it, open both files explicitly before acting.
- Keep thin slash-skill adapters under `.agents/skills/<name>/SKILL.md` pointing to canonical procedures under `skills/rituals/`.

---

## Tool-Specific Notes

| Tool | Recommended Setup |
| :--- | :--- |
| **OMP (`omp`)** *(recommended)* | Launch `omp` at the repository root (optionally inside Orca). OMP natively discovers `AGENTS.md`, expands `@./` imports, and discovers project skills under `.agents/skills/<name>/SKILL.md` (`source: agents:project`). Verify with `omp skill list --json`. |
| **Claude Code** | Uses root and area `CLAUDE.md` symlinks; verify `@./constraints.md` and `@./memory/MEMORY.md` are loaded in context. |
| **Gemini CLI** | Uses root and area `GEMINI.md` symlinks; verify configured context filename and import loading. |
| **Codex** | Uses `AGENTS.md` discovery; attach or read `constraints.md` and `memory/MEMORY.md` explicitly if `@./` imports are not expanded. |
| **Cursor / Windsurf** | Attach `AGENTS.md`, `constraints.md`, `memory/MEMORY.md`, and the active area `AGENTS.md` via the editor's workspace context mechanism. |
| **Aider** | From repository root: `aider --read AGENTS.md --read constraints.md --read memory/MEMORY.md` (plus `--read <area>/AGENTS.md`). |

---

## Platform & Graceful-Degradation Notes

- Plain Markdown editing and opening `dashboard/index.html` work offline in any editor/browser.
- Local tooling requires Git (with configured commit identity) and a maintained Python 3.11+ installation (standard library only; no `requirements.txt`, `pip`, virtual environment, or installer). On macOS, Homebrew or Python.org is recommended over Apple's system Python (neither is mandatory); invoke your compatible interpreter explicitly if default `python3` is older.
- **When SQLite FTS5 is unavailable:** `_meta/brain-search.py` automatically falls back to deterministic direct-file search with zero setup.
- **When OMP session tracking is unavailable (or after moving transcripts across paths):** `_meta/session-ledger.py` reports the store status honestly without claiming zero pending sessions, `_meta/brain-checkpoint.py --no-omp` performs ordinary local checkpoints cleanly, and restored transcripts from another checkout path can be explicitly rebound without modifying raw transcript bytes via `python3 _meta/session-ledger.py rebind --transcript <path> --session-id <id>`. Owner-installed Git hooks run with local-only Git environment restrictions (`GIT_ALLOW_PROTOCOL=""`, `GIT_NO_LAZY_FETCH=1`, `GIT_TERMINAL_PROMPT=0`), though hooks remain owner-trusted code rather than an OS sandbox.
- POSIX `fcntl` file locking, `dir_fd` `O_NOFOLLOW` traversal, symlink checks, clean-clone onboarding, and 20-scenario simulated two-machine acceptance are validated on macOS (`darwin arm64`, local APFS, Python 3.11.16 & 3.15.2). Physical two-machine hardware tests, network filesystems (NFS/SMB), Linux, and Windows require separate validation before being claimed as supported.
