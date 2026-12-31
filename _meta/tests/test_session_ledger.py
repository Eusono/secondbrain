#!/usr/bin/env python3
"""Comprehensive tests for `_meta/session-ledger.py` (Phase 3C).

Covers:
- Session discovery, narrow verified store, bucket collisions, foreign workspace rejection
- Older/newer/equal/backdated timestamp isolation (no timestamp-watermark bug)
- Appended tails, same-size/same-mtime rewrites, truncation, torn/malformed JSONL,
  compaction/externalization/branch-ambiguity trust boundaries, mutable title slots
- Full native IDs, duplicate native ID detection, forks vs subagents, companion edit logs
- Missing, unavailable, permission-denied, symlinked, custom, and incomplete stores
- Immutable content-addressed receipts, deduplication, privacy/closed-key enforcement
- Compatible/conflicting predecessor DAGs, cross-machine Git merge reconciliation
- Observations that cannot be resolved by offset alone (with/without local source)
- Missing/unreachable knowledge commits, rewritten history, receipt-only cherry-picks,
  shallow clones, uncommitted/staged receipts never counting as acknowledgement
- Restored transcript rebinding & prefix verification
- Workspace identity initialization, relocation, and conflict detection
"""

from __future__ import annotations

import hashlib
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


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, META_DIR / filename)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sl = _load_module("test_mod_session_ledger", "session-ledger.py")
ckpt = _load_module("test_mod_brain_checkpoint", "brain-checkpoint.py")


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
    "_meta/brain-health.py",
    "_meta/brain-search.py",
    "_meta/brain_search_windows.py",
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


def _create_starter_repo(dst: Path) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    for rel in STARTER_FILES:
        src = REPO_ROOT / rel
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            target.symlink_to(os.readlink(src))
        else:
            shutil.copy2(src, target)
    _git(dst, "init", "-q", "-b", "main")
    _git(dst, "config", "user.name", "Test User")
    _git(dst, "config", "user.email", "test@example.invalid")
    _git(dst, "add", "--", *STARTER_FILES)
    _git(dst, "commit", "-q", "-m", "chore(test): synthetic starter snapshot")
    return dst.resolve()


def _bucket_dir(store: Path, workspace_root: Path) -> Path:
    root_real = workspace_root.resolve()
    home_real = Path.home().resolve()
    names = sl._candidate_bucket_names(workspace_root, root_real, home_real)
    bdir = store / names[0]
    bdir.mkdir(parents=True, exist_ok=True)
    return bdir


def _make_title_slot(title: str, total_len: int = 256) -> bytes:
    base = {"type": "title", "v": 1, "title": title, "source": "auto", "updatedAt": "2026-12-10T10:00:00Z", "pad": ""}
    raw = json.dumps(base, separators=(",", ":")).encode("utf-8") + b"\n"
    pad_needed = max(0, total_len - len(raw))
    base["pad"] = " " * pad_needed
    out = json.dumps(base, separators=(",", ":")).encode("utf-8") + b"\n"
    assert len(out) == total_len
    return out


def _write_omp_transcript(
    bucket: Path,
    filename: str,
    *,
    session_id: str,
    cwd: Path,
    messages: list[str],
    title: str | None = None,
    parent_session: str | None = None,
    extra_header: dict[str, object] | None = None,
    extra_records: list[dict[str, object]] | None = None,
    raw_tail: bytes = b"",
    version: int = 3,
) -> Path:
    lines: list[bytes] = []
    if title is not None:
        lines.append(_make_title_slot(title))
    hdr: dict[str, object] = {
        "type": "session",
        "version": version,
        "id": session_id,
        "timestamp": "2026-12-10T10:00:00Z",
        "cwd": str(cwd.resolve()),
    }
    if parent_session is not None:
        hdr["parentSession"] = parent_session
    if extra_header:
        hdr.update(extra_header)
    lines.append((json.dumps(hdr, separators=(",", ":")) + "\n").encode("utf-8"))
    prev_id: str | None = None
    for idx, msg in enumerate(messages, start=1):
        rec_id = f"m{idx}"
        rec = {
            "type": "message",
            "id": rec_id,
            "parentId": prev_id,
            "timestamp": f"2026-12-10T10:00:{idx:02d}Z",
            "role": "user" if idx % 2 == 1 else "assistant",
            "content": msg,
        }
        prev_id = rec_id
        lines.append((json.dumps(rec, separators=(",", ":")) + "\n").encode("utf-8"))
    for er in extra_records or ():
        lines.append((json.dumps(er, separators=(",", ":")) + "\n").encode("utf-8"))
    content = b"".join(lines) + raw_tail
    fp = bucket / filename
    fp.write_bytes(content)
    return fp


def _commit_receipt(
    repo: Path,
    *,
    ws_id: str,
    session_id: str,
    boundary: sl.PrefixBoundary,
    knowledge_commit: str,
    prev_sha: str | None = None,
    prev_boundary: sl.PrefixBoundary | None = None,
    outcome: str = "persisted",
    reconciled: list[str] | None = None,
    commit_msg: str = "chore(test): add receipt",
) -> tuple[str, str, Path]:
    obj_fmt, _ = bc.git_object_format(repo)
    assert obj_fmt is not None
    _, digest, raw = sl.build_receipt_payload(
        workspace_id=ws_id,
        source_namespace="omp",
        session_id=session_id,
        previous_receipt_sha256=prev_sha,
        previous_boundary=prev_boundary,
        reviewed_boundary=boundary,
        knowledge_commit=knowledge_commit,
        git_object_format=obj_fmt,
        review_outcome=outcome,
        reconciled_receipt_sha256s=reconciled or (),
    )
    rel = f"{bc.SESSION_REVIEWS_REL_DIR}/{digest}.json"
    rp = repo / rel
    rp.write_bytes(raw)
    _git(repo, "add", "--", rel)
    _git(repo, "commit", "-q", "-m", commit_msg)
    commit_oid = _git(repo, "rev-parse", "HEAD").stdout.strip()
    return digest, commit_oid, rp


def _commit_observation(repo: Path, *, ws_id: str, session_id: str, boundary: sl.PrefixBoundary) -> tuple[str, Path]:
    _, digest, raw = sl.build_observation_payload(
        workspace_id=ws_id,
        source_namespace="omp",
        session_id=session_id,
        observed_boundary=boundary,
    )
    rel = f"{bc.SESSION_OBSERVATIONS_REL_DIR}/{digest}.json"
    op = repo / rel
    op.write_bytes(raw)
    _git(repo, "add", "--", rel)
    _git(repo, "commit", "-q", "-m", "chore(test): add observation")
    return digest, op


class SessionCorrectnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)
        self.repo = _create_starter_repo(self.base / "brain")
        self.store = self.base / "omp_sessions"
        self.store.mkdir()
        self.bucket = _bucket_dir(self.store, self.repo)

    def tearDown(self) -> None:
        self._td.cleanup()

    @unittest.skipUnless(os.name == "nt", "requires Windows locks and junctions")
    def test_windows_lock_contention_and_junction_rejection(self) -> None:
        lock = self.repo / "local/locks/session-bindings.lock"
        child = (
            "import sys; from pathlib import Path; import brain_common as bc\n"
            "try:\n"
            "    with bc.FileLock(Path(sys.argv[1]), timeout_seconds=0.1): pass\n"
            "except bc.LockError as exc:\n"
            "    if str(exc).startswith('Timed out'): sys.exit(42)\n"
            "    raise\n"
        )
        args = [sys.executable, "-c", child, str(lock)]
        with bc.FileLock(lock):
            self.assertEqual(subprocess.run(args, cwd=REPO_ROOT / "_meta").returncode, 42)
        subprocess.run(args, cwd=REPO_ROOT / "_meta", check=True)

        sid = "01a00001-aaaa-4000-8000-000000000001"
        self.bucket.rmdir()
        outside = self.base / "outside"
        outside.mkdir()
        _write_omp_transcript(outside, "outside.jsonl", session_id=sid, cwd=self.repo, messages=["outside"])
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(self.bucket), str(outside)],
                       check=True, capture_output=True)
        discovery = sl.discover_omp_sessions(self.repo, omp_sessions_dir=self.store, env={})
        self.assertNotIn(sid, discovery.sessions)
        self.assertTrue(any("Rejected unsafe symlink workspace bucket" in msg for msg in discovery.warnings))

        alias = self.base / "store-junction"
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(self.store)],
                       check=True, capture_output=True)
        for unsafe_store in (alias, alias / self.bucket.name):
            with self.subTest(unsafe_store=unsafe_store):
                report = sl.discover_omp_sessions(self.repo, omp_sessions_dir=unsafe_store, env={})
                self.assertEqual(report.store_status, "unsafe_symlink_store")
                self.assertFalse(report.sessions)

    @unittest.skipUnless(os.name == "nt", "requires native Windows")
    def test_windows_checkpoint_and_recovery_fail_before_writes(self) -> None:
        for operation in (ckpt.run_checkpoint, ckpt.recover_checkpoint):
            with self.subTest(operation=operation.__name__):
                with self.assertRaisesRegex(ckpt.CheckpointError, "not supported on native Windows"):
                    operation(self.repo)
        self.assertFalse((self.repo / "local").exists())
        self.assertFalse((self.repo / bc.WORKSPACE_REL_PATH).exists())

    def test_timestamp_isolation_and_acknowledging_b_leaves_a_pending(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init workspace")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

        f_a = _write_omp_transcript(self.bucket, "a.jsonl", session_id="01a00001-aaaa-4000-8000-000000000001", cwd=self.repo, messages=["msg A"])
        f_b = _write_omp_transcript(self.bucket, "b.jsonl", session_id="01a00001-bbbb-4000-8000-000000000002", cwd=self.repo, messages=["msg B"])
        f_c = _write_omp_transcript(self.bucket, "c.jsonl", session_id="01a00001-cccc-4000-8000-000000000003", cwd=self.repo, messages=["msg C"])
        f_back = _write_omp_transcript(self.bucket, "back.jsonl", session_id="01a00001-dddd-4000-8000-000000000004", cwd=self.repo, messages=["msg backdated"])

        # Set older / equal / newer / heavily backdated timestamps.
        os.utime(f_a, (1_700_000_100, 1_700_000_100))
        os.utime(f_b, (1_700_000_200, 1_700_000_200))
        os.utime(f_c, (1_700_000_200, 1_700_000_200))  # equal mtime to B
        os.utime(f_back, (1_600_000_000, 1_600_000_000))  # backdated far earlier

        # Acknowledge ONLY Session B (using full native ID!).
        b_bytes = f_b.read_bytes()
        _commit_receipt(
            self.repo,
            ws_id=ws_id,
            session_id="01a00001-bbbb-4000-8000-000000000002",
            boundary=sl.PrefixBoundary(len(b_bytes), bc.sha256_bytes(b_bytes)),
            knowledge_commit=k_oid,
        )

        rep = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        by_sid = {s["session_id"]: s for s in rep["sessions"]}
        self.assertEqual(by_sid["01a00001-bbbb-4000-8000-000000000002"]["status"], "reviewed_verified")
        self.assertFalse(by_sid["01a00001-bbbb-4000-8000-000000000002"]["needs_review"])
        for pending_sid in (
            "01a00001-aaaa-4000-8000-000000000001",
            "01a00001-cccc-4000-8000-000000000003",
            "01a00001-dddd-4000-8000-000000000004",
        ):
            self.assertEqual(by_sid[pending_sid]["status"], "pending_source_available", msg=pending_sid)
            self.assertTrue(by_sid[pending_sid]["needs_review"], msg=pending_sid)

    def test_appended_tail_same_size_mtime_rewrite_truncation_and_mutable_title_slot(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init workspace")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

        sid = "01a00002-1111-4000-8000-000000000001"
        fp = _write_omp_transcript(
            self.bucket,
            "s1.jsonl",
            session_id=sid,
            cwd=self.repo,
            title="Initial Title",
            messages=["ALPHA_TOKEN_0001"],
        )
        orig_bytes = fp.read_bytes()
        orig_st = fp.stat()
        _commit_receipt(
            self.repo,
            ws_id=ws_id,
            session_id=sid,
            boundary=sl.PrefixBoundary(len(orig_bytes), bc.sha256_bytes(orig_bytes)),
            knowledge_commit=k_oid,
        )

        # 1. Exact match -> reviewed_verified.
        rep0 = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(rep0["sessions"][0]["status"], "reviewed_verified")

        # 2. Appended tail remains unacknowledged!
        tail = (json.dumps({"type": "message", "id": "m2", "parentId": "m1", "content": "new tail"}) + "\n").encode("utf-8")
        fp.write_bytes(orig_bytes + tail)
        rep_tail = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(rep_tail["sessions"][0]["status"], "new_unreviewed_tail")
        self.assertEqual(rep_tail["sessions"][0]["unreviewed_tail_bytes"], len(tail))
        self.assertTrue(rep_tail["sessions"][0]["prefix_verified"])

        # 3. Same-size AND same-mtime rewrite of reviewed prefix MUST be detected!
        rewritten = orig_bytes.replace(b"ALPHA_TOKEN_0001", b"OMEGA_TOKEN_9999")
        self.assertEqual(len(rewritten), len(orig_bytes))
        fp.write_bytes(rewritten)
        os.utime(fp, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        rep_rw = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(rep_rw["sessions"][0]["status"], "pending_source_available")
        self.assertFalse(rep_rw["sessions"][0]["prefix_verified"])
        self.assertEqual(rep_rw["sessions"][0]["prefix_verify_detail"], "prefix_sha256_mismatch")

        # 4. Mutable title slot update (same 256-byte size, same mtime) MUST NOT be silently ignored!
        new_title_slot = _make_title_slot("Updated Title")
        self.assertEqual(len(new_title_slot), 256)
        title_mutated = new_title_slot + orig_bytes[256:]
        self.assertEqual(len(title_mutated), len(orig_bytes))
        fp.write_bytes(title_mutated)
        os.utime(fp, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        rep_title = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(rep_title["sessions"][0]["status"], "pending_source_available")
        self.assertFalse(rep_title["sessions"][0]["prefix_verified"])
        self.assertEqual(rep_title["sessions"][0]["prefix_verify_detail"], "prefix_sha256_mismatch")

        # 5. Truncation below reviewed offset MUST be detected!
        first_two_lines = orig_bytes.splitlines(keepends=True)[:2]
        fp.write_bytes(b"".join(first_two_lines))
        rep_trunc = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertFalse(rep_trunc["sessions"][0]["prefix_verified"])
        self.assertEqual(rep_trunc["sessions"][0]["prefix_verify_detail"], "boundary_offset_out_of_range")

    def test_torn_malformed_compaction_and_branch_ambiguity_boundaries(self) -> None:
        # 1. Torn JSONL tail (no trailing newline) -> trusted_offset stops before torn tail.
        sid_torn = "01a00003-1111-4000-8000-000000000001"
        f_torn = _write_omp_transcript(
            self.bucket, "torn.jsonl", session_id=sid_torn, cwd=self.repo, messages=["good"], raw_tail=b'{"type":"message","partial":'
        )
        # 2. Malformed JSON line mid-stream -> stops before malformed record.
        sid_bad = "01a00003-2222-4000-8000-000000000002"
        _write_omp_transcript(
            self.bucket, "bad.jsonl", session_id=sid_bad, cwd=self.repo, messages=["good"], raw_tail=b"{not-json}\n"
        )
        # 3. Compaction record mid-stream -> trusted_offset stops BEFORE compaction!
        sid_comp = "01a00003-3333-4000-8000-000000000003"
        _write_omp_transcript(
            self.bucket,
            "comp.jsonl",
            session_id=sid_comp,
            cwd=self.repo,
            messages=["before compaction"],
            extra_records=[{"type": "compaction", "id": "c1", "parentId": "m1", "summary": "compacted"}],
        )
        # 4. Intra-transcript branch ambiguity (two records sharing parentId="m1").
        sid_br = "01a00003-4444-4000-8000-000000000004"
        _write_omp_transcript(
            self.bucket,
            "branch.jsonl",
            session_id=sid_br,
            cwd=self.repo,
            messages=["root", "child1"],
            extra_records=[{"type": "message", "id": "m3", "parentId": "m1", "content": "conflicting sibling branch"}],
        )

        cap = sl.capture_review_boundaries(self.repo, omp_sessions_dir=self.store, env={})
        by_sid = {c["session_id"]: c for c in cap["captured"]}

        for sid in (sid_torn, sid_bad, sid_comp, sid_br):
            self.assertIn(sid, by_sid, msg=sid)
            self.assertTrue(by_sid[sid]["partial_due_to_trust_limits"], msg=sid)
            self.assertTrue(by_sid[sid]["trust_limit_reasons"], msg=sid)
            self.assertLess(by_sid[sid]["reviewed_boundary"]["byte_offset"], by_sid[sid]["file_size"], msg=sid)

        # Attempting to verify a boundary extending into the torn tail MUST fail.
        ok_bad, reason, _ = sl.verify_transcript_boundary(
            f_torn,
            root_real=self.repo,
            expected_session_id=sid_torn,
            boundary=sl.PrefixBoundary(f_torn.stat().st_size, bc.sha256_bytes(f_torn.read_bytes())),
        )
        self.assertFalse(ok_bad)
        self.assertIn("malformed_or_torn", reason)

    def test_duplicate_ids_forks_bucket_collisions_exclusions_and_env_validation(self) -> None:
        # 1. Duplicate native ID across two files -> quarantined!
        dup_sid = "01a00004-dupl-4000-8000-000000000001"
        _write_omp_transcript(self.bucket, "dup1.jsonl", session_id=dup_sid, cwd=self.repo, messages=["copy 1"])
        _write_omp_transcript(self.bucket, "dup2.jsonl", session_id=dup_sid, cwd=self.repo, messages=["copy 2"])

        # 2. Forked top-level session (independent!) vs parent session.
        parent_sid = "01a00004-pare-4000-8000-000000000002"
        fork_sid = "01a00004-fork-4000-8000-000000000003"
        f_parent = _write_omp_transcript(self.bucket, "parent.jsonl", session_id=parent_sid, cwd=self.repo, messages=["parent"])
        _write_omp_transcript(self.bucket, "fork.jsonl", session_id=fork_sid, cwd=self.repo, parent_session=parent_sid, messages=["forked"])

        # 3. Foreign workspace transcript placed in the SAME colliding bucket!
        foreign_ws = self.base / "other-workspace"
        foreign_ws.mkdir()
        _write_omp_transcript(
            self.bucket, "foreign.jsonl", session_id="01a00004-fore-4000-8000-000000000004", cwd=foreign_ws, messages=["foreign"]
        )

        # 4. Companion edit logs, subagents, subdirs, and unsafe symlinks MUST be excluded.
        (self.bucket / "changes.jsonl").write_text('{"change":1}\n', encoding="utf-8")
        (self.bucket / "session.edit.jsonl").write_text('{"edit":1}\n', encoding="utf-8")
        (self.bucket / "worker.subagent.jsonl").write_text('{"type":"session","id":"sub1","cwd":"' + str(self.repo) + '"}\n', encoding="utf-8")
        _write_omp_transcript(
            self.bucket,
            "sub_header.jsonl",
            session_id="01a00004-suba-4000-8000-000000000005",
            cwd=self.repo,
            extra_header={"isSubagent": True, "parentTask": "t1"},
            messages=["subagent"],
        )
        sub_dir = self.bucket / "parent_subdir"
        sub_dir.mkdir()
        _write_omp_transcript(sub_dir, "ChildAgent.jsonl", session_id="01a00004-subd-4000-8000-000000000006", cwd=self.repo, messages=["nested"])
        (sub_dir / "changes.jsonl").write_text("{}\n", encoding="utf-8")

        ext_file = self.base / "external.jsonl"
        ext_file.write_text('{"type":"session","id":"ext","cwd":"' + str(self.repo) + '"}\n', encoding="utf-8")
        (self.bucket / "symlink_escape.jsonl").symlink_to(ext_file)

        # 5. Valid PI_SESSION_ID / PI_SESSION_FILE identifies current session without mtime fallback.
        disc = sl.discover_omp_sessions(
            self.repo,
            omp_sessions_dir=self.store,
            env={"PI_SESSION_ID": parent_sid, "PI_SESSION_FILE": str(f_parent)},
        )
        self.assertEqual(sorted(disc.sessions.keys()), [fork_sid, parent_sid])
        self.assertTrue(disc.sessions[fork_sid].is_fork)
        self.assertEqual(disc.sessions[fork_sid].parent_session, parent_sid)
        self.assertEqual(disc.current_session_id, parent_sid)
        self.assertIn(dup_sid, disc.duplicate_session_ids)
        self.assertEqual(disc.excluded_counts.get("foreign_workspace"), 1)
        self.assertEqual(disc.excluded_counts.get("subagent_excluded"), 1)
        self.assertEqual(disc.excluded_counts.get("unsafe_symlink"), 1)

        # Mismatched PI_SESSION_ID vs PI_SESSION_FILE MUST NOT select most-recent file!
        disc_bad_env = sl.discover_omp_sessions(
            self.repo,
            omp_sessions_dir=self.store,
            env={"PI_SESSION_ID": "wrong-id", "PI_SESSION_FILE": str(f_parent)},
        )
        self.assertIsNone(disc_bad_env.current_session_id)
        self.assertFalse(disc_bad_env.discovery_complete)

        # True colliding bucket names: `a-b/c` vs `a/b-c`!
        ws1 = _create_starter_repo(self.base / "a-b" / "c")
        ws2 = _create_starter_repo(self.base / "a" / "b-c")
        b1 = _bucket_dir(self.store, ws1)
        b2 = _bucket_dir(self.store, ws2)
        self.assertEqual(b1, b2, "Expected bucket collision for a-b/c vs a/b-c")
        _write_omp_transcript(b1, "ws1.jsonl", session_id="01a00004-ws11-4000-8000-000000000001", cwd=ws1, messages=["ws1"])
        _write_omp_transcript(b1, "ws2.jsonl", session_id="01a00004-ws22-4000-8000-000000000002", cwd=ws2, messages=["ws2"])
        d1 = sl.discover_omp_sessions(ws1, omp_sessions_dir=self.store, env={})
        d2 = sl.discover_omp_sessions(ws2, omp_sessions_dir=self.store, env={})
        self.assertEqual(list(d1.sessions.keys()), ["01a00004-ws11-4000-8000-000000000001"])
        self.assertEqual(list(d2.sessions.keys()), ["01a00004-ws22-4000-8000-000000000002"])

    def test_missing_unavailable_symlink_custom_and_permission_denied_stores(self) -> None:
        # 1. Missing store -> incomplete, never claims 0 globally!
        rep_miss = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.base / "does-not-exist", env={})
        self.assertEqual(rep_miss["discovery"]["status"], "unsupported_or_incomplete_discovery")
        self.assertEqual(rep_miss["discovery"]["store_status"], "store_unavailable")
        self.assertFalse(rep_miss["discovery"]["discovery_complete"])
        self.assertFalse(rep_miss["discovery"]["global_completeness_claimed"])

        # 2. Symlinked store root -> rejected!
        sym_store = self.base / "sym_store"
        sym_store.symlink_to(self.store)
        rep_sym = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=sym_store, env={})
        self.assertEqual(rep_sym["discovery"]["store_status"], "unsafe_symlink_store")
        self.assertFalse(rep_sym["discovery"]["discovery_complete"])

        # 3. Custom OMP_CODING_AGENT_DIR without explicit store -> honest unsupported_custom_store!
        rep_custom = sl.evaluate_ledger_status(
            self.repo, omp_sessions_dir=None, env={"OMP_CODING_AGENT_DIR": str(self.base / "custom_omp")}
        )
        self.assertEqual(rep_custom["discovery"]["store_status"], "unsupported_custom_store")
        self.assertFalse(rep_custom["discovery"]["discovery_complete"])

        # 4. Permission-denied store & transcript (non-root only).
        if os.geteuid() != 0:
            locked_store = self.base / "locked_store"
            locked_store.mkdir()
            locked_store.chmod(0)
            try:
                rep_perm = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=locked_store, env={})
                self.assertEqual(rep_perm["discovery"]["store_status"], "permission_denied")
                self.assertFalse(rep_perm["discovery"]["discovery_complete"])
            finally:
                locked_store.chmod(stat.S_IRWXU)

            unreadable = _write_omp_transcript(
                self.bucket, "locked.jsonl", session_id="01a00005-lock-4000-8000-000000000001", cwd=self.repo, messages=["hi"]
            )
            unreadable.chmod(0)
            try:
                rep_fperm = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
                self.assertFalse(rep_fperm["discovery"]["discovery_complete"])
                self.assertEqual(rep_fperm["discovery"]["status"], "unsupported_or_incomplete_discovery")
            finally:
                unreadable.chmod(stat.S_IRUSR | stat.S_IWUSR)


class PortableReviewStateAndReconciliationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)
        self.repo = _create_starter_repo(self.base / "brain")
        self.store = self.base / "omp_sessions"
        self.store.mkdir()
        self.bucket = _bucket_dir(self.store, self.repo)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_receipt_validation_dedup_privacy_and_uncommitted_staged_never_acknowledge(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init workspace")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        obj_fmt, _ = bc.git_object_format(self.repo)
        assert obj_fmt is not None

        sid = "01a00010-1111-4000-8000-000000000001"
        fp = _write_omp_transcript(
            self.bucket, "s1.jsonl", session_id=sid, cwd=self.repo, title="SECRET_TITLE_XYZ", messages=["PRIVATE_BODY_TEXT"]
        )
        raw_t = fp.read_bytes()
        bnd = sl.PrefixBoundary(len(raw_t), bc.sha256_bytes(raw_t))

        # Content-addressed deduplication & privacy check.
        p1, d1, b1 = sl.build_receipt_payload(
            workspace_id=ws_id, source_namespace="omp", session_id=sid, previous_receipt_sha256=None,
            previous_boundary=None, reviewed_boundary=bnd, knowledge_commit=k_oid,
            git_object_format=obj_fmt, review_outcome="persisted",
        )
        _, d2, b2 = sl.build_receipt_payload(
            workspace_id=ws_id, source_namespace="omp", session_id=sid, previous_receipt_sha256=None,
            previous_boundary=None, reviewed_boundary=bnd, knowledge_commit=k_oid,
            git_object_format=obj_fmt, review_outcome="persisted",
        )
        self.assertEqual(d1, d2)
        self.assertEqual(b1, b2)
        text = b1.decode("utf-8")
        for forbidden in ("SECRET_TITLE_XYZ", "PRIVATE_BODY_TEXT", str(self.base), "hostname"):
            self.assertNotIn(forbidden, text)

        # Reject forbidden extra keys & digest mismatch.
        tampered = dict(p1)
        tampered["title"] = "leaked"
        _, _, errs_extra = sl.validate_receipt_payload(bc.canonical_json_bytes(tampered))
        self.assertTrue(errs_extra)
        _, _, errs_dig = sl.validate_receipt_payload(b1, expected_digest="0" * 64)
        self.assertTrue(errs_dig)

        # Uncommitted AND staged receipts MUST NEVER count as acknowledgement!
        rec_rel = f"{bc.SESSION_REVIEWS_REL_DIR}/{d1}.json"
        (self.repo / rec_rel).write_bytes(b1)
        rep_uncomm = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(rep_uncomm["sessions"][0]["status"], "pending_source_available")
        self.assertIn(rec_rel, rep_uncomm["portable_records"]["uncommitted_receipts"])

        _git(self.repo, "add", "--", rec_rel)
        rep_staged = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(rep_staged["sessions"][0]["status"], "pending_source_available")
        self.assertIn(rec_rel, rep_staged["portable_records"]["staged_receipts"])

        # Only after committing does it count as acknowledgement!
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit receipt")
        rep_comm = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(rep_comm["sessions"][0]["status"], "reviewed_verified")

    def test_competing_chains_independent_merge_and_reconciliation(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init workspace")

        sid = "01a00011-1111-4000-8000-000000000001"
        fp = _write_omp_transcript(self.bucket, "s1.jsonl", session_id=sid, cwd=self.repo, messages=["turn 1"])
        b0_bytes = fp.read_bytes()
        b0 = sl.PrefixBoundary(len(b0_bytes), bc.sha256_bytes(b0_bytes))

        # Common ancestor receipt R0.
        k0 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        r0_sha, _, _ = _commit_receipt(self.repo, ws_id=ws_id, session_id=sid, boundary=b0, knowledge_commit=k0)

        # Clone to Machine B (independent repo with same shared workspace_id).
        repo_b = self.base / "brain_machine_b"
        _git(self.base, "clone", "-q", str(self.repo), str(repo_b))
        _git(repo_b, "config", "user.name", "Test User")
        _git(repo_b, "config", "user.email", "test@example.invalid")

        # Append turn 2 (offset 1) and turn 3 (offset 2).
        t2 = (json.dumps({"type": "message", "id": "m2", "parentId": "m1", "content": "turn 2"}) + "\n").encode("utf-8")
        t3 = (json.dumps({"type": "message", "id": "m3", "parentId": "m2", "content": "turn 3 longer"}) + "\n").encode("utf-8")
        b1_bytes = b0_bytes + t2
        b2_bytes = b0_bytes + t2 + t3
        b1 = sl.PrefixBoundary(len(b1_bytes), bc.sha256_bytes(b1_bytes))
        b2 = sl.PrefixBoundary(len(b2_bytes), bc.sha256_bytes(b2_bytes))
        fp.write_bytes(b2_bytes)

        # Machine A commits R_A at smaller offset b1; Machine B commits R_B at larger offset b2!
        (self.repo / "work/a_note.md").write_text("# A\n", encoding="utf-8")
        _git(self.repo, "add", "work/a_note.md")
        _git(self.repo, "commit", "-q", "-m", "docs(test): note A")
        k_a = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        r_a, _, _ = _commit_receipt(
            self.repo, ws_id=ws_id, session_id=sid, boundary=b1, knowledge_commit=k_a, prev_sha=r0_sha, prev_boundary=b0
        )

        (repo_b / "work/b_note.md").write_text("# B\n", encoding="utf-8")
        _git(repo_b, "add", "work/b_note.md")
        _git(repo_b, "commit", "-q", "-m", "docs(test): note B")
        k_b = _git(repo_b, "rev-parse", "HEAD").stdout.strip()
        r_b, _, _ = _commit_receipt(
            repo_b, ws_id=ws_id, session_id=sid, boundary=b2, knowledge_commit=k_b, prev_sha=r0_sha, prev_boundary=b0
        )

        # Merge Machine B into Machine A via ordinary Git merge (zero conflict on content-addressed files!).
        _git(self.repo, "fetch", "-q", str(repo_b), "main:refs/remotes/b/main")
        _git(self.repo, "merge", "-q", "--no-edit", "refs/remotes/b/main")

        # Without source -> conflicting_review_evidence, common boundary = R0 (NEVER auto-pick max offset b2!).
        empty_store = self.base / "empty_store"
        empty_store.mkdir()
        rep_nosrc = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=empty_store, env={})
        s_nosrc = rep_nosrc["sessions"][0]
        self.assertEqual(s_nosrc["status"], "conflicting_review_evidence")
        self.assertEqual(sorted(s_nosrc["receipt_tips"]), sorted([r_a, r_b]))
        self.assertEqual(s_nosrc["effective_boundary"], b0.to_dict())
        self.assertEqual(s_nosrc["common_boundary"], b0.to_dict())

        # With local source -> both tips verified compatible against source, ready for explicit reconciliation!
        rep_src = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        s_src = rep_src["sessions"][0]
        self.assertEqual(s_src["status"], "conflicting_review_evidence")
        self.assertEqual(sorted(s_src["source_compatible_tips"]), sorted([r_a, r_b]))

        # Run explicit reconciliation checkpoint -> creates new immutable receipt preserving both r_a and r_b!
        res = ckpt.run_checkpoint(
            self.repo,
            review_sessions=[sid],
            no_new_knowledge=True,
            omp_sessions_dir=self.store,
            env={},
        )
        self.assertTrue(res["ok"], msg=res)
        self.assertTrue((self.repo / bc.SESSION_REVIEWS_REL_DIR / f"{r_a}.json").exists())
        self.assertTrue((self.repo / bc.SESSION_REVIEWS_REL_DIR / f"{r_b}.json").exists())

        rep_after = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(rep_after["sessions"][0]["status"], "reviewed_verified")
        self.assertEqual(rep_after["sessions"][0]["effective_boundary"], b2.to_dict())

    def test_observation_cannot_be_resolved_by_offset_alone_without_source(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init workspace")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

        sid = "01a00012-1111-4000-8000-000000000001"
        fp = _write_omp_transcript(self.bucket, "s1.jsonl", session_id=sid, cwd=self.repo, messages=["turn 1"])
        obs_bytes = fp.read_bytes()
        obs_bnd = sl.PrefixBoundary(len(obs_bytes), bc.sha256_bytes(obs_bytes))

        # Append turn 2 and commit receipt ONLY at larger offset (not matching obs_bnd offset!).
        t2 = (json.dumps({"type": "message", "id": "m2", "parentId": "m1", "content": "turn 2"}) + "\n").encode("utf-8")
        full_bytes = obs_bytes + t2
        fp.write_bytes(full_bytes)
        cov_bnd = sl.PrefixBoundary(len(full_bytes), bc.sha256_bytes(full_bytes))

        obs_digest, _ = _commit_observation(self.repo, ws_id=ws_id, session_id=sid, boundary=obs_bnd)
        _commit_receipt(self.repo, ws_id=ws_id, session_id=sid, boundary=cov_bnd, knowledge_commit=k_oid)

        # On another machine without local transcript source: GREATER OFFSET ALONE CANNOT RESOLVE OBSERVATION!
        empty_store = self.base / "machine2_store"
        empty_store.mkdir()
        rep_m2 = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=empty_store, env={})
        s_m2 = rep_m2["sessions"][0]
        self.assertEqual(s_m2["status"], "known_pending_source_unavailable")
        self.assertTrue(s_m2["unknown_subsequent_activity"])
        self.assertEqual(len(s_m2["unresolved_observations"]), 1)
        self.assertEqual(s_m2["unresolved_observations"][0]["digest"], obs_digest)

        # On Machine 1 WITH local source proving exact prefix inclusion -> resolves cleanly!
        rep_m1 = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        s_m1 = rep_m1["sessions"][0]
        self.assertEqual(s_m1["status"], "reviewed_verified")
        self.assertEqual(s_m1["unresolved_observations"], [])
        self.assertIn(obs_digest, s_m1["resolved_observations"])

    def test_missing_unreachable_cherrypick_rewritten_and_shallow_persistence_evidence(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init workspace")
        base_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        empty_store = self.base / "empty_store"
        empty_store.mkdir()

        # 1. Missing knowledge commit OID.
        sid_miss = "01a00013-miss-4000-8000-000000000001"
        _commit_receipt(
            self.repo,
            ws_id=ws_id,
            session_id=sid_miss,
            boundary=sl.PrefixBoundary(100, "a" * 64),
            knowledge_commit="deadbeef" * 5,
        )

        # 2. Unreachable knowledge commit (exists in .git/objects on a side branch, NOT ancestor of main)
        #    + receipt-only cherry-pick!
        sid_unreach = "01a00013-unre-4000-8000-000000000002"
        _git(self.repo, "checkout", "-q", "-b", "side", base_oid)
        (self.repo / "work/side_only.md").write_text("# Side only\n", encoding="utf-8")
        _git(self.repo, "add", "work/side_only.md")
        _git(self.repo, "commit", "-q", "-m", "docs(test): side knowledge")
        side_k = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _, side_r_commit, _ = _commit_receipt(
            self.repo,
            ws_id=ws_id,
            session_id=sid_unreach,
            boundary=sl.PrefixBoundary(200, "b" * 64),
            knowledge_commit=side_k,
        )
        _git(self.repo, "checkout", "-q", "main")
        # Cherry-pick ONLY the receipt commit onto main (without side_k)!
        _git(self.repo, "cherry-pick", side_r_commit)
        # 3. Valid commit K + commit R, then test shallow clone (--depth 1)!
        sid_valid = "01a00013-vali-4000-8000-000000000003"
        (self.repo / "work/real_k.md").write_text("# Real knowledge\n", encoding="utf-8")
        _git(self.repo, "add", "work/real_k.md")
        _git(self.repo, "commit", "-q", "-m", "docs(test): real knowledge")
        real_k = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _commit_receipt(
            self.repo,
            ws_id=ws_id,
            session_id=sid_valid,
            boundary=sl.PrefixBoundary(300, "c" * 64),
            knowledge_commit=real_k,
        )

        rep_main = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=empty_store, env={})
        by_sid = {s["session_id"]: s for s in rep_main["sessions"]}
        self.assertEqual(by_sid[sid_miss]["status"], "unverified_persistence_history")
        self.assertTrue(any("missing_knowledge_commit" in v for v in by_sid[sid_miss]["unverified_receipts"].values()))
        self.assertEqual(by_sid[sid_unreach]["status"], "unverified_persistence_history")
        self.assertTrue(
            any("unreachable_or_rewritten" in v for v in by_sid[sid_unreach]["unverified_receipts"].values())
        )
        self.assertEqual(by_sid[sid_valid]["status"], "reviewed_source_unavailable")

        # 4. Shallow clone (--depth 1) cuts off real_k -> must detect shallow limitation!
        shallow_dir = self.base / "shallow_clone"
        _git(self.base, "clone", "-q", "--depth", "1", f"file://{self.repo}", str(shallow_dir))
        rep_shallow = sl.evaluate_ledger_status(shallow_dir, omp_sessions_dir=empty_store, env={})
        self.assertTrue(rep_shallow["git"]["is_shallow"])
        s_sh = {s["session_id"]: s for s in rep_shallow["sessions"]}[sid_valid]
        self.assertEqual(s_sh["status"], "unverified_persistence_history")
        self.assertTrue(any("shallow_clone" in v for v in s_sh["unverified_receipts"].values()))

        # 5. Rewritten history: amend real_k on a branch, carry receipt pointing to old real_k -> unverified!
        _git(self.repo, "checkout", "-q", "-b", "rewritten", real_k)
        (self.repo / "work/real_k.md").write_text("# Rewritten knowledge\n", encoding="utf-8")
        _git(self.repo, "add", "work/real_k.md")
        _git(self.repo, "commit", "-q", "--amend", "-m", "docs(test): amended knowledge")
        _commit_receipt(
            self.repo,
            ws_id=ws_id,
            session_id="01a00013-rewr-4000-8000-000000000004",
            boundary=sl.PrefixBoundary(300, "d" * 64),
            knowledge_commit=real_k,  # points to pre-amend commit!
        )
        rep_rew = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=empty_store, env={})
        s_rew = {s["session_id"]: s for s in rep_rew["sessions"]}["01a00013-rewr-4000-8000-000000000004"]
        self.assertEqual(s_rew["status"], "unverified_persistence_history")

    def test_rebinding_relocation_and_workspace_identity_conflicts(self) -> None:
        # Starter remains uninitialized during read-only status!
        rep_init = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual(rep_init["workspace_status"], "uninitialized_starter")
        self.assertFalse((self.repo / bc.WORKSPACE_REL_PATH).exists())

        ws_id, created = bc.ensure_workspace_identity(self.repo)
        self.assertTrue(created)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init workspace")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

        sid = "01a00014-rebi-4000-8000-000000000001"
        fp = _write_omp_transcript(self.bucket, "orig.jsonl", session_id=sid, cwd=self.repo, messages=["stable prefix"])
        raw_orig = fp.read_bytes()
        _commit_receipt(
            self.repo,
            ws_id=ws_id,
            session_id=sid,
            boundary=sl.PrefixBoundary(len(raw_orig), bc.sha256_bytes(raw_orig)),
            knowledge_commit=k_oid,
        )
        disc1 = sl.discover_omp_sessions(self.repo, omp_sessions_dir=self.store, env={})
        sl.update_session_bindings(self.repo, ws_id, list(disc1.sessions.values()))

        # Replace file with a restored copy at a brand new inode (same bytes) -> safe rebinding!
        fp_restored = self.bucket / "restored.jsonl"
        fp_restored.write_bytes(raw_orig)
        fp.unlink()
        rep_rebound = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        sr = rep_rebound["sessions"][0]
        self.assertEqual(sr["status"], "reviewed_verified")
        self.assertTrue(sr["local_source"]["binding_inode_changed"])
        self.assertTrue(sr["local_source"]["binding_rebound"])

        # Relocating the Brain directory preserves shared workspace_id and committed receipts!
        relocated = self.base / "relocated_brain"
        shutil.move(str(self.repo), str(relocated))
        rep_reloc = sl.evaluate_ledger_status(relocated, omp_sessions_dir=self.base / "no_store", env={})
        self.assertEqual(rep_reloc["workspace_id"], ws_id)
        self.assertEqual(rep_reloc["sessions"][0]["status"], "reviewed_source_unavailable")

        # Conflicting workspace identity in a foreign receipt MUST be detected and refuse trust!
        other_ws = str(uuid.uuid4())
        _commit_receipt(
            relocated,
            ws_id=other_ws,
            session_id="01a00014-conf-4000-8000-000000000002",
            boundary=sl.PrefixBoundary(50, "e" * 64),
            knowledge_commit=k_oid,
        )
        rep_conf = sl.evaluate_ledger_status(relocated, omp_sessions_dir=self.base / "no_store", env={})
        self.assertTrue(rep_conf["workspace_conflicts"])


    def test_pass1_review_hardening_regressions(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init workspace")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        obj_fmt, _ = bc.git_object_format(self.repo)
        assert obj_fmt is not None

        # 1. Multiple roots AND repeated record IDs stop trusted_offset (B12).
        sid_roots = "01a00020-root-4000-8000-000000000001"
        _write_omp_transcript(
            self.bucket,
            "two_roots.jsonl",
            session_id=sid_roots,
            cwd=self.repo,
            messages=["first root"],
            extra_records=[{"type": "message", "id": "m2", "parentId": None, "content": "second root"}],
        )
        sid_dupid = "01a00020-dupi-4000-8000-000000000002"
        _write_omp_transcript(
            self.bucket,
            "dup_rec_id.jsonl",
            session_id=sid_dupid,
            cwd=self.repo,
            messages=["first"],
            extra_records=[{"type": "message", "id": "m1", "parentId": "m1", "content": "duplicate id"}],
        )
        cap = sl.capture_review_boundaries(self.repo, omp_sessions_dir=self.store, env={})
        by_cap = {c["session_id"]: c for c in cap["captured"]}
        self.assertTrue(by_cap[sid_roots]["partial_due_to_trust_limits"])
        self.assertTrue(any("multiple_roots" in r for r in by_cap[sid_roots]["trust_limit_reasons"]))
        self.assertTrue(by_cap[sid_dupid]["partial_due_to_trust_limits"])
        self.assertTrue(any("duplicate_record_id" in r for r in by_cap[sid_dupid]["trust_limit_reasons"]))

        # 2. FIFO candidate inside bucket must never block discovery (B15).
        fifo_path = self.bucket / "pipe_trap.jsonl"
        os.mkfifo(fifo_path)
        disc_fifo = sl.discover_omp_sessions(self.repo, omp_sessions_dir=self.store, env={})
        self.assertGreaterEqual(disc_fifo.excluded_counts.get("non_regular", 0), 1)
        fifo_path.unlink()

        # 3. PI_SESSION_FILE inside an unrelated direct-child bucket must NOT become verified current session (Adv-4).
        other_bucket = self.store / "-unrelated-bucket"
        other_bucket.mkdir()
        stray = _write_omp_transcript(
            other_bucket, "stray.jsonl", session_id="01a00020-stra-4000-8000-000000000003", cwd=self.repo, messages=["stray"]
        )
        disc_stray = sl.discover_omp_sessions(
            self.repo,
            omp_sessions_dir=self.store,
            env={"PI_SESSION_ID": "01a00020-stra-4000-8000-000000000003", "PI_SESSION_FILE": str(stray)},
        )
        self.assertIsNone(disc_stray.current_session_id)
        self.assertNotIn("01a00020-stra-4000-8000-000000000003", disc_stray.sessions)

        # 4. Malformed scalar values: trailing newline in hex digest & lone surrogate in session_id return clean errors (Adv-5).
        bad_lf = {
            "schema_version": 1, "record_type": "session_review_receipt", "prefix_format_version": 1,
            "workspace_id": ws_id, "source_namespace": "omp", "session_id": "s-lf",
            "previous_receipt_sha256": None, "previous_boundary": None,
            "reviewed_boundary": {"byte_offset": 10, "prefix_sha256": ("a" * 64) + "\n"},
            "knowledge_commit": k_oid, "git_object_format": obj_fmt, "review_outcome": "persisted",
        }
        _, _, errs_lf = sl.validate_receipt_payload(json.dumps(bad_lf).encode("utf-8"))
        self.assertTrue(errs_lf)
        bad_surr_raw = (
            '{"schema_version":1,"record_type":"session_review_receipt","prefix_format_version":1,'
            f'"workspace_id":"{ws_id}","source_namespace":"omp","session_id":"bad\\ud800id",'
            '"previous_receipt_sha256":null,"previous_boundary":null,'
            f'"reviewed_boundary":{{"byte_offset":10,"prefix_sha256":"{"a"*64}"}},'
            f'"knowledge_commit":"{k_oid}","git_object_format":"{obj_fmt}","review_outcome":"persisted"}}\n'
        ).encode("utf-8")
        _, _, errs_surr = sl.validate_receipt_payload(bad_surr_raw)
        self.assertTrue(errs_surr)

        # 5. Source-based observation coverage rejects covering receipt that crosses compaction (Adv-3).
        sid_comp = "01a00020-comp-4000-8000-000000000004"
        f_comp = _write_omp_transcript(
            self.bucket,
            "comp_obs.jsonl",
            session_id=sid_comp,
            cwd=self.repo,
            messages=["before"],
            extra_records=[{"type": "compaction", "id": "c1", "parentId": "m1", "summary": "x"}],
        )
        all_b = f_comp.read_bytes()
        first_two = b"".join(all_b.splitlines(keepends=True)[:2])
        obs_b = sl.PrefixBoundary(len(first_two), bc.sha256_bytes(first_two))
        cov_b = sl.PrefixBoundary(len(all_b), bc.sha256_bytes(all_b))
        self.assertFalse(
            sl.verify_prefix_inclusion_on_source(
                f_comp, root_real=self.repo, expected_session_id=sid_comp, observed_boundary=obs_b, covering_boundary=cov_b
            )
        )

        # 6. Receipt first published by a merge commit (absent from both parents) is recognized (B13).
        sid_merge = "01a00020-merg-4000-8000-000000000005"
        _git(self.repo, "checkout", "-q", "-b", "branch_m", k_oid)
        (self.repo / "work/m_side.md").write_text("# Side\n", encoding="utf-8")
        _git(self.repo, "add", "work/m_side.md")
        _git(self.repo, "commit", "-q", "-m", "docs(test): side branch")
        _git(self.repo, "checkout", "-q", "main")
        (self.repo / "work/m_main.md").write_text("# Main\n", encoding="utf-8")
        _git(self.repo, "add", "work/m_main.md")
        _git(self.repo, "commit", "-q", "-m", "docs(test): main branch")
        k_merge_anc = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "merge", "--no-commit", "--no-ff", "branch_m")
        _, m_dig, m_raw = sl.build_receipt_payload(
            workspace_id=ws_id, source_namespace="omp", session_id=sid_merge, previous_receipt_sha256=None,
            previous_boundary=None, reviewed_boundary=sl.PrefixBoundary(80, "f" * 64),
            knowledge_commit=k_merge_anc, git_object_format=obj_fmt, review_outcome="persisted",
        )
        m_rel = f"{bc.SESSION_REVIEWS_REL_DIR}/{m_dig}.json"
        (self.repo / m_rel).write_bytes(m_raw)
        _git(self.repo, "add", "--", m_rel)
        _git(self.repo, "commit", "-q", "-m", "merge(test): introduce receipt in merge commit")
        rep_m = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.base / "no_store", env={})
        by_m = {s["session_id"]: s for s in rep_m["sessions"]}
        self.assertEqual(by_m[sid_merge]["status"], "reviewed_source_unavailable", msg=by_m[sid_merge])

    def test_pass2_review_hardening_regressions(self) -> None:
        import socket

        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init workspace")
        base_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        obj_fmt, _ = bc.git_object_format(self.repo)
        assert obj_fmt is not None

        # 1. Unsimplified --full-history finds legitimate K->R when parent 1 had cherry-pick (B6).
        sid_fh = "01a00030-full-4000-8000-000000000001"
        _git(self.repo, "checkout", "-q", "-b", "legit", base_oid)
        (self.repo / "work/legit_k.md").write_text("# Legit K\n", encoding="utf-8")
        _git(self.repo, "add", "work/legit_k.md")
        _git(self.repo, "commit", "-q", "-m", "docs(test): legit K")
        legit_k = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _, legit_r_commit, _ = _commit_receipt(
            self.repo,
            ws_id=ws_id,
            session_id=sid_fh,
            boundary=sl.PrefixBoundary(120, "a" * 64),
            knowledge_commit=legit_k,
        )
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "cherry-pick", legit_r_commit)
        rep_pre = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.base / "no_store", env={})
        self.assertEqual({s["session_id"]: s for s in rep_pre["sessions"]}[sid_fh]["status"], "unverified_persistence_history")
        _git(self.repo, "merge", "-q", "--no-edit", "legit")
        rep_post = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.base / "no_store", env={})
        self.assertEqual({s["session_id"]: s for s in rep_post["sessions"]}[sid_fh]["status"], "reviewed_source_unavailable")

        # 2. Malformed escaped surrogate in cwd, numeric parentId, Unix socket candidate, and scalar binding entry (Adv-4 & Adv-5).
        (self.bucket / "bad_cwd.jsonl").write_bytes(
            b'{"type":"session","version":3,"id":"s-surr","cwd":"/tmp/bad\\ud800path"}\n'
        )
        sid_nump = "01a00030-nump-4000-8000-000000000002"
        _write_omp_transcript(
            self.bucket,
            "num_parent.jsonl",
            session_id=sid_nump,
            cwd=self.repo,
            messages=["good line"],
            extra_records=[{"type": "message", "id": "m2", "parentId": 42, "content": "numeric parent"}],
        )
        sock_path = self.bucket / "sock.jsonl"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            if len(str(sock_path)) < 100:
                srv.bind(str(sock_path))
            disc = sl.discover_omp_sessions(self.repo, omp_sessions_dir=self.store, env={})
            self.assertTrue(disc.discovery_complete, msg=disc.warnings)
            self.assertIn(sid_nump, disc.sessions)
            self.assertLess(disc.sessions[sid_nump].trusted_offset, disc.sessions[sid_nump].file_size)
            self.assertTrue(any("invalid_parent_id" in r for r in disc.sessions[sid_nump].trust_limit_reasons))
        finally:
            srv.close()
            sock_path.unlink(missing_ok=True)

        bpath = self.repo / bc.SESSION_BINDINGS_REL_PATH
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text(
            json.dumps({"schema_version": 1, "workspace_id": ws_id, "bindings": {f"omp:{sid_nump}": "scalar_oops"}}) + "\n",
            encoding="utf-8",
        )
        rep_bind = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertTrue(any(s["session_id"] == sid_nump for s in rep_bind["sessions"]))

    def test_pass3_review_hardening_regressions(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): init ws")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        obj_fmt, _ = bc.git_object_format(self.repo)
        assert obj_fmt is not None

        # 1. Nested receipt under state/session-reviews/nested/<sha>.json MUST be rejected by ledger (B6)!
        sid_nest = "01a00040-nest-4000-8000-000000000001"
        f_nest = _write_omp_transcript(self.bucket, "nest.jsonl", session_id=sid_nest, cwd=self.repo, messages=["nested"])
        nb = f_nest.read_bytes()
        _, ndig, nraw = sl.build_receipt_payload(
            workspace_id=ws_id, source_namespace="omp", session_id=sid_nest, previous_receipt_sha256=None,
            previous_boundary=None, reviewed_boundary=sl.PrefixBoundary(len(nb), bc.sha256_bytes(nb)),
            knowledge_commit=k_oid, git_object_format=obj_fmt, review_outcome="persisted",
        )
        nested_p = self.repo / bc.SESSION_REVIEWS_REL_DIR / "nested" / f"{ndig}.json"
        nested_p.parent.mkdir(parents=True, exist_ok=True)
        nested_p.write_bytes(nraw)
        _git(self.repo, "add", "--", str(nested_p.relative_to(self.repo)))
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit nested receipt")
        rep_nest = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        self.assertEqual({s["session_id"]: s for s in rep_nest["sessions"]}[sid_nest]["status"], "pending_source_available")
        self.assertTrue(any("Nested path" in e for e in rep_nest["portable_records"]["read_errors"]))
        _git(self.repo, "reset", "-q", "--hard", "HEAD~1")

        # 2. Correction reconciliation receipt shorter than a superseded tip MUST be rejected (B5)!
        sid_cor = "01a00040-corr-4000-8000-000000000002"
        f_cor = _write_omp_transcript(self.bucket, "cor.jsonl", session_id=sid_cor, cwd=self.repo, messages=["t1", "t2 longer"])
        cb_full = f_cor.read_bytes()
        cb_part = b"".join(cb_full.splitlines(keepends=True)[:2])
        b_part = sl.PrefixBoundary(len(cb_part), bc.sha256_bytes(cb_part))
        b_full = sl.PrefixBoundary(len(cb_full), bc.sha256_bytes(cb_full))
        r_small, _, _ = _commit_receipt(self.repo, ws_id=ws_id, session_id=sid_cor, boundary=b_part, knowledge_commit=k_oid)
        r_large, _, _ = _commit_receipt(self.repo, ws_id=ws_id, session_id=sid_cor, boundary=b_full, knowledge_commit=k_oid)
        # Commit a correction_rereview receipt at smaller offset b_part attempting to supersede r_large!
        r_short_corr, _, _ = _commit_receipt(
            self.repo, ws_id=ws_id, session_id=sid_cor, boundary=b_part, knowledge_commit=k_oid,
            prev_sha=r_small, prev_boundary=b_part, outcome="correction_rereview", reconciled=[r_large],
        )
        rep_cor = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.store, env={})
        s_cor = {s["session_id"]: s for s in rep_cor["sessions"]}[sid_cor]
        self.assertEqual(s_cor["status"], "conflicting_review_evidence")
        self.assertIn(r_short_corr, s_cor["unverified_receipts"])

    def test_phase4b_explicit_cross_root_rebind_and_fail_closed_guards(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit workspace identity")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        obj_fmt, _ = bc.git_object_format(self.repo)
        assert obj_fmt is not None

        # Build a second clone at a DIFFERENT filesystem path sharing the same workspace_id.
        sid = "01a00090-xrot-4000-8000-000000000001"
        orig_cwd = self.base / "foreign_machine_alpha"
        orig_cwd.mkdir(parents=True, exist_ok=True)
        foreign_store = self.base / "foreign_store"
        foreign_bucket = _bucket_dir(foreign_store, self.repo)
        tr_path = _write_omp_transcript(foreign_bucket, "restored.jsonl", session_id=sid, cwd=orig_cwd, messages=["m1", "m2"])
        prefix_bytes = tr_path.read_bytes()
        bnd = sl.PrefixBoundary(len(prefix_bytes), bc.sha256_bytes(prefix_bytes))

        # 1. Fail closed before committed portable evidence exists in HEAD!
        with self.assertRaises(bc.BrainError):
            sl.rebind_cross_root_transcript(self.repo, tr_path, expected_session_id=sid)

        # Commit verified receipt for `sid` in HEAD.
        _commit_receipt(self.repo, ws_id=ws_id, session_id=sid, boundary=bnd, knowledge_commit=k_oid)

        # 2. Without explicit rebind, passive discovery MUST NOT claim foreign-CWD transcript!
        disc_passive = sl.discover_omp_sessions(self.repo, omp_sessions_dir=foreign_store, env={})
        self.assertNotIn(sid, disc_passive.sessions)

        # 3. Fail closed on symlink transcript, mismatched expected_session_id, or tampered prefix!
        if os.name == "nt":
            alias = self.base / "junction_restored"
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(tr_path.parent)],
                           check=True, capture_output=True)
            sym_tr = alias / tr_path.name
        else:
            sym_tr = self.base / "sym_restored.jsonl"
            sym_tr.symlink_to(tr_path)
        with self.assertRaises(bc.BrainError):
            sl.rebind_cross_root_transcript(self.repo, sym_tr, expected_session_id=sid)
        with self.assertRaises(bc.BrainError):
            sl.rebind_cross_root_transcript(self.repo, tr_path, expected_session_id="01a00090-wrong-4000-8000-000000000099")

        bad_tr = self.base / "tampered_restored.jsonl"
        bad_tr.write_bytes(prefix_bytes.replace(b"m1", b"XX"))
        with self.assertRaises(bc.BrainError):
            sl.rebind_cross_root_transcript(self.repo, bad_tr, expected_session_id=sid)

        # 4. Append an unreviewed tail AFTER the verified committed prefix, then explicitly rebind!
        appended_line = json.dumps({"type": "message", "role": "user", "content": "new follow-up"}, sort_keys=True).encode("utf-8") + b"\n"
        tr_path.write_bytes(prefix_bytes + appended_line)
        before_bytes = tr_path.read_bytes()
        res_rb = sl.rebind_cross_root_transcript(self.repo, tr_path, expected_session_id=sid)
        self.assertTrue(res_rb["ok"])
        self.assertFalse(res_rb["acknowledged"])
        self.assertEqual(res_rb["workspace_id"], ws_id)
        self.assertEqual(res_rb["session_id"], sid)
        # Original transcript bytes preserved untouched!
        self.assertEqual(tr_path.read_bytes(), before_bytes)
        # Binding stored ONLY in gitignored local/session-bindings.json (no tracked files created).
        self.assertTrue((self.repo / bc.SESSION_BINDINGS_REL_PATH).is_file())
        self.assertEqual(_git(self.repo, "status", "--porcelain").stdout.strip(), "")

        # Ledger now verifies prefix AND surfaces the appended unreviewed tail without acknowledging!
        rep = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=foreign_store, env={})
        s_row = {s["session_id"]: s for s in rep["sessions"]}[sid]
        self.assertEqual(s_row["status"], "new_unreviewed_tail")
        self.assertTrue(s_row["prefix_verified"])
        self.assertEqual(s_row["unreviewed_tail_bytes"], len(appended_line))

        # 5. Fail closed on another workspace with a different workspace_id!
        other_repo = _create_starter_repo(self.base / "other_owner_repo")
        bc.ensure_workspace_identity(other_repo)
        _git(other_repo, "add", bc.WORKSPACE_REL_PATH)
        _git(other_repo, "commit", "-q", "-m", "chore(test): other owner ws")
        with self.assertRaises(bc.BrainError):
            sl.rebind_cross_root_transcript(other_repo, tr_path, expected_session_id=sid)

    def test_phase4b_final_rebind_reverify_and_omp_bucket_discovery(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit ws for reverify test")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

        # 1. Finding #8: Rebound transcript replaced later with rewritten prefix (same sid + original cwd)
        #    MUST be rejected on discovery AND verify_transcript_boundary!
        sid = "01a00095-rvrf-4000-8000-000000000001"
        orig_cwd = self.base / "foreign_root_rvrf"
        orig_cwd.mkdir(parents=True, exist_ok=True)
        tr_dir = self.base / "ext_restore_dir"
        tr_dir.mkdir(parents=True, exist_ok=True)
        tr_path = _write_omp_transcript(tr_dir, "s_rvrf.jsonl", session_id=sid, cwd=orig_cwd, messages=["verified prefix"])
        prefix_bytes = tr_path.read_bytes()
        bnd = sl.PrefixBoundary(len(prefix_bytes), bc.sha256_bytes(prefix_bytes))
        _commit_receipt(self.repo, ws_id=ws_id, session_id=sid, boundary=bnd, knowledge_commit=k_oid)

        rb = sl.rebind_cross_root_transcript(self.repo, tr_path, expected_session_id=sid)
        self.assertTrue(rb["ok"])

        # Now tamper/replace the rebound file with rewritten content keeping same session_id + original cwd!
        rewritten = _write_omp_transcript(tr_dir, "s_rvrf.jsonl", session_id=sid, cwd=orig_cwd, messages=["FORGED CONTENT"])
        rew_bytes = rewritten.read_bytes()
        forged_bnd = sl.PrefixBoundary(len(rew_bytes), bc.sha256_bytes(rew_bytes))

        disc_after = sl.discover_omp_sessions(self.repo, omp_sessions_dir=self.store, env={})
        self.assertNotIn(sid, disc_after.sessions)
        self.assertTrue(any("no longer match committed portable prefix evidence" in w for w in disc_after.warnings), msg=disc_after.warnings)

        ok_vb, reason_vb, _ = sl.verify_transcript_boundary(
            rewritten, root_real=self.repo, expected_session_id=sid, boundary=forged_bnd
        )
        self.assertFalse(ok_vb)
        self.assertEqual(reason_vb, "cross_root_committed_prefix_mismatch")

        # Ancestor symlink path MUST also be rejected by rebind_cross_root_transcript!
        tr_path.write_bytes(prefix_bytes)
        sym_dir = self.base / "sym_ancestor_dir"
        sym_dir.symlink_to(tr_dir)
        with self.assertRaises(bc.BrainError):
            sl.rebind_cross_root_transcript(self.repo, sym_dir / "s_rvrf.jsonl", expected_session_id=sid)

        # 2. OMP 19.4.11 single-dash absolute bucket format (`-<abs>`) discovery!
        sid_omp = "01a00095-omp1-4000-8000-000000000002"
        single_dash_store = self.base / "omp19_store"
        abs_stripped = self.repo.resolve().as_posix().strip("/")
        single_bucket = single_dash_store / f"-{sl.BUCKET_ENCODE_RE.sub('-', abs_stripped)}"
        single_bucket.mkdir(parents=True, exist_ok=True)
        _write_omp_transcript(single_bucket, "s_omp19.jsonl", session_id=sid_omp, cwd=self.repo, messages=["omp 19.4.11 format"])
        disc_omp19 = sl.discover_omp_sessions(self.repo, omp_sessions_dir=single_dash_store, env={})
        self.assertEqual(disc_omp19.store_status, "verified")
        self.assertIn(sid_omp, disc_omp19.sessions)

if __name__ == "__main__":
    unittest.main()
