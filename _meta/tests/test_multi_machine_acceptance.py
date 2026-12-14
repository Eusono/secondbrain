#!/usr/bin/env python3
"""SecondBrain Phase 4 Simulated Multi-Machine Acceptance Suite.

Validates clone-to-use and clone-to-resume portability guarantees using
synthetic data and disposable Git repositories simulating two independent
machines (`machine_a` and `machine_b`) with separate checkout roots, separate
`local/` runtime directories, separate OMP session stores, and local bare Git
remotes for explicit off-machine transfer.

Note on validation scope:
Two isolated directory roots on one workstation constitute simulated
multi-machine acceptance, not physical two-machine hardware validation.

Covers all 20 Phase 4 acceptance scenarios plus:
21. Normal operation without OMP tracking (`--no-omp` & unavailable store)
22. Creation of a newly registered knowledge area without implementation changes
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
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
META_DIR = REPO_ROOT / "_meta"
if str(META_DIR) not in sys.path:
    sys.path.insert(0, str(META_DIR))

import brain_common as bc  # noqa: E402


def _load_module(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, META_DIR / filename)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bh = _load_module("mma_brain_health", "brain-health.py")
bs = _load_module("mma_brain_search", "brain-search.py")
sl = _load_module("mma_session_ledger", "session-ledger.py")
ckpt = _load_module("mma_brain_checkpoint", "brain-checkpoint.py")
bd = _load_module("mma_brain_dashboard", "brain-dashboard.py")


STARTER_FILES: tuple[str, ...] = (
    ".gitattributes",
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
    "dashboard/index.html",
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


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for k in (*bc.FORBIDDEN_GIT_ENV_OVERRIDES, "GIT_INDEX_FILE", "PI_SESSION_ID", "PI_SESSION_FILE"):
        env.pop(k, None)
    env.update(
        {
            "GIT_AUTHOR_NAME": "Acceptance Tester",
            "GIT_AUTHOR_EMAIL": "acceptance@example.invalid",
            "GIT_COMMITTER_NAME": "Acceptance Tester",
            "GIT_COMMITTER_EMAIL": "acceptance@example.invalid",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    if extra:
        env.update(extra)
    return env


def _git(cwd: Path, *args: str, check: bool = True, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        env=_clean_env(env),
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed in {cwd}: {proc.stderr}")
    return proc


def _run_py(script_rel: str, root: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    script = root / script_rel
    return subprocess.run(
        [sys.executable, "-B", str(script), *args],
        cwd=str(root),
        env=_clean_env(env),
        capture_output=True,
        text=True,
        check=False,
    )


def _bucket_dir(store: Path, workspace_root: Path) -> Path:
    root_real = workspace_root.resolve()
    home_real = Path.home().resolve()
    names = sl._candidate_bucket_names(workspace_root, root_real, home_real)
    bdir = store / names[0]
    bdir.mkdir(parents=True, exist_ok=True)
    return bdir


def _write_transcript(
    bucket: Path,
    filename: str,
    *,
    session_id: str,
    cwd: Path,
    messages: list[str],
) -> Path:
    lines = [
        json.dumps(
            {
                "type": "session",
                "version": 3,
                "id": session_id,
                "timestamp": "2026-12-11T10:00:00Z",
                "cwd": str(cwd.resolve()),
            }
        )
    ]
    prev: str | None = None
    for idx, msg in enumerate(messages, start=1):
        mid = f"m{idx}"
        lines.append(json.dumps({"type": "message", "id": mid, "parentId": prev, "content": msg}))
        prev = mid
    fp = bucket / filename
    fp.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    return fp


def _append_message(fp: Path, msg_id: str, parent_id: str, content: str) -> bytes:
    line = (json.dumps({"type": "message", "id": msg_id, "parentId": parent_id, "content": content}) + "\n").encode("utf-8")
    existing = fp.read_bytes()
    updated = existing + line
    fp.write_bytes(updated)
    return updated


def _commit_receipt_file(
    repo: Path,
    *,
    ws_id: str,
    session_id: str,
    boundary: Any,
    knowledge_commit: str,
    prev_sha: str | None = None,
    prev_boundary: Any = None,
    reconciled: list[str] | None = None,
    outcome: str = "persisted",
) -> tuple[str, Path]:
    _, digest, raw = sl.build_receipt_payload(
        workspace_id=ws_id,
        source_namespace=sl.SOURCE_NAMESPACE_OMP,
        session_id=session_id,
        previous_receipt_sha256=prev_sha,
        previous_boundary=prev_boundary,
        reviewed_boundary=boundary,
        knowledge_commit=knowledge_commit,
        git_object_format="sha1",
        review_outcome=outcome,
        reconciled_receipt_sha256s=reconciled or (),
    )
    rel = f"{bc.SESSION_REVIEWS_REL_DIR}/{digest}.json"
    out = repo / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(raw)
    _git(repo, "add", "--", rel)
    _git(repo, "commit", "-q", "-m", f"chore(checkpoint): receipt {digest[:12]}")
    return digest, out


class SimulatedMachine:
    """Isolated simulated workstation with its own workspace root and OMP store."""

    def __init__(self, machine_dir: Path, name: str) -> None:
        self.name = name
        self.machine_dir = machine_dir
        self.repo = machine_dir / "brain"
        self.omp_store = machine_dir / "omp_sessions"
        self.omp_store.mkdir(parents=True, exist_ok=True)

    @property
    def local_dir(self) -> Path:
        return self.repo / "local"

    def bucket(self) -> Path:
        return _bucket_dir(self.omp_store, self.repo)

    def clone_from(self, src_repo: Path, *, detach_origin: bool = False, depth: int | None = None) -> Path:
        cmd = ["git", "clone", "-q"]
        if depth is not None:
            cmd.extend(["--depth", str(depth), f"file://{src_repo.resolve()}"])
        else:
            cmd.append(str(src_repo))
        cmd.append(str(self.repo))
        proc = subprocess.run(cmd, env=_clean_env(), capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise AssertionError(f"git clone failed: {proc.stderr}")
        _git(self.repo, "config", "user.name", f"Owner ({self.name})")
        _git(self.repo, "config", "user.email", f"{self.name}@example.invalid")
        if detach_origin:
            _git(self.repo, "remote", "remove", "origin")
        return self.repo.resolve()


class MultiMachineAcceptanceTests(unittest.TestCase):
    """End-to-end 22-scenario simulated multi-machine acceptance suite."""

    _class_td: tempfile.TemporaryDirectory[str]
    _starter_origin: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._class_td = tempfile.TemporaryDirectory(prefix="sb-phase4-starter-")
        base = Path(cls._class_td.name)
        src_work = base / "starter-work"
        src_work.mkdir(parents=True, exist_ok=True)
        for rel in STARTER_FILES:
            src = REPO_ROOT / rel
            dst = src_work / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_symlink():
                dst.symlink_to(os.readlink(src))
            else:
                shutil.copyfile(src, dst)
                shutil.copymode(src, dst)

        # Commit starter files first so committed Git HEAD exists, then generate committed-HEAD dashboard
        # and fold it into the clean single starter commit (dashboard/index.html is excluded from source_digest).
        _git(src_work, "init", "-q", "-b", "main")
        _git(src_work, "config", "user.name", "Starter Builder")
        _git(src_work, "config", "user.email", "starter@example.invalid")
        _git(src_work, "add", "--", *STARTER_FILES)
        _git(src_work, "commit", "-q", "-m", "chore(starter): clean synthetic starter baseline")
        bd.generate_dashboard(src_work)
        _git(src_work, "add", "--", bc.DASHBOARD_REL_PATH)
        _git(src_work, "commit", "-q", "--amend", "--no-edit")
        cls._starter_origin = base / "starter-origin.git"
        proc = subprocess.run(
            ["git", "clone", "-q", "--bare", str(src_work), str(cls._starter_origin)],
            env=_clean_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(f"Failed creating bare starter repo: {proc.stderr}")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._class_td.cleanup()

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="sb-mma-")
        self.base = Path(self._td.name).resolve()
        self.machine_a = SimulatedMachine(self.base / "machine_a", "machine-a")
        self.machine_b = SimulatedMachine(self.base / "machine_b", "machine-b")
        self.remote_bare = self.base / "remotes" / "owner-private.git"
        self.remote_bare.parent.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _init_private_bare_remote(self) -> Path:
        proc = subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(self.remote_bare)],
            env=_clean_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        return self.remote_bare

    def _push_machine_to_private_remote(self, m: SimulatedMachine) -> None:
        remotes = _git(m.repo, "remote").stdout.split()
        if "private" not in remotes:
            _git(m.repo, "remote", "add", "private", str(self.remote_bare))
        _git(m.repo, "push", "-q", "private", "main")

    # ------------------------------------------------------------------
    # Scenario 1: Fresh starter clone has no inherited knowledge or UUID
    # ------------------------------------------------------------------
    def test_01_fresh_starter_clone_has_no_inherited_knowledge_or_workspace_id(self) -> None:
        repo = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        self.assertFalse((repo / bc.WORKSPACE_REL_PATH).exists())
        self.assertFalse((repo / "local").exists())
        self.assertEqual(sorted(p.name for p in (repo / "memory").iterdir()), ["MEMORY.md"])
        for area in ("personal", "work", "lab"):
            self.assertEqual(sorted(p.name for p in (repo / area / "history/sessions").iterdir()), [".gitkeep"])
        self.assertEqual(sorted(p.name for p in (repo / bc.SESSION_REVIEWS_REL_DIR).iterdir()), [".gitkeep"])
        self.assertEqual(sorted(p.name for p in (repo / bc.SESSION_OBSERVATIONS_REL_DIR).iterdir()), [".gitkeep"])

        health = bh.HealthAuditor(repo, mode="full", release=False).run()
        self.assertTrue(health["passed"], msg=health["findings"])
        self.assertEqual(health["counts"]["blocking"], 0)
        self.assertEqual(health["workspace_status"], "uninitialized_starter")
        self.assertIsNone(health["workspace_id"])
        self.assertFalse((repo / bc.WORKSPACE_REL_PATH).exists(), "Read-only health must not initialize workspace")
        self.assertFalse((repo / "local").exists(), "Read-only health must not create local/")

        dash = bd.check_dashboard_freshness(repo)
        self.assertTrue(dash["ok"], msg=dash)
        self.assertEqual(dash["freshness_status"], "current")
        snap = bd.collect_dashboard_snapshot(repo)
        self.assertEqual(snap["overview"]["projects_active"], 0)
        self.assertEqual(snap["overview"]["session_events_count"], 0)
        self.assertEqual(snap["overview"]["memory_cards_indexed"], 0)
        self.assertEqual(snap["overview"]["lessons_count"], 0)
        self.assertEqual(snap["overview"]["committed_receipts_count"], 0)

    # ------------------------------------------------------------------
    # Scenario 2: Independently initialized owners get distinct UUIDs
    # ------------------------------------------------------------------
    def test_02_independent_owners_receive_different_workspace_uuids(self) -> None:
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        repo_b = self.machine_b.clone_from(self._starter_origin, detach_origin=True)

        ws_a, created_a = bc.ensure_workspace_identity(repo_a)
        ws_b, created_b = bc.ensure_workspace_identity(repo_b)
        self.assertTrue(created_a)
        self.assertTrue(created_b)
        self.assertNotEqual(ws_a, ws_b)
        self.assertEqual(uuid.UUID(ws_a).version, 4)
        self.assertEqual(uuid.UUID(ws_b).version, 4)

    # ------------------------------------------------------------------
    # Scenario 3: Clones of the same initialized Brain keep shared UUID
    # ------------------------------------------------------------------
    def test_03_clones_of_same_initialized_brain_retain_shared_workspace_uuid(self) -> None:
        self._init_private_bare_remote()
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        (repo_a / "work/projects").mkdir(parents=True, exist_ok=True)
        (repo_a / "work/projects/shared-id.md").write_text("# Shared ID Project\n\nStatus: active\n", encoding="utf-8")

        res = ckpt.run_checkpoint(
            repo_a,
            paths=["work/projects/shared-id.md"],
            message="docs(work): initialize workspace on machine a",
            no_omp=True,
            env={},
        )
        self.assertTrue(res["ok"], msg=res)
        ws_a, errs_a = bc.load_workspace(repo_a)
        self.assertEqual(errs_a, [])
        self.assertIsNotNone(ws_a)

        self._push_machine_to_private_remote(self.machine_a)
        repo_b = self.machine_b.clone_from(self.remote_bare)
        ws_b, errs_b = bc.load_workspace(repo_b)
        self.assertEqual(errs_b, [])
        self.assertEqual(ws_b, ws_a)

        # Relocating repo_b to a brand-new path preserves identical workspace_id.
        relocated = self.base / "machine_b_relocated" / "deep" / "brain-copy"
        relocated.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(repo_b), str(relocated))
        ws_reloc, errs_reloc = bc.load_workspace(relocated)
        self.assertEqual(errs_reloc, [])
        self.assertEqual(ws_reloc, ws_a)

    # ------------------------------------------------------------------
    # Scenario 4: Canonical knowledge, memory, lessons, history survive
    # ------------------------------------------------------------------
    def test_04_canonical_knowledge_memory_lessons_and_history_survive_transfer(self) -> None:
        self._init_private_bare_remote()
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        (repo_a / "work/projects").mkdir(parents=True, exist_ok=True)

        proj_rel = "work/projects/lab-network-migration.md"
        hist_rel = "work/history/sessions/2026-12-11.md"
        mem_rel = "memory/lab_vlan_policy.md"

        proj_txt = (
            "# Lab Network Migration (PROJ-1042)\n\n"
            "- **Status:** active\n"
            "- **Updated:** 2026-12-11\n\n"
            "## Decisions\n\n"
            "- Preserve management VLAN 199 on gateway lab-gw01.example.invalid (192.0.2.10/24).\n"
        )
        hist_txt = (
            "# Session History — 2026-12-11\n\n"
            "### 2026-12-11 — [Lab Network Migration]\n"
            "- Started [[work/projects/lab-network-migration.md]] and locked management VLAN 199 constraint.\n"
        )
        mem_txt = (
            "# Memory: Lab Management VLAN Policy\n\n"
            "- **Observed:** 2026-12-11\n"
            "- **Source:** [[work/projects/lab-network-migration.md]]\n\n"
            "All test lab migrations preserve management VLAN 199.\n"
        )
        (repo_a / proj_rel).write_text(proj_txt, encoding="utf-8")
        (repo_a / hist_rel).write_text(hist_txt, encoding="utf-8")
        (repo_a / mem_rel).write_text(mem_txt, encoding="utf-8")

        mem_idx = (repo_a / "memory/MEMORY.md").read_text(encoding="utf-8")
        (repo_a / "memory/MEMORY.md").write_text(
            mem_idx.rstrip() + "\n- [[memory/lab_vlan_policy.md]]: Management VLAN 199 preservation policy.\n",
            encoding="utf-8",
        )
        lessons_txt = (repo_a / "skills/lessons.md").read_text(encoding="utf-8")
        (repo_a / "skills/lessons.md").write_text(
            lessons_txt.rstrip()
            + "\n\n### 2026-12-11 — Preserve Management VLAN Before Cutover\n"
            + "- **What happened:** Draft topology omitted management VLAN 199 trunk tagging.\n"
            + "- **Promoted to:** [[memory/lab_vlan_policy.md]]\n"
            + "\n### 2026-12-11 — Temporary Lab Cable Label Typo\n"
            + "- **What happened:** Swapped patch label on bench switch 2.\n"
            + "- **Disposition:** ledger-only\n",
            encoding="utf-8",
        )

        res = ckpt.run_checkpoint(
            repo_a,
            paths=[proj_rel, hist_rel, mem_rel, "memory/MEMORY.md", "skills/lessons.md"],
            message="docs(work): file migration project, history, memory, and lessons",
            no_omp=True,
            env={},
        )
        self.assertTrue(res["ok"], msg=res)
        self._push_machine_to_private_remote(self.machine_a)

        repo_b = self.machine_b.clone_from(self.remote_bare)
        for rel in (proj_rel, hist_rel, mem_rel, "memory/MEMORY.md", "skills/lessons.md"):
            self.assertEqual((repo_b / rel).read_bytes(), (repo_a / rel).read_bytes(), msg=f"Mismatch in {rel}")

        health_b = bh.HealthAuditor(repo_b, mode="full", release=False).run()
        self.assertTrue(health_b["passed"], msg=health_b["findings"])
        self.assertEqual(health_b["counts"]["blocking"], 0)

        for q, expected_path in (
            ("PROJ-1042", proj_rel),
            ("lab-gw01.example.invalid", proj_rel),
            ("management VLAN 199", mem_rel),
            ("locked management VLAN 199 constraint", hist_rel),
            ("Temporary Lab Cable Label Typo", "skills/lessons.md"),
        ):
            sr = bs.perform_search(repo_b, q, engine="auto")
            self.assertTrue(sr["results"], msg=f"No search hits on Machine B for {q!r}")
            self.assertIn(expected_path, [r["path"] for r in sr["results"][:3]], msg=sr["results"])
    # ------------------------------------------------------------------
    # Scenario 5: SQLite absent on fresh clone and reconstructs auto
    # ------------------------------------------------------------------
    def test_05_sqlite_absent_on_fresh_clone_and_reconstructs_automatically(self) -> None:
        self._init_private_bare_remote()
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        (repo_a / "work/projects").mkdir(parents=True, exist_ok=True)
        (repo_a / "work/projects/rebuild-check.md").write_text(
            "# Auto Rebuild Verification\n\nStatus: active\nIdentifier: TOKEN-AUTO-REBUILD-991\n",
            encoding="utf-8",
        )
        res = ckpt.run_checkpoint(
            repo_a,
            paths=["work/projects/rebuild-check.md"],
            message="docs(work): add search rebuild fixture",
            no_omp=True,
            env={},
        )
        self.assertTrue(res["ok"], msg=res)
        # Build SQLite on Machine A.
        sr_a = bs.perform_search(repo_a, "TOKEN-AUTO-REBUILD-991", engine="fts5")
        self.assertEqual(sr_a["engine"], "sqlite-fts5")
        self.assertTrue((repo_a / bs.DB_REL_PATH).is_file())
        self._push_machine_to_private_remote(self.machine_a)

        # Clone on Machine B: SQLite MUST be absent in Git tree and worktree.
        repo_b = self.machine_b.clone_from(self.remote_bare)
        self.assertFalse((repo_b / bs.DB_REL_PATH).exists())
        self.assertFalse((repo_b / "local").exists())
        tracked_local = _git(repo_b, "ls-files", "local/").stdout.strip()
        self.assertEqual(tracked_local, "")

        # Read-only --status keeps SQLite absent.
        st_before = bs.inspect_index_status(repo_b)
        self.assertFalse((repo_b / bs.DB_REL_PATH).exists())
        self.assertEqual(st_before["db_status"], "missing")

        # First search query reconstructs SQLite automatically.
        sr_b = bs.perform_search(repo_b, "TOKEN-AUTO-REBUILD-991", engine="auto")
        self.assertEqual(sr_b["engine"], "sqlite-fts5")
        self.assertTrue((repo_b / bs.DB_REL_PATH).is_file())
        self.assertEqual(sr_b["results"][0]["path"], "work/projects/rebuild-check.md")

    # ------------------------------------------------------------------
    # Scenario 6: Cold and incremental search return identical ordering
    # ------------------------------------------------------------------
    def test_06_cold_and_incremental_search_produce_identical_ordered_results(self) -> None:
        self._init_private_bare_remote()
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        (repo_a / "work/projects").mkdir(parents=True, exist_ok=True)
        (repo_a / "work/projects/alpha.md").write_text(
            "# Alpha Core Routing\n\nStatus: active\nPrefix 198.51.100.10/24 and gateway lab-edge-01.\n",
            encoding="utf-8",
        )
        (repo_a / "work/projects/beta.md").write_text(
            "# Beta Routing Notes\n\nStatus: active\nSecondary reference to lab-edge-01 failover.\n",
            encoding="utf-8",
        )
        (repo_a / "work/projects/obsolete.md").write_text(
            "# Obsolete Note\n\nStatus: closed\nOld gateway lab-edge-01 note to be deleted.\n",
            encoding="utf-8",
        )
        # Initial build on Machine A.
        bs.perform_search(repo_a, "lab-edge-01", engine="fts5")

        # Incremental mutations on Machine A: add, edit, rename, delete.
        (repo_a / "work/projects/gamma.md").write_text(
            "# Gamma Telemetry\n\nStatus: active\nMonitors 198.51.100.10 and PROJ-7788 metrics.\n",
            encoding="utf-8",
        )
        (repo_a / "work/projects/alpha.md").write_text(
            "# Alpha Core Routing\n\nStatus: active\nPrefix 198.51.100.10/24 and gateway lab-edge-01.\n\n## Failover\n\nActive standby PROJ-7788.\n",
            encoding="utf-8",
        )
        (repo_a / "work/projects/beta.md").rename(repo_a / "work/projects/beta-renamed.md")
        (repo_a / "work/projects/obsolete.md").unlink()

        res = ckpt.run_checkpoint(
            repo_a,
            paths=["work/projects/alpha.md", "work/projects/beta-renamed.md", "work/projects/gamma.md"],
            message="docs(work): finalize corpus mutations for search equivalence",
            no_omp=True,
            env={},
        )
        self.assertTrue(res["ok"], msg=res)
        self._push_machine_to_private_remote(self.machine_a)

        # Clone on Machine B (cold index from scratch).
        repo_b = self.machine_b.clone_from(self.remote_bare)

        queries = ("lab-edge-01", "198.51.100.10", "PROJ-7788", "failover routing", '"Active standby"')
        # Evaluate ALL queries on original incremental index (Machine A) and cold clone (Machine B)
        # BEFORE forcing a cold rebuild on Machine A so every query exercises original incremental state!
        inc_a_results: dict[str, list[tuple[str, int, int]]] = {}
        cold_b_results: dict[str, list[tuple[str, int, int]]] = {}
        for q in queries:
            inc_a = bs.perform_search(repo_a, q, engine="fts5")
            cold_b = bs.perform_search(repo_b, q, engine="fts5")
            inc_a_results[q] = [(r["path"], r["ordinal"], r["start_line"]) for r in inc_a["results"]]
            cold_b_results[q] = [(r["path"], r["ordinal"], r["start_line"]) for r in cold_b["results"]]
            self.assertTrue(inc_a_results[q], msg=f"Expected hits for {q!r}")
            self.assertEqual(inc_a_results[q], cold_b_results[q], msg=f"Machine A incremental != Machine B cold for {q!r}")

        # Now cold-rebuild Machine A once and confirm all queries match identically.
        for idx, q in enumerate(queries):
            cold_a = bs.perform_search(repo_a, q, engine="fts5", rebuild=(idx == 0))
            key_cold_a = [(r["path"], r["ordinal"], r["start_line"]) for r in cold_a["results"]]
            self.assertEqual(inc_a_results[q], key_cold_a, msg=f"Machine A incremental != Machine A cold rebuild for {q!r}")
    # ------------------------------------------------------------------
    # Scenario 7: Direct search fallback operates without FTS5
    # ------------------------------------------------------------------
    def test_07_direct_search_fallback_operates_without_fts5(self) -> None:
        repo_b = self.machine_b.clone_from(self._starter_origin, detach_origin=True)
        (repo_b / "lab/projects").mkdir(parents=True, exist_ok=True)
        (repo_b / "lab/projects/fallback-probe.md").write_text(
            "# Direct Fallback Probe\n\nStatus: active\nTracking identifier PROJ-NOFTS-404 on 203.0.113.55.\n",
            encoding="utf-8",
        )
        res_fb = bs.perform_search(repo_b, "PROJ-NOFTS-404", engine="auto", _force_fts5_unavailable=True)
        self.assertEqual(res_fb["engine"], "direct-fallback")
        self.assertEqual(res_fb["fallback_reason"], "fts5_unavailable")
        self.assertFalse((repo_b / bs.DB_REL_PATH).exists())
        self.assertEqual(res_fb["results"][0]["path"], "lab/projects/fallback-probe.md")

        # CLI --engine direct also works cleanly without FTS5 or SQLite DB.
        proc = _run_py("_meta/brain-search.py", repo_b, "--engine", "direct", "--json", "203.0.113.55")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        cli_data = json.loads(proc.stdout)
        self.assertEqual(cli_data["engine"], "direct-file")
        self.assertEqual(cli_data["results"][0]["path"], "lab/projects/fallback-probe.md")
        self.assertEqual(bs.perform_search(repo_b, "NONEXISTENT-XYZ-999", engine="direct")["results"], [])

    # ------------------------------------------------------------------
    # Scenario 8: Relocated workspaces produce byte-identical dashboards
    # ------------------------------------------------------------------
    def test_08_relocated_workspaces_produce_byte_identical_dashboard_snapshots(self) -> None:
        self._init_private_bare_remote()
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        (repo_a / "work/projects").mkdir(parents=True, exist_ok=True)
        (repo_a / "work/projects/deterministic.md").write_text(
            "# Deterministic Render Project\n\nStatus: active\nUpdated: 2026-12-11\n",
            encoding="utf-8",
        )
        # Add an unrelated uncommitted draft that MUST NEVER leak into Commit D or Machine B!
        (repo_a / "work/projects/uncommitted-draft.md").write_text(
            "# UNCOMMITTED DRAFT DO NOT LEAK\n\nStatus: active\n",
            encoding="utf-8",
        )
        res = ckpt.run_checkpoint(
            repo_a,
            paths=["work/projects/deterministic.md"],
            message="docs(work): add deterministic render fixture",
            no_omp=True,
            env={},
        )
        self.assertTrue(res["ok"], msg=res)
        self.assertEqual(res["dashboard_status"], "committed", msg=res)
        self.assertIsNotNone(res.get("commit_d"))
        html_a = (repo_a / bc.DASHBOARD_REL_PATH).read_bytes()
        self.assertNotIn(b"UNCOMMITTED DRAFT DO NOT LEAK", html_a)
        self.assertIn(b"Deterministic Render Project", html_a)
        self._push_machine_to_private_remote(self.machine_a)

        # Clone into a deeply nested relocated path on Machine B (without uncommitted draft):
        # dashboard MUST immediately be `current`, byte-identical, and free of paths or uncommitted leaks!
        m_reloc = SimulatedMachine(self.base / "machine_b_alt" / "nested_dir" / "relocated", "machine-b")
        repo_b = m_reloc.clone_from(self.remote_bare)
        chk_b = bd.check_dashboard_freshness(repo_b)
        self.assertTrue(chk_b["ok"], msg=chk_b)
        self.assertEqual(chk_b["freshness_status"], "current")

        gen_b = bd.generate_dashboard(repo_b)
        html_b = (repo_b / bc.DASHBOARD_REL_PATH).read_bytes()
        self.assertEqual(res["dashboard"]["source_digest"], gen_b["source_digest"])
        self.assertEqual(html_a, html_b, "Dashboard HTML must be byte-identical across relocated roots")
        self.assertNotIn(str(repo_a).encode("utf-8"), html_b)
        self.assertNotIn(str(repo_b).encode("utf-8"), html_b)
    # ------------------------------------------------------------------
    # Scenario 9: Dashboard freshness detects portable input changes
    # ------------------------------------------------------------------
    def test_09_dashboard_freshness_detects_meaningful_portable_input_changes(self) -> None:
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        bd.generate_dashboard(repo_a)
        self.assertEqual(bd.check_dashboard_freshness(repo_a)["freshness_status"], "current")

        # Ignored local/scratch files AND uncommitted worktree edits must NOT stale committed-HEAD dashboard.
        (repo_a / "scratch").mkdir(exist_ok=True)
        (repo_a / "scratch/ignore-me.md").write_text("# Scratch Only\n", encoding="utf-8")
        (repo_a / "local").mkdir(exist_ok=True)
        (repo_a / "local/cache.tmp").write_text("temp", encoding="utf-8")
        (repo_a / "work/projects").mkdir(parents=True, exist_ok=True)
        (repo_a / "work/projects/freshness-delta.md").write_text("# Freshness Delta\n\nStatus: active\n", encoding="utf-8")
        self.assertEqual(bd.check_dashboard_freshness(repo_a)["freshness_status"], "current")

        # Committing a meaningful portable note change -> stale (read-only check does not rewrite HTML).
        before_bytes = (repo_a / bc.DASHBOARD_REL_PATH).read_bytes()
        _git(repo_a, "add", "work/projects/freshness-delta.md")
        _git(repo_a, "commit", "-q", "-m", "docs(work): commit freshness delta")
        chk_note = bd.check_dashboard_freshness(repo_a)
        self.assertFalse(chk_note["ok"])
        self.assertEqual(chk_note["freshness_status"], "stale")
        self.assertEqual((repo_a / bc.DASHBOARD_REL_PATH).read_bytes(), before_bytes)

        # Regenerate -> current; then commit state/config.json change -> stale.
        bd.generate_dashboard(repo_a)
        self.assertEqual(bd.check_dashboard_freshness(repo_a)["freshness_status"], "current")
        cfg = json.loads((repo_a / bc.CONFIG_REL_PATH).read_text(encoding="utf-8"))
        cfg["retrieval"]["default_limit"] = 15
        (repo_a / bc.CONFIG_REL_PATH).write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        _git(repo_a, "add", bc.CONFIG_REL_PATH)
        _git(repo_a, "commit", "-q", "-m", "chore(state): update retrieval default_limit")
        self.assertEqual(bd.check_dashboard_freshness(repo_a)["freshness_status"], "stale")

        # Regenerate -> current; then commit template change -> stale.
        bd.generate_dashboard(repo_a)
        tpl = (repo_a / "_templates/project.md").read_text(encoding="utf-8")
        (repo_a / "_templates/project.md").write_text(tpl + "\n<!-- template delta -->\n", encoding="utf-8")
        _git(repo_a, "add", "_templates/project.md")
        _git(repo_a, "commit", "-q", "-m", "docs(templates): update project template")
        self.assertEqual(bd.check_dashboard_freshness(repo_a)["freshness_status"], "stale")

        # Tampered HTML retaining digest -> invalid_or_unverifiable.
        bd.generate_dashboard(repo_a)
        tampered = (repo_a / bc.DASHBOARD_REL_PATH).read_text(encoding="utf-8").replace("Overview", "TamperedView", 1)
        (repo_a / bc.DASHBOARD_REL_PATH).write_text(tampered, encoding="utf-8")
        self.assertEqual(bd.check_dashboard_freshness(repo_a)["freshness_status"], "invalid_or_unverifiable")
    # ------------------------------------------------------------------
    # Scenario 10: Independent offline review receipts merge cleanly
    # ------------------------------------------------------------------
    def test_10_independent_offline_review_receipts_merge_without_losing_history(self) -> None:
        self._init_private_bare_remote()
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        bc.ensure_workspace_identity(repo_a)
        _git(repo_a, "add", bc.WORKSPACE_REL_PATH)
        _git(repo_a, "commit", "-q", "-m", "chore(state): initialize shared workspace")
        self._push_machine_to_private_remote(self.machine_a)

        repo_b = self.machine_b.clone_from(self.remote_bare)

        # Offline on Machine A: review session S1 and save note A.
        sid_a = "01c00010-aaaa-4000-8000-000000000001"
        _write_transcript(self.machine_a.bucket(), "sa.jsonl", session_id=sid_a, cwd=repo_a, messages=["Machine A note"])
        (repo_a / "work/note-a.md").write_text("# Note A\n\nSaved offline on Machine A.\n", encoding="utf-8")
        res_a = ckpt.run_checkpoint(
            repo_a,
            paths=["work/note-a.md"],
            message="docs(work): offline commit on machine a",
            review_sessions=[sid_a],
            omp_sessions_dir=self.machine_a.omp_store,
            env={},
        )
        self.assertTrue(res_a["ok"], msg=res_a)
        self.assertIn(sid_a, res_a["acknowledged_sessions"])
        rec_files_a = [p.name for p in (repo_a / bc.SESSION_REVIEWS_REL_DIR).glob("*.json")]
        self.assertEqual(len(rec_files_a), 1)

        # Offline on Machine B: review session S2 and save note B.
        sid_b = "01c00010-bbbb-4000-8000-000000000002"
        _write_transcript(self.machine_b.bucket(), "sb.jsonl", session_id=sid_b, cwd=repo_b, messages=["Machine B note"])
        (repo_b / "work/note-b.md").write_text("# Note B\n\nSaved offline on Machine B.\n", encoding="utf-8")
        res_b = ckpt.run_checkpoint(
            repo_b,
            paths=["work/note-b.md"],
            message="docs(work): offline commit on machine b",
            review_sessions=[sid_b],
            omp_sessions_dir=self.machine_b.omp_store,
            env={},
        )
        self.assertTrue(res_b["ok"], msg=res_b)
        self.assertIn(sid_b, res_b["acknowledged_sessions"])
        rec_files_b = [p.name for p in (repo_b / bc.SESSION_REVIEWS_REL_DIR).glob("*.json")]
        self.assertEqual(len(rec_files_b), 1)

        # Synchronize: A pushes, B fetches + merges. Canonical notes and immutable receipts
        # merge conflict-free; only the single derived `dashboard/index.html` file conflicts when
        # both offline branches created Commit D and resolves cleanly by regenerating from merged HEAD.
        self._push_machine_to_private_remote(self.machine_a)
        _git(repo_b, "fetch", "-q", "origin", "main")
        merge_proc = _git(repo_b, "merge", "-q", "--no-edit", "origin/main", check=False)
        if merge_proc.returncode != 0:
            unmerged = [p for p in _git(repo_b, "diff", "--name-only", "--diff-filter=U").stdout.splitlines() if p]
            self.assertEqual(unmerged, [bc.DASHBOARD_REL_PATH], msg=f"Unexpected non-dashboard merge conflict: {unmerged}")
            _git(repo_b, "checkout", "--ours", "--", bc.DASHBOARD_REL_PATH)
            _git(repo_b, "add", "--", bc.DASHBOARD_REL_PATH)
            _git(repo_b, "commit", "-q", "--no-edit")
            bd.generate_dashboard(repo_b)
            res_d_merge = ckpt.run_checkpoint(
                repo_b,
                paths=[bc.DASHBOARD_REL_PATH],
                message="docs(dashboard): regenerate merged offline snapshot",
                no_omp=True,
            )
            self.assertTrue(res_d_merge["ok"], msg=res_d_merge)

        # Both notes, both immutable receipts, and the merged dashboard snapshot survive cleanly on Machine B.
        self.assertTrue((repo_b / "work/note-a.md").is_file())
        self.assertTrue((repo_b / "work/note-b.md").is_file())
        self.assertTrue((repo_b / bc.SESSION_REVIEWS_REL_DIR / rec_files_a[0]).is_file())
        self.assertTrue((repo_b / bc.SESSION_REVIEWS_REL_DIR / rec_files_b[0]).is_file())
        self.assertEqual(bd.check_dashboard_freshness(repo_b)["freshness_status"], "current")

        st_b = sl.evaluate_ledger_status(repo_b, omp_sessions_dir=self.machine_b.omp_store, env={})
        by_sid = {s["session_id"]: s for s in st_b["sessions"]}
        self.assertEqual(by_sid[sid_b]["status"], "reviewed_verified")
        self.assertEqual(by_sid[sid_a]["status"], "reviewed_source_unavailable")
        self.assertEqual(st_b["portable_records"]["committed_receipts"], 2)
    # ------------------------------------------------------------------
    # Scenarios 11 & 12: Divergent receipts do not silently advance &
    # resolving conflicts requires sufficient verified evidence
    # ------------------------------------------------------------------
    def test_11_and_12_divergent_receipts_block_advancement_and_require_verified_resolution(self) -> None:
        self._init_private_bare_remote()
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        ws_id, _ = bc.ensure_workspace_identity(repo_a)
        _git(repo_a, "add", bc.WORKSPACE_REL_PATH)
        _git(repo_a, "commit", "-q", "-m", "chore(state): init shared workspace")

        sid = "01c00011-1111-4000-8000-000000000001"
        fa = _write_transcript(self.machine_a.bucket(), "shared.jsonl", session_id=sid, cwd=repo_a, messages=["turn 1"])
        b0_bytes = fa.read_bytes()
        b0 = sl.PrefixBoundary(len(b0_bytes), bc.sha256_bytes(b0_bytes))

        # Shared genesis receipt R0 at b0 before divergence.
        (repo_a / "work/base.md").write_text("# Base\n", encoding="utf-8")
        _git(repo_a, "add", "work/base.md")
        _git(repo_a, "commit", "-q", "-m", "docs(work): base note")
        k0 = _git(repo_a, "rev-parse", "HEAD").stdout.strip()
        r0_sha, _ = _commit_receipt_file(repo_a, ws_id=ws_id, session_id=sid, boundary=b0, knowledge_commit=k0)
        self._push_machine_to_private_remote(self.machine_a)

        # Machine B clones at R0; both machines independently advance the same session offline.
        repo_b = self.machine_b.clone_from(self.remote_bare)
        b1_bytes = _append_message(fa, "m2", "m1", "turn 2")
        b1 = sl.PrefixBoundary(len(b1_bytes), bc.sha256_bytes(b1_bytes))
        b2_bytes = _append_message(fa, "m3", "m2", "turn 3 longer extension")
        b2 = sl.PrefixBoundary(len(b2_bytes), bc.sha256_bytes(b2_bytes))

        # Machine A commits R_A at b1 from R0.
        (repo_a / "work/branch-a.md").write_text("# Branch A\n", encoding="utf-8")
        _git(repo_a, "add", "work/branch-a.md")
        _git(repo_a, "commit", "-q", "-m", "docs(work): branch a")
        ka = _git(repo_a, "rev-parse", "HEAD").stdout.strip()
        ra_sha, _ = _commit_receipt_file(
            repo_a, ws_id=ws_id, session_id=sid, boundary=b1, knowledge_commit=ka, prev_sha=r0_sha, prev_boundary=b0
        )

        # Machine B commits R_B at b2 directly from R0 (competing tip with greater offset!).
        (repo_b / "work/branch-b.md").write_text("# Branch B\n", encoding="utf-8")
        _git(repo_b, "add", "work/branch-b.md")
        _git(repo_b, "commit", "-q", "-m", "docs(work): branch b")
        kb = _git(repo_b, "rev-parse", "HEAD").stdout.strip()
        rb_sha, _ = _commit_receipt_file(
            repo_b, ws_id=ws_id, session_id=sid, boundary=b2, knowledge_commit=kb, prev_sha=r0_sha, prev_boundary=b0
        )

        # Merge B into A.
        _git(repo_a, "fetch", "-q", str(repo_b), "main:refs/remotes/mb/main")
        _git(repo_a, "merge", "-q", "--no-edit", "refs/remotes/mb/main")

        # Scenario 11: Without source, MUST NOT silently take greater offset b2 -> holds at common boundary b0!
        empty_store = self.base / "no_src_store"
        empty_store.mkdir()
        st_nosrc = sl.evaluate_ledger_status(repo_a, omp_sessions_dir=empty_store, env={})
        s_nosrc = st_nosrc["sessions"][0]
        self.assertEqual(s_nosrc["status"], "conflicting_review_evidence")
        self.assertEqual(sorted(s_nosrc["receipt_tips"]), sorted([ra_sha, rb_sha]))
        self.assertEqual(s_nosrc["effective_boundary"], b0.to_dict())
        self.assertEqual(s_nosrc["common_boundary"], b0.to_dict())

        # Scenario 12a: Even with local transcript, if the transcript does NOT verify one of the tips,
        # checkpoint MUST refuse to silently resolve the conflict.
        bad_store = self.base / "diverged_src_store"
        bad_store.mkdir()
        bad_bucket = _bucket_dir(bad_store, repo_a)
        bad_fp = _write_transcript(bad_bucket, "shared.jsonl", session_id=sid, cwd=repo_a, messages=["turn 1", "ALT turn 2"])
        self.assertTrue(bad_fp.is_file())
        cap_bad = sl.capture_review_boundaries(repo_a, session_ids=[sid], omp_sessions_dir=bad_store, env={})
        self.assertEqual(cap_bad["captured"], [])
        self.assertTrue(cap_bad["skipped"])
        head_before_bad_rec = _git(repo_a, "rev-parse", "HEAD").stdout.strip()
        with self.assertRaises(ckpt.CheckpointError):
            ckpt.run_checkpoint(
                repo_a,
                review_sessions=[sid],
                no_new_knowledge=True,
                omp_sessions_dir=bad_store,
                env={},
            )
        self.assertEqual(_git(repo_a, "rev-parse", "HEAD").stdout.strip(), head_before_bad_rec)
        # Scenario 12b: With verified local transcript proving BOTH tips are prefixes of b2,
        # explicit reconciliation checkpoint resolves conflict while preserving R_A and R_B!
        st_with_src = sl.evaluate_ledger_status(repo_a, omp_sessions_dir=self.machine_a.omp_store, env={})
        self.assertEqual(st_with_src["sessions"][0]["status"], "conflicting_review_evidence")
        self.assertEqual(sorted(st_with_src["sessions"][0]["source_compatible_tips"]), sorted([ra_sha, rb_sha]))

        res_rec = ckpt.run_checkpoint(
            repo_a,
            review_sessions=[sid],
            no_new_knowledge=True,
            omp_sessions_dir=self.machine_a.omp_store,
            env={},
        )
        self.assertTrue(res_rec["ok"], msg=res_rec)
        self.assertTrue((repo_a / bc.SESSION_REVIEWS_REL_DIR / f"{ra_sha}.json").is_file())
        self.assertTrue((repo_a / bc.SESSION_REVIEWS_REL_DIR / f"{rb_sha}.json").is_file())

        st_resolved = sl.evaluate_ledger_status(repo_a, omp_sessions_dir=self.machine_a.omp_store, env={})
        self.assertEqual(st_resolved["sessions"][0]["status"], "reviewed_verified")
        self.assertEqual(st_resolved["sessions"][0]["effective_boundary"], b2.to_dict())

    # ------------------------------------------------------------------
    # Scenarios 13 & 14: Pending observations survive sync without
    # transcripts; restored transcript can be rebound and verified
    # ------------------------------------------------------------------
    def test_13_and_14_pending_observations_survive_sync_and_restored_transcript_rebinds(self) -> None:
        self._init_private_bare_remote()
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)

        sid_rev = "01c00013-1111-4000-8000-000000000001"
        sid_pend = "01c00013-2222-4000-8000-000000000002"
        f_rev = _write_transcript(self.machine_a.bucket(), "s_rev.jsonl", session_id=sid_rev, cwd=repo_a, messages=["decision A"])
        _write_transcript(self.machine_a.bucket(), "s_pend.jsonl", session_id=sid_pend, cwd=repo_a, messages=["unreviewed secret chat"])

        (repo_a / "work/reviewed-decision.md").write_text("# Reviewed Decision\n\nFrom session 1.\n", encoding="utf-8")
        res = ckpt.run_checkpoint(
            repo_a,
            paths=["work/reviewed-decision.md"],
            message="docs(work): save reviewed decision and record pending observation",
            review_sessions=[sid_rev],
            omp_sessions_dir=self.machine_a.omp_store,
            env={},
        )
        self.assertTrue(res["ok"], msg=res)
        self.assertEqual(len(res["recorded_observations"]), 1)

        # Verify observation JSON contains zero transcript text or filesystem paths.
        obs_sha = res["recorded_observations"][0]
        obs_raw = (repo_a / bc.SESSION_OBSERVATIONS_REL_DIR / f"{obs_sha}.json").read_text(encoding="utf-8")
        self.assertNotIn("unreviewed secret chat", obs_raw)
        self.assertNotIn(str(self.machine_a.omp_store), obs_raw)

        self._push_machine_to_private_remote(self.machine_a)

        # Scenario 13: Machine B has NO local transcripts at all.
        repo_b = self.machine_b.clone_from(self.remote_bare)
        st_b = sl.evaluate_ledger_status(repo_b, omp_sessions_dir=self.machine_b.omp_store, env={})
        by_sid = {s["session_id"]: s for s in st_b["sessions"]}
        self.assertEqual(by_sid[sid_rev]["status"], "reviewed_source_unavailable")
        self.assertEqual(by_sid[sid_pend]["status"], "known_pending_source_unavailable")
        self.assertFalse(st_b["discovery"]["global_completeness_claimed"])

        # Scenario 14: Genuine cross-root restoration onto Machine B (`repo_b`) preserving original Machine A bytes!
        rev_bytes = f_rev.read_bytes()
        restored_dir_b = self.machine_b.machine_dir / "restored_transcripts"
        restored_dir_b.mkdir(parents=True, exist_ok=True)
        restored_on_b = restored_dir_b / "s_rev_from_a.jsonl"
        restored_on_b.write_bytes(rev_bytes)
        self.assertNotEqual(os.lstat(restored_on_b).st_ino, os.lstat(f_rev).st_ino)

        # Putting an unbound foreign transcript inside Machine B's OMP bucket MUST still be rejected passively!
        unbound_in_bucket_b = self.machine_b.bucket() / "unbound_foreign.jsonl"
        unbound_in_bucket_b.write_bytes(rev_bytes)
        st_before_rebind = sl.evaluate_ledger_status(repo_b, omp_sessions_dir=self.machine_b.omp_store, env={})
        by_sid_before = {s["session_id"]: s for s in st_before_rebind["sessions"]}
        self.assertEqual(by_sid_before[sid_rev]["status"], "reviewed_source_unavailable")
        unbound_in_bucket_b.unlink()

        # Attempting to cross-root rebind a tampered/foreign transcript MUST be refused!
        tampered_on_b = restored_dir_b / "tampered.jsonl"
        tampered_on_b.write_bytes(rev_bytes.replace(b"decision A", b"decision X", 1))
        proc_bad_rebind = _run_py(
            "_meta/session-ledger.py",
            repo_b,
            "--root",
            str(repo_b),
            "rebind",
            "--transcript",
            str(tampered_on_b),
            "--json",
        )
        self.assertNotEqual(proc_bad_rebind.returncode, 0)

        # Explicit cross-root rebind on Machine B using matching workspace_id, session_id, and verified prefix:
        committed_recs_before = st_before_rebind["portable_records"]["committed_receipts"]
        head_b_before = _git(repo_b, "rev-parse", "HEAD").stdout.strip()
        proc_rebind = _run_py(
            "_meta/session-ledger.py",
            repo_b,
            "--root",
            str(repo_b),
            "rebind",
            "--transcript",
            str(restored_on_b),
            "--json",
        )
        self.assertEqual(proc_rebind.returncode, 0, msg=proc_rebind.stderr or proc_rebind.stdout)
        rebind_out = json.loads(proc_rebind.stdout)
        self.assertTrue(rebind_out["ok"])
        self.assertFalse(rebind_out["acknowledged"])
        self.assertIn(sid_rev, rebind_out["bound_sessions"])
        self.assertEqual(restored_on_b.read_bytes(), rev_bytes, "Cross-root rebind MUST preserve original bytes")
        self.assertEqual(_git(repo_b, "rev-parse", "HEAD").stdout.strip(), head_b_before, "Rebind MUST NOT commit or acknowledge")

        st_rebound = sl.evaluate_ledger_status(repo_b, omp_sessions_dir=self.machine_b.omp_store, env={})
        self.assertEqual(st_rebound["portable_records"]["committed_receipts"], committed_recs_before)
        by_sid_r = {s["session_id"]: s for s in st_rebound["sessions"]}
        self.assertEqual(by_sid_r[sid_rev]["status"], "reviewed_verified")
        self.assertTrue(by_sid_r[sid_rev]["prefix_verified"])

        # Appending a new message on Machine B moves only to unreviewed tail and checkpoints cleanly!
        _append_message(restored_on_b, "m2", "m1", "resumed on machine b after cross-root restore")
        st_tail = sl.evaluate_ledger_status(repo_b, omp_sessions_dir=self.machine_b.omp_store, env={})
        by_sid_t = {s["session_id"]: s for s in st_tail["sessions"]}
        self.assertEqual(by_sid_t[sid_rev]["status"], "new_unreviewed_tail")
        self.assertGreater(by_sid_t[sid_rev]["unreviewed_tail_bytes"], 0)

        (repo_b / "work/machine-b-followup.md").write_text("# Machine B Follow-up\n", encoding="utf-8")
        res_b_tail = ckpt.run_checkpoint(
            repo_b,
            paths=["work/machine-b-followup.md"],
            message="docs(work): persist cross-root tail on machine b",
            review_sessions=[sid_rev],
            omp_sessions_dir=self.machine_b.omp_store,
            env={},
        )
        self.assertTrue(res_b_tail["ok"], msg=res_b_tail)
        self.assertIn(sid_rev, res_b_tail["acknowledged_sessions"])
        st_final_b = sl.evaluate_ledger_status(repo_b, omp_sessions_dir=self.machine_b.omp_store, env={})
        by_sid_fb = {s["session_id"]: s for s in st_final_b["sessions"]}
        self.assertEqual(by_sid_fb[sid_rev]["status"], "reviewed_verified")
    # ------------------------------------------------------------------
    # Scenario 15: Appended or rewritten transcript never falsely acked
    # ------------------------------------------------------------------
    def test_15_appended_or_rewritten_transcript_never_falsely_acknowledged(self) -> None:
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        sid = "01c00015-1111-4000-8000-000000000001"
        fp = _write_transcript(self.machine_a.bucket(), "s15.jsonl", session_id=sid, cwd=repo_a, messages=["alpha-1111"])
        frozen_bytes = fp.read_bytes()
        frozen_sha = bc.sha256_bytes(frozen_bytes)
        frozen_spec = f"{sid}:{len(frozen_bytes)}:{frozen_sha}"

        # Append extra message BEFORE checkpoint executes.
        _append_message(fp, "m2", "m1", "tail-added-during-checkpoint")

        (repo_a / "work/s15.md").write_text("# S15\n", encoding="utf-8")
        res = ckpt.run_checkpoint(
            repo_a,
            paths=["work/s15.md"],
            message="docs(work): freeze boundary before tail",
            review_boundaries=[frozen_spec],
            omp_sessions_dir=self.machine_a.omp_store,
            env={},
        )
        self.assertTrue(res["ok"], msg=res)
        st_tail = sl.evaluate_ledger_status(repo_a, omp_sessions_dir=self.machine_a.omp_store, env={})
        s = st_tail["sessions"][0]
        self.assertEqual(s["status"], "new_unreviewed_tail")
        self.assertEqual(s["effective_boundary"]["byte_offset"], len(frozen_bytes))
        self.assertGreater(s["unreviewed_tail_bytes"], 0)

        # Rewrite reviewed prefix IN PLACE preserving EXACT byte size AND mtime_ns!
        orig_st = os.lstat(fp)
        rewritten = fp.read_bytes().replace(b"alpha-1111", b"alpha-9999", 1)
        self.assertEqual(len(rewritten), orig_st.st_size)
        fp.write_bytes(rewritten)
        os.utime(fp, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

        st_rew = sl.evaluate_ledger_status(repo_a, omp_sessions_dir=self.machine_a.omp_store, env={})
        sr = st_rew["sessions"][0]
        self.assertFalse(sr["prefix_verified"])
        self.assertNotEqual(sr["status"], "reviewed_verified")
        self.assertTrue(sr["needs_review"])

        # Attempting to acknowledge the old frozen spec MUST be refused.
        with self.assertRaises(ckpt.CheckpointError):
            ckpt.run_checkpoint(
                repo_a,
                no_new_knowledge=True,
                review_boundaries=[frozen_spec],
                omp_sessions_dir=self.machine_a.omp_store,
                env={},
            )

    # ------------------------------------------------------------------
    # Scenario 16: Missing or rewritten Git commit invalidates coverage
    # ------------------------------------------------------------------
    def test_16_missing_or_rewritten_knowledge_commit_invalidates_coverage(self) -> None:
        self._init_private_bare_remote()
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        ws_id, _ = bc.ensure_workspace_identity(repo_a)
        _git(repo_a, "add", bc.WORKSPACE_REL_PATH)
        _git(repo_a, "commit", "-q", "-m", "chore(state): init workspace")

        sid_rew = "01c00016-1111-4000-8000-000000000001"
        f1 = _write_transcript(self.machine_a.bucket(), "s16.jsonl", session_id=sid_rew, cwd=repo_a, messages=["fact"])
        b1 = sl.PrefixBoundary(len(f1.read_bytes()), bc.sha256_bytes(f1.read_bytes()))

        # Commit K1 + Receipt R1 pointing to K1.
        (repo_a / "work/k1.md").write_text("# K1\n", encoding="utf-8")
        _git(repo_a, "add", "work/k1.md")
        _git(repo_a, "commit", "-q", "-m", "docs(work): commit k1")
        k1 = _git(repo_a, "rev-parse", "HEAD").stdout.strip()
        r1_sha, r1_path = _commit_receipt_file(repo_a, ws_id=ws_id, session_id=sid_rew, boundary=b1, knowledge_commit=k1)
        r1_bytes = r1_path.read_bytes()

        # Case A: Shallow clone (--depth 1) drops K1 from local history -> unverified_persistence_history.
        self._push_machine_to_private_remote(self.machine_a)
        repo_shallow = self.machine_b.clone_from(self.remote_bare, depth=1)
        st_sh = sl.evaluate_ledger_status(repo_shallow, omp_sessions_dir=self.machine_b.omp_store, env={})
        self.assertEqual(st_sh["sessions"][0]["status"], "unverified_persistence_history")
        self.assertIsNone(st_sh["sessions"][0]["effective_boundary"])

        # Case B: Rewritten history (reset before K1, commit new K2, copy receipt referencing old K1).
        _git(repo_a, "reset", "--hard", "-q", "HEAD~2")
        (repo_a / "work/k2.md").write_text("# K2 rewritten\n", encoding="utf-8")
        (repo_a / bc.SESSION_REVIEWS_REL_DIR / f"{r1_sha}.json").write_bytes(r1_bytes)
        _git(repo_a, "add", "work/k2.md", f"{bc.SESSION_REVIEWS_REL_DIR}/{r1_sha}.json")
        _git(repo_a, "commit", "-q", "-m", "docs(work): rewritten history without k1")
        st_rw = sl.evaluate_ledger_status(repo_a, omp_sessions_dir=self.machine_a.omp_store, env={})
        self.assertEqual(st_rw["sessions"][0]["status"], "unverified_persistence_history")
        self.assertIsNone(st_rw["sessions"][0]["effective_boundary"])
        self.assertIn(r1_sha, st_rw["sessions"][0]["unverified_receipts"])

    # ------------------------------------------------------------------
    # Scenario 17: Failure between Commit K and Commit R preserves K
    # ------------------------------------------------------------------
    def test_17_failure_between_commit_k_and_commit_r_preserves_knowledge_and_recovers(self) -> None:
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        sid = "01c00017-1111-4000-8000-000000000001"
        _write_transcript(self.machine_a.bucket(), "s17.jsonl", session_id=sid, cwd=repo_a, messages=["important fact"])
        (repo_a / "work/crash-safe.md").write_text("# Crash Safe Note\n\nMust survive K->R failure.\n", encoding="utf-8")

        def _crash_after_k(stage: str) -> None:
            if stage == "after_k_reconcile_before_r":
                raise ckpt.FaultInjectedCrash(stage)

        with self.assertRaises(ckpt.FaultInjectedCrash):
            ckpt.run_checkpoint(
                repo_a,
                paths=["work/crash-safe.md"],
                message="docs(work): commit k before simulated crash",
                review_sessions=[sid],
                omp_sessions_dir=self.machine_a.omp_store,
                env={},
                fault_injector=_crash_after_k,
            )

        # Knowledge commit K IS preserved in HEAD; receipts are NOT committed; session remains pending.
        committed_note = _git(repo_a, "show", "HEAD:work/crash-safe.md").stdout
        self.assertIn("Must survive K->R failure.", committed_note)
        committed_recs = _git(repo_a, "ls-tree", "-r", "--name-only", "HEAD", "--", bc.SESSION_REVIEWS_REL_DIR).stdout.splitlines()
        self.assertEqual([p for p in committed_recs if p.endswith(".json")], [])

        st_mid = sl.evaluate_ledger_status(repo_a, omp_sessions_dir=self.machine_a.omp_store, env={})
        self.assertEqual(st_mid["sessions"][0]["status"], "pending_source_available")
        self.assertEqual(st_mid["portable_records"]["committed_receipts"], 0)

        # Journal exists locally and contains zero transcript text.
        jdir = repo_a / bc.CHECKPOINT_JOURNAL_REL_DIR
        jfiles = list(jdir.glob("*.json"))
        self.assertEqual(len(jfiles), 1)
        self.assertNotIn("important fact", jfiles[0].read_text(encoding="utf-8"))

        # Recovery completes Commit R cleanly and is idempotent.
        rec1 = ckpt.recover_checkpoint(repo_a, omp_sessions_dir=self.machine_a.omp_store, env={})
        self.assertTrue(rec1["ok"], msg=rec1)
        self.assertEqual(rec1["status"], "recovered")
        st_after = sl.evaluate_ledger_status(repo_a, omp_sessions_dir=self.machine_a.omp_store, env={})
        self.assertEqual(st_after["sessions"][0]["status"], "reviewed_verified")

        rec2 = ckpt.recover_checkpoint(repo_a, omp_sessions_dir=self.machine_a.omp_store, env={})
        self.assertTrue(rec2["ok"], msg=rec2)
        self.assertEqual(rec2["status"], "clean_no_pending_recovery")

    # ------------------------------------------------------------------
    # Scenario 18: Concurrent activity preserves unrelated work / refuses
    # ------------------------------------------------------------------
    def test_18_concurrent_checkpoint_preserves_unrelated_work_and_refuses_unsupported_states(self) -> None:
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        # Set up unrelated staged, unstaged, and untracked files.
        (repo_a / "work/unrelated_staged.md").write_text("# Unrelated Staged v1\n", encoding="utf-8")
        _git(repo_a, "add", "work/unrelated_staged.md")
        staged_oid_before = _git(repo_a, "rev-parse", ":work/unrelated_staged.md").stdout.strip()
        (repo_a / "work/unrelated_staged.md").write_text("# Unrelated Staged v2 worktree\n", encoding="utf-8")
        (repo_a / "work/unrelated_untracked.md").write_text("# Unrelated Untracked\n", encoding="utf-8")
        (repo_a / "work/scoped_target.md").write_text("# Scoped Target\n", encoding="utf-8")

        res = ckpt.run_checkpoint(
            repo_a,
            paths=["work/scoped_target.md"],
            message="docs(work): scoped target only",
            no_omp=True,
            env={},
        )
        self.assertTrue(res["ok"], msg=res)
        # Unrelated staged & worktree & untracked files untouched byte-for-byte.
        self.assertEqual(_git(repo_a, "rev-parse", ":work/unrelated_staged.md").stdout.strip(), staged_oid_before)
        self.assertEqual((repo_a / "work/unrelated_staged.md").read_text(encoding="utf-8"), "# Unrelated Staged v2 worktree\n")
        self.assertEqual((repo_a / "work/unrelated_untracked.md").read_text(encoding="utf-8"), "# Unrelated Untracked\n")
        self.assertEqual(_git(repo_a, "ls-tree", "HEAD", "--", "work/unrelated_staged.md").stdout.strip(), "")

        # Overlapping staged+unstaged edit on a targeted path MUST be refused safely.
        with self.assertRaises(ckpt.CheckpointError):
            ckpt.run_checkpoint(
                repo_a,
                paths=["work/unrelated_staged.md"],
                message="docs(work): ambiguous target",
                no_omp=True,
                env={},
            )

        # Exclusive lock contention from another process refuses safely without mutating HEAD.
        head_before_lock = _git(repo_a, "rev-parse", "HEAD").stdout.strip()
        lock_path = repo_a / bc.CHECKPOINT_LOCK_REL_PATH
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-c",
                (
                    "import fcntl, sys, time; "
                    "f = open(sys.argv[1], 'a+'); "
                    "fcntl.flock(f.fileno(), fcntl.LOCK_EX); "
                    "print('LOCKED', flush=True); "
                    "sys.stdin.read()"
                ),
                str(lock_path),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout is not None and holder.stdout.readline().strip() == "LOCKED"
            (repo_a / "work/lock_target.md").write_text("# Lock Target\n", encoding="utf-8")
            with self.assertRaises(bc.LockError):
                ckpt.run_checkpoint(
                    repo_a,
                    paths=["work/lock_target.md"],
                    message="docs(work): blocked by lock",
                    no_omp=True,
                    env={},
                    lock_timeout=0.2,
                )
            self.assertEqual(_git(repo_a, "rev-parse", "HEAD").stdout.strip(), head_before_lock)
        finally:
            if holder.stdin:
                holder.stdin.close()
            if holder.stdout:
                holder.stdout.close()
            holder.wait(timeout=5)

        # Unsupported Git state (detached HEAD) MUST be refused safely.
        _git(repo_a, "checkout", "-q", "--detach", "HEAD")
        with self.assertRaises(ckpt.CheckpointError):
            ckpt.run_checkpoint(
                repo_a,
                paths=["work/lock_target.md"],
                message="docs(work): detached refusal",
                no_omp=True,
                env={},
            )

    # ------------------------------------------------------------------
    # Scenario 19: Excluded files, secrets, transcripts, local excluded
    # ------------------------------------------------------------------
    def test_19_excluded_files_credentials_transcripts_and_local_stay_outside_portable_state(self) -> None:
        self._init_private_bare_remote()
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)

        # Populate excluded/sensitive locations.
        (repo_a / ".env").write_text("API_SECRET=SYNTH_SECRET_VALUE_999111\n", encoding="utf-8")
        (repo_a / "secrets").mkdir(exist_ok=True)
        (repo_a / "secrets/prod.key").write_text("SYNTH_PRIVATE_KEY_MARKER\n", encoding="utf-8")
        (repo_a / "scratch").mkdir(exist_ok=True)
        (repo_a / "scratch/draft.md").write_text("# SCRATCH_LEAK_MARKER\n", encoding="utf-8")
        (repo_a / "local").mkdir(exist_ok=True)
        (repo_a / "local/machine-only.md").write_text("# LOCAL_LEAK_MARKER\n", encoding="utf-8")
        (repo_a / "transcripts").mkdir(exist_ok=True)
        (repo_a / "transcripts/raw.transcript.jsonl").write_text('{"text":"TRANSCRIPT_LEAK_MARKER"}\n', encoding="utf-8")
        nested = repo_a / "work/code/external-app"
        nested.mkdir(parents=True, exist_ok=True)
        _git(nested, "init", "-q", "-b", "main")
        (nested / "README.md").write_text("# NESTED_REPO_MARKER\n", encoding="utf-8")

        # Checkpoint MUST reject targeting excluded paths (including raw transcripts).
        for bad_path in (
            ".env",
            "secrets/prod.key",
            "scratch/draft.md",
            "local/machine-only.md",
            "transcripts/raw.transcript.jsonl",
            "work/code/external-app/README.md",
        ):
            with self.assertRaises(ckpt.CheckpointError, msg=f"Should reject {bad_path}"):
                ckpt.run_checkpoint(repo_a, paths=[bad_path], message="docs: should fail", no_omp=True, env={})

        # Legitimate note checkpoints cleanly (Commit K + Commit D) and pushes to Machine B.
        (repo_a / "work/projects").mkdir(parents=True, exist_ok=True)
        (repo_a / "work/projects/clean-portable.md").write_text(
            "# Clean Portable Note\n\nStatus: active\n", encoding="utf-8"
        )
        res = ckpt.run_checkpoint(
            repo_a, paths=["work/projects/clean-portable.md"], message="docs(work): clean note", no_omp=True, env={}
        )
        self.assertTrue(res["ok"], msg=res)
        self.assertEqual(res["dashboard_status"], "committed", msg=res)
        self.assertIsNotNone(res.get("commit_d"))

        # Search (both engines) and dashboard MUST NOT index or render any excluded marker.
        excluded_markers = (
            "SYNTH_SECRET_VALUE_999111",
            "SYNTH_PRIVATE_KEY_MARKER",
            "SCRATCH_LEAK_MARKER",
            "LOCAL_LEAK_MARKER",
            "TRANSCRIPT_LEAK_MARKER",
            "NESTED_REPO_MARKER",
        )
        for marker in excluded_markers:
            self.assertEqual(bs.perform_search(repo_a, marker, engine="fts5")["results"], [], msg=f"FTS5 leaked {marker}")
            self.assertEqual(bs.perform_search(repo_a, marker, engine="direct")["results"], [], msg=f"Direct leaked {marker}")

        dash_html = (repo_a / bc.DASHBOARD_REL_PATH).read_text(encoding="utf-8")
        self.assertIn("Clean Portable Note", dash_html)
        for marker in excluded_markers:
            self.assertNotIn(marker, dash_html)

        # Synchronized clone on Machine B contains zero excluded files AND marker-free current dashboard!
        self._push_machine_to_private_remote(self.machine_a)
        repo_b = self.machine_b.clone_from(self.remote_bare)
        for absent in (".env", "secrets", "scratch", "local", "transcripts", "work/code"):
            self.assertFalse((repo_b / absent).exists(), msg=f"Excluded artifact transferred: {absent}")
        dash_html_b = (repo_b / bc.DASHBOARD_REL_PATH).read_text(encoding="utf-8")
        self.assertIn("Clean Portable Note", dash_html_b)
        for marker in excluded_markers:
            self.assertNotIn(marker, dash_html_b)
        self.assertEqual(bd.check_dashboard_freshness(repo_b)["freshness_status"], "current")
    # ------------------------------------------------------------------
    # Scenario 20: All checkpoint operations remain strictly local
    # ------------------------------------------------------------------
    def test_20_all_checkpoint_operations_remain_local_with_zero_remote_mutation(self) -> None:
        self._init_private_bare_remote()
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        _git(repo_a, "remote", "add", "origin", str(self.remote_bare))
        _git(repo_a, "push", "-q", "-u", "origin", "main")
        remote_head_before = _git(self.remote_bare, "rev-parse", "refs/heads/main").stdout.strip()

        # Install pre-receive sentinel hook on bare remote to catch ANY push attempt.
        sentinel = self.base / "remote-touched.sentinel"
        hook = self.remote_bare / "hooks" / "pre-receive"
        hook.write_text(f"#!/bin/sh\necho TOUCHED > {str(sentinel)!r}\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)

        # Install pre-commit hook recording Git local-only env vars AND testing remote block via GIT_ALLOW_PROTOCOL=""!
        hook_env_log = self.base / "hook-env.log"
        pre_hk = repo_a / ".git/hooks/pre-commit"
        pre_hk.write_text(
            f"#!/bin/sh\n"
            f"if git ls-remote origin >/dev/null 2>&1; then\n"
            f"  echo 'REMOTE_READ_ALLOWED' >> {str(hook_env_log)!r}\n"
            f"else\n"
            f"  printf 'ALLOW=%s|LAZY=%s|PROMPT=%s|REMOTE_BLOCKED=1\\n' \"$GIT_ALLOW_PROTOCOL\" \"$GIT_NO_LAZY_FETCH\" \"$GIT_TERMINAL_PROMPT\" >> {str(hook_env_log)!r}\n"
            f"fi\n",
            encoding="utf-8",
        )
        pre_hk.chmod(0o755)

        sid = "01c00020-1111-4000-8000-000000000001"
        _write_transcript(self.machine_a.bucket(), "s20.jsonl", session_id=sid, cwd=repo_a, messages=["local only"])
        (repo_a / "work/local-only.md").write_text("# Local Only\n", encoding="utf-8")

        st_res = ckpt.inspect_checkpoint_status(repo_a)
        self.assertEqual(st_res["remote_operations"], 0)

        dry = ckpt.run_checkpoint(
            repo_a,
            paths=["work/local-only.md"],
            message="docs(work): dry run",
            review_sessions=[sid],
            omp_sessions_dir=self.machine_a.omp_store,
            dry_run=True,
            env={},
        )
        self.assertEqual(dry["remote_operations"], 0)

        res = ckpt.run_checkpoint(
            repo_a,
            paths=["work/local-only.md"],
            message="docs(work): local commit only",
            review_sessions=[sid],
            omp_sessions_dir=self.machine_a.omp_store,
            env={},
        )
        self.assertTrue(res["ok"], msg=res)
        self.assertIsNotNone(res["commit_k"])
        self.assertIsNotNone(res["commit_r"])
        self.assertIsNotNone(res["commit_d"])
        self.assertEqual(res["remote_operations"], 0)
        rec_res = ckpt.recover_checkpoint(repo_a, omp_sessions_dir=self.machine_a.omp_store, env={})
        self.assertEqual(rec_res["remote_operations"], 0)
        self.assertFalse(sentinel.exists(), "Checkpoint MUST NEVER contact or push to any Git remote")
        self.assertEqual(_git(self.remote_bare, "rev-parse", "refs/heads/main").stdout.strip(), remote_head_before)

        # Verify manually invoked pre-commit hook received local-only Git env restrictions on K, R, AND D (>=3 calls)
        # AND GIT_ALLOW_PROTOCOL="" actively blocked `git ls-remote origin`!
        hook_lines = hook_env_log.read_text(encoding="utf-8").splitlines()
        self.assertGreaterEqual(len(hook_lines), 3, msg=hook_lines)
        for ln in hook_lines:
            self.assertEqual(ln, "ALLOW=|LAZY=1|PROMPT=0|REMOTE_BLOCKED=1")
    # Scenario 21: Normal operation without OMP tracking
    # ------------------------------------------------------------------
    def test_21_normal_operation_without_omp_tracking(self) -> None:
        repo_b = self.machine_b.clone_from(self._starter_origin, detach_origin=True)
        missing_omp_dir = self.base / "no-omp-installed" / "sessions"
        self.assertFalse(missing_omp_dir.exists())

        # Ledger status degrades honestly without claiming zero pending sessions.
        st = sl.evaluate_ledger_status(repo_b, omp_sessions_dir=missing_omp_dir, env={})
        self.assertFalse(st["discovery"]["discovery_complete"])
        self.assertFalse(st["discovery"]["global_completeness_claimed"])
        self.assertEqual(st["discovery"]["store_status"], "store_unavailable")

        # Health passes with zero blocking findings.
        health = bh.HealthAuditor(repo_b, mode="full", release=False).run()
        self.assertTrue(health["passed"], msg=health["findings"])
        self.assertEqual(health["counts"]["blocking"], 0)

        # Ordinary local checkpoint with --no-omp persists knowledge cleanly.
        (repo_b / "personal/projects").mkdir(parents=True, exist_ok=True)
        (repo_b / "personal/projects/plain-markdown.md").write_text(
            "# Plain Markdown Workflow\n\nStatus: active\nWorks without OMP.\n",
            encoding="utf-8",
        )
        proc = _run_py(
            "_meta/brain-checkpoint.py",
            repo_b,
            "--root",
            str(repo_b),
            "--no-omp",
            "--path",
            "personal/projects/plain-markdown.md",
            "-m",
            "docs(personal): checkpoint without omp",
            "--json",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        out = json.loads(proc.stdout)
        self.assertTrue(out["ok"])
        self.assertIsNotNone(out["commit_k"])
        self.assertIsNone(out["commit_r"])
        self.assertEqual(out["remote_operations"], 0)
        self.assertEqual(bd.check_dashboard_freshness(repo_b)["freshness_status"], "current")

    # ------------------------------------------------------------------
    # Scenario 22: Newly registered knowledge area without code edits
    # ------------------------------------------------------------------
    def test_22_newly_registered_knowledge_area_works_without_implementation_changes(self) -> None:
        self._init_private_bare_remote()
        repo_a = self.machine_a.clone_from(self._starter_origin, detach_origin=True)

        # Create brand-new area `research/` using documented conventions only (zero Python edits!).
        (repo_a / "research/projects").mkdir(parents=True, exist_ok=True)
        (repo_a / "research/history/sessions").mkdir(parents=True, exist_ok=True)
        (repo_a / "research/AGENTS.md").write_text(
            "# Research Area (`research/AGENTS.md`)\n\n"
            "## Active Pointers\n\n"
            "- [[research/projects/routing-benchmarks.md]] — Protocol latency benchmarks.\n",
            encoding="utf-8",
        )
        os.symlink("AGENTS.md", repo_a / "research/CLAUDE.md")
        os.symlink("AGENTS.md", repo_a / "research/GEMINI.md")
        (repo_a / "research/history/sessions/.gitkeep").write_text("", encoding="utf-8")
        (repo_a / "research/projects/routing-benchmarks.md").write_text(
            "# Routing Benchmarks\n\n- **Status:** active\n- **Updated:** 2026-12-11\n\n"
            "Custom area identifier: AREA-RESEARCH-771.\n",
            encoding="utf-8",
        )
        (repo_a / "research/history/sessions/2026-12-11.md").write_text(
            "### 2026-12-11 — [Routing Benchmarks]\n- Created [[research/projects/routing-benchmarks.md]].\n",
            encoding="utf-8",
        )

        # Register `research/` in root AGENTS.md Routing Table.
        agents_txt = (repo_a / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("| `lab/` |", agents_txt)
        agents_updated = agents_txt.replace(
            "| `lab/` | Experiments, prototypes, research, and `lab/history/sessions/`. |",
            "| `lab/` | Experiments, prototypes, research, and `lab/history/sessions/`. |\n"
            "| `research/` | Long-form technical studies (`research/projects/`) and `research/history/sessions/`. |",
            1,
        )
        (repo_a / "AGENTS.md").write_text(agents_updated, encoding="utf-8")

        # Health discovers `research` with zero blocking findings.
        health_a = bh.HealthAuditor(repo_a, mode="full", release=False).run()
        self.assertTrue(health_a["passed"], msg=health_a["findings"])
        self.assertIn("research", health_a["inventory"]["areas"])

        # Checkpoint allows and commits the new area without any code change.
        res = ckpt.run_checkpoint(
            repo_a,
            paths=[
                "AGENTS.md",
                "research/AGENTS.md",
                "research/CLAUDE.md",
                "research/GEMINI.md",
                "research/history/sessions/.gitkeep",
                "research/projects/routing-benchmarks.md",
                "research/history/sessions/2026-12-11.md",
            ],
            message="docs(research): register new research knowledge area",
            no_omp=True,
            env={},
        )
        self.assertTrue(res["ok"], msg=res)
        self._push_machine_to_private_remote(self.machine_a)

        # Clone to Machine B: health, area-filtered search (FTS5 + direct), and dashboard all work.
        repo_b = self.machine_b.clone_from(self.remote_bare)
        health_b = bh.HealthAuditor(repo_b, mode="full", release=False).run()
        self.assertTrue(health_b["passed"], msg=health_b["findings"])
        self.assertIn("research", health_b["inventory"]["areas"])

        for eng in ("fts5", "direct"):
            sr = bs.perform_search(repo_b, "AREA-RESEARCH-771", area="research", engine=eng)
            self.assertEqual(sr["results"][0]["path"], "research/projects/routing-benchmarks.md")

        bd.generate_dashboard(repo_b)
        dash_html = (repo_b / bc.DASHBOARD_REL_PATH).read_text(encoding="utf-8")
        self.assertIn("research/", dash_html)
        self.assertIn("Routing Benchmarks", dash_html)
        self.assertEqual(bd.check_dashboard_freshness(repo_b)["freshness_status"], "current")

    # ------------------------------------------------------------------
    # Scenario 23: Complete core functionality works with ZERO configured Git remote
    # ------------------------------------------------------------------
    def test_23_full_core_lifecycle_works_with_zero_configured_remote(self) -> None:
        repo_local = self.machine_a.clone_from(self._starter_origin, detach_origin=True)
        self.assertEqual(_git(repo_local, "remote").stdout.strip(), "")

        # 1. Health quick + full pass with zero remotes.
        for mode in ("quick", "full"):
            rep = bh.HealthAuditor(repo_local, mode=mode, release=False).run()
            self.assertTrue(rep["passed"], msg=f"{mode}: {rep['findings']}")
            self.assertEqual(rep["counts"]["blocking"], 0)

        # 2. Write knowledge + OMP session, search (FTS5 & direct), capture boundary, run full K/R/D checkpoint!
        sid = "01c00023-nrem-4000-8000-000000000001"
        _write_transcript(self.machine_a.bucket(), "s23.jsonl", session_id=sid, cwd=repo_local, messages=["no remote required"])
        (repo_local / "work/projects").mkdir(parents=True, exist_ok=True)
        (repo_local / "work/projects/local-first.md").write_text(
            "# Local First Proof\n\n- **Status:** active\n- **Updated:** 2026-12-11\n\nToken NO-REMOTE-909.\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            sr = bs.perform_search(repo_local, "NO-REMOTE-909", engine=eng)
            self.assertEqual(sr["results"][0]["path"], "work/projects/local-first.md")

        cap = sl.capture_review_boundaries(repo_local, omp_sessions_dir=self.machine_a.omp_store, env={})
        self.assertEqual(len(cap["captured"]), 1)
        res = ckpt.run_checkpoint(
            repo_local,
            paths=["work/projects/local-first.md"],
            message="docs(work): full K/R/D checkpoint with zero remote",
            review_sessions=[sid],
            omp_sessions_dir=self.machine_a.omp_store,
            env={},
        )
        self.assertTrue(res["ok"], msg=res)
        self.assertIsNotNone(res["commit_k"])
        self.assertIsNotNone(res["commit_r"])
        self.assertIsNotNone(res["commit_d"])
        self.assertEqual(res["dashboard_status"], "committed")
        self.assertEqual(res["remote_operations"], 0)
        self.assertEqual(_git(repo_local, "remote").stdout.strip(), "")
        self.assertEqual(_git(repo_local, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(bd.check_dashboard_freshness(repo_local)["freshness_status"], "current")
        led = sl.evaluate_ledger_status(repo_local, omp_sessions_dir=self.machine_a.omp_store, env={})
        self.assertEqual(led["sessions"][0]["status"], "reviewed_verified")


if __name__ == "__main__":
    unittest.main()
