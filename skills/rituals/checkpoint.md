# Ritual: Checkpoint (`skills/rituals/checkpoint.md`)

Save durable knowledge from the current session into canonical files, verify workspace integrity, execute a deterministic **local-only** two-commit checkpoint (`_meta/brain-checkpoint.py`), and record verified-prefix portable session review receipts (`_meta/session-ledger.py`).

> **Development Status (Phase 3A–3D Active — Deterministic Local Transaction & Offline Snapshot)**
> - **Active now:** Knowledge filing, dated session events, lesson/memory capture, ranked local search (`_meta/brain-search.py`), blocking integrity checks (`_meta/brain-health.py`), verified-prefix portable OMP session ledger (`_meta/session-ledger.py`), deterministic local checkpoint transactions (`_meta/brain-checkpoint.py`: Commit K -> Revalidate -> Commit R -> conditional Commit D + idempotent `--recover`), and deterministic committed-`HEAD` offline checkpoint dashboard (`_meta/brain-dashboard.py` -> `dashboard/index.html`).
> - **Hard safety invariants (`HC-05`, `HC-06`):** All automated commits to SecondBrain occur exclusively through `_meta/brain-checkpoint.py` (explicitly authorized user Git operations remain permitted). A Git remote is completely optional—all core functionality works with no configured remote. Checkpointing is **always local-only**: never run `git fetch`, `git pull`, `git rebase`, `git push`, or any remote/network transfer during this ritual. Owner-installed Git hooks receive local-only Git environment restrictions (`GIT_ALLOW_PROTOCOL=""`, `GIT_NO_LAZY_FETCH=1`, `GIT_TERMINAL_PROMPT=0`), while remaining owner-trusted code rather than an OS sandbox.
---

## Deterministic Checkpoint Sequence

Run near the end of a meaningful work session or day (not after trivial read-only lookups). Always invoke tools with a compatible Python 3.11+ interpreter (if default `python3` is older than 3.11, use your explicit Python 3.11+ path).

1. **Inspect checkpoint readiness and pending session reviews (read-only):**
   ```sh
   python3 _meta/brain-checkpoint.py --status
   python3 _meta/session-ledger.py status
   ```
   - If `--status` reports pending local recovery journals, run `python3 _meta/brain-checkpoint.py --recover` before starting a new checkpoint.
   - If OMP session tracking is unavailable or incomplete, note that honestly and continue with ordinary local checkpointing (pass `--no-omp` if desired); never report an unavailable store as zero outstanding sessions.

2. **Capture frozen review boundaries BEFORE writing receipts or closing the session:**
   ```sh
   python3 _meta/session-ledger.py capture --json
   ```
   - Review the actual relevant session content before attesting to coverage. A valid prefix hash proves the reviewed bytes did not change; it does not prove knowledge was extracted.
   - Keep the captured `<session_id>:<byte_offset>:<sha256>` boundary frozen. Do not advance the boundary to a later EOF merely because closing messages arrive during checkpointing.

3. **Update living state, dated events, lessons, memory, and `_inbox/`:**
   - Update current project/topic state in canonical owning files (`<area>/projects/<slug>.md` with `Status: active` or `Status: closed`). Update index pointers in `README.md` or `<area>/AGENTS.md` only when status, title, or path changed.
   - Prepend one concise `### YYYY-MM-DD — [Topic]` entry in the owning area's `<area>/history/sessions/YYYY-MM-DD.md` linking to affected living notes.
   - Prepend genuine surprises/rework in `skills/lessons.md` ending with `- **Promoted to:** [[path]]` or `- **Disposition:** ledger-only`.
   - Update or create reusable `memory/<slug>.md` cards (dated with source) and keep exact 1:1 pointers in `memory/MEMORY.md`.
   - Place unsorted open questions in `_inbox/` without copying raw transcripts or secrets (`HC-01`).

