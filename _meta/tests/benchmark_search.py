#!/usr/bin/env python3
"""Deterministic synthetic retrieval benchmark for `_meta/brain-search.py`.

Evaluates SQLite FTS5 vs deterministic direct-file fallback across representative
synthetic Brain corpora (~100, ~1,000, ~5,000 Markdown files) inside disposable
temporary Git repositories. Measures end-to-end latency (including Git inventory,
full SHA-256 content freshness checks, POSIX locking, and scoring), accuracy,
false matches, database size, concurrency, and cold-vs-incremental equivalence.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
META_DIR = REPO_ROOT / "_meta"
if str(META_DIR) not in sys.path:
    sys.path.insert(0, str(META_DIR))

import brain_common as bc  # noqa: E402


def _load_search_module():
    spec = importlib.util.spec_from_file_location("brain_search_bench", META_DIR / "brain-search.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["brain_search_bench"] = mod
    spec.loader.exec_module(mod)
    return mod


bs = _load_search_module()


@dataclass(frozen=True)
class BenchmarkQuery:
    name: str
    category: str  # "exact_id" | "partial_id" | "natural_combo" | "ownership" | "negative"
    query: str
    expected_top1: str | None
    expected_any_top3: tuple[str, ...] = ()


# Fixed query set and ground-truth expectations defined prior to running benchmarks.
BENCHMARK_QUERIES: tuple[BenchmarkQuery, ...] = (
    # 6 Exact technical identifiers
    BenchmarkQuery("exact_ticket", "exact_id", "TICKET-482910", "work/projects/core-gateway-refresh.md", ("work/projects/core-gateway-refresh.md",)),
    BenchmarkQuery("exact_fqdn", "exact_id", "core-gw02.corp.invalid", "work/projects/core-gateway-refresh.md", ("work/projects/core-gateway-refresh.md",)),
    BenchmarkQuery("exact_ip_from_cidr", "exact_id", "203.0.113.42", "work/projects/core-gateway-refresh.md", ("work/projects/core-gateway-refresh.md",)),
    BenchmarkQuery("exact_underscore", "exact_id", "invoice_reconcile_v3", "work/projects/billing-pipeline.md", ("work/projects/billing-pipeline.md",)),
    BenchmarkQuery("exact_filepath", "exact_id", "work/projects/storage-tiering.md", "work/projects/storage-tiering.md", ("work/projects/storage-tiering.md",)),
    BenchmarkQuery("exact_version", "exact_id", "v4.12.7", "memory/system_postgres_ha.md", ("memory/system_postgres_ha.md",)),
    # 6 Partial technical identifiers
    BenchmarkQuery("partial_ticket_num", "partial_id", "482910", "work/projects/core-gateway-refresh.md", ("work/projects/core-gateway-refresh.md",)),
    BenchmarkQuery("partial_hostname", "partial_id", "core-gw02", "work/projects/core-gateway-refresh.md", ("work/projects/core-gateway-refresh.md",)),
    BenchmarkQuery("partial_host_suffix", "partial_id", "gw02", "work/projects/core-gateway-refresh.md", ("work/projects/core-gateway-refresh.md",)),
    BenchmarkQuery("partial_ip", "partial_id", "0.113.42", "work/projects/core-gateway-refresh.md", ("work/projects/core-gateway-refresh.md",)),
    BenchmarkQuery("partial_version", "partial_id", "4.12.7", "memory/system_postgres_ha.md", ("memory/system_postgres_ha.md",)),
    BenchmarkQuery("partial_filename", "partial_id", "storage-tiering.md", "work/projects/storage-tiering.md", ("work/projects/storage-tiering.md",)),
    # 5 Natural-language, acronyms & combined technical queries
    BenchmarkQuery("combo_ticket_nl", "natural_combo", "TICKET-482910 failover cutover", "work/projects/core-gateway-refresh.md", ("work/projects/core-gateway-refresh.md",)),
    BenchmarkQuery("nl_billing_cadence", "natural_combo", "monthly billing reconciliation cadence", "work/projects/billing-pipeline.md", ("work/projects/billing-pipeline.md",)),
    BenchmarkQuery("nl_replica_timeout", "natural_combo", "read-only database replica timeout", "memory/system_postgres_ha.md", ("memory/system_postgres_ha.md",)),
    BenchmarkQuery("acronym_sops_age", "natural_combo", "SOPS age encrypted vault", "memory/system_secrets_workflow.md", ("memory/system_secrets_workflow.md",)),
    BenchmarkQuery("quoted_canary_phrase", "natural_combo", '"canary rollout rollback criteria"', "skills/rituals/deploy-check.md", ("skills/rituals/deploy-check.md",)),
    # 3 Competing keyword / obsolete-vs-current ownership queries (active owner must surface in top-3)
    BenchmarkQuery("ownership_cadence", "ownership", "quarterly audit cadence billing", None, ("work/projects/billing-pipeline.md", "work/history/sessions/2025-03-11.md")),
    BenchmarkQuery("ownership_storage", "ownership", "cold archive retention policy storage", None, ("work/projects/storage-tiering.md", "work/history/sessions/2025-04-02.md")),
    BenchmarkQuery("ownership_failover", "ownership", "BGP timer failover gateway", None, ("work/projects/core-gateway-refresh.md", "work/history/sessions/2025-05-19.md")),
    # 5 Negative / excluded queries (must produce ZERO false matches)
    BenchmarkQuery("neg_missing_ticket", "negative", "TICKET-999888", None, ()),
    BenchmarkQuery("neg_missing_fqdn", "negative", "nonexistent-host99.corp.invalid", None, ()),
    BenchmarkQuery("neg_missing_ip", "negative", "192.0.2.254", None, ()),
    BenchmarkQuery("neg_missing_underscore", "negative", "zebra_quantum_flux_v9", None, ()),
    BenchmarkQuery("neg_excluded_secret", "negative", "secret_excluded_sentinel_999", None, ()),
)

DOMAIN_TOPICS = (
    ("networking", "routing", "BGP peering", "switch uplink", "MTU tuning", "VLAN trunk"),
    ("billing", "invoicing", "ledger export", "tax engine", "webhook retry", "settlement batch"),
    ("storage", "object-store", "lifecycle tier", "snapshot pruning", "checksum scrub", "cold bucket"),
    ("identity", "sso", "OIDC token", "RBAC policy", "certificate rotation", "directory sync"),
    ("database", "postgres", "connection pool", "vacuum freeze", "replica lag", "index bloat"),
    ("observability", "metrics", "alert routing", "trace sampling", "log retention", "SLO burn"),
    ("security", "hardening", "egress filter", "audit trail", "key envelope", "boundary probe"),
    ("frontend", "accessibility", "layout grid", "keyboard focus", "bundle budget", "offline cache"),
    ("personal", "household", "maintenance log", "appliance warranty", "seasonal checklist", "garden plan"),
    ("learning", "reading", "systems design", "distributed consensus", "query planner", "file locking"),
)


def _git(cwd: Path, *args: str) -> None:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Benchmark Runner",
            "GIT_AUTHOR_EMAIL": "bench@example.invalid",
            "GIT_COMMITTER_NAME": "Benchmark Runner",
            "GIT_COMMITTER_EMAIL": "bench@example.invalid",
        }
    )
    proc = subprocess.run(["git", "-C", str(cwd), *args], env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}")


def build_synthetic_corpus(root: Path, target_files: int) -> int:
    """Generate a realistic, varied Markdown corpus of approximately `target_files` searchable files."""
    root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / ".gitignore", root / ".gitignore")
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state/config.json").write_text(bc.canonical_json_dumps(bc.DEFAULT_CONFIG), encoding="utf-8")

    # Core anchor documents corresponding to ground-truth queries + realistic competing distractors.
    anchor_docs: dict[str, str] = {
        "AGENTS.md": "# Benchmark Brain Constitution\n\nSearch canonical owners before asserting state.\n",
        "work/AGENTS.md": "# Work Area\n\nActive work pointers.\n",
        "personal/AGENTS.md": "# Personal Area\n\nActive personal pointers.\n",
        "lab/AGENTS.md": "# Lab Area\n\nActive lab pointers.\n",
        "memory/MEMORY.md": (
            "# Permanent Memory Index\n\n"
            "- [[memory/system_postgres_ha.md]]: Postgres HA v4.12.7 read-only replica timeout notes.\n"
            "- [[memory/system_secrets_workflow.md]]: SOPS age encrypted vault references.\n"
        ),
        "work/projects/core-gateway-refresh.md": (
            "# Core Gateway Refresh\n\n"
            "- **Status:** active\n"
            "- **Updated:** 2026-12-08\n\n"
            "## Cutover Plan\n\n"
            "Ticket TICKET-482910 covers failover cutover on core-gw02.corp.invalid (203.0.113.42/24).\n"
            "Current BGP timer failover gateway setting is 3s/9s BFD.\n"
        ),
        "work/projects/billing-pipeline.md": (
            "# Billing Reconciliation Pipeline\n\n"
            "- **Status:** active\n"
            "- **Updated:** 2026-12-09\n\n"
            "## Current Schedule\n\n"
            "Service invoice_reconcile_v3 runs on a monthly billing reconciliation cadence.\n"
            "External quarterly audit cadence billing review was finalized in Q4.\n"
        ),
        "work/projects/storage-tiering.md": (
            "# Storage Tiering Policy\n\n"
            "- **Status:** active\n"
            "- **Updated:** 2026-12-06\n\n"
            "## Retention Rules\n\n"
            "Canonical spec in work/projects/storage-tiering.md sets cold archive retention policy storage to 365 days.\n"
        ),
        "memory/system_postgres_ha.md": (
            "# Memory: Postgres HA Cluster\n\n"
            "- **Observed:** 2026-12-04\n"
            "- **Source:** Production cluster runbook\n\n"
            "## Read-Only Replica Timeouts\n\n"
            "Upgraded primary and standbys to v4.12.7. Read-only database replica timeout occurs if\n"
            "`max_standby_streaming_delay` stays below 60s during batch analytics.\n"
        ),
        "memory/system_secrets_workflow.md": (
            "# Memory: SOPS Age Encrypted Vault\n\n"
            "- **Observed:** 2026-12-03\n\n"
            "## Key Hygiene\n\n"
            "Use SOPS age encrypted vault files outside the repository; track only non-secret references.\n"
        ),
        "skills/rituals/deploy-check.md": (
            "# Ritual: Deploy Check\n\n"
            "## Rollback Gates\n\n"
            "Document explicit canary rollout rollback criteria before promoting traffic past 10%.\n"
        ),
        "skills/lessons.md": (
            "# Lessons Flywheel\n\n"
            "## Lessons Log\n\n"
            "### 2026-12-01 — Distractor Separator Lesson\n"
            "- **What happened:** Hyphenated token 203-0-113-42 was mistaken for an IP address.\n"
            "- **Disposition:** ledger-only\n"
        ),
        # Obsolete historical logs with higher keyword density than current owners (ownership test).
        "work/history/sessions/2025-03-11.md": (
            "# Work Session History\n\n"
            "### 2025-03-11 — Superseded Audit Cadence Draft\n\n"
            "Quarterly audit cadence billing draft: quarterly audit cadence billing proposed semiannual reviews.\n"
            "Later superseded by work/projects/billing-pipeline.md.\n"
        ),
        "work/history/sessions/2025-04-02.md": (
            "# Work Session History\n\n"
            "### 2025-04-02 — Superseded Retention Draft\n\n"
            "Cold archive retention policy storage notes: cold archive retention policy storage originally 90 days.\n"
        ),
        "work/history/sessions/2025-05-19.md": (
            "# Work Session History\n\n"
            "### 2025-05-19 — Early Gateway Timer Brainstorm\n\n"
            "BGP timer failover gateway discussion: BGP timer failover gateway default 60s/180s before BFD.\n"
            "Also logged synthetic neighbor ticket TICKET-100001 and label 203-0-113-42 in lab.\n"
        ),
    }

    # Excluded sentinel files to verify zero leakage at scale.
    excluded_docs = {
        "secrets/leak.md": "# Secret\nsecret_excluded_sentinel_999\n",
        "_templates/sample.md": "# Template\nsecret_excluded_sentinel_999\n",
        "work/code/repo/README.md": "# Overlay\nsecret_excluded_sentinel_999\n",
    }

    for rel, content in {**anchor_docs, **excluded_docs}.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    # Generate varied realistic remaining documents up to `target_files`.
    remaining = max(0, target_files - len(anchor_docs))
    areas = ("work", "personal", "lab")
    for idx in range(remaining):
        domain, sub, kw1, kw2, kw3, kw4 = DOMAIN_TOPICS[idx % len(DOMAIN_TOPICS)]
        area = areas[idx % len(areas)]
        month = (idx % 12) + 1
        day = (idx % 28) + 1
        year = 2025 + (idx % 2)
        iso_dt = f"{year:04d}-{month:02d}-{day:02d}"
        ticket_num = 200000 + idx
        octet_c = (idx // 250) % 250 + 1
        octet_d = (idx % 250) + 1
        host_num = (idx % 90) + 10
        ver = f"v{(idx % 5) + 1}.{(idx % 20) + 1}.{idx % 10}"

        kind_bucket = idx % 5
        if kind_bucket == 0:
            rel = f"{area}/projects/{domain}-{sub}-{idx:04d}.md"
            status = "active" if idx % 3 != 0 else "closed"
            body = (
                f"# {domain.title()} {sub.title()} Initiative {idx:04d}\n\n"
                f"- **Status:** {status}\n"
                f"- **Updated:** {iso_dt}\n\n"
                f"## Architecture Summary\n\n"
                f"Project tracks TICKET-{ticket_num} on {domain}-node{host_num}.lab.invalid "
                f"(198.18.{octet_c}.{octet_d}/24) running {ver}.\n"
                f"Focuses on {kw1}, {kw2}, and {kw3} with repeatable {kw4} validation.\n\n"
                f"## Verification Notes\n\n"
                f"Reviewed {domain}_{sub}_cfg_{idx} parameters and confirmed deterministic rollback steps.\n"
            )
        elif kind_bucket == 1:
            rel = f"{area}/history/sessions/{iso_dt}-{idx:04d}.md"
            body = (
                f"# Session Log {iso_dt}\n\n"
                f"### {iso_dt} — {domain.title()} {kw1.title()} Review\n\n"
                f"- Checked {kw2} metrics on {domain}-node{host_num} during ticket TICKET-{ticket_num}.\n"
                f"- Compared {kw3} thresholds against prior {kw4} observations.\n"
                f"- Logged follow-up action for {domain}_{sub}_step_{idx}.\n"
            )
        elif kind_bucket == 2:
            rel = f"memory/{domain}_{sub}_{idx:04d}.md"
            body = (
                f"# Memory: {domain.title()} {sub.title()} Reference {idx:04d}\n\n"
                f"- **Observed:** {iso_dt}\n"
                f"- **Source:** Synthetic engineering note {idx:04d}\n\n"
                f"## Operational Facts\n\n"
                f"Standard procedure for {kw1} and {kw2} on release {ver}.\n"
                f"Avoids misconfigured {kw3} settings during {kw4} maintenance windows.\n"
            )
        elif kind_bucket == 3:
            rel = f"skills/rituals/{domain}-{idx:04d}.md"
            body = (
                f"# Ritual: {domain.title()} {kw1.title()} Check {idx:04d}\n\n"
                f"## Procedure\n\n"
                f"1. Inspect {kw2} health on {domain}-node{host_num}.\n"
                f"2. Validate {kw3} consistency and verify {kw4} baseline for {ver}.\n"
            )
        else:
            rel = f"{area}/notes/{domain}-note-{idx:04d}.md"
            body = (
                f"# {domain.title()} Design Note {idx:04d}\n\n"
                f"- **Updated:** {iso_dt}\n\n"
                f"## Tradeoffs\n\n"
                f"Evaluated {kw1} versus {kw2} under simulated load for service {domain}_{sub}_svc.\n"
                f"Observed {kw3} latency spikes when {kw4} queue depth exceeded 64.\n"
            )

        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")

    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", f"chore(bench): synthetic {target_files}-file corpus")
    return len(anchor_docs) + remaining

def _pct(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round((p / 100.0) * (len(sorted_vals) - 1)))))
    return sorted_vals[idx]


def evaluate_engine(root: Path, engine: str) -> dict[str, Any]:
    latencies_ms: list[float] = []
    exact_top1 = 0
    exact_total = 0
    partial_top1 = 0
    partial_top3 = 0
    partial_total = 0
    pos_top1 = 0
    pos_top3 = 0
    pos_total = 0
    ownership_top3 = 0
    ownership_total = 0
    false_matches = 0
    neg_total = 0
    query_details: list[dict[str, Any]] = []

    expected_engine_label = "sqlite-fts5" if engine == "fts5" else "direct-file"
    for bq in BENCHMARK_QUERIES:
        t0 = time.perf_counter()
        res = bs.perform_search(root, bq.query, engine=engine, limit=10)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert res["engine"] == expected_engine_label, (
            f"Benchmark query '{bq.name}' expected engine '{expected_engine_label}' but got '{res['engine']}' "
            f"(fallback_reason={res.get('fallback_reason')})"
        )
        latencies_ms.append(elapsed_ms)
        top_paths = [r["path"] for r in res["results"]]
        top1 = top_paths[0] if top_paths else None
        top3 = top_paths[:3]
        if bq.category == "negative":
            neg_total += 1
            if top_paths:
                false_matches += len(top_paths)
        elif bq.category == "ownership":
            ownership_total += 1
            if bq.expected_any_top3 and bq.expected_any_top3[0] in top3:
                ownership_top3 += 1
        else:
            pos_total += 1
            hit1 = top1 == bq.expected_top1
            hit3 = bq.expected_top1 in top3 if bq.expected_top1 else False
            if hit1:
                pos_top1 += 1
            if hit3:
                pos_top3 += 1
            if bq.category == "exact_id":
                exact_total += 1
                if hit1:
                    exact_top1 += 1
            elif bq.category == "partial_id":
                partial_total += 1
                if hit1:
                    partial_top1 += 1
                if hit3:
                    partial_top3 += 1

        query_details.append(
            {
                "name": bq.name,
                "category": bq.category,
                "ms": round(elapsed_ms, 2),
                "top1": top1,
                "top3": top3,
                "count": len(top_paths),
            }
        )

    s_lat = sorted(latencies_ms)
    return {
        "engine": engine,
        "queries": len(BENCHMARK_QUERIES),
        "positive_top1_acc": f"{pos_top1}/{pos_total} ({(100.0 * pos_top1 / max(1, pos_total)):.1f}%)",
        "positive_top3_acc": f"{pos_top3}/{pos_total} ({(100.0 * pos_top3 / max(1, pos_total)):.1f}%)",
        "exact_id_top1_acc": f"{exact_top1}/{exact_total} ({(100.0 * exact_top1 / max(1, exact_total)):.1f}%)",
        "partial_id_top1_acc": f"{partial_top1}/{partial_total} ({(100.0 * partial_top1 / max(1, partial_total)):.1f}%)",
        "partial_id_top3_acc": f"{partial_top3}/{partial_total} ({(100.0 * partial_top3 / max(1, partial_total)):.1f}%)",
        "ownership_active_in_top3": f"{ownership_top3}/{ownership_total}",
        "negative_false_matches": false_matches,
        "negative_queries": neg_total,
        "latency_ms": {
            "min": round(s_lat[0], 2),
            "median_p50": round(statistics.median(s_lat), 2),
            "p95": round(_pct(s_lat, 95.0), 2),
            "max": round(s_lat[-1], 2),
        },
        "details": query_details,
    }


def benchmark_corpus_size(target_files: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / f"corpus_{target_files}"
        actual_files = build_synthetic_corpus(root, target_files)

        # Allow newly created synthetic files to clear the 2.0s POSIX racy-stat window so
        # steady-state warm queries represent realistic untouched Brain corpora.
        time.sleep(2.1)

        # 1. Cold build (end-to-end search triggering initial SQLite FTS5 build).
        t0 = time.perf_counter()
        cold_res = bs.perform_search(root, "TICKET-482910", engine="fts5")
        cold_build_ms = (time.perf_counter() - t0) * 1000.0
        db_bytes = (root / bs.DB_REL_PATH).stat().st_size

        # 2. Warm queries (end-to-end: Git inventory + stat/ctime/racy freshness + lock + FTS5 + rerank).
        fts_eval = evaluate_engine(root, "fts5")

        # 2b. Direct-file fallback evaluation on the EXACT SAME pre-edit corpus snapshot & query set.
        direct_eval = evaluate_engine(root, "direct")

        # 2c. Full-hash forced verification warm query (`--verify-hashes`) latency for transparent comparison.
        t_vh = time.perf_counter()
        bs.perform_search(root, "TICKET-482910", engine="fts5", verify_hashes=True)
        verify_hashes_ms = (time.perf_counter() - t_vh) * 1000.0

        # 3. Incremental refresh latency (modify 1 file, run full search end-to-end).
        edit_file = root / "work/projects/core-gateway-refresh.md"
        edit_file.write_text(
            edit_file.read_text(encoding="utf-8") + "\n## Incremental Marker\n\nVerified marker INC_DELTA_42.\n",
            encoding="utf-8",
        )
        t_inc = time.perf_counter()
        inc_res = bs.perform_search(root, "INC_DELTA_42", engine="fts5")
        inc_refresh_ms = (time.perf_counter() - t_inc) * 1000.0
        assert inc_res["index"]["action"] == "incremental_refresh"
        assert inc_res["results"] and inc_res["results"][0]["path"] == "work/projects/core-gateway-refresh.md"

        # 4. Cold vs incremental equivalence across all 25 queries.
        inc_orders = {
            bq.name: [(r["path"], r["ordinal"], r["start_line"]) for r in bs.perform_search(root, bq.query, engine="fts5")["results"]]
            for bq in BENCHMARK_QUERIES
        }
        bs.perform_search(root, "TICKET-482910", engine="fts5", rebuild=True)
        cold_orders = {
            bq.name: [(r["path"], r["ordinal"], r["start_line"]) for r in bs.perform_search(root, bq.query, engine="fts5")["results"]]
            for bq in BENCHMARK_QUERIES
        }
        equiv_matches = sum(1 for bq in BENCHMARK_QUERIES if inc_orders[bq.name] == cold_orders[bq.name])

        # 5. Concurrent 4-process warm search latency & consistency.
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        cmd = [sys.executable, "-B", str(META_DIR / "brain-search.py"), "--root", str(root), "--json", "TICKET-482910"]
        t_conc = time.perf_counter()
        procs = [subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)]
        conc_ok = 0
        conc_orders = []
        for p in procs:
            out, _ = p.communicate(timeout=30)
            if p.returncode == 0:
                d = json.loads(out)
                if d["engine"] == "sqlite-fts5" and d["results"] and d["results"][0]["path"] == "work/projects/core-gateway-refresh.md":
                    conc_ok += 1
                    conc_orders.append([(r["path"], r["ordinal"], r["start_line"]) for r in d["results"]])
        conc_wall_ms = (time.perf_counter() - t_conc) * 1000.0
        conc_consistent = conc_ok == 4 and all(o == conc_orders[0] for o in conc_orders)
        return {
            "target_files": target_files,
            "actual_searchable_files": actual_files,
            "cold_build_ms": round(cold_build_ms, 2),
            "cold_build_action": cold_res["index"]["action"],
            "db_bytes": db_bytes,
            "db_mib": round(db_bytes / (1024 * 1024), 3),
            "warm_verify_all_hashes_ms": round(verify_hashes_ms, 2),
            "incremental_1file_ms": round(inc_refresh_ms, 2),
            "cold_vs_incremental_equivalence": f"{equiv_matches}/{len(BENCHMARK_QUERIES)}",
            "concurrent_4proc_ok": conc_ok,
            "concurrent_4proc_consistent": conc_consistent,
            "concurrent_4proc_wall_ms": round(conc_wall_ms, 2),
            "sqlite_fts5": {k: v for k, v in fts_eval.items() if k != "details"},
            "direct_fallback": {k: v for k, v in direct_eval.items() if k != "details"},
            "sqlite_misses": [
                d for d in fts_eval["details"]
                if d["category"] in ("exact_id", "partial_id", "natural_combo")
                and d["top1"] != next(q.expected_top1 for q in BENCHMARK_QUERIES if q.name == d["name"])
            ],
            "direct_misses": [
                d for d in direct_eval["details"]
                if d["category"] in ("exact_id", "partial_id", "natural_combo")
                and d["top1"] != next(q.expected_top1 for q in BENCHMARK_QUERIES if q.name == d["name"])
            ],
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run SecondBrain Phase 3B synthetic retrieval benchmarks")
    parser.add_argument("--sizes", default="100,1000,5000", help="Comma-separated corpus sizes (default: 100,1000,5000)")
    args = parser.parse_args(argv)
    sizes = [int(s.strip()) for s in args.sizes.split(",") if s.strip()]

    report = {
        "environment": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "fts5_available": bs.probe_fts5_available(),
            "query_count": len(BENCHMARK_QUERIES),
        },
        "benchmarks": [benchmark_corpus_size(sz) for sz in sizes],
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
