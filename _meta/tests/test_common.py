#!/usr/bin/env python3
"""Unit and negative tests for `_meta/brain_common.py`."""

from __future__ import annotations

import copy
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

META_DIR = Path(__file__).resolve().parent.parent
if str(META_DIR) not in sys.path:
    sys.path.insert(0, str(META_DIR))

import brain_common as bc  # noqa: E402


def _git(cwd: Path, *args: str) -> None:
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


class PathSafetyTests(unittest.TestCase):
    def test_normalize_rejects_traversal_absolute_and_nul(self) -> None:
        for bad in ("", "   ", "../outside.md", "work/../../etc/passwd", "/etc/passwd", "C:/secret.txt", "a\x00b"):
            with self.assertRaises(bc.PathSafetyError, msg=f"Should reject {bad!r}"):
                bc.normalize_rel_posix(bad)

    def test_normalize_preserves_literal_trailing_whitespace_by_default(self) -> None:
        self.assertEqual(bc.normalize_rel_posix("work/trailing .md"), "work/trailing .md")
        self.assertEqual(bc.normalize_rel_posix("work/note.md "), "work/note.md ")
        self.assertEqual(bc.normalize_rel_posix("  work/note.md  ", strip_whitespace=True), "work/note.md")

    def test_resolve_rejects_symlink_escape_and_symlink_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            outside = base / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            root = base / "brain"
            root.mkdir()
            (root / "AGENTS.md").write_text("# Root\n", encoding="utf-8")
            (root / "CLAUDE.md").symlink_to("AGENTS.md")
            (root / "escape.md").symlink_to(outside)
            outside_dir = base / "extdir"
            outside_dir.mkdir()
            (outside_dir / "note.md").write_text("ext", encoding="utf-8")
            (root / "linkdir").symlink_to(outside_dir)

            resolved = bc.resolve_safe_path(root, "CLAUDE.md", allow_symlink_leaf=True)
            self.assertEqual(resolved.name, "CLAUDE.md")
            with self.assertRaises(bc.PathSafetyError):
                bc.resolve_safe_path(root, "CLAUDE.md", allow_symlink_leaf=False)
            with self.assertRaises(bc.PathSafetyError):
                bc.resolve_safe_path(root, "escape.md", allow_symlink_leaf=True)
            with self.assertRaises(bc.PathSafetyError):
                bc.resolve_safe_path(root, "linkdir/note.md", allow_symlink_leaf=True)