4. **Establish explicit scope and protect unrelated work (`HC-07`):**
   - Inspect `git status --short` and identify the exact authorized file paths belonging to this session.
   - Never include `local/`, `scratch/`, `secrets/`, `.env*`, `*/code/`, or manually edited files under `state/session-reviews/` or `state/session-observations/`.
   - Preview with `--dry-run`:
     ```sh
     python3 _meta/brain-checkpoint.py --dry-run --path <path1> --path <path2> -m "docs(checkpoint): <summary>"
     ```
   - Unrelated staged and unstaged changes are preserved automatically; overlapping staged+unstaged edits on a targeted path are refused until resolved.

5. **Execute the deterministic local Commit K -> Revalidate -> Commit R transaction:**
   - With verified knowledge updates and reviewed OMP session(s):
     ```sh
     python3 _meta/brain-checkpoint.py \
       --path <path1> --path <path2> \
       -m "docs(checkpoint): <concise summary of saved knowledge>" \
       --review-boundary "<session_id>:<byte_offset>:<prefix_sha256>"
     ```
   - For a genuine no-new-knowledge review against verified `HEAD` (without fabricating an empty commit):
     ```sh
     python3 _meta/brain-checkpoint.py \
       --no-new-knowledge \
       --review-boundary "<session_id>:<byte_offset>:<prefix_sha256>"
     ```
   - For an ordinary local checkpoint without OMP tracking:
     ```sh
     python3 _meta/brain-checkpoint.py \
       --no-omp --path <path1> -m "docs(checkpoint): <concise summary>"
     ```
   - What the engine enforces automatically:
     - Blocking integrity audit via `sys.executable _meta/brain-health.py --quick --json` against the exact isolated commit index.
    - User-configured Git hooks (`pre-commit`, `prepare-commit-msg`, `commit-msg`, `post-commit`) executed with local-only Git environment restrictions (owner-installed hooks remain trusted owner code, not sandboxed) and `commit.gpgSign` signing policy.
    - Atomic compare-and-swap branch update (`git update-ref <branch> <new> <expected-old>`) and `.git/index.lock` + SHA-256 verified real-index reconciliation.
    - Full revalidation of Commit K, workspace/session identity, predecessor receipt chains, and frozen transcript prefixes before Commit R.
    - Batching all receipts and non-acknowledging pending observations into one Commit R (`state/session-reviews/<sha256>.json`, `state/session-observations/<sha256>.json`).
    - Conditional post-persistence Commit D (`dashboard/index.html`): runs strictly **after** verified Commit K / Commit R completion, renders exclusively from committed Git `HEAD` (never including unrelated uncommitted drafts), rejects arbitrary manually modified HTML, commits ONLY verified deterministic `dashboard/index.html` when changed, and is failure-isolated (a rendering, hook, or signing error never invalidates Commit K or Commit R, never acknowledges sessions, and never discards recovery journals).

6. **Handle interrupted transactions or dashboard errors honestly:**
   - If Commit K failed, no session is acknowledged and the dashboard is not regenerated.
   - If Commit K succeeded but Commit R did not publish, report `"Knowledge saved; session review acknowledgement remains pending."` and resolve via `python3 _meta/brain-checkpoint.py --recover` (or re-review if the transcript prefix changed).
   - If Commit R published but real-index reconciliation was interrupted or blocked by a concurrent Git client, inspect the reported branch state and run `python3 _meta/brain-checkpoint.py --recover`.
   - If knowledge persistence succeeded but dashboard rendering failed, report that knowledge persistence succeeded while `dashboard/index.html` remains stale or unavailable.

7. **Report honestly:**
  - List Commit K SHA (if created), Commit R SHA (if created), Commit D SHA (if created), exact files persisted, acknowledged session IDs + boundaries, any remaining unreviewed tails or pending observations, dashboard status (`committed`, `unchanged`, `rejected_arbitrary_html`, `skipped_unrelated_staged`, `failed_stale`, or `failed_unavailable`), and any untouched unrelated changes.
   - Explicitly note that remote sync is always a separate owner-authorized action (`HC-06`).
