# Ritual: Template Upgrade (`skills/rituals/brain-upgrade.md`)

Upgrade template-owned SecondBrain engine files (`_meta/`, `skills/rituals/`, `.agents/skills/brain-*`) cleanly from a local release directory while preserving all user notes, custom skills, and customized rules.

> **Hard Safety Invariants**
> - `_meta/brain-upgrade.py` is **strictly offline**: it reads only from a local `--from <release-dir>` path that you provide. Never run automatic network pulls inside SecondBrain scripts.
> - User-owned directories (`personal/`, `work/`, `lab/`, `memory/`, `local/`, `scratch/`, `*/code/`, `state/workspace.json`, `state/session-reviews/`, `state/session-observations/`, `dashboard/`, `README.md`, `constraints-log.md`, `skills/lessons.md`) are never modified by the upgrader.
> - Repositories created before `_meta/manifest.json` (`v1.0.0`) do not have an automated upgrade baseline and must be migrated manually.

---

## Deterministic Upgrade Sequence

1. **Obtain a local release directory (outside this repo):**
   - Clone or unpack the target SecondBrain release into a separate directory (for example, `/tmp/secondbrain-v1.2.0` or a sibling clone). Do not point `--from` at this repository itself.

2. **Run a dry-run preview first (read-only):**
   ```sh
   python3 _meta/brain-upgrade.py --from /path/to/secondbrain-release --dry-run
   ```
   - Inspect every planned `add`, `update`, `remove`, `merge_config`, `manual_merge`, and `conflict`.
   - If any `conflict` is reported on a `dist` file (for example, you customized `_meta/brain-search.py` locally), resolve or back up your local edit before applying. `--apply` refuses to overwrite modified `dist` files.

3. **Apply clean distribution and config updates:**
   ```sh
   python3 _meta/brain-upgrade.py --from /path/to/secondbrain-release --apply
   ```
   - The upgrader acquires `local/locks/upgrade.lock`, verifies Git has no in-progress merge/rebase or staged overlap, journals original bytes and POSIX modes (`0755`/`0644`) under `local/upgrade-journals/`, applies updates atomically, publishes `_meta/manifest.json` last, and runs `python3 _meta/brain-health.py --quick`.
   - If an interruption ever occurs mid-apply, run `python3 _meta/brain-upgrade.py --recover` to restore safely without overwriting newer edits.

4. **Review customized shared files (`AGENTS.md`, `constraints.md`, `.gitignore`):**
   - If `--apply` reported `manual_merge` items, inspect the exact upstream changes (`base -> release`) alongside your local customizations (`base -> local`):
     ```sh
     python3 _meta/brain-upgrade.py --from /path/to/secondbrain-release --diff-shared
     ```
   - Identify any **new capabilities, workflows, or rules** introduced in the new release that do not exist yet in your customized `AGENTS.md` or `constraints.md`, and propose merging them cleanly with the owner.
   - **Co-editing rule (`HC-04`):** If any Hard Line under `constraints.md` (`## Won't do`) changes, obtain explicit owner approval and append a matching dated entry in `constraints-log.md`.

5. **Verify health and checkpoint:**
   ```sh
   python3 _meta/brain-health.py --quick
   ```
   - Once health passes, run `/brain-checkpoint` (`skills/rituals/checkpoint.md`) to commit the upgraded files cleanly. Do **not** run `_meta/brain-dashboard.py` before committing; `/brain-checkpoint` refreshes `dashboard/index.html` from committed `HEAD` automatically.
