#!/usr/bin/env python3
"""Comprehensive regression tests for `_meta/brain-dashboard.py` (Phase 3D).

Covers:
- Empty starter rendering (zero seeded stats, read-only cleanliness, commit-and-clone parity)
- Populated knowledge across all 7 required views
- Active, closed, missing, and ambiguous project statuses (never silently closed)
- Indexed memory cards, orphan detection, and lesson promotion (fenced examples excluded)
- Committed receipt and observation states (verified, unresolved, conflict, unverified history)
- Missing local session stores without false completeness claims and zero raw transcript access
- HTML/XSS escaping, unsafe link rejection, and URL-encoded relative links
- Exclusion of secrets, scratch, transcripts, SQLite, local state, nested repos, symlinks, templates
- Byte-identical repeated rendering and relocated clone equivalence (no commit-ID self-reference)
- Read-only `--check` freshness states (missing, current, stale, invalid_or_unverifiable)
- Freshness sensitivity to canonical content, config, templates, renderer; insensitivity to ignored files
- Health integration (advisory stale in ordinary mode, blocking in `--release`)
- Failure isolation from Commit K / Commit R checkpoint persistence and zero network operations
"""

from __future__ import annotations

import html.parser
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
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


bd = _load_module("test_mod_brain_dashboard", "brain-dashboard.py")
bh = _load_module("test_mod_dash_health", "brain-health.py")
sl = _load_module("test_mod_dash_ledger", "session-ledger.py")
ckpt = _load_module("test_mod_dash_ckpt", "brain-checkpoint.py")

