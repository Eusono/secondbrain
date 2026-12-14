# Upgrading SecondBrain

SecondBrain separates template-owned engine files (`_meta/`, `skills/rituals/`, `.agents/skills/brain-*`) from your personal knowledge (`personal/`, `work/`, `lab/`, `memory/`, `skills/lessons.md`, `README.md`, `dashboard/`, and `state/workspace.json`).

The built-in upgrader (`_meta/brain-upgrade.py`) uses `_meta/manifest.json` and `_meta/baselines/` to update template files without overwriting your notes or customized rules.

## Upgrading with your assistant

Open your assistant in your Brain's root directory and run:

> `/brain-upgrade`

Your assistant will clone the latest upstream template into a temporary directory outside your repo, compare its `_meta/manifest.json` against yours, preview changes with `--dry-run`, apply clean updates, and walk you through any shared-file merges (`AGENTS.md`, `constraints.md`, `.gitignore`).

## Upgrading manually from the CLI

1. **Clone the upstream release into a temporary directory** (outside your Brain repo):

   ```bash
   TMP_UPSTREAM=$(mktemp -d /tmp/secondbrain-upstream-XXXXXX)
   git clone --depth 1 https://github.com/Eusono/secondbrain.git "$TMP_UPSTREAM"
   ```

2. **Preview the upgrade (read-only):**

   ```bash
   python3 _meta/brain-upgrade.py --from "$TMP_UPSTREAM" --dry-run
   ```

   If any `dist` file shows a `conflict` (for example, you edited a script in `_meta/`), back up or reconcile your local edit before applying.

3. **Apply clean updates:**

   ```bash
   python3 _meta/brain-upgrade.py --from "$TMP_UPSTREAM" --apply
   ```

   - `state/config.json` receives new default keys additively without overwriting your existing settings.
   - Customized `AGENTS.md`, `constraints.md`, and `.gitignore` files are never overwritten; they are marked `manual_merge`.

4. **Review customized shared files (if `manual_merge` items were reported):**

   ```bash
   python3 _meta/brain-upgrade.py --from "$TMP_UPSTREAM" --diff-shared
   ```

   Merge any new upstream rules or capabilities into your local files, then remove `"$TMP_UPSTREAM"`.

5. **Verify health and checkpoint:**

   ```bash
   python3 _meta/brain-health.py --quick
   ```

   Once health passes, ask your assistant to checkpoint your work (`Checkpoint my work`).

## Recovery

If `--apply` is interrupted mid-run, restore safely from the pre-apply journal before retrying:

```bash
python3 _meta/brain-upgrade.py --recover
```

## Pre-manifest (`v1.0.0`) repositories

Repositories created from `v1.0.0` before `_meta/manifest.json` was added do not have an automated upgrade baseline. If you haven't customized much yet, the simplest path is to clone `v1.1.0+` fresh; otherwise, copy `_meta/`, `skills/rituals/`, and `.agents/skills/brain-*` from a `v1.1.0+` clone and remove `.agents/skills/checkpoint` and `.agents/skills/health`.
