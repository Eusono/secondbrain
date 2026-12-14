#!/usr/bin/env python3
"""Offline unit tests for `_meta/brain-upgrade.py` and engine-drift advisories."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parents[2]
META_DIR = REPO_ROOT / "_meta"
if str(META_DIR) not in sys.path:
    sys.path.insert(0, str(META_DIR))

import brain_common as bc  # noqa: E402


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bu = _load_module("brain_upgrade", META_DIR / "brain-upgrade.py")
bh = _load_module("brain_health_for_upgrade", META_DIR / "brain-health.py")

STARTER_FILES = (
    ".gitignore",
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    "LICENSE",
    "README.md",
    "constraints.md",
    "constraints-log.md",
    "_meta/brain_common.py",
    "_meta/brain-health.py",
    "_meta/brain-search.py",
    "_meta/session-ledger.py",
    "_meta/brain-checkpoint.py",
    "_meta/brain-dashboard.py",
    "_meta/brain-upgrade.py",
    "_meta/guides/assistant-setup.md",
    "_meta/guides/getting-started.md",
    "_meta/guides/optional-integrations.md",
    "_meta/guides/technical-reference.md",
    "_meta/guides/upgrading.md",
    ".agents/skills/brain-checkpoint/SKILL.md",
    ".agents/skills/brain-health/SKILL.md",
    ".agents/skills/brain-upgrade/SKILL.md",
    "dashboard/.gitkeep",
    "lab/AGENTS.md",
    "lab/CLAUDE.md",
    "lab/GEMINI.md",
    "lab/history/sessions/.gitkeep",
    "memory/MEMORY.md",
    "personal/AGENTS.md",
    "personal/CLAUDE.md",
    "personal/GEMINI.md",
    "personal/history/sessions/.gitkeep",
    "skills/lessons.md",
    "skills/rituals/checkpoint.md",
    "skills/rituals/health.md",
    "skills/rituals/brain-upgrade.md",
    "state/config.json",
    "state/session-observations/.gitkeep",
    "state/session-reviews/.gitkeep",
    "work/AGENTS.md",
    "work/CLAUDE.md",
    "work/GEMINI.md",
    "work/history/sessions/.gitkeep",
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test Owner",
            "GIT_AUTHOR_EMAIL": "owner@example.com",
            "GIT_COMMITTER_NAME": "Test Owner",
            "GIT_COMMITTER_EMAIL": "owner@example.com",
        }
    )
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, check=False)


def _create_repo(dst: Path, version: str = "1.1.0", *, init_git: bool = True) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    for rel in STARTER_FILES:
        src = REPO_ROOT / rel
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if rel == "work/AGENTS.md":
            # Use clean committed starter work/AGENTS.md so local dirty notes in REPO_ROOT do not pollute test fixtures.
            cp_work = subprocess.run(
                ["git", "-C", str(REPO_ROOT), "show", "HEAD:work/AGENTS.md"],
                capture_output=True,
                check=False,
            )
            if cp_work.returncode == 0:
                target.write_bytes(cp_work.stdout)
                continue
        if src.is_symlink():
            os.symlink(os.readlink(src), target)
        else:
            shutil.copy2(src, target)
    bu.write_manifest_and_baselines(dst, version)
    if init_git:
        _git(dst, "init", "-b", "main")
        _git(dst, "add", "-A")
        cp = _git(dst, "commit", "-m", f"chore: initial v{version}")
        assert cp.returncode == 0, cp.stderr
    return dst


class TestBrainUpgrade(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sb_upgrade_test_")
        self.tmp = Path(self._td.name)
        self.user_repo = _create_repo(self.tmp / "user-brain", version="1.1.0", init_git=True)
        self.release_dir = _create_repo(self.tmp / "release-1.2.0", version="1.2.0", init_git=False)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_manifest_check_and_forbidden_path_rejection(self) -> None:
        res = bu.check_manifest_integrity(self.user_repo, check_shared=True)
        self.assertTrue(res["ok"], msg=res["errors"])
        self.assertEqual(res["template_version"], "1.1.0")

        # Validate that user-owned paths are strictly rejected in manifest validation.
        bad_manifest = json.loads((self.user_repo / bu.MANIFEST_REL_PATH).read_text(encoding="utf-8"))
        bad_manifest["files"]["work/notes.md"] = {
            "tier": "dist",
            "mode": "0644",
            "sha256": "0" * 64,
        }
        errs = bu.validate_manifest_data(bad_manifest)
        self.assertTrue(any("work/" in e for e in errs), msg=errs)

    def test_clean_apply_updates_adds_removes_preserves_mode_and_user_files(self) -> None:
        # Prepare user's unrelated dirty/untracked note that must remain untouched.
        user_note = self.user_repo / "work/my-notes.md"
        user_note.write_text("# My Notes\nUntouched user work.\n", encoding="utf-8")

        # Add an obsolete dist file to user's v1.1.0 baseline and remove it in v1.2.0.
        obsolete = self.user_repo / "_meta/old_helper.py"
        obsolete.write_text("#!/usr/bin/env python3\nprint('old')\n", encoding="utf-8")
        obsolete.chmod(0o755)
        bu.write_manifest_and_baselines(self.user_repo, "1.1.0")
        _git(self.user_repo, "add", "_meta/old_helper.py", "_meta/manifest.json")
        _git(self.user_repo, "commit", "-m", "chore: add old helper")

        # Update an existing dist file and add a new executable dist script in v1.2.0.
        guide = self.release_dir / "_meta/guides/getting-started.md"
        guide.write_text(guide.read_text(encoding="utf-8") + "\n<!-- v1.2.0 update -->\n", encoding="utf-8")
        new_tool = self.release_dir / "_meta/brain-new-tool.py"
        new_tool.write_text("#!/usr/bin/env python3\nprint('v1.2.0')\n", encoding="utf-8")
        new_tool.chmod(0o755)
        bu.write_manifest_and_baselines(self.release_dir, "1.2.0")

        # Dry-run first.
        plan, _, _ = bu.build_upgrade_plan(self.release_dir, self.user_repo)
        self.assertTrue(plan["can_apply"], msg=plan["conflicts"])
        actions_by_path = {a["path"]: a["action"] for a in plan["actions"]}
        self.assertEqual(actions_by_path["_meta/guides/getting-started.md"], "update")
        self.assertEqual(actions_by_path["_meta/brain-new-tool.py"], "add")
        self.assertEqual(actions_by_path["_meta/old_helper.py"], "remove")

        # Apply upgrade.
        res = bu.apply_upgrade(self.release_dir, self.user_repo)
        self.assertTrue(res["applied"])
        self.assertTrue(res["health"]["passed"], msg=res["health"])
        self.assertFalse(obsolete.exists())
        self.assertTrue((self.user_repo / "_meta/brain-new-tool.py").is_file())
        # Verify executable mode 0755 was preserved (not stripped to 0644).
        new_mode = stat.S_IMODE((self.user_repo / "_meta/brain-new-tool.py").stat().st_mode)
        self.assertEqual(new_mode, 0o755)
        # Verify user's untracked file was untouched.
        self.assertEqual(user_note.read_text(encoding="utf-8"), "# My Notes\nUntouched user work.\n")
        # Verify manifest published to v1.2.0.
        installed = json.loads((self.user_repo / bu.MANIFEST_REL_PATH).read_text(encoding="utf-8"))
        self.assertEqual(installed["template_version"], "1.2.0")

    def test_dist_conflict_blocks_apply_without_mutation(self) -> None:
        # User customizes a dist file locally.
        guide_user = self.user_repo / "_meta/guides/getting-started.md"
        original_user_text = guide_user.read_text(encoding="utf-8") + "\nLocal user tweak.\n"
        guide_user.write_text(original_user_text, encoding="utf-8")

        # Release updates both that file and another clean file.
        guide_rel = self.release_dir / "_meta/guides/getting-started.md"
        guide_rel.write_text(guide_rel.read_text(encoding="utf-8") + "\nUpstream v1.2.0.\n", encoding="utf-8")
        other_rel = self.release_dir / "_meta/guides/optional-integrations.md"
        other_rel.write_text(other_rel.read_text(encoding="utf-8") + "\nUpstream v1.2.0.\n", encoding="utf-8")
        bu.write_manifest_and_baselines(self.release_dir, "1.2.0")

        plan, _, _ = bu.build_upgrade_plan(self.release_dir, self.user_repo)
        self.assertFalse(plan["can_apply"])
        self.assertTrue(any(c["path"] == "_meta/guides/getting-started.md" for c in plan["conflicts"]))

        with self.assertRaises(bu.UpgradeError):
            bu.apply_upgrade(self.release_dir, self.user_repo)
        # Ensure nothing mutated.
        self.assertEqual(guide_user.read_text(encoding="utf-8"), original_user_text)
        self.assertNotIn("Upstream v1.2.0.", (self.user_repo / "_meta/guides/optional-integrations.md").read_text(encoding="utf-8"))

    def test_config_additive_merge_and_schema_bump_refusal(self) -> None:
        # User customizes retrieval.default_limit in state/config.json.
        user_cfg_path = self.user_repo / "state/config.json"
        user_cfg = json.loads(user_cfg_path.read_text(encoding="utf-8"))
        user_cfg["retrieval"]["default_limit"] = 25
        user_cfg_path.write_text(json.dumps(user_cfg, indent=2) + "\n", encoding="utf-8")

        # Release v1.2.0 adds optional `upgrade.suppress_engine_drift_advisory: false`.
        rel_cfg_path = self.release_dir / "state/config.json"
        rel_cfg = json.loads(rel_cfg_path.read_text(encoding="utf-8"))
        rel_cfg["upgrade"] = {"suppress_engine_drift_advisory": False}
        rel_cfg_path.write_text(json.dumps(rel_cfg, indent=2) + "\n", encoding="utf-8")
        bu.write_manifest_and_baselines(self.release_dir, "1.2.0")

        res = bu.apply_upgrade(self.release_dir, self.user_repo)
        self.assertTrue(res["applied"])
        merged_cfg = json.loads(user_cfg_path.read_text(encoding="utf-8"))
        # User customization preserved + new key added.
        self.assertEqual(merged_cfg["retrieval"]["default_limit"], 25)
        self.assertEqual(merged_cfg["upgrade"]["suppress_engine_drift_advisory"], False)

        # Schema version bump (1 -> 2) must be rejected cleanly by merge_config_additive.
        v2_cfg = dict(rel_cfg)
        v2_cfg["schema_version"] = 2
        merged_bytes, _, err = bu.merge_config_additive(
            user_cfg_path.read_bytes(),
            user_cfg_path.read_bytes(),
            json.dumps(v2_cfg).encode("utf-8"),
        )
        self.assertIsNone(merged_bytes)
        self.assertIsNotNone(err)
        self.assertIn("schema", str(err).lower())

    def test_shared_markdown_preserved_and_diffed(self) -> None:
        # User customizes AGENTS.md.
        user_agents = self.user_repo / "AGENTS.md"
        user_agents.write_text(user_agents.read_text(encoding="utf-8") + "\n## Custom Team Rules\nMy rule.\n", encoding="utf-8")

        # Release adds a new section to AGENTS.md and updates a dist file.
        rel_agents = self.release_dir / "AGENTS.md"
        rel_agents.write_text(rel_agents.read_text(encoding="utf-8") + "\n## New v1.2.0 Capability\nCool feature.\n", encoding="utf-8")
        rel_guide = self.release_dir / "_meta/guides/getting-started.md"
        rel_guide.write_text(rel_guide.read_text(encoding="utf-8") + "\n<!-- v1.2.0 -->\n", encoding="utf-8")
        bu.write_manifest_and_baselines(self.release_dir, "1.2.0")

        # Inspect --diff-shared before apply.
        diffs = bu.compute_shared_diffs(self.release_dir, self.user_repo)
        self.assertIn("New v1.2.0 Capability", diffs["AGENTS.md"]["base_to_release"])
        self.assertIn("Custom Team Rules", diffs["AGENTS.md"]["base_to_local"])

        # Apply succeeds for dist files while preserving user's AGENTS.md.
        res = bu.apply_upgrade(self.release_dir, self.user_repo)
        self.assertTrue(res["applied"])
        self.assertTrue(any(m["path"] == "AGENTS.md" for m in res["manual_merges"]))
        self.assertIn("Custom Team Rules", user_agents.read_text(encoding="utf-8"))
        self.assertNotIn("New v1.2.0 Capability", user_agents.read_text(encoding="utf-8"))

        # Post-apply --diff-shared MUST still show upstream additions using the preserved ancestor.
        diffs_after = bu.compute_shared_diffs(self.release_dir, self.user_repo)
        self.assertIn("New v1.2.0 Capability", diffs_after["AGENTS.md"]["base_to_release"])
        self.assertIn("Custom Team Rules", diffs_after["AGENTS.md"]["base_to_local"])

        # Re-applying the same release before resolving the manual merge MUST NOT erase the ancestor.
        res_retry = bu.apply_upgrade(self.release_dir, self.user_repo)
        self.assertTrue(res_retry["applied"])
        diffs_retry = bu.compute_shared_diffs(self.release_dir, self.user_repo)
        self.assertIn("New v1.2.0 Capability", diffs_retry["AGENTS.md"]["base_to_release"])
        self.assertIn("Custom Team Rules", diffs_retry["AGENTS.md"]["base_to_local"])

    def test_staged_overlap_and_merge_head_refusal(self) -> None:
        rel_guide = self.release_dir / "_meta/guides/getting-started.md"
        rel_guide.write_text(rel_guide.read_text(encoding="utf-8") + "\n<!-- v1.2.0 -->\n", encoding="utf-8")
        bu.write_manifest_and_baselines(self.release_dir, "1.2.0")

        # Stage a change on `_meta/manifest.json` (overlapping touched path).
        mpath = self.user_repo / bu.MANIFEST_REL_PATH
        mdata = mpath.read_text(encoding="utf-8")
        mpath.write_text(mdata + "\n", encoding="utf-8")
        _git(self.user_repo, "add", bu.MANIFEST_REL_PATH)
        # Restore exact content in worktree so only index differs.
        mpath.write_text(mdata, encoding="utf-8")

        with self.assertRaises(bu.UpgradeError) as ctx:
            bu.apply_upgrade(self.release_dir, self.user_repo)
        self.assertIn("staged", str(ctx.exception).lower())

        # Unstage and test MERGE_HEAD refusal.
        _git(self.user_repo, "reset", "HEAD", "--", bu.MANIFEST_REL_PATH)
        merge_head = self.user_repo / ".git/MERGE_HEAD"
        merge_head.write_text("0" * 40 + "\n", encoding="utf-8")
        try:
            with self.assertRaises(bu.UpgradeError) as ctx2:
                bu.apply_upgrade(self.release_dir, self.user_repo)
            self.assertIn("MERGE_HEAD", str(ctx2.exception))
        finally:
            merge_head.unlink(missing_ok=True)

    def test_journal_recovery_restores_and_protects_newer_edits(self) -> None:
        target_script = self.user_repo / "_meta/guides/getting-started.md"
        orig_bytes = target_script.read_bytes()
        new_bytes = orig_bytes + b"\n<!-- interrupted partial write -->\n"
        target_script.write_bytes(new_bytes)

        added_file = self.user_repo / "_meta/temp_added.py"
        added_bytes = b"#!/usr/bin/env python3\nprint('added')\n"
        added_file.write_bytes(added_bytes)

        journal_data = {
            "from_version": "1.1.0",
            "to_version": "1.2.0",
            "created_at": "2026-12-12T00:00:00+00:00",
            "entries": [
                {
                    "path": "_meta/guides/getting-started.md",
                    "existed": True,
                    "orig_b64": base64.b64encode(orig_bytes).decode("ascii"),
                    "orig_mode": "0644",
                    "orig_mode_int": 0o644,
                    "after_existed": True,
                    "after_sha256": bu._sha256_bytes(new_bytes),
                    "after_mode_int": 0o644,
                    "completed": True,
                },
                {
                    "path": "_meta/temp_added.py",
                    "existed": False,
                    "orig_b64": None,
                    "orig_mode": None,
                    "orig_mode_int": None,
                    "after_existed": True,
                    "after_sha256": bu._sha256_bytes(added_bytes),
                    "after_mode_int": 0o644,
                    "completed": True,
                },
            ],
        }
        bu._write_journal(self.user_repo, journal_data)

        rec = bu.recover_pending_journals(self.user_repo)
        self.assertTrue(rec["ok"], msg=rec)
        self.assertEqual(target_script.read_bytes(), orig_bytes)
        self.assertFalse(added_file.exists())

        # Now verify recovery refuses to clobber a file edited again after journal creation.
        newer_bytes = orig_bytes + b"\nUser manually edited after crash.\n"
        target_script.write_bytes(newer_bytes)
        bu._write_journal(self.user_repo, journal_data)
        rec2 = bu.recover_pending_journals(self.user_repo)
        self.assertFalse(rec2["ok"])
        self.assertEqual(target_script.read_bytes(), newer_bytes)

        # Clean up skipped journal, then verify recovery refuses protected user paths and recreated removed files.
        for jp in (self.user_repo / bu.UPGRADE_JOURNAL_REL_DIR).glob("*.json"):
            jp.unlink()

        bad_journal = {
            "entries": [
                {
                    "path": "work/user-note.md",
                    "existed": True,
                    "orig_b64": base64.b64encode(b"x").decode("ascii"),
                    "orig_mode": "0644",
                    "after_existed": True,
                    "after_sha256": bu._sha256_bytes(b"y"),
                }
            ]
        }
        bad_jp = bu._write_journal(self.user_repo, bad_journal)
        try:
            with self.assertRaises(bu.UpgradeError):
                bu.recover_pending_journals(self.user_repo)
        finally:
            bad_jp.unlink(missing_ok=True)

        # Verify rollback of a `remove` entry refuses to overwrite a recreated file.
        recreated = self.user_repo / "_meta/recreated_helper.py"
        recreated.write_bytes(b"# user recreated\n")
        rem_journal = {
            "entries": [
                {
                    "path": "_meta/recreated_helper.py",
                    "existed": True,
                    "orig_b64": base64.b64encode(b"# old removed\n").decode("ascii"),
                    "orig_mode": "0644",
                    "after_existed": False,
                    "after_sha256": None,
                }
            ]
        }
        rem_jp = bu._write_journal(self.user_repo, rem_journal)
        try:
            rec3 = bu.recover_pending_journals(self.user_repo)
            self.assertFalse(rec3["ok"])
            self.assertEqual(recreated.read_bytes(), b"# user recreated\n")
        finally:
            rem_jp.unlink(missing_ok=True)

        # Verify unperformed (completed=False) additions are NOT deleted by rollback, and tightened
        # permissions (0o600 vs expected after_mode_int=0o644) are NOT reverted.
        unperformed = self.user_repo / "_meta/unperformed_add.py"
        unperformed.write_bytes(added_bytes)
        target_script.write_bytes(new_bytes)
        os.chmod(target_script, 0o600)
        perm_journal = {
            "entries": [
                {
                    "path": "_meta/guides/getting-started.md",
                    "existed": True,
                    "orig_b64": base64.b64encode(orig_bytes).decode("ascii"),
                    "orig_mode": "0644",
                    "orig_mode_int": 0o644,
                    "after_existed": True,
                    "after_sha256": bu._sha256_bytes(new_bytes),
                    "after_mode_int": 0o644,
                    "completed": True,
                },
                {
                    "path": "_meta/unperformed_add.py",
                    "existed": False,
                    "orig_b64": None,
                    "orig_mode": None,
                    "orig_mode_int": None,
                    "after_existed": True,
                    "after_sha256": bu._sha256_bytes(added_bytes),
                    "after_mode_int": 0o644,
                    "completed": False,
                },
            ]
        }
        perm_jp = bu._write_journal(self.user_repo, perm_journal)
        try:
            rec4 = bu.recover_pending_journals(self.user_repo)
            self.assertFalse(rec4["ok"])
            self.assertTrue(unperformed.exists())
            self.assertEqual(stat.S_IMODE(target_script.stat().st_mode), 0o600)
        finally:
            perm_jp.unlink(missing_ok=True)
            unperformed.unlink(missing_ok=True)
            os.chmod(target_script, 0o644)
            target_script.write_bytes(orig_bytes)

    def test_windows_platform_preflight_refusal(self) -> None:
        with mock.patch.object(bu.os, "name", "nt"):
            errs = bu.check_platform_support()
            self.assertTrue(any("Windows" in e for e in errs))
            with self.assertRaises(bu.UpgradeError):
                bu.apply_upgrade(self.release_dir, self.user_repo)
            with self.assertRaises(bu.UpgradeError):
                bu.recover_pending_journals(self.user_repo)

    def test_health_engine_drift_advisory_and_suppression(self) -> None:
        # Clean repo has zero engine_drift advisories.
        rep_clean = bh.HealthAuditor(self.user_repo, mode="quick").run()
        self.assertTrue(rep_clean["passed"], msg=rep_clean["findings"])
        self.assertEqual(rep_clean["manifest"]["status"], "clean")
        self.assertFalse(any(f["check"] == "engine_drift" for f in rep_clean["findings"]))

        # Modifying a manifest-owned dist file emits one non-blocking advisory.
        search_py = self.user_repo / "_meta/brain-search.py"
        search_py.write_text(search_py.read_text(encoding="utf-8") + "\n# local custom tweak\n", encoding="utf-8")
        rep_drift = bh.HealthAuditor(self.user_repo, mode="quick").run()
        self.assertTrue(rep_drift["passed"], msg=rep_drift["findings"])
        self.assertEqual(rep_drift["manifest"]["status"], "drifted")
        drift_findings = [f for f in rep_drift["findings"] if f["check"] == "engine_drift"]
        self.assertEqual(len(drift_findings), 1)
        self.assertEqual(drift_findings[0]["severity"], "advisory")

        # Suppressing via flag mutes advisory while preserving manifest.status == "drifted".
        rep_sup = bh.HealthAuditor(self.user_repo, mode="quick", suppress_engine_drift=True).run()
        self.assertEqual(rep_sup["manifest"]["status"], "drifted")
        self.assertTrue(rep_sup["manifest"]["suppressed"])
        self.assertFalse(any(f["check"] == "engine_drift" for f in rep_sup["findings"]))

        # Suppressing via state/config.json also mutes advisory.
        cfg_p = self.user_repo / "state/config.json"
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
        cfg["upgrade"] = {"suppress_engine_drift_advisory": True}
        cfg_p.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        rep_cfg_sup = bh.HealthAuditor(self.user_repo, mode="quick").run()
        self.assertTrue(rep_cfg_sup["passed"], msg=rep_cfg_sup["findings"])
        self.assertTrue(rep_cfg_sup["manifest"]["suppressed"])
        self.assertFalse(any(f["check"] == "engine_drift" for f in rep_cfg_sup["findings"]))

        # Malformed manifest JSON stays advisory-only (never blocks health/checkpoints).
        (self.user_repo / bu.MANIFEST_REL_PATH).write_text('{"files": {"x": {"tier": "bogus"}}}\n', encoding="utf-8")
        rep_bad_json = bh.HealthAuditor(self.user_repo, mode="quick").run()
        self.assertTrue(rep_bad_json["passed"], msg=rep_bad_json["findings"])
        self.assertEqual(rep_bad_json["manifest"]["status"], "invalid")
        self.assertTrue(any(f["check"] == "engine_drift" and f["severity"] == "advisory" for f in rep_bad_json["findings"]))

        # Non-UTF-8 manifest produces an advisory from engine_drift (not a blocking engine_drift finding).
        (self.user_repo / bu.MANIFEST_REL_PATH).write_bytes(b"\xff\xfeinvalid")
        rep_bad_utf8 = bh.HealthAuditor(self.user_repo, mode="quick").run()
        self.assertEqual(rep_bad_utf8["manifest"]["status"], "invalid")
        self.assertFalse(any(f["check"] == "engine_drift" and f["severity"] == "blocking" for f in rep_bad_utf8["findings"]))

        # Removing manifest reports unmanaged advisory.
        (self.user_repo / bu.MANIFEST_REL_PATH).unlink()
        rep_unmanaged = bh.HealthAuditor(self.user_repo, mode="quick").run()
        self.assertTrue(rep_unmanaged["passed"], msg=rep_unmanaged["findings"])
        self.assertEqual(rep_unmanaged["manifest"]["status"], "unmanaged")
        self.assertTrue(any(f["check"] == "engine_drift" for f in rep_unmanaged["findings"]))


if __name__ == "__main__":
    unittest.main()