class SafeInventoryTests(unittest.TestCase):
    def _create_mini_repo(self, root: Path, init_git: bool = True) -> None:
        (root / ".gitignore").write_text(
            "!AGENTS.md\n!**/AGENTS.md\n!/.agents/\n/.agents/*\n!/.agents/skills/\n!/.agents/skills/**\n"
            "/local/\n/scratch/\n**/secrets/\n/*/code/\n.env\n.envrc\n*.db*\n",
            encoding="utf-8",
        )
        (root / "AGENTS.md").write_text("# Root\n", encoding="utf-8")
        (root / "work").mkdir()
        (root / "work/AGENTS.md").write_text("# Work\n", encoding="utf-8")
        (root / "work/tracked.md").write_text("# Tracked\n", encoding="utf-8")
        (root / ".agents/skills/checkpoint").mkdir(parents=True)
        (root / ".agents/skills/checkpoint/SKILL.md").write_text("---\nname: checkpoint\n---\n", encoding="utf-8")
        if init_git:
            _git(root, "init", "-q")
            _git(root, "add", ".gitignore", "AGENTS.md", "work/AGENTS.md", "work/tracked.md", ".agents/skills/checkpoint/SKILL.md")
            _git(root, "commit", "-q", "-m", "chore: init")

    def test_git_inventory_includes_uncommitted_literal_spaces_new_area_and_excludes_sensitive_and_nested(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            outside = base / "outside.md"
            outside.write_text("outside", encoding="utf-8")
            root = base / "repo"
            root.mkdir()
            self._create_mini_repo(root, init_git=True)

            # Uncommitted note, literal trailing-space note, and newly added area.
            (root / "work/uncommitted.md").write_text("# Draft\n", encoding="utf-8")
            (root / "work/space-end.md ").write_text("# Trailing space\n", encoding="utf-8")
            _git(root, "add", "work/space-end.md ")
            (root / "learning").mkdir()
            (root / "learning/AGENTS.md").write_text("# Learning\n", encoding="utf-8")
            (root / "learning/notes.md").write_text("# Notes\n", encoding="utf-8")

            # Force-tracked sensitive files (root .env AND nested work/secrets/fixture.md) must both be excluded!
            (root / ".env").write_text("DUMMY=1\n", encoding="utf-8")
            (root / "work/secrets").mkdir()
            (root / "work/secrets/fixture.md").write_text("secret", encoding="utf-8")
            _git(root, "add", "-f", ".env", "work/secrets/fixture.md")

            # Nested unrelated Git repo must be excluded.
            nested = root / "work/subproject"
            nested.mkdir(parents=True)
            (nested / "README.md").write_text("# Sub\n", encoding="utf-8")
            _git(nested, "init", "-q")

            # Escaping symlink must be excluded and flagged unsafe.
            (root / "work/escape.md").symlink_to(outside)

            inv = bc.discover_workspace_files(root)
            self.assertEqual(inv.source, "git")
            self.assertTrue(inv.complete)
            self.assertIn("work/tracked.md", inv.files)
            self.assertIn("work/uncommitted.md", inv.files)
            self.assertIn("work/space-end.md ", inv.files)
            self.assertIn("learning/AGENTS.md", inv.files)
            self.assertIn("learning/notes.md", inv.files)
            self.assertIn(".agents/skills/checkpoint/SKILL.md", inv.files)
            self.assertEqual(inv.areas, ["learning", "work"])
            self.assertNotIn(".env", inv.files)
            self.assertIn(".env", inv.excluded_sensitive)
            self.assertNotIn("work/secrets/fixture.md", inv.files)
            self.assertIn("work/secrets/fixture.md", inv.excluded_sensitive)
            self.assertNotIn("work/subproject/README.md", inv.files)
            self.assertIn("work/escape.md", inv.excluded_unsafe)

    def test_failed_git_inventory_never_falls_back_silently_to_filesystem(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "broken_git"
            root.mkdir()
            (root / "AGENTS.md").write_text("# Root\n", encoding="utf-8")
            (root / ".git").write_text("gitdir: /nonexistent/corrupt/path\n", encoding="utf-8")

            inv = bc.discover_workspace_files(root)
            self.assertEqual(inv.source, "git")
            self.assertFalse(inv.complete)
            self.assertEqual(inv.files, [])
            self.assertTrue(inv.errors)

    def test_non_git_filesystem_fallback_preserves_exclusions_and_detects_unreadable_gitignore_and_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            outside = base / "outside.md"
            outside.write_text("outside", encoding="utf-8")
            root = base / "nogit"
            root.mkdir()
            self._create_mini_repo(root, init_git=False)

            (root / "local").mkdir()
            (root / "local/cache.db").write_text("cache", encoding="utf-8")
            (root / "work/secrets").mkdir()
            (root / "work/secrets/fixture.md").write_text("secret", encoding="utf-8")
            (root / "learning/code/app").mkdir(parents=True)
            (root / "learning/code/app/README.md").write_text("overlay", encoding="utf-8")
            (root / ".agents/cache").mkdir(parents=True)
            (root / ".agents/cache/tmp.json").write_text("{}", encoding="utf-8")
            (root / "work/nested_repo/.git").mkdir(parents=True)
            (root / "work/nested_repo/doc.md").write_text("nested", encoding="utf-8")
            (root / "work/escape.md").symlink_to(outside)

            inv = bc.discover_workspace_files(root)
            self.assertEqual(inv.source, "filesystem")
            self.assertTrue(inv.complete)
            self.assertIn("work/tracked.md", inv.files)
            self.assertIn(".agents/skills/checkpoint/SKILL.md", inv.files)
            self.assertNotIn("local/cache.db", inv.files)
            self.assertNotIn("work/secrets/fixture.md", inv.files)
            self.assertNotIn("learning/code/app/README.md", inv.files)
            self.assertNotIn(".agents/cache/tmp.json", inv.files)
            self.assertNotIn("work/nested_repo/doc.md", inv.files)
            self.assertIn("work/nested_repo", inv.excluded_nested_repos)
            self.assertIn("work/escape.md", inv.excluded_unsafe)

            if os.geteuid() != 0:
                # Unreadable .gitignore marks discovery incomplete rather than silently empty.
                gi = root / ".gitignore"
                gi.chmod(0)
                try:
                    inv_gi = bc.discover_workspace_files(root)
                    self.assertFalse(inv_gi.complete)
                    self.assertTrue(any(".gitignore" in e for e in inv_gi.errors))
                finally:
                    gi.chmod(stat.S_IRUSR | stat.S_IWUSR)

                locked = root / "work/unreadable"
                locked.mkdir()
                (locked / "hidden.md").write_text("x", encoding="utf-8")
                locked.chmod(0)
                try:
                    inv2 = bc.discover_workspace_files(root)
                    self.assertFalse(inv2.complete)
                    self.assertTrue(inv2.errors)
                finally:
                    locked.chmod(stat.S_IRWXU)


class StateAndPolicyTests(unittest.TestCase):
    def test_workspace_identity_is_lazy_stable_independent_and_symlink_safe(self) -> None:
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2, tempfile.TemporaryDirectory() as td_ext:
            r1, r2, ext = Path(td1), Path(td2), Path(td_ext)
            self.assertEqual(bc.load_workspace(r1), (None, []))
            self.assertFalse((r1 / bc.WORKSPACE_REL_PATH).exists())

            id1, created1 = bc.ensure_workspace_identity(r1)
            self.assertTrue(created1)
            self.assertEqual(uuid.UUID(id1).version, 4)
            id1_again, created1_again = bc.ensure_workspace_identity(r1)
            self.assertFalse(created1_again)
            self.assertEqual(id1, id1_again)

            id2, created2 = bc.ensure_workspace_identity(r2)
            self.assertTrue(created2)
            self.assertNotEqual(id1, id2)

            # Symlinked `state/` or `local/` parent must be rejected before read/lock/write!
            r3 = ext / "symlink_state_repo"
            r3.mkdir()
            outside_state = ext / "outside_state"
            outside_state.mkdir()
            (r3 / "state").symlink_to(outside_state)
            _, ws_errs = bc.load_workspace(r3)
            self.assertTrue(ws_errs)
            _, cfg_errs = bc.load_config(r3)
            self.assertTrue(cfg_errs)
            with self.assertRaises(bc.PathSafetyError):
                bc.ensure_workspace_identity(r3)

            r4 = ext / "symlink_local_repo"
            r4.mkdir()
            outside_local = ext / "outside_local"
            outside_local.mkdir()
            (r4 / "local").symlink_to(outside_local)
            with self.assertRaises(bc.PathSafetyError):
                bc.ensure_workspace_identity(r4)

    def test_workspace_validation_rejects_non_v4_nil_and_machine_fields(self) -> None:
        _, errs_nil = bc.validate_workspace({"schema_version": 1, "workspace_id": "00000000-0000-0000-0000-000000000000"})
        self.assertTrue(errs_nil)
        v3_id = str(uuid.uuid3(uuid.NAMESPACE_DNS, "example.com"))
        _, errs_v3 = bc.validate_workspace({"schema_version": 1, "workspace_id": v3_id})
        self.assertTrue(errs_v3)
        _, errs_host = bc.validate_workspace(
            {"schema_version": 1, "workspace_id": str(uuid.uuid4()), "hostname": "laptop.local"}
        )
        self.assertTrue(any("hostname" in e for e in errs_host))

    def test_template_url_canonicalization_and_credential_redaction(self) -> None:
        for url in (
            "https://github.com/Eusono/SecondBrain",
            "https://github.com/Eusono/SecondBrain/",
            "https://github.com/Eusono/SecondBrain.git",
            "https://user:supersecret@github.com/Eusono/SecondBrain/",
            "git@github.com:Eusono/SecondBrain.git",
            "ssh://git@github.com/eusono/secondbrain/",
        ):
            self.assertTrue(bc.is_template_remote_url(url), msg=f"Should detect template URL: {url}")

        self.assertFalse(bc.is_template_remote_url("https://github.com/alice/my-private-brain.git"))
        redacted = bc.redact_remote_url("https://alice:mysecretpass@github.com/Eusono/SecondBrain/")
        self.assertNotIn("mysecretpass", redacted)
        self.assertNotIn("alice", redacted)
        self.assertEqual(redacted, "https://github.com/Eusono/SecondBrain/")

    def test_config_validation_rejects_unsafe_overrides_nested_secrets_and_malformed_types(self) -> None:
        self.assertEqual(bc.validate_config(bc.DEFAULT_CONFIG), [])

        bad_auto = copy.deepcopy(bc.DEFAULT_CONFIG)
        bad_auto["remote_policy"]["auto_remote_in_checkpoint"] = True
        self.assertTrue(any("auto_remote_in_checkpoint" in e for e in bc.validate_config(bad_auto)))

        bad_tpl = copy.deepcopy(bc.DEFAULT_CONFIG)
        bad_tpl["remote_policy"]["approval"] = "approved"
        bad_tpl["remote_policy"]["approved_remote_url"] = "https://github.com/Eusono/SecondBrain/"
        self.assertTrue(any("template" in e for e in bc.validate_config(bad_tpl)))

        # Nested secret field inside credential_references must be rejected.
        bad_nested_cred = copy.deepcopy(bc.DEFAULT_CONFIG)
        bad_nested_cred["credential_references"] = [{"service": "demo", "metadata": {"password": "raw"}}]
        errs_cred = bc.validate_config(bad_nested_cred)
        self.assertTrue(any("password" in e for e in errs_cred), msg=errs_cred)

        # Unhashable JSON values and huge ints must return clean errors, not TypeError/OverflowError.
        bad_types = copy.deepcopy(bc.DEFAULT_CONFIG)
        bad_types["retrieval"]["engine"] = []
        bad_types["retrieval"]["recency_mode"] = {}
        bad_types["retrieval"]["bm25_weights"]["title"] = 10**400
        bad_types["remote_policy"]["approval"] = {}
        errs_types = bc.validate_config(bad_types)
        self.assertGreaterEqual(len(errs_types), 4, msg=errs_types)

    def test_checkpoint_inclusion_policy_enforces_explicit_allowlist_and_rejects_nested_repo_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "work/projects").mkdir(parents=True)
            (root / "work/projects/p1.md").write_text("# P1\n", encoding="utf-8")
            (root / "work/subproject/.git").mkdir(parents=True)
            (root / "work/subproject/README.md").write_text("# Sub\n", encoding="utf-8")
            (root / "learning").mkdir()
            (root / "learning/note.md").write_text("# Note\n", encoding="utf-8")
            (root / "local").mkdir()
            (root / "local/brain-search.db").write_text("db", encoding="utf-8")
            (root / "unregistered").mkdir()
            (root / "unregistered/foo.md").write_text("x", encoding="utf-8")

            ok, _ = bc.evaluate_checkpoint_path(root, "work/projects/p1.md", bc.DEFAULT_CONFIG, ["work", "learning"])
            self.assertTrue(ok)
            ok2, _ = bc.evaluate_checkpoint_path(root, "learning/note.md", bc.DEFAULT_CONFIG, ["work", "learning"])
            self.assertTrue(ok2)
            ok3, _ = bc.evaluate_checkpoint_path(root, "dashboard/index.html", bc.DEFAULT_CONFIG, ["work"])
            self.assertTrue(ok3)

            for denied in (
                "local/brain-search.db",
                "work/code/repo/a.md",
                "learning/code/repo/a.md",
                "work/secrets/a.md",
                "work/subproject",
                "work/subproject/README.md",
                "state/example.key",
                "unregistered/foo.md",
            ):
                ok_d, _ = bc.evaluate_checkpoint_path(root, denied, bc.DEFAULT_CONFIG, ["work", "learning"])
                self.assertFalse(ok_d, msg=f"Should reject {denied}")

    def test_file_lock_blocks_competing_process(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_file = Path(td) / "local/locks/test.lock"
            env = os.environ.copy()
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            with bc.FileLock(lock_file, timeout_seconds=1.0):
                probe = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        (
                            f"import sys; sys.path.insert(0, {str(META_DIR)!r}); "
                            "import brain_common as bc; from pathlib import Path; "
                            f"bc.FileLock(Path({str(lock_file)!r}), timeout_seconds=0.15, poll_seconds=0.02).acquire()"
                        ),
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(probe.returncode, 0)
                self.assertIn("Timed out waiting for lock", probe.stderr)

            with bc.FileLock(lock_file, timeout_seconds=1.0):
                pass

    def test_wrapped_and_malformed_urls_and_literal_backslashes_and_fallback_negations(self) -> None:
        # Wrapped URL credential redaction & malformed bracket/port safety (no ValueError crash).
        wrapped = "git::https://alice:wrappedsecret99@github.com/Eusono/SecondBrain/"
        self.assertTrue(bc.is_template_remote_url(wrapped))
        self.assertNotIn("wrappedsecret99", bc.redact_remote_url(wrapped))
        self.assertTrue(bc.is_template_remote_url("git@github.com:Eusono/SecondBrain.git?x=1#frag"))
        self.assertFalse(bc.is_template_remote_url("https://[invalid/repo"))
        bad_port = "https://user:secretpass@github.com:notaport/Eusono/SecondBrain/"
        self.assertTrue(bc.is_template_remote_url(bad_port))
        self.assertNotIn("secretpass", bc.redact_remote_url(bad_port))

        # Literal POSIX backslash filename preserved in Git inventory.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "bs_repo"
            root.mkdir()
            (root / ".gitignore").write_text("!AGENTS.md\n!**/AGENTS.md\n", encoding="utf-8")
            (root / "work").mkdir()
            (root / "work/AGENTS.md").write_text("# Work\n", encoding="utf-8")
            (root / "work/has\\slash.md").write_text("# Backslash\n", encoding="utf-8")
            _git(root, "init", "-q")
            _git(root, "add", ".gitignore", "work/AGENTS.md", "work/has\\slash.md")
            _git(root, "commit", "-q", "-m", "chore: backslash")
            inv = bc.discover_workspace_files(root)
            self.assertTrue(inv.complete)
            self.assertIn("work/has\\slash.md", inv.files)

        # Fallback negation under `dir/**` keeps parent traversable for `!dir/keep.md`.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "neg_repo"
            root.mkdir()
            (root / ".gitignore").write_text("work/generated/**\n!work/generated/keep.md\n", encoding="utf-8")
            (root / "work/generated").mkdir(parents=True)
            (root / "work/AGENTS.md").write_text("# Work\n", encoding="utf-8")
            (root / "work/generated/drop.md").write_text("drop", encoding="utf-8")
            (root / "work/generated/keep.md").write_text("keep", encoding="utf-8")
            inv = bc.discover_workspace_files(root)
            self.assertTrue(inv.complete)
            self.assertIn("work/generated/keep.md", inv.files)
            self.assertNotIn("work/generated/drop.md", inv.files)

        # 5,000-digit integer in state/config.json returns schema error rather than crashing.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "state").mkdir()
            (root / "state/config.json").write_text('{"schema_version": ' + ("9" * 5000) + "}\n", encoding="utf-8")
            cfg, errs = bc.load_config(root)
            self.assertIsNone(cfg)
            self.assertTrue(errs)

    def test_scp_double_at_redaction_and_zero_dir_glob_and_ancestor_gitignore_exclusion(self) -> None:
        # Double-@ SCP authority must be redacted completely rather than leaking the second segment.
        double_at = "git::user@secretpass@github.com:Eusono/SecondBrain.git"
        self.assertTrue(bc.is_template_remote_url(double_at))
        redacted = bc.redact_remote_url(double_at)
        self.assertNotIn("secretpass", redacted)
        self.assertEqual(redacted, "<redacted remote URL>")

        # Non-Git fallback matches Git on `_meta/**/brain-health.py` (zero intermediate dirs)
        # and preserves ancestor directory exclusion even with unrelated `!**/AGENTS.md`.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "glob_repo"
            root.mkdir()
            (root / ".gitignore").write_text(
                "!**/AGENTS.md\n_meta/**/brain-health.py\n_meta/guides\n",
                encoding="utf-8",
            )
            (root / "_meta/guides").mkdir(parents=True)
            (root / "_meta/brain-health.py").write_text("# ignored by /**/\n", encoding="utf-8")
            (root / "_meta/guides/assistant-setup.md").write_text("# inside ignored dir\n", encoding="utf-8")
            (root / "work").mkdir()
            (root / "work/AGENTS.md").write_text("# Work\n", encoding="utf-8")

            inv = bc.discover_workspace_files(root)
            self.assertTrue(inv.complete)
            self.assertIn("work/AGENTS.md", inv.files)
            self.assertNotIn("_meta/brain-health.py", inv.files)
            self.assertNotIn("_meta/guides/assistant-setup.md", inv.files)

    def test_fts5_tokenizer_validation_and_shared_file_lock(self) -> None:
        for good in (
            "unicode61",
            "ascii",
            "porter unicode61",
            "unicode61 remove_diacritics 2",
            "unicode61 tokenchars '._-:/'",
            "porter unicode61 remove_diacritics 1 separators '_'",
        ):
            canon, err = bc.validate_fts5_tokenizer(good)
            self.assertIsNotNone(canon, msg=f"Should accept {good!r}: {err}")
            self.assertIsNone(err)

        for bad in (
            "",
            "unicode61; DROP TABLE meta;",
            'unicode61" OR 1=1',
            "unicode61 tokenchars 'a b'",
            "unicode61 tokenchars 'a;b'",
            "unknown_tok",
            "ascii remove_diacritics 1",
            "unicode61 remove_diacritics 9",
            "unicode61 remove_diacritics 1 remove_diacritics 2",
        ):
            canon, err = bc.validate_fts5_tokenizer(bad)
            self.assertIsNone(canon, msg=f"Should reject {bad!r}")
            self.assertIsNotNone(err)

        # Two shared FileLocks can coexist concurrently, while an exclusive lock blocks.
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "local/locks/shared.lock"
            with bc.FileLock(lp, timeout_seconds=1.0, shared=True):
                with bc.FileLock(lp, timeout_seconds=1.0, shared=True):
                    with self.assertRaises(bc.LockError):
                        bc.FileLock(lp, timeout_seconds=0.1, poll_seconds=0.02, shared=False).acquire()


    def test_runtime_capabilities_and_canonical_json_digest(self) -> None:
        caps = bc.collect_runtime_capabilities()
        self.assertEqual(caps["python"]["supported_min"], "3.11")
        self.assertEqual(caps["python"]["executable"], sys.executable)
        self.assertTrue(caps["python"]["ok"])
        self.assertIn("sqlite_version", caps["sqlite_fts5"])
        self.assertIn("fts5_available", caps["sqlite_fts5"])
        self.assertIn("posix_fcntl_available", caps["platform"])
        self.assertIn("dir_fd_supported", caps["platform"])
        d1 = bc.sha256_canonical_json({"b": 2, "a": 1})
        d2 = bc.sha256_canonical_json({"a": 1, "b": 2})
        self.assertEqual(d1, d2)
        self.assertEqual(len(d1), 64)

    def test_phase4b_nofollow_ancestor_and_dirfd_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            real_dir = base / "real_dir"
            real_dir.mkdir()
            real_file = real_dir / "note.jsonl"
            real_file.write_text("hello\n", encoding="utf-8")

            # Ancestor symlink MUST be rejected by open_regular_nofollow_path!
            sym_parent = base / "sym_parent"
            sym_parent.symlink_to(real_dir)
            with self.assertRaises(bc.PathSafetyError):
                bc.open_regular_nofollow_path(sym_parent / "note.jsonl")
            # Direct real file succeeds.
            fd, st = bc.open_regular_nofollow_path(real_file)
            os.close(fd)
            self.assertEqual(st.st_size, 6)

            # dir_fd atomic_write_within_root rejects symlink parent and concurrent modification!
            root = base / "ws"
            root.mkdir()
            outside = base / "outside"
            outside.mkdir()
            (root / "dashboard").symlink_to(outside)
            with self.assertRaises(bc.PathSafetyError):
                bc.atomic_write_within_root(root, "dashboard/index.html", b"<!doctype html>\n")
            self.assertFalse((outside / "index.html").exists())

            (root / "dashboard").unlink()
            bc.atomic_write_within_root(root, "dashboard/index.html", b"v1", allowed_existing_bytes=(None,))
            self.assertEqual((root / "dashboard/index.html").read_bytes(), b"v1")
            with self.assertRaises(bc.PathSafetyError):
                bc.atomic_write_within_root(root, "dashboard/index.html", b"v2", allowed_existing_bytes=(b"other",))
            self.assertEqual((root / "dashboard/index.html").read_bytes(), b"v1")

if __name__ == "__main__":
    unittest.main()
