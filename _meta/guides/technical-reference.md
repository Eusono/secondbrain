# SecondBrain Technical Reference

[Back to README](../../README.md)

This reference documents SecondBrain's repository layout, CLI tools, local checkpoint and recovery procedures, OMP session ledger, cross-root transcript rebinding, and multi-machine synchronization.

---

## 1. Prerequisites & Validated Environment

SecondBrain uses the Python standard library only—no `requirements.txt`, `pip install`, virtual environment, bootstrap prompt, background server, or SecondBrain-managed software installer.

- **Git:** Installed and configured with a local or global commit identity (`git config user.name` and `git config user.email`).
- **Python 3.11 or newer:** A maintained Python 3.11+ installation. On macOS, an independently maintained installation (for example from Homebrew or Python.org) is recommended over Apple's system Python, though no specific distributor is mandatory. If default `python3` is older than 3.11, invoke your compatible interpreter explicitly (for example `/opt/homebrew/bin/python3 _meta/brain-health.py --full` or `python3.11 _meta/brain-health.py --full`); tools spawn child Python helpers via `sys.executable`.
- **SQLite FTS5:** Recommended for fast ranked search, but optional; deterministic direct-file search fallback operates automatically when FTS5 is unavailable.
- **AI assistant:** Any installed and authenticated compatible AI coding assistant. OMP (`omp`, optionally inside Orca) is recommended because it expands `@./` imports natively, discovers `.agents/skills/`, and pairs with the OMP session ledger; see [Assistant Setup](assistant-setup.md).
- **Browser:** Any standard web browser for viewing the optional offline dashboard snapshot (`dashboard/index.html`, zero JavaScript or network requests).
- **Validated scope:** Clean-clone onboarding, POSIX `fcntl` locking, `dir_fd` `O_NOFOLLOW` path safety, and simulated two-machine acceptance are validated on Apple Silicon macOS (`darwin arm64`, local APFS) with Python 3.11.16 and Python 3.15.2. Physical two-machine hardware tests, network filesystems (NFS/SMB), Linux, and Windows remain unvalidated.

---

## 2. Repository Map

| Path | Tracked? | Purpose |
| :--- | :---: | :--- |
| `AGENTS.md` (+ `CLAUDE.md`, `GEMINI.md` symlinks) | Yes | Root constitution, routing table, and startup `@./` imports |
| `constraints.md` & `constraints-log.md` | Yes | Active hard boundaries (`HC-01`..`HC-10`) and separate historical change log |
| `personal/`, `work/`, `lab/` | Yes | Knowledge areas with `AGENTS.md`, `projects/`, and `history/sessions/` |
| `memory/MEMORY.md` & `memory/*.md` | Yes | Single-line memory index and durable cross-cutting memory cards |
| `skills/lessons.md`, `skills/rituals/`, `.agents/skills/` | Yes | Lessons flywheel, canonical rituals, and thin OMP/cross-harness adapters |
| `state/config.json` | Yes | Portable, schema-versioned non-secret settings and retrieval defaults |
| `state/workspace.json` | Yes *(owner)* | Stable workspace UUIDv4 (absent in clean starter; generated lazily on init or first durable write) |
| `state/session-reviews/`, `state/session-observations/` | Yes | Immutable content-addressed review receipts and non-acknowledging pending observations |
| `dashboard/index.html` | Yes | Deterministic offline checkpoint snapshot rendered exclusively from committed Git `HEAD` |
| `_meta/` | Yes | Stdlib tooling (`brain_common.py`, `brain-health.py`, `brain-search.py`, `session-ledger.py`, `brain-checkpoint.py`, `brain-dashboard.py`, tests) and guides |
| `_inbox/`, `_templates/` | Yes | Incoming triage folder and optional Markdown templates |
| `local/`, `scratch/`, `secrets/`, `*/code/` | Ignored | Machine-local SQLite DB/bindings/locks/journals, temp scratch, secrets, and external repos |

---

## 3. CLI Command Reference

