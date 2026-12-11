#!/usr/bin/env python3
"""Comprehensive automated positive, negative, concurrency, recovery, and equivalence tests for `_meta/brain-search.py`."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
META_DIR = REPO_ROOT / "_meta"
if str(META_DIR) not in sys.path:
    sys.path.insert(0, str(META_DIR))

import brain_common as bc  # noqa: E402


def _load_search_module():
    spec = importlib.util.spec_from_file_location("brain_search", META_DIR / "brain-search.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["brain_search"] = mod
    spec.loader.exec_module(mod)
    return mod


bs = _load_search_module()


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


def _build_synthetic_brain(root: Path, *, init_git: bool = True) -> None:
    """Create a realistic synthetic Brain workspace with projects, memory, lessons, history, and technical IDs."""
    root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / ".gitignore", root / ".gitignore")
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state/config.json").write_text(bc.canonical_json_dumps(bc.DEFAULT_CONFIG), encoding="utf-8")
    (root / "AGENTS.md").write_text("# Root Constitution\n", encoding="utf-8")
    (root / "CLAUDE.md").symlink_to("AGENTS.md")
    (root / "GEMINI.md").symlink_to("AGENTS.md")

    files = {
        "work/AGENTS.md": "# Work Area\n\nActive pointers live here.\n",
        "work/projects/edge-upgrade.md": (
            "# Edge Firewall Upgrade\n\n"
            "- **Status:** active\n"
            "- **Updated:** 2026-12-08\n\n"
            "## Scope & Hardware\n\n"
            "Tracking ticket TICKET-123456 for edge-gw01.example.com (198.51.100.20/24) running v2.14.3.\n"
            "Verify read-only telemetry before maintenance.\n"
        ),
        "work/projects/billing-cadence.md": (
            "# Billing Review Cadence\n\n"
            "- **Status:** active\n"
            "- **Updated:** 2026-12-09\n\n"
            "## Current Decision\n\n"
            "We switched to a monthly review interval for billing_api_v2 (see work/projects/billing_api.md).\n"
        ),
        "work/projects/billing_api.md": (
            "# Billing API Implementation\n\n"
            "- **Status:** active\n"
            "- **Updated:** 2026-12-05\n\n"
            "## Endpoint Summary\n\n"
            "Check the firewall. See billing: handle timeout retries cleanly in billing_api.md.\n"
        ),
        "work/history/sessions/2026-01-15.md": (
            "# Work Session History\n\n"
            "### 2026-01-15 — Early Billing Cadence Discussion\n\n"
            "Weekly review interval weekly review interval weekly review interval for billing cadence.\n"
            "Earlier draft proposed weekly review interval before we changed to monthly.\n"
        ),
        "work/history/sessions/2026-12-07.md": (
            "# Work Session History\n\n"
            "### 2026-12-07 — Neighbor Check\n\n"
            "Mentioned TICKET early in triage and separately observed port 123456 on lab host 198-51-100-20.\n"
        ),
        "memory/MEMORY.md": (
            "# Permanent Memory Index\n\n"
            "- [[memory/system_sops.md]]: SOPS/age workflows and SQLite FTS5 acronyms.\n"
        ),
        "memory/system_sops.md": (
            "# Memory: SOPS & Routing Acronyms\n\n"
            "- **Observed:** 2026-12-01\n\n"
            "## Reference\n\n"
            "Standard acronyms: BGP, OSPF, SQLite FTS5, and SOPS/age encrypted secret wrappers.\n"
        ),
        "skills/lessons.md": (
            "# Lessons Flywheel\n\n"
            "## Lessons Log\n\n"
            "### 2026-12-02 — Quoted Link Discipline\n"
            "- **What happened:** Broken link on rename.\n"
            "- **Disposition:** ledger-only\n"
        ),
        "_templates/project.md": "# Template Project\n\nTICKET-123456 template placeholder should be excluded.\n",
        "_meta/tests/fixture_example.md": "# Test Fixture\n\nTICKET-123456 fixture noise should be excluded.\n",
        "dashboard/index.html": "<!DOCTYPE html><title>Dashboard</title><body>TICKET-123456</body>\n",
    }

    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")

    (root / "work/CLAUDE.md").symlink_to("AGENTS.md")

    if init_git:
        _git(root, "init", "-q")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "chore(test): init synthetic search corpus")


class SearchCoreAndIdentifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name) / "brain"
        _build_synthetic_brain(self.root, init_git=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_auto_build_technical_identifiers_and_natural_language(self) -> None:
        # Read-only status before first search must NOT create local/brain-search.db.
        st0 = bs.inspect_index_status(self.root)
        self.assertEqual(st0["db_status"], "missing")
        self.assertFalse((self.root / bs.DB_REL_PATH).exists())

        cases = [
            ("TICKET-123456", "work/projects/edge-upgrade.md"),
            ("123456", "work/projects/edge-upgrade.md"),
            ("edge-gw01.example.com", "work/projects/edge-upgrade.md"),
            ("edge-gw01", "work/projects/edge-upgrade.md"),
            ("gw01", "work/projects/edge-upgrade.md"),
            ("198.51.100.20", "work/projects/edge-upgrade.md"),
            ("198.51.100.20/24", "work/projects/edge-upgrade.md"),
            ("v2.14.3", "work/projects/edge-upgrade.md"),
            ("2.14.3", "work/projects/edge-upgrade.md"),
            ("read-only telemetry", "work/projects/edge-upgrade.md"),
            ("billing_api_v2", "work/projects/billing-cadence.md"),
            ("work/projects/billing_api.md", "work/projects/billing_api.md"),
            ("billing_api.md", "work/projects/billing_api.md"),
            ("firewall", "work/projects/billing_api.md"),
            ("billing", "work/projects/billing_api.md"),
            ("FTS5", "memory/system_sops.md"),
            ("SOPS", "memory/system_sops.md"),
            ("TICKET-123456 telemetry", "work/projects/edge-upgrade.md"),
            ('"monthly review interval"', "work/projects/billing-cadence.md"),
        ]

        for query, expected_top in cases:
            for engine in ("fts5", "direct"):
                res = bs.perform_search(self.root, query, engine=engine)
                self.assertTrue(res["results"], msg=f"No results for {query!r} ({engine})")
                top_paths = [r["path"] for r in res["results"][:3]]
                self.assertIn(expected_top, top_paths, msg=f"Query {query!r} ({engine}) top3={top_paths}")
                if query in ("TICKET-123456", "198.51.100.20", "edge-gw01.example.com", "v2.14.3", "billing_api_v2"):
                    self.assertEqual(
                        res["results"][0]["path"],
                        expected_top,
                        msg=f"Exact identifier {query!r} ({engine}) expected #1={expected_top}, got {res['results'][0]}",
                    )

        # Verify DB exists now and status reports fresh.
        self.assertTrue((self.root / bs.DB_REL_PATH).is_file())
        st1 = bs.inspect_index_status(self.root)
        self.assertEqual(st1["db_status"], "fresh")

    def test_untrusted_queries_never_raise_sql_or_fts_errors(self) -> None:
        adversarial_queries = [
            "'; DROP TABLE meta; --",
            'NOT AND OR (foo)* : ^ ""',
            "   ",
            "??? !!! ---",
            'unclosed "quote test',
            "title:hack OR path:*",
            "a" * 500,
        ]
        for q in adversarial_queries:
            for engine in ("fts5", "direct"):
                res = bs.perform_search(self.root, q, engine=engine)
                self.assertIsInstance(res["results"], list)

    def test_exclusions_privacy_uncommitted_new_area_and_removal(self) -> None:
        # Excluded templates, test fixtures, dashboard, symlinks, local/secrets/overlays/nested repos must not appear.
        (self.root / "secrets").mkdir()
        (self.root / "secrets/secret_note.md").write_text("# Secret\nUNIQUE_SECRET_TOKEN_XYZ\n", encoding="utf-8")
        (self.root / "scratch").mkdir()
        (self.root / "scratch/temp.md").write_text("# Scratch\nUNIQUE_SCRATCH_TOKEN_XYZ\n", encoding="utf-8")
        (self.root / "work/code/subapp").mkdir(parents=True)
        (self.root / "work/code/subapp/README.md").write_text("# Overlay\nUNIQUE_OVERLAY_TOKEN_XYZ\n", encoding="utf-8")
        nested = self.root / "work/nested_git"
        nested.mkdir()
        (nested / "README.md").write_text("# Nested\nUNIQUE_NESTED_TOKEN_XYZ\n", encoding="utf-8")
        _git(nested, "init", "-q")
        outside = Path(self._td.name) / "foreign.md"
        outside.write_text("# Foreign\nUNIQUE_FOREIGN_TOKEN_XYZ\n", encoding="utf-8")
        (self.root / "work/escape_link.md").symlink_to(outside)

        # Uncommitted note + newly added knowledge area MUST appear.
        (self.root / "learning").mkdir()
        (self.root / "learning/AGENTS.md").write_text("# Learning Area\n", encoding="utf-8")
        (self.root / "learning/rust-notes.md").write_text("# Ownership Rules\n\nUNIQUE_UNCOMMITTED_LEARNING_XYZ\n", encoding="utf-8")

        for forbidden_q in (
            "UNIQUE_SECRET_TOKEN_XYZ",
            "UNIQUE_SCRATCH_TOKEN_XYZ",
            "UNIQUE_OVERLAY_TOKEN_XYZ",
            "UNIQUE_NESTED_TOKEN_XYZ",
            "UNIQUE_FOREIGN_TOKEN_XYZ",
            "template placeholder should be excluded",
            "fixture noise should be excluded",
        ):
            r_fts = bs.perform_search(self.root, forbidden_q, engine="fts5")
            r_dir = bs.perform_search(self.root, forbidden_q, engine="direct")
            self.assertEqual(r_fts["results"], [], msg=f"FTS leaked {forbidden_q}: {r_fts['results']}")
            self.assertEqual(r_dir["results"], [], msg=f"Direct leaked {forbidden_q}: {r_dir['results']}")
        # No duplicate CLAUDE.md/GEMINI.md aliases in search results or indexed_files table.
        r_work = bs.perform_search(self.root, '"Active pointers live here"', engine="fts5")
        self.assertEqual([r["path"] for r in r_work["results"]], ["work/AGENTS.md"])
        conn = sqlite3.connect(str(self.root / bs.DB_REL_PATH))
        try:
            indexed = {row[0] for row in conn.execute("SELECT path FROM indexed_files")}
        finally:
            conn.close()
        self.assertNotIn("CLAUDE.md", indexed)
        self.assertNotIn("GEMINI.md", indexed)
        self.assertNotIn("work/CLAUDE.md", indexed)
        # Newly added uncommitted learning area is searchable & area-filterable.
        r_learn = bs.perform_search(self.root, "UNIQUE_UNCOMMITTED_LEARNING_XYZ", area="learning", engine="fts5")
        self.assertEqual([r["path"] for r in r_learn["results"]], ["learning/rust-notes.md"])

        # Removing the file immediately removes it from active search results.
        (self.root / "learning/rust-notes.md").unlink()
        r_gone = bs.perform_search(self.root, "UNIQUE_UNCOMMITTED_LEARNING_XYZ", engine="fts5")
        self.assertEqual(r_gone["results"], [])

    def test_size_and_mtime_preserving_modification_triggers_fresh_results(self) -> None:
        target = self.root / "work/projects/same-stat.md"
        text_v1 = "# Same Stat Check\n\nMarker token ALPHA1111 in canonical project.\n"
        text_v2 = "# Same Stat Check\n\nMarker token OMEGA9999 in canonical project.\n"
        self.assertEqual(len(text_v1.encode("utf-8")), len(text_v2.encode("utf-8")))

        target.write_text(text_v1, encoding="utf-8")
        st_orig = target.stat()
        r1 = bs.perform_search(self.root, "ALPHA1111", engine="fts5")
        self.assertEqual([r["path"] for r in r1["results"]], ["work/projects/same-stat.md"])

        # Shift index_completed_ns forward by 10s so the file is strictly OUTSIDE the 2s racy window,
        # proving detection does not rely solely on the racy window!
        db_path = self.root / bs.DB_REL_PATH
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "UPDATE meta SET value = ? WHERE key = 'index_completed_ns'",
                (str(st_orig.st_ctime_ns + 10_000_000_000),),
            )
            conn.commit()
        finally:
            conn.close()

        # Clean steady-state query hashes 0 files; verify_hashes=True hashes all files.
        r_clean = bs.perform_search(self.root, "ALPHA1111", engine="fts5")
        self.assertEqual(r_clean["index"]["files_hashed"], 0)
        r_vh = bs.perform_search(self.root, "ALPHA1111", engine="fts5", verify_hashes=True)
        self.assertEqual(r_vh["index"]["files_hashed"], r_vh["corpus_files"])

        # Overwrite with identical byte size AND restore exact atime_ns/mtime_ns!
        target.write_text(text_v2, encoding="utf-8")
        os.utime(target, ns=(st_orig.st_atime_ns, st_orig.st_mtime_ns))
        st_after = target.stat()
        self.assertEqual(st_after.st_size, st_orig.st_size)
        self.assertEqual(st_after.st_mtime_ns, st_orig.st_mtime_ns)

        # Must detect via ctime_ns + SHA-256 and never return stale ALPHA1111!
        r_old = bs.perform_search(self.root, "ALPHA1111", engine="fts5")
        self.assertEqual(r_old["results"], [])
        r_new = bs.perform_search(self.root, "OMEGA9999", engine="fts5")
        self.assertEqual([r["path"] for r in r_new["results"]], ["work/projects/same-stat.md"])
        self.assertEqual(r_new["index"]["action"], "fresh")

        # Inject a failing SQLite trigger to simulate a failed incremental refresh transaction:
        # must roll back and recover cleanly via atomic cold rebuild without returning stale data!
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "CREATE TRIGGER fail_refresh BEFORE INSERT ON indexed_files "
                "BEGIN SELECT RAISE(ABORT, 'injected_refresh_failure'); END"
            )
            conn.commit()
        finally:
            conn.close()
        target.write_text("# Same Stat Check\n\nMarker token GAMMA7777 after failed tx.\n", encoding="utf-8")
        r_rec = bs.perform_search(self.root, "GAMMA7777", engine="fts5")
        self.assertEqual(r_rec["engine"], "sqlite-fts5")
        self.assertTrue(r_rec["index"].get("recovered_from_error"))
        self.assertEqual([r["path"] for r in r_rec["results"]], ["work/projects/same-stat.md"])
    def test_obsolete_historical_record_surfaces_explicit_authority_distinction(self) -> None:
        res = bs.perform_search(self.root, "weekly review interval billing cadence", engine="fts5")
        by_path = {r["path"]: r for r in res["results"]}
        self.assertIn("work/history/sessions/2026-01-15.md", by_path)
        self.assertIn("work/projects/billing-cadence.md", by_path)
        self.assertEqual(by_path["work/history/sessions/2026-01-15.md"]["doc_kind"], "history")
        self.assertIn("historical_event", by_path["work/history/sessions/2026-01-15.md"]["authority_note"])
        self.assertEqual(by_path["work/projects/billing-cadence.md"]["doc_kind"], "project")
        self.assertEqual(by_path["work/projects/billing-cadence.md"]["authority_note"], "canonical_active_owner")

    def test_cold_rebuild_vs_incremental_maintenance_retrieval_equivalence(self) -> None:
        # Initial cold build.
        bs.perform_search(self.root, "TICKET-123456", engine="fts5")

        # Perform adds, edits, rename, and deletion incrementally.
        (self.root / "work/projects/added.md").write_text(
            "# Added Project\n\n## Details\n\nTicket TICKET-998877 for billing firewall failover.\n",
            encoding="utf-8",
        )
        bs.perform_search(self.root, "TICKET-998877", engine="fts5")

        (self.root / "work/projects/edge-upgrade.md").write_text(
            (self.root / "work/projects/edge-upgrade.md").read_text(encoding="utf-8")
            + "\n## Rollback\n\nFailover verification on edge-gw01.\n",
            encoding="utf-8",
        )
        (self.root / "work/projects/added.md").rename(self.root / "work/projects/renamed-failover.md")
        (self.root / "work/history/sessions/2026-12-07.md").unlink()

        eval_queries = [
            "TICKET-123456",
            "TICKET-998877",
            "billing firewall failover",
            "edge-gw01",
            "monthly review interval",
            "SOPS FTS5",
            "198.51.100.20",
            "v2.14.3",
        ]

        # Capture incremental results.
        inc_order: dict[str, list[tuple[str, int, int]]] = {}
        for q in eval_queries:
            r = bs.perform_search(self.root, q, engine="fts5")
            self.assertEqual(r["engine"], "sqlite-fts5")
            inc_order[q] = [(x["path"], x["ordinal"], x["start_line"]) for x in r["results"]]

        # Mutate checkout mtimes wildly, then force cold rebuild and compare exact ordering.
        for idx, md in enumerate(sorted(self.root.rglob("*.md"))):
            if not md.is_symlink():
                os.utime(md, (1_700_000_000 + idx * 100, 1_700_000_000 + idx * 100))

        cold_order: dict[str, list[tuple[str, int, int]]] = {}
        for idx, q in enumerate(eval_queries):
            r = bs.perform_search(self.root, q, engine="fts5", rebuild=(idx == 0))
            self.assertEqual(r["engine"], "sqlite-fts5")
            cold_order[q] = [(x["path"], x["ordinal"], x["start_line"]) for x in r["results"]]

        self.assertEqual(inc_order, cold_order)

    def test_config_change_rebuilds_index_automatically_and_malicious_tokenizer_fails(self) -> None:
        bs.perform_search(self.root, "TICKET-123456", engine="fts5")

        # Change ranking weights & recency_mode -> must trigger cold_rebuild.
        cfg_path = self.root / "state/config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["retrieval"]["recency_mode"] = "doc_date"
        cfg["retrieval"]["exclude_paths"].append("skills/")
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

        res = bs.perform_search(self.root, "Quoted Link Discipline", engine="fts5")
        self.assertEqual(res["index"]["action"], "cold_rebuild")
        self.assertEqual(res["results"], [])

        # Malicious SQL in tokenizer must fail cleanly before touching SQLite.
        cfg["retrieval"]["tokenizer"] = "unicode61; DROP TABLE meta;"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        with self.assertRaises(bs.SearchError):
            bs.perform_search(self.root, "TICKET-123456", engine="fts5")

    def test_incomplete_git_inventory_raises_error_never_empty_corpus(self) -> None:
        (self.root / ".git").rename(self.root / ".git_disabled_backup")
        (self.root / ".git").write_text("gitdir: /nonexistent/corrupt/gitdir\n", encoding="utf-8")
        with self.assertRaises(bs.SearchError):
            bs.perform_search(self.root, "TICKET-123456", engine="fts5")


class SearchConcurrencyRecoveryFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name) / "brain"
        _build_synthetic_brain(self.root, init_git=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_corruption_and_interrupted_generation_recover_cleanly_without_modifying_markdown(self) -> None:
        target = self.root / "work/projects/edge-upgrade.md"
        before_bytes = target.read_bytes()

        # Build DB, then overwrite with garbage bytes (corruption).
        bs.perform_search(self.root, "TICKET-123456", engine="fts5")
        db_path = self.root / bs.DB_REL_PATH
        db_path.write_bytes(b"NOT A VALID SQLITE DATABASE AT ALL 1234567890")
        self.assertEqual(bs.inspect_index_status(self.root)["db_status"], "corrupt")

        recovered = bs.perform_search(self.root, "TICKET-123456", engine="fts5")
        self.assertEqual(recovered["engine"], "sqlite-fts5")
        self.assertEqual(recovered["results"][0]["path"], "work/projects/edge-upgrade.md")

        # Simulate interrupted build (`generation_complete = '0'`).
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("UPDATE meta SET value = '0' WHERE key = 'generation_complete'")
            conn.commit()
        finally:
            conn.close()

        recovered2 = bs.perform_search(self.root, "TICKET-123456", engine="fts5")
        self.assertEqual(recovered2["engine"], "sqlite-fts5")
        self.assertEqual(recovered2["index"]["action"], "cold_rebuild")
        self.assertEqual(recovered2["results"][0]["path"], "work/projects/edge-upgrade.md")
        self.assertEqual(target.read_bytes(), before_bytes)

    def test_direct_fallback_on_fts5_unavailable_lock_contention_and_unsafe_local_symlink(self) -> None:
        # 1) FTS5 unavailable -> direct fallback with explicit reason.
        res_no_fts = bs.perform_search(self.root, "TICKET-123456", engine="fts5", _force_fts5_unavailable=True)
        self.assertEqual(res_no_fts["engine"], "direct-fallback")
        self.assertEqual(res_no_fts["fallback_reason"], "fts5_unavailable")
        self.assertEqual(res_no_fts["results"][0]["path"], "work/projects/edge-upgrade.md")

        # 2) Exclusive lock held -> falls back to direct-file search rather than serving stale index or hanging.
        lock_path = self.root / bs.LOCK_REL_PATH
        with bc.FileLock(lock_path, timeout_seconds=1.0, shared=False):
            res_locked = bs.perform_search(self.root, "TICKET-123456", engine="fts5", lock_timeout=0.1)
            self.assertEqual(res_locked["engine"], "direct-fallback")
            self.assertIn("lock", str(res_locked["fallback_reason"]))
            self.assertEqual(res_locked["results"][0]["path"], "work/projects/edge-upgrade.md")

        # 3) Symlinked `local/` directory -> falls back cleanly instead of writing outside workspace!
        outside_local = Path(self._td.name) / "outside_local"
        outside_local.mkdir()
        if (self.root / "local").exists():
            shutil.rmtree(self.root / "local")
        (self.root / "local").symlink_to(outside_local)
        res_sym = bs.perform_search(self.root, "TICKET-123456", engine="fts5")
        self.assertEqual(res_sym["engine"], "direct-fallback")
        self.assertIn("unsafe_local_path", str(res_sym["fallback_reason"]))
        self.assertFalse((outside_local / "brain-search.db").exists())

    def test_multiprocess_simultaneous_init_and_concurrent_rebuild_while_searching(self) -> None:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        cmd = [
            sys.executable,
            "-B",
            str(META_DIR / "brain-search.py"),
            "--root",
            str(self.root),
            "--json",
            "TICKET-123456",
        ]

        # Simultaneous cold initialization across 4 parallel processes (DB does not exist yet).
        self.assertFalse((self.root / bs.DB_REL_PATH).exists())
        procs = [subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)]
        outputs = []
        for p in procs:
            out, err = p.communicate(timeout=20)
            self.assertEqual(p.returncode, 0, msg=f"Child failed: {err}")
            data = json.loads(out)
            self.assertEqual(data["results"][0]["path"], "work/projects/edge-upgrade.md")
            outputs.append([(r["path"], r["ordinal"], r["start_line"]) for r in data["results"]])
        self.assertTrue(all(o == outputs[0] for o in outputs))

        # Concurrent forced rebuild + concurrent searches on a modified corpus.
        (self.root / "work/projects/concurrent-add.md").write_text(
            "# Concurrent Add\n\nTicket TICKET-777888 added mid-flight.\n",
            encoding="utf-8",
        )
        rebuild_cmd = [
            sys.executable,
            "-B",
            str(META_DIR / "brain-search.py"),
            "--root",
            str(self.root),
            "--rebuild",
            "--json",
            "TICKET-777888",
        ]
        search_cmd = [
            sys.executable,
            "-B",
            str(META_DIR / "brain-search.py"),
            "--root",
            str(self.root),
            "--json",
            "TICKET-777888",
        ]
        p_reb = subprocess.Popen(rebuild_cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p_reads = [
            subprocess.Popen(search_cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(3)
        ]
        for p in [p_reb, *p_reads]:
            out, err = p.communicate(timeout=20)
            self.assertEqual(p.returncode, 0, msg=f"Concurrent worker failed: {err}")
            data = json.loads(out)
            self.assertEqual(data["results"][0]["path"], "work/projects/concurrent-add.md")

    def test_review_gate_hardening_regressions(self) -> None:
        # 1. Exact identifier must NOT be pruned behind 121 punctuation decoys at limit=1!
        decoy_sections = "\n\n".join(
            f"## Decoy {i:03d}\n\nRepeated host alias 203-0-113-42 203-0-113-42 203-0-113-42 entry {i}."
            for i in range(121)
        )
        (self.root / "work/projects/decoys.md").write_text(f"# Decoys\n\n{decoy_sections}\n", encoding="utf-8")
        (self.root / "work/projects/exact-ip.md").write_text(
            "# Exact IP\n\nSingle mention of 203.0.113.42 here.\n",
            encoding="utf-8",
        )
        r_lim1 = bs.perform_search(self.root, "203.0.113.42", engine="fts5", limit=1)
        self.assertEqual(r_lim1["results"][0]["path"], "work/projects/exact-ip.md")

        # 2. Unicode `.casefold()` parity (`Straße`) across both FTS5 and direct fallback.
        (self.root / "work/projects/unicode-straße.md").write_text(
            "# Berliner Straße Office\n\nPrimary fiber drop at Straße 42.\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            ru = bs.perform_search(self.root, "Straße", engine=eng)
            self.assertIn("work/projects/unicode-straße.md", [r["path"] for r in ru["results"]], msg=f"{eng} missed Straße")

        # 3. Non-canonical exclusion `./work//private/` applies equally in FTS5 and direct!
        (self.root / "work/private").mkdir(parents=True, exist_ok=True)
        (self.root / "work/private/note.md").write_text("# Private\n\nSecret token PRIV_NORM_991.\n", encoding="utf-8")
        cfg_path = self.root / "state/config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["retrieval"]["exclude_paths"].append("./work//private/")
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        for eng in ("fts5", "direct"):
            rp = bs.perform_search(self.root, "PRIV_NORM_991", engine=eng)
            self.assertEqual(rp["results"], [], msg=f"{eng} leaked ./work//private/ exclusion")

        # 4. Case-sensitive `--area` parity (`WORK` returns empty in both engines).
        for eng in ("fts5", "direct"):
            self.assertEqual(bs.perform_search(self.root, "TICKET-123456", area="WORK", engine=eng)["results"], [])
            self.assertTrue(bs.perform_search(self.root, "TICKET-123456", area="work", engine=eng)["results"])

        # 5. Recency modes (`none`, `gentle`, `strong`, `doc_date`) distinct in both engines.
        (self.root / "work/projects/a-older.md").write_text(
            "# Recency Probe\n\n- **Updated:** 2025-01-01\n\nMarker RECENCY_UNIQUE_777.\n",
            encoding="utf-8",
        )
        (self.root / "work/projects/z-newer.md").write_text(
            "# Recency Probe\n\n- **Updated:** 2026-12-01\n\nMarker RECENCY_UNIQUE_777.\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            spreads = {}
            for mode in ("none", "gentle", "strong"):
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                cfg["retrieval"]["recency_mode"] = mode
                cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
                res = bs.perform_search(self.root, "RECENCY_UNIQUE_777", engine=eng)
                by_p = {r["path"]: r["score"] for r in res["results"]}
                if mode == "none":
                    self.assertEqual(res["results"][0]["path"], "work/projects/a-older.md")
                else:
                    self.assertEqual(res["results"][0]["path"], "work/projects/z-newer.md")
                spreads[mode] = by_p["work/projects/z-newer.md"] - by_p["work/projects/a-older.md"]
            self.assertAlmostEqual(spreads["none"], 0.0, places=5)
            self.assertGreater(spreads["gentle"], 0.05)
            self.assertGreater(spreads["strong"], spreads["gentle"] * 3.0)

        # 6. Limit overflow/bounds validation never raises OverflowError.
        for bad_lim in (0, -5, 10**20):
            with self.assertRaises(bs.SearchError):
                bs.perform_search(self.root, "TICKET-123456", limit=bad_lim)
        proc_lim = subprocess.run(
            [sys.executable, "-B", str(META_DIR / "brain-search.py"), "--root", str(self.root), "--limit", str(10**20), "TICKET-123456"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_lim.returncode, 2)

        # 7. Dropped `sections_fts` triggers status detection + automatic rebuild!
        db_path = self.root / bs.DB_REL_PATH
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("DROP TABLE sections_fts")
            conn.commit()
        finally:
            conn.close()
        st_drop = bs.inspect_index_status(self.root)
        self.assertIn("needs_rebuild", st_drop["status"])
        r_rebuilt = bs.perform_search(self.root, "TICKET-123456", engine="fts5")
        self.assertEqual(r_rebuilt["engine"], "sqlite-fts5")
        self.assertEqual(r_rebuilt["index"]["action"], "cold_rebuild")
        self.assertEqual(r_rebuilt["results"][0]["path"], "work/projects/edge-upgrade.md")

        # 8. Verified files never rehash indefinitely after racy window OR timestamp-only touch!
        # 8a. Index inside racy window, then advance wall clock by +30s (matching reviewer repro):
        #     first query verifies once and advances watermark (`stat_cache_refreshed`);
        #     second query hashes ZERO files (`action == "fresh"`).
        orig_time_ns = bs.time.time_ns
        base_now = orig_time_ns()
        bs.time.time_ns = lambda: base_now + 30_000_000_000  # type: ignore[assignment]
        try:
            r_after_racy_1 = bs.perform_search(self.root, "TICKET-123456", engine="fts5")
            self.assertEqual(r_after_racy_1["index"]["action"], "stat_cache_refreshed")
            r_after_racy_2 = bs.perform_search(self.root, "TICKET-123456", engine="fts5")
            self.assertEqual(r_after_racy_2["index"]["action"], "fresh")
            self.assertEqual(r_after_racy_2["index"]["files_hashed"], 0)
        finally:
            bs.time.time_ns = orig_time_ns  # type: ignore[assignment]

        # 8b. Timestamp-only touch outside the racy window persists new stat once, then hashes 0!
        target = self.root / "work/projects/edge-upgrade.md"
        os.utime(target, None)
        after_touch_ns = orig_time_ns() + 60_000_000_000
        bs.time.time_ns = lambda: after_touch_ns  # type: ignore[assignment]
        try:
            r_touch1 = bs.perform_search(self.root, "TICKET-123456", engine="fts5")
            self.assertEqual(r_touch1["index"]["action"], "stat_cache_refreshed")
            self.assertEqual(r_touch1["index"]["files_hashed"], 1)
            r_touch2 = bs.perform_search(self.root, "TICKET-123456", engine="fts5")
            self.assertEqual(r_touch2["index"]["action"], "fresh")
            self.assertEqual(r_touch2["index"]["files_hashed"], 0)
        finally:
            bs.time.time_ns = orig_time_ns  # type: ignore[assignment]

        # 9. Ancestor symlink replaced between inventory and open is rejected at open (`dir_fd` O_NOFOLLOW)!
        outside = Path(self._td.name) / "outside_dir"
        outside.mkdir(exist_ok=True)
        (outside / "secret.md").write_text("# Outside\n\nFORBIDDEN_ANCESTOR_ESCAPE_444\n", encoding="utf-8")
        link_dir = self.root / "work/swapped"
        link_dir.symlink_to(outside)
        with self.assertRaises(bc.PathSafetyError):
            bc.open_regular_within_root(self.root.resolve(), "work/swapped/secret.md")
        self.assertIsNone(bs._read_corpus_file(self.root.resolve(), "work/swapped/secret.md"))
        link_dir.unlink()

        # 10. Read-only checkout (0555) with no `local/` falls back cleanly to direct-file search!
        with tempfile.TemporaryDirectory() as td_ro:
            ro_root = Path(td_ro) / "ro_brain"
            _build_synthetic_brain(ro_root)
            os.chmod(ro_root, 0o555)
            try:
                r_ro = bs.perform_search(ro_root, "TICKET-123456", engine="auto")
                self.assertEqual(r_ro["engine"], "direct-fallback")
                self.assertIsNotNone(r_ro["fallback_reason"])
                self.assertEqual(r_ro["results"][0]["path"], "work/projects/edge-upgrade.md")
            finally:
                os.chmod(ro_root, 0o755)

        # 11. Checkout path with '#' and '?' works end-to-end without URI corruption!
        with tempfile.TemporaryDirectory() as td_uri:
            uri_root = Path(td_uri) / "notes#review?v=1"
            _build_synthetic_brain(uri_root)
            r_uri = bs.perform_search(uri_root, "TICKET-123456", engine="fts5")
            self.assertEqual(r_uri["engine"], "sqlite-fts5")
            self.assertEqual(r_uri["results"][0]["path"], "work/projects/edge-upgrade.md")
            st_uri = bs.inspect_index_status(uri_root)
            self.assertEqual(st_uri["status"], "fresh")
            self.assertFalse((Path(td_uri) / "notes").exists())

        # 12. Linearizable exclusive-lock re-inventory: a delayed call cannot delete a file
        # indexed by a concurrent writer before it acquired LOCK_EX!
        orig_collect = bs._collect_corpus_stats
        calls = {"n": 0}

        def _delayed_once(root_real: Path, r_cfg: dict, *args: object, **kwargs: object) -> tuple:
            calls["n"] += 1
            res = orig_collect(root_real, r_cfg, *args, **kwargs)
            if calls["n"] == 1:
                # Simulate another process creating and indexing a new file AFTER call #1's
                # shared-lock inventory (before call #1 enters LOCK_EX).
                (self.root / "work/projects/new-race.md").write_text(
                    "# Race Winner\n\nMarker LINEARIZABLE_RACE_888.\n",
                    encoding="utf-8",
                )
            return res

        # Trigger an incremental refresh path on an existing note while racing a new file.
        (self.root / "work/projects/edge-upgrade.md").write_text(
            (self.root / "work/projects/edge-upgrade.md").read_text(encoding="utf-8") + "\nTrigger refresh.\n",
            encoding="utf-8",
        )
        bs._collect_corpus_stats = _delayed_once  # type: ignore[assignment]
        try:
            r_race = bs.perform_search(self.root, "LINEARIZABLE_RACE_888", engine="fts5")
        finally:
            bs._collect_corpus_stats = orig_collect  # type: ignore[assignment]
        self.assertGreaterEqual(calls["n"], 2, "Must re-collect inventory inside exclusive lock")
        self.assertEqual(r_race["results"][0]["path"], "work/projects/new-race.md")

    def test_pass2_edge_case_hardening_regressions(self) -> None:
        cfg_path = self.root / "state/config.json"

        # 1. Configured checkpoint.deny_prefixes must exclude files from BOTH engines and cache!
        (self.root / "work/denied-zone").mkdir(parents=True, exist_ok=True)
        (self.root / "work/denied-zone/secret.md").write_text(
            "# Denied Zone\n\nToken DENIED_PREFIX_SECRET_551.\n",
            encoding="utf-8",
        )
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["checkpoint"]["deny_prefixes"].append("work/denied-zone/")
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        for eng in ("fts5", "direct"):
            rd = bs.perform_search(self.root, "DENIED_PREFIX_SECRET_551", engine=eng)
            self.assertEqual(rd["results"], [], msg=f"{eng} leaked checkpoint.deny_prefixes")
        conn = sqlite3.connect(str(self.root / bs.DB_REL_PATH))
        try:
            cached = [r[0] for r in conn.execute("SELECT path FROM indexed_files").fetchall()]
        finally:
            conn.close()
        self.assertNotIn("work/denied-zone/secret.md", cached)

        # 2. Unreadable existing `local/` (mode 000) falls back cleanly in auto search!
        with tempfile.TemporaryDirectory() as td_unr:
            unr_root = Path(td_unr) / "unreadable_local"
            _build_synthetic_brain(unr_root)
            (unr_root / "local").mkdir(parents=True, exist_ok=True)
            os.chmod(unr_root / "local", 0o000)
            try:
                r_unr = bs.perform_search(unr_root, "TICKET-123456", engine="auto")
                self.assertEqual(r_unr["engine"], "direct-fallback")
                self.assertIn("unreadable_local_path", str(r_unr["fallback_reason"]))
                self.assertEqual(r_unr["results"][0]["path"], "work/projects/edge-upgrade.md")
            finally:
                os.chmod(unr_root / "local", 0o755)

        # 3. Substring decoys (`203-0-113-42` + `X203.0.113.42X`) must NOT fill supplemental cap;
        #    both unquoted `203.0.113.42` AND quoted `"203.0.113.42"` rank exact note #1 at limit=1 & 13!
        sub_decoys = "\n\n".join(
            f"## SubDecoy {i:03d}\n\nRepeated 203-0-113-42 203-0-113-42 and glued X203.0.113.42X entry {i}."
            for i in range(121)
        )
        (self.root / "work/projects/sub-decoys.md").write_text(f"# SubDecoys\n\n{sub_decoys}\n", encoding="utf-8")
        (self.root / "work/projects/exact-bound-ip.md").write_text(
            "# Exact Bound IP\n\nAuthoritative host 203.0.113.42 only.\n",
            encoding="utf-8",
        )
        for q_ip in ("203.0.113.42", '"203.0.113.42"'):
            for lim in (1, 13):
                r_ip = bs.perform_search(self.root, q_ip, engine="fts5", limit=lim)
                self.assertEqual(r_ip["results"][0]["path"], "work/projects/exact-bound-ip.md", msg=f"q={q_ip} lim={lim}")

        # 4. Full Unicode `.casefold()` in FTS5 candidates (`STRASSE` finds `Straße` in BOTH engines)!
        (self.root / "work/projects/strasse-note.md").write_text(
            "# Berliner Straße Site\n\nCircuit terminates on Straße 99.\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            for q_str in ("Straße", "STRASSE"):
                rs = bs.perform_search(self.root, q_str, engine=eng)
                self.assertIn("work/projects/strasse-note.md", [r["path"] for r in rs["results"]], msg=f"{eng} q={q_str}")

        # 5. Custom tokenizer `unicode61 tokenchars '-._:/'` finds exact IP in FTS5!
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["retrieval"]["tokenizer"] = "unicode61 tokenchars '-._:/'"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        r_tc = bs.perform_search(self.root, "203.0.113.42", engine="fts5", limit=5)
        self.assertEqual(r_tc["engine"], "sqlite-fts5")
        self.assertEqual(r_tc["results"][0]["path"], "work/projects/exact-bound-ip.md")
        # Restore default tokenizer for remaining checks.
        cfg["retrieval"]["tokenizer"] = "unicode61"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        # 6. Malformed cached stat value (`indexed_files.size = 'bad'`) recovers cleanly without ValueError!
        bs.perform_search(self.root, "TICKET-123456", engine="fts5")
        conn = sqlite3.connect(str(self.root / bs.DB_REL_PATH))
        try:
            conn.execute("UPDATE indexed_files SET size = 'not-an-int' WHERE path = 'work/projects/edge-upgrade.md'")
            conn.commit()
        finally:
            conn.close()
        st_bad = bs.inspect_index_status(self.root)
        self.assertEqual(st_bad["db_status"], "needs_rebuild")
        r_fix = bs.perform_search(self.root, "TICKET-123456", engine="fts5")
        self.assertEqual(r_fix["engine"], "sqlite-fts5")
        self.assertEqual(r_fix["index"]["action"], "cold_rebuild")
        self.assertEqual(r_fix["results"][0]["path"], "work/projects/edge-upgrade.md")

        # 7. Area-scoped recency matches across engines AND invalid calendar dates (`2099-99-99`) are ignored!
        (self.root / "lab").mkdir(parents=True, exist_ok=True)
        (self.root / "lab/future-valid.md").write_text("# Lab Future\n\n- **Updated:** 2030-01-01\n\nUnrelated.\n", encoding="utf-8")
        (self.root / "work/projects/invalid-date.md").write_text("# Bad Date\n\n- **Updated:** 2099-99-99\n\nUnrelated.\n", encoding="utf-8")
        (self.root / "work/projects/area-old.md").write_text("# Area Rec\n\n- **Updated:** 2025-01-01\n\nMarker AREA_REC_333.\n", encoding="utf-8")
        (self.root / "work/projects/area-new.md").write_text("# Area Rec\n\n- **Updated:** 2026-11-01\n\nMarker AREA_REC_333.\n", encoding="utf-8")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["retrieval"]["recency_mode"] = "strong"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        r_ar_fts = bs.perform_search(self.root, "AREA_REC_333", area="work", engine="fts5")
        r_ar_dir = bs.perform_search(self.root, "AREA_REC_333", area="work", engine="direct")
        self.assertEqual([r["path"] for r in r_ar_fts["results"]], ["work/projects/area-new.md", "work/projects/area-old.md"])
        self.assertEqual([r["path"] for r in r_ar_dir["results"]], ["work/projects/area-new.md", "work/projects/area-old.md"])

        # 8. Draft, planned, and inactive projects must NEVER be labeled canonical_active_owner!
        (self.root / "work/projects/status-draft.md").write_text("# Draft\n\n- **Status:** draft\n\nSTAT_CHECK_881\n", encoding="utf-8")
        (self.root / "work/projects/status-planned.md").write_text("# Planned\n\n- **Status:** planned\n\nSTAT_CHECK_881\n", encoding="utf-8")
        (self.root / "work/projects/status-inactive.md").write_text("# Inactive\n\n- **Status:** inactive\n\nSTAT_CHECK_881\n", encoding="utf-8")
        (self.root / "work/projects/status-active.md").write_text("# Active\n\n- **Status:** active\n\nSTAT_CHECK_881\n", encoding="utf-8")
        r_st = bs.perform_search(self.root, "STAT_CHECK_881", engine="fts5", limit=10)
        by_p = {r["path"]: r for r in r_st["results"]}
        self.assertEqual(by_p["work/projects/status-active.md"]["doc_status"], "active")
        self.assertEqual(by_p["work/projects/status-active.md"]["authority_note"], "canonical_active_owner")
        self.assertEqual(by_p["work/projects/status-inactive.md"]["doc_status"], "inactive")
        self.assertIn("non_active_record", by_p["work/projects/status-inactive.md"]["authority_note"])
        self.assertEqual(by_p["work/projects/status-draft.md"]["doc_status"], "draft")
        self.assertIn("provisional_record", by_p["work/projects/status-draft.md"]["authority_note"])
        self.assertEqual(by_p["work/projects/status-planned.md"]["doc_status"], "planned")
        self.assertIn("provisional_record", by_p["work/projects/status-planned.md"]["authority_note"])

    def test_pass3_edge_case_hardening_regressions(self) -> None:
        cfg_path = self.root / "state/config.json"

        # 1. Deny-prefix normalization before required check (`./local//` accepted; `../escape/` rejected).
        cfg_ok = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_ok["checkpoint"]["deny_prefixes"] = ["./local//", "scratch/", "secrets/"]
        self.assertEqual(bc.validate_config(cfg_ok), [])
        cfg_bad = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_bad["checkpoint"]["deny_prefixes"].append("../escape/")
        self.assertTrue(any("deny_prefixes" in e for e in bc.validate_config(cfg_bad)))

        # 2. Infinite cached stat (`1e999`) recovers cleanly in BOTH search and --status!
        bs.perform_search(self.root, "TICKET-123456", engine="fts5")
        conn = sqlite3.connect(str(self.root / bs.DB_REL_PATH))
        try:
            conn.execute("UPDATE indexed_files SET size = 1e999 WHERE path = 'work/projects/edge-upgrade.md'")
            conn.commit()
        finally:
            conn.close()
        st_inf = bs.inspect_index_status(self.root)
        self.assertEqual(st_inf["db_status"], "needs_rebuild")
        r_inf = bs.perform_search(self.root, "TICKET-123456", engine="fts5")
        self.assertEqual(r_inf["engine"], "sqlite-fts5")
        self.assertEqual(r_inf["index"]["action"], "cold_rebuild")

        # 3. Native FTS5 quoted tokenization: `İSTANBUL` matches `İstanbul`, and `ascii` matches `alpha—omega`!
        (self.root / "work/projects/istanbul.md").write_text(
            "# İstanbul Branch\n\nPrimary hub in İstanbul with alpha—omega link.\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            r_ist = bs.perform_search(self.root, "İSTANBUL", engine=eng)
            self.assertIn("work/projects/istanbul.md", [r["path"] for r in r_ist["results"]], msg=f"{eng} missed İSTANBUL")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["retrieval"]["tokenizer"] = "ascii"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        r_em = bs.perform_search(self.root, '"alpha—omega"', engine="fts5")
        self.assertIn("work/projects/istanbul.md", [r["path"] for r in r_em["results"]])

        # 4. Under `tokenchars '-._:/'`, bounded `203.0.113.42` finds `203.0.113.42/24` via non-MATCH supplemental scan!
        (self.root / "work/projects/cidr-only.md").write_text(
            "# CIDR Note\n\nAllocated prefix 203.0.113.42/24 on core uplink.\n",
            encoding="utf-8",
        )
        cfg["retrieval"]["tokenizer"] = "unicode61 tokenchars '-._:/'"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        for q_cidr in ("203.0.113.42", '"203.0.113.42"'):
            r_c = bs.perform_search(self.root, q_cidr, engine="fts5")
            self.assertIn("work/projects/cidr-only.md", [r["path"] for r in r_c["results"]], msg=f"q={q_cidr}")
        cfg["retrieval"]["tokenizer"] = "unicode61"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        # 5. Folded snippet offset maps back to original text (`groß ` x 65 before `Straße`)!
        filler = "groß " * 65
        (self.root / "work/projects/long-strasse.md").write_text(
            f"# Long German Note\n\n{filler}Straße 42 terminal office.\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            r_sn = bs.perform_search(self.root, "STRASSE", engine=eng)
            hit = next(r for r in r_sn["results"] if r["path"] == "work/projects/long-strasse.md")
            self.assertIn("Straße", hit["snippet"], msg=f"{eng} snippet omitted Straße: {hit['snippet']!r}")

        # 6. Invalid first metadata date (`2025-02-29`) falls through to valid second metadata date (`2024-04-02`), not body `2099-12-31`!
        (self.root / "work/projects/multi-date.md").write_text(
            "# Multi Date\n\n- **Updated:** 2025-02-29\n- **Created:** 2024-04-02\n\nForecast mentions 2099-12-31 and MULTIDATE_901.\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            r_md = bs.perform_search(self.root, "MULTIDATE_901", engine=eng)
            self.assertEqual(r_md["results"][0]["doc_date"], "2024-04-02", msg=f"{eng} wrong doc_date")

        # 7. Negated status (`not active`) and fenced `Status: active` NEVER grant canonical_active_owner!
        (self.root / "work/projects/not-active.md").write_text(
            "# Not Active\n\n- **Status:** not active\n\nAUTH_NEG_701\n",
            encoding="utf-8",
        )
        (self.root / "work/projects/fenced-active.md").write_text(
            "# Fenced Active\n\n```markdown\n- **Status:** active\n```\n\nAUTH_NEG_701\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            r_na = bs.perform_search(self.root, "AUTH_NEG_701", engine=eng)
            by_p = {r["path"]: r for r in r_na["results"]}
            self.assertEqual(by_p["work/projects/not-active.md"]["doc_status"], "inactive")
            self.assertIn("non_active_record", by_p["work/projects/not-active.md"]["authority_note"])
            self.assertEqual(by_p["work/projects/fenced-active.md"]["doc_status"], "none")
            self.assertNotEqual(by_p["work/projects/fenced-active.md"]["authority_note"], "canonical_active_owner")

        # 8. CommonMark closing fence rules (4-backtick fence containing ```; tilde fence containing ~~~not-a-close).
        (self.root / "work/projects/nested-fence.md").write_text(
            "# Nested Fence\n\n"
            "- **Updated:** 2024-04-02\n\n"
            "````markdown\n"
            "```\n"
            "- **Status:** active\n"
            "- **Updated:** 2099-12-31\n"
            "````\n\n"
            "~~~text\n"
            "~~~not-a-close\n"
            "- **Status:** active\n"
            "~~~\n\n"
            "FENCE_NEST_404\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            r_fn = bs.perform_search(self.root, "FENCE_NEST_404", engine=eng)
            hit = r_fn["results"][0]
            self.assertEqual(hit["doc_date"], "2024-04-02", msg=f"{eng} premature fence close leaked date")
            self.assertEqual(hit["doc_status"], "none", msg=f"{eng} premature fence close leaked status")
            self.assertNotEqual(hit["authority_note"], "canonical_active_owner")

        # 9. Tentative status (`Status: active?`) must NEVER grant canonical_active_owner!
        (self.root / "work/projects/tentative-active.md").write_text(
            "# Tentative\n\n- **Status:** active?\n\nTENT_STAT_405\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            r_ta = bs.perform_search(self.root, "TENT_STAT_405", engine=eng)
            self.assertNotEqual(r_ta["results"][0]["authority_note"], "canonical_active_owner")

        # 10. Lowercase Unicode expansion (`İ ` x 65 before `terminalneedle`) maps snippet offset accurately!
        (self.root / "work/projects/dotted-i-snippet.md").write_text(
            f"# Dotted I\n\n{'İ ' * 65}terminalneedle found here.\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            r_di = bs.perform_search(self.root, "terminalneedle", engine=eng)
            hit = next(r for r in r_di["results"] if r["path"] == "work/projects/dotted-i-snippet.md")
            self.assertIn("terminalneedle", hit["snippet"], msg=f"{eng} snippet missed terminalneedle: {hit['snippet']!r}")

        # 11. With `ascii`, bounded `"alpha omega"` finds BOTH plain `alpha omega` AND `—alpha omega—`!
        (self.root / "work/projects/em-plain.md").write_text("# Plain\n\nPlain alpha omega phrase.\n", encoding="utf-8")
        (self.root / "work/projects/em-dash.md").write_text("# Dash\n\nBounded —alpha omega— phrase.\n", encoding="utf-8")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["retrieval"]["tokenizer"] = "ascii"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        r_ao = bs.perform_search(self.root, '"alpha omega"', engine="fts5", limit=10)
        found_ao = {r["path"] for r in r_ao["results"]}
        self.assertIn("work/projects/em-plain.md", found_ao)
        self.assertIn("work/projects/em-dash.md", found_ao)
        cfg["retrieval"]["tokenizer"] = "unicode61"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        # 12. Dropping `sections_fts_content` or `sections_fts_docsize` makes --status report needs_rebuild!
        for sh_tbl in ("sections_fts_content", "sections_fts_docsize"):
            bs.perform_search(self.root, "TICKET-123456", engine="fts5")
            c_sh = sqlite3.connect(str(self.root / bs.DB_REL_PATH))
            try:
                c_sh.execute(f"DROP TABLE {sh_tbl}")
                c_sh.commit()
            finally:
                c_sh.close()
            self.assertEqual(bs.inspect_index_status(self.root)["db_status"], "needs_rebuild", msg=sh_tbl)

        # 13. CommonMark invalid closing fences (4-space indent or NBSP suffix) never close a fence!
        (self.root / "work/projects/invalid-close-fence.md").write_text(
            "# Invalid Close Fence\n\n"
            "```markdown\n"
            "    ```\n"
            "```\u00a0\n"
            "## Fake Fenced Heading\n\n"
            "- **Status:** active\n"
            "```\n\n"
            "INV_FENCE_501\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            r_if = bs.perform_search(self.root, "INV_FENCE_501", engine=eng)
            hit = r_if["results"][0]
            self.assertEqual(hit["heading"], "Invalid Close Fence", msg=f"{eng} parsed fenced heading")
            self.assertEqual(hit["doc_status"], "none", msg=f"{eng} leaked fenced active status")
            self.assertNotEqual(hit["authority_note"], "canonical_active_owner")

        # 14. Casefold expansion decoy (`ßneedle`) must NEVER hide real `sneedle` hit in snippet!
        (self.root / "work/projects/casefold-decoy.md").write_text(
            f"# Casefold Decoy\n\nßneedle {'padding ' * 40}real sneedle target here.\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            r_cd = bs.perform_search(self.root, "sneedle", engine=eng)
            hit = next(r for r in r_cd["results"] if r["path"] == "work/projects/casefold-decoy.md")
            self.assertIn("sneedle", hit["snippet"], msg=f"{eng} snippet centered on ßneedle decoy: {hit['snippet']!r}")

        # 15. Unicode line separators (U+0085, U+2028, U+2029) never close CommonMark fences!
        (self.root / "work/projects/unicode-sep-fence.md").write_text(
            "# Unicode Sep Fence\n\n"
            "```markdown\n"
            "```\u2028- **Status:** active\n"
            "```\u2029## Fake Heading\n"
            "```\u0085- **Updated:** 2099-12-31\n"
            "```\n\n"
            "USEP_FENCE_601\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            r_us = bs.perform_search(self.root, "USEP_FENCE_601", engine=eng)
            hit = r_us["results"][0]
            self.assertEqual(hit["heading"], "Unicode Sep Fence", msg=f"{eng} leaked U+2029 heading")
            self.assertEqual(hit["doc_status"], "none", msg=f"{eng} leaked U+2028 status")
            self.assertNotEqual(hit["doc_date"], "2099-12-31", msg=f"{eng} leaked U+0085 date")
            self.assertNotEqual(hit["authority_note"], "canonical_active_owner")

        # 16. Overlapping match immediately following rejected casefold-internal match (`ᾷ foo ι foo ι`)
        #     with an earlier standalone `ι` more than one snippet window ahead!
        (self.root / "work/projects/overlap-casefold.md").write_text(
            f"# Overlap Casefold\n\nStandalone ι marker {'pad ' * 50}ᾷ foo ι foo ι trailing context.\n",
            encoding="utf-8",
        )
        for eng in ("fts5", "direct"):
            r_ov = bs.perform_search(self.root, '"ι foo ι"', engine=eng)
            hit = next(r for r in r_ov["results"] if r["path"] == "work/projects/overlap-casefold.md")
            self.assertIn("ι foo ι", hit["snippet"], msg=f"{eng} snippet skipped overlapping phrase: {hit['snippet']!r}")

if __name__ == "__main__":
    unittest.main()
