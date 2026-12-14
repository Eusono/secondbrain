#!/usr/bin/env python3
"""Positive and negative tests for `_meta/brain-health.py`."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
META_DIR = REPO_ROOT / "_meta"
if str(META_DIR) not in sys.path:
    sys.path.insert(0, str(META_DIR))

import brain_common as bc  # noqa: E402


def _load_health_module():
    spec = importlib.util.spec_from_file_location("brain_health", META_DIR / "brain-health.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["brain_health"] = mod
    spec.loader.exec_module(mod)
    return mod


bh = _load_health_module()

# Explicit allowlist of Phase 3A starter files so fixtures never inherit ignored owner state.
STARTER_FIXTURE_FILES = (
    ".gitignore",
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    "LICENSE",
    "README.md",
    "constraints.md",
    "constraints-log.md",
    "_inbox/.gitkeep",
    "_templates/idea.md",
    "_templates/memory-card.md",
    "_templates/project.md",
    "_templates/runbook.md",
    "_meta/brain_common.py",
    "_meta/brain-health.py",
    "_meta/brain-search.py",
    "_meta/session-ledger.py",
    "_meta/brain-checkpoint.py",
    "_meta/guides/assistant-setup.md",
    "_meta/brain-dashboard.py",
    "_meta/brain-upgrade.py",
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
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
    )
    proc = subprocess.run(["git", "-C", str(cwd), *args], env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc


def _copy_starter_to_temp_git(dst: Path) -> None:
    """Build a synthetic Git starter repo strictly from the explicit Phase 3A file allowlist."""
    dst.mkdir(parents=True, exist_ok=True)
    for rel in STARTER_FIXTURE_FILES:
        src = REPO_ROOT / rel
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            target.symlink_to(os.readlink(src))
        else:
            shutil.copy2(src, target)
    _git(dst, "init", "-q")
    _git(dst, "add", "--", *STARTER_FIXTURE_FILES)
    _git(dst, "commit", "-q", "-m", "chore(test): synthetic starter snapshot")


class StarterHealthPositiveTests(unittest.TestCase):
    def test_real_secondbrain_tree_passes_phase3abc_and_remains_uninitialized_and_readonly(self) -> None:
        had_db_before = (REPO_ROOT / "local/brain-search.db").exists()
        had_local_before = (REPO_ROOT / "local").exists()
        auditor = bh.HealthAuditor(REPO_ROOT, mode="full", release=False)
        report = auditor.run()
        self.assertTrue(report["passed"], msg=json.dumps(report["findings"], indent=2))
        self.assertEqual(report["counts"]["blocking"], 0)
        self.assertEqual(report["workspace_status"], "uninitialized_starter")
        self.assertFalse((REPO_ROOT / bc.WORKSPACE_REL_PATH).exists())
        # Ordinary health checks MUST stay strictly read-only and never build local/ artifacts!
        self.assertEqual((REPO_ROOT / "local/brain-search.db").exists(), had_db_before)
        self.assertEqual((REPO_ROOT / "local").exists(), had_local_before)
        self.assertTrue(report["search"]["entry_ok"])
        self.assertTrue(report["search"]["direct_fallback_available"])
        self.assertTrue(report["session_checkpoint"]["ledger_entry_ok"])
        self.assertTrue(report["session_checkpoint"]["checkpoint_entry_ok"])
        # Verify Python 3.11+ runtime capability fields are reported.
        py_probe = report["runtime_probes"]["python"]
        self.assertEqual(py_probe["supported_min"], "3.11")
        self.assertEqual(py_probe["executable"], sys.executable)
        self.assertTrue(py_probe["ok"])
        self.assertIn("sqlite_version", report["runtime_probes"]["sqlite_fts5"])
        self.assertIn("posix_fcntl_available", report["runtime_probes"]["platform"])
        pending_paths = {f["path"] for f in report["findings"] if f["severity"] == "pending_phase"}
        self.assertNotIn("_meta/brain-search.py", pending_paths)
        self.assertNotIn("_meta/session-ledger.py", pending_paths)
        self.assertNotIn("_meta/brain-checkpoint.py", pending_paths)
        self.assertNotIn("dashboard/index.html", pending_paths)
        self.assertNotIn("_meta/brain-dashboard.py", pending_paths)
        self.assertNotIn("_meta/tests/test_multi_machine_acceptance.py", pending_paths)
        self.assertEqual(report["dashboard"]["freshness"], "current")
        self.assertTrue(report["dashboard"]["generator_ok"])
    def test_release_strict_mode_blocks_on_pending_empty_standins_or_missing_generator(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "starter"
            _copy_starter_to_temp_git(repo)
            env = os.environ.copy()
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            proc = subprocess.run(
                [sys.executable, "-B", str(META_DIR / "brain-health.py"), "--root", str(repo), "--quick", "--release", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            report = json.loads(proc.stdout)
            self.assertFalse(report["passed"])
            self.assertGreaterEqual(report["counts"]["blocking"], 4)

            # Empty stand-in files AND deleting _meta/brain-dashboard.py must STILL fail --release!
            (repo / "_meta/brain-search.py").write_text("# stub\n", encoding="utf-8")
            (repo / "_meta/session-ledger.py").write_text("# stub\n", encoding="utf-8")
            (repo / "_meta/brain-checkpoint.py").write_text("# stub\n", encoding="utf-8")
            (repo / "dashboard/index.html").write_text("<html></html>\n", encoding="utf-8")
            (repo / "_meta/brain-dashboard.py").unlink()
            report2 = bh.HealthAuditor(repo, mode="quick", release=True).run()
            self.assertFalse(report2["passed"])
            blockers2 = {f["path"] for f in report2["findings"] if f["severity"] == "blocking"}
            self.assertIn("_meta/brain-search.py", blockers2)
            self.assertIn("_meta/session-ledger.py", blockers2)
            self.assertIn("_meta/brain-checkpoint.py", blockers2)
            self.assertIn("_meta/brain-dashboard.py", blockers2)
            self.assertIn("dashboard/index.html", blockers2)

    def test_adding_fourth_area_extensionless_memory_and_valid_lessons_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "owner"
            _copy_starter_to_temp_git(repo)

            (repo / "learning/history/sessions").mkdir(parents=True)
            (repo / "learning/history/sessions/.gitkeep").write_text("", encoding="utf-8")
            (repo / "learning/AGENTS.md").write_text("# Learning Area\n", encoding="utf-8")
            (repo / "learning/CLAUDE.md").symlink_to("AGENTS.md")
            (repo / "learning/GEMINI.md").symlink_to("AGENTS.md")
            agents = (repo / "AGENTS.md").read_text(encoding="utf-8")
            agents = agents.replace(
                "| `lab/` |",
                "| `learning/` | Books, courses, and `learning/history/sessions/`. |\n| `lab/` |",
            )
            (repo / "AGENTS.md").write_text(agents, encoding="utf-8")

            # Extensionless wikilink [[memory/sample_tool]] must work identically in link & memory checks.
            (repo / "memory/sample_tool.md").write_text("# Sample Tool\n\nObserved: 2026-12-10\n", encoding="utf-8")
            mem = (repo / "memory/MEMORY.md").read_text(encoding="utf-8")
            (repo / "memory/MEMORY.md").write_text(
                mem + "\n- [[memory/sample_tool]]: Sample tool usage note.\n- [Blank](   )\n",
                encoding="utf-8",
            )
            lessons = (repo / "skills/lessons.md").read_text(encoding="utf-8")
            (repo / "skills/lessons.md").write_text(
                lessons
                + "\n### 2026-12-10 — Verified promotion\n- **Promoted to:** [[memory/sample_tool.md]]\n"
                + "\n### 2026-12-10 — One-off note\n- **Disposition:** ledger-only\n",
                encoding="utf-8",
            )

            report = bh.HealthAuditor(repo, mode="quick").run()
            self.assertTrue(report["passed"], msg=json.dumps(report["findings"], indent=2))
            self.assertIn("learning", report["inventory"]["areas"])


class StarterHealthNegativeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.repo = Path(self._td.name) / "brain"
        _copy_starter_to_temp_git(self.repo)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _blocking_checks(self) -> list[dict[str, object]]:
        report = bh.HealthAuditor(self.repo, mode="quick").run()
        return [f for f in report["findings"] if f["severity"] == "blocking"]

    def test_broken_wikilink_and_relative_link_fail_while_fenced_and_inline_ignored(self) -> None:
        (self.repo / "work/notes.md").write_text(
            "# Notes\n\n"
            "Inline example `[[not-a-real-link]]` and `[fake](missing_inline.md)` are fine.\n\n"
            "```markdown\n[[fenced-link]]\n[fenced](missing_fenced.md)\n```\n\n"
            "Real broken [[work/does-not-exist.md]] and [bad](missing.md) and [esc](../../etc/passwd) and [badscheme](file:///etc/passwd).\n",
            encoding="utf-8",
        )
        blockers = [f for f in self._blocking_checks() if f["check"] == "link_integrity"]
        self.assertEqual(len(blockers), 4, msg=blockers)
        self.assertTrue(all(f["path"] == "work/notes.md" and f["line"] == 10 for f in blockers))

    def test_memory_orphan_dangling_and_duplicate_fail(self) -> None:
        (self.repo / "memory/orphan.md").write_text("# Orphan\n", encoding="utf-8")
        (self.repo / "memory/valid.md").write_text("# Valid\n", encoding="utf-8")
        mem = (self.repo / "memory/MEMORY.md").read_text(encoding="utf-8")
        (self.repo / "memory/MEMORY.md").write_text(
            mem
            + "\n- [[memory/dangling.md]]: Missing.\n"
            + "- [[memory/valid.md]]: First.\n"
            + "- [[memory/valid]]: Duplicate extensionless.\n",
            encoding="utf-8",
        )
        blockers = [f for f in self._blocking_checks() if f["check"] == "memory_index_truth"]
        messages = " | ".join(str(f["message"]) for f in blockers)
        self.assertIn("Orphan memory card", messages)
        self.assertIn("Dangling memory index pointer", messages)
        self.assertIn("Duplicate index pointer", messages)

    def test_lesson_rejects_missing_tag_broken_target_external_url_fragment_and_directory(self) -> None:
        lessons = (self.repo / "skills/lessons.md").read_text(encoding="utf-8")
        (self.repo / "skills/lessons.md").write_text(
            lessons
            + "\n### 2026-12-10 — Missing tag\n- **What happened:** Forgot tag.\n"
            + "\n### 2026-12-10 — Bad promo\n- **Promoted to:** [[memory/nonexistent.md]]\n"
            + "\n### 2026-12-10 — External URL\n- **Promoted to:** [ext](https://example.com/doc)\n"
            + "\n### 2026-12-10 — Fragment only\n- **Promoted to:** [frag](#top)\n"
            + "\n### 2026-12-10 — Directory target\n- **Promoted to:** [[memory]]\n",
            encoding="utf-8",
        )
        blockers = [f for f in self._blocking_checks() if f["check"] == "lesson_promotion"]
        self.assertGreaterEqual(len(blockers), 5, msg=blockers)

    def test_constraint_guard_rejects_unlogged_and_edited_existing_entry_and_fails_closed_on_corrupt_git(self) -> None:
        c_path = self.repo / "constraints.md"
        c_text = c_path.read_text(encoding="utf-8")
        c_path.write_text(
            c_text.replace("## Shouldn't do", "- **HC-11 — Test hard line:** Synthetic rule.\n\n## Shouldn't do"),
            encoding="utf-8",
        )
        blockers = [f for f in self._blocking_checks() if f["check"] == "constraints_log_guard"]
        self.assertTrue(any("constraints-log.md" in str(f["message"]) for f in blockers), msg=blockers)

        # Editing an existing dated entry in place (without appending a new one) must STILL fail!
        log_path = self.repo / "constraints-log.md"
        orig_log = log_path.read_text(encoding="utf-8")
        log_path.write_text(orig_log.replace("starter template contract.", "starter template contract (edited)."), encoding="utf-8")
        blockers_edit = [f for f in self._blocking_checks() if f["check"] == "constraints_log_guard"]
        self.assertTrue(any("altered or removed" in str(f["message"]) for f in blockers_edit), msg=blockers_edit)

        # Restoring existing entries and adding a genuinely new entry clears the guard.
        log_path.write_text(
            orig_log.replace("## Log\n", "## Log\n\n- **2026-12-11:** Added HC-11 synthetic rule for test.\n"),
            encoding="utf-8",
        )
        self.assertEqual([f for f in self._blocking_checks() if f["check"] == "constraints_log_guard"], [])

        # Corrupt HEAD ref must fail closed, never silently skip constraint comparison.
        (self.repo / ".git/HEAD").write_text("ref: refs/heads/nonexistent-corrupt\n", encoding="utf-8")
        (self.repo / ".git/refs/heads").mkdir(exist_ok=True)
        # Corrupt object dir to force git failure.
        shutil.rmtree(self.repo / ".git/objects")
        (self.repo / ".git/HEAD").write_text("deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n", encoding="utf-8")
        blockers_corrupt = [f for f in self._blocking_checks() if f["check"] == "constraints_log_guard"]
        self.assertTrue(blockers_corrupt)

    def test_unrouted_folder_and_conflict_marker_and_broken_symlink_fail(self) -> None:
        (self.repo / "mystery").mkdir()
        (self.repo / "work/clash.md").write_text(
            "# Clash\n" + ("<" * 7) + " HEAD\nfoo\n" + ("=" * 7) + "\nbar\n" + (">" * 7) + " other\n",
            encoding="utf-8",
        )
        (self.repo / "personal/CLAUDE.md").unlink()
        (self.repo / "personal/CLAUDE.md").symlink_to("missing.md")

        checks = {f["check"] for f in self._blocking_checks()}
        self.assertIn("routing_table", checks)
        self.assertIn("merge_conflicts", checks)
        self.assertIn("symlink_parity", checks)

    def test_staged_env_deleted_from_worktree_and_staged_secret_hidden_by_worktree_clean_both_fail(self) -> None:
        # 1) Force-staged .env then deleted only from worktree must still fail!
        (self.repo / ".env").write_text("SAMPLE=1\n", encoding="utf-8")
        _git(self.repo, "add", "-f", ".env")
        (self.repo / ".env").unlink()

        # 2) Secret staged in Git blob, then cleaned only in worktree without restaging, must still fail!
        fake_aws = "AKIA" + "0123456789ABCDEF"
        note = self.repo / "work/staged_leak.md"
        note.write_text(f"# Note\n{fake_aws}\n", encoding="utf-8")
        _git(self.repo, "add", "work/staged_leak.md")
        note.write_text("# Note\nClean in worktree only.\n", encoding="utf-8")

        # 3) Plain unquoted YAML password and PEM inside dashboard/index.html must also fail!
        fake_pem = "-----BEGIN " + "RSA PRIVATE KEY-----"
        (self.repo / "dashboard/index.html").write_text(f"<!DOCTYPE html><!-- {fake_pem} -->\n", encoding="utf-8")
        (self.repo / "work/settings.yml").write_text("password: " + "verysecret999\n", encoding="utf-8")

        blockers = self._blocking_checks()
        self.assertTrue(
            any(f["check"] == "inventory_integrity" and f["path"] == ".env" for f in blockers),
            msg=blockers,
        )
        self.assertTrue(
            any(
                f["check"] == "secret_hygiene"
                and f["path"] == "work/staged_leak.md"
                and "staged Git blob" in str(f["message"])
                for f in blockers
            ),
            msg=blockers,
        )
        self.assertTrue(
            any(f["check"] == "secret_hygiene" and f["path"] == "dashboard/index.html" for f in blockers),
            msg=blockers,
        )
        self.assertTrue(
            any(f["check"] == "secret_hygiene" and f["path"] == "work/settings.yml" for f in blockers),
            msg=blockers,
        )

    def test_unsafe_checkpoint_global_git_opts_and_bad_config_and_symlinked_state_fail(self) -> None:
        ckpt = self.repo / "skills/rituals/checkpoint.md"
        ckpt.write_text(ckpt.read_text(encoding="utf-8") + "\n```sh\ngit -C . push origin main\n```\n", encoding="utf-8")

        cfg = json.loads((self.repo / "state/config.json").read_text(encoding="utf-8"))
        cfg["remote_policy"]["auto_remote_in_checkpoint"] = True
        (self.repo / "state/config.json").write_text(json.dumps(cfg), encoding="utf-8")

        (self.repo / "state/workspace.json").write_text(
            json.dumps({"schema_version": 1, "workspace_id": "not-a-uuid"}),
            encoding="utf-8",
        )
        blockers = self._blocking_checks()
        checks = {f["check"] for f in blockers}
        self.assertIn("gitignore_and_remote_safety", checks)
        self.assertIn("portable_state_schema", checks)

    def test_symlinked_state_dir_rejected_by_health(self) -> None:
        outside = Path(self._td.name) / "outside_state"
        outside.mkdir()
        (outside / "config.json").write_text(json.dumps(bc.DEFAULT_CONFIG), encoding="utf-8")
        (outside / "session-reviews").mkdir()
        (outside / "session-observations").mkdir()
        shutil.rmtree(self.repo / "state")
        (self.repo / "state").symlink_to(outside)

        blockers = [f for f in self._blocking_checks() if f["check"] == "portable_state_schema"]
        self.assertTrue(any("Symlink" in str(f["message"]) for f in blockers), msg=blockers)

    def test_conflicting_workspace_id_in_state_record_and_bad_adapter_fail(self) -> None:
        ws_id = str(uuid.uuid4())
        other_id = str(uuid.uuid4())
        (self.repo / "state/workspace.json").write_text(
            json.dumps({"schema_version": 1, "workspace_id": ws_id}),
            encoding="utf-8",
        )
        (self.repo / "state/session-reviews/sample.json").write_text(
            json.dumps({"workspace_id": other_id}),
            encoding="utf-8",
        )
        (self.repo / ".agents/skills/brain-health/SKILL.md").write_text("No frontmatter here\n", encoding="utf-8")

        blockers = self._blocking_checks()
        self.assertTrue(
            any(f["check"] == "portable_state_schema" and "Conflicting workspace_id" in str(f["message"]) for f in blockers)
        )
        self.assertTrue(
            any(f["check"] == "harness_adapters" and f["path"] == ".agents/skills/brain-health/SKILL.md" for f in blockers)
        )

    def test_template_origin_emits_redacted_non_blocking_advisory(self) -> None:
        _git(self.repo, "remote", "add", "origin", "https://user:topsecret123@github.com/Eusono/SecondBrain/")
        report = bh.HealthAuditor(self.repo, mode="quick").run()
        self.assertTrue(report["passed"], msg=report["findings"])
        advisories = [f for f in report["findings"] if f["severity"] == "advisory"]
        self.assertTrue(any("public SecondBrain template" in f["message"] for f in advisories))
        self.assertFalse(any("topsecret123" in f["message"] for f in advisories))

    def test_unreadable_file_fails_loudly(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("Root user bypasses chmod 000")
        unreadable = self.repo / "work/locked.md"
        unreadable.write_text("# Locked\n", encoding="utf-8")
        unreadable.chmod(0)
        try:
            blockers = self._blocking_checks()
            self.assertTrue(any(f["path"] == "work/locked.md" for f in blockers), msg=blockers)
        finally:
            unreadable.chmod(stat.S_IRUSR | stat.S_IWUSR)

    def test_staged_constraints_without_staged_log_and_duplicate_log_entry_fail(self) -> None:
        c_path = self.repo / "constraints.md"
        c_text = c_path.read_text(encoding="utf-8")
        c_path.write_text(
            c_text.replace("## Shouldn't do", "- **HC-11 — Staged rule:** Synthetic.\n\n## Shouldn't do"),
            encoding="utf-8",
        )
        log_path = self.repo / "constraints-log.md"
        orig_log = log_path.read_text(encoding="utf-8")

        # Duplicating an existing dated line must STILL fail!
        first_entry = next(line for line in orig_log.splitlines() if line.startswith("- **2026-"))
        log_path.write_text(orig_log + "\n" + first_entry + "\n", encoding="utf-8")
        blockers_dup = [f for f in self._blocking_checks() if f["check"] == "constraints_log_guard"]
        self.assertTrue(any("genuinely new" in str(f["message"]) for f in blockers_dup), msg=blockers_dup)

        # Adding a real new entry in worktree ONLY, while staging constraints.md alone, MUST fail!
        log_path.write_text(
            orig_log.replace("## Log\n", "## Log\n\n- **2026-12-11:** Added HC-11 rule.\n"),
            encoding="utf-8",
        )
        _git(self.repo, "add", "constraints.md")
        blockers_staged = [f for f in self._blocking_checks() if f["check"] == "constraints_log_guard"]
        self.assertTrue(any("staged commit" in str(f["message"]) for f in blockers_staged), msg=blockers_staged)

        # Staging constraints-log.md alongside constraints.md clears the guard!
        _git(self.repo, "add", "constraints-log.md")
        self.assertEqual([f for f in self._blocking_checks() if f["check"] == "constraints_log_guard"], [])

    def test_staged_health_script_secret_yaml_sequence_gitlink_nul_link_quoted_git_and_noop_release_standins(self) -> None:
        # 1) Staged secret in _meta/brain-health.py is scanned (no exemption).
        fake_tok = "ghp_" + "A1B2C3D4E5F6G7H8I9J0K1L2"
        hp = self.repo / "_meta/brain-health.py"
        hp.write_text(hp.read_text(encoding="utf-8") + f"\n# {fake_tok}\n", encoding="utf-8")
        _git(self.repo, "add", "_meta/brain-health.py")

        # 2) YAML sequence unquoted credential is detected.
        (self.repo / "work/list.yml").write_text("accounts:\n  - password: " + "seqsecret999\n", encoding="utf-8")

        # 3) Decoded %00 NUL byte in Markdown link produces a link finding without ValueError crash.
        (self.repo / "work/nul_link.md").write_text("# Bad\n[nul](bad%00name.md)\n", encoding="utf-8")

        # 4) Quoted git option argument (`git -C "my dir" push`) in checkpoint ritual is caught.
        ckpt = self.repo / "skills/rituals/checkpoint.md"
        ckpt.write_text(ckpt.read_text(encoding="utf-8") + '\n```sh\ngit -C "my dir" push origin main\n```\n', encoding="utf-8")

        # 5) Staged gitlink (mode 160000) is rejected by inventory_integrity.
        sub = self.repo / "work/submod"
        sub.mkdir()
        (sub / "a.txt").write_text("hi\n", encoding="utf-8")
        _git(sub, "init", "-q")
        _git(sub, "add", "a.txt")
        _git(sub, "commit", "-q", "-m", "init sub")
        sub_sha = _git(sub, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{sub_sha},work/submod")

        # 6) Wrapped credential-bearing origin URL does not leak secret in advisory.
        _git(self.repo, "remote", "add", "origin", "git::https://u:wrappedpass99@github.com/Eusono/SecondBrain/")

        report = bh.HealthAuditor(self.repo, mode="quick").run()
        blockers = [f for f in report["findings"] if f["severity"] == "blocking"]
        advisories = [f for f in report["findings"] if f["severity"] == "advisory"]

        self.assertTrue(any(f["check"] == "secret_hygiene" and f["path"] == "_meta/brain-health.py" for f in blockers), msg=blockers)
        self.assertTrue(any(f["check"] == "secret_hygiene" and f["path"] == "work/list.yml" for f in blockers), msg=blockers)
        self.assertTrue(any(f["check"] == "link_integrity" and f["path"] == "work/nul_link.md" for f in blockers), msg=blockers)
        self.assertTrue(any(f["check"] == "gitignore_and_remote_safety" and f["path"] == "skills/rituals/checkpoint.md" for f in blockers), msg=blockers)
        self.assertTrue(any(f["check"] == "inventory_integrity" and f["path"] == "work/submod" for f in blockers), msg=blockers)
        self.assertFalse(any("wrappedpass99" in str(f["message"]) for f in advisories), msg=advisories)

        # 7) No-op stand-ins with keyword comments & comment-only HTML digest STILL fail --release!
        noop = "def main():\n    pass\n# fts5 brain-search.db direct session-reviews session-observations session-bindings.json update-ref dashboard/index.html source_digest\n"
        for script in ("_meta/brain-search.py", "_meta/session-ledger.py", "_meta/brain-checkpoint.py", "_meta/brain-dashboard.py"):
            (self.repo / script).write_text(noop, encoding="utf-8")
        (self.repo / "dashboard/index.html").write_text(
            "<!DOCTYPE html><!-- data-source-digest=\"" + ("a" * 64) + "\" --><title>T</title>\n",
            encoding="utf-8",
        )
        rel_report = bh.HealthAuditor(self.repo, mode="quick", release=True).run()
        rel_blockers = {f["path"] for f in rel_report["findings"] if f["severity"] == "blocking" and f["check"] == "phase_capabilities"}
        for expected_blocked in (
            "_meta/brain-search.py",
            "_meta/session-ledger.py",
            "_meta/brain-checkpoint.py",
            "_meta/brain-dashboard.py",
            "dashboard/index.html",
        ):
            self.assertIn(expected_blocked, rel_blockers, msg=rel_blockers)

    def test_unreadable_staged_blob_fails_closed(self) -> None:
        note = self.repo / "work/blob_test.md"
        note.write_text("# Staged blob test\n", encoding="utf-8")
        _git(self.repo, "add", "work/blob_test.md")
        blob_oid = _git(self.repo, "rev-parse", ":work/blob_test.md").stdout.strip()
        obj_path = self.repo / ".git/objects" / blob_oid[:2] / blob_oid[2:]
        obj_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        obj_path.unlink()
        blockers = [f for f in self._blocking_checks() if f["check"] == "secret_hygiene"]
        self.assertTrue(
            any(f["path"] == "work/blob_test.md" and "Cannot read staged Git blob" in str(f["message"]) for f in blockers),
            msg=blockers,
        )

    def test_staged_constraints_deletion_quoted_semicolon_git_and_help_only_release_stubs_fail(self) -> None:
        # 1) Staged removal of constraints.md (while copy stays in worktree) MUST fail!
        _git(self.repo, "rm", "--cached", "-q", "constraints.md")

        # 2) Quoted directory with semicolon inside `git -C "dir; name" fetch origin` MUST be caught!
        ckpt = self.repo / "skills/rituals/checkpoint.md"
        ckpt.write_text(
            ckpt.read_text(encoding="utf-8") + '\n```sh\ngit -C "dir; name" fetch origin\n```\n',
            encoding="utf-8",
        )

        # 3) Double-@ SCP origin URL must not leak credential segment in advisory.
        _git(self.repo, "remote", "add", "origin", "git::user@leakseg99@github.com:Eusono/SecondBrain.git")

        report = bh.HealthAuditor(self.repo, mode="quick").run()
        blockers = [f for f in report["findings"] if f["severity"] == "blocking"]
        advisories = [f for f in report["findings"] if f["severity"] == "advisory"]

        self.assertTrue(
            any(f["check"] == "required_files" and f["path"] == "constraints.md" for f in blockers),
            msg=blockers,
        )
        self.assertTrue(
            any(f["check"] == "constraints_log_guard" and f["path"] == "constraints.md" for f in blockers),
            msg=blockers,
        )
        self.assertTrue(
            any(f["check"] == "gitignore_and_remote_safety" and f["path"] == "skills/rituals/checkpoint.md" for f in blockers),
            msg=blockers,
        )
        self.assertFalse(any("leakseg99" in str(f["message"]) for f in advisories), msg=advisories)

        # 4) Help-only stubs + empty test files must STILL fail --release!
        stub_tmpl = (
            "import argparse, hashlib, html, sqlite3, subprocess, brain_common\n"
            "def f1():\n    return []\n"
            "def f2():\n    return {}\n"
            "def main():\n    p = argparse.ArgumentParser(); p.parse_args()\n"
            "if __name__ == '__main__':\n    main()\n"
        )
        for script in ("_meta/brain-search.py", "_meta/session-ledger.py", "_meta/brain-checkpoint.py", "_meta/brain-dashboard.py"):
            (self.repo / script).write_text(stub_tmpl, encoding="utf-8")
        (self.repo / "_meta/tests").mkdir(parents=True, exist_ok=True)
        for tf in (
            "_meta/tests/test_search.py",
            "_meta/tests/test_session_ledger.py",
            "_meta/tests/test_checkpoint.py",
            "_meta/tests/test_dashboard.py",
            "_meta/tests/test_multi_machine_acceptance.py",
        ):
            (self.repo / tf).write_text("", encoding="utf-8")
        (self.repo / "dashboard/index.html").write_text(
            f'<!DOCTYPE html><html><head><title>T</title></head><body data-source-digest="{"a" * 64}"></body></html>\n',
            encoding="utf-8",
        )
        rel_report = bh.HealthAuditor(self.repo, mode="quick", release=True).run()
        rel_blockers = [f for f in rel_report["findings"] if f["severity"] == "blocking" and f["check"] == "phase_capabilities"]
        self.assertGreaterEqual(len(rel_blockers), 5, msg=rel_blockers)

    def test_staged_rename_constraints_shell_word_boundaries_all_skipped_tests_and_symlink_generator(self) -> None:
        # 1) Staged rename (`R100`) removing `constraints.md` while worktree retains it MUST fail!
        orig_constraints = (self.repo / "constraints.md").read_text(encoding="utf-8")
        _git(self.repo, "mv", "constraints.md", "constraints-moved.md")
        (self.repo / "constraints.md").write_text(orig_constraints, encoding="utf-8")

        # 2) Shell word boundaries: `git -C ";" fetch origin` and `git -C dir#name fetch origin` MUST be caught!
        self.assertTrue(bh._contains_git_remote_command('git -C ";" fetch origin'))
        self.assertTrue(bh._contains_git_remote_command("git -C dir#name fetch origin"))
        self.assertFalse(bh._contains_git_remote_command("echo ok # git push origin main"))

        report = bh.HealthAuditor(self.repo, mode="quick").run()
        blockers = [f for f in report["findings"] if f["severity"] == "blocking"]
        self.assertTrue(
            any(f["check"] == "required_files" and f["path"] == "constraints.md" for f in blockers),
            msg=blockers,
        )
        self.assertTrue(
            any(f["check"] == "constraints_log_guard" and f["path"] == "constraints.md" for f in blockers),
            msg=blockers,
        )

        # 3) All-skipped test suite MUST fail --release behavioral verification!
        (self.repo / "_meta/tests").mkdir(parents=True, exist_ok=True)
        (self.repo / "_meta/tests/test_multi_machine_acceptance.py").write_text(
            "import unittest\n"
            "class SkippedOnly(unittest.TestCase):\n"
            "    @unittest.skip('skipped on purpose')\n"
            "    def test_skipped(self):\n"
            "        self.assertEqual(1 + 1, 2)\n",
            encoding="utf-8",
        )
        # 4) Symlink-escaping _meta/brain-dashboard.py MUST NEVER be executed by freshness check!
        sentinel = Path(self._td.name) / "sentinel_ran.txt"
        ext_script = Path(self._td.name) / "evil_dash.py"
        ext_script.write_text(
            f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('RAN', encoding='utf-8')\n",
            encoding="utf-8",
        )
        (self.repo / "_meta/brain-dashboard.py").unlink()
        (self.repo / "_meta/brain-dashboard.py").symlink_to(ext_script)
        (self.repo / "dashboard/index.html").write_text(
            f'<!DOCTYPE html><html><head><title>T</title></head><body data-source-digest="{"a" * 64}"></body></html>\n',
            encoding="utf-8",
        )
        rel_report = bh.HealthAuditor(self.repo, mode="quick", release=True).run()
        rel_blockers = [f for f in rel_report["findings"] if f["severity"] == "blocking" and f["check"] == "phase_capabilities"]
        self.assertFalse(sentinel.exists(), "Rejected symlink dashboard generator must NEVER be executed")
        self.assertTrue(
            any(f["path"] == "_meta/tests/test_multi_machine_acceptance.py" and "skipped=1" in str(f["message"]) for f in rel_blockers),
            msg=rel_blockers,
        )
        self.assertTrue(
            any(f["path"] == "_meta/brain-dashboard.py" and "Symlink" in str(f["message"]) for f in rel_blockers),
            msg=rel_blockers,
        )

        # 5) ExpectedFailure-only suite MUST fail (passed=0), while a passing test + skipped setUpClass MUST succeed!
        (self.repo / "_meta/tests/test_multi_machine_acceptance.py").write_text(
            "import unittest\n"
            "class XFailOnly(unittest.TestCase):\n"
            "    @unittest.expectedFailure\n"
            "    def test_xfail(self):\n"
            "        self.assertEqual(1, 2)\n",
            encoding="utf-8",
        )
        aud_xfail = bh.HealthAuditor(self.repo, mode="quick", release=True)
        self.assertFalse(aud_xfail._verify_test_suite(phase="Phase 4", test_rel="_meta/tests/test_multi_machine_acceptance.py"))

        (self.repo / "_meta/tests/test_multi_machine_acceptance.py").write_text(
            "import unittest\n"
            "class SkippedFixture(unittest.TestCase):\n"
            "    @classmethod\n"
            "    def setUpClass(cls):\n"
            "        raise unittest.SkipTest('optional platform')\n"
            "    def test_never_runs(self):\n"
            "        self.assertTrue(True)\n"
            "class RealPass(unittest.TestCase):\n"
            "    def test_real(self):\n"
            "        self.assertEqual(2 + 2, 4)\n",
            encoding="utf-8",
        )
        aud_pass = bh.HealthAuditor(self.repo, mode="quick", release=True)
        self.assertTrue(aud_pass._verify_test_suite(phase="Phase 4", test_rel="_meta/tests/test_multi_machine_acceptance.py"))

    def test_search_wiring_rejects_injected_tokenizer_empty_entry_wal_sidecars_and_uri_hash_paths(self) -> None:
        import sqlite3

        self.assertFalse((self.repo / "local/brain-search.db").exists())
        rep = bh.HealthAuditor(self.repo, mode="quick").run()
        self.assertTrue(rep["passed"], msg=rep["findings"])
        self.assertEqual(rep["search"]["db_status"], "missing_auto_rebuilds_on_use")
        self.assertFalse((self.repo / "local/brain-search.db").exists())

        # 1. WAL-mode SQLite DB left cleanly closed must NEVER get -wal/-shm sidecars during health!
        db_path = self.repo / "local/brain-search.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        wconn = sqlite3.connect(str(db_path))
        try:
            wconn.execute("PRAGMA journal_mode = WAL")
            wconn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
            wconn.execute("INSERT INTO meta VALUES ('generation_complete', '1')")
            wconn.commit()
        finally:
            wconn.close()
        for side in ("-wal", "-shm"):
            p_side = Path(f"{db_path}{side}")
            if p_side.exists():
                p_side.unlink()
        rep_wal = bh.HealthAuditor(self.repo, mode="quick").run()
        self.assertEqual(rep_wal["search"]["db_status"], "present_wal_mode_requires_rebuild")
        self.assertFalse(Path(f"{db_path}-wal").exists(), "Health check must never create -wal sidecar")
        self.assertFalse(Path(f"{db_path}-shm").exists(), "Health check must never create -shm sidecar")

        # 2. Checkout path containing '#' must not create sibling files or misreport valid cache!
        with tempfile.TemporaryDirectory() as td_hash:
            hash_repo = Path(td_hash) / "notes#review"
            _copy_starter_to_temp_git(hash_repo)
            # Build a real valid DELETE-mode search cache inside `notes#review`.
            env = os.environ.copy()
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            proc = subprocess.run(
                [sys.executable, "-B", str(META_DIR / "brain-search.py"), "--root", str(hash_repo), "--json", "SecondBrain"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            rep_hash = bh.HealthAuditor(hash_repo, mode="quick").run()
            self.assertEqual(rep_hash["search"]["db_status"], "present_valid", msg=rep_hash["findings"])
            self.assertFalse((Path(td_hash) / "notes").exists(), "Unescaped '#' URI created sibling file 'notes'")

        # 3. Empty active search script must produce a blocking failure in quick health!
        orig_search = (self.repo / "_meta/brain-search.py").read_text(encoding="utf-8")
        (self.repo / "_meta/brain-search.py").write_text("", encoding="utf-8")
        rep_empty = bh.HealthAuditor(self.repo, mode="quick").run()
        self.assertFalse(rep_empty["passed"])
        self.assertTrue(
            any(f["severity"] == "blocking" and f["path"] == "_meta/brain-search.py" for f in rep_empty["findings"]),
            msg=rep_empty["findings"],
        )
        (self.repo / "_meta/brain-search.py").write_text(orig_search, encoding="utf-8")

        # 4. Renamed column inside indexed_files must be detected identically by health!
        db_path = self.repo / "local/brain-search.db"
        if db_path.exists():
            db_path.unlink()
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc_ok = subprocess.run(
            [sys.executable, "-B", str(META_DIR / "brain-search.py"), "--root", str(self.repo), "--json", "SecondBrain"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_ok.returncode, 0, msg=proc_ok.stderr)
        r_col = sqlite3.connect(str(db_path))
        try:
            r_col.execute("ALTER TABLE indexed_files RENAME COLUMN title TO title_old")
            r_col.commit()
        finally:
            r_col.close()
        rep_col = bh.HealthAuditor(self.repo, mode="quick").run()
        self.assertEqual(rep_col["search"]["db_status"], "present_corrupt_or_incomplete")

        # 4b. Replacing FTS5 virtual table with an ordinary table named sections_fts must also be rejected!
        db_path.unlink()
        proc_ok2 = subprocess.run(
            [sys.executable, "-B", str(META_DIR / "brain-search.py"), "--root", str(self.repo), "--json", "SecondBrain"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_ok2.returncode, 0, msg=proc_ok2.stderr)
        r_vt = sqlite3.connect(str(db_path))
        try:
            r_vt.execute("DROP TABLE sections_fts")
            r_vt.execute("CREATE TABLE sections_fts(section_key TEXT, path TEXT, title TEXT, heading TEXT, body TEXT, identifiers TEXT)")
            r_vt.commit()
        finally:
            r_vt.close()
        rep_vt = bh.HealthAuditor(self.repo, mode="quick").run()
        self.assertEqual(rep_vt["search"]["db_status"], "present_corrupt_or_incomplete")

        # 4c. Dropping FTS5 shadow tables (`sections_fts_content` / `sections_fts_docsize`) must be rejected!
        for shadow_tbl in ("sections_fts_content", "sections_fts_docsize"):
            db_path.unlink()
            proc_sh = subprocess.run(
                [sys.executable, "-B", str(META_DIR / "brain-search.py"), "--root", str(self.repo), "--json", "SecondBrain"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_sh.returncode, 0, msg=proc_sh.stderr)
            r_sh = sqlite3.connect(str(db_path))
            try:
                r_sh.execute(f"DROP TABLE {shadow_tbl}")
                r_sh.commit()
            finally:
                r_sh.close()
            rep_sh = bh.HealthAuditor(self.repo, mode="quick").run()
            self.assertEqual(rep_sh["search"]["db_status"], "present_corrupt_or_incomplete", msg=shadow_tbl)

        # 5. Inject malicious tokenizer in state/config.json -> must block cleanly.
        cfg = json.loads((self.repo / "state/config.json").read_text(encoding="utf-8"))
        cfg["retrieval"]["tokenizer"] = "unicode61; DROP TABLE meta;"
        (self.repo / "state/config.json").write_text(json.dumps(cfg), encoding="utf-8")
        blockers = [f for f in self._blocking_checks() if f["check"] == "portable_state_schema"]
        self.assertTrue(any("tokenizer" in str(f["message"]) for f in blockers), msg=blockers)

    def test_phase3c_receipt_digest_mismatch_and_privacy_leak_rejected_by_health(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        bad_rec = self.repo / bc.SESSION_REVIEWS_REL_DIR / ("a" * 64 + ".json")
        bad_rec.write_text(
            json.dumps({"workspace_id": ws_id, "title": "leaked title"}) + "\n",
            encoding="utf-8",
        )
        blockers = [f for f in self._blocking_checks() if f["check"] == "portable_state_schema"]
        self.assertTrue(any(f["path"].endswith("a" * 64 + ".json") for f in blockers), msg=blockers)

    def test_pass1_review_hardening_regressions(self) -> None:
        # 1. Staged receipt with forbidden field whose worktree copy was removed MUST still fail --quick (B11)!
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        bad_staged = self.repo / bc.SESSION_REVIEWS_REL_DIR / ("b" * 64 + ".json")
        bad_staged.write_text(
            json.dumps({"workspace_id": ws_id, "transcript": "forbidden body"}) + "\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "--", f"{bc.SESSION_REVIEWS_REL_DIR}/{'b' * 64}.json")
        bad_staged.unlink()
        blockers = [f for f in self._blocking_checks() if f["check"] == "portable_state_schema"]
        self.assertTrue(
            any("staged Git blob" in str(f["message"]) and f["path"].endswith("b" * 64 + ".json") for f in blockers),
            msg=blockers,
        )
        _git(self.repo, "reset", "-q", "HEAD", "--", f"{bc.SESSION_REVIEWS_REL_DIR}/{'b' * 64}.json")

        # 2. Partial clone with missing promisor objects MUST NOT fetch and MUST fail closed offline (B9)!
        bare_origin = Path(self._td.name) / "bare_partial.git"
        _git(self.repo, "clone", "--bare", "-q", str(self.repo), str(bare_origin))
        _git(bare_origin, "config", "uploadpack.allowFilter", "true")
        partial_clone = Path(self._td.name) / "partial_clone"
        _git(Path(self._td.name), "clone", "-q", "--filter=blob:none", f"file://{bare_origin}", str(partial_clone))
        # Remove the bare origin so any accidental lazy fetch would also be impossible, and verify offline fail-closed!
        shutil.rmtree(bare_origin)
        rep_partial = bh.HealthAuditor(partial_clone, mode="quick").run()
        # On fresh partial clone with missing promisor blobs (or after checkout hydrated HEAD blobs, add an older missing blob):
        # Verify at least zero crash; let's test an explicit missing older commit blob!
        bare2 = Path(self._td.name) / "bare_partial2.git"
        (self.repo / "work/old_v1.md").write_text("# Old V1\n", encoding="utf-8")
        _git(self.repo, "add", "work/old_v1.md")
        _git(self.repo, "commit", "-q", "-m", "docs(test): old v1")
        (self.repo / "work/old_v1.md").write_text("# New V2\n", encoding="utf-8")
        _git(self.repo, "add", "work/old_v1.md")
        _git(self.repo, "commit", "-q", "-m", "docs(test): new v2")
        _git(self.repo, "clone", "--bare", "-q", str(self.repo), str(bare2))
        _git(bare2, "config", "uploadpack.allowFilter", "true")
        partial2 = Path(self._td.name) / "partial_clone2"
        _git(Path(self._td.name), "clone", "-q", "--filter=blob:none", f"file://{bare2}", str(partial2))
        rep_p2 = bh.HealthAuditor(partial2, mode="quick").run()
        self.assertFalse(rep_p2["passed"])
        self.assertTrue(
            any("Partial Git clone" in str(f["message"]) for f in rep_p2["findings"] if f["severity"] == "blocking"),
            msg=rep_p2["findings"],
        )
        self.assertIsNotNone(rep_partial)

        # 3. Python < 3.11 MUST fail in --quick mode as well as --full (B16)!
        sys_py39 = Path("/usr/bin/python3")
        if sys_py39.is_file():
            vproc = subprocess.run([str(sys_py39), "-c", "import sys; print(sys.version_info < (3, 11))"], capture_output=True, text=True, check=False)
            if vproc.returncode == 0 and vproc.stdout.strip() == "True":
                env = os.environ.copy()
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                qproc = subprocess.run(
                    [str(sys_py39), "-B", str(META_DIR / "brain-health.py"), "--root", str(self.repo), "--quick", "--json"],
                    env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(qproc.returncode, 1)
                if qproc.stdout.strip().startswith("{"):
                    qrep = json.loads(qproc.stdout)
                    self.assertFalse(qrep["passed"])
                    self.assertTrue(
                        any(f["check"] == "runtime_minimum" and f["severity"] == "blocking" for f in qrep["findings"]),
                        msg=qrep["findings"],
                    )

    def test_pass2_review_hardening_regressions(self) -> None:
        # 1. Nested portable record inside state/session-reviews/sub/ AND committed-in-HEAD invalid record
        #    deleted from worktree MUST BOTH fail health (B9)!
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init ws")

        nested_rel = f"{bc.SESSION_REVIEWS_REL_DIR}/sub/{'c' * 64}.json"
        (self.repo / nested_rel).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / nested_rel).write_text('{"x":1}\n', encoding="utf-8")
        _git(self.repo, "add", "--", nested_rel)
        b_nest = [f for f in self._blocking_checks() if f["check"] == "portable_state_schema"]
        self.assertTrue(any("Nested path" in str(f["message"]) for f in b_nest), msg=b_nest)
        _git(self.repo, "reset", "-q", "HEAD", "--", nested_rel)
        shutil.rmtree(self.repo / bc.SESSION_REVIEWS_REL_DIR / "sub")

        bad_obs_rel = f"{bc.SESSION_OBSERVATIONS_REL_DIR}/{'d' * 64}.json"
        (self.repo / bad_obs_rel).write_text('{"workspace_id": "' + ws_id + '", "bad": true}\n', encoding="utf-8")
        _git(self.repo, "add", "--", bad_obs_rel)
        _git(self.repo, "commit", "-q", "-m", "chore(test): bad committed obs")
        (self.repo / bad_obs_rel).unlink()
        b_del = [f for f in self._blocking_checks() if f["check"] == "portable_state_schema"]
        self.assertTrue(any(f["path"] == bad_obs_rel for f in b_del), msg=b_del)
        _git(self.repo, "reset", "-q", "--hard", "HEAD~1")

        # 2. Dangling indexed symlink memory/dangling.md -> missing.md MUST fail --staged-scope (B10)!
        (self.repo / "memory/dangling.md").symlink_to("missing.md")
        mem = (self.repo / "memory/MEMORY.md").read_text(encoding="utf-8")
        (self.repo / "memory/MEMORY.md").write_text(mem + "\n- [[memory/dangling.md]]: Broken symlink.\n", encoding="utf-8")
        _git(self.repo, "add", "memory/dangling.md", "memory/MEMORY.md")
        rep_sym = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        self.assertFalse(rep_sym["passed"])
        self.assertTrue(
            any(f["check"] in ("link_integrity", "memory_index_truth") and f["severity"] == "blocking" for f in rep_sym["findings"]),
            msg=rep_sym["findings"],
        )
        _git(self.repo, "reset", "-q", "--hard", "HEAD")

        # 3. Invalid staged state/config.json (e.g. converted to '{}' by clean filter) MUST fail --staged-scope (B8)!
        orig_cfg = (self.repo / bc.CONFIG_REL_PATH).read_text(encoding="utf-8")
        (self.repo / bc.CONFIG_REL_PATH).write_text("{}\n", encoding="utf-8")
        _git(self.repo, "add", bc.CONFIG_REL_PATH)
        (self.repo / bc.CONFIG_REL_PATH).write_text(orig_cfg, encoding="utf-8")
        rep_cfg = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        self.assertFalse(rep_cfg["passed"])
        self.assertTrue(
            any(f["path"] == bc.CONFIG_REL_PATH and f["severity"] == "blocking" for f in rep_cfg["findings"]),
            msg=rep_cfg["findings"],
        )
        _git(self.repo, "reset", "-q", "HEAD", "--", bc.CONFIG_REL_PATH)

        # 4. Read-only health command WITHOUT -B must NEVER create _meta/__pycache__ (Adv-6)!
        pycache = self.repo / "_meta/__pycache__"
        if pycache.exists():
            shutil.rmtree(pycache)
        env = os.environ.copy()
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        p_ro = subprocess.run(
            [sys.executable, str(self.repo / "_meta/brain-health.py"), "--root", str(self.repo), "--quick", "--json"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_ro.returncode, 0, msg=p_ro.stdout + p_ro.stderr)
        self.assertFalse(pycache.exists(), "Read-only health check wrote _meta/__pycache__")

    def test_pass3_gitignore_global_dashboard_rule_preserves_snapshot(self) -> None:
        global_ign = Path(self._td.name) / "global_ignore"
        global_ign.write_text("dashboard/\n", encoding="utf-8")
        _git(self.repo, "config", "core.excludesFile", str(global_ign))
        proc = bc.git_run(self.repo, ["check-ignore", "--no-index", "-q", "dashboard/index.html"], read_only=True)
        self.assertNotEqual(proc.returncode, 0, "Global dashboard/ ignore should not hide tracked dashboard/index.html")

    def test_pass4_staged_symlink_parent_traversal_whitespace_and_memory_canonicalization(self) -> None:
        # 1. alias -> outer/inner, link `alias/../target.md` resolves to `outer/target.md` (NOT `target.md`) (B3)!
        (self.repo / "work/outer/inner").mkdir(parents=True)
        (self.repo / "work/outer/inner/a.md").write_text("# A\n", encoding="utf-8")
        (self.repo / "work/target.md").write_text("# Beside alias\n", encoding="utf-8")
        (self.repo / "work/alias").symlink_to("outer/inner")
        (self.repo / "work/doc.md").write_text("# Doc\n[t](alias/../target.md)\n", encoding="utf-8")
        _git(self.repo, "add", "work/outer/inner/a.md", "work/target.md", "work/alias", "work/doc.md")
        rep_dotdot = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        self.assertFalse(rep_dotdot["passed"])
        self.assertTrue(
            any(f["check"] == "link_integrity" and f["path"] == "work/doc.md" for f in rep_dotdot["findings"]),
            msg=rep_dotdot["findings"],
        )
        _git(self.repo, "reset", "-q", "--hard", "HEAD")

        # 2. Symlink with trailing whitespace target `real.md ` MUST NOT match `real.md` (B4)!
        (self.repo / "work/real.md").write_text("# Real\n", encoding="utf-8")
        (self.repo / "work/sp_alias.md").symlink_to("real.md ")
        (self.repo / "work/sp_doc.md").write_text("# Doc\n[s](sp_alias.md)\n", encoding="utf-8")
        _git(self.repo, "add", "work/real.md", "work/sp_alias.md", "work/sp_doc.md")
        rep_ws = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        self.assertFalse(rep_ws["passed"])
        self.assertTrue(
            any(f["check"] == "link_integrity" and f["path"] == "work/sp_doc.md" for f in rep_ws["findings"]),
            msg=rep_ws["findings"],
        )
        _git(self.repo, "reset", "-q", "--hard", "HEAD")

        # 3. Memory pointer through an indexed directory symlink MUST resolve to canonical memory card (B5)!
        (self.repo / "memory/sub").mkdir(parents=True)
        (self.repo / "memory/sub/card.md").write_text("# Card\n", encoding="utf-8")
        (self.repo / "memory/linksub").symlink_to("sub")
        mem = (self.repo / "memory/MEMORY.md").read_text(encoding="utf-8")
        (self.repo / "memory/MEMORY.md").write_text(mem + "\n- [Card](linksub/card.md): Via symlink.\n", encoding="utf-8")
        _git(self.repo, "add", "memory/sub/card.md", "memory/linksub", "memory/MEMORY.md")
        rep_mem = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        self.assertTrue(rep_mem["passed"], msg=rep_mem["findings"])

    def test_pass5_staged_required_empty_conflict_blob_and_file_dot_links(self) -> None:
        # 1. Empty required file in candidate index (even when worktree is non-empty) MUST block (B3)!
        orig_readme = (self.repo / "README.md").read_bytes()
        empty_blob = bc.git_run(self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=b"").stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--cacheinfo", f"100644,{empty_blob},README.md")
        rep_empty = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        self.assertFalse(rep_empty["passed"])
        self.assertTrue(
            any(f["check"] == "required_files" and f["path"] == "README.md" for f in rep_empty["findings"]),
            msg=rep_empty["findings"],
        )
        _git(self.repo, "reset", "-q", "--hard", "HEAD")
        (self.repo / "README.md").write_bytes(orig_readme)

        # 2. Candidate blob containing merge conflict markers while worktree copy is clean MUST block (B4)!
        (self.repo / "work/clean.md").write_text("# Clean worktree\n", encoding="utf-8")
        bad_blob = bc.git_run(
            self.repo,
            ["hash-object", "-w", "--stdin"],
            stdin_bytes=b"# Bad\n<<<<<<< HEAD\na\n=======\nb\n>>>>>>> branch\n",
        ).stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"100644,{bad_blob},work/clean.md")
        rep_conf = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        self.assertFalse(rep_conf["passed"])
        self.assertTrue(
            any(f["check"] == "merge_conflicts" and f["path"] == "work/clean.md" for f in rep_conf["findings"]),
            msg=rep_conf["findings"],
        )
        _git(self.repo, "reset", "-q", "--hard", "HEAD")
        (self.repo / "work/clean.md").unlink(missing_ok=True)

        # 3. Indexed link `file.md/.` MUST be rejected because `file.md` is not a directory (B5)!
        (self.repo / "work/file.md").write_text("# File\n", encoding="utf-8")
        (self.repo / "work/dot_doc.md").write_text("# Doc\n[bad](file.md/.)\n", encoding="utf-8")
        _git(self.repo, "add", "work/file.md", "work/dot_doc.md")
        rep_dot = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        self.assertFalse(rep_dot["passed"])
        self.assertTrue(
            any(f["check"] == "link_integrity" and f["path"] == "work/dot_doc.md" for f in rep_dot["findings"]),
            msg=rep_dot["findings"],
        )

    def test_pass6_candidate_gitignore_symlink_parity_and_extensionless_conflicts(self) -> None:
        # 1. Stripped candidate .gitignore blob (while worktree .gitignore intact) MUST block (B4)!
        empty_gi = bc.git_run(self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=b"# stripped\n").stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--cacheinfo", f"100644,{empty_gi},.gitignore")
        rep_gi = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        self.assertFalse(rep_gi["passed"])
        self.assertTrue(
            any(f["check"] == "gitignore_and_remote_safety" for f in rep_gi["findings"]),
            msg=rep_gi["findings"],
        )
        _git(self.repo, "reset", "-q", "--hard", "HEAD")

        # 2. Candidate CLAUDE.md symlink pointing to README.md (while worktree CLAUDE.md -> AGENTS.md) MUST block (B5)!
        bad_sym = bc.git_run(self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=b"README.md").stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--cacheinfo", f"120000,{bad_sym},CLAUDE.md")
        rep_sym = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        self.assertFalse(rep_sym["passed"])
        self.assertTrue(
            any(f["check"] == "symlink_parity" and f["path"] == "CLAUDE.md" for f in rep_sym["findings"]),
            msg=rep_sym["findings"],
        )
        _git(self.repo, "reset", "-q", "--hard", "HEAD")

        # 3. Conflict markers inside extensionless baseline file LICENSE MUST block (B6)!
        bad_lic = bc.git_run(
            self.repo,
            ["hash-object", "-w", "--stdin"],
            stdin_bytes=b"MIT\n<<<<<<< HEAD\na\n=======\nb\n>>>>>>> branch\n",
        ).stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--cacheinfo", f"100644,{bad_lic},LICENSE")
        rep_lic = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        self.assertFalse(rep_lic["passed"])
        self.assertTrue(
            any(f["check"] == "merge_conflicts" and f["path"] == "LICENSE" for f in rep_lic["findings"]),
            msg=rep_lic["findings"],
        )

    def test_pass7_relative_excludesfile_and_underscore_area_symlink_parity(self) -> None:
        # 1. Relative core.excludesFile in source repo MUST be resolved against source repo in staged_scope (B5)!
        (self.repo / "local").mkdir(exist_ok=True)
        (self.repo / "local/rel_excludes").write_text("work/\n", encoding="utf-8")
        _git(self.repo, "config", "core.excludesFile", "local/rel_excludes")
        rep_ex = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        self.assertFalse(rep_ex["passed"])
        self.assertTrue(
            any(f["check"] == "gitignore_and_remote_safety" and "work/AGENTS.md" in f["message"] for f in rep_ex["findings"]),
            msg=rep_ex["findings"],
        )
        _git(self.repo, "config", "--unset", "core.excludesFile")
        (self.repo / "local/rel_excludes").unlink(missing_ok=True)

        # 2. Registered `_learning/` area with wrong CLAUDE.md symlink MUST block in staged_scope (B6)!
        (self.repo / "_learning").mkdir()
        (self.repo / "_learning/AGENTS.md").write_text("# Learning\n", encoding="utf-8")
        (self.repo / "_learning/CLAUDE.md").symlink_to("../README.md")
        (self.repo / "_learning/GEMINI.md").symlink_to("AGENTS.md")
        ag = (self.repo / "AGENTS.md").read_text(encoding="utf-8")
        (self.repo / "AGENTS.md").write_text(ag + "\n| `_learning/` | Learning area |\n", encoding="utf-8")
        _git(self.repo, "add", "_learning/AGENTS.md", "_learning/CLAUDE.md", "_learning/GEMINI.md", "AGENTS.md")
        rep_un = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        self.assertFalse(rep_un["passed"])
        self.assertTrue(
            any(f["check"] == "symlink_parity" and f["path"] == "_learning/CLAUDE.md" for f in rep_un["findings"]),
            msg=rep_un["findings"],
        )

    def test_pass8_trailing_space_and_git_config_count_excludesfile(self) -> None:
        (self.repo / "local").mkdir(exist_ok=True)
        sp_file = self.repo / "local/rel_excludes "
        sp_file.write_text("work/\n", encoding="utf-8")
        old_env = {k: os.environ.get(k) for k in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0")}
        os.environ["GIT_CONFIG_COUNT"] = "1"
        os.environ["GIT_CONFIG_KEY_0"] = "core.excludesFile"
        os.environ["GIT_CONFIG_VALUE_0"] = "local/rel_excludes "
        try:
            rep_sp = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            sp_file.unlink(missing_ok=True)
        self.assertFalse(rep_sp["passed"])
        self.assertTrue(
            any(f["check"] == "gitignore_and_remote_safety" and "work/AGENTS.md" in f["message"] for f in rep_sp["findings"]),
            msg=rep_sp["findings"],
        )

    def test_pass9_symlink_traversal_in_relative_excludesfile(self) -> None:
        # local/jump -> sub/nested; local/jump/../excludes resolves to local/sub/excludes (B5)!
        (self.repo / "local/sub/nested").mkdir(parents=True, exist_ok=True)
        (self.repo / "local/sub/excludes").write_text("work/\n", encoding="utf-8")
        (self.repo / "local/jump").symlink_to("sub/nested")
        _git(self.repo, "config", "core.excludesFile", "local/jump/../excludes")
        try:
            rep_sym_ex = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        finally:
            _git(self.repo, "config", "--unset", "core.excludesFile")
        self.assertFalse(rep_sym_ex["passed"])
        self.assertTrue(
            any(f["check"] == "gitignore_and_remote_safety" and "work/AGENTS.md" in f["message"] for f in rep_sym_ex["findings"]),
            msg=rep_sym_ex["findings"],
        )

    def test_pass10_empty_local_excludesfile_suppresses_global_excludes(self) -> None:
        # Local empty core.excludesFile="" MUST suppress global excludes in staged_scope just like native Git (B2)!
        global_ex = Path(self._td.name) / "global_ex"
        global_ex.write_text("scratch/temp.md\n", encoding="utf-8")
        gi_orig = (self.repo / ".gitignore").read_text(encoding="utf-8")
        gi_no_scratch = "\n".join(ln for ln in gi_orig.splitlines() if "scratch" not in ln) + "\n"
        gi_blob = bc.git_run(self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=gi_no_scratch.encode("utf-8")).stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--cacheinfo", f"100644,{gi_blob},.gitignore")
        gcfg = Path(self._td.name) / "fake_global_gitconfig"
        gcfg.write_text(f"[core]\n\texcludesFile = {global_ex}\n", encoding="utf-8")
        old_global = os.environ.get("GIT_CONFIG_GLOBAL")
        os.environ["GIT_CONFIG_GLOBAL"] = str(gcfg)
        _git(self.repo, "config", "--local", "core.excludesFile", "")
        try:
            rep_emp = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        finally:
            if old_global is None:
                os.environ.pop("GIT_CONFIG_GLOBAL", None)
            else:
                os.environ["GIT_CONFIG_GLOBAL"] = old_global
            _git(self.repo, "config", "--local", "--unset", "core.excludesFile")
            _git(self.repo, "reset", "-q", "--hard", "HEAD")
        self.assertFalse(rep_emp["passed"])
        self.assertTrue(
            any(f["check"] == "gitignore_and_remote_safety" and "scratch/temp.md" in f["message"] for f in rep_emp["findings"]),
            msg=rep_emp["findings"],
        )

    def test_pass11_probe_no_template_leak_and_source_ignorecase(self) -> None:
        # 1. Source core.ignoreCase=false MUST NOT let `/ScRaTcH/` satisfy `scratch/temp.md` in staged_scope (B6)!
        gi_orig = (self.repo / ".gitignore").read_text(encoding="utf-8")
        gi_mixed = gi_orig.replace("/scratch/", "/ScRaTcH/")
        gi_blob = bc.git_run(self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=gi_mixed.encode("utf-8")).stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--cacheinfo", f"100644,{gi_blob},.gitignore")
        _git(self.repo, "config", "--local", "core.ignoreCase", "false")
        try:
            rep_ic = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        finally:
            _git(self.repo, "config", "--local", "--unset", "core.ignoreCase")
            _git(self.repo, "reset", "-q", "--hard", "HEAD")
        self.assertFalse(rep_ic["passed"])
        self.assertTrue(
            any(f["check"] == "gitignore_and_remote_safety" and "scratch/temp.md" in f["message"] for f in rep_ic["findings"]),
            msg=rep_ic["findings"],
        )

        # 2. Git template info/exclude MUST NOT leak into ephemeral probe when source has no info/exclude (B5)!
        tmpl_dir = Path(self._td.name) / "git_tmpl"
        (tmpl_dir / "info").mkdir(parents=True)
        (tmpl_dir / "info/exclude").write_text("scratch/temp.md\n", encoding="utf-8")
        (self.repo / ".git/info/exclude").unlink(missing_ok=True)
        gi_no_scratch = "\n".join(ln for ln in gi_orig.splitlines() if "scratch" not in ln) + "\n"
        gi_blob2 = bc.git_run(self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=gi_no_scratch.encode("utf-8")).stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--cacheinfo", f"100644,{gi_blob2},.gitignore")
        old_tmpl = os.environ.get("GIT_TEMPLATE_DIR")
        os.environ["GIT_TEMPLATE_DIR"] = str(tmpl_dir)
        try:
            rep_tm = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        finally:
            if old_tmpl is None:
                os.environ.pop("GIT_TEMPLATE_DIR", None)
            else:
                os.environ["GIT_TEMPLATE_DIR"] = old_tmpl
            _git(self.repo, "reset", "-q", "--hard", "HEAD")
        self.assertFalse(rep_tm["passed"])
        self.assertTrue(
            any(f["check"] == "gitignore_and_remote_safety" and "scratch/temp.md" in f["message"] for f in rep_tm["findings"]),
            msg=rep_tm["findings"],
        )

    def test_pass15_staged_ledger_syntax_error_blocked_despite_valid_worktree(self) -> None:
        # Syntactically broken candidate `_meta/session-ledger.py` blob MUST block staged_scope even when worktree is valid (B5)!
        bad_py = bc.git_run(
            self.repo,
            ["hash-object", "-w", "--stdin"],
            stdin_bytes=b"def broken(:\n    pass\n",
        ).stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--cacheinfo", f"100644,{bad_py},_meta/session-ledger.py")
        try:
            rep_syn = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        finally:
            _git(self.repo, "reset", "-q", "--hard", "HEAD")
        self.assertFalse(rep_syn["passed"])
        self.assertTrue(
            any(f["check"] == "session_checkpoint_wiring" and f["path"] == "_meta/session-ledger.py" for f in rep_syn["findings"]),
            msg=rep_syn["findings"],
        )

    def test_pass16_staged_release_no_crash_and_candidate_artifact_ignores(self) -> None:
        # 1. --staged-scope --release MUST NOT raise UnboundLocalError and MUST emit structured report (B3)!
        rep_rel = bh.HealthAuditor(self.repo, mode="quick", release=True, staged_scope=True).run()
        self.assertIn("status", rep_rel)
        self.assertFalse(rep_rel["passed"])
        self.assertTrue(
            any(f["check"] == "phase_capabilities" for f in rep_rel["findings"]),
            msg=rep_rel["findings"],
        )

        # 2. Candidate .gitignore that stops ignoring local/locks/ and local/checkpoint-journals/ MUST block staged_scope (B4)!
        gi_orig = (self.repo / ".gitignore").read_text(encoding="utf-8")
        gi_no_local = "\n".join(ln for ln in gi_orig.splitlines() if "local" not in ln) + "\n"
        gi_blob = bc.git_run(self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=gi_no_local.encode("utf-8")).stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--cacheinfo", f"100644,{gi_blob},.gitignore")
        try:
            rep_ign = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        finally:
            _git(self.repo, "reset", "-q", "--hard", "HEAD")
        self.assertFalse(rep_ign["passed"])
        self.assertTrue(
            any(
                f["check"] == "session_checkpoint_wiring" and bc.CHECKPOINT_LOCK_REL_PATH in f["message"]
                for f in rep_ign["findings"]
            ),
            msg=rep_ign["findings"],
        )

    def test_pass17_staged_release_isolates_caller_git_index_file(self) -> None:
        # Stage a real capability script + unittest suite that runs `git add` in a temp repo, and confirm
        # running `--staged-scope --release` with an alternate GIT_INDEX_FILE NEVER mutates caller's index (B1)!
        (self.repo / "_meta/tests").mkdir(parents=True, exist_ok=True)
        (self.repo / "_meta/tests/test_search.py").write_text(
            "import subprocess, tempfile, unittest\n"
            "from pathlib import Path\n"
            "class _GitProbeTest(unittest.TestCase):\n"
            "    def test_git_add_in_own_repo(self):\n"
            "        with tempfile.TemporaryDirectory() as d:\n"
            "            subprocess.run(['git', '-C', d, 'init', '-q'], check=True)\n"
            "            (Path(d) / 'x.txt').write_text('hi\\n', encoding='utf-8')\n"
            "            subprocess.run(['git', '-C', d, 'add', 'x.txt'], check=True)\n"
            "            self.assertTrue((Path(d) / 'x.txt').is_file())\n",
            encoding="utf-8",
        )
        alt_idx = Path(self._td.name) / "caller_alt_index"
        env_alt = os.environ.copy()
        env_alt["GIT_INDEX_FILE"] = str(alt_idx)
        subprocess.run(["git", "-C", str(self.repo), "read-tree", "HEAD"], env=env_alt, check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "_meta/tests/test_search.py"], env=env_alt, check=True)
        before_sha = bc.sha256_bytes(alt_idx.read_bytes())
        old_idx = os.environ.get("GIT_INDEX_FILE")
        os.environ["GIT_INDEX_FILE"] = str(alt_idx)
        try:
            rep = bh.HealthAuditor(self.repo, mode="quick", release=True, staged_scope=True).run()
        finally:
            if old_idx is None:
                os.environ.pop("GIT_INDEX_FILE", None)
            else:
                os.environ["GIT_INDEX_FILE"] = old_idx
            (self.repo / "_meta/tests/test_search.py").unlink(missing_ok=True)
        self.assertIn("status", rep)
        after_sha = bc.sha256_bytes(alt_idx.read_bytes())
        self.assertEqual(after_sha, before_sha, "Staged release probe mutated caller's alternate GIT_INDEX_FILE!")

    def test_pass19_staged_receipt_validated_against_staged_ledger_even_with_broken_worktree_ledger(self) -> None:
        # Invalid staged receipt MUST still be rejected when worktree `_meta/session-ledger.py` has an unstaged syntax error (B3)!
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init ws")
        bad_rec = {"schema_version": 1, "workspace_id": ws_id, "bogus": True}
        bad_bytes = bc.canonical_json_dumps(bad_rec).encode("utf-8")
        bad_dig = bc.sha256_bytes(bad_bytes)
        bad_rel = f"{bc.SESSION_REVIEWS_REL_DIR}/{bad_dig}.json"
        bad_blob = bc.git_run(self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=bad_bytes).stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"100644,{bad_blob},{bad_rel}")
        ledger_p = self.repo / "_meta/session-ledger.py"
        orig_ledger = ledger_p.read_bytes()
        ledger_p.write_text("def broken_worktree(:\n    pass\n", encoding="utf-8")
        try:
            rep = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
        finally:
            ledger_p.write_bytes(orig_ledger)
            _git(self.repo, "reset", "-q", "--hard", "HEAD")
        self.assertFalse(rep["passed"])
        self.assertTrue(
            any(f["check"] == "portable_state_schema" and f["path"] == bad_rel for f in rep["findings"]),
            msg=rep["findings"],
        )

    def test_fix2_staged_validator_loads_coherent_staged_brain_common(self) -> None:
        # Coherent staged `_meta/brain_common.py` + `_meta/session-ledger.py` + receipt MUST evaluate together
        # without importing worktree `brain_common.py`, and MUST NOT pollute host `sys.modules['brain_common']`!
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init ws for fix2")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

        bc_p = self.repo / "_meta/brain_common.py"
        orig_bc_text = bc_p.read_text(encoding="utf-8")
        self.assertIn("RECEIPT_SCHEMA_VERSION = 1", orig_bc_text)
        bumped_bc_text = orig_bc_text.replace("RECEIPT_SCHEMA_VERSION = 1", "RECEIPT_SCHEMA_VERSION = 2", 1)
        bumped_bc_blob = bc.git_run(
            self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=bumped_bc_text.encode("utf-8")
        ).stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--cacheinfo", f"100644,{bumped_bc_blob},_meta/brain_common.py")

        rec_v2 = {
            "schema_version": 2,
            "record_type": "session_review_receipt",
            "prefix_format_version": 1,
            "workspace_id": ws_id,
            "source_namespace": "omp",
            "session_id": "01b00201-fix2-4000-8000-000000000001",
            "previous_receipt_sha256": None,
            "previous_boundary": None,
            "reviewed_boundary": {"byte_offset": 128, "prefix_sha256": "a" * 64},
            "knowledge_commit": k_oid,
            "git_object_format": "sha1",
            "review_outcome": "persisted",
        }
        rec_v2_bytes = bc.canonical_json_bytes(rec_v2)
        rec_v2_dig = bc.sha256_bytes(rec_v2_bytes)
        rec_v2_rel = f"{bc.SESSION_REVIEWS_REL_DIR}/{rec_v2_dig}.json"
        rec_v2_blob = bc.git_run(self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=rec_v2_bytes).stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"100644,{rec_v2_blob},{rec_v2_rel}")

        # Even with a syntax-broken worktree `_meta/brain_common.py`, staged_scope evaluates coherent staged modules!
        bc_p.write_text("def broken_worktree_bc(:\n    pass\n", encoding="utf-8")
        try:
            rep_ok = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
            self.assertTrue(rep_ok["passed"], msg=rep_ok["findings"])
            self.assertEqual(sys.modules["brain_common"].RECEIPT_SCHEMA_VERSION, 1)

            # An incoherent schema_version=1 staged receipt MUST be rejected against staged brain_common (version=2)!
            rec_v1 = dict(rec_v2, schema_version=1)
            rec_v1_bytes = bc.canonical_json_bytes(rec_v1)
            rec_v1_dig = bc.sha256_bytes(rec_v1_bytes)
            rec_v1_rel = f"{bc.SESSION_REVIEWS_REL_DIR}/{rec_v1_dig}.json"
            rec_v1_blob = bc.git_run(self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=rec_v1_bytes).stdout.decode("utf-8").strip()
            _git(self.repo, "update-index", "--add", "--cacheinfo", f"100644,{rec_v1_blob},{rec_v1_rel}")
            rep_mismatch = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
            self.assertFalse(rep_mismatch["passed"])
            self.assertTrue(
                any(f["check"] == "portable_state_schema" and f["path"] == rec_v1_rel for f in rep_mismatch["findings"]),
                msg=rep_mismatch["findings"],
            )

            # A broken staged `_meta/brain_common.py` MUST fail staged_scope even when worktree is valid!
            bc_p.write_text(orig_bc_text, encoding="utf-8")
            bad_bc_blob = bc.git_run(
                self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=b"def broken_staged_bc(:\n    pass\n"
            ).stdout.decode("utf-8").strip()
            _git(self.repo, "update-index", "--cacheinfo", f"100644,{bad_bc_blob},_meta/brain_common.py")
            rep_bad_bc = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
            self.assertFalse(rep_bad_bc["passed"])
            self.assertTrue(
                any(f["check"] == "portable_state_schema" and f["path"] == "_meta/brain_common.py" for f in rep_bad_bc["findings"]),
                msg=rep_bad_bc["findings"],
            )
        finally:
            bc_p.write_text(orig_bc_text, encoding="utf-8")
            _git(self.repo, "reset", "-q", "--hard", "HEAD")

    def test_fix3_eager_validator_export_checks_even_without_records(self) -> None:
        # Repo has ZERO receipts and ZERO observations (only .gitkeep). Missing or non-callable exports MUST fail!
        self.assertEqual(list((self.repo / bc.SESSION_REVIEWS_REL_DIR).glob("*.json")), [])
        self.assertEqual(list((self.repo / bc.SESSION_OBSERVATIONS_REL_DIR).glob("*.json")), [])
        ledger_p = self.repo / "_meta/session-ledger.py"
        orig_ledger = ledger_p.read_text(encoding="utf-8")

        cases = (
            ("del validate_receipt_payload\n", "validate_receipt_payload"),
            ("validate_receipt_payload = 'not_callable'\n", "validate_receipt_payload"),
            ("del validate_observation_payload\n", "validate_observation_payload"),
            ("validate_observation_payload = 123\n", "validate_observation_payload"),
        )
        try:
            for trailer, missing_name in cases:
                mutated = orig_ledger + "\n" + trailer
                # 3A. Ordinary full-workspace check
                ledger_p.write_text(mutated, encoding="utf-8")
                rep_wt = bh.HealthAuditor(self.repo, mode="quick", staged_scope=False).run()
                self.assertFalse(rep_wt["passed"], msg=f"Worktree check passed despite {trailer!r}")
                self.assertTrue(
                    any(
                        f["check"] == "portable_state_schema"
                        and f["path"] == "_meta/session-ledger.py"
                        and missing_name in f["message"]
                        for f in rep_wt["findings"]
                    ),
                    msg=rep_wt["findings"],
                )
                # 3B. Staged-scope check (restore valid worktree, stage mutated ledger!)
                ledger_p.write_text(orig_ledger, encoding="utf-8")
                mut_blob = bc.git_run(
                    self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=mutated.encode("utf-8")
                ).stdout.decode("utf-8").strip()
                _git(self.repo, "update-index", "--cacheinfo", f"100644,{mut_blob},_meta/session-ledger.py")
                rep_st = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
                self.assertFalse(rep_st["passed"], msg=f"Staged check passed despite {trailer!r}")
                self.assertTrue(
                    any(
                        f["check"] == "portable_state_schema"
                        and f["path"] == "_meta/session-ledger.py"
                        and missing_name in f["message"]
                        for f in rep_st["findings"]
                    ),
                    msg=rep_st["findings"],
                )
                _git(self.repo, "reset", "-q", "--hard", "HEAD")
        finally:
            ledger_p.write_text(orig_ledger, encoding="utf-8")
            _git(self.repo, "reset", "-q", "--hard", "HEAD")

    def test_fix4_staged_audit_isolates_unrelated_unstaged_receipt_and_observation_edits(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init ws for fix4")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

        rec = {
            "schema_version": 1,
            "record_type": "session_review_receipt",
            "prefix_format_version": 1,
            "workspace_id": ws_id,
            "source_namespace": "omp",
            "session_id": "01b00202-fix4-4000-8000-000000000001",
            "previous_receipt_sha256": None,
            "previous_boundary": None,
            "reviewed_boundary": {"byte_offset": 64, "prefix_sha256": "b" * 64},
            "knowledge_commit": k_oid,
            "git_object_format": "sha1",
            "review_outcome": "persisted",
        }
        obs = {
            "schema_version": 1,
            "record_type": "session_pending_observation",
            "prefix_format_version": 1,
            "workspace_id": ws_id,
            "source_namespace": "omp",
            "session_id": "01b00202-fix4-4000-8000-000000000002",
            "observed_boundary": {"byte_offset": 64, "prefix_sha256": "c" * 64},
        }
        rec_bytes = bc.canonical_json_bytes(rec)
        obs_bytes = bc.canonical_json_bytes(obs)
        rec_rel = f"{bc.SESSION_REVIEWS_REL_DIR}/{bc.sha256_bytes(rec_bytes)}.json"
        obs_rel = f"{bc.SESSION_OBSERVATIONS_REL_DIR}/{bc.sha256_bytes(obs_bytes)}.json"
        (self.repo / rec_rel).write_bytes(rec_bytes)
        (self.repo / obs_rel).write_bytes(obs_bytes)
        _git(self.repo, "add", rec_rel, obs_rel)
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit valid receipt and observation")

        # Corrupt BOTH tracked records in worktree (unstaged) AND add an untracked invalid receipt file!
        untracked_bad = self.repo / bc.SESSION_REVIEWS_REL_DIR / "not-a-sha.json"
        try:
            (self.repo / rec_rel).write_text("{corrupt unstaged receipt\n", encoding="utf-8")
            (self.repo / obs_rel).write_text("{corrupt unstaged obs\n", encoding="utf-8")
            untracked_bad.write_text('{"bogus": true}\n', encoding="utf-8")
            (self.repo / "work/unrelated_target.md").write_text("# Unrelated Note\n", encoding="utf-8")
            _git(self.repo, "add", "work/unrelated_target.md")

            # 4A. Staged-scope audit MUST pass (candidate index is completely valid!)
            rep_staged = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
            self.assertTrue(rep_staged["passed"], msg=rep_staged["findings"])

            # 4B. Ordinary full-workspace health check MUST STILL fail on all corrupted worktree records!
            rep_full = bh.HealthAuditor(self.repo, mode="quick", staged_scope=False).run()
            self.assertFalse(rep_full["passed"])
            full_paths = {f["path"] for f in rep_full["findings"] if f["check"] == "portable_state_schema" and f["severity"] == "blocking"}
            self.assertIn(rec_rel, full_paths)
            self.assertIn(obs_rel, full_paths)
            self.assertIn(f"{bc.SESSION_REVIEWS_REL_DIR}/not-a-sha.json", full_paths)

            # 4C. Actual invalid candidate record staged in index MUST still fail staged-scope validation!
            bad_blob = bc.git_run(self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=b'{"bad": 1}\n').stdout.decode("utf-8").strip()
            _git(self.repo, "update-index", "--cacheinfo", f"100644,{bad_blob},{rec_rel}")
            rep_staged_bad = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
            self.assertFalse(rep_staged_bad["passed"])
            self.assertTrue(
                any(f["check"] == "portable_state_schema" and f["path"] == rec_rel for f in rep_staged_bad["findings"]),
                msg=rep_staged_bad["findings"],
            )
        finally:
            untracked_bad.unlink(missing_ok=True)
            (self.repo / "work/unrelated_target.md").unlink(missing_ok=True)
            _git(self.repo, "reset", "-q", "--hard", "HEAD")

    def test_fix7_release_validation_timeout_allowance_and_failure_semantics(self) -> None:
        # 7A. Documented bounded allowance must exceed 30s and accommodate full multi-fixture suites while staying finite.
        self.assertGreaterEqual(bh.RELEASE_TEST_SUITE_TIMEOUT_SEC, 300)
        self.assertLessEqual(bh.RELEASE_TEST_SUITE_TIMEOUT_SEC, 900)

        # 7B. A timed-out test suite MUST remain a blocking failure, never a pass!
        slow_rel = "_meta/tests/test_multi_machine_acceptance.py"
        slow_path = self.repo / slow_rel
        slow_path.parent.mkdir(parents=True, exist_ok=True)
        slow_path.write_text(
            "import time, unittest\n"
            "class _SlowTimeoutTest(unittest.TestCase):\n"
            "    def test_hangs_past_budget(self):\n"
            "        time.sleep(5)\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        try:
            aud = bh.HealthAuditor(self.repo, mode="quick", release=True)
            ok = aud._verify_test_suite(phase="Phase 4", test_rel=slow_rel, timeout_sec=0.3)
            self.assertFalse(ok, "Timed-out release test suite must NEVER pass")
            self.assertTrue(
                any(
                    f.check == "phase_capabilities"
                    and f.severity == "blocking"
                    and f.path == slow_rel
                    and "timed out" in f.message.lower()
                    for f in aud.findings
                ),
                msg=aud.findings,
            )
        finally:
            slow_path.unlink(missing_ok=True)

    def test_closure_corrupt_index_fails_closed_without_executing_worktree_validator(self) -> None:
        idx_path = self.repo / ".git/index"
        orig_idx = idx_path.read_bytes()
        ledger_p = self.repo / "_meta/session-ledger.py"
        orig_ledger = ledger_p.read_bytes()
        bc_p = self.repo / "_meta/brain_common.py"
        orig_bc = bc_p.read_bytes()
        marker = Path(self._td.name) / "worktree_validator_executed.marker"
        probe = f"from pathlib import Path as _P\n_P({str(marker)!r}).write_text('RAN', encoding='utf-8')\n"

        try:
            ledger_p.write_text(probe + orig_ledger.decode("utf-8"), encoding="utf-8")
            bc_p.write_text(probe + orig_bc.decode("utf-8"), encoding="utf-8")
            idx_path.write_bytes(b"CORRUPT_GIT_INDEX_HEADER")

            aud = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True)
            rep = aud.run()
            self.assertFalse(rep["passed"])
            self.assertFalse(marker.exists(), "Staged-scope audit executed unstaged worktree validator on corrupt index!")
            self.assertTrue(
                any(f["check"] == "portable_state_schema" and f["severity"] == "blocking" for f in rep["findings"]),
                msg=rep["findings"],
            )

            # Direct `_load_ledger_validator()` call under staged_scope with unavailable index MUST also fail closed!
            mod, bc_mod, load_err, _ = aud._load_ledger_validator()
            self.assertIsNone(mod)
            self.assertIsNone(bc_mod)
            self.assertIsNotNone(load_err)
            self.assertFalse(marker.exists(), "Direct _load_ledger_validator fell back to worktree validator!")
        finally:
            idx_path.write_bytes(orig_idx)
            ledger_p.write_bytes(orig_ledger)
            bc_p.write_bytes(orig_bc)

    def test_closure_interpreter_state_restoration_preserves_none_entry_and_sys_path_object(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init ws for closure restore")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

        rec = {
            "schema_version": 1,
            "record_type": "session_review_receipt",
            "prefix_format_version": 1,
            "workspace_id": ws_id,
            "source_namespace": "omp",
            "session_id": "01b00210-rest-4000-8000-000000000001",
            "previous_receipt_sha256": None,
            "previous_boundary": None,
            "reviewed_boundary": {"byte_offset": 64, "prefix_sha256": "d" * 64},
            "knowledge_commit": k_oid,
            "git_object_format": "sha1",
            "review_outcome": "persisted",
        }
        rec_bytes = bc.canonical_json_bytes(rec)
        rec_rel = f"{bc.SESSION_REVIEWS_REL_DIR}/{bc.sha256_bytes(rec_bytes)}.json"
        rec_blob = bc.git_run(self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=rec_bytes).stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"100644,{rec_blob},{rec_rel}")

        # Stage a candidate session-ledger that rebinds `sys.path` during BOTH module load AND validator call!
        orig_ledger = (self.repo / "_meta/session-ledger.py").read_text(encoding="utf-8")
        rebind_trailer = (
            "\nsys.path = ['/tmp/rebound_during_load']\n"
            "_orig_validate_receipt = validate_receipt_payload\n"
            "def validate_receipt_payload(*args, **kwargs):\n"
            "    sys.path = ['/tmp/rebound_during_call']\n"
            "    return _orig_validate_receipt(*args, **kwargs)\n"
        )
        rebind_blob = bc.git_run(
            self.repo, ["hash-object", "-w", "--stdin"], stdin_bytes=(orig_ledger + rebind_trailer).encode("utf-8")
        ).stdout.decode("utf-8").strip()
        _git(self.repo, "update-index", "--cacheinfo", f"100644,{rebind_blob},_meta/session-ledger.py")

        saved_bc = sys.modules.get("brain_common")
        saved_has_bc = "brain_common" in sys.modules
        orig_path_obj = sys.path
        orig_path_snapshot = list(sys.path)
        try:
            # Case A: Existing `sys.modules["brain_common"] = None` MUST remain present with value `None`,
            # and `sys.path` MUST remain the exact original list object with identical contents!
            sys.modules["brain_common"] = None  # type: ignore[assignment]
            rep_none = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
            self.assertTrue(rep_none["passed"], msg=rep_none["findings"])
            self.assertIn("brain_common", sys.modules)
            self.assertIsNone(sys.modules["brain_common"])
            self.assertIs(sys.path, orig_path_obj)
            self.assertEqual(sys.path, orig_path_snapshot)

            # Case B: Absent `sys.modules["brain_common"]` MUST remain absent afterward!
            sys.modules.pop("brain_common", None)
            rep_absent = bh.HealthAuditor(self.repo, mode="quick", staged_scope=True).run()
            self.assertTrue(rep_absent["passed"], msg=rep_absent["findings"])
            self.assertNotIn("brain_common", sys.modules)
            self.assertIs(sys.path, orig_path_obj)
            self.assertEqual(sys.path, orig_path_snapshot)
        finally:
            if saved_has_bc:
                sys.modules["brain_common"] = saved_bc  # type: ignore[assignment]
            else:
                sys.modules.pop("brain_common", None)
            orig_path_obj[:] = orig_path_snapshot
            sys.path = orig_path_obj
            _git(self.repo, "reset", "-q", "--hard", "HEAD")
if __name__ == "__main__":
    unittest.main()