All commands run from the repository root using Python 3.11+ (or pass `--root <path>`):

- **Ranked local search:**
  ```sh
  python3 _meta/brain-search.py "<query>" [--area work] [--limit 10] [--json] [--rebuild] [--status]
  ```
  Automatically builds and incrementally maintains `local/brain-search.db` (SQLite FTS5) on supported POSIX hosts. Native Windows uses read-only direct-file search on local drives without creating the index.
- **Session ledger inspection, boundary capture, and explicit cross-root rebinding:**
  These commands support native Windows on local NTFS drives.
  ```sh
  python3 _meta/session-ledger.py status [--json]
  python3 _meta/session-ledger.py capture [--json]
  python3 _meta/session-ledger.py rebind --transcript <path> [--session-id <id>] [--json]
  ```
- **Deterministic local checkpoint and recovery:**
  On Windows, use Git for Windows with `git hook run` support and a checkout on a local NTFS drive. Symlink privileges are not required for standard `core.symlinks=false` checkouts. Checkpointing remains local-only.
  ```sh
  python3 _meta/brain-checkpoint.py --status [--json]
  python3 _meta/brain-checkpoint.py --dry-run --path <file>... -m "<msg>" [--json]
  python3 _meta/brain-checkpoint.py --path <file>... -m "<msg>" [--review-boundary "<id>:<offset>:<sha256>"] [--review-session <id>] [--no-omp] [--json]
  python3 _meta/brain-checkpoint.py --no-new-knowledge --review-boundary "<id>:<offset>:<sha256>" [--json]
  python3 _meta/brain-checkpoint.py --recover [--abandon-pending-ack] [--json]
  ```
- **Offline checkpoint dashboard:**
  ```sh
  python3 _meta/brain-dashboard.py                # Regenerate strictly to dashboard/index.html from committed Git HEAD
  python3 _meta/brain-dashboard.py --check        # Read-only freshness check (missing / current / stale / invalid_or_unverifiable)
  python3 _meta/brain-dashboard.py --render-only  # Read-only render from committed Git HEAD without writing to disk
  ```
- **Health and release validation:**
  ```sh
  python3 _meta/brain-health.py --quick [--json]   # Fast deterministic integrity + read-only dashboard freshness
  python3 _meta/brain-health.py --full [--json]    # Adds local Python/SQLite/Git/OMP runtime probes
  python3 _meta/brain-health.py --release [--json] # Strict release gate (runs phase test suites + dashboard --check)
  ```

---

## 4. Checkpoint Workflow, Safety Guarantees & Recovery

Full operational steps live in [`skills/rituals/checkpoint.md`](../../skills/rituals/checkpoint.md), [`skills/rituals/health.md`](../../skills/rituals/health.md), and [`skills/rituals/brain-upgrade.md`](../../skills/rituals/brain-upgrade.md).

- **Checkpoint-only automated commits:** All automated commits to SecondBrain occur exclusively through `_meta/brain-checkpoint.py`. Explicitly authorized user Git operations remain permitted.
- **Optional remote & local-only execution (`HC-05`, `HC-06`):** A Git remote is completely optional—every core SecondBrain capability works locally with zero configured remotes. Checkpointing never runs `git fetch`, `git pull`, `git rebase`, or `git push`.
- **Commit sequence:**
  1. **Commit K:** Persists explicitly authorized canonical knowledge files (and lazily initialized `state/workspace.json` when needed) via an isolated Git index after passing blocking `--staged-scope` health validation.
  2. **Revalidate -> Commit R:** Re-verifies Commit K, workspace identity, receipt ancestry, and frozen transcript byte prefixes before batching immutable review receipts (`state/session-reviews/<sha256>.json`) and pending observations (`state/session-observations/<sha256>.json`) into Commit R.
  3. **Conditional Commit D:** Runs strictly **after** Commit K/R succeed. Executes the committed `HEAD` dashboard renderer (`-I -B`), verifies unfiltered raw UTF-8 blob bytes, rejects arbitrary manual edits to `dashboard/index.html`, and commits `dashboard/index.html` only when changed. Any Commit D failure is isolated and never invalidates Commit K or Commit R.