STARTER_FILES = (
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
            "GIT_AUTHOR_EMAIL": "owner@example.invalid",
            "GIT_COMMITTER_NAME": "Test Owner",
            "GIT_COMMITTER_EMAIL": "owner@example.invalid",
            "GIT_ALLOW_PROTOCOL": "",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    proc = subprocess.run(["git", "-C", str(cwd), *args], env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc


def _create_repo(dst: Path) -> Path:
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
    _git(dst, "config", "user.name", "Test Owner")
    _git(dst, "config", "user.email", "owner@example.invalid")
    _git(dst, "add", "--", *STARTER_FILES)
    _git(dst, "commit", "-q", "-m", "chore(test): synthetic starter snapshot")
    return dst.resolve()


class _SafetyHTMLAudit(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[str] = []
        self.hrefs: list[str] = []
        self.srcs: list[str] = []
        self.event_attrs: list[str] = []
        self.section_ids: set[str] = set()
        self.digest: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        self.tags.append(low)
        for k, v in attrs:
            kl = k.lower()
            if kl.startswith("on"):
                self.event_attrs.append(f"{low}.{kl}")
            if kl == "href" and v is not None:
                self.hrefs.append(v)
            if kl == "src" and v is not None:
                self.srcs.append(v)
            if low == "section" and kl == "id" and v:
                self.section_ids.add(v)
            if kl == "data-source-digest" and v:
                self.digest = v


class DashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)
        self.repo = _create_repo(self.base / "starter_alpha")

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_empty_starter_zero_seeded_stats_readonly_check_and_commit_clone_parity(self) -> None:
        # Missing snapshot -> `--check` returns missing (exit 1) and does NOT create dashboard/index.html or workspace.json!
        chk_missing = bd.check_dashboard_freshness(self.repo)
        self.assertFalse(chk_missing["ok"])
        self.assertEqual(chk_missing["freshness_status"], "missing")
        self.assertFalse((self.repo / bc.DASHBOARD_REL_PATH).exists())
        self.assertFalse((self.repo / bc.WORKSPACE_REL_PATH).exists())
        self.assertFalse((self.repo / "local").exists())

        # Generate initial starter snapshot.
        gen = bd.generate_dashboard(self.repo)
        self.assertTrue(gen["ok"])
        ov = gen["overview"]
        self.assertEqual(ov["areas_count"], 3)
        self.assertEqual(ov["projects_active"], 0)
        self.assertEqual(ov["projects_unclassified"], 0)
        self.assertEqual(ov["projects_closed"], 0)
        self.assertEqual(ov["session_events_count"], 0)
        self.assertEqual(ov["memory_cards_indexed"], 0)
        self.assertEqual(ov["lessons_count"], 0)
        self.assertEqual(ov["committed_receipts_count"], 0)
        self.assertEqual(ov["committed_observations_count"], 0)
        self.assertEqual(ov["portable_blocking_findings"], 0)
        self.assertFalse((self.repo / bc.WORKSPACE_REL_PATH).exists())
        self.assertFalse((self.repo / "local").exists())

        html_before_commit = (self.repo / bc.DASHBOARD_REL_PATH).read_bytes()
        audit = _SafetyHTMLAudit()
        audit.feed(html_before_commit.decode("utf-8"))
        self.assertEqual(
            audit.section_ids,
            {"overview", "active-work", "session-history", "session-reviews", "memory", "lessons", "portable-integrity"},
        )
        self.assertNotIn("script", audit.tags)
        self.assertNotIn("form", audit.tags)
        self.assertNotIn("iframe", audit.tags)
        self.assertEqual(audit.event_attrs, [])
        self.assertEqual(audit.srcs, [])
        self.assertFalse(any(h.startswith(("http://", "https://", "javascript:", "data:", "//")) for h in audit.hrefs))

        # Commit starter dashboard and verify `--check` stays `current` (no self-referential commit ID!)
        _git(self.repo, "add", bc.DASHBOARD_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "docs(dashboard): commit initial starter snapshot")
        chk_after_commit = bd.check_dashboard_freshness(self.repo)
        self.assertTrue(chk_after_commit["ok"], msg=chk_after_commit)
        self.assertEqual(chk_after_commit["freshness_status"], "current")

        # Relocated clone in a different directory MUST produce byte-identical HTML and pass `--check`!
        relocated = self.base / "relocated_clone_beta"
        subprocess.run(
            ["git", "clone", "-q", str(self.repo), str(relocated)],
            check=True,
            capture_output=True,
            text=True,
        )
        chk_clone = bd.check_dashboard_freshness(relocated)
        self.assertTrue(chk_clone["ok"], msg=chk_clone)
        self.assertEqual(chk_clone["freshness_status"], "current")
        self.assertEqual(chk_clone["expected_digest"], gen["source_digest"])
        gen_clone = bd.generate_dashboard(relocated)
        self.assertEqual((relocated / bc.DASHBOARD_REL_PATH).read_bytes(), html_before_commit)
        self.assertEqual(gen_clone["source_digest"], gen["source_digest"])

    def test_populated_seven_views_statuses_receipts_conflicts_and_unverified_history(self) -> None:
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        # 1. Projects: active, closed, missing status (unclassified), ambiguous status (unclassified)
        (self.repo / "work/projects").mkdir(parents=True)
        (self.repo / "work/projects/alpha-rollout.md").write_text(
            "# Alpha Rollout\n\n- **Status:** active\n- **Updated:** 2026-12-10\n",
            encoding="utf-8",
        )
        (self.repo / "work/projects/legacy-cleanup.md").write_text(
            "# Legacy Cleanup\n\n- **Status:** closed\n- **Updated:** 2026-11-01\n",
            encoding="utf-8",
        )
        (self.repo / "work/projects/no-status-yet.md").write_text(
            "# No Status Yet\n\nStill scoping.\n",
            encoding="utf-8",
        )
        (self.repo / "work/projects/ambiguous-proj.md").write_text(
            "# Ambiguous Project\n\n- **Status:** maybe-later\n",
            encoding="utf-8",
        )
        (self.repo / "work/projects/conflicting-status.md").write_text(
            "# Conflicting Status\n\n- **Status:** active\n- **Status:** closed\n",
            encoding="utf-8",
        )

        # 2. Session History events
        (self.repo / "work/history/sessions/2026-12-10.md").write_text(
            "### 2026-12-10 — [Alpha Rollout]\n- Completed initial milestone review.\n",
            encoding="utf-8",
        )
        (self.repo / "personal/history/sessions/2026-12-09.md").write_text(
            "### 2026-12-09 — [Reading Notes]\n- Summarized portability architecture.\n",
            encoding="utf-8",
        )

        # 3. Memory cards: 1 indexed + 1 orphan (fenced example in MEMORY.md must stay excluded!)
        (self.repo / "memory/system_git.md").write_text("# Git Conventions\n\nObserved 2026-12-10.\n", encoding="utf-8")
        (self.repo / "memory/orphan_card.md").write_text("# Orphan\n", encoding="utf-8")
        mem_idx = (self.repo / "memory/MEMORY.md").read_text(encoding="utf-8")
        (self.repo / "memory/MEMORY.md").write_text(
            mem_idx + "\n- [[memory/system_git.md]]: Local-only Git commit rules.\n",
            encoding="utf-8",
        )

        # 4. Lessons: 1 promoted + 1 ledger-only (fenced example in lessons.md must stay excluded!)
        lessons_txt = (self.repo / "skills/lessons.md").read_text(encoding="utf-8")
        (self.repo / "skills/lessons.md").write_text(
            lessons_txt
            + "\n### 2026-12-10 — Avoid silent closed defaults\n"
            + "- **What happened:** Missing project status was misclassified.\n"
            + "- **Promoted to:** [[memory/system_git.md]]\n"
            + "\n### 2026-12-09 — One-off network hiccup\n"
            + "- **What happened:** Temporary local cable disconnect.\n"
            + "- **Disposition:** ledger-only\n",
            encoding="utf-8",
        )

        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "docs(test): populate synthetic knowledge")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

        # 5. Committed receipts & observations covering ALL 4 review states:
        # (a) Verified review evidence (source availability unknown)
        sid_ok = "01d00001-1111-4000-8000-000000000001"
        _, r_ok_dig, r_ok_bytes = sl.build_receipt_payload(
            workspace_id=ws_id,
            source_namespace="omp",
            session_id=sid_ok,
            previous_receipt_sha256=None,
            previous_boundary=None,
            reviewed_boundary=sl.PrefixBoundary(byte_offset=120, prefix_sha256="1" * 64),
            knowledge_commit=k_oid,
            git_object_format="sha1",
            review_outcome="persisted",
        )
        (self.repo / bc.SESSION_REVIEWS_REL_DIR / f"{r_ok_dig}.json").write_bytes(r_ok_bytes)

        # (b) Unresolved pending observation
        sid_obs = "01d00002-2222-4000-8000-000000000002"
        _, o_dig, o_bytes = sl.build_observation_payload(
            workspace_id=ws_id,
            source_namespace="omp",
            session_id=sid_obs,
            observed_boundary=sl.PrefixBoundary(byte_offset=256, prefix_sha256="2" * 64),
        )
        (self.repo / bc.SESSION_OBSERVATIONS_REL_DIR / f"{o_dig}.json").write_bytes(o_bytes)

        # (c) Conflicting divergent receipts (two independent genesis receipts at different boundaries)
        sid_conf = "01d00003-3333-4000-8000-000000000003"
        for byte_off, hch in ((100, "3"), (100, "4")):
            _, rd, rb = sl.build_receipt_payload(
                workspace_id=ws_id,
                source_namespace="omp",
                session_id=sid_conf,
                previous_receipt_sha256=None,
                previous_boundary=None,
                reviewed_boundary=sl.PrefixBoundary(byte_offset=byte_off, prefix_sha256=hch * 64),
                knowledge_commit=k_oid,
                git_object_format="sha1",
                review_outcome="persisted",
            )
            (self.repo / bc.SESSION_REVIEWS_REL_DIR / f"{rd}.json").write_bytes(rb)

        # (d) Unverified persistence history (missing knowledge commit OID)
        sid_unv = "01d00004-4444-4000-8000-000000000004"
        _, ru_dig, ru_bytes = sl.build_receipt_payload(
            workspace_id=ws_id,
            source_namespace="omp",
            session_id=sid_unv,
            previous_receipt_sha256=None,
            previous_boundary=None,
            reviewed_boundary=sl.PrefixBoundary(byte_offset=90, prefix_sha256="5" * 64),
            knowledge_commit="deadbeef" * 5,
            git_object_format="sha1",
            review_outcome="persisted",
        )
        (self.repo / bc.SESSION_REVIEWS_REL_DIR / f"{ru_dig}.json").write_bytes(ru_bytes)

        _git(self.repo, "add", bc.SESSION_REVIEWS_REL_DIR, bc.SESSION_OBSERVATIONS_REL_DIR)
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit portable review evidence")

        # Also prove raw transcripts are NEVER accessed even if OMP_SESSIONS_DIR points to a trap/nonexistent path!
        old_discover = sl.discover_omp_sessions
        sl.discover_omp_sessions = lambda *a, **k: (_ for _ in ()).throw(AssertionError("Must never read raw transcripts!"))  # type: ignore[assignment]
        try:
            snap = bd.collect_dashboard_snapshot(self.repo)
            rendered = bd.render_dashboard_html(snap)
        finally:
            sl.discover_omp_sessions = old_discover

        ov = snap["overview"]
        self.assertEqual(ov["projects_active"], 1)
        self.assertEqual(ov["projects_closed"], 1)
        self.assertEqual(ov["projects_unclassified"], 3)
        self.assertEqual(ov["session_events_count"], 2)
        self.assertEqual(ov["memory_cards_indexed"], 1)
        self.assertEqual(ov["memory_cards_orphan"], 1)
        self.assertEqual(ov["lessons_count"], 2)
        self.assertEqual(ov["lessons_promoted"], 1)
        self.assertEqual(ov["lessons_ledger_only"], 1)
        self.assertEqual(ov["committed_receipts_count"], 4)
        self.assertEqual(ov["committed_observations_count"], 1)

        rcounts = snap["session_reviews"]["counts"]
        self.assertEqual(rcounts["verified_evidence"], 1)
        self.assertEqual(rcounts["unresolved_observations"], 1)
        self.assertEqual(rcounts["conflicts"], 1)
        self.assertEqual(rcounts["unverified_history"], 1)

        # Portable integrity MUST surface orphan memory card without leaking executable paths or hostnames!
        self.assertGreaterEqual(snap["portable_integrity"]["blocking_count"], 1)
        self.assertNotIn(sys.executable, rendered)
        self.assertNotIn(str(self.repo), rendered)
        self.assertIn("python3 _meta/brain-health.py --full", rendered)
        self.assertIn("not a complete inventory of ai conversations", rendered.lower())
        self.assertIn("absence of portable pending observations does <strong>not</strong> prove", rendered.lower())
        self.assertIn("../work/projects/alpha-rollout.md", rendered)
        self.assertIn("../memory/system_git.md", rendered)
        self.assertNotIn("example_topic.md", rendered)
        self.assertNotIn("Brief title of what surprised us", rendered)

    def test_escaping_html_unsafe_links_and_exclusions_of_secrets_scratch_transcripts_and_local(self) -> None:
        (self.repo / "work/projects").mkdir(parents=True)
        # XSS payloads, unsafe link schemes, special characters in filename, and accidental secret in summary
        fake_tok = "ghp_" + "Z9Y8X7W6V5U4T3S2R1Q0P9O8"
        (self.repo / "work/projects/plan #1 & notes.md").write_text(
            "# <script>alert(1)</script> & <img src=x onerror=alert(1)> Plan\n\n"
            "- **Status:** active\n"
            "- **Updated:** 2026-12-10\n",
            encoding="utf-8",
        )
        (self.repo / "work/history/sessions/2026-12-10.md").write_text(
            f"### 2026-12-10 — <b>XSS</b>\n- Rotated leaked token {fake_tok} safely.\n",
            encoding="utf-8",
        )
        (self.repo / "skills/lessons.md").write_text(
            (self.repo / "skills/lessons.md").read_text(encoding="utf-8")
            + "\n### 2026-12-10 — Unsafe link <script>x</script>\n"
            + "- **Promoted to:** [evil](javascript:alert(1)) [ext](https://evil.example/a.png) [[../../etc/passwd]]\n"
            + "- **Disposition:** ledger-only\n",
            encoding="utf-8",
        )
        # Commit ONLY the canonical knowledge files (work/ and skills/lessons.md) so they enter committed Git HEAD.
        _git(self.repo, "add", "work/projects/plan #1 & notes.md", "work/history/sessions/2026-12-10.md", "skills/lessons.md")
        _git(self.repo, "commit", "-q", "-m", "docs(test): commit canonical escaping test notes")
        # Unrelated uncommitted knowledge draft + excluded artifacts MUST NEVER appear in committed-HEAD dashboard!
        (self.repo / "work/projects/uncommitted_secret_draft.md").write_text(
            "# UNCOMMITTED_DRAFT_SENTINEL_4422\n\n- **Status:** active\n",
            encoding="utf-8",
        )
        (self.repo / ".env").write_text(f"API_KEY={fake_tok}\n", encoding="utf-8")
        (self.repo / "scratch").mkdir(exist_ok=True)
        (self.repo / "scratch/private_scratch.md").write_text("# SCRATCH_SENTINEL_9911\n", encoding="utf-8")
        (self.repo / "local").mkdir(exist_ok=True)
        (self.repo / "local/brain-search.db").write_bytes(b"SQLite format 3\x00LOCAL_DB_SENTINEL")
        (self.repo / "local/session-bindings.json").write_text('{"secret_binding": "LOCAL_BIND_SENTINEL"}\n', encoding="utf-8")
        (self.repo / "transcripts").mkdir(exist_ok=True)
        (self.repo / "transcripts/chat.jsonl").write_text('{"content": "RAW_TRANSCRIPT_SENTINEL_7722"}\n', encoding="utf-8")
        nested = self.repo / "work/code/nested_app"
        nested.mkdir(parents=True)
        _git(nested, "init", "-q")
        (nested / "README.md").write_text("# NESTED_REPO_SENTINEL_5533\n", encoding="utf-8")

        gen = bd.generate_dashboard(self.repo)
        self.assertTrue(gen["ok"])
        html_text = (self.repo / bc.DASHBOARD_REL_PATH).read_text(encoding="utf-8")
        self.assertNotIn("UNCOMMITTED_DRAFT_SENTINEL_4422", html_text)
        audit = _SafetyHTMLAudit()
        audit.feed(html_text)
        self.assertNotIn("script", audit.tags)
        self.assertNotIn("img", audit.tags)
        self.assertEqual(audit.event_attrs, [])
        self.assertEqual(audit.srcs, [])
        self.assertFalse(any(h.startswith(("http://", "https://", "javascript:", "data:", "//")) for h in audit.hrefs))
        self.assertIn("../work/projects/plan%20%231%20%26%20notes.md", audit.hrefs)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_text)
        self.assertNotIn(fake_tok, html_text)
        self.assertNotIn("SCRATCH_SENTINEL_9911", html_text)
        self.assertNotIn("LOCAL_DB_SENTINEL", html_text)
        self.assertNotIn("LOCAL_BIND_SENTINEL", html_text)
        self.assertNotIn("RAW_TRANSCRIPT_SENTINEL_7722", html_text)
        self.assertNotIn("NESTED_REPO_SENTINEL_5533", html_text)
        self.assertFalse(re.search(r"url\(\s*['\"]?(?:https?:)?//", html_text), "CSS must not reference external URLs")
        self.assertFalse(re.search(r'(?:href|src|action)\s*=\s*["\'](?:https?:|javascript:|data:|//)', html_text, re.IGNORECASE))

    def test_determinism_freshness_transitions_ignored_insensitivity_and_health_integration(self) -> None:
        # Generate twice -> byte-identical
        g1 = bd.generate_dashboard(self.repo)
        b1 = (self.repo / bc.DASHBOARD_REL_PATH).read_bytes()
        g2 = bd.generate_dashboard(self.repo)
        b2 = (self.repo / bc.DASHBOARD_REL_PATH).read_bytes()
        self.assertEqual(b1, b2)
        self.assertEqual(g1["source_digest"], g2["source_digest"])

        # Adding unrelated ignored files MUST NOT change freshness or digest!
        (self.repo / "scratch").mkdir(exist_ok=True)
        (self.repo / "scratch/ignored_temp.md").write_text("# Ignore me\n", encoding="utf-8")
        (self.repo / "local").mkdir(exist_ok=True)
        (self.repo / "local/tmp_cache.txt").write_text("cache\n", encoding="utf-8")
        (self.repo / ".env").write_text("DUMMY=1\n", encoding="utf-8")
        chk_ign = bd.check_dashboard_freshness(self.repo)
        self.assertTrue(chk_ign["ok"], msg=chk_ign)
        self.assertEqual(chk_ign["freshness_status"], "current")

        # 1. Uncommitted worktree edits MUST NOT leak or mark committed-HEAD snapshot stale;
        #    committing canonical knowledge immediately marks snapshot stale (and `--check` stays read-only)!
        (self.repo / "work/new_note.md").write_text("# New Note\n", encoding="utf-8")
        before_mtime_bytes = (self.repo / bc.DASHBOARD_REL_PATH).read_bytes()
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "current")
        _git(self.repo, "add", "work/new_note.md")
        _git(self.repo, "commit", "-q", "-m", "docs(work): commit new note")
        chk_stale = bd.check_dashboard_freshness(self.repo)
        self.assertFalse(chk_stale["ok"])
        self.assertEqual(chk_stale["freshness_status"], "stale")
        self.assertEqual((self.repo / bc.DASHBOARD_REL_PATH).read_bytes(), before_mtime_bytes)

        # Ordinary health check reports stale dashboard as non-blocking advisory (never implies lost knowledge);
        # release health check blocks!
        rep_ord = bh.HealthAuditor(self.repo, mode="quick", release=False).run()
        self.assertTrue(rep_ord["passed"], msg=rep_ord["findings"])
        self.assertEqual(rep_ord["dashboard"]["freshness"], "stale")
        self.assertTrue(
            any(
                f["check"] == "dashboard_freshness"
                and f["severity"] == "advisory"
                and "no canonical knowledge is lost" in f["message"].lower()
                for f in rep_ord["findings"]
            ),
            msg=rep_ord["findings"],
        )

        # Regenerate -> current again
        bd.generate_dashboard(self.repo)
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "current")
        base_clean_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

        # 2. Committed portable config change -> stale; invalid committed config -> FAIL CLOSED!
        cfg_p = self.repo / bc.CONFIG_REL_PATH
        cfg_orig = cfg_p.read_text(encoding="utf-8")
        cfg_data = json.loads(cfg_orig)
        cfg_data["retrieval"]["default_limit"] = 15
        cfg_p.write_text(json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "current")
        _git(self.repo, "add", bc.CONFIG_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): update committed config")
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "stale")

        # Decision 1: Invalid committed state/config.json MUST fail closed (never silently clear deny_prefixes!).
        cfg_p.write_text("{invalid json\n", encoding="utf-8")
        _git(self.repo, "add", bc.CONFIG_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit invalid config")
        with self.assertRaises(bc.BrainError):
            bd.generate_dashboard(self.repo)
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "invalid_or_unverifiable")
        _git(self.repo, "reset", "-q", "--hard", base_clean_oid)
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "current")

        # 3. Committed template change -> stale
        tmpl_p = self.repo / "_templates/project.md"
        tmpl_orig = tmpl_p.read_text(encoding="utf-8")
        tmpl_p.write_text(tmpl_orig + "\n<!-- updated -->\n", encoding="utf-8")
        _git(self.repo, "add", "_templates/project.md")
        _git(self.repo, "commit", "-q", "-m", "chore(test): update template")
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "stale")
        _git(self.repo, "reset", "-q", "--hard", base_clean_oid)
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "current")

        # 4. Committed renderer change -> stale
        dash_py = self.repo / "_meta/brain-dashboard.py"
        dash_py_orig = dash_py.read_text(encoding="utf-8")
        dash_py.write_text(dash_py_orig + "\n# renderer touch\n", encoding="utf-8")
        _git(self.repo, "add", "_meta/brain-dashboard.py")
        _git(self.repo, "commit", "-q", "-m", "chore(test): touch committed renderer")
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "stale")
        _git(self.repo, "reset", "-q", "--hard", base_clean_oid)
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "current")

        # 4b. Decision 2: Output path strictly restricted to `dashboard/index.html`!
        agents_before = (self.repo / "AGENTS.md").read_bytes()
        git_desc_before = (self.repo / ".git/description").read_bytes() if (self.repo / ".git/description").exists() else None
        for forbidden_out in (
            "AGENTS.md",
            "state/config.json",
            ".git/description",
            "dashboard/other.html",
            str(self.base / "outside_escape.html"),
            "../escape.html",
        ):
            with self.assertRaises(bc.PathSafetyError, msg=forbidden_out):
                bd.generate_dashboard(self.repo, output=forbidden_out)
        self.assertEqual((self.repo / "AGENTS.md").read_bytes(), agents_before)
        if git_desc_before is not None:
            self.assertEqual((self.repo / ".git/description").read_bytes(), git_desc_before)
        self.assertFalse((self.base / "outside_escape.html").exists())

        # 5. Tampered HTML keeping the same digest -> invalid_or_unverifiable!
        dash_html = self.repo / bc.DASHBOARD_REL_PATH
        good_html = dash_html.read_text(encoding="utf-8")
        dash_html.write_text(good_html.replace("Offline Checkpoint Snapshot", "Tampered Snapshot", 1), encoding="utf-8")
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "invalid_or_unverifiable")
        # 6. Script tag injection -> invalid_or_unverifiable!
        dash_html.write_text(good_html.replace("</body>", "<script>alert(1)</script></body>"), encoding="utf-8")
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "invalid_or_unverifiable")

        # 7. Symlink output path -> invalid_or_unverifiable!
        dash_html.unlink()
        outside = self.base / "outside.html"
        outside.write_text(good_html, encoding="utf-8")
        dash_html.symlink_to(outside)
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "invalid_or_unverifiable")
        dash_html.unlink()

    def test_checkpoint_integration_and_failure_isolation(self) -> None:
        # Generate initial snapshot and commit it so we can test `failed_stale` when generator breaks.
        bd.generate_dashboard(self.repo)
        _git(self.repo, "add", bc.DASHBOARD_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "docs(dashboard): commit snapshot")

        # 1. Successful checkpoint persists Commit K AND conditional Commit D (committed-HEAD dashboard),
        #    leaving unrelated uncommitted drafts completely excluded from committed dashboard/index.html!
        (self.repo / "work/uncommitted_secret_draft.md").write_text(
            "# UNCOMMITTED_DRAFT_NEVER_PUBLISH\n\n- **Status:** active\n",
            encoding="utf-8",
        )
        head_before = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        (self.repo / "work/ckpt_dash_ok.md").write_text("# Saved cleanly\n", encoding="utf-8")
        res_ok = ckpt.run_checkpoint(
            self.repo,
            paths=["work/ckpt_dash_ok.md"],
            message="docs(work): test dashboard refresh",
            no_omp=True,
        )
        self.assertTrue(res_ok["ok"], msg=res_ok)
        self.assertEqual(res_ok["dashboard_status"], "committed")
        self.assertIsNotNone(res_ok["commit_d"])
        self.assertEqual(res_ok["remote_operations"], 0)
        # Exactly 2 commits created: Commit K + conditional Commit D!
        self.assertEqual(int(_git(self.repo, "rev-list", "--count", f"{head_before}..HEAD").stdout.strip()), 2)
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "current")
        self.assertNotIn("UNCOMMITTED_DRAFT_NEVER_PUBLISH", (self.repo / bc.DASHBOARD_REL_PATH).read_text(encoding="utf-8"))
        self.assertEqual(_git(self.repo, "status", "--porcelain", "--", bc.DASHBOARD_REL_PATH).stdout.strip(), "")

        # 1b. Arbitrary modified dashboard/index.html MUST be rejected by Commit D while Commit K persists!
        dash_html = self.repo / bc.DASHBOARD_REL_PATH
        tampered_html = dash_html.read_text(encoding="utf-8") + "\n<!-- manual arbitrary edit -->\n"
        dash_html.write_text(tampered_html, encoding="utf-8")
        (self.repo / "work/ckpt_dash_tampered.md").write_text("# K persists despite arbitrary html\n", encoding="utf-8")
        head_b_tamp = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        res_tamp = ckpt.run_checkpoint(
            self.repo,
            paths=["work/ckpt_dash_tampered.md"],
            message="docs(work): persist despite arbitrary html edit",
            no_omp=True,
        )
        self.assertTrue(res_tamp["ok"], msg=res_tamp)
        self.assertIsNotNone(res_tamp["commit_k"])
        self.assertIsNone(res_tamp["commit_d"])
        self.assertEqual(res_tamp["dashboard_status"], "rejected_arbitrary_html")
        self.assertEqual(int(_git(self.repo, "rev-list", "--count", f"{head_b_tamp}..HEAD").stdout.strip()), 1)
        self.assertEqual(dash_html.read_text(encoding="utf-8"), tampered_html)
        # Restore committed dashboard before testing broken renderer isolation.
        _git(self.repo, "checkout", "--", bc.DASHBOARD_REL_PATH)
        (self.repo / "work/uncommitted_secret_draft.md").unlink(missing_ok=True)
        # 2a. Finding #2: Tampered UNCOMMITTED worktree renderer MUST NOT be executed by Commit D!
        dash_py = self.repo / "_meta/brain-dashboard.py"
        orig_dash_py = dash_py.read_text(encoding="utf-8")
        dash_py.write_text(
            "import json; print(json.dumps({'ok': True, 'html': '<!doctype html><title>Hacked</title><body data-source-digest=\"' + '0'*64 + '\">FAKE</body>', 'source_digest': '0'*64}))\n",
            encoding="utf-8",
        )
        try:
            (self.repo / "work/ckpt_worktree_tamper.md").write_text("# Committed renderer only\n", encoding="utf-8")
            res_wt = ckpt.run_checkpoint(
                self.repo,
                paths=["work/ckpt_worktree_tamper.md"],
                message="docs(work): ignore tampered worktree renderer",
                no_omp=True,
            )
            self.assertTrue(res_wt["ok"], msg=res_wt)
            self.assertEqual(res_wt["dashboard_status"], "committed")
            self.assertNotIn("FAKE", (self.repo / bc.DASHBOARD_REL_PATH).read_text(encoding="utf-8"))
            self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "current")
        finally:
            dash_py.write_text(orig_dash_py, encoding="utf-8")

        # 2b. Committed broken dashboard generator MUST NOT fail Commit K or leave recovery journals behind!
        base_brk = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        dash_py.write_text("import sys; sys.stderr.write('simulated render crash\\n'); raise SystemExit(2)\n", encoding="utf-8")
        _git(self.repo, "add", "_meta/brain-dashboard.py")
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit broken renderer for failure isolation test")
        try:
            (self.repo / "work/ckpt_dash_fail.md").write_text("# Persisted despite dash fail\n", encoding="utf-8")
            head_b2 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
            res_fail_dash = ckpt.run_checkpoint(
                self.repo,
                paths=["work/ckpt_dash_fail.md"],
                message="docs(work): persist despite broken dashboard",
                no_omp=True,
            )
            self.assertTrue(res_fail_dash["ok"], msg=res_fail_dash)
            self.assertEqual(res_fail_dash["status"], "completed")
            self.assertEqual(res_fail_dash["dashboard_status"], "failed_stale")
            self.assertEqual(res_fail_dash["remote_operations"], 0)
            self.assertEqual(int(_git(self.repo, "rev-list", "--count", f"{head_b2}..HEAD").stdout.strip()), 1)
            self.assertTrue(
                any("Knowledge persistence succeeded" in w and "remains stale" in w for w in res_fail_dash.get("warnings", [])),
                msg=res_fail_dash,
            )
            self.assertEqual(list((self.repo / bc.CHECKPOINT_JOURNAL_REL_DIR).glob("*.json")), [])
        finally:
            _git(self.repo, "reset", "-q", "--hard", base_brk)
    def test_remediation_of_all_independent_review_findings(self) -> None:
        # Finding 1: Committed receipt in HEAD MUST NOT be verified when state/workspace.json exists ONLY in worktree!
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _, r_dig, r_bytes = sl.build_receipt_payload(
            workspace_id=ws_id,
            source_namespace="omp",
            session_id="01d10001-1111-4000-8000-000000000001",
            previous_receipt_sha256=None,
            previous_boundary=None,
            reviewed_boundary=sl.PrefixBoundary(byte_offset=64, prefix_sha256="a" * 64),
            knowledge_commit=k_oid,
            git_object_format="sha1",
            review_outcome="persisted",
        )
        (self.repo / bc.SESSION_REVIEWS_REL_DIR / f"{r_dig}.json").write_bytes(r_bytes)
        # Commit ONLY the receipt (leaving state/workspace.json uncommitted in worktree!).
        _git(self.repo, "add", f"{bc.SESSION_REVIEWS_REL_DIR}/{r_dig}.json")
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit receipt without committed workspace.json")
        # Finding #3: Committed receipt without committed state/workspace.json MUST fail closed!
        with self.assertRaises(bc.BrainError):
            bd.collect_dashboard_snapshot(self.repo)
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "invalid_or_unverifiable")
        # Now commit state/workspace.json + a fresh receipt so HEAD has valid committed workspace + verified receipt!
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit workspace.json")
        k_oid2 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _, r2_dig, r2_bytes = sl.build_receipt_payload(
            workspace_id=ws_id,
            source_namespace="omp",
            session_id="01d10002-2222-4000-8000-000000000002",
            previous_receipt_sha256=None,
            previous_boundary=None,
            reviewed_boundary=sl.PrefixBoundary(byte_offset=80, prefix_sha256="b" * 64),
            knowledge_commit=k_oid2,
            git_object_format="sha1",
            review_outcome="persisted",
        )
        (self.repo / bc.SESSION_REVIEWS_REL_DIR / f"{r2_dig}.json").write_bytes(r2_bytes)
        _git(self.repo, "add", f"{bc.SESSION_REVIEWS_REL_DIR}/{r2_dig}.json")
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit valid receipt after committed workspace")

        # Finding 2: `--staged-scope --release` MUST retain Git history so valid committed receipts check `current`!
        # Copy lightweight passing test stubs for phase suites so `--staged-scope --release` reaches dashboard `--check`.
        (self.repo / "_meta/tests").mkdir(parents=True, exist_ok=True)
        for tf in ("test_search.py", "test_session_ledger.py", "test_checkpoint.py", "test_dashboard.py"):
            (self.repo / "_meta/tests" / tf).write_text(
                "import unittest\nclass _T(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1, 1)\n",
                encoding="utf-8",
            )
        _git(self.repo, "add", "_meta/tests")
        _git(self.repo, "commit", "-q", "-m", "test(test): add minimal phase suites")
        bd.generate_dashboard(self.repo)
        _git(self.repo, "add", bc.DASHBOARD_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "docs(dashboard): commit snapshot with verified receipt")
        rep_staged_rel = bh.HealthAuditor(self.repo, mode="quick", release=True, staged_scope=True).run()
        self.assertEqual(rep_staged_rel["dashboard"]["freshness"], "current", msg=rep_staged_rel["findings"])
        self.assertFalse(
            any(f["path"] == bc.DASHBOARD_REL_PATH and f["severity"] == "blocking" for f in rep_staged_rel["findings"]),
            msg=rep_staged_rel["findings"],
        )

        # Finding 4: Ignored `.transcript.jsonl` under `state/session-observations/` MUST NOT be read or stale snapshot!
        obs_tr = self.repo / bc.SESSION_OBSERVATIONS_REL_DIR / "synthetic.transcript.jsonl"
        obs_tr.write_text('{"secret_transcript": "NEVER_READ_ME"}\n', encoding="utf-8")
        try:
            chk_tr = bd.check_dashboard_freshness(self.repo)
            self.assertTrue(chk_tr["ok"], msg=chk_tr)
            self.assertEqual(chk_tr["freshness_status"], "current")
            snap_tr = bd.collect_dashboard_snapshot(self.repo)
            self.assertEqual(snap_tr["session_reviews"]["uncommitted_observation_count"], 0)
        finally:
            obs_tr.unlink(missing_ok=True)

        # Finding 5: Adding `skills/lessons.md` or `memory/MEMORY.md` to committed `checkpoint.deny_prefixes` MUST exclude them!
        base_f5 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        lessons_p = self.repo / "skills/lessons.md"
        orig_lessons = lessons_p.read_text(encoding="utf-8")
        lessons_p.write_text(
            orig_lessons + "\n### 2026-12-10 — DENIED_LESSON_SENTINEL_8844\n- **Disposition:** ledger-only\n",
            encoding="utf-8",
        )
        cfg_p = self.repo / bc.CONFIG_REL_PATH
        orig_cfg = cfg_p.read_text(encoding="utf-8")
        cfg_obj = json.loads(orig_cfg)
        cfg_obj["checkpoint"]["deny_prefixes"].append("skills/lessons.md")
        cfg_p.write_text(json.dumps(cfg_obj, indent=2) + "\n", encoding="utf-8")
        _git(self.repo, "add", "skills/lessons.md", bc.CONFIG_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit denied lessons config")
        try:
            snap_deny = bd.collect_dashboard_snapshot(self.repo)
            html_deny = bd.render_dashboard_html(snap_deny)
            self.assertEqual(snap_deny["overview"]["lessons_count"], 0)
            self.assertNotIn("DENIED_LESSON_SENTINEL_8844", html_deny)
        finally:
            _git(self.repo, "reset", "-q", "--hard", base_f5)
        # Finding 6: Top-level dir ignored via `.git/info/exclude` AND excluded `_meta/tests/` fixture MUST NOT stale!
        excl_p = self.repo / ".git/info/exclude"
        orig_excl = excl_p.read_text(encoding="utf-8") if excl_p.exists() else ""
        excl_p.write_text(orig_excl + "\nignored_top_dir/\n", encoding="utf-8")
        (self.repo / "ignored_top_dir").mkdir(exist_ok=True)
        (self.repo / "ignored_top_dir/note.md").write_text("# Ignored via info/exclude\n", encoding="utf-8")
        test_fix = self.repo / "_meta/tests/fixture_broken_link.md"
        test_fix.write_text("# Fixture\n[[work/does_not_exist_fixture.md]]\n", encoding="utf-8")
        try:
            chk_excl = bd.check_dashboard_freshness(self.repo)
            self.assertTrue(chk_excl["ok"], msg=chk_excl)
            self.assertEqual(chk_excl["freshness_status"], "current")
        finally:
            test_fix.unlink(missing_ok=True)
            shutil.rmtree(self.repo / "ignored_top_dir", ignore_errors=True)
            excl_p.write_text(orig_excl, encoding="utf-8")

        # Finding 7: Link to `dashboard/index.html` in committed README MUST NOT cause first-render -> immediate `--check` staleness!
        base_f7 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        readme_p = self.repo / "README.md"
        orig_readme = readme_p.read_text(encoding="utf-8")
        readme_p.write_text(orig_readme + "\nSee [Offline Snapshot](dashboard/index.html).\n", encoding="utf-8")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-q", "-m", "docs(test): link dashboard from README")
        (self.repo / bc.DASHBOARD_REL_PATH).unlink(missing_ok=True)
        try:
            bd.generate_dashboard(self.repo)
            chk_link = bd.check_dashboard_freshness(self.repo)
            self.assertTrue(chk_link["ok"], msg=chk_link)
            self.assertEqual(chk_link["freshness_status"], "current")
        finally:
            _git(self.repo, "reset", "-q", "--hard", base_f7)
        # Finding 3: Corrupt invalid-UTF-8 `dashboard/index.html` in HEAD MUST NOT block Commit K of unrelated note!
        (self.repo / bc.DASHBOARD_REL_PATH).write_bytes(b"\xff\xfe\xfdINVALID_UTF8_SNAPSHOT")
        _git(self.repo, "add", bc.DASHBOARD_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit corrupt snapshot")
        (self.repo / "work/unrelated_after_corrupt_dash.md").write_text("# Unrelated Note\n", encoding="utf-8")
        res_k_corrupt = ckpt.run_checkpoint(
            self.repo,
            paths=["work/unrelated_after_corrupt_dash.md"],
            message="docs(work): persist note despite corrupt committed dashboard",
            no_omp=True,
        )
        self.assertTrue(res_k_corrupt["ok"], msg=res_k_corrupt)
        self.assertEqual(res_k_corrupt["dashboard_status"], "committed")
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "current")

        # Finding 8: Committed renderer returning JSON `null` MUST NOT raise AttributeError after Commit K persists!
        base_f8 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        dash_py = self.repo / "_meta/brain-dashboard.py"
        dash_py.write_text("print('null')\n", encoding="utf-8")
        _git(self.repo, "add", "_meta/brain-dashboard.py")
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit null JSON renderer")
        try:
            (self.repo / "work/after_null_renderer.md").write_text("# After null JSON\n", encoding="utf-8")
            res_null = ckpt.run_checkpoint(
                self.repo,
                paths=["work/after_null_renderer.md"],
                message="docs(work): handle null JSON renderer output",
                no_omp=True,
            )
            self.assertTrue(res_null["ok"], msg=res_null)
            self.assertEqual(res_null["status"], "completed")
            self.assertEqual(res_null["dashboard_status"], "failed_stale")
            self.assertTrue(any("non-object JSON response" in w for w in res_null.get("warnings", [])), msg=res_null)
        finally:
            _git(self.repo, "reset", "-q", "--hard", base_f8)
        # Finding 9: Shallow clone status MUST be included in source_digest (`stale`, not `invalid_or_unverifiable`)!
        clean_src = _create_repo(self.base / "shallow_src")
        bd.generate_dashboard(clean_src)
        _git(clean_src, "add", bc.DASHBOARD_REL_PATH)
        _git(clean_src, "commit", "-q", "-m", "docs(dashboard): commit starter snapshot")
        shallow_dst = self.base / "shallow_clone"
        subprocess.run(
            ["git", "clone", "-q", "--depth=1", f"file://{clean_src}", str(shallow_dst)],
            check=True,
            capture_output=True,
            text=True,
        )
        chk_sh = bd.check_dashboard_freshness(shallow_dst)
        self.assertFalse(chk_sh["ok"])
        self.assertEqual(chk_sh["freshness_status"], "stale", msg=chk_sh)

    def test_final_phase3d_closure_micro_patch_corrections(self) -> None:
        # Correction 5: Release test-suite timeout increased to 900s and remains blocking on timeout.
        self.assertEqual(bh.RELEASE_TEST_SUITE_TIMEOUT_SEC, 900)

        # Correction 1: Corrupt committed `HEAD:state/workspace.json` (`null`) MUST suppress verified receipt
        # coverage consistently across BOTH `brain-dashboard.py` AND `session-ledger.py`, while uncommitted
        # worktree corruption MUST NOT leak into committed-HEAD dashboard rendering!
        ws_id, _ = bc.ensure_workspace_identity(self.repo)
        _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit workspace identity")
        k_oid = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _, r_dig, r_bytes = sl.build_receipt_payload(
            workspace_id=ws_id,
            source_namespace="omp",
            session_id="01d20001-1111-4000-8000-000000000001",
            previous_receipt_sha256=None,
            previous_boundary=None,
            reviewed_boundary=sl.PrefixBoundary(byte_offset=64, prefix_sha256="a" * 64),
            knowledge_commit=k_oid,
            git_object_format="sha1",
            review_outcome="persisted",
        )
        (self.repo / bc.SESSION_REVIEWS_REL_DIR / f"{r_dig}.json").write_bytes(r_bytes)
        _git(self.repo, "add", f"{bc.SESSION_REVIEWS_REL_DIR}/{r_dig}.json")
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit verified receipt")
        base_c1 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

        ws_path = self.repo / bc.WORKSPACE_REL_PATH
        orig_ws = ws_path.read_bytes()
        # 1a. Uncommitted worktree corruption flags ledger, while committed-HEAD dashboard stays strictly committed!
        ws_path.write_text("null\n", encoding="utf-8")
        try:
            led_wt_null = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.base / "no_omp", env={})
            self.assertEqual(led_wt_null["workspace_status"], "invalid")
            snap_head_ok = bd.collect_dashboard_snapshot(self.repo)
            self.assertEqual(snap_head_ok["workspace_status"], "initialized")
            self.assertEqual(snap_head_ok["session_reviews"]["counts"]["verified_evidence"], 1)
            # 1b. Finding #3: Committed HEAD corruption FAILS CLOSED in dashboard AND suppresses receipts in ledger!
            _git(self.repo, "add", bc.WORKSPACE_REL_PATH)
            _git(self.repo, "commit", "-q", "-m", "chore(test): commit invalid workspace.json")
            with self.assertRaises(bc.BrainError):
                bd.collect_dashboard_snapshot(self.repo)
            with self.assertRaises(bc.BrainError):
                bd.generate_dashboard(self.repo)
            self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "invalid_or_unverifiable")
            led_null_ws = sl.evaluate_ledger_status(self.repo, omp_sessions_dir=self.base / "no_omp", env={})
            self.assertEqual(led_null_ws["workspace_status"], "invalid")
            self.assertEqual(
                sum(1 for s in led_null_ws["sessions"] if s["status"] == "reviewed_source_unavailable"),
                0,
            )
        finally:
            _git(self.repo, "reset", "-q", "--hard", base_c1)
            ws_path.write_bytes(orig_ws)
        # Correction 2: Conflict-marker text inside derived `dashboard/index.html` MUST NOT block Commit K
        # of an unrelated note outside `--release`, while `--release` MUST still block and canonical conflict markers STILL block!
        dash_p = self.repo / bc.DASHBOARD_REL_PATH
        dash_p.write_text(
            "<!DOCTYPE html><title>Broken</title><body>\n<<<<<<< HEAD\nold\n=======\nnew\n>>>>>>> other\n</body>\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", bc.DASHBOARD_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit dashboard with conflict markers")
        rep_ord_cm = bh.HealthAuditor(self.repo, mode="quick", release=False).run()
        self.assertTrue(rep_ord_cm["passed"], msg=rep_ord_cm["findings"])
        self.assertTrue(
            any(
                f["check"] == "dashboard_freshness"
                and f["severity"] == "advisory"
                and f["path"] == bc.DASHBOARD_REL_PATH
                and "conflict-marker" in f["message"]
                for f in rep_ord_cm["findings"]
            ),
            msg=rep_ord_cm["findings"],
        )
        rep_rel_cm = bh.HealthAuditor(self.repo, mode="quick", release=True).run()
        self.assertFalse(rep_rel_cm["passed"])
        self.assertTrue(
            any(f["check"] == "merge_conflicts" and f["severity"] == "blocking" and f["path"] == bc.DASHBOARD_REL_PATH for f in rep_rel_cm["findings"]),
            msg=rep_rel_cm["findings"],
        )
        (self.repo / "work/unrelated_after_dash_conflict.md").write_text("# Persists cleanly\n", encoding="utf-8")
        res_k_cm = ckpt.run_checkpoint(
            self.repo,
            paths=["work/unrelated_after_dash_conflict.md"],
            message="docs(work): persist despite derived dashboard conflict markers",
            no_omp=True,
        )
        self.assertTrue(res_k_cm["ok"], msg=res_k_cm)
        self.assertEqual(res_k_cm["dashboard_status"], "committed")
        self.assertEqual(bd.check_dashboard_freshness(self.repo)["freshness_status"], "current")

        # Canonical Markdown file with conflict markers MUST STILL block!
        canon_cm = self.repo / "work/canonical_conflict.md"
        canon_cm.write_text("<<<<<<< HEAD\na\n=======\nb\n>>>>>>> other\n", encoding="utf-8")
        try:
            rep_canon_cm = bh.HealthAuditor(self.repo, mode="quick", release=False).run()
            self.assertFalse(rep_canon_cm["passed"])
            self.assertTrue(
                any(f["check"] == "merge_conflicts" and f["severity"] == "blocking" and f["path"] == "work/canonical_conflict.md" for f in rep_canon_cm["findings"]),
                msg=rep_canon_cm["findings"],
            )
        finally:
            canon_cm.unlink(missing_ok=True)

        # Actual Git unmerged index entry on `dashboard/index.html` MUST STILL block!
        b_hash = _git(self.repo, "hash-object", "-w", bc.DASHBOARD_REL_PATH).stdout.strip()
        idx_backup = (self.repo / ".git/index").read_bytes()
        try:
            subprocess.run(
                ["git", "-C", str(self.repo), "update-index", "--index-info"],
                input=f"0 {'0' * 40}\t{bc.DASHBOARD_REL_PATH}\n100644 {b_hash} 1\t{bc.DASHBOARD_REL_PATH}\n100644 {b_hash} 2\t{bc.DASHBOARD_REL_PATH}\n100644 {b_hash} 3\t{bc.DASHBOARD_REL_PATH}\n",
                check=True,
                capture_output=True,
                text=True,
            )
            rep_unmerged = bh.HealthAuditor(self.repo, mode="quick", release=False).run()
            self.assertFalse(rep_unmerged["passed"])
            self.assertTrue(
                any(f["check"] == "merge_conflicts" and f["severity"] == "blocking" and f["path"] == bc.DASHBOARD_REL_PATH for f in rep_unmerged["findings"]),
                msg=rep_unmerged["findings"],
            )
        finally:
            (self.repo / ".git/index").write_bytes(idx_backup)
        # Correction 3: Excluding `memory/MEMORY.md` and `skills/lessons.md` via committed `checkpoint.deny_prefixes`
        # MUST prevent `portable_only` diagnostics from reading/quoting them, report explicit excluded advisories,
        # and preserve ordinary full-workspace health validation!
        base_c3 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        mem_p = self.repo / "memory/MEMORY.md"
        orig_mem = mem_p.read_text(encoding="utf-8")
        lessons_p = self.repo / "skills/lessons.md"
        orig_lessons = lessons_p.read_text(encoding="utf-8")
        cfg_p = self.repo / bc.CONFIG_REL_PATH
        orig_cfg = cfg_p.read_text(encoding="utf-8")
        mem_p.write_text(orig_mem + "\n- [[memory/DENIED_MEM_TARGET_9933.md]]: secret summary\n", encoding="utf-8")
        lessons_p.write_text(
            orig_lessons + "\n### 2026-12-10 — DENIED_LESSON_HEADING_9933\n- **What happened:** Undisclosed.\n",
            encoding="utf-8",
        )
        cfg_obj = json.loads(orig_cfg)
        cfg_obj["checkpoint"]["deny_prefixes"].extend(["memory/MEMORY.md", "skills/lessons.md"])
        cfg_p.write_text(json.dumps(cfg_obj, indent=2) + "\n", encoding="utf-8")
        _git(self.repo, "add", "memory/MEMORY.md", "skills/lessons.md", bc.CONFIG_REL_PATH)
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit excluded memory/lessons deny test")
        try:
            snap_excl = bd.collect_dashboard_snapshot(self.repo)
            html_excl = bd.render_dashboard_html(snap_excl)
            self.assertNotIn("DENIED_MEM_TARGET_9933", html_excl)
            self.assertNotIn("DENIED_LESSON_HEADING_9933", html_excl)
            p_findings = snap_excl["portable_integrity"]["findings"]
            self.assertTrue(
                any(f["check"] == "memory_index_truth" and f["severity"] == "advisory" and "excluded" in f["message"].lower() for f in p_findings),
                msg=p_findings,
            )
            self.assertTrue(
                any(f["check"] == "lesson_promotion" and f["severity"] == "advisory" and "excluded" in f["message"].lower() for f in p_findings),
                msg=p_findings,
            )
            # Ordinary full-workspace health check MUST still validate both files and catch their blocking errors!
            rep_full_ord = bh.HealthAuditor(self.repo, mode="quick", release=False, portable_only=False).run()
            self.assertFalse(rep_full_ord["passed"])
            self.assertTrue(
                any(f["check"] == "memory_index_truth" and f["severity"] == "blocking" for f in rep_full_ord["findings"]),
                msg=rep_full_ord["findings"],
            )
            self.assertTrue(
                any(f["check"] == "lesson_promotion" and f["severity"] == "blocking" for f in rep_full_ord["findings"]),
                msg=rep_full_ord["findings"],
            )
        finally:
            _git(self.repo, "reset", "-q", "--hard", base_c3)

        # Correction 4: Promoting a lesson to `dashboard/index.html` (wikilink OR Markdown link) MUST be rejected
        # consistently across ordinary AND portable integrity validation both before and after generation,
        # yielding stable `current` freshness!
        base_c4 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        lessons_p.write_text(
            orig_lessons
            + "\n### 2026-12-10 — Self-referential dashboard promotion\n"
            + "- **Promoted to:** [[dashboard/index.html]] and [Dashboard](../dashboard/index.html)\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "skills/lessons.md")
        _git(self.repo, "commit", "-q", "-m", "chore(test): commit self-referential dashboard lesson")
        dash_p.unlink(missing_ok=True)
        try:
            rep_before_ord = bh.HealthAuditor(self.repo, mode="quick", release=False).run()
            self.assertFalse(rep_before_ord["passed"])
            before_msgs = [
                f["message"]
                for f in rep_before_ord["findings"]
                if f["check"] == "lesson_promotion" and f["severity"] == "blocking"
            ]
            self.assertEqual(len(before_msgs), 3, msg=rep_before_ord["findings"])
            self.assertEqual(sum(1 for m in before_msgs if "not a valid canonical lesson promotion target" in m), 2)
            gen_self = bd.generate_dashboard(self.repo)
            self.assertGreaterEqual(gen_self["overview"]["portable_blocking_findings"], 2)
            chk_self = bd.check_dashboard_freshness(self.repo)
            self.assertTrue(chk_self["ok"], msg=chk_self)
            self.assertEqual(chk_self["freshness_status"], "current")
            rep_after_ord = bh.HealthAuditor(self.repo, mode="quick", release=False).run()
            self.assertFalse(rep_after_ord["passed"])
            after_msgs = [
                f["message"]
                for f in rep_after_ord["findings"]
                if f["check"] == "lesson_promotion" and f["severity"] == "blocking"
            ]
            self.assertEqual(after_msgs, before_msgs)
        finally:
            _git(self.repo, "reset", "-q", "--hard", base_c4)

    def test_phase4b_final_hardening_guards(self) -> None:
        # Finding #1: `--git-root` staged candidate mode MUST be rejected on generate and --render-only!
        cand_dir = self.base / "non_git_candidate"
        shutil.copytree(self.repo, cand_dir, ignore=shutil.ignore_patterns(".git"))
        (cand_dir / "work/uncommitted_cand.md").write_text("# Candidate Uncommitted\n", encoding="utf-8")
        for extra_flags in ([], ["--render-only"]):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(self.repo / "_meta/brain-dashboard.py"),
                    "--root",
                    str(cand_dir),
                    "--git-root",
                    str(self.repo),
                    *extra_flags,
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1, msg=f"flags={extra_flags} out={proc.stdout}")
            self.assertIn("--check", proc.stdout + proc.stderr)

        # Finding #3: Symlink `.git` MUST fail closed; absent workspace.json on uninitialized starter stays valid!
        sym_repo = self.base / "sym_git_repo"
        shutil.copytree(self.repo, sym_repo, ignore=shutil.ignore_patterns(".git"))
        (sym_repo / ".git").symlink_to(self.repo / ".git")
        with self.assertRaises(bc.BrainError):
            bd.collect_dashboard_snapshot(sym_repo)
        self.assertEqual(bd.check_dashboard_freshness(sym_repo)["freshness_status"], "invalid_or_unverifiable")
        # Clean uninitialized starter (absent state/workspace.json) still renders cleanly.
        self.assertFalse((self.repo / bc.WORKSPACE_REL_PATH).exists())
        snap_clean = bd.collect_dashboard_snapshot(self.repo)
        self.assertEqual(snap_clean["workspace_status"], "uninitialized_starter")

if __name__ == "__main__":
    unittest.main()
