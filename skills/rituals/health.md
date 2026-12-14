# Ritual: Health Audit (`skills/rituals/health.md`)

Verify structural integrity, link accuracy, memory-index truth, constraint-log compliance, portable state schemas, ignore boundaries, and startup context size.

---

## Commands

- **Quick workspace integrity check (fast, deterministic, offline):**
  ```sh
  python3 _meta/brain-health.py --quick
  ```
- **Full check (workspace integrity + local runtime tool probes):**
  ```sh
  python3 _meta/brain-health.py --full
  ```
- **Strict release gate (invokes Phase 3B–4 test suites and `--check` freshness in a trusted or disposable environment):**
  ```sh
  python3 _meta/brain-health.py --release
  ```
- **Machine-readable JSON output:**
  ```sh
  python3 _meta/brain-health.py --quick --json
  ```

---

## Checks Enforced

1. **Safe file inventory:** Discovers tracked and non-ignored uncommitted files without silent fallback on Git errors, excluding nested repos, sensitive locations, and unsafe symlink escapes.
2. **Required baseline files & `@./` imports:** Confirms canonical core files exist and `AGENTS.md` imports `@./constraints.md` and `@./memory/MEMORY.md` with manual-read fallback guidance.
3. **Symlink parity:** Verifies root and discovered area `CLAUDE.md`/`GEMINI.md` links resolve safely to adjacent `AGENTS.md`.
4. **Routing table completeness:** Confirms every non-hidden top-level workspace directory appears in root `AGENTS.md`.
5. **Merge conflicts & unmerged index:** Detects conflict markers outside code fences and unmerged Git index entries.
6. **Link integrity:** Verifies repo-relative `[[wikilinks]]` and relative Markdown links point to existing in-root targets (rejecting path traversal and unsafe schemes).
7. **Memory index truth:** Enforces 1:1 parity between `memory/MEMORY.md` pointers and `memory/*.md` cards (catching orphans, dangling pointers, and duplicates).
8. **Lesson promotion integrity:** Ensures every dated lesson outside fences in `skills/lessons.md` has `- **Promoted to:** [[...]]` (with an existing target) or `- **Disposition:** ledger-only`.
9. **Constraint co-editing guard:** Validates unique `HC-*` IDs in `constraints.md` and requires a matching `constraints-log.md` update when `## Won't do (hard lines)` changes relative to `HEAD`.
10. **Portable state & config schema:** Validates `state/config.json` (blocking `auto_remote_in_checkpoint: true`, template remote approval, or secret-valued credential entries) and validates `state/workspace.json` when present (leaving an uninitialized starter valid).
11. **Ignore & remote safety:** Verifies `.gitignore` protects local/secret/overlay paths while tracking `.agents/skills/`, flags active automatic push/pull steps in `skills/rituals/checkpoint.md`, and warns non-blockingly if `origin` still points to the public `SecondBrain` template.
12. **Secret hygiene:** Flags high-confidence plaintext keys/tokens/PEM headers in tracked or non-ignored files.
13. **Harness adapters:** Validates `.agents/skills/{brain-checkpoint,brain-health,brain-upgrade}/SKILL.md` frontmatter and ritual targets.
14. **Search wiring (read-only):** Confirms `_meta/brain-search.py` and its direct-file fallback are present, portable retrieval settings & tokenizer are valid, `local/brain-search.db` sidecars are ignored and untracked, and reports FTS5/index status without creating or mutating `local/brain-search.db` (a missing index is normal and never a failure).
15. **Startup context advisory:** Reports UTF-8 byte totals for core + per-area startup chains (`> 32 KB` advisory, `> 64 KB` warning; explicitly labeled as raw file bytes, not model token limits).
16. **Dashboard & phase readiness status:** Verifies implemented Phase 3B–3D tools (`_meta/brain-search.py`, `_meta/session-ledger.py`, `_meta/brain-checkpoint.py`, `_meta/brain-dashboard.py`), portable receipt/observation schemas, read-only `dashboard/index.html` freshness (`--check`), and the Phase 4 multi-machine acceptance suite (`_meta/tests/test_multi_machine_acceptance.py`). A stale derived dashboard is reported as a non-blocking `advisory` in ordinary mode (never implying canonical knowledge is lost) and blocks under `--release`.
17. **Engine-drift advisory:** Compares manifest-owned `dist` files against `_meta/manifest.json` (reporting `"unmanaged"` if absent) and emits one non-blocking advisory when core engine files are locally modified (suppressible via `state/config.json` `upgrade.suppress_engine_drift_advisory: true` or `--suppress-engine-drift`).
18. **Runtime probes (`--full`):** Reports the active Python executable, Python version (`>= 3.11` required), SQLite runtime version and FTS5 availability (with direct fallback preserved), Git availability and commit identity (`user.name`/`user.email`), platform/POSIX capabilities (`fcntl`, `dir_fd`, `O_NOFOLLOW`), and optional `omp` availability (missing optional `omp` never fails health). Machine-specific values stay strictly in diagnostic output and are never written to tracked state or `dashboard/index.html`.