- **Git hooks & signing:** User-configured hooks (`pre-commit`, `prepare-commit-msg`, `commit-msg`, `post-commit`) and `commit.gpgSign` are respected. Manually invoked hooks receive local-only Git environment restrictions (`GIT_ALLOW_PROTOCOL=""`, `GIT_NO_LAZY_FETCH=1`, `GIT_TERMINAL_PROMPT=0`), though owner-installed hooks remain owner-trusted code rather than an OS sandbox.
- **Recovery (`--recover`):**
  - Inspect pending journals read-only with `python3 _meta/brain-checkpoint.py --status`.
  - If a failure occurred between Commit K and Commit R, knowledge in Commit K is preserved while session acknowledgement stays pending; run `python3 _meta/brain-checkpoint.py --recover` to revalidate and complete Commit R (or `--recover --abandon-pending-ack` if Commit K/R was intentionally displaced).
  - If Commit D published to Git history before worktree write or real-index reconciliation completed (`committed_reconcile_pending`), run `python3 _meta/brain-checkpoint.py --recover` to reconcile `dashboard/index.html` without disturbing unrelated staged work or K/R persistence.

---

## 5. Session Ledger & Cross-Root Transcript Rebinding

- **What travels with synchronized Git history:** Canonical Markdown notes, rules (`constraints.md` + `constraints-log.md`), `state/config.json`, `state/workspace.json`, committed review receipts (`state/session-reviews/`), committed pending observations (`state/session-observations/`), and the tracked `dashboard/index.html` snapshot.
- **What stays machine-local:** `local/brain-search.db` (rebuilds automatically on first search), raw conversation transcripts, local bindings (`local/session-bindings.json`), locks, recovery journals, and external credentials (`HC-01`).
- **Verification boundary:** Synchronized Git history proves *which exact transcript prefixes were persisted by which reachable commits* and records *known pending observations*. Locally available transcripts are required to verify live prefixes, detect unreviewed appended tails, or discover unrecorded local conversations. When OMP tracking is unavailable, ordinary local checkpointing continues cleanly via `--no-omp` without falsely claiming zero pending reviews.
- **Explicit cross-root rebinding:** If you restore a raw OMP transcript onto another machine or checkout path, passive discovery will not automatically claim a foreign-path file. Explicitly rebind it with:
  ```sh
  python3 _meta/session-ledger.py rebind --transcript /path/to/restored.jsonl --session-id <session_id>
  ```
  Rebinding requires matching committed `workspace_id`, native `session_id`, ancestor-and-leaf `O_NOFOLLOW` regular-file verification, and exact byte-for-byte committed prefix verification in `HEAD`. Original transcript bytes are never modified, the binding is stored only in gitignored `local/session-bindings.json`, committed prefix proof is re-verified on every subsequent discovery and checkpoint check, and rebinding **never** acknowledges a session.

---

## 6. Multi-Machine Synchronization & Dashboard Merge Procedure

A clone restores your last **shared checkpoint**, not unshared local edits or raw conversations:

1. Clone your owner-controlled private Brain repository onto the new machine and verify with `python3 _meta/brain-health.py --full`.
2. Push and pull manually outside `/checkpoint` only against an owner-approved private remote (`HC-06`).
3. **Merging two offline machines:** Canonical Markdown notes in separate files and content-addressed receipts/observations (`state/session-reviews/<sha256>.json`, `state/session-observations/<sha256>.json`) merge conflict-free. If both offline branches committed Commit D (`dashboard/index.html`), the single derived HTML file may conflict during an explicitly authorized user `git merge`. Resolve cleanly:
   ```sh
   git checkout --ours dashboard/index.html
   git add dashboard/index.html
   git commit --no-edit
   python3 _meta/brain-dashboard.py
   python3 _meta/brain-checkpoint.py --path dashboard/index.html -m "docs(dashboard): update merged snapshot"
   ```
   *(Or omit the final manual dashboard checkpoint command and let your next regular checkpoint commit the refreshed snapshot via Commit D.)*

