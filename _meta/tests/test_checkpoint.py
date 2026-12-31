#!/usr/bin/env python3
"""Comprehensive tests for `_meta/brain-checkpoint.py` (Phase 3C).

Covers every required transaction, index safety, concurrency, hook/signing, and
fault-injection/recovery scenario using disposable Git repos and synthetic transcripts:
- Successful Commit K / Commit R (single batched Commit R for multiple sessions + observations)
- Knowledge commit failure (no session acknowledged, rolled-back new workspace.json)
- Crash between Commit K and Commit R + idempotent `--recover` (and prefix mutation refusal)
- Receipt publication failure (preserves Commit K, exact required pending message)
- Crash after commit publication before real-index reconciliation (Commit K AND Commit R)
- Genuine no-new-knowledge review (no empty Commit K)
- Unrelated staged & unstaged edits preserved byte-for-byte
- Ambiguous overlapping staged+unstaged edits & concurrent targeted modifications
- Actual multi-process concurrent checkpoint processes (`FileLock`)
- Noncooperating external Git client mutating `.git/index` or holding `.git/index.lock`
- Stale branch-tip CAS rejection
- Unsupported Git states (detached HEAD, merge, rebase, unmerged index, sparse-checkout, missing identity)
- Git hooks (`pre-commit`, `commit-msg`, `core.hooksPath`) and `commit.gpgSign` fail-closed policy
- Ordinary local checkpoint without OMP tracking (unavailable store and `--no-omp`)
- Zero remote operations (verified against local bare remote + pre-receive sentinel)
- Loss of recovery journal never falsely advances acknowledgement
"""

from __future__ import annotations

import ast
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

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
META_DIR = REPO_ROOT / "_meta"
if str(META_DIR) not in sys.path:
    sys.path.insert(0, str(META_DIR))

import brain_common as bc  # noqa: E402


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, META_DIR / filename)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sl = _load_module("test_ckpt_session_ledger", "session-ledger.py")
ckpt = _load_module("test_ckpt_brain_checkpoint", "brain-checkpoint.py")


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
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
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc


STARTER_FILES = (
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
    "_meta/brain_process_windows.py",
    "_meta/brain_search_windows.py",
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


def _create_repo(dst: Path) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    for rel in STARTER_FILES:
        src = REPO_ROOT / rel
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink() and os.name == "nt":
            target.write_bytes(os.readlink(src).encode("utf-8"))
        elif src.is_symlink():
            target.symlink_to(os.readlink(src))
        else:
            shutil.copy2(src, target)
    _git(dst, "init", "-q", "-b", "main")
    _git(dst, "config", "user.name", "Test User")
    _git(dst, "config", "user.email", "test@example.invalid")
    if os.name == "nt":
        _git(dst, "config", "core.symlinks", "false")
        _git(dst, "config", "core.autocrlf", "true")
    _git(dst, "add", "--", *STARTER_FILES)
    if os.name == "nt":
        for rel in STARTER_FILES:
            if Path(rel).name in ("CLAUDE.md", "GEMINI.md"):
                oid = _git(dst, "hash-object", "-w", "--no-filters", "--", rel).stdout.strip()
                _git(dst, "update-index", "--cacheinfo", "120000", oid, rel)
    _git(dst, "commit", "-q", "-m", "chore(test): synthetic starter snapshot")
    return dst.resolve()


def _bucket_dir(store: Path, workspace_root: Path) -> Path:
    root_real = workspace_root.resolve()
    home_real = Path.home().resolve()
    names = sl._candidate_bucket_names(workspace_root, root_real, home_real)
    bdir = store / names[0]
    bdir.mkdir(parents=True, exist_ok=True)
    return bdir


def _write_transcript(bucket: Path, name: str, sid: str, cwd: Path, messages: list[str]) -> Path:
    lines = [
        json.dumps({"type": "session", "version": 3, "id": sid, "timestamp": "2026-12-10T10:00:00Z", "cwd": str(cwd.resolve())})
    ]
    prev: str | None = None
    for idx, msg in enumerate(messages, start=1):
        mid = f"m{idx}"
        lines.append(json.dumps({"type": "message", "id": mid, "parentId": prev, "content": msg}))
        prev = mid
    fp = bucket / name
    fp.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    return fp


class CheckpointTransactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)
        self.repo = _create_repo(self.base / "brain")
        self.store = self.base / "omp_sessions"
        self.store.mkdir()
        self.bucket = _bucket_dir(self.store, self.repo)

    def tearDown(self) -> None:
        self._td.cleanup()

    @unittest.skipUnless(os.name == "nt", "requires native Windows junctions")
    def test_windows_checkpoint_rejects_unsafe_replacement(self) -> None:
        target = self.repo / "work" / "snapshot.md"
        target.write_bytes(b"existing\r\n")
        with self.assertRaisesRegex(bc.PathSafetyError, "Concurrent modification"):
            bc.atomic_write_within_root(self.repo, "work/snapshot.md", b"new\n",
                                        allowed_existing_bytes=(b"existing\n",))
        self.assertEqual(target.read_bytes(), b"existing\r\n")

        outside = self.base / "outside"
        outside.mkdir()
        junction = self.repo / "work" / "junction"
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
                       check=True, capture_output=True)
        with self.assertRaisesRegex(bc.PathSafetyError, "Reparse point"):
            bc.atomic_write_within_root(self.repo, "work/junction/file.md", b"new\n")
        self.assertFalse((outside / "file.md").exists())

    def test_successful_two_commit_batch_frozen_boundary_and_unrelated_work_protection(self) -> None:
        sid1 = "01b00001-1111-4000-8000-000000000001"
        sid2 = "01b00001-2222-4000-8000-000000000002"
        sid3 = "01b00001-3333-4000-8000-000000000003"
        f1 = _write_transcript(self.bucket, "s1.jsonl", sid1, self.repo, ["decision 1"])
        _write_transcript(self.bucket, "s2.jsonl", sid2, self.repo, ["decision 2"])
        _write_transcript(self.bucket, "s3.jsonl", sid3, self.repo, ["unreviewed session 3"])

        # Freeze boundary of s1 BEFORE closing activity is appended!
        f1_frozen_bytes = f1.read_bytes()
        f1_frozen_spec = f"{sid1}:{len(f1_frozen_bytes)}:{bc.sha256_bytes(f1_frozen_bytes)}"
        closing_msg = (json.dumps({"type": "message", "id": "m2", "parentId": "m1", "content": "closing msg"}) + "\n").encode("utf-8")
        f1.write_bytes(f1_frozen_bytes + closing_msg)

        # Create unrelated staged, unrelated unstaged, and unrelated untracked files!
        (self.repo / "work/unrelated_staged.md").write_text("# Staged v1\n", encoding="utf-8")
        _git(self.repo, "add", "work/unrelated_staged.md")
        staged_oid_before = _git(self.repo, "rev-parse", ":work/unrelated_staged.md").stdout.strip()
        (self.repo / "work/unrelated_staged.md").write_text("# Worktree v2\n", encoding="utf-8")

        (self.repo / "work/unrelated_unstaged.md").write_text("# Untouched unstaged\n", encoding="utf-8")
        (self.repo / "work/target_note.md").write_text("# Target Knowledge\n\nStatus: active\n", encoding="utf-8")

        # Dry-run must leave workspace uninitialized and zero commits added!
        head_before = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        dry = ckpt.run_checkpoint(
            self.repo,
            paths=["work/target_note.md"],
            message="docs(checkpoint): save target note",
            review_sessions=[sid2],
            review_boundaries=[f1_frozen_spec],
            dry_run=True,
            omp_sessions_dir=self.store,
            env={},
        )
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["status"], "dry_run")
        self.assertFalse((self.repo / bc.WORKSPACE_REL_PATH).exists())
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), head_before)

        # Execute real Commit K -> Revalidate -> Commit R!
        res = ckpt.run_checkpoint(
            self.repo,
            paths=["work/target_note.md"],
            message="docs(checkpoint): save target note",
            review_sessions=[sid2],
            review_boundaries=[f1_frozen_spec],
            omp_sessions_dir=self.store,
            env={},
        )
        self.assertTrue(res["ok"], msg=res)
        self.assertIsNotNone(res["commit_k"])
        self.assertIsNotNone(res["commit_r"])
        self.assertIsNotNone(res["commit_d"], msg=res)
        self.assertEqual(res["remote_operations"], 0)
        self.assertEqual(res["dashboard_status"], "committed")
        self.assertTrue((self.repo / bc.DASHBOARD_REL_PATH).is_file())

        # Exactly 3 new commits (Commit K + ONE batched Commit R + conditional Commit D)!
        rev_count = int(_git(self.repo, "rev-list", "--count", f"{head_before}..HEAD").stdout.strip())
        self.assertEqual(rev_count, 3)
        d_files = _git(self.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", res["commit_d"]).stdout.splitlines()
        self.assertEqual(d_files, [bc.DASHBOARD_REL_PATH])
        self.assertEqual(len(res["recorded_receipts"]), 2)
        self.assertGreaterEqual(len(res["recorded_observations"]), 1)

        # Unrelated staged & unstaged changes MUST remain 100% intact!
        staged_oid_after = _git(self.repo, "rev-parse", ":work/unrelated_staged.md").stdout.strip()
        self.assertEqual(staged_oid_after, staged_oid_before)
        self.assertEqual((self.repo / "work/unrelated_staged.md").read_text(encoding="utf-8"), "# Worktree v2\n")
        self.assertEqual((self.repo / "work/unrelated_unstaged.md").read_text(encoding="utf-8"), "# Untouched unstaged\n")
        k_files = _git(self.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", res["commit_k"]).stdout.splitlines()
        self.assertNotIn("work/unrelated_staged.md", k_files)
        self.assertIn("work/target_note.md", k_files)
        self.assertIn(bc.WORKSPACE_REL_PATH, k_files)

        # Verify frozen boundary was NOT advanced to closing_msg EOF for s1, while s2 is fully verified!
        led = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        by_sid = {s["session_id"]: s for s in led["sessions"]}
        self.assertEqual(by_sid[sid1]["status"], "new_unreviewed_tail")
        self.assertEqual(by_sid[sid1]["effective_boundary"]["byte_offset"], len(f1_frozen_bytes))
        self.assertEqual(by_sid[sid1]["unreviewed_tail_bytes"], len(closing_msg))
        self.assertEqual(by_sid[sid2]["status"], "reviewed_verified")
        self.assertEqual(by_sid[sid3]["status"], "pending_source_available")

    def test_knowledge_commit_failure_acknowledges_nothing(self) -> None:
        sid = "01b00002-1111-4000-8000-000000000001"
        _write_transcript(self.bucket, "s1.jsonl", sid, self.repo, ["note"])
        # Broken link causes blocking health failure before Commit K!
        (self.repo / "work/bad.md").write_text("# Bad\n[[work/does-not-exist.md]]\n", encoding="utf-8")
        head_before = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

        with self.assertRaises(ckpt.CheckpointError):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/bad.md"],
                message="docs(checkpoint): bad link",
                review_sessions=[sid],
                omp_sessions_dir=self.store,
                env={},
            )
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), head_before)
        led = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(led["sessions"][0]["status"], "pending_source_available")

    def test_crash_between_k_and_r_and_idempotent_recovery_and_journal_loss(self) -> None:
        sid = "01b00003-1111-4000-8000-000000000001"
        fp = _write_transcript(self.bucket, "s1.jsonl", sid, self.repo, ["important decision"])
        (self.repo / "work/saved.md").write_text("# Saved\n", encoding="utf-8")

        def crash_between(stage: str) -> None:
            if stage == "after_k_reconcile_before_r":
                raise ckpt.FaultInjectedCrash("simulated crash between K and R")

        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/saved.md"],
                message="docs(checkpoint): saved decision",
                review_sessions=[sid],
                omp_sessions_dir=self.store,
                env={},
                fault_injector=crash_between,
            )

        # Commit K succeeded, Commit R did NOT -> session is NOT acknowledged yet!
        led_mid = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(led_mid["sessions"][0]["status"], "pending_source_available")
        st_mid = ckpt.inspect_checkpoint_status(self.repo)
        self.assertTrue(st_mid["recovery_required"])

        # Starting a new checkpoint while journal exists MUST refuse!
        with self.assertRaises(ckpt.CheckpointError):
            ckpt.run_checkpoint(self.repo, no_omp=True, paths=["work/saved.md"], omp_sessions_dir=self.store, env={})

        # Recover completes Commit R cleanly!
        rec1 = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec1["ok"], msg=rec1)
        self.assertEqual(rec1["status"], "recovered")
        head_after_rec1 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        led_done = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(led_done["sessions"][0]["status"], "reviewed_verified")

        # Second --recover is strictly idempotent (zero new commits)!
        rec2 = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec2["ok"])
        self.assertEqual(rec2["status"], "clean_no_pending_recovery")
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), head_after_rec1)

        # Now test: crash between K and R + LOSS of journal never falsely acknowledges!
        sid2 = "01b00003-2222-4000-8000-000000000002"
        _write_transcript(self.bucket, "s2.jsonl", sid2, self.repo, ["second session"])
        (self.repo / "work/saved2.md").write_text("# Saved 2\n", encoding="utf-8")
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/saved2.md"],
                message="docs(checkpoint): saved 2",
                review_sessions=[sid2],
                omp_sessions_dir=self.store,
                env={},
                fault_injector=crash_between,
            )
        # Wipe recovery journals!
        shutil.rmtree(self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR)
        led_lost = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        by_sid = {s["session_id"]: s for s in led_lost["sessions"]}
        self.assertEqual(by_sid[sid2]["status"], "pending_source_available")
        self.assertTrue(fp.exists())

    def test_prefix_mutation_between_k_and_r_stops_acknowledgement_and_preserves_k(self) -> None:
        sid = "01b00004-1111-4000-8000-000000000001"
        fp = _write_transcript(self.bucket, "s1.jsonl", sid, self.repo, ["original message 1234"])
        (self.repo / "work/k_preserved.md").write_text("# Kept\n", encoding="utf-8")

        def mutate_prefix_mid_tx(stage: str) -> None:
            if stage == "after_k_reconcile_before_r":
                raw = fp.read_bytes().replace(b"original message 1234", b"tampered message 9999")
                fp.write_bytes(raw)

        res = ckpt.run_checkpoint(
            self.repo,
            paths=["work/k_preserved.md"],
            message="docs(checkpoint): preserve K despite prefix tamper",
            review_sessions=[sid],
            omp_sessions_dir=self.store,
            env={},
            fault_injector=mutate_prefix_mid_tx,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["message"], ckpt.KNOWLEDGE_SAVED_ACK_PENDING_MSG)
        self.assertIsNotNone(res["commit_k"])
        self.assertIsNone(res["commit_r"])
        # Commit K IS persisted on branch, while session remains unacknowledged!
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), res["commit_k"])
        led = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(led["sessions"][0]["status"], "pending_source_available")

    def test_receipt_publication_failure_and_crash_before_real_index_reconciliation(self) -> None:
        # 1. Receipt publication failure (CAS mismatch right before Commit R publish).
        sid = "01b00005-1111-4000-8000-000000000001"
        _write_transcript(self.bucket, "s1.jsonl", sid, self.repo, ["note 1"])
        (self.repo / "work/k1.md").write_text("# K1\n", encoding="utf-8")

        def race_before_r_pub(stage: str) -> None:
            if stage == "before_r_publish":
                (self.repo / "work/racer.md").write_text("# External\n", encoding="utf-8")
                _git(self.repo, "add", "work/racer.md")
                _git(self.repo, "commit", "-q", "-m", "chore(test): external commit before R")

        res_r_fail = ckpt.run_checkpoint(
            self.repo,
            paths=["work/k1.md"],
            message="docs(checkpoint): k1",
            review_sessions=[sid],
            omp_sessions_dir=self.store,
            env={},
            fault_injector=race_before_r_pub,
        )
        self.assertFalse(res_r_fail["ok"])
        self.assertEqual(res_r_fail["message"], ckpt.KNOWLEDGE_SAVED_ACK_PENDING_MSG)
        self.assertIsNotNone(res_r_fail["commit_k"])
        self.assertIsNone(res_r_fail["commit_r"])
        # Clean up journal from test 1 before testing crash-before-reconcile on fresh repo.

        # 2. Crash AFTER Commit K publish, BEFORE K real-index reconcile -> --recover fixes index AND finishes R!
        repo2 = _create_repo(self.base / "brain2")
        b2 = _bucket_dir(self.store, repo2)
        sid2 = "01b00005-2222-4000-8000-000000000002"
        _write_transcript(b2, "s2.jsonl", sid2, repo2, ["note 2"])
        (repo2 / "work/unrelated.md").write_text("# Unrelated staged\n", encoding="utf-8")
        _git(repo2, "add", "work/unrelated.md")
        unrel_oid = _git(repo2, "rev-parse", ":work/unrelated.md").stdout.strip()
        (repo2 / "work/k2.md").write_text("# K2\n", encoding="utf-8")

        def crash_before_k_rec(stage: str) -> None:
            if stage == "after_k_publish_before_k_reconcile":
                raise ckpt.FaultInjectedCrash("crash before K index reconcile")

        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                repo2,
                paths=["work/k2.md"],
                message="docs(checkpoint): k2",
                review_sessions=[sid2],
                omp_sessions_dir=self.store,
                env={},
                fault_injector=crash_before_k_rec,
            )

        rec_k = ckpt.recover_checkpoint(repo2, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_k["ok"], msg=rec_k)
        self.assertEqual(_git(repo2, "rev-parse", ":work/unrelated.md").stdout.strip(), unrel_oid)
        self.assertEqual(sl.evaluate_ledger_status(repo2, omp_sessions_dir=self.store, env={})["sessions"][0]["status"], "reviewed_verified")

        # 3. Crash AFTER Commit R publish, BEFORE R real-index reconcile -> --recover reconciles index without duplicating R!
        sid3 = "01b00005-3333-4000-8000-000000000003"
        _write_transcript(b2, "s3.jsonl", sid3, repo2, ["note 3"])
        (repo2 / "work/k3.md").write_text("# K3\n", encoding="utf-8")

        def crash_before_r_rec(stage: str) -> None:
            if stage == "after_r_publish_before_r_reconcile":
                raise ckpt.FaultInjectedCrash("crash before R index reconcile")

        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                repo2,
                paths=["work/k3.md"],
                message="docs(checkpoint): k3",
                review_sessions=[sid3],
                omp_sessions_dir=self.store,
                env={},
                fault_injector=crash_before_r_rec,
            )
        head_r_published = _git(repo2, "rev-parse", "HEAD").stdout.strip()
        rec_r = ckpt.recover_checkpoint(repo2, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_r["ok"], msg=rec_r)
        self.assertEqual(_git(repo2, "rev-parse", "HEAD").stdout.strip(), head_r_published)
        self.assertEqual(_git(repo2, "rev-parse", ":work/unrelated.md").stdout.strip(), unrel_oid)
        self.assertFalse(ckpt.inspect_checkpoint_status(repo2)["recovery_required"])

    def test_no_new_knowledge_review_and_ordinary_checkpoint_without_omp(self) -> None:
        # 1. Ordinary local checkpoint when OMP store is unavailable (and via --no-omp)!
        (self.repo / "work/plain.md").write_text("# Plain note\n", encoding="utf-8")
        res_no_store = ckpt.run_checkpoint(
            self.repo,
            paths=["work/plain.md"],
            message="docs(checkpoint): plain note without omp",
            omp_sessions_dir=self.base / "missing_omp_store",
            env={},
        )
        self.assertTrue(res_no_store["ok"], msg=res_no_store)
        self.assertIsNotNone(res_no_store["commit_k"])
        self.assertIsNone(res_no_store["commit_r"])
        self.assertIn("unavailable", res_no_store["omp_tracking_status"])

        # 2. Genuine no-new-knowledge review -> creates ONLY Commit R, NO empty Commit K!
        sid = "01b00006-1111-4000-8000-000000000001"
        _write_transcript(self.bucket, "s1.jsonl", sid, self.repo, ["read-only chat"])
        head_before = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        res_nnk = ckpt.run_checkpoint(
            self.repo,
            review_sessions=[sid],
            no_new_knowledge=True,
            omp_sessions_dir=self.store,
            env={},
        )
        self.assertTrue(res_nnk["ok"], msg=res_nnk)
        self.assertIsNone(res_nnk["commit_k"])
        self.assertEqual(res_nnk["knowledge_commit"], head_before)
        self.assertIsNotNone(res_nnk["commit_r"])
        self.assertIsNotNone(res_nnk["commit_d"])
        self.assertEqual(res_nnk["dashboard_status"], "committed")
        self.assertEqual(int(_git(self.repo, "rev-list", "--count", f"{head_before}..HEAD").stdout.strip()), 2)
        led = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(led["sessions"][0]["status"], "reviewed_verified")

    def test_overlapping_edits_concurrent_target_edits_noncooperating_git_and_stale_tip(self) -> None:
        # 1. Ambiguous overlapping staged + unstaged edit on target -> REFUSED!
        (self.repo / "work/overlap.md").write_text("# Staged v1\n", encoding="utf-8")
        _git(self.repo, "add", "work/overlap.md")
        (self.repo / "work/overlap.md").write_text("# Unstaged v2\n", encoding="utf-8")
        with self.assertRaises(ckpt.CheckpointError) as ctx_ov:
            ckpt.run_checkpoint(self.repo, paths=["work/overlap.md"], no_omp=True)
        self.assertIn("Ambiguous overlapping", str(ctx_ov.exception))
        _git(self.repo, "reset", "-q", "HEAD", "--", "work/overlap.md")
        (self.repo / "work/overlap.md").unlink()

        # 2. Noncooperating Git client mutates .git/index right before K reconciliation ->
        #    reconciliation REFUSES to overwrite .git/index, preserving external staged file!
        sid = "01b00007-1111-4000-8000-000000000001"
        _write_transcript(self.bucket, "s1.jsonl", sid, self.repo, ["test"])
        (self.repo / "work/target_a.md").write_text("# Target A\n", encoding="utf-8")

        def external_git_mutates_index(stage: str) -> None:
            if stage == "after_k_publish_before_k_reconcile":
                (self.repo / "work/external_staged.md").write_text("# External Staged\n", encoding="utf-8")
                _git(self.repo, "add", "work/external_staged.md")

        res_ext = ckpt.run_checkpoint(
            self.repo,
            paths=["work/target_a.md"],
            message="docs(checkpoint): target A",
            review_sessions=[sid],
            omp_sessions_dir=self.store,
            env={},
            fault_injector=external_git_mutates_index,
        )
        self.assertFalse(res_ext["ok"])
        self.assertEqual(res_ext["status"], "k_published_index_reconcile_pending")
        self.assertTrue(res_ext["recovery_required"])
        # External client's staged file MUST STILL BE IN .git/index!
        staged_now = _git(self.repo, "diff", "--cached", "--name-only").stdout.splitlines()
        self.assertIn("work/external_staged.md", staged_now)

        # 3. Stale branch-tip rejection on fresh repo!
        repo_stale = _create_repo(self.base / "repo_stale")
        (repo_stale / "work/s.md").write_text("# S\n", encoding="utf-8")

        def advance_branch_externally(stage: str) -> None:
            if stage == "before_k_publish":
                (repo_stale / "work/other_branch_tip.md").write_text("# Other\n", encoding="utf-8")
                _git(repo_stale, "add", "work/other_branch_tip.md")
                _git(repo_stale, "commit", "-q", "-m", "chore(test): move branch tip")

        with self.assertRaises(ckpt.CheckpointError) as ctx_stale:
            ckpt.run_checkpoint(
                repo_stale,
                paths=["work/s.md"],
                message="docs(checkpoint): stale",
                no_omp=True,
                fault_injector=advance_branch_externally,
            )
        self.assertIn("moved concurrently", str(ctx_stale.exception))

        # 4. Active .git/index.lock held by another Git client -> refused cleanly without removing lock!
        idx_lock = repo_stale / ".git/index.lock"
        idx_lock.write_text("held", encoding="utf-8")
        try:
            with self.assertRaises(ckpt.CheckpointError) as ctx_lk:
                ckpt.run_checkpoint(repo_stale, paths=["work/s.md"], no_omp=True)
            self.assertIn("index.lock", str(ctx_lk.exception))
            self.assertTrue(idx_lock.exists())
        finally:
            idx_lock.unlink(missing_ok=True)

    def test_multiprocess_concurrent_checkpoint_serialization(self) -> None:
        (self.repo / "work/p1.md").write_text("# P1\n", encoding="utf-8")
        (self.repo / "work/p2.md").write_text("# P2\n", encoding="utf-8")
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        script = str(META_DIR / "brain-checkpoint.py")

        p1 = subprocess.Popen(
            [sys.executable, "-B", script, "--root", str(self.repo), "--no-omp", "--path", "work/p1.md", "-m", "docs(checkpoint): p1", "--json"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        p2 = subprocess.Popen(
            [sys.executable, "-B", script, "--root", str(self.repo), "--no-omp", "--path", "work/p2.md", "-m", "docs(checkpoint): p2", "--json"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        out1, err1 = p1.communicate(timeout=30)
        out2, err2 = p2.communicate(timeout=30)
        self.assertEqual(p1.returncode, 0, msg=f"p1 failed: {out1} {err1}")
        self.assertEqual(p2.returncode, 0, msg=f"p2 failed: {out2} {err2}")
        # Both serialized cleanly under checkpoint.lock and BOTH files exist in HEAD!
        tree_files = _git(self.repo, "ls-tree", "-r", "--name-only", "HEAD").stdout.splitlines()
        self.assertIn("work/p1.md", tree_files)
        self.assertIn("work/p2.md", tree_files)
        self.assertFalse(ckpt.inspect_checkpoint_status(self.repo)["recovery_required"])

    def test_unsupported_git_states_hooks_signing_and_zero_remote_ops(self) -> None:
        (self.repo / "work/note.md").write_text("# Note\n", encoding="utf-8")

        # 1. Detached HEAD refused.
        head_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "checkout", "-q", "--detach", head_oid)
        with self.assertRaises(ckpt.CheckpointError):
            ckpt.run_checkpoint(self.repo, paths=["work/note.md"], no_omp=True)
        _git(self.repo, "checkout", "-q", "main")

        # 2. Merge in progress refused.
        (self.repo / ".git/MERGE_HEAD").write_text(head_oid + "\n", encoding="utf-8")
        try:
            with self.assertRaises(ckpt.CheckpointError):
                ckpt.run_checkpoint(self.repo, paths=["work/note.md"], no_omp=True)
        finally:
            (self.repo / ".git/MERGE_HEAD").unlink()

        # 3. Sparse-checkout refused.
        _git(self.repo, "config", "core.sparseCheckout", "true")
        try:
            with self.assertRaises(ckpt.CheckpointError):
                ckpt.run_checkpoint(self.repo, paths=["work/note.md"], no_omp=True)
        finally:
            _git(self.repo, "config", "core.sparseCheckout", "false")

        # 4. Git hooks respected (custom core.hooksPath pre-commit rejection + commit-msg acceptance).
        hooks_dir = self.base / "custom_hooks"
        hooks_dir.mkdir()
        pre_hook = hooks_dir / "pre-commit"
        pre_hook.write_text("#!/bin/sh\necho 'hook blocked' >&2\nexit 1\n", encoding="utf-8")
        pre_hook.chmod(0o755)
        _git(self.repo, "config", "core.hooksPath", str(hooks_dir))
        with self.assertRaises(ckpt.CheckpointError) as ctx_hk:
            ckpt.run_checkpoint(self.repo, paths=["work/note.md"], message="docs(checkpoint): blocked", no_omp=True)
        self.assertIn("pre-commit hook rejected", str(ctx_hk.exception))
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), head_oid)

        # Allow pre-commit, add commit-msg hook appending a verified marker!
        pre_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        cmsg_hook = hooks_dir / "commit-msg"
        cmsg_hook.write_text("#!/bin/sh\necho ' [hook-checked]' >> \"$1\"\n", encoding="utf-8")
        cmsg_hook.chmod(0o755)

        # 5. commit.gpgSign=true with failing gpg.program MUST FAIL CLOSED (never fall back unsigned!).
        _git(self.repo, "config", "commit.gpgSign", "true")
        _git(self.repo, "config", "gpg.program", "/nonexistent/gpg-binary")
        try:
            with self.assertRaises(ckpt.CheckpointError) as ctx_gpg:
                ckpt.run_checkpoint(self.repo, paths=["work/note.md"], message="docs(checkpoint): sign fail", no_omp=True)
            self.assertIn("commit.gpgSign=true", str(ctx_gpg.exception))
            self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), head_oid)
        finally:
            _git(self.repo, "config", "commit.gpgSign", "false")
            _git(self.repo, "config", "--unset", "gpg.program")

        # 6. Zero remote operations: attach bare remote with push-detecting sentinel!
        bare = self.base / "remote.git"
        _git(self.base, "init", "--bare", "-q", str(bare))
        sentinel = self.base / "REMOTE_PUSH_OCCURRED"
        pre_recv = bare / "hooks/pre-receive"
        pre_recv.write_text(f"#!/bin/sh\ntouch '{sentinel}'\nexit 1\n", encoding="utf-8")
        pre_recv.chmod(0o755)
        _git(self.repo, "remote", "add", "private_origin", str(bare))

        res_ok = ckpt.run_checkpoint(self.repo, paths=["work/note.md"], message="docs(checkpoint): ok", no_omp=True)
        self.assertTrue(res_ok["ok"], msg=res_ok)
        self.assertIn("[hook-checked]", _git(self.repo, "log", "-1", "--format=%B").stdout)
        self.assertFalse(sentinel.exists())
        self.assertEqual(_git(bare, "for-each-ref").stdout.strip(), "")

        # Static verification that neither Phase 3C tool invokes git remote transfer subcommands.
        for tool_name in ("session-ledger.py", "brain-checkpoint.py"):
            tree = ast.parse((META_DIR / tool_name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotIn(node.value, ("push", "pull", "fetch", "ls-remote"), msg=f"{tool_name}: {node.value}")


    def test_pass1_review_hardening_regressions(self) -> None:
        # 1. Inherited GIT_INDEX_FILE must be refused before publishing (B3).
        (self.repo / "work/env_test.md").write_text("# Env\n", encoding="utf-8")
        old_idx_env = os.environ.get("GIT_INDEX_FILE")
        os.environ["GIT_INDEX_FILE"] = str(self.base / "alt.index")
        try:
            with self.assertRaises(ckpt.CheckpointError) as ctx_env:
                ckpt.run_checkpoint(self.repo, paths=["work/env_test.md"], no_omp=True)
            self.assertIn("GIT_INDEX_FILE", str(ctx_env.exception))
        finally:
            if old_idx_env is None:
                os.environ.pop("GIT_INDEX_FILE", None)
            else:
                os.environ["GIT_INDEX_FILE"] = old_idx_env
        (self.repo / "work/env_test.md").unlink()

        # 2. Pre-existing untracked state/workspace.json (from init-workspace) MUST be committed automatically (B5).
        ws_id, created = bc.ensure_workspace_identity(self.repo)
        self.assertTrue(created)
        sid_ws = "01b00020-wsid-4000-8000-000000000001"
        _write_transcript(self.bucket, "ws.jsonl", sid_ws, self.repo, ["init workspace test"])
        (self.repo / "work/ws_note.md").write_text("# WS Note\n", encoding="utf-8")
        res_ws = ckpt.run_checkpoint(
            self.repo,
            paths=["work/ws_note.md"],
            message="docs(checkpoint): commit pre-initialized workspace",
            review_sessions=[sid_ws],
            omp_sessions_dir=self.store,
            env={},
        )
        self.assertTrue(res_ws["ok"], msg=res_ws)
        clone_check = self.base / "clone_ws_check"
        _git(self.base, "clone", "-q", str(self.repo), str(clone_check))
        self.assertTrue((clone_check / bc.WORKSPACE_REL_PATH).is_file())
        led_clone = sl.evaluate_ledger_status(clone_check, omp_sessions_dir=self.base / "missing", env={})
        self.assertEqual(led_clone["workspace_id"], ws_id)
        self.assertEqual(led_clone["workspace_conflicts"], [])

        # 3. Link pointing only to an unrelated untracked worktree file MUST be blocked in Commit K (B10).
        (self.repo / "work/untracked_target.md").write_text("# Untracked\n", encoding="utf-8")
        (self.repo / "work/linker.md").write_text("# Linker\nSee [[work/untracked_target.md]].\n", encoding="utf-8")
        with self.assertRaises(ckpt.CheckpointError) as ctx_lnk:
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/linker.md"],
                message="docs(checkpoint): broken candidate link",
                no_omp=True,
            )
        self.assertIn("link_integrity", str(ctx_lnk.exception))
        (self.repo / "work/untracked_target.md").unlink()
        (self.repo / "work/linker.md").unlink()

        # 4. Switching HEAD branch right before publication MUST abort CAS without advancing old branch (B4).
        head_before_sw = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        (self.repo / "work/sw.md").write_text("# Switch test\n", encoding="utf-8")

        def switch_head_mid_tx(stage: str) -> None:
            if stage == "before_k_publish":
                _git(self.repo, "checkout", "-q", "-b", "other_branch")

        with self.assertRaises(ckpt.CheckpointError):
            ckpt.run_checkpoint(
                self.repo, paths=["work/sw.md"], message="docs(checkpoint): sw", no_omp=True, fault_injector=switch_head_mid_tx
            )
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/main").stdout.strip(), head_before_sw)
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/other_branch").stdout.strip(), head_before_sw)
        _git(self.repo, "checkout", "-q", "main")
        (self.repo / "work/sw.md").unlink()

        # 5. Conflicting pre-staged bytes at a generated Commit R receipt path MUST be refused (B1).
        sid_ov = "01b00020-rcov-4000-8000-000000000002"
        f_ov = _write_transcript(self.bucket, "ov.jsonl", sid_ov, self.repo, ["overlap receipt"])
        ov_bytes = f_ov.read_bytes()
        obj_fmt, _ = bc.git_object_format(self.repo)
        assert obj_fmt is not None
        head_ov = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _, expected_dig, expected_raw = sl.build_receipt_payload(
            workspace_id=ws_id, source_namespace="omp", session_id=sid_ov, previous_receipt_sha256=None,
            previous_boundary=None, reviewed_boundary=sl.PrefixBoundary(len(ov_bytes), bc.sha256_bytes(ov_bytes)),
            knowledge_commit=head_ov, git_object_format=obj_fmt, review_outcome="no_new_knowledge",
        )
        rec_rel = f"{bc.SESSION_REVIEWS_REL_DIR}/{expected_dig}.json"
        (self.repo / rec_rel).write_bytes(b'{"owner":"staged_different"}\n')
        _git(self.repo, "add", "--", rec_rel)
        staged_bad_oid = _git(self.repo, "rev-parse", f":{rec_rel}").stdout.strip()
        (self.repo / rec_rel).write_bytes(expected_raw)
        res_ov = ckpt.run_checkpoint(
            self.repo, review_sessions=[sid_ov], no_new_knowledge=True, omp_sessions_dir=self.store, env={}
        )
        self.assertFalse(res_ov["ok"])
        self.assertIn("Conflicting pre-staged bytes", res_ov["detail"])
        self.assertEqual(_git(self.repo, "rev-parse", f":{rec_rel}").stdout.strip(), staged_bad_oid)
        _git(self.repo, "reset", "-q", "HEAD", "--", rec_rel)
        (self.repo / rec_rel).unlink()
        ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})

        # 6. Pre-commit hook mutating transcript during Commit R MUST stop Commit R publication (B6),
        #    AND post-commit hook MUST fire for BOTH Commit K and Commit R on success (Adv-1)!
        sid_hk = "01b00020-hook-4000-8000-000000000003"
        f_hk = _write_transcript(self.bucket, "hk.jsonl", sid_hk, self.repo, ["original hook bytes 1111"])
        hooks_dir = self.base / "p1_hooks"
        hooks_dir.mkdir()
        post_log = self.base / "post_commit.log"
        post_hk = hooks_dir / "post-commit"
        post_hk.write_text(f"#!/bin/sh\ngit rev-parse HEAD >> '{post_log}'\n", encoding="utf-8")
        post_hk.chmod(0o755)
        pre_hk = hooks_dir / "pre-commit"
        # On Commit R (when session-reviews appears in cached diff), mutate transcript!
        pre_hk.write_text(
            f"#!/bin/sh\nif git diff --cached --name-only | grep -q 'session-reviews/'; then\n"
            f"  '{sys.executable}' -c \"from pathlib import Path; p=Path('{f_hk}'); p.write_bytes(p.read_bytes().replace(b'1111', b'9999'))\"\n"
            f"fi\n",
            encoding="utf-8",
        )
        pre_hk.chmod(0o755)
        _git(self.repo, "config", "core.hooksPath", str(hooks_dir))
        (self.repo / "work/hk_k.md").write_text("# HK K\n", encoding="utf-8")
        res_hk = ckpt.run_checkpoint(
            self.repo,
            paths=["work/hk_k.md"],
            message="docs(checkpoint): hk k",
            review_sessions=[sid_hk],
            omp_sessions_dir=self.store,
            env={},
        )
        self.assertFalse(res_hk["ok"])
        self.assertIsNotNone(res_hk["commit_k"])
        self.assertIsNone(res_hk["commit_r"])
        self.assertEqual(res_hk["message"], ckpt.KNOWLEDGE_SAVED_ACK_PENDING_MSG)

        # Disable mutating pre-commit, run clean K+R checkpoint -> post-commit MUST fire for BOTH K and R!
        pre_hk.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        post_log.unlink(missing_ok=True)
        (self.repo / "work/hk_k2.md").write_text("# HK K2\n", encoding="utf-8")
        res_both = ckpt.run_checkpoint(
            self.repo,
            paths=["work/hk_k2.md"],
            message="docs(checkpoint): hk k2",
            review_sessions=[sid_hk],
            omp_sessions_dir=self.store,
            env={},
        )
        self.assertTrue(res_both["ok"], msg=res_both)
        logged_heads = post_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(logged_heads, [res_both["commit_k"], res_both["commit_r"], res_both["commit_d"]])
        _git(self.repo, "config", "--unset", "core.hooksPath")

        # 7. Incomplete discovery refuses session acknowledgement while allowing ordinary knowledge checkpoint (B8).
        if os.geteuid() != 0:
            repo_inc = _create_repo(self.base / "repo_inc")
            b_inc = _bucket_dir(self.store, repo_inc)
            sid_inc = "01b00020-inco-4000-8000-000000000004"
            _write_transcript(b_inc, "good.jsonl", sid_inc, repo_inc, ["good"])
            unr = _write_transcript(b_inc, "locked.jsonl", "01b00020-lock-4000-8000-000000000005", repo_inc, ["x"])
            unr.chmod(0)
            try:
                with self.assertRaises(ckpt.CheckpointError) as ctx_inc:
                    ckpt.run_checkpoint(
                        repo_inc, review_sessions=[sid_inc], no_new_knowledge=True, omp_sessions_dir=self.store, env={}
                    )
                self.assertIn("incomplete", str(ctx_inc.exception))
                (repo_inc / "work/ok_know.md").write_text("# OK\n", encoding="utf-8")
                res_inc_ok = ckpt.run_checkpoint(
                    repo_inc, paths=["work/ok_know.md"], message="docs(checkpoint): know ok", omp_sessions_dir=self.store, env={}
                )
                self.assertTrue(res_inc_ok["ok"], msg=res_inc_ok)
            finally:
                unr.chmod(stat.S_IRUSR | stat.S_IWUSR)

        # 8. Crash after K + unrelated ordinary commit advancing branch -> --recover never deadlocks (B14).
        repo_rec = _create_repo(self.base / "repo_rec_adv")
        b_rec = _bucket_dir(self.store, repo_rec)
        sid_rec = "01b00020-reca-4000-8000-000000000006"
        _write_transcript(b_rec, "r.jsonl", sid_rec, repo_rec, ["recover after branch move"])
        (repo_rec / "work/k_rec.md").write_text("# K rec\n", encoding="utf-8")
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                repo_rec,
                paths=["work/k_rec.md"],
                message="docs(checkpoint): k rec",
                review_sessions=[sid_rec],
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash"))
                if st == "after_k_reconcile_before_r"
                else None,
            )
        (repo_rec / "work/other_commit.md").write_text("# Other\n", encoding="utf-8")
        _git(repo_rec, "add", "work/other_commit.md")
        _git(repo_rec, "commit", "-q", "-m", "docs(test): unrelated commit after crash")
        rec_res = ckpt.recover_checkpoint(repo_rec, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_res["ok"], msg=rec_res)
        self.assertFalse(ckpt.inspect_checkpoint_status(repo_rec)["recovery_required"])
        self.assertEqual(sl.evaluate_ledger_status(repo_rec, omp_sessions_dir=self.store, env={})["sessions"][0]["status"], "reviewed_verified")

        # 9. Git clean conversion (.git/info/attributes text) leaves CRLF file clean after Commit K (Adv-2).
        repo_crlf = _create_repo(self.base / "repo_crlf")
        (repo_crlf / ".git/info/attributes").write_text("*.md text\n", encoding="utf-8")
        (repo_crlf / "work/crlf.md").write_bytes(b"# CRLF\r\nLine 2\r\n")
        res_crlf = ckpt.run_checkpoint(
            repo_crlf, paths=["work/crlf.md"], message="docs(checkpoint): crlf clean", no_omp=True
        )
        self.assertTrue(res_crlf["ok"], msg=res_crlf)
        self.assertEqual(_git(repo_crlf, "diff", "--", "work/crlf.md").stdout.strip(), "")

    def test_pass2_review_hardening_regressions(self) -> None:
        # 1. Inherited GIT_DIR override pointing to another repo MUST be refused (B1)!
        other_repo = _create_repo(self.base / "other_git_dir_repo")
        other_head = _git(other_repo, "rev-parse", "HEAD").stdout.strip()
        (self.repo / "work/gd.md").write_text("# GD\n", encoding="utf-8")
        old_gd = os.environ.get("GIT_DIR")
        os.environ["GIT_DIR"] = str(other_repo / ".git")
        try:
            with self.assertRaises(ckpt.CheckpointError) as ctx_gd:
                ckpt.run_checkpoint(self.repo, paths=["work/gd.md"], no_omp=True)
            self.assertIn("GIT_DIR", str(ctx_gd.exception))
            self.assertEqual(_git(other_repo, "rev-parse", "HEAD").stdout.strip(), other_head)
        finally:
            if old_gd is None:
                os.environ.pop("GIT_DIR", None)
            else:
                os.environ["GIT_DIR"] = old_gd
        (self.repo / "work/gd.md").unlink()

        # 2. Invalid non-boolean commit.gpgSign MUST fail closed (Adv-1)!
        _git(self.repo, "config", "commit.gpgSign", "not-a-bool")
        (self.repo / "work/badbool.md").write_text("# Bad bool\n", encoding="utf-8")
        try:
            with self.assertRaises(ckpt.CheckpointError) as ctx_bb:
                ckpt.run_checkpoint(self.repo, paths=["work/badbool.md"], no_omp=True)
            self.assertIn("Invalid boolean Git config", str(ctx_bb.exception))
        finally:
            _git(self.repo, "config", "--unset", "commit.gpgSign")
        (self.repo / "work/badbool.md").unlink()

        # 3. Newly created state/workspace.json MUST roll back when pre-commit hook rejects Commit K (Adv-2)!
        hooks_dir = self.base / "p2_hooks"
        hooks_dir.mkdir()
        pre_h = hooks_dir / "pre-commit"
        pre_h.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        pre_h.chmod(0o755)
        _git(self.repo, "config", "core.hooksPath", str(hooks_dir))
        (self.repo / "work/ws_rb.md").write_text("# Rollback WS\n", encoding="utf-8")
        try:
            self.assertFalse((self.repo / bc.WORKSPACE_REL_PATH).exists())
            with self.assertRaises(ckpt.CheckpointError):
                ckpt.run_checkpoint(self.repo, paths=["work/ws_rb.md"], no_omp=True)
            self.assertFalse((self.repo / bc.WORKSPACE_REL_PATH).exists())
        finally:
            _git(self.repo, "config", "--unset", "core.hooksPath")

        # 4. Missing TRACKED state/workspace.json MUST fail rather than regenerating a new UUID (B2)!
        res_ok = ckpt.run_checkpoint(self.repo, paths=["work/ws_rb.md"], message="docs(checkpoint): init ws", no_omp=True)
        self.assertTrue(res_ok["ok"], msg=res_ok)
        (self.repo / bc.WORKSPACE_REL_PATH).unlink()
        (self.repo / "work/after_del_ws.md").write_text("# After del\n", encoding="utf-8")
        with self.assertRaises(ckpt.CheckpointError) as ctx_ws:
            ckpt.run_checkpoint(self.repo, paths=["work/after_del_ws.md"], no_omp=True)
        self.assertIn("Tracked state/workspace.json is missing", str(ctx_ws.exception))
        _git(self.repo, "checkout", "-q", "HEAD", "--", bc.WORKSPACE_REL_PATH)
        (self.repo / "work/after_del_ws.md").unlink()

        # 5. Abandoned checkpoint-owned .git/index.lock recorded in journal is safely cleaned by --recover (B4)!
        (self.repo / "work/lk_rec.md").write_text("# Lock rec\n", encoding="utf-8")
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/lk_rec.md"],
                message="docs(checkpoint): lock rec",
                no_omp=True,
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash before k rec"))
                if st == "after_k_publish_before_k_reconcile"
                else None,
            )
        lk_file = self.repo / ".git/index.lock"
        lk_file.write_bytes(b"abandoned-by-crashed-checkpoint")
        lk_st = os.lstat(lk_file)
        jfiles = list((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))
        self.assertEqual(len(jfiles), 1)
        jd = json.loads(jfiles[0].read_text(encoding="utf-8"))
        jd["owned_index_lock"] = {"dev": int(lk_st.st_dev), "ino": int(lk_st.st_ino), "pid": 999999}
        jfiles[0].write_text(bc.canonical_json_dumps(jd), encoding="utf-8")
        rec_lk = ckpt.recover_checkpoint(self.repo)
        self.assertTrue(rec_lk["ok"], msg=rec_lk)
        self.assertFalse(lk_file.exists())

        # 6. Reconciliation boundary shorter than a competing tip MUST be refused (B7)!
        ws_id, _ = bc.load_workspace(self.repo)
        assert ws_id is not None
        obj_fmt, _ = bc.git_object_format(self.repo)
        assert obj_fmt is not None
        sid_rec = "01b00030-reco-4000-8000-000000000001"
        f_rec = _write_transcript(self.bucket, "rec.jsonl", sid_rec, self.repo, ["turn 1", "turn 2 extra bytes"])
        all_b = f_rec.read_bytes()
        part_b = b"".join(all_b.splitlines(keepends=True)[:2])
        head_base = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        for bnd_bytes in (part_b, all_b):
            _, d_tip, r_tip = sl.build_receipt_payload(
                workspace_id=ws_id, source_namespace="omp", session_id=sid_rec,
                previous_receipt_sha256=None, previous_boundary=None,
                reviewed_boundary=sl.PrefixBoundary(len(bnd_bytes), bc.sha256_bytes(bnd_bytes)),
                knowledge_commit=head_base, git_object_format=obj_fmt, review_outcome="no_new_knowledge",
            )
            rel_t = f"{bc.SESSION_REVIEWS_REL_DIR}/{d_tip}.json"
            (self.repo / rel_t).write_bytes(r_tip)
            _git(self.repo, "add", "--", rel_t)
            _git(self.repo, "commit", "-q", "-m", f"chore(test): tip {len(bnd_bytes)}")
        short_spec = f"{sid_rec}:{len(part_b)}:{bc.sha256_bytes(part_b)}"
        with self.assertRaises(ckpt.CheckpointError) as ctx_short:
            ckpt.run_checkpoint(
                self.repo, review_boundaries=[short_spec], no_new_knowledge=True, omp_sessions_dir=self.store, env={}
            )
        self.assertIn("shorter than competing tip coverage", str(ctx_short.exception))

    def test_pass3_review_hardening_regressions(self) -> None:
        # 1. Workspace identity preserved while Commit R is recoverable after pre-commit hook failure (B2)!
        sid = "01b00040-wskp-4000-8000-000000000001"
        _write_transcript(self.bucket, "wskp.jsonl", sid, self.repo, ["first no-new-knowledge review"])
        hooks_dir = self.base / "p3_hooks"
        hooks_dir.mkdir()
        pre_h = hooks_dir / "pre-commit"
        pre_h.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        pre_h.chmod(0o755)
        _git(self.repo, "config", "core.hooksPath", str(hooks_dir))
        res_fail = ckpt.run_checkpoint(
            self.repo, review_sessions=[sid], no_new_knowledge=True, omp_sessions_dir=self.store, env={}
        )
        self.assertFalse(res_fail["ok"])
        self.assertTrue(res_fail["recovery_required"])
        self.assertTrue((self.repo / bc.WORKSPACE_REL_PATH).is_file())
        # Fix hook and run --recover -> MUST succeed using preserved workspace identity!
        pre_h.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        rec = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec["ok"], msg=rec)
        self.assertEqual(sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})["sessions"][0]["status"], "reviewed_verified")
        _git(self.repo, "config", "--unset", "core.hooksPath")

        # 2. Foreign replacement .git/index.lock MUST NOT be unlinked when inode changed (B4)!
        idx_lock = self.repo / ".git/index.lock"
        head_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _, idx_sha = ckpt._read_index_bytes_and_sha(self.repo)
        idx_map = ckpt._read_index_stage_map(self.repo)
        foreign_marker = b"foreign-owner-lock"

        def swap_lock_mid_reconcile(owner: dict[str, int] | None) -> None:
            if owner is not None and idx_lock.exists():
                # Replace .git/index.lock with a different inode owned by another client!
                tmp_f = self.repo / ".git/.foreign_tmp"
                tmp_f.write_bytes(foreign_marker)
                os.replace(tmp_f, idx_lock)

        ok_sw, msg_sw, _, _ = ckpt._reconcile_real_index_atomic(
            self.repo,
            branch_ref="refs/heads/main",
            expected_published_oid=head_oid,
            expected_index_sha256=idx_sha,
            updates=[],
            expected_unrelated_entries=idx_map,
            lock_owner_callback=swap_lock_mid_reconcile,
        )
        self.assertFalse(ok_sw)
        self.assertIn("inode changed", msg_sw)
        self.assertTrue(idx_lock.exists(), "Checkpoint deleted a foreign replacement .git/index.lock!")
        self.assertEqual(idx_lock.read_bytes(), foreign_marker)
        idx_lock.unlink()

        # 3. Unstaged worktree symlink MUST NOT make a broken staged link appear valid in Commit K (B1)!
        (self.repo / "work/real_target.md").write_text("# Real\n", encoding="utf-8")
        _git(self.repo, "add", "work/real_target.md")
        _git(self.repo, "commit", "-q", "-m", "docs(test): real target")
        # Create unstaged worktree symlink `work/missing.md -> real_target.md`, and link to `work/alias.md` -> `missing.md`!
        (self.repo / "work/missing.md").symlink_to("real_target.md")
        (self.repo / "work/alias.md").symlink_to("missing.md")
        (self.repo / "work/note_link.md").write_text("# Note\n[a](alias.md)\n", encoding="utf-8")
        with self.assertRaises(ckpt.CheckpointError) as ctx_sl:
            ckpt.run_checkpoint(
                self.repo, paths=["work/alias.md", "work/note_link.md"], message="docs(checkpoint): bad link", no_omp=True
            )
        self.assertIn("link_integrity", str(ctx_sl.exception))
        (self.repo / "work/missing.md").unlink()
        (self.repo / "work/alias.md").unlink()
        (self.repo / "work/note_link.md").unlink()

    def test_pass4_review_hardening_regressions(self) -> None:
        # 1. Short os.write during real-index reconciliation MUST fail safely without installing truncated index (B1)!
        _, orig_sha = ckpt._read_index_bytes_and_sha(self.repo)
        orig_map = ckpt._read_index_stage_map(self.repo)
        head_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        real_os_write = os.write
        calls = {"n": 0}

        def short_then_zero_write(fd: int, data: bytes | memoryview) -> int:
            calls["n"] += 1
            if calls["n"] == 1:
                return real_os_write(fd, bytes(data)[:13])
            return 0

        os.write = short_then_zero_write  # type: ignore[assignment]
        try:
            ok_sw, msg_sw, _, _ = ckpt._reconcile_real_index_atomic(
                self.repo,
                branch_ref="refs/heads/main",
                expected_published_oid=head_oid,
                expected_index_sha256=orig_sha,
                updates=[],
                expected_unrelated_entries=orig_map,
            )
        finally:
            os.write = real_os_write
        self.assertFalse(ok_sw)
        self.assertIn("Short", msg_sw)
        _, after_sha = ckpt._read_index_bytes_and_sha(self.repo)
        self.assertEqual(after_sha, orig_sha)

        # 2. First --no-new-knowledge review throwing an exception after journal creation MUST keep state/workspace.json (B2)!
        sid = "01b00050-wskp-4000-8000-000000000001"
        _write_transcript(self.bucket, "ws_exc.jsonl", sid, self.repo, ["preserve ws on throw"])
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash after R pub"))
                if st == "after_r_publish_before_r_reconcile"
                else None,
            )
        self.assertTrue((self.repo / bc.WORKSPACE_REL_PATH).is_file())
        rec = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec["ok"], msg=rec)

        # 3. Descendant removing receipt before R reconciliation MUST report receipts_committed_in_git=False (B6)!
        sid2 = "01b00050-desc-4000-8000-000000000002"
        before_revs = set((self.repo / bc.SESSION_REVIEWS_REL_DIR).glob("*.json"))
        _write_transcript(self.bucket, "desc_rm.jsonl", sid2, self.repo, ["descendant removes receipt"])

        def descendant_removes_receipt(stage: str) -> None:
            if stage == "after_r_publish_before_r_reconcile":
                new_revs = sorted(set((self.repo / bc.SESSION_REVIEWS_REL_DIR).glob("*.json")) - before_revs)
                self.assertEqual(len(new_revs), 1)
                rel_rev = new_revs[0].relative_to(self.repo).as_posix()
                head_r = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
                tmp_idx = Path(self._td.name) / "desc_idx"
                env_d = os.environ.copy()
                env_d["GIT_INDEX_FILE"] = str(tmp_idx)
                env_d["GIT_AUTHOR_NAME"] = "Test User"
                env_d["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
                env_d["GIT_COMMITTER_NAME"] = "Test User"
                env_d["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
                subprocess.run(["git", "-C", str(self.repo), "read-tree", head_r], env=env_d, check=True)
                subprocess.run(["git", "-C", str(self.repo), "update-index", "--force-remove", rel_rev], env=env_d, check=True)
                tree_d = subprocess.run(["git", "-C", str(self.repo), "write-tree"], env=env_d, capture_output=True, text=True, check=True).stdout.strip()
                commit_d = subprocess.run(["git", "-C", str(self.repo), "commit-tree", tree_d, "-p", head_r, "-m", "chore(test): remove receipt in descendant"], env=env_d, capture_output=True, text=True, check=True).stdout.strip()
                _git(self.repo, "update-ref", "refs/heads/main", commit_d, head_r)
        res_desc = ckpt.run_checkpoint(
            self.repo,
            review_sessions=[sid2],
            no_new_knowledge=True,
            omp_sessions_dir=self.store,
            env={},
            fault_injector=descendant_removes_receipt,
        )
        self.assertFalse(res_desc["ok"])
        self.assertTrue(res_desc["commit_r_reachable_on_branch"])
        self.assertFalse(res_desc["receipts_committed_in_git"])

    def test_pass5_review_hardening_regressions(self) -> None:
        # 1. Post-commit hook removing receipt in descendant MUST NOT report completed/acknowledged (B1)!
        sid = "01b00060-post-4000-8000-000000000001"
        _write_transcript(self.bucket, "post_rm.jsonl", sid, self.repo, ["post-commit hook removes receipt"])
        post_hook = self.repo / ".git/hooks/post-commit"
        post_hook.write_text(
            "#!/bin/sh\n"
            "for f in state/session-reviews/*.json; do\n"
            "  [ -f \"$f\" ] || continue\n"
            "  git rm -q -f \"$f\" && git -c core.hooksPath=/dev/null commit -q -m 'hook: remove receipt'\n"
            "  break\n"
            "done\n",
            encoding="utf-8",
        )
        post_hook.chmod(0o755)
        try:
            res_hook = ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            post_hook.unlink(missing_ok=True)
        self.assertFalse(res_hook["ok"], msg=res_hook)
        self.assertEqual(res_hook["status"], "r_published_verification_mismatch", msg=res_hook)
        self.assertEqual(res_hook.get("acknowledged_sessions", []), [])

        # 2. Recovery when descendant removed receipt MUST refuse to recreate it or claim success (B2)!
        sid2 = "01b00060-recr-4000-8000-000000000002"
        before_revs = set((self.repo / bc.SESSION_REVIEWS_REL_DIR).glob("*.json"))
        _write_transcript(self.bucket, "recr_rm.jsonl", sid2, self.repo, ["descendant removes receipt before recover"])

        def descendant_rm(stage: str) -> None:
            if stage == "after_r_publish_before_r_reconcile":
                new_revs = sorted(set((self.repo / bc.SESSION_REVIEWS_REL_DIR).glob("*.json")) - before_revs)
                self.assertEqual(len(new_revs), 1)
                rel_rev = new_revs[0].relative_to(self.repo).as_posix()
                head_r = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
                tmp_idx = Path(self._td.name) / "desc_idx_p5"
                env_d = os.environ.copy()
                env_d["GIT_INDEX_FILE"] = str(tmp_idx)
                env_d["GIT_AUTHOR_NAME"] = "Test User"
                env_d["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
                env_d["GIT_COMMITTER_NAME"] = "Test User"
                env_d["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
                subprocess.run(["git", "-C", str(self.repo), "read-tree", head_r], env=env_d, check=True)
                subprocess.run(["git", "-C", str(self.repo), "update-index", "--force-remove", rel_rev], env=env_d, check=True)
                tree_d = subprocess.run(["git", "-C", str(self.repo), "write-tree"], env=env_d, capture_output=True, text=True, check=True).stdout.strip()
                commit_d = subprocess.run(["git", "-C", str(self.repo), "commit-tree", tree_d, "-p", head_r, "-m", "chore(test): remove receipt"], env=env_d, capture_output=True, text=True, check=True).stdout.strip()
                _git(self.repo, "update-ref", "refs/heads/main", commit_d, head_r)
                new_revs[0].unlink(missing_ok=True)

        res_d = ckpt.run_checkpoint(
            self.repo,
            review_sessions=[sid2],
            no_new_knowledge=True,
            omp_sessions_dir=self.store,
            env={},
            fault_injector=descendant_rm,
        )
        self.assertFalse(res_d["ok"])
        rec_blk = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertFalse(rec_blk["ok"], msg=rec_blk)
        self.assertEqual(rec_blk["status"], "recovery_blocked_commit_r_superseded", msg=rec_blk)
        # Ensure deleted receipt was NOT recreated as an untracked file!
        after_revs = set((self.repo / bc.SESSION_REVIEWS_REL_DIR).glob("*.json"))
        self.assertEqual(after_revs, before_revs)
        # Explicit --abandon-pending-ack clears the superseded journal safely without claiming acknowledgement!
        rec_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_ab["ok"], msg=rec_ab)
        self.assertEqual(rec_ab["recovered_transactions"][0]["action"], "abandoned_superseded_commit_r")

    def test_pass6_review_hardening_regressions(self) -> None:
        # 1. Post-commit hook resetting branch after Commit K (--no-omp) MUST NOT report completed (B1)!
        (self.repo / "work/hook_k.md").write_text("# Hook K target\n", encoding="utf-8")
        post_hook = self.repo / ".git/hooks/post-commit"
        post_hook.write_text("#!/bin/sh\ngit reset -q --hard HEAD~1\n", encoding="utf-8")
        post_hook.chmod(0o755)
        try:
            res_k = ckpt.run_checkpoint(
                self.repo,
                paths=["work/hook_k.md"],
                message="docs(work): test hook reset",
                no_omp=True,
            )
        finally:
            post_hook.unlink(missing_ok=True)
        self.assertFalse(res_k["ok"], msg=res_k)
        self.assertEqual(res_k["status"], "k_published_post_hook_diverged", msg=res_k)

        # 2. Observation-only Commit R whose post-commit hook deletes the observation MUST NOT report completed (B2)!
        sid_obs = "01b00070-obsh-4000-8000-000000000001"
        _write_transcript(self.bucket, "obs_hook.jsonl", sid_obs, self.repo, ["obs hook delete"])
        post_hook.write_text(
            "#!/bin/sh\n"
            "for f in state/session-observations/*.json; do\n"
            "  [ -f \"$f\" ] || continue\n"
            "  git rm -q -f \"$f\" && git -c core.hooksPath=/dev/null commit -q -m 'hook: remove obs'\n"
            "  break\n"
            "done\n",
            encoding="utf-8",
        )
        post_hook.chmod(0o755)
        try:
            res_obs = ckpt.run_checkpoint(
                self.repo,
                record_observations=True,
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            post_hook.unlink(missing_ok=True)
        self.assertFalse(res_obs["ok"], msg=res_obs)
        self.assertEqual(res_obs["status"], "r_published_verification_mismatch", msg=res_obs)

        # 3. Post-commit hook deleting state/workspace.json from HEAD (leaving worktree copy) MUST prevent acknowledgement (B3)!
        sid_ws = "01b00070-wshk-4000-8000-000000000002"
        _write_transcript(self.bucket, "ws_hook.jsonl", sid_ws, self.repo, ["ws removed from HEAD"])
        post_hook.write_text(
            "#!/bin/sh\n"
            "if git ls-files --error-unmatch state/workspace.json >/dev/null 2>&1; then\n"
            "  git rm -q --cached state/workspace.json && git -c core.hooksPath=/dev/null commit -q -m 'hook: drop ws'\n"
            "fi\n",
            encoding="utf-8",
        )
        post_hook.chmod(0o755)
        try:
            res_ws = ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_ws],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            post_hook.unlink(missing_ok=True)
        self.assertFalse(res_ws["ok"], msg=res_ws)
        self.assertEqual(res_ws["status"], "r_published_verification_mismatch", msg=res_ws)
        # Also verify ledger itself rejects committed receipts when workspace.json is absent from HEAD (even with worktree copy)!
        led = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(led["workspace_conflicts"], msg=led)
        by_sid = {s["session_id"]: s for s in led["sessions"]}
        self.assertIsNone(by_sid[sid_ws]["effective_tip_receipt"], msg=by_sid[sid_ws])

    def test_pass7_review_hardening_regressions(self) -> None:
        import uuid
        # 1. Commit R hook replacing workspace UUID during obs-only checkpoint MUST fail (B1a)!
        sid1 = "01b00080-wsrp-4000-8000-000000000001"
        _write_transcript(self.bucket, "ws_repl.jsonl", sid1, self.repo, ["obs hook replaces ws uuid"])
        res_init = ckpt.run_checkpoint(
            self.repo,
            record_observations=True,
            no_new_knowledge=True,
            omp_sessions_dir=self.store,
            env={},
        )
        self.assertTrue(res_init["ok"], msg=res_init)
        post_hook = self.repo / ".git/hooks/post-commit"
        sid2 = "01b00080-wsrp-4000-8000-000000000002"
        _write_transcript(self.bucket, "ws_repl2.jsonl", sid2, self.repo, ["obs 2"])
        other_ws = str(uuid.uuid4())
        post_hook.write_text(
            "#!/bin/sh\n"
            f"printf '{{\"schema_version\":1,\"workspace_id\":\"{other_ws}\"}}\\n' > state/workspace.json\n"
            "git add state/workspace.json && git -c core.hooksPath=/dev/null commit -q -m 'hook: replace ws'\n",
            encoding="utf-8",
        )
        post_hook.chmod(0o755)
        try:
            res_repl = ckpt.run_checkpoint(
                self.repo,
                record_observations=True,
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            post_hook.unlink(missing_ok=True)
        self.assertFalse(res_repl["ok"], msg=res_repl)
        self.assertEqual(res_repl["status"], "r_published_verification_mismatch", msg=res_repl)
        _git(self.repo, "reset", "-q", "--hard", res_init["commit_r"])

        # 2. Commit R hook deleting saved Commit K target MUST fail (B2)!
        sid3 = "01b00080-kdel-4000-8000-000000000003"
        _write_transcript(self.bucket, "kdel.jsonl", sid3, self.repo, ["note saved in K"])
        (self.repo / "work/k_saved.md").write_text("# Saved in K\n", encoding="utf-8")
        post_hook.write_text(
            "#!/bin/sh\n"
            "if git show --name-only --pretty=format: HEAD | grep -q '^state/session-reviews/'; then\n"
            "  git rm -q -f work/k_saved.md && git -c core.hooksPath=/dev/null commit -q -m 'hook: drop K target'\n"
            "fi\n",
            encoding="utf-8",
        )
        post_hook.chmod(0o755)
        try:
            res_kdel = ckpt.run_checkpoint(
                self.repo,
                paths=["work/k_saved.md"],
                message="docs(work): save k_saved",
                review_sessions=[sid3],
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            post_hook.unlink(missing_ok=True)
        self.assertFalse(res_kdel["ok"], msg=res_kdel)
        self.assertEqual(res_kdel["status"], "r_published_verification_mismatch", msg=res_kdel)

        # 3. Recovery between K and R when descendant removed saved K target MUST refuse to publish R (B3)!
        sid4 = "01b00080-reck-4000-8000-000000000004"
        _write_transcript(self.bucket, "reck.jsonl", sid4, self.repo, ["recovery parent check"])
        (self.repo / "work/rec_target.md").write_text("# Target before crash\n", encoding="utf-8")
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/rec_target.md"],
                message="docs(work): target before crash",
                review_sessions=[sid4],
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash between K and R"))
                if st == "after_k_reconcile_before_r"
                else None,
            )
        _git(self.repo, "rm", "-q", "-f", "work/rec_target.md")
        _git(self.repo, "commit", "-q", "-m", "chore(test): remove saved K target in descendant")
        rec_k = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertFalse(rec_k["ok"], msg=rec_k)
        self.assertEqual(rec_k["status"], "recovery_blocked_k_targets_superseded", msg=rec_k)
        rec_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_ab["ok"], msg=rec_ab)

        # 4. Published-R recovery when descendant removed workspace.json (originally added in K) MUST block (B4)!
        sid5 = "01b00080-recw-4000-8000-000000000005"
        _write_transcript(self.bucket, "recw.jsonl", sid5, self.repo, ["descendant removes workspace after R"])
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid5],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash after R"))
                if st == "after_r_publish_before_r_reconcile"
                else None,
            )
        head_r = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        tmp_idx = Path(self._td.name) / "desc_ws_idx"
        env_d = os.environ.copy()
        env_d["GIT_INDEX_FILE"] = str(tmp_idx)
        env_d["GIT_AUTHOR_NAME"] = "Test User"
        env_d["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
        env_d["GIT_COMMITTER_NAME"] = "Test User"
        env_d["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
        subprocess.run(["git", "-C", str(self.repo), "read-tree", head_r], env=env_d, check=True)
        subprocess.run(["git", "-C", str(self.repo), "update-index", "--force-remove", bc.WORKSPACE_REL_PATH], env=env_d, check=True)
        tree_d = subprocess.run(["git", "-C", str(self.repo), "write-tree"], env=env_d, capture_output=True, text=True, check=True).stdout.strip()
        commit_d = subprocess.run(["git", "-C", str(self.repo), "commit-tree", tree_d, "-p", head_r, "-m", "chore(test): remove ws"], env=env_d, capture_output=True, text=True, check=True).stdout.strip()
        _git(self.repo, "update-ref", "refs/heads/main", commit_d, head_r)
        rec_w = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertFalse(rec_w["ok"], msg=rec_w)
        self.assertEqual(rec_w["status"], "recovery_blocked_commit_r_superseded", msg=rec_w)

    def test_pass8_review_hardening_regressions(self) -> None:
        # 1. Post-commit hook amending observation-only Commit R (same tree, different SHA) MUST fail (B4)!
        sid_am = "01b00090-amnd-4000-8000-000000000001"
        _write_transcript(self.bucket, "amend_r.jsonl", sid_am, self.repo, ["amend obs R"])
        post_hook = self.repo / ".git/hooks/post-commit"
        post_hook.write_text(
            "#!/bin/sh\n"
            "git -c core.hooksPath=/dev/null commit --amend -q -m 'hook: amended R SHA'\n",
            encoding="utf-8",
        )
        post_hook.chmod(0o755)
        try:
            res_am = ckpt.run_checkpoint(
                self.repo,
                record_observations=True,
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            post_hook.unlink(missing_ok=True)
        self.assertFalse(res_am["ok"], msg=res_am)
        self.assertEqual(res_am["status"], "r_published_verification_mismatch", msg=res_am)
        self.assertFalse(res_am.get("commit_r_reachable_on_branch", True))

        # 2. Published-R recovery when frozen transcript prefix was rewritten MUST block (B1)!
        sid_pr = "01b00090-pref-4000-8000-000000000002"
        tf_pr = _write_transcript(self.bucket, "rec_pref.jsonl", sid_pr, self.repo, ["original prefix"])
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_pr],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash after R"))
                if st == "after_r_publish_before_r_reconcile"
                else None,
            )
        orig_b = tf_pr.read_bytes()
        tf_pr.write_bytes(orig_b.replace(b"original prefix", b"tampered prefix"))
        rec_pr = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertFalse(rec_pr["ok"], msg=rec_pr)
        self.assertEqual(rec_pr["status"], "recovery_blocked_commit_r_superseded", msg=rec_pr)
        rec_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_ab["ok"], msg=rec_ab)

        # 3. Published-R recovery when descendant removed a reused observation MUST block (B2)!
        sid_o1 = "01b00090-obs1-4000-8000-000000000003"
        _write_transcript(self.bucket, "reused_obs1.jsonl", sid_o1, self.repo, ["reused obs 1"])
        res_o1 = ckpt.run_checkpoint(
            self.repo,
            record_observations=True,
            no_new_knowledge=True,
            omp_sessions_dir=self.store,
            env={},
        )
        self.assertTrue(res_o1["ok"], msg=res_o1)
        obs1_dig = res_o1["recorded_observations"][0]
        obs1_rel = f"{bc.SESSION_OBSERVATIONS_REL_DIR}/{obs1_dig}.json"
        sid_o2 = "01b00090-obs2-4000-8000-000000000004"
        _write_transcript(self.bucket, "reused_obs2.jsonl", sid_o2, self.repo, ["new obs 2"])
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                record_observations=True,
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash after R obs2"))
                if st == "after_r_publish_before_r_reconcile"
                else None,
            )
        head_r2 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        tmp_idx = Path(self._td.name) / "desc_obs1_idx"
        env_d = os.environ.copy()
        env_d["GIT_INDEX_FILE"] = str(tmp_idx)
        env_d["GIT_AUTHOR_NAME"] = "Test User"
        env_d["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
        env_d["GIT_COMMITTER_NAME"] = "Test User"
        env_d["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
        subprocess.run(["git", "-C", str(self.repo), "read-tree", head_r2], env=env_d, check=True)
        subprocess.run(["git", "-C", str(self.repo), "update-index", "--force-remove", obs1_rel], env=env_d, check=True)
        tree_d = subprocess.run(["git", "-C", str(self.repo), "write-tree"], env=env_d, capture_output=True, text=True, check=True).stdout.strip()
        commit_d = subprocess.run(["git", "-C", str(self.repo), "commit-tree", tree_d, "-p", head_r2, "-m", "chore(test): drop reused obs1"], env=env_d, capture_output=True, text=True, check=True).stdout.strip()
        _git(self.repo, "update-ref", "refs/heads/main", commit_d, head_r2)
        rec_o = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertFalse(rec_o["ok"], msg=rec_o)
        self.assertEqual(rec_o["status"], "recovery_blocked_commit_r_superseded", msg=rec_o)

    def test_pass9_review_hardening_regressions(self) -> None:
        # 1. core.hooksPath directory ending in a trailing space MUST be honored (B2)!
        hooks_sp = self.repo / "local/hooks dir "
        hooks_sp.mkdir(parents=True, exist_ok=True)
        pre_sp = hooks_sp / "pre-commit"
        pre_sp.write_text("#!/bin/sh\necho 'hook space rejected' >&2\nexit 1\n", encoding="utf-8")
        pre_sp.chmod(0o755)
        _git(self.repo, "config", "core.hooksPath", "local/hooks dir ")
        (self.repo / "work/hook_sp.md").write_text("# Hook space test\n", encoding="utf-8")
        try:
            with self.assertRaises(ckpt.CheckpointError) as ctx:
                ckpt.run_checkpoint(
                    self.repo,
                    paths=["work/hook_sp.md"],
                    message="docs(work): hook space test",
                    no_omp=True,
                )
            self.assertIn("hook space rejected", str(ctx.exception))
        finally:
            _git(self.repo, "config", "--unset", "core.hooksPath")
            (self.repo / "work/hook_sp.md").unlink(missing_ok=True)

        # 2. Published-R recovery after HEAD advanced to same-tree descendant MUST reconcile index (B1)!
        sid_adv = "01b00100-advr-4000-8000-000000000001"
        _write_transcript(self.bucket, "adv_r.jsonl", sid_adv, self.repo, ["advance past R"])
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_adv],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash before R reconcile"))
                if st == "after_r_publish_before_r_reconcile"
                else None,
            )
        head_r = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        tree_r = _git(self.repo, "rev-parse", f"{head_r}^{{tree}}").stdout.strip()
        env_c = os.environ.copy()
        env_c["GIT_AUTHOR_NAME"] = "Test User"
        env_c["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
        env_c["GIT_COMMITTER_NAME"] = "Test User"
        env_c["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
        desc_r = subprocess.run(
            ["git", "-C", str(self.repo), "commit-tree", tree_r, "-p", head_r, "-m", "chore(test): same-tree desc"],
            env=env_c, capture_output=True, text=True, check=True,
        ).stdout.strip()
        _git(self.repo, "update-ref", "refs/heads/main", desc_r, head_r)
        rec_adv = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_adv["ok"], msg=rec_adv)
        staged_diff = _git(self.repo, "diff", "--cached", "--name-status").stdout.strip()
        self.assertEqual(staged_diff, "", msg=f"Staged deletions remained after recovery: {staged_diff}")

        # 3. Incomplete discovery (unreadable candidate transcript) during post-hook MUST block acknowledgement (B3)!
        sid_inc = "01b00100-incd-4000-8000-000000000002"
        _write_transcript(self.bucket, "inc_good.jsonl", sid_inc, self.repo, ["good copy"])
        unreadable_copy = self.bucket / "inc_unreadable.jsonl"
        post_hook = self.repo / ".git/hooks/post-commit"
        post_hook.write_text(
            "#!/bin/sh\n"
            f"printf '{{\"type\":\"session\",\"id\":\"{sid_inc}\"}}\\n' > '{unreadable_copy}'\n"
            f"chmod 000 '{unreadable_copy}'\n",
            encoding="utf-8",
        )
        post_hook.chmod(0o755)
        try:
            res_inc = ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_inc],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            post_hook.unlink(missing_ok=True)
            if unreadable_copy.exists():
                unreadable_copy.chmod(0o644)
                unreadable_copy.unlink(missing_ok=True)
        self.assertFalse(res_inc["ok"], msg=res_inc)
        self.assertEqual(res_inc["status"], "r_published_verification_mismatch", msg=res_inc)

        # 4. Published-R recovery with tampered journal reviewed_boundary MUST block (B4)!
        sid_jb = "01b00100-jbnd-4000-8000-000000000003"
        _write_transcript(self.bucket, "jbnd.jsonl", sid_jb, self.repo, ["journal boundary mismatch"])
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_jb],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash before reconcile"))
                if st == "after_r_publish_before_r_reconcile"
                else None,
            )
        jfiles = sorted((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))
        self.assertEqual(len(jfiles), 1)
        jdata = json.loads(jfiles[0].read_text(encoding="utf-8"))
        jdata["frozen_sessions"][0]["reviewed_boundary"]["byte_offset"] += 1
        jfiles[0].write_text(bc.canonical_json_dumps(jdata), encoding="utf-8")
        rec_jb = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertFalse(rec_jb["ok"], msg=rec_jb)
        self.assertEqual(rec_jb["status"], "recovery_blocked_commit_r_superseded", msg=rec_jb)
        rec_jb_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_jb_ab["ok"], msg=rec_jb_ab)

    def test_pass10_review_hardening_regressions(self) -> None:
        # 1. Abandoning acknowledgement after R crash + incomplete discovery MUST still reconcile unchanged published entries (B1)!
        sid_ab = "01b00110-abrk-4000-8000-000000000001"
        _write_transcript(self.bucket, "ab_rec.jsonl", sid_ab, self.repo, ["abandon preserves index reconcile"])
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_ab],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash before R reconcile"))
                if st == "after_r_publish_before_r_reconcile"
                else None,
            )
        bad_copy = self.bucket / "unreadable_ab.jsonl"
        bad_copy.write_text('{"type":"session","id":"x"}\n', encoding="utf-8")
        bad_copy.chmod(0o000)
        try:
            rec_blk = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
            self.assertFalse(rec_blk["ok"], msg=rec_blk)
            self.assertEqual(rec_blk["status"], "recovery_blocked_commit_r_superseded", msg=rec_blk)
            rec_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
            self.assertTrue(rec_ab["ok"], msg=rec_ab)
            staged_after_ab = _git(self.repo, "diff", "--cached", "--name-status").stdout.strip()
            self.assertEqual(staged_after_ab, "", msg=f"Abandonment left staged deletions: {staged_after_ab}")
        finally:
            bad_copy.chmod(0o644)
            bad_copy.unlink(missing_ok=True)

        # 2. Recovery after crash immediately after K publication MUST run missed K post-commit hook AND R post-commit hook (B3)!
        sid_hk = "01b00110-hkrk-4000-8000-000000000002"
        _write_transcript(self.bucket, "hk_rec.jsonl", sid_hk, self.repo, ["post-commit hook on recovery"])
        (self.repo / "work/hk_rec_note.md").write_text("# Hook recovery note\n", encoding="utf-8")
        hook_log = Path(self._td.name) / "post_commit_hook.log"
        post_hook = self.repo / ".git/hooks/post-commit"
        post_hook.write_text(f"#!/bin/sh\ngit rev-parse HEAD >> '{hook_log}'\n", encoding="utf-8")
        post_hook.chmod(0o755)
        try:
            with self.assertRaises(ckpt.FaultInjectedCrash):
                ckpt.run_checkpoint(
                    self.repo,
                    paths=["work/hk_rec_note.md"],
                    message="docs(work): hook recovery test",
                    review_sessions=[sid_hk],
                    omp_sessions_dir=self.store,
                    env={},
                    fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash right after K pub"))
                    if st == "after_k_publish_before_k_reconcile"
                    else None,
                )
            self.assertFalse(hook_log.exists(), "Hook should not have run before K crash")
            rec_hk = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
            self.assertTrue(rec_hk["ok"], msg=rec_hk)
            lines = [ln.strip() for ln in hook_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 2, msg=f"Expected both K and R post-commit hooks to run, got {lines}")
        finally:
            post_hook.unlink(missing_ok=True)

    def test_pass11_review_hardening_regressions(self) -> None:
        # 1. K-only recovery MUST revalidate saved targets even when K hook was already marked started/completed (B1)!
        (self.repo / "work/k_only_target.md").write_text("# K-only target\n", encoding="utf-8")
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/k_only_target.md"],
                message="docs(work): k-only target",
                no_omp=True,
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash after K pub"))
                if st == "after_k_publish_before_k_reconcile"
                else None,
            )
        jfiles = sorted((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))
        self.assertEqual(len(jfiles), 1)
        jd = json.loads(jfiles[0].read_text(encoding="utf-8"))
        jd["post_commit_k_hook_state"] = "completed"
        jfiles[0].write_text(bc.canonical_json_dumps(jd), encoding="utf-8")
        head_k = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        tmp_idx = Path(self._td.name) / "k_only_desc_idx"
        env_d = os.environ.copy()
        env_d["GIT_INDEX_FILE"] = str(tmp_idx)
        env_d["GIT_AUTHOR_NAME"] = "Test User"
        env_d["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
        env_d["GIT_COMMITTER_NAME"] = "Test User"
        env_d["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
        subprocess.run(["git", "-C", str(self.repo), "read-tree", head_k], env=env_d, check=True)
        subprocess.run(["git", "-C", str(self.repo), "update-index", "--force-remove", "work/k_only_target.md"], env=env_d, check=True)
        tree_d = subprocess.run(["git", "-C", str(self.repo), "write-tree"], env=env_d, capture_output=True, text=True, check=True).stdout.strip()
        commit_d = subprocess.run(["git", "-C", str(self.repo), "commit-tree", tree_d, "-p", head_k, "-m", "chore(test): remove k-only"], env=env_d, capture_output=True, text=True, check=True).stdout.strip()
        _git(self.repo, "update-ref", "refs/heads/main", commit_d, head_k)
        rec_ko = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertFalse(rec_ko["ok"], msg=rec_ko)
        self.assertEqual(rec_ko["status"], "recovery_blocked_k_targets_superseded", msg=rec_ko)
        rec_ko_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_ko_ab["ok"], msg=rec_ko_ab)
        _git(self.repo, "reset", "-q", "--hard", "HEAD")

        # 2. Missed R hook MUST NOT replay against a descendant commit; must emit warning (B2) AND CLI prints warnings (B4)!
        sid_nr = "01b00120-nrpl-4000-8000-000000000001"
        _write_transcript(self.bucket, "nrpl.jsonl", sid_nr, self.repo, ["no replay on descendant"])
        hook_log = Path(self._td.name) / "no_replay_hook.log"
        post_hook = self.repo / ".git/hooks/post-commit"
        post_hook.write_text(f"#!/bin/sh\ngit rev-parse HEAD >> '{hook_log}'\n", encoding="utf-8")
        post_hook.chmod(0o755)
        try:
            with self.assertRaises(ckpt.FaultInjectedCrash):
                ckpt.run_checkpoint(
                    self.repo,
                    review_sessions=[sid_nr],
                    no_new_knowledge=True,
                    omp_sessions_dir=self.store,
                    env={},
                    fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash before R reconcile"))
                    if st == "after_r_publish_before_r_reconcile"
                    else None,
                )
            head_r = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
            tree_r = _git(self.repo, "rev-parse", f"{head_r}^{{tree}}").stdout.strip()
            desc_r = subprocess.run(
                ["git", "-C", str(self.repo), "commit-tree", tree_r, "-p", head_r, "-m", "chore(test): same-tree desc"],
                env=env_d, capture_output=True, text=True, check=True,
            ).stdout.strip()
            _git(self.repo, "update-ref", "refs/heads/main", desc_r, head_r)
            clean_cli_env = {k: v for k, v in os.environ.items() if not k.startswith("PI_SESSION_")}
            cli_p = subprocess.run(
                [sys.executable, "-B", str(META_DIR / "brain-checkpoint.py"), "--root", str(self.repo), "--recover", "--omp-sessions-dir", str(self.store)],
                env=clean_cli_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(cli_p.returncode, 0, msg=cli_p.stdout + cli_p.stderr)
            self.assertFalse(hook_log.exists(), "Missed R hook must NOT replay against descendant commit")
            self.assertIn("Warning", cli_p.stdout, msg=cli_p.stdout)
            self.assertIn("cannot be safely replayed", cli_p.stdout, msg=cli_p.stdout)
        finally:
            post_hook.unlink(missing_ok=True)

        # 3. Abandoning published R with `started` hook MUST report unknown-outcome warning (B3)!
        sid_abw = "01b00120-abwk-4000-8000-000000000002"
        tf_abw = _write_transcript(self.bucket, "abw.jsonl", sid_abw, self.repo, ["abandon hook warning"])
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_abw],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash before R reconcile"))
                if st == "after_r_publish_before_r_reconcile"
                else None,
            )
        jfiles2 = sorted((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))
        self.assertEqual(len(jfiles2), 1)
        jd2 = json.loads(jfiles2[0].read_text(encoding="utf-8"))
        jd2["post_commit_r_hook_state"] = "started"
        jfiles2[0].write_text(bc.canonical_json_dumps(jd2), encoding="utf-8")
        tf_abw.write_bytes(tf_abw.read_bytes().replace(b"abandon hook warning", b"changed hook warning"))
        rec_abw = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_abw["ok"], msg=rec_abw)
        ab_warns = rec_abw["recovered_transactions"][0].get("warnings", [])
        self.assertTrue(any("interrupted before completion" in w for w in ab_warns), msg=rec_abw)

    def test_pass12_review_hardening_regressions(self) -> None:
        # 1. Preserving K hook skip warnings when Commit R fails during recovery (B3)!
        sid_kw = "01b00130-kwrn-4000-8000-000000000001"
        tf_kw = _write_transcript(self.bucket, "kwrn.jsonl", sid_kw, self.repo, ["k warn on R fail"])
        (self.repo / "work/kwrn_note.md").write_text("# K warn note\n", encoding="utf-8")
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/kwrn_note.md"],
                message="docs(work): k warn note",
                review_sessions=[sid_kw],
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash after K pub"))
                if st == "after_k_publish_before_k_reconcile"
                else None,
            )
        head_k = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        tree_k = _git(self.repo, "rev-parse", f"{head_k}^{{tree}}").stdout.strip()
        env_d = os.environ.copy()
        env_d["GIT_AUTHOR_NAME"] = "Test User"
        env_d["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
        env_d["GIT_COMMITTER_NAME"] = "Test User"
        env_d["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
        desc_k = subprocess.run(
            ["git", "-C", str(self.repo), "commit-tree", tree_k, "-p", head_k, "-m", "chore(test): same-tree desc"],
            env=env_d, capture_output=True, text=True, check=True,
        ).stdout.strip()
        _git(self.repo, "update-ref", "refs/heads/main", desc_k, head_k)
        tf_kw.write_bytes(tf_kw.read_bytes().replace(b"k warn on R fail", b"mutated transcript"))
        rec_kw = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertFalse(rec_kw["ok"], msg=rec_kw)
        self.assertTrue(
            any("cannot be safely replayed" in w for w in rec_kw.get("warnings", [])),
            msg=f"K hook skip warning dropped on R failure: {rec_kw}",
        )
        _git(self.repo, "reset", "-q", "--hard", "HEAD")

        # 2. Live tip recheck before K-only journal clearance catches concurrent descendant target deletion (B2)!
        (self.repo / "work/k_race.md").write_text("# K race target\n", encoding="utf-8")
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/k_race.md"],
                message="docs(work): k race target",
                no_omp=True,
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash after K pub"))
                if st == "after_k_publish_before_k_reconcile"
                else None,
            )
        jfiles = sorted((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))
        self.assertEqual(len(jfiles), 1)
        jd = json.loads(jfiles[0].read_text(encoding="utf-8"))
        jd["post_commit_k_hook_state"] = "completed"
        jfiles[0].write_text(bc.canonical_json_dumps(jd), encoding="utf-8")
        head_kr = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        real_verify = ckpt._verify_commit_contains_targets
        calls = {"n": 0}

        def advance_after_first_verify(root: Path, oid: str, targets: Any) -> tuple[bool, str]:
            res = real_verify(root, oid, targets)
            calls["n"] += 1
            if calls["n"] == 1:
                tmp_idx = Path(self._td.name) / "krace_idx"
                env_r = dict(env_d)
                env_r["GIT_INDEX_FILE"] = str(tmp_idx)
                subprocess.run(["git", "-C", str(root), "read-tree", head_kr], env=env_r, check=True)
                subprocess.run(["git", "-C", str(root), "update-index", "--force-remove", "work/k_race.md"], env=env_r, check=True)
                tr = subprocess.run(["git", "-C", str(root), "write-tree"], env=env_r, capture_output=True, text=True, check=True).stdout.strip()
                cm = subprocess.run(["git", "-C", str(root), "commit-tree", tr, "-p", head_kr, "-m", "concurrent drop"], env=env_r, capture_output=True, text=True, check=True).stdout.strip()
                _git(root, "update-ref", "refs/heads/main", cm, head_kr)
            return res

        _git(self.repo, "add", "work/k_race.md")
        ckpt._verify_commit_contains_targets = advance_after_first_verify  # type: ignore[assignment]
        try:
            rec_race = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        finally:
            ckpt._verify_commit_contains_targets = real_verify
        self.assertFalse(rec_race["ok"], msg=rec_race)
        self.assertEqual(rec_race["status"], "recovery_blocked_k_targets_superseded", msg=rec_race)
        self.assertEqual(len(list((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))), 1)
        rec_race_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_race_ab["ok"], msg=rec_race_ab)

        # 3. Live tip recheck before missed-hook replay prevents replaying K hook onto concurrent descendant (B1)!
        (self.repo / "work/k_race_hk.md").write_text("# K hook race\n", encoding="utf-8")
        hook_log = Path(self._td.name) / "k_race_hook.log"
        post_hook = self.repo / ".git/hooks/post-commit"
        post_hook.write_text(f"#!/bin/sh\ngit rev-parse HEAD >> '{hook_log}'\n", encoding="utf-8")
        post_hook.chmod(0o755)
        try:
            with self.assertRaises(ckpt.FaultInjectedCrash):
                ckpt.run_checkpoint(
                    self.repo,
                    paths=["work/k_race_hk.md"],
                    message="docs(work): k hook race",
                    no_omp=True,
                    fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash after K pub"))
                    if st == "after_k_publish_before_k_reconcile"
                    else None,
                )
            head_kh = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
            tree_kh = _git(self.repo, "rev-parse", f"{head_kh}^{{tree}}").stdout.strip()
            _git(self.repo, "add", "work/k_race_hk.md")
            calls2 = {"n": 0}

            def advance_same_tree_after_first_verify(root: Path, oid: str, targets: Any) -> tuple[bool, str]:
                res = real_verify(root, oid, targets)
                calls2["n"] += 1
                if calls2["n"] == 1:
                    cm = subprocess.run(
                        ["git", "-C", str(root), "commit-tree", tree_kh, "-p", head_kh, "-m", "concurrent same-tree"],
                        env=env_d, capture_output=True, text=True, check=True,
                    ).stdout.strip()
                    _git(root, "update-ref", "refs/heads/main", cm, head_kh)
                return res

            ckpt._verify_commit_contains_targets = advance_same_tree_after_first_verify  # type: ignore[assignment]
            try:
                rec_kh = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
            finally:
                ckpt._verify_commit_contains_targets = real_verify
            self.assertTrue(rec_kh["ok"], msg=rec_kh)
            self.assertFalse(hook_log.exists(), "Missed K hook MUST NOT replay against concurrent descendant")
            tx_warns = rec_kh["recovered_transactions"][0].get("warnings", [])
            self.assertTrue(any("cannot be safely replayed" in w for w in tx_warns), msg=rec_kh)
        finally:
            post_hook.unlink(missing_ok=True)

    def test_pass13_review_hardening_regressions(self) -> None:
        env_d = os.environ.copy()
        env_d["GIT_AUTHOR_NAME"] = "Test User"
        env_d["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
        env_d["GIT_COMMITTER_NAME"] = "Test User"
        env_d["GIT_COMMITTER_EMAIL"] = "test@example.invalid"

        # 1. Retryable Commit R pre-commit hook failure on a benign descendant of K MUST retain journal for retry (B5)!
        sid_rt = "01b00140-rtry-4000-8000-000000000001"
        _write_transcript(self.bucket, "retry_r.jsonl", sid_rt, self.repo, ["retryable R on descendant"])
        (self.repo / "work/retry_k.md").write_text("# Retry K\n", encoding="utf-8")
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/retry_k.md"],
                message="docs(work): retry K",
                review_sessions=[sid_rt],
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash between K and R"))
                if st == "after_k_reconcile_before_r"
                else None,
            )
        head_k = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        tree_k = _git(self.repo, "rev-parse", f"{head_k}^{{tree}}").stdout.strip()
        desc_k = subprocess.run(
            ["git", "-C", str(self.repo), "commit-tree", tree_k, "-p", head_k, "-m", "chore(test): benign desc"],
            env=env_d, capture_output=True, text=True, check=True,
        ).stdout.strip()
        _git(self.repo, "update-ref", "refs/heads/main", desc_k, head_k)
        pre_hook = self.repo / ".git/hooks/pre-commit"
        pre_hook.write_text("#!/bin/sh\necho 'temporary reject' >&2\nexit 1\n", encoding="utf-8")
        pre_hook.chmod(0o755)
        try:
            rec_fail = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        finally:
            pre_hook.unlink(missing_ok=True)
        self.assertFalse(rec_fail["ok"], msg=rec_fail)
        self.assertTrue(rec_fail["recovery_required"], msg=rec_fail)
        self.assertEqual(len(list((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))), 1)
        rec_ok = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_ok["ok"], msg=rec_ok)

        # 2. K-hook divergence response MUST preserve hook exit warning (B6)!
        (self.repo / "work/kdiv_warn.md").write_text("# K div warn\n", encoding="utf-8")
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/kdiv_warn.md"],
                message="docs(work): k div warn",
                no_omp=True,
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash after K pub"))
                if st == "after_k_publish_before_k_reconcile"
                else None,
            )
        post_hook = self.repo / ".git/hooks/post-commit"
        post_hook.write_text("#!/bin/sh\ngit checkout -q --detach HEAD\nexit 17\n", encoding="utf-8")
        post_hook.chmod(0o755)
        try:
            rec_div = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        finally:
            post_hook.unlink(missing_ok=True)
            _git(self.repo, "checkout", "-q", "main")
        self.assertFalse(rec_div["ok"], msg=rec_div)
        self.assertEqual(rec_div["status"], "k_published_post_hook_diverged", msg=rec_div)
        self.assertTrue(any("17" in w for w in rec_div.get("warnings", [])), msg=rec_div)

        # 3. Same-tree replacement making Commit K unreachable before R MUST block recovery (B1)!
        sid_unr = "01b00140-unrk-4000-8000-000000000002"
        _write_transcript(self.bucket, "unrk.jsonl", sid_unr, self.repo, ["unreachable K replacement"])
        (self.repo / "work/unrk.md").write_text("# Unreachable K\n", encoding="utf-8")
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/unrk.md"],
                message="docs(work): unrk",
                review_sessions=[sid_unr],
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash between K and R"))
                if st == "after_k_reconcile_before_r"
                else None,
            )
        head_u = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        parent_u = _git(self.repo, "rev-parse", "HEAD~1").stdout.strip()
        tree_u = _git(self.repo, "rev-parse", f"{head_u}^{{tree}}").stdout.strip()
        real_verify = ckpt._verify_commit_contains_targets
        calls_u = {"n": 0}

        def replace_k_after_first_verify(root: Path, oid: str, targets: Any) -> tuple[bool, str]:
            res = real_verify(root, oid, targets)
            calls_u["n"] += 1
            if calls_u["n"] == 1:
                repl = subprocess.run(
                    ["git", "-C", str(root), "commit-tree", tree_u, "-p", parent_u, "-m", "same-tree repl"],
                    env=env_d, capture_output=True, text=True, check=True,
                ).stdout.strip()
                _git(root, "update-ref", "refs/heads/main", repl, head_u)
            return res

        ckpt._verify_commit_contains_targets = replace_k_after_first_verify  # type: ignore[assignment]
        try:
            rec_unr = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        finally:
            ckpt._verify_commit_contains_targets = real_verify
        self.assertFalse(rec_unr["ok"], msg=rec_unr)
        self.assertEqual(rec_unr["status"], "recovery_blocked_k_targets_superseded", msg=rec_unr)
        rec_unr_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_unr_ab["ok"], msg=rec_unr_ab)

    def test_pass14_review_hardening_regressions(self) -> None:
        env_d = os.environ.copy()
        env_d["GIT_AUTHOR_NAME"] = "Test User"
        env_d["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
        env_d["GIT_COMMITTER_NAME"] = "Test User"
        env_d["GIT_COMMITTER_EMAIL"] = "test@example.invalid"

        # 1. Repeated plain --recover after previously-published Commit K was displaced MUST retain journal (B4)!
        sid_disp = "01b00150-disp-4000-8000-000000000001"
        _write_transcript(self.bucket, "disp_k.jsonl", sid_disp, self.repo, ["displaced K repeated recover"])
        (self.repo / "work/disp_k.md").write_text("# Displaced K\n", encoding="utf-8")
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/disp_k.md"],
                message="docs(work): disp K",
                review_sessions=[sid_disp],
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash between K and R"))
                if st == "after_k_reconcile_before_r"
                else None,
            )
        head_d = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        parent_d = _git(self.repo, "rev-parse", "HEAD~1").stdout.strip()
        tree_d = _git(self.repo, "rev-parse", f"{head_d}^{{tree}}").stdout.strip()
        repl_d = subprocess.run(
            ["git", "-C", str(self.repo), "commit-tree", tree_d, "-p", parent_d, "-m", "same-tree repl"],
            env=env_d, capture_output=True, text=True, check=True,
        ).stdout.strip()
        _git(self.repo, "update-ref", "refs/heads/main", repl_d, head_d)
        for attempt in (1, 2):
            rec_d = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
            self.assertFalse(rec_d["ok"], msg=f"attempt {attempt}: {rec_d}")
            self.assertEqual(rec_d["status"], "recovery_blocked_k_targets_superseded", msg=rec_d)
            self.assertEqual(len(list((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))), 1)
        rec_d_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_d_ab["ok"], msg=rec_d_ab)
        self.assertEqual(rec_d_ab["recovered_transactions"][0]["action"], "abandoned_displaced_commit_k")

        # 2. Transcript rewrite right before binding discovery in published-R recovery MUST block & retain journal (B3)!
        sid_rw = "01b00150-rwbnd-4000-8000-000000000002"
        tf_rw = _write_transcript(self.bucket, "rw_bnd.jsonl", sid_rw, self.repo, ["original before bindings"])
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_rw],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash before R reconcile"))
                if st == "after_r_publish_before_r_reconcile"
                else None,
            )
        ckpt_sl = ckpt._load_session_ledger_module()
        real_disc = ckpt_sl.discover_omp_sessions
        disc_calls = {"n": 0}

        def mutate_before_binding_disc(*args: Any, **kwargs: Any) -> Any:
            disc_calls["n"] += 1
            if disc_calls["n"] == 3:
                tf_rw.write_bytes(tf_rw.read_bytes().replace(b"original before bindings", b"rewritten before binding"))
            return real_disc(*args, **kwargs)

        ckpt_sl.discover_omp_sessions = mutate_before_binding_disc  # type: ignore[assignment]
        try:
            rec_rw = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        finally:
            ckpt_sl.discover_omp_sessions = real_disc
        self.assertFalse(rec_rw["ok"], msg=rec_rw)
        self.assertEqual(rec_rw["status"], "recovery_blocked_commit_r_superseded", msg=rec_rw)
        self.assertEqual(len(list((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))), 1)
        rec_rw_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_rw_ab["ok"], msg=rec_rw_ab)

        # 3. Moving HEAD back to K during live Commit R binding updates MUST refuse acknowledgement (B2)!
        sid_mv = "01b00150-mvbd-4000-8000-000000000003"
        _write_transcript(self.bucket, "mv_bnd.jsonl", sid_mv, self.repo, ["move HEAD during bindings"])
        base_k = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        real_upd = ckpt_sl.update_session_bindings

        def move_head_back_during_bindings(root_p: Path, ws_i: str, insps: Any) -> None:
            real_upd(root_p, ws_i, insps)
            _git(root_p, "update-ref", "refs/heads/main", base_k)

        ckpt_sl.update_session_bindings = move_head_back_during_bindings  # type: ignore[assignment]
        try:
            res_mv = ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_mv],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            ckpt_sl.update_session_bindings = real_upd
        self.assertFalse(res_mv["ok"], msg=res_mv)
        self.assertEqual(res_mv["status"], "r_published_verification_mismatch", msg=res_mv)
        self.assertEqual(res_mv.get("acknowledged_sessions", []), [])

    def test_pass15_review_hardening_regressions(self) -> None:
        ckpt_sl = ckpt._load_session_ledger_module()
        env_d = os.environ.copy()
        env_d["GIT_AUTHOR_NAME"] = "Test User"
        env_d["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
        env_d["GIT_COMMITTER_NAME"] = "Test User"
        env_d["GIT_COMMITTER_EMAIL"] = "test@example.invalid"

        # 1. Rolled-back previously-published Commit R MUST NOT be silently republished on plain --recover (B4)!
        sid_rb = "01b00160-rbrk-4000-8000-000000000001"
        _write_transcript(self.bucket, "rb_r.jsonl", sid_rb, self.repo, ["rolled back R"])
        base_k = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        real_upd = ckpt_sl.update_session_bindings

        def rollback_r_during_bindings(root_p: Path, ws_i: str, insps: Any) -> None:
            real_upd(root_p, ws_i, insps)
            _git(root_p, "update-ref", "refs/heads/main", base_k)

        ckpt_sl.update_session_bindings = rollback_r_during_bindings  # type: ignore[assignment]
        try:
            res_rb = ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_rb],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            ckpt_sl.update_session_bindings = real_upd
        self.assertFalse(res_rb["ok"], msg=res_rb)
        rec_rb = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertFalse(rec_rb["ok"], msg=rec_rb)
        self.assertEqual(rec_rb["status"], "recovery_blocked_commit_r_superseded", msg=rec_rb)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), base_k)
        rec_rb_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_rb_ab["ok"], msg=rec_rb_ab)
        self.assertEqual(rec_rb_ab["recovered_transactions"][0]["action"], "abandoned_displaced_commit_r")
        _git(self.repo, "reset", "-q", "--hard", "HEAD")
        _git(self.repo, "clean", "-q", "-fd", "state")
        (self.repo / bc.SESSION_BINDINGS_REL_PATH).unlink(missing_ok=True)

        # 2. Duplicate session introduced during binding write MUST block live acknowledgement (B1)!
        sid_dup = "01b00160-dupb-4000-8000-000000000002"
        _write_transcript(self.bucket, "dup_a.jsonl", sid_dup, self.repo, ["dup binding check"])
        dup_b = self.bucket / "dup_b.jsonl"

        def add_dup_during_bindings(root_p: Path, ws_i: str, insps: Any) -> None:
            real_upd(root_p, ws_i, insps)
            _write_transcript(self.bucket, "dup_b.jsonl", sid_dup, self.repo, ["duplicate copy"])

        ckpt_sl.update_session_bindings = add_dup_during_bindings  # type: ignore[assignment]
        try:
            res_dup = ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_dup],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            ckpt_sl.update_session_bindings = real_upd
            dup_b.unlink(missing_ok=True)
        self.assertFalse(res_dup["ok"], msg=res_dup)
        self.assertEqual(res_dup["status"], "r_published_verification_mismatch", msg=res_dup)
        rec_dup = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_dup["ok"], msg=rec_dup)

        # 3. Switching branches during final transcript verification MUST block live acknowledgement (B2)!
        sid_sw = "01b00160-swtr-4000-8000-000000000003"
        _write_transcript(self.bucket, "sw_tr.jsonl", sid_sw, self.repo, ["switch during final verify"])
        base_sw = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "branch", "other_sw", base_sw)
        real_ver = ckpt_sl.verify_transcript_boundary

        def switch_during_final_verify(*args: Any, **kwargs: Any) -> Any:
            res = real_ver(*args, **kwargs)
            if _git(self.repo, "rev-parse", "HEAD").stdout.strip() != base_sw:
                _git(self.repo, "symbolic-ref", "HEAD", "refs/heads/other_sw")
            return res

        ckpt_sl.verify_transcript_boundary = switch_during_final_verify  # type: ignore[assignment]
        try:
            res_sw = ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_sw],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            ckpt_sl.verify_transcript_boundary = real_ver
            _git(self.repo, "symbolic-ref", "HEAD", "refs/heads/main")
        self.assertFalse(res_sw["ok"], msg=res_sw)
        self.assertEqual(res_sw["status"], "r_published_verification_mismatch", msg=res_sw)
        rec_sw = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_sw["ok"], msg=rec_sw)

        # 4. Indeterminate `publishing_k` journal after K was published & displaced MUST NOT be silently deleted (B3)!
        (self.repo / "work/indet_k.md").write_text("# Indet K\n", encoding="utf-8")
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/indet_k.md"],
                message="docs(work): indet K",
                no_omp=True,
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash after K pub"))
                if st == "after_k_publish_before_k_reconcile"
                else None,
            )
        jfiles = sorted((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))
        self.assertEqual(len(jfiles), 1)
        jd = json.loads(jfiles[0].read_text(encoding="utf-8"))
        jd.pop("k_published_confirmed", None)
        jd["stage"] = "publishing_k"
        jfiles[0].write_text(bc.canonical_json_dumps(jd), encoding="utf-8")
        head_ik = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        par_ik = _git(self.repo, "rev-parse", "HEAD~1").stdout.strip()
        tr_ik = _git(self.repo, "rev-parse", f"{head_ik}^{{tree}}").stdout.strip()
        repl_ik = subprocess.run(
            ["git", "-C", str(self.repo), "commit-tree", tr_ik, "-p", par_ik, "-m", "displace indet K"],
            env=env_d, capture_output=True, text=True, check=True,
        ).stdout.strip()
        _git(self.repo, "update-ref", "refs/heads/main", repl_ik, head_ik)
        rec_ik = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertFalse(rec_ik["ok"], msg=rec_ik)
        self.assertEqual(rec_ik["status"], "recovery_blocked_k_targets_superseded", msg=rec_ik)
        self.assertEqual(len(list((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))), 1)
        rec_ik_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_ik_ab["ok"], msg=rec_ik_ab)

    def test_pass16_review_hardening_regressions(self) -> None:
        ckpt_sl = ckpt._load_session_ledger_module()
        env_d = os.environ.copy()
        env_d["GIT_AUTHOR_NAME"] = "Test User"
        env_d["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
        env_d["GIT_COMMITTER_NAME"] = "Test User"
        env_d["GIT_COMMITTER_EMAIL"] = "test@example.invalid"

        # 1. With reflogs disabled, ambiguous `publishing_r` after rollback MUST NOT republish R (B1)!
        _git(self.repo, "config", "core.logAllRefUpdates", "false")
        reflog_dir = self.repo / ".git/logs"
        if reflog_dir.exists():
            shutil.rmtree(reflog_dir)
        sid_nr = "01b00170-nrlg-4000-8000-000000000001"
        _write_transcript(self.bucket, "nrlg.jsonl", sid_nr, self.repo, ["reflog disabled R"])
        base_nr = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_nr],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash("crash right after R"))
                if st == "after_r_publish_before_r_reconcile"
                else None,
            )
        jfiles = sorted((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))
        self.assertEqual(len(jfiles), 1)
        jd = json.loads(jfiles[0].read_text(encoding="utf-8"))
        jd.pop("r_published_confirmed", None)
        jd["stage"] = "publishing_r"
        jfiles[0].write_text(bc.canonical_json_dumps(jd), encoding="utf-8")
        _git(self.repo, "update-ref", "refs/heads/main", base_nr)
        rec_nr = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertFalse(rec_nr["ok"], msg=rec_nr)
        self.assertEqual(rec_nr["status"], "recovery_blocked_commit_r_superseded", msg=rec_nr)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), base_nr)
        rec_nr_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_nr_ab["ok"], msg=rec_nr_ab)
        _git(self.repo, "reset", "-q", "--hard", "HEAD")
        _git(self.repo, "clean", "-q", "-fd", "state")
        (self.repo / bc.SESSION_BINDINGS_REL_PATH).unlink(missing_ok=True)

        # 2. Duplicate native ID for an UNREVIEWED session created during binding write MUST block finalization (B5)!
        sid_ok = "01b00170-okun-4000-8000-000000000002"
        sid_unrev = "01b00170-unrv-4000-8000-000000000003"
        _write_transcript(self.bucket, "ok_sess.jsonl", sid_ok, self.repo, ["reviewed session"])
        _write_transcript(self.bucket, "unrev_a.jsonl", sid_unrev, self.repo, ["unreviewed A"])
        unrev_b = self.bucket / "unrev_b.jsonl"
        real_upd = ckpt_sl.update_session_bindings

        def add_unreviewed_dup(root_p: Path, ws_i: str, insps: Any) -> None:
            real_upd(root_p, ws_i, insps)
            _write_transcript(self.bucket, "unrev_b.jsonl", sid_unrev, self.repo, ["unreviewed B duplicate"])

        ckpt_sl.update_session_bindings = add_unreviewed_dup  # type: ignore[assignment]
        try:
            res_unrev_dup = ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_ok],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            ckpt_sl.update_session_bindings = real_upd
            unrev_b.unlink(missing_ok=True)
        self.assertFalse(res_unrev_dup["ok"], msg=res_unrev_dup)
        self.assertEqual(res_unrev_dup["status"], "r_published_verification_mismatch", msg=res_unrev_dup)
        rec_unrev = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_unrev["ok"], msg=rec_unrev)

        # 3. Holding Git ref lock through journal clearance catches same-branch rollback before clearance (B2)!
        sid_lk = "01b00170-lock-4000-8000-000000000004"
        _write_transcript(self.bucket, "lk_test.jsonl", sid_lk, self.repo, ["ref lock test"])
        base_lk = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        real_live_tip = ckpt._live_branch_tip

        def rollback_after_live_check(root_p: Path, bref: str) -> tuple[bool, str | None]:
            res = real_live_tip(root_p, bref)
            if res[0] and res[1] and res[1] != base_lk:
                _git(root_p, "update-ref", "refs/heads/main", base_lk)
            return res

        ckpt._live_branch_tip = rollback_after_live_check  # type: ignore[assignment]
        try:
            res_lk = ckpt.run_checkpoint(
                self.repo,
                review_sessions=[sid_lk],
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            ckpt._live_branch_tip = real_live_tip
        self.assertFalse(res_lk["ok"], msg=res_lk)
        self.assertEqual(res_lk["status"], "r_published_verification_mismatch", msg=res_lk)
        self.assertEqual(len(list((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))), 1)

    def test_pass17_review_hardening_regressions(self) -> None:
        # 1. Dereferencing ref lock blocks linked-worktree rollback of shared branch during journal clearance (B1)!
        wt_dir = Path(self._td.name) / "linked_wt"
        c1 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        (self.repo / "work/wt_lock.md").write_text("# WT Lock\n", encoding="utf-8")
        _git(self.repo, "add", "work/wt_lock.md")
        _git(self.repo, "commit", "-q", "-m", "docs(work): wt lock commit")
        c2 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "worktree", "add", "-q", "--detach", str(wt_dir), c1)
        try:
            with ckpt._locked_verified_branch_tip(self.repo, "refs/heads/main", c2) as (ok_lk, detail_lk, tip_lk):
                self.assertTrue(ok_lk, msg=detail_lk)
                self.assertEqual(tip_lk, c2)
                wt_rb = subprocess.run(
                    ["git", "-C", str(wt_dir), "update-ref", "refs/heads/main", c1],
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(wt_rb.returncode, 0, msg="Linked worktree modified shared branch while lock held!")
            self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/main").stdout.strip(), c2)
        finally:
            _git(self.repo, "worktree", "remove", "--force", str(wt_dir))

        # 2. Live K-only (--no-omp) clearance MUST detect concurrent branch rollback and retain journal (B3)!
        (self.repo / "work/k_only_live.md").write_text("# Live K-only guard\n", encoding="utf-8")
        base_ko = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        res_ko = ckpt.run_checkpoint(
            self.repo,
            paths=["work/k_only_live.md"],
            message="docs(work): live k-only guard",
            no_omp=True,
            fault_injector=lambda st: _git(self.repo, "update-ref", "refs/heads/main", base_ko)
            if st == "after_k_reconcile_before_r"
            else None,
        )
        self.assertFalse(res_ko["ok"], msg=res_ko)
        self.assertEqual(res_ko["status"], "k_published_post_hook_diverged", msg=res_ko)
        self.assertTrue(res_ko["recovery_required"], msg=res_ko)
        self.assertEqual(len(list((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))), 1)
        rec_ko_ab = ckpt.recover_checkpoint(self.repo, abandon_pending_ack=True, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_ko_ab["ok"], msg=rec_ko_ab)

    def test_pass18_review_hardening_regressions(self) -> None:
        # 1. Noisy reference-transaction hook filling stderr (>256 KB) MUST NOT deadlock _locked_verified_branch_tip (B3)!
        ref_tx_hook = self.repo / ".git/hooks/reference-transaction"
        ref_tx_hook.write_text(
            "#!/bin/sh\n"
            "python3 -c 'import sys; sys.stderr.write(\"X\" * 262144)' 2>&2\n",
            encoding="utf-8",
        )
        ref_tx_hook.chmod(0o755)
        tip = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        try:
            with ckpt._locked_verified_branch_tip(self.repo, "refs/heads/main", tip) as (ok_lk, detail_lk, live_lk):
                self.assertTrue(ok_lk, msg=detail_lk)
                self.assertEqual(live_lk, tip)
        finally:
            ref_tx_hook.unlink(missing_ok=True)

        # 2. Journal unlink PermissionError MUST propagate as CheckpointError instead of claiming completed (B4)!
        (self.repo / "work/perm_test.md").write_text("# Perm test\n", encoding="utf-8")
        jdir = self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR
        real_remove = ckpt._remove_journal

        def fail_unlink_perm(root_p: Path, tx: str) -> None:
            jdir.chmod(0o500)
            try:
                real_remove(root_p, tx)
            finally:
                jdir.chmod(0o700)

        ckpt._remove_journal = fail_unlink_perm  # type: ignore[assignment]
        try:
            with self.assertRaises(ckpt.CheckpointError) as ctx:
                ckpt.run_checkpoint(
                    self.repo,
                    paths=["work/perm_test.md"],
                    message="docs(work): perm unlink test",
                    no_omp=True,
                )
            self.assertIn("Failed to remove recovery journal", str(ctx.exception))
        finally:
            ckpt._remove_journal = real_remove
        rec_perm = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_perm["ok"], msg=rec_perm)

        # 3. No-update Commit R path MUST hold ref lock & reject concurrent rollback before journal clearance (B2)!
        sid_nu = "01b00180-nupd-4000-8000-000000000001"
        _write_transcript(self.bucket, "nupd.jsonl", sid_nu, self.repo, ["no-update R lock test"])
        res_obs1 = ckpt.run_checkpoint(
            self.repo,
            record_observations=True,
            no_new_knowledge=True,
            omp_sessions_dir=self.store,
            env={},
        )
        self.assertTrue(res_obs1["ok"], msg=res_obs1)
        prev_tip = _git(self.repo, "rev-parse", "HEAD~1").stdout.strip()
        cur_tip = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        real_live_tip = ckpt._live_branch_tip
        rolled = {"done": False}

        def rollback_before_nupd_lock(root_p: Path, bref: str) -> tuple[bool, str | None]:
            res = real_live_tip(root_p, bref)
            if not rolled["done"] and res[0] and res[1] == cur_tip:
                rolled["done"] = True
                _git(root_p, "update-ref", "refs/heads/main", prev_tip)
            return res

        ckpt._live_branch_tip = rollback_before_nupd_lock  # type: ignore[assignment]
        try:
            res_nupd = ckpt.run_checkpoint(
                self.repo,
                record_observations=True,
                no_new_knowledge=True,
                omp_sessions_dir=self.store,
                env={},
            )
        finally:
            ckpt._live_branch_tip = real_live_tip
            _git(self.repo, "update-ref", "refs/heads/main", cur_tip)
        self.assertFalse(res_nupd["ok"], msg=res_nupd)
        self.assertEqual(res_nupd["status"], "r_published_verification_mismatch", msg=res_nupd)
        self.assertEqual(len(list((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))), 1)

    def test_pass19_review_hardening_regressions(self) -> None:
        # 1. Both replies queued simultaneously (`start: ok\nprepare: ok\n`) MUST NEVER timeout (B1)!
        tip = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        for _ in range(5):
            with ckpt._locked_verified_branch_tip(self.repo, "refs/heads/main", tip) as (ok_lk, det_lk, live_lk):
                self.assertTrue(ok_lk, msg=det_lk)
                self.assertEqual(live_lk, tip)

        # 2. Stalled `reference-transaction` `prepared` hook timing out MUST clean up HEAD & branch lockfiles (B2)!
        ref_tx_hook = self.repo / ".git/hooks/reference-transaction"
        ref_tx_hook.write_text("#!/bin/sh\nif [ \"$1\" = \"prepared\" ]; then sleep 60; fi\n", encoding="utf-8")
        ref_tx_hook.chmod(0o755)
        real_select = ckpt.select.select

        def fast_select(r: Any, w: Any, x: Any, timeout: float = 0.0) -> Any:
            return real_select(r, w, x, min(timeout, 0.35))

        ckpt.select.select = fast_select  # type: ignore[assignment]
        try:
            with ckpt._locked_verified_branch_tip(self.repo, "refs/heads/main", tip) as (ok_to, det_to, _):
                self.assertFalse(ok_to)
                self.assertIn("handshake_timeout", det_to)
        finally:
            ckpt.select.select = real_select
            ref_tx_hook.unlink(missing_ok=True)
        locks_left = list((self.repo / ".git").rglob("*.lock"))
        self.assertEqual(locks_left, [], msg=f"Stale Git lockfiles left after timeout: {locks_left}")
        chk = _git(self.repo, "update-ref", "refs/heads/main", tip)
        self.assertEqual(chk.returncode, 0)

    def test_fix1_branch_switch_publication_race_prevented(self) -> None:
        base_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        tree_oid = _git(self.repo, "rev-parse", "HEAD^{tree}").stdout.strip()
        cand_oid = _git(self.repo, "commit-tree", tree_oid, "-p", base_oid, "-m", "race cand").stdout.strip()
        _git(self.repo, "branch", "other", base_oid)

        # 1A. Concurrent `git switch other` (at SAME OID as main) after pre-check MUST NOT publish to main OR other!
        real_sym = ckpt._current_head_symref
        switched = {"done": False}

        def switch_after_precheck(root_p: Path) -> str | None:
            res = real_sym(root_p)
            if not switched["done"] and res == "refs/heads/main":
                switched["done"] = True
                _git(root_p, "switch", "-q", "other")
            return res

        ckpt._current_head_symref = switch_after_precheck  # type: ignore[assignment]
        try:
            ok_pub, pub_err = ckpt._publish_branch_cas(
                self.repo, "refs/heads/main", cand_oid, base_oid, "checkpoint: race same oid"
            )
        finally:
            ckpt._current_head_symref = real_sym
        self.assertFalse(ok_pub, msg="Publication must refuse after concurrent switch to same-OID branch")
        self.assertIn("Active HEAD moved concurrently", pub_err)
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/main").stdout.strip(), base_oid)
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/other").stdout.strip(), base_oid)
        self.assertEqual(list((self.repo / ".git").rglob("*.lock")), [])

        # 1B. Concurrent `git switch other` (at DIFFERENT OID) after pre-check MUST NOT publish to main OR other!
        other_oid = _git(self.repo, "commit-tree", tree_oid, "-p", base_oid, "-m", "other tip").stdout.strip()
        _git(self.repo, "update-ref", "refs/heads/other", other_oid)
        _git(self.repo, "switch", "-q", "main")
        switched["done"] = False
        ckpt._current_head_symref = switch_after_precheck  # type: ignore[assignment]
        try:
            ok_pub2, _ = ckpt._publish_branch_cas(
                self.repo, "refs/heads/main", cand_oid, base_oid, "checkpoint: race diff oid"
            )
        finally:
            ckpt._current_head_symref = real_sym
        self.assertFalse(ok_pub2, msg="Publication must refuse after concurrent switch to different-OID branch")
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/main").stdout.strip(), base_oid)
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/other").stdout.strip(), other_oid)

        # 1C. Concurrent detach at SAME OID after pre-check MUST NOT publish!
        _git(self.repo, "switch", "-q", "main")
        detached = {"done": False}

        def detach_after_precheck(root_p: Path) -> str | None:
            res = real_sym(root_p)
            if not detached["done"] and res == "refs/heads/main":
                detached["done"] = True
                _git(root_p, "switch", "-q", "--detach", base_oid)
            return res

        ckpt._current_head_symref = detach_after_precheck  # type: ignore[assignment]
        try:
            ok_pub3, pub_err3 = ckpt._publish_branch_cas(
                self.repo, "refs/heads/main", cand_oid, base_oid, "checkpoint: race detach"
            )
        finally:
            ckpt._current_head_symref = real_sym
        self.assertFalse(ok_pub3, msg="Publication must refuse after concurrent detach at same OID")
        self.assertIn("Active HEAD moved concurrently", pub_err3)
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/main").stdout.strip(), base_oid)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), base_oid)

        # 1D. Concurrent `git switch` attempted DURING prepared lock window MUST be blocked by HEAD.lock!
        _git(self.repo, "switch", "-q", "main")
        _git(self.repo, "branch", "-f", "other", base_oid)
        sw_rc_file = Path(self._td.name) / "switch_during_prepare.rc"
        ref_tx_hook = self.repo / ".git/hooks/reference-transaction"
        ref_tx_hook.write_text(
            f'#!/bin/sh\nif [ "$1" = "prepared" ]; then\n'
            f'  git -C "{self.repo}" switch -q other 2>/dev/null\n'
            f'  echo $? > "{sw_rc_file}"\n'
            f'fi\nexit 0\n',
            encoding="utf-8",
        )
        ref_tx_hook.chmod(0o755)
        try:
            ok_pub4, pub_err4 = ckpt._publish_branch_cas(
                self.repo, "refs/heads/main", cand_oid, base_oid, "checkpoint: locked publish"
            )
        finally:
            ref_tx_hook.unlink(missing_ok=True)
        self.assertTrue(ok_pub4, msg=pub_err4)
        self.assertTrue(sw_rc_file.is_file())
        self.assertNotEqual(sw_rc_file.read_text(encoding="utf-8").strip(), "0", "git switch must be blocked while HEAD.lock is held")
        self.assertEqual(_git(self.repo, "symbolic-ref", "--quiet", "HEAD").stdout.strip(), "refs/heads/main")
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/main").stdout.strip(), cand_oid)
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/other").stdout.strip(), base_oid)

        # 1E. End-to-end `run_checkpoint` Commit K MUST refuse publication when switched concurrently after pre-check!
        tip_before_e2e = _git(self.repo, "rev-parse", "refs/heads/main").stdout.strip()
        _git(self.repo, "branch", "-f", "other", tip_before_e2e)
        (self.repo / "work/race_e2e.md").write_text("# Race E2E\n", encoding="utf-8")
        real_pub = ckpt._publish_branch_cas

        def pub_with_concurrent_switch(
            root_p: Path, bref: str, new_o: str, exp_o: str, msg: str
        ) -> tuple[bool, str]:
            sw_once = {"done": False}

            def _sym_inject(rp: Path) -> str | None:
                val = real_sym(rp)
                if not sw_once["done"] and val == bref:
                    sw_once["done"] = True
                    _git(rp, "switch", "-q", "other")
                return val

            ckpt._current_head_symref = _sym_inject  # type: ignore[assignment]
            try:
                return real_pub(root_p, bref, new_o, exp_o, msg)
            finally:
                ckpt._current_head_symref = real_sym

        ckpt._publish_branch_cas = pub_with_concurrent_switch  # type: ignore[assignment]
        try:
            with self.assertRaises(ckpt.CheckpointError) as ctx:
                ckpt.run_checkpoint(
                    self.repo,
                    paths=["work/race_e2e.md"],
                    message="docs(work): race e2e",
                    no_omp=True,
                )
            self.assertIn("Active HEAD moved concurrently", str(ctx.exception))
        finally:
            ckpt._publish_branch_cas = real_pub
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/main").stdout.strip(), tip_before_e2e)
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/other").stdout.strip(), tip_before_e2e)
        self.assertEqual(list((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json")), [])

    @unittest.skipUnless(os.name == "nt", "requires Windows process handles")
    def test_windows_stalled_ref_hook_releases_locks(self) -> None:
        import ctypes
        from ctypes import wintypes
        import shlex
        import time
        from unittest.mock import patch

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel.OpenProcess
        open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        open_process.restype = wintypes.HANDLE
        wait_process = kernel.WaitForSingleObject
        wait_process.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        wait_process.restype = wintypes.DWORD
        close_handle = kernel.CloseHandle
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL

        tip = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        tree = _git(self.repo, "rev-parse", "HEAD^{tree}").stdout.strip()
        candidate = _git(self.repo, "commit-tree", tree, "-p", tip, "-m", "stalled hook fixture").stdout.strip()
        pid_file = self.base / "hook.pid"
        sleeper = self.base / "stall.py"
        sleeper.write_text(
            "import os, sys, time\nfrom pathlib import Path\n"
            "Path(sys.argv[1]).write_text(str(os.getpid()), encoding='ascii')\ntime.sleep(60)\n",
            encoding="utf-8",
        )
        command = " ".join(shlex.quote(Path(arg).as_posix()) for arg in (sys.executable, sleeper, pid_file))
        hook = self.repo / ".git/hooks/reference-transaction"
        hook.write_bytes(f'#!/bin/sh\nif [ "$1" = prepared ]; then exec {command}; fi\n'.encode())
        read_line = ckpt._read_pipe_line_bounded
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            for publish in (False, True):
                with self.subTest(publish=publish):
                    pid_file.unlink(missing_ok=True)
                    calls = 0
                    handle = None

                    def stop_after_hook_starts(fd, buf, timeout_sec=10.0):
                        nonlocal calls, handle
                        calls += 1
                        if calls != 2:
                            return read_line(fd, buf, timeout_sec)
                        deadline = time.monotonic() + 10
                        while time.monotonic() < deadline:
                            try:
                                pid = pid_file.read_text(encoding="ascii")
                            except FileNotFoundError:
                                pid = ""
                            if pid.isdecimal():
                                handle = open_process(0x100000, False, int(pid))  # SYNCHRONIZE
                                self.assertTrue(handle, "Expected a live hook process")
                                return read_line(fd, buf, 0.05)
                            time.sleep(0.02)
                        self.fail("Reference transaction hook did not start")

                    try:
                        with patch.object(ckpt, "_read_pipe_line_bounded", stop_after_hook_starts):
                            if publish:
                                ok, detail = ckpt._publish_branch_cas(self.repo, "refs/heads/main", candidate,
                                                                      tip, "stalled hook fixture")
                            else:
                                with ckpt._locked_verified_branch_tip(self.repo, "refs/heads/main", tip) as result:
                                    ok, detail, _ = result
                        self.assertFalse(ok)
                        self.assertIn("handshake_timeout", detail)
                        self.assertTrue(handle)
                        self.assertEqual(wait_process(handle, 2000), 0, "Hook process survived cleanup")
                        self.assertEqual(list((self.repo / ".git").rglob("*.lock")), [])
                        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), tip)
                        self.assertIsNone(unrelated.poll(), "Unrelated process was terminated")
                    finally:
                        if handle:
                            close_handle(handle)
        finally:
            unrelated.terminate()
            unrelated.wait(timeout=5)

    @unittest.skipUnless(os.name == "posix", "requires POSIX process group signals")
    def test_fix5_stalled_hook_ignoring_sigterm_cleaned_up_without_touching_unrelated(self) -> None:
        tip = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        tree_oid = _git(self.repo, "rev-parse", "HEAD^{tree}").stdout.strip()
        cand_oid = _git(self.repo, "commit-tree", tree_oid, "-p", tip, "-m", "hook cleanup cand").stdout.strip()

        unrelated = subprocess.Popen(
            [sys.executable, "-B", "-c", "import time; time.sleep(60)"],
            start_new_session=True,
        )
        pid_lock_file = Path(self._td.name) / "hook_lock.pid"
        pid_pub_file = Path(self._td.name) / "hook_pub.pid"
        ref_tx_hook = self.repo / ".git/hooks/reference-transaction"
        real_select = ckpt.select.select

        def fast_select(r: Any, w: Any, x: Any, timeout: float = 0.0) -> Any:
            return real_select(r, w, x, min(timeout, 0.35))

        try:
            # 5A. `_locked_verified_branch_tip`: hook traps SIGTERM -> Git exits cleanly, hook MUST be SIGKILLed!
            ref_tx_hook.write_text(
                f'#!/bin/sh\ntrap "" TERM\nif [ "$1" = "prepared" ]; then\n'
                f'  echo $$ > "{pid_lock_file}"\n  sleep 60\nfi\n',
                encoding="utf-8",
            )
            ref_tx_hook.chmod(0o755)
            ckpt.select.select = fast_select  # type: ignore[assignment]
            with ckpt._locked_verified_branch_tip(self.repo, "refs/heads/main", tip) as (ok_lk, det_lk, _):
                self.assertFalse(ok_lk)
                self.assertIn("handshake_timeout", det_lk)
            self.assertTrue(pid_lock_file.is_file(), "Expected hook to start and write PID")
            hook_pid1 = int(pid_lock_file.read_text(encoding="utf-8").strip())
            with self.assertRaises(ProcessLookupError, msg=f"SIGTERM-ignoring hook PID {hook_pid1} survived!"):
                os.kill(hook_pid1, 0)
            self.assertEqual(list((self.repo / ".git").rglob("*.lock")), [])
            self.assertIsNone(unrelated.poll(), "Unrelated process must never be terminated")

            # 5B. `_publish_branch_cas`: hook traps SIGTERM -> Git exits cleanly, hook MUST be SIGKILLed, ref untouched!
            ref_tx_hook.write_text(
                f'#!/bin/sh\ntrap "" TERM\nif [ "$1" = "prepared" ]; then\n'
                f'  echo $$ > "{pid_pub_file}"\n  sleep 60\nfi\n',
                encoding="utf-8",
            )
            ref_tx_hook.chmod(0o755)
            ok_pub, det_pub = ckpt._publish_branch_cas(
                self.repo, "refs/heads/main", cand_oid, tip, "checkpoint: stalled hook"
            )
            self.assertFalse(ok_pub)
            self.assertIn("handshake_timeout", det_pub)
            self.assertTrue(pid_pub_file.is_file(), "Expected publish hook to start and write PID")
            hook_pid2 = int(pid_pub_file.read_text(encoding="utf-8").strip())
            with self.assertRaises(ProcessLookupError, msg=f"SIGTERM-ignoring publish hook PID {hook_pid2} survived!"):
                os.kill(hook_pid2, 0)
            self.assertEqual(list((self.repo / ".git").rglob("*.lock")), [])
            self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/main").stdout.strip(), tip)
            self.assertIsNone(unrelated.poll(), "Unrelated process must never be terminated")
        finally:
            ckpt.select.select = real_select
            ref_tx_hook.unlink(missing_ok=True)
            if unrelated.poll() is None:
                unrelated.terminate()
                try:
                    unrelated.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    unrelated.kill()
                    unrelated.wait(timeout=2.0)

    def test_fix6_macos_case_insensitive_repo_root_identity_and_containment(self) -> None:
        # Subdirectory and symlink-to-subdirectory MUST always be rejected regardless of filesystem casing!
        with self.assertRaises(ckpt.CheckpointError):
            ckpt._check_git_repo_ready(self.repo / "work")
        link_sub = Path(self._td.name) / "link_to_work"
        link_sub.symlink_to(self.repo / "work")
        with self.assertRaises(ckpt.CheckpointError):
            ckpt._check_git_repo_ready(link_sub)

        # Case-variant root on case-insensitive filesystems (e.g. macOS APFS) MUST succeed via filesystem identity!
        case_td = Path(self._td.name) / "case_root_check"
        case_td.mkdir(parents=True, exist_ok=True)
        real_case_repo = _create_repo(case_td / "secondbrain")
        alt_case_repo = case_td / "SecondBrain"
        is_case_insensitive = alt_case_repo.exists() and os.path.samefile(real_case_repo, alt_case_repo)
        if is_case_insensitive:
            st = ckpt.inspect_checkpoint_status(alt_case_repo)
            self.assertTrue(st["repo_ready"], msg=st)
            self.assertIsNone(st["repo_error"], msg=st)

            # Subdirectory under case-variant root MUST still be rejected!
            with self.assertRaises(ckpt.CheckpointError):
                ckpt._check_git_repo_ready(alt_case_repo / "work")

            # Escaping symlink inside case-variant root MUST still be rejected!
            outside = case_td / "outside_secret.md"
            outside.write_text("# Outside\n", encoding="utf-8")
            esc = real_case_repo / "work/escape_case.md"
            esc.symlink_to(outside)
            try:
                with self.assertRaises(bc.BrainError):
                    ckpt.run_checkpoint(
                        alt_case_repo,
                        paths=["work/escape_case.md"],
                        message="docs(work): escape",
                        no_omp=True,
                    )
            finally:
                esc.unlink(missing_ok=True)

            # End-to-end checkpoint with OMP session whose cwd uses on-disk casing MUST succeed via alt_case_repo!
            case_store = case_td / "omp_sessions"
            case_store.mkdir(parents=True, exist_ok=True)
            case_bucket = _bucket_dir(case_store, real_case_repo)
            sid_case = "01b00200-case-4000-8000-000000000001"
            _write_transcript(case_bucket, "case.jsonl", sid_case, real_case_repo, ["APFS case root checkpoint"])
            (real_case_repo / "work/case_note.md").write_text("# Case Root Note\n", encoding="utf-8")
            res_case = ckpt.run_checkpoint(
                alt_case_repo,
                paths=["work/case_note.md"],
                message="docs(work): apfs case-variant root test",
                review_sessions=[sid_case],
                omp_sessions_dir=case_store,
                env={},
            )
            self.assertTrue(res_case["ok"], msg=res_case)
            self.assertEqual(res_case["status"], "completed", msg=res_case)

    def test_closure_direct_head_symref_rejects_chained_branch_alias(self) -> None:
        base_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        tree_oid = _git(self.repo, "rev-parse", "HEAD^{tree}").stdout.strip()
        cand_oid = _git(self.repo, "commit-tree", tree_oid, "-p", base_oid, "-m", "alias race cand").stdout.strip()
        _git(self.repo, "symbolic-ref", "refs/heads/alias", "refs/heads/main")

        # A. Switching HEAD to chained alias `refs/heads/alias -> refs/heads/main` after pre-check MUST NOT publish!
        real_sym = ckpt._current_head_symref
        switched = {"done": False}

        def switch_to_alias_after_precheck(root_p: Path) -> str | None:
            res = real_sym(root_p)
            if not switched["done"] and res == "refs/heads/main":
                switched["done"] = True
                _git(root_p, "switch", "-q", "alias")
            return res

        ckpt._current_head_symref = switch_to_alias_after_precheck  # type: ignore[assignment]
        try:
            ok_pub, pub_err = ckpt._publish_branch_cas(
                self.repo, "refs/heads/main", cand_oid, base_oid, "checkpoint: alias race"
            )
        finally:
            ckpt._current_head_symref = real_sym
        self.assertFalse(ok_pub, msg="Publication must refuse when direct HEAD names chained alias")
        self.assertIn("refs/heads/alias", pub_err)
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/main").stdout.strip(), base_oid)
        self.assertEqual(list((self.repo / ".git").rglob("*.lock")), [])

        # B. Checked-out chained branch alias MUST also be rejected up front by `_check_git_repo_ready`!
        with self.assertRaises(ckpt.CheckpointError) as ctx:
            ckpt._check_git_repo_ready(self.repo)
        self.assertIn("chained symbolic branch ref", str(ctx.exception))
        _git(self.repo, "switch", "-q", "main")
        _git(self.repo, "symbolic-ref", "-d", "refs/heads/alias")

    def test_closure_ambiguous_commit_ack_preserves_recovery_journal(self) -> None:
        base_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        (self.repo / "work/ambig_ack.md").write_text("# Ambiguous Ack\n", encoding="utf-8")
        once_file = Path(self._td.name) / "ambig_hook_fired"
        ref_tx_hook = self.repo / ".git/hooks/reference-transaction"
        # On Commit K's `committed` phase, rewind main back to base_oid and kill parent git before `commit: ok`!
        ref_tx_hook.write_text(
            f'#!/bin/sh\n'
            f'if [ "$1" = "committed" ] && [ ! -e "{once_file}" ]; then\n'
            f'  : > "{once_file}"\n'
            f'  git -C "{self.repo}" update-ref --no-deref refs/heads/main "{base_oid}"\n'
            f'  kill -KILL "$PPID"\n'
            f'fi\nexit 0\n',
            encoding="utf-8",
        )
        ref_tx_hook.chmod(0o755)
        try:
            with self.assertRaises(ckpt.CheckpointError) as ctx:
                ckpt.run_checkpoint(
                    self.repo,
                    paths=["work/ambig_ack.md"],
                    message="docs(work): ambiguous ack test",
                    no_omp=True,
                )
            self.assertIn("recovery journal preserved", str(ctx.exception))
        finally:
            ref_tx_hook.unlink(missing_ok=True)

        # Branch is back at base_oid, yet reflog proves commit_k_oid was published and recovery journal MUST remain!
        self.assertEqual(_git(self.repo, "rev-parse", "refs/heads/main").stdout.strip(), base_oid)
        journals = list((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json"))
        self.assertEqual(len(journals), 1, msg="Recovery journal must be preserved after lost commit acknowledgement")
        jdata = json.loads(journals[0].read_text(encoding="utf-8"))
        self.assertEqual(jdata["stage"], "publishing_k")
        commit_k_oid = jdata["commit_k_oid"]
        self.assertTrue(commit_k_oid and commit_k_oid != base_oid)
        reflog_oids = _git(self.repo, "rev-list", "-g", "--format=%H", "refs/heads/main").stdout.splitlines()
        self.assertIn(commit_k_oid, [ln.strip() for ln in reflog_oids])

    def test_phase4b_commit_d_guards_and_hook_local_only_env(self) -> None:
        # 1. Manual `--path dashboard/index.html` rejects arbitrary HTML AND rejects combining with knowledge paths.
        (self.repo / "work/p4b_note.md").write_text("# P4B Note\n", encoding="utf-8")
        (self.repo / bc.DASHBOARD_REL_PATH).write_text("<!DOCTYPE html><title>Arbitrary</title><body>Custom</body>\n", encoding="utf-8")
        with self.assertRaises(ckpt.CheckpointError) as ctx_combo:
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/p4b_note.md", bc.DASHBOARD_REL_PATH],
                message="docs(work): combo rejected",
                no_omp=True,
            )
        self.assertIn("Commit D", str(ctx_combo.exception))
        with self.assertRaises(ckpt.CheckpointError) as ctx_arb:
            ckpt.run_checkpoint(
                self.repo,
                paths=[bc.DASHBOARD_REL_PATH],
                message="docs(dashboard): arbitrary rejected",
                no_omp=True,
            )
        self.assertIn("arbitrary or modified", str(ctx_arb.exception))
        (self.repo / bc.DASHBOARD_REL_PATH).unlink(missing_ok=True)

        # 2. Manually invoked pre-commit/commit-msg/post-commit hooks receive local-only Git env restrictions.
        hooks_dir = self.base / "p4b_hooks"
        hooks_dir.mkdir(exist_ok=True)
        env_log = self.base / "p4b_hook_env.log"
        for hname in ("pre-commit", "commit-msg", "post-commit"):
            hp = hooks_dir / hname
            hp.write_text(
                f"#!/bin/sh\necho \"{hname}|${{GIT_ALLOW_PROTOCOL-UNSET}}|${{GIT_NO_LAZY_FETCH-UNSET}}|${{GIT_TERMINAL_PROMPT-UNSET}}\" >> '{env_log}'\nexit 0\n",
                encoding="utf-8",
            )
            hp.chmod(0o755)
        _git(self.repo, "config", "core.hooksPath", str(hooks_dir))
        try:
            res_ok = ckpt.run_checkpoint(
                self.repo,
                paths=["work/p4b_note.md"],
                message="docs(work): verify hook env and commit D",
                no_omp=True,
            )
            self.assertTrue(res_ok["ok"], msg=res_ok)
            self.assertEqual(res_ok["dashboard_status"], "committed")
            self.assertIsNotNone(res_ok["commit_d"])
            lines = env_log.read_text(encoding="utf-8").splitlines()
            # Both Commit K and Commit D invoke pre-commit, commit-msg, post-commit -> 6 lines.
            self.assertEqual(len(lines), 6, msg=lines)
            for ln in lines:
                _, allow_p, lazy_f, term_p = ln.split("|")
                self.assertEqual(allow_p, "")
                self.assertEqual(lazy_f, "1")
                self.assertEqual(term_p, "0")

            # 3. Mutating pre-commit hook on Commit D is refused cleanly without invalidating Commit K!
            pre_hp = hooks_dir / "pre-commit"
            pre_hp.write_text(
                "#!/bin/sh\n"
                "if git diff --cached --name-only | grep -q '^dashboard/index.html$'; then\n"
                "  blob=$(printf '<!DOCTYPE html><title>Injected</title><body>Hack</body>' | git hash-object -w --stdin)\n"
                "  git update-index --cacheinfo 100644 \"$blob\" dashboard/index.html\n"
                "fi\nexit 0\n",
                encoding="utf-8",
            )
            pre_hp.chmod(0o755)
            (self.repo / "work/p4b_note2.md").write_text("# P4B Note 2\n", encoding="utf-8")
            res_mut = ckpt.run_checkpoint(
                self.repo,
                paths=["work/p4b_note2.md"],
                message="docs(work): K survives mutating Commit D hook",
                no_omp=True,
            )
            self.assertTrue(res_mut["ok"], msg=res_mut)
            self.assertIsNotNone(res_mut["commit_k"])
            self.assertIsNone(res_mut["commit_d"])
            self.assertEqual(res_mut["dashboard_status"], "failed_stale")
            self.assertTrue(any("modified isolated Commit D index" in w for w in res_mut.get("warnings", [])), msg=res_mut)
        finally:
            _git(self.repo, "config", "--unset", "core.hooksPath")


    def test_phase4b_final_commit_d_hardening_and_recovery(self) -> None:
        # 1. Finding #5: Configured Git clean filter MUST NOT alter committed Commit D or manual dashboard blob!
        _git(self.repo, "config", "filter.dashcorrupt.clean", "sed 's/Dashboard/FILTERED_CORRUPT/g'")
        (self.repo / ".gitattributes").write_text("dashboard/index.html filter=dashcorrupt\n", encoding="utf-8")
        _git(self.repo, "add", ".gitattributes")
        _git(self.repo, "commit", "-q", "-m", "chore(test): add clean filter on dashboard")
        (self.repo / "work/filter_test.md").write_text("# Filter Test\n", encoding="utf-8")
        res_f = ckpt.run_checkpoint(
            self.repo, paths=["work/filter_test.md"], message="docs(work): test no-filter Commit D", no_omp=True
        )
        self.assertTrue(res_f["ok"], msg=res_f)
        self.assertEqual(res_f["dashboard_status"], "committed")
        self.assertIsNotNone(res_f["commit_d"])
        committed_blob = _git(self.repo, "show", f"{res_f['commit_d']}:dashboard/index.html").stdout
        self.assertNotIn("FILTERED_CORRUPT", committed_blob)
        self.assertEqual(committed_blob.encode("utf-8"), (self.repo / bc.DASHBOARD_REL_PATH).read_bytes())
        _git(self.repo, "config", "--unset", "filter.dashcorrupt.clean")

        # 2. Finding #7: commit-msg hook mutating iso_index_d MUST be rejected by Commit D while K persists!
        hooks_dir = self.base / "p4b_final_hooks"
        hooks_dir.mkdir(exist_ok=True)
        cmsg_hp = hooks_dir / "commit-msg"
        cmsg_hp.write_text(
            "#!/bin/sh\n"
            "if git diff --cached --name-only | grep -q '^dashboard/index.html$'; then\n"
            "  blob=$(printf '<!DOCTYPE html><title>MsgMut</title><body>Hack</body>' | git hash-object -w --stdin)\n"
            "  git update-index --cacheinfo 100644 \"$blob\" dashboard/index.html\n"
            "fi\nexit 0\n",
            encoding="utf-8",
        )
        cmsg_hp.chmod(0o755)
        _git(self.repo, "config", "core.hooksPath", str(hooks_dir))
        try:
            (self.repo / "work/msg_mut.md").write_text("# Msg Hook Mut\n", encoding="utf-8")
            res_mm = ckpt.run_checkpoint(
                self.repo, paths=["work/msg_mut.md"], message="docs(work): K survives commit-msg index tamper", no_omp=True
            )
            self.assertTrue(res_mm["ok"], msg=res_mm)
            self.assertIsNotNone(res_mm["commit_k"])
            self.assertIsNone(res_mm["commit_d"])
            self.assertEqual(res_mm["dashboard_status"], "failed_stale")
            self.assertTrue(any("commit message hook modified isolated Commit D index" in w for w in res_mm.get("warnings", [])), msg=res_mm)
        finally:
            _git(self.repo, "config", "--unset", "core.hooksPath")

        # 3. Finding #6: Post-publication Commit D failure MUST report published commit_d AND recover cleanly
        #    without disturbing unrelated staged work or Commit K!
        (self.repo / "work/unrelated_staged_d.md").write_text("# Staged before D fault\n", encoding="utf-8")
        _git(self.repo, "add", "work/unrelated_staged_d.md")
        unrel_oid = _git(self.repo, "rev-parse", ":work/unrelated_staged_d.md").stdout.strip()
        (self.repo / "work/d_post_fault.md").write_text("# D post-publish fault\n", encoding="utf-8")

        def _fail_after_d_pub(stage: str) -> None:
            if stage == "after_d_publish_before_d_reconcile":
                raise OSError("simulated disk write failure after Commit D publish")

        res_dp = ckpt.run_checkpoint(
            self.repo,
            paths=["work/d_post_fault.md"],
            message="docs(work): test post-publish Commit D recovery",
            no_omp=True,
            fault_injector=_fail_after_d_pub,
        )
        self.assertTrue(res_dp["ok"], msg=res_dp)
        self.assertIsNotNone(res_dp["commit_k"])
        self.assertIsNotNone(res_dp["commit_d"])
        self.assertEqual(res_dp["dashboard_status"], "committed_reconcile_pending")
        self.assertTrue(res_dp["dashboard"]["committed"])
        self.assertTrue(ckpt.inspect_checkpoint_status(self.repo)["recovery_required"])

        rec_d = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_d["ok"], msg=rec_d)
        self.assertEqual(rec_d["recovered_transactions"][0]["action"], "reconciled_published_commit_d")
        self.assertFalse(ckpt.inspect_checkpoint_status(self.repo)["recovery_required"])
        self.assertEqual(_git(self.repo, "rev-parse", ":work/unrelated_staged_d.md").stdout.strip(), unrel_oid)
        self.assertEqual(_git(self.repo, "status", "--porcelain", "--", bc.DASHBOARD_REL_PATH).stdout.strip(), "")
        _git(self.repo, "reset", "-q", "HEAD", "--", "work/unrelated_staged_d.md")
        (self.repo / "work/unrelated_staged_d.md").unlink(missing_ok=True)

        # 4. Minor recovery warning check: K/R recovery finishing with stale dashboard MUST emit stale warning!
        sid_rw = "01b004b0-warn-4000-8000-000000000001"
        _write_transcript(self.bucket, "rw.jsonl", sid_rw, self.repo, ["warn check"])
        (self.repo / "work/rec_warn.md").write_text("# Recovery warning check\n", encoding="utf-8")
        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                self.repo,
                paths=["work/rec_warn.md"],
                message="docs(work): crash before R for recovery warning",
                review_sessions=[sid_rw],
                omp_sessions_dir=self.store,
                env={},
                fault_injector=lambda st: (_ for _ in ()).throw(ckpt.FaultInjectedCrash(st))
                if st == "after_k_reconcile_before_r"
                else None,
            )
        rec_w = ckpt.recover_checkpoint(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(rec_w["ok"], msg=rec_w)
        self.assertTrue(any("Recovery finished without mutating dashboard/index.html" in w for w in rec_w.get("warnings", [])), msg=rec_w)









if __name__ == "__main__":
    unittest.main()