---

## 7. Configuration & Extending SecondBrain

- **Retrieval & checkpoint policy (`state/config.json`):** Edit portable non-secret settings (`tokenizer`, `bm25_weights`, `recency_mode`, `exclude_paths`, `default_limit`, `checkpoint.deny_prefixes`). Running `python3 _meta/brain-search.py "<query>"` automatically rebuilds the local SQLite index when retrieval configuration changes; `brain-dashboard.py` fails closed on invalid committed `state/config.json` or invalid committed `state/workspace.json` (absent `state/workspace.json` remains valid for an uninitialized starter).
- **Add a new knowledge area (e.g., `learning/`):** Create `learning/AGENTS.md`, `learning/history/sessions/.gitkeep`, and optional `CLAUDE.md`/`GEMINI.md` symlinks pointing to `AGENTS.md`; add a row to the Routing Table in [`AGENTS.md`](../../AGENTS.md); verify with `python3 _meta/brain-health.py --quick`.
- **Modify safety rules:** Review the diff with the owner, update [`constraints.md`](../../constraints.md), record a dated rationale entry in [`constraints-log.md`](../../constraints-log.md), and verify with `python3 _meta/brain-health.py --quick`.
- **Related guides:** [Getting Started](getting-started.md) · [Assistant Setup](assistant-setup.md) · [Optional Integrations](optional-integrations.md)

---

## 8. Deferred v1.1 Improvements

- **Staged Git blob batching in `_meta/brain-health.py --staged-scope`:**
  - **Motivation & profiling evidence (macOS `darwin arm64`, APFS, Python 3.11.16 & 3.15.2):** During v1.0 release preparation, `_meta/tests/test_checkpoint.py` (`35` tests, `99` `run_checkpoint()` and `52` `recover_checkpoint()` calls) completed in `472.4 s` on Python 3.15.2. Micro-benchmarking showed that per-test fixture construction (`_create_repo()`, `42` calls total at `124.9 ms`/call) accounted for only `4.37 s` (`0.93%`) in `setUp()` / `5.25 s` (`1.11%`) overall, while reusing a class-level bare starter with `git clone` + `git remote remove origin` + config took `121.4 ms`/call (`4.44 s` including `190.9 ms` `setUpClass` setup — zero runtime gain). Subprocess instrumentation of three representative tests (`65.30 s` on Python 3.15.2 vs. `60.87 s` on Python 3.11.16, `+7.3%`) showed `98.3%` of wall time in child subprocesses and `67.7%` (`44.24 s` across `21` calls) in `_meta/brain-health.py --quick --staged-scope --json`. Profiling a single `--quick --staged-scope` audit on the `37`-file starter repository measured `1.861 s` total (`176` subprocesses / `1.596 s`), dominated by `131` per-file `git show :<path>` subprocess invocations (`1.193 s`, `9.1 ms` avg) across `check_secret_hygiene` (`629.7 ms`), `check_link_integrity` (`460.1 ms`), `check_merge_conflicts` (`411.5 ms`), and `check_constraints_log_guard` (`216.5 ms`).
  - **v1.0 disposition:** Deferred to v1.1 to preserve RC1 production-code identity across the v1.0 release candidate; `RELEASE_TEST_SUITE_TIMEOUT_SEC` was raised from `420` to `900` seconds while keeping timeouts blocking and operational checkpoint timeouts unchanged.
  - **Planned v1.1 approach:** Read staged candidate index blobs once per audit via a single `git cat-file --batch` stream (or per-audit in-memory staged-blob cache keyed by `(rel_path, blob_oid)`) instead of spawning per-file `git show` subprocesses across checks, preserving exact staged-scope validation semantics while reducing both checkpoint latency and release-test wall time.
