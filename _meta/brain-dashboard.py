#!/usr/bin/env python3
"""SecondBrain Deterministic Offline Checkpoint Dashboard Generator.

Clean-room Python 3.11+ stdlib implementation generating one self-contained,
script-free static HTML snapshot (`dashboard/index.html`) with embedded CSS,
responsive layout, zero external assets, zero network requests, and zero
machine-local disclosures.

Documented Input Scope (INPUT_SCOPE_VERSION = "2" — Committed Git HEAD Only):
- Renderer identity (`RENDERER_VERSION`, `INPUT_SCOPE_VERSION`, committed `_meta/brain-dashboard.py` digest)
- Committed portable settings (`HEAD:state/config.json`; fail-closed if missing or invalid) and optional
  committed workspace identity (`HEAD:state/workspace.json`)
- Committed templates (`HEAD:_templates/**`, hashed into freshness digest, excluded from owner knowledge counts)
- Committed canonical files in Git `HEAD`, explicitly excluding `dashboard/index.html` itself,
  `_meta/tests/`, sensitive/denied paths (`checkpoint.deny_prefixes`), gitlinks, and escaping symlinks
- Uncommitted worktree modifications and untracked files are NEVER read or disclosed
- Committed portable session review receipts (`HEAD:state/session-reviews/*.json`) and pending
  observations (`HEAD:state/session-observations/*.json`) filtered by `checkpoint.deny_prefixes`
- Portable workspace integrity findings computed exclusively on the committed Git `HEAD` tree
"""

from __future__ import annotations

import argparse
import hashlib
import html
import html.parser
import importlib.util
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any, Sequence

sys.dont_write_bytecode = True
_META_DIR = Path(__file__).resolve().parent
if str(_META_DIR) not in sys.path:
    sys.path.insert(0, str(_META_DIR))

import brain_common as bc  # noqa: E402

RENDERER_VERSION = "1.1.0"
INPUT_SCOPE_VERSION = "2"
DASHBOARD_REL_PATH = bc.DASHBOARD_REL_PATH

PROJECT_STATUS_RE = re.compile(
    r"^\s*(?:-\s*)?(?:\*\*)?status(?:\*\*)?\s*:\s*(?:\*\*)?(.+?)(?:\*\*)?\s*$",
    re.IGNORECASE,
)
PROJECT_UPDATED_RE = re.compile(
    r"^\s*(?:-\s*)?(?:\*\*)?updated(?:\*\*)?\s*:\s*(?:\*\*)?(.+?)(?:\*\*)?\s*$",
    re.IGNORECASE,
)
HEADING_H1_RE = re.compile(r"^\s*#\s+(.+?)\s*$")
SESSION_ENTRY_HEADING_RE = re.compile(r"^\s*#{2,3}\s+(\d{4}-\d{2}-\d{2})(?:\s*(?:—|–|-|:)\s*(.*))?$")
DATE_FILENAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")
LESSON_HEADING_RE = re.compile(r"^\s*###\s+(\d{4}-\d{2}-\d{2})\s+(?:—|–|-)\s+(.+?)\s*$")
PROMOTED_RE = re.compile(r"^\s*-\s*\*\*Promoted to:\*\*\s*(.+)$")
DISPOSITION_RE = re.compile(r"^\s*-\s*\*\*Disposition:\*\*\s*`?ledger-only`?\b", re.IGNORECASE)
WHAT_HAPPENED_RE = re.compile(r"^\s*-\s*\*\*What happened:\*\*\s*(.+)$", re.IGNORECASE)
WIKILINK_RE = re.compile(r"\[\[([^\[\]\n]+)\]\]")
MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\n]+)\)")

ACTIVE_STATUS_VALUES = frozenset({"active", "in progress", "in-progress", "open", "ongoing", "blocked"})
CLOSED_STATUS_VALUES = frozenset({"closed", "done", "completed", "complete", "archived", "cancelled", "canceled"})

_LOADED_SIBLINGS: dict[str, Any] = {}


def _load_sibling_module(name: str, filename: str) -> Any:
    cached = _LOADED_SIBLINGS.get(name)
    if cached is not None:
        return cached
    script = _META_DIR / filename
    spec = importlib.util.spec_from_file_location(name, script)
    if spec is None or spec.loader is None:
        raise bc.BrainError(f"Cannot load sibling tool _meta/{filename}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(name, None)
    _LOADED_SIBLINGS[name] = mod
    return mod


def _read_regular_bytes(root_real: Path, rel_posix: str) -> bytes | None:
    try:
        fd, _ = bc.open_regular_within_root(root_real, rel_posix)
    except (bc.PathSafetyError, OSError):
        return None
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _read_regular_text(root_real: Path, rel_posix: str) -> str | None:
    raw = _read_regular_bytes(root_real, rel_posix)
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _normalize_status_token(raw: str) -> str:
    cleaned = raw.strip().strip("`*_").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.lower()


def _safe_rel_href(rel_target: str, output_rel: str, allowed_files: set[str], extra_deny: tuple[str, ...]) -> str | None:
    try:
        norm = bc.normalize_rel_posix(rel_target, strip_whitespace=False, normalize_separators=False)
    except bc.PathSafetyError:
        return None
    if norm not in allowed_files or bc.is_sensitive_path(norm, extra_deny):
        return None
    out_parent = posixpath.dirname(output_rel)
    rel_from_out = posixpath.relpath(norm, out_parent or ".")
    if rel_from_out.startswith("/") or "\x00" in rel_from_out:
        return None
    encoded_parts = [seg if seg in (".", "..") else urllib.parse.quote(seg, safe="") for seg in rel_from_out.split("/")]
    return "/".join(encoded_parts)


def _resolve_doc_target(source_rel: str, raw_target: str, *, is_wiki: bool, allowed_files: set[str]) -> str | None:
    if is_wiki:
        cleaned = raw_target.split("|", 1)[0].split("#", 1)[0].strip()
        if not cleaned or "\x00" in cleaned:
            return None
        try:
            norm = bc.normalize_rel_posix(cleaned, strip_whitespace=True)
        except bc.PathSafetyError:
            return None
        if norm in allowed_files:
            return norm
        if not Path(norm).suffix and f"{norm}.md" in allowed_files:
            return f"{norm}.md"
        return None

    stripped = raw_target.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith("<") and ">" in stripped:
        target = stripped[1 : stripped.index(">")].strip()
    else:
        target = stripped.split()[0]
    low = target.lower()
    if any(low.startswith(scheme) for scheme in ("http://", "https://", "mailto:", "javascript:", "data:", "file:")):
        return None
    target_no_frag = urllib.parse.unquote(target.split("#", 1)[0].split("?", 1)[0])
    if not target_no_frag or "\x00" in target_no_frag or target_no_frag.startswith("/"):
        return None
    src_dir = posixpath.dirname(source_rel)
    joined = posixpath.normpath(posixpath.join(src_dir, target_no_frag))
    if joined == "." or joined.startswith("..") or joined.startswith("/"):
        return None
    try:
        norm = bc.normalize_rel_posix(joined, strip_whitespace=False, normalize_separators=False)
    except bc.PathSafetyError:
        return None
    return norm if norm in allowed_files else None


def _parse_projects(root_real: Path, files: list[str], areas: list[str]) -> list[dict[str, Any]]:
    area_set = set(areas)
    projects: list[dict[str, Any]] = []
    for rel in files:
        parts = rel.split("/")
        if len(parts) < 3 or parts[0] not in area_set or parts[1] != "projects":
            continue
        if not rel.endswith(".md") or parts[-1] in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
            continue
        text = _read_regular_text(root_real, rel)
        if text is None:
            continue
        title = Path(rel).stem
        updated = ""
        raw_statuses: list[str] = []
        buckets: set[str] = set()
        for _, line in bc.iter_non_fenced_lines(text):
            if title == Path(rel).stem:
                hm = HEADING_H1_RE.match(line)
                if hm:
                    title = hm.group(1).strip()
            sm = PROJECT_STATUS_RE.match(line)
            if sm:
                raw_val = sm.group(1).strip().strip("`*_").strip()
                raw_statuses.append(raw_val)
                tok = _normalize_status_token(raw_val)
                if tok in ACTIVE_STATUS_VALUES:
                    buckets.add("active")
                elif tok in CLOSED_STATUS_VALUES:
                    buckets.add("closed")
                else:
                    buckets.add("unclassified")
            if not updated:
                um = PROJECT_UPDATED_RE.match(line)
                if um:
                    cand_upd = um.group(1).strip().strip("`*_").strip()
                    if cand_upd and cand_upd.upper() != "YYYY-MM-DD":
                        updated = cand_upd
        if not raw_statuses:
            category = "unclassified"
            status_label = "missing"
        elif len(buckets) == 1:
            category = next(iter(buckets))
            status_label = raw_statuses[0] or "missing"
        else:
            category = "unclassified"
            status_label = "ambiguous (" + " / ".join(raw_statuses[:3]) + ")"
        projects.append(
            {
                "area": parts[0],
                "path": rel,
                "title": title,
                "category": category,
                "status_label": status_label,
                "updated": updated,
            }
        )
    order_rank = {"active": 0, "unclassified": 1, "closed": 2}
    projects.sort(key=lambda p: (order_rank.get(p["category"], 9), p["area"], p["path"]))
    return projects


def _parse_session_history(root_real: Path, files: list[str], areas: list[str]) -> list[dict[str, Any]]:
    area_set = set(areas)
    events: list[dict[str, Any]] = []
    for rel in files:
        parts = rel.split("/")
        if len(parts) < 4 or parts[0] not in area_set or parts[1] != "history" or parts[2] != "sessions":
            continue
        if not rel.endswith(".md"):
            continue
        text = _read_regular_text(root_real, rel)
        if text is None:
            continue
        file_date_m = DATE_FILENAME_RE.match(parts[-1])
        file_date = file_date_m.group(1) if file_date_m else ""
        file_events: list[dict[str, Any]] = []
        current: dict[str, Any] | None = None
        for line_no, line in bc.iter_non_fenced_lines(text):
            hm = SESSION_ENTRY_HEADING_RE.match(line)
            if hm:
                if current is not None:
                    file_events.append(current)
                entry_date = hm.group(1)
                topic = (hm.group(2) or "").strip() or Path(rel).stem
                current = {
                    "date": entry_date,
                    "area": parts[0],
                    "path": rel,
                    "line": line_no,
                    "topic": topic,
                    "summary": "",
                }
                continue
            if current is not None and not current["summary"]:
                stripped = line.strip()
                if stripped and not stripped.startswith("#") and stripped != "---":
                    summary = re.sub(r"^[-*]\s+", "", stripped)
                    current["summary"] = summary[:180]
        if current is not None:
            file_events.append(current)
        if not file_events and file_date:
            first_line = ""
            for _, line in bc.iter_non_fenced_lines(text):
                stripped = line.strip()
                if stripped and not stripped.startswith("#") and stripped != "---":
                    first_line = re.sub(r"^[-*]\s+", "", stripped)[:180]
                    break
            if first_line:
                file_events.append(
                    {
                        "date": file_date,
                        "area": parts[0],
                        "path": rel,
                        "line": 1,
                        "topic": Path(rel).stem,
                        "summary": first_line,
                    }
                )
        events.extend(file_events)
    events.sort(key=lambda e: (e["date"], e["area"], e["path"], e["line"]))
    events.sort(key=lambda e: e["date"], reverse=True)
    return events


def _parse_memory_cards(root_real: Path, allowed_files: set[str]) -> dict[str, Any]:
    index_rel = "memory/MEMORY.md"
    text = _read_regular_text(root_real, index_rel) if index_rel in allowed_files else None
    indexed: list[dict[str, Any]] = []
    seen_targets: set[str] = set()
    if text is not None:
        for line_no, line in bc.iter_non_fenced_lines(text):
            clean = bc.strip_inline_code(line)
            targets_found: list[tuple[str, str | None]] = []
            for m in WIKILINK_RE.finditer(clean):
                raw = m.group(1)
                base = raw.split("|", 1)[0].split("#", 1)[0].strip()
                resolved = _resolve_doc_target(index_rel, raw, is_wiki=True, allowed_files=allowed_files)
                if resolved and resolved.startswith("memory/") and resolved != index_rel:
                    targets_found.append((resolved, resolved))
                elif base.startswith("memory/") and base != index_rel:
                    targets_found.append((base, None))
            for m in MD_LINK_RE.finditer(clean):
                raw = m.group(1)
                resolved = _resolve_doc_target(index_rel, raw, is_wiki=False, allowed_files=allowed_files)
                if resolved and resolved.startswith("memory/") and resolved != index_rel:
                    targets_found.append((resolved, resolved))
            if not targets_found:
                continue
            desc = ""
            if "]: " in line:
                desc = line.split("]: ", 1)[1].strip()
            elif "): " in line:
                desc = line.split("): ", 1)[1].strip()
            elif " - " in line:
                desc = line.split(" - ", 1)[1].strip()
            for display_path, valid_path in targets_found:
                if display_path in seen_targets:
                    continue
                seen_targets.add(display_path)
                indexed.append(
                    {
                        "path": display_path,
                        "exists": valid_path is not None,
                        "summary": desc[:200],
                        "line": line_no,
                    }
                )
    indexed.sort(key=lambda c: c["path"])
    actual_cards = sorted(
        rel for rel in allowed_files if rel.startswith("memory/") and rel.endswith(".md") and rel != index_rel
    )
    orphans = [rel for rel in actual_cards if rel not in seen_targets]
    return {"indexed": indexed, "orphans": orphans}


def _parse_lessons(root_real: Path, allowed_files: set[str]) -> list[dict[str, Any]]:
    lessons_rel = "skills/lessons.md"
    if lessons_rel not in allowed_files:
        return []
    text = _read_regular_text(root_real, lessons_rel)
    if text is None:
        return []
    lessons: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line_no, line in bc.iter_non_fenced_lines(text):
        hm = LESSON_HEADING_RE.match(line)
        if hm:
            if current is not None:
                lessons.append(current)
            current = {
                "date": hm.group(1),
                "title": hm.group(2).strip(),
                "line": line_no,
                "disposition": "missing",
                "promoted_targets": [],
                "summary": "",
            }
            continue
        if current is None:
            continue
        if not current["summary"]:
            wm = WHAT_HAPPENED_RE.match(line)
            if wm:
                current["summary"] = wm.group(1).strip()[:200]
        if DISPOSITION_RE.match(line):
            current["disposition"] = "ledger-only"
            continue
        pm = PROMOTED_RE.match(line)
        if pm:
            rhs = bc.strip_inline_code(pm.group(1))
            resolved_targets: list[str] = []
            for raw in WIKILINK_RE.findall(rhs):
                t = _resolve_doc_target(lessons_rel, raw, is_wiki=True, allowed_files=allowed_files)
                if t and t not in resolved_targets:
                    resolved_targets.append(t)
            for raw in MD_LINK_RE.findall(rhs):
                t = _resolve_doc_target(lessons_rel, raw, is_wiki=False, allowed_files=allowed_files)
                if t and t not in resolved_targets:
                    resolved_targets.append(t)
            if resolved_targets:
                current["disposition"] = "promoted"
                for t in resolved_targets:
                    if t not in current["promoted_targets"]:
                        current["promoted_targets"].append(t)
            elif current["disposition"] == "missing":
                current["disposition"] = "invalid_promotion"
    if current is not None:
        lessons.append(current)
    return lessons


def _read_eligible_worktree_state_jsons(
    root_real: Path,
    rel_dir: str,
    inv_files: set[str],
    extra_deny: tuple[str, ...],
) -> dict[str, bytes]:
    """Read ONLY eligible, non-ignored, non-sensitive direct-child `.json` files under `rel_dir`."""
    prefix_dir = rel_dir.rstrip("/") + "/"
    out: dict[str, bytes] = {}
    for rel in sorted(inv_files):
        if not rel.startswith(prefix_dir):
            continue
        rel_under = rel[len(prefix_dir) :]
        if "/" in rel_under or rel_under == ".gitkeep" or not rel_under.endswith(".json"):
            continue
        if bc.is_sensitive_path(rel, extra_deny):
            continue
        raw = _read_regular_bytes(root_real, rel)
        if raw is not None:
            out[rel] = raw
    return out


def _collect_portable_session_reviews(
    root_real: Path,
    ws_id: str | None,
    *,
    ws_errs: list[str] | tuple[str, ...] = (),
    inv_files: set[str],
    extra_deny: tuple[str, ...],
    git_root: Path | None = None,
    ref: str = "HEAD",
) -> dict[str, Any]:
    """Evaluate committed portable receipts and observations strictly from pinned Git `ref` (never transcripts)."""
    sl = _load_sibling_module("_sb_dash_session_ledger", "session-ledger.py")
    git_base = git_root.resolve(strict=True) if git_root is not None else root_real
    is_git_repo = os.path.lexists(git_base / ".git") and not os.path.islink(git_base / ".git")
    has_head = is_git_repo and sl._git_has_head(git_base)
    is_shallow = is_git_repo and sl._git_is_shallow(git_base)
    repo_obj_fmt: str | None = None
    if is_git_repo:
        repo_obj_fmt, _ = bc.git_object_format(git_base)

    # Validate committed `state/workspace.json` in the SAME pinned Git commit tree!
    ref_ws_id: str | None = None
    ref_ws_present = False
    workspace_conflicts: list[str] = list(ws_errs)
    if is_git_repo and has_head:
        ls_ws = bc.git_run(git_base, ["ls-tree", "-z", ref, "--", bc.WORKSPACE_REL_PATH], read_only=True)
        if ls_ws.returncode != 0:
            workspace_conflicts.append(f"Cannot inspect committed {bc.WORKSPACE_REL_PATH} in {ref}")
        elif ls_ws.stdout.strip():
            ref_ws_present = True
            entry = ls_ws.stdout.split(b"\x00", 1)[0]
            meta = entry.split(b"\t", 1)[0].decode("utf-8", errors="replace").split()
            if len(meta) < 3 or meta[1] != "blob" or meta[0] not in ("100644", "100755"):
                workspace_conflicts.append(f"Committed {bc.WORKSPACE_REL_PATH} in {ref} must be a regular file blob")
            else:
                cat_ws = bc.git_run(git_base, ["cat-file", "blob", meta[2]], read_only=True)
                if cat_ws.returncode != 0:
                    workspace_conflicts.append(f"Cannot read committed {bc.WORKSPACE_REL_PATH} blob in {ref}")
                else:
                    try:
                        ws_payload = json.loads(cat_ws.stdout.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        workspace_conflicts.append(f"Committed {bc.WORKSPACE_REL_PATH} in {ref} is invalid JSON: {exc}")
                    else:
                        parsed_ref_ws_id, ref_ws_errs = bc.validate_workspace(ws_payload)
                        if ref_ws_errs or parsed_ref_ws_id is None:
                            workspace_conflicts.extend(
                                f"Committed {bc.WORKSPACE_REL_PATH} in {ref}: {e}"
                                for e in (ref_ws_errs or ["missing workspace_id"])
                            )
                        else:
                            ref_ws_id = parsed_ref_ws_id

    if ref_ws_id is not None and ws_id is not None and ref_ws_id != ws_id:
        workspace_conflicts.append(
            f"Workspace identity conflict: candidate {bc.WORKSPACE_REL_PATH} ({ws_id}) != committed {ref} ({ref_ws_id})"
        )

    raw_committed_rec_blobs, rec_tree_errs = (
        sl._read_git_tree_json_records(git_base, bc.SESSION_REVIEWS_REL_DIR, ref=ref)
        if has_head
        else ({}, [])
    )
    raw_committed_obs_blobs, obs_tree_errs = (
        sl._read_git_tree_json_records(git_base, bc.SESSION_OBSERVATIONS_REL_DIR, ref=ref)
        if has_head
        else ({}, [])
    )
    committed_rec_blobs = {
        rel: raw for rel, raw in raw_committed_rec_blobs.items() if not bc.is_sensitive_path(rel, extra_deny)
    }
    committed_obs_blobs = {
        rel: raw for rel, raw in raw_committed_obs_blobs.items() if not bc.is_sensitive_path(rel, extra_deny)
    }

    committed_ws_valid_for_ref = (
        (not (is_git_repo and has_head))
        or (ref_ws_id is not None and not ws_errs and (ws_id is None or ws_id == ref_ws_id))
    )
    if (is_git_repo and has_head) and (committed_rec_blobs or committed_obs_blobs) and not ref_ws_present:
        workspace_conflicts.append(
            f"Committed portable session records exist at {ref} while {bc.WORKSPACE_REL_PATH} is absent from {ref}; "
            "workspace identity is inconsistent"
        )
    # Committed-only dashboard scope: never inspect worktree/staged uncommitted receipts or observations.
    uncommitted_receipts: list[str] = []
    uncommitted_observations: list[str] = []
    committed_receipts: list[Any] = []
    committed_observations: list[Any] = []
    invalid_records: list[dict[str, Any]] = []
    seen_record_ws_ids: set[str] = set()
    expected_committed_ws = ref_ws_id if (is_git_repo and has_head) else ws_id

    for rel, raw in sorted(committed_rec_blobs.items()):
        if not committed_ws_valid_for_ref:
            invalid_records.append(
                {"path": rel, "kind": "receipt", "errors": ["Committed workspace identity in HEAD is missing or invalid"]}
            )
            continue
        rec, errs = sl._parse_receipt_model(raw, rel, "committed", expected_committed_ws)
        if errs or rec is None:
            invalid_records.append({"path": rel, "kind": "receipt", "errors": errs})
            if any("conflicts with workspace" in e for e in errs):
                workspace_conflicts.extend(errs)
        else:
            seen_record_ws_ids.add(rec.workspace_id)
            committed_receipts.append(rec)

    for rel, raw in sorted(committed_obs_blobs.items()):
        if not committed_ws_valid_for_ref:
            invalid_records.append(
                {"path": rel, "kind": "observation", "errors": ["Committed workspace identity in HEAD is missing or invalid"]}
            )
            continue
        obs, errs = sl._parse_observation_model(raw, rel, "committed", expected_committed_ws)
        if errs or obs is None:
            invalid_records.append({"path": rel, "kind": "observation", "errors": errs})
            if any("conflicts with workspace" in e for e in errs):
                workspace_conflicts.extend(errs)
        else:
            seen_record_ws_ids.add(obs.workspace_id)
            committed_observations.append(obs)

    if len(seen_record_ws_ids) > 1:
        workspace_conflicts.append(
            f"Multiple conflicting workspace_ids found across portable session records: {sorted(seen_record_ws_ids)}"
        )

    trusted_receipts = [] if workspace_conflicts else committed_receipts
    chains = sl._compute_receipt_chains(
        git_base,
        trusted_receipts,
        repo_obj_format=repo_obj_fmt,
        is_shallow=is_shallow,
        ref=ref,
    )
    obs_by_session: dict[str, list[Any]] = {}
    for obs in committed_observations:
        skey = f"{obs.source_namespace}:{obs.session_id}"
        obs_by_session.setdefault(skey, []).append(obs)

    all_keys = sorted(set(chains.keys()) | set(obs_by_session.keys()))
    sessions: list[dict[str, Any]] = []
    counts = {
        "verified_evidence": 0,
        "unresolved_observations": 0,
        "conflicts": 0,
        "unverified_history": 0,
    }

    for skey in all_keys:
        ns, sid = skey.split(":", 1)
        chain = chains.get(skey)
        sess_obs = obs_by_session.get(skey, [])
        eff_b = chain.effective_boundary if chain is not None else None
        has_conflict = bool(chain and chain.has_conflict)
        conflict_reasons = list(chain.conflict_reasons) if chain else []
        unverified_map = dict(chain.unverified_receipts) if chain else {}
        verified_count = len(chain.verified_receipts) if chain else 0

        resolved_obs_count = 0
        unresolved_obs: list[dict[str, Any]] = []
        for obs in sess_obs:
            ob = obs.observed_boundary
            covered = bool(chain is not None and not chain.has_conflict and eff_b is not None and ob in chain.all_boundaries)
            if covered:
                resolved_obs_count += 1
            else:
                unresolved_obs.append(
                    {
                        "digest": obs.digest[:12],
                        "byte_offset": ob.byte_offset,
                        "prefix_sha256_short": ob.prefix_sha256[:12],
                    }
                )

        if has_conflict:
            status = "conflicting_review_evidence"
            counts["conflicts"] += 1
        elif unverified_map and eff_b is None:
            status = "unverified_persistence_history"
            counts["unverified_history"] += 1
        elif unresolved_obs:
            status = "known_pending_source_unavailable"
            counts["unresolved_observations"] += 1
        elif eff_b is not None:
            status = "reviewed_boundary_source_unavailable"
            counts["verified_evidence"] += 1
        else:
            status = "unverified_persistence_history"
            counts["unverified_history"] += 1

        eff_kc_short = ""
        eff_outcome = ""
        if chain is not None and chain.effective_tip_digest and chain.effective_tip_digest in chain.verified_receipts:
            tip_rec = chain.verified_receipts[chain.effective_tip_digest]
            eff_kc_short = tip_rec.knowledge_commit[:12]
            eff_outcome = tip_rec.review_outcome

        sessions.append(
            {
                "source_namespace": ns,
                "session_id": sid,
                "status": status,
                "verified_receipt_count": verified_count,
                "unverified_receipt_count": len(unverified_map),
                "unverified_reasons": sorted(set(unverified_map.values())),
                "conflict_reasons": sorted(set(conflict_reasons)),
                "effective_byte_offset": eff_b.byte_offset if eff_b is not None else None,
                "effective_prefix_short": eff_b.prefix_sha256[:12] if eff_b is not None else "",
                "effective_knowledge_commit_short": eff_kc_short,
                "effective_outcome": eff_outcome,
                "resolved_observation_count": resolved_obs_count,
                "unresolved_observations": sorted(
                    unresolved_obs, key=lambda o: (o["byte_offset"], o["digest"])
                ),
            }
        )

    return {
        "is_git_repo": is_git_repo,
        "has_head": has_head,
        "is_shallow": is_shallow,
        "committed_receipt_hashes": [[rel, bc.sha256_bytes(raw)] for rel, raw in sorted(committed_rec_blobs.items())],
        "committed_observation_hashes": [[rel, bc.sha256_bytes(raw)] for rel, raw in sorted(committed_obs_blobs.items())],
        "committed_receipt_count": len(committed_rec_blobs),
        "committed_observation_count": len(committed_obs_blobs),
        "uncommitted_receipt_count": len(uncommitted_receipts),
        "uncommitted_observation_count": len(uncommitted_observations),
        "invalid_records": invalid_records,
        "workspace_conflicts": sorted(set(workspace_conflicts)),
        "tree_errors": sorted(set(rec_tree_errs + obs_tree_errs)),
        "counts": counts,
        "sessions": sessions,
    }


def _git_batch_read_blobs(git_base: Path, oids: list[str]) -> dict[str, bytes]:
    """Read multiple Git blob objects cleanly in one local-only `git cat-file --batch` call."""
    if not oids:
        return {}
    unique_oids = list(dict.fromkeys(oids))
    env = os.environ.copy()
    for k in bc.FORBIDDEN_GIT_ENV_OVERRIDES:
        env.pop(k, None)
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = ""
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = subprocess.run(
        ["git", "-C", str(git_base), "cat-file", "--batch"],
        input=("\n".join(unique_oids) + "\n").encode("ascii"),
        env=env,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise bc.BrainError(f"Failed to read committed Git blobs via cat-file --batch: {err or proc.returncode}")
    buf = proc.stdout
    pos = 0
    out: dict[str, bytes] = {}
    for expected_oid in unique_oids:
        nl = buf.find(b"\n", pos)
        if nl == -1:
            raise bc.BrainError(f"Truncated git cat-file --batch header for {expected_oid}")
        header = buf[pos:nl].decode("utf-8", errors="replace").split()
        pos = nl + 1
        if len(header) < 3 or header[1] != "blob":
            raise bc.BrainError(f"Unavailable or non-blob committed Git object {expected_oid}: {' '.join(header)}")
        size = int(header[2])
        if pos + size > len(buf):
            raise bc.BrainError(f"Truncated git cat-file --batch payload for {expected_oid}")
        out[header[0]] = buf[pos : pos + size]
        pos += size
        if pos < len(buf) and buf[pos : pos + 1] == b"\n":
            pos += 1
    return out


def _resolve_pinned_commit_oid(git_base: Path, commit_ref: str | None = None) -> str:
    """Validate `.git` is not a symlink and resolve `commit_ref` (default HEAD) ONCE to an immutable commit OID."""
    git_entry = git_base / ".git"
    if not os.path.lexists(git_entry):
        raise bc.BrainError("Committed Git HEAD is unavailable; workspace is not a Git repository")
    if os.path.islink(git_entry):
        raise bc.BrainError("Refused symlink .git entry; committed Git HEAD cannot be trusted")
    target_ref = (commit_ref or "HEAD").strip()
    if not target_ref or target_ref.startswith("-") or "\x00" in target_ref:
        raise bc.BrainError(f"Invalid Git commit reference: {commit_ref!r}")
    head_p = bc.git_run(git_base, ["rev-parse", "--verify", "--quiet", f"{target_ref}^{{commit}}"], read_only=True)
    if head_p.returncode != 0 or not head_p.stdout.strip():
        raise bc.BrainError(f"Committed Git reference '{target_ref}' is unavailable (unborn or corrupt repository)")
    oid = head_p.stdout.decode("utf-8", errors="replace").strip()
    obj_fmt, _ = bc.git_object_format(git_base)
    if not obj_fmt or not bc.is_valid_git_oid(oid, obj_fmt):
        raise bc.BrainError(f"Resolved commit OID is invalid for repository object format: {oid!r}")
    return oid


def _materialize_committed_head(
    git_base: Path,
    stage_dir: Path,
    *,
    commit_ref: str | None = None,
) -> dict[str, Any]:
    """Materialize one pinned committed Git commit exclusively into `stage_dir`, failing closed on invalid inputs."""
    pinned_oid = _resolve_pinned_commit_oid(git_base, commit_ref)
    ls_p = bc.git_run(git_base, ["ls-tree", "-r", "-z", pinned_oid], read_only=True)
    if ls_p.returncode != 0:
        err = ls_p.stderr.decode("utf-8", errors="replace").strip()
        raise bc.BrainError(f"Cannot inspect committed Git tree {pinned_oid}: {err or ls_p.returncode}")

    tree_entries: dict[str, tuple[str, str, str]] = {}
    for rec in ls_p.stdout.split(b"\x00"):
        if not rec or b"\t" not in rec:
            continue
        meta_b, path_b = rec.split(b"\t", 1)
        parts = meta_b.decode("utf-8", errors="replace").split()
        if len(parts) < 3:
            continue
        mode, obj_type, oid = parts[0], parts[1], parts[2]
        try:
            rel = bc.normalize_rel_posix(path_b.decode("utf-8"), strip_whitespace=False, normalize_separators=False)
        except (UnicodeDecodeError, bc.PathSafetyError) as exc:
            raise bc.BrainError(f"Unsafe committed path in Git {pinned_oid}: {exc}") from exc
        tree_entries[rel] = (mode, obj_type, oid)

    # 1. Committed state/config.json MUST exist and pass schema validation (fail closed!).
    cfg_ent = tree_entries.get(bc.CONFIG_REL_PATH)
    if cfg_ent is None or cfg_ent[1] != "blob" or cfg_ent[0] not in ("100644", "100755"):
        raise bc.BrainError(f"Committed {bc.CONFIG_REL_PATH} is missing or not a regular file in Git {pinned_oid}")
    cfg_blobs = _git_batch_read_blobs(git_base, [cfg_ent[2]])
    config_bytes = cfg_blobs[cfg_ent[2]]
    try:
        config = json.loads(config_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise bc.BrainError(f"Committed {bc.CONFIG_REL_PATH} is invalid JSON: {exc}") from exc
    cfg_errs = bc.validate_config(config)
    if cfg_errs:
        raise bc.BrainError(f"Committed {bc.CONFIG_REL_PATH} failed validation: {'; '.join(cfg_errs)}")
    extra_deny = tuple(config["checkpoint"].get("deny_prefixes", ()))

    # 2. Committed state/workspace.json: ABSENT is valid (uninitialized starter); PRESENT & INVALID FAILS CLOSED!
    ws_id: str | None = None
    ws_errs: list[str] = []
    ws_bytes: bytes | None = None
    ws_ent = tree_entries.get(bc.WORKSPACE_REL_PATH)
    if ws_ent is not None:
        if ws_ent[1] != "blob" or ws_ent[0] not in ("100644", "100755"):
            raise bc.BrainError(f"Committed {bc.WORKSPACE_REL_PATH} in {pinned_oid} must be a regular file blob")
        ws_bytes = _git_batch_read_blobs(git_base, [ws_ent[2]])[ws_ent[2]]
        try:
            ws_payload = json.loads(ws_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise bc.BrainError(f"Committed {bc.WORKSPACE_REL_PATH} in {pinned_oid} is invalid JSON: {exc}") from exc
        parsed_ws, errs = bc.validate_workspace(ws_payload)
        if errs or parsed_ws is None:
            raise bc.BrainError(
                f"Committed {bc.WORKSPACE_REL_PATH} in {pinned_oid} failed validation: "
                + "; ".join(errs or ["missing workspace_id"])
            )
        ws_id = parsed_ws
    # 3. Partition committed tree entries and batch-fetch non-sensitive blobs ONLY.
    committed_sensitive: list[str] = []
    committed_gitlinks: list[str] = []
    committed_unsafe: list[str] = []
    to_fetch: list[tuple[str, str, str]] = []  # (rel, mode, oid)
    for rel in sorted(tree_entries):
        mode, obj_type, oid = tree_entries[rel]
        if rel == DASHBOARD_REL_PATH or rel.startswith("_meta/tests/"):
            continue
        if mode == "160000" or obj_type == "commit":
            committed_gitlinks.append(rel)
            continue
        if bc.is_sensitive_path(rel, extra_deny):
            committed_sensitive.append(rel)
            continue
        if obj_type == "blob" and mode in ("100644", "100755", "120000"):
            to_fetch.append((rel, mode, oid))

    blob_map = _git_batch_read_blobs(git_base, [oid for _, _, oid in to_fetch])
    regular_files: list[str] = []
    stage_real = stage_dir.resolve(strict=True)
    for rel, mode, oid in to_fetch:
        raw = blob_map[oid]
        dst = stage_real / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if mode == "120000":
            try:
                target = raw.decode("utf-8")
            except UnicodeDecodeError:
                committed_unsafe.append(rel)
                continue
            if "\x00" in target or target.startswith("/"):
                committed_unsafe.append(rel)
                continue
            cand_target = (dst.parent / target).resolve(strict=False)
            if not cand_target.is_relative_to(stage_real):
                committed_unsafe.append(rel)
                continue
            if os.name != "nt":
                os.symlink(target, dst)
            # Symlinks are excluded from the source inventory. On Windows leave
            # them absent rather than requiring symlink privileges or treating a
            # Git placeholder as a regular knowledge file.
        else:
            dst.write_bytes(raw)
            if mode == "100755":
                os.chmod(dst, 0o755)
            regular_files.append(rel)

    return {
        "pinned_oid": pinned_oid,
        "stage_root": stage_real,
        "config": config,
        "config_bytes": config_bytes,
        "extra_deny": extra_deny,
        "ws_id": ws_id,
        "ws_errs": ws_errs,
        "ws_bytes": ws_bytes,
        "regular_files": sorted(regular_files),
        "committed_sensitive": sorted(committed_sensitive),
        "committed_gitlinks": sorted(committed_gitlinks),
        "committed_unsafe": sorted(committed_unsafe),
    }


def _collect_portable_integrity(
    eval_root: Path,
    *,
    committed_sensitive: Sequence[str] = (),
    committed_gitlinks: Sequence[str] = (),
    committed_unsafe: Sequence[str] = (),
) -> dict[str, Any]:
    """Run strictly portable health checks on the committed snapshot tree (no worktree/runtime/remote inputs)."""
    bh = _load_sibling_module("_sb_dash_brain_health", "brain-health.py")
    auditor = bh.HealthAuditor(eval_root, mode="quick", release=False, staged_scope=False, portable_only=True)
    report = auditor.run()
    root_prefix = str(eval_root)
    cleaned_findings: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str, int | None, str]] = set()
    for f in report.get("findings", []):
        fpath = str(f.get("path", ""))
        if fpath in (DASHBOARD_REL_PATH, ".git/config") or fpath.startswith("_meta/tests/"):
            continue
        if f.get("check") in (
            "runtime_minimum",
            "runtime_probes",
            "phase_capabilities",
            "search_wiring",
            "session_checkpoint_wiring",
        ):
            continue
        msg = str(f.get("message", ""))
        if root_prefix and root_prefix in msg:
            msg = msg.replace(root_prefix, "<workspace>")
        item = {
            "check": str(f.get("check", "")),
            "severity": str(f.get("severity", "advisory")),
            "path": str(f.get("path", ".")),
            "line": f.get("line"),
            "message": msg,
        }
        k = (item["severity"], item["check"], item["path"], item["line"], item["message"])
        if k not in seen_keys:
            seen_keys.add(k)
            cleaned_findings.append(item)

    for rel in committed_sensitive:
        msg = "Sensitive or machine-local path is tracked in committed Git HEAD"
        item = {"check": "inventory_integrity", "severity": "blocking", "path": rel, "line": None, "message": msg}
        k = (item["severity"], item["check"], item["path"], None, msg)
        if k not in seen_keys:
            seen_keys.add(k)
            cleaned_findings.append(item)
    for rel in committed_gitlinks:
        msg = "Nested repository gitlink is tracked in committed Git HEAD"
        item = {"check": "inventory_integrity", "severity": "blocking", "path": rel, "line": None, "message": msg}
        k = (item["severity"], item["check"], item["path"], None, msg)
        if k not in seen_keys:
            seen_keys.add(k)
            cleaned_findings.append(item)
    for rel in committed_unsafe:
        msg = "Unsafe symlink or path rejected in committed Git HEAD"
        item = {"check": "inventory_integrity", "severity": "blocking", "path": rel, "line": None, "message": msg}
        k = (item["severity"], item["check"], item["path"], None, msg)
        if k not in seen_keys:
            seen_keys.add(k)
            cleaned_findings.append(item)

    sev_rank = {"blocking": 0, "advisory": 1, "pending_phase": 2}
    cleaned_findings.sort(
        key=lambda f: (sev_rank.get(f["severity"], 9), f["check"], f["path"], f["line"] or 0, f["message"])
    )
    startup_bytes = {k: int(v) for k, v in sorted((report.get("startup_bytes") or {}).items())}
    blocking_count = sum(1 for f in cleaned_findings if f["severity"] == "blocking")
    advisory_count = sum(1 for f in cleaned_findings if f["severity"] == "advisory")
    return {
        "passed": blocking_count == 0,
        "blocking_count": blocking_count,
        "advisory_count": advisory_count,
        "findings": cleaned_findings,
        "startup_bytes": startup_bytes,
    }


def collect_dashboard_snapshot(
    root: Path,
    *,
    output_rel: str = DASHBOARD_REL_PATH,
    git_root: Path | None = None,
    allow_staged_materialized: bool = False,
    commit_ref: str | None = None,
) -> dict[str, Any]:
    """Collect deterministic portable inputs exclusively from one pinned committed Git commit (or staged check tree)."""
    if output_rel != DASHBOARD_REL_PATH:
        raise bc.PathSafetyError(f"Dashboard output is restricted exclusively to '{DASHBOARD_REL_PATH}' (got {output_rel!r})")
    root_real = root.resolve(strict=True)
    git_base = git_root.resolve(strict=True) if git_root is not None else root_real
    is_staged_materialized = bool(
        allow_staged_materialized
        and git_root is not None
        and git_base != root_real
        and not os.path.lexists(root_real / ".git")
    )
    if git_root is not None and git_base != root_real and not allow_staged_materialized:
        raise bc.BrainError("--git-root staged candidate mode is restricted strictly to read-only --check validation")

    def _collect_from_tree(
        eval_root: Path,
        *,
        pinned_ref: str,
        config_bytes: bytes,
        extra_deny: tuple[str, ...],
        ws_id: str | None,
        ws_errs: list[str],
        ws_bytes: bytes | None,
        inv_files: list[str],
        inv_complete: bool,
        areas: list[str],
        committed_sensitive: Sequence[str] = (),
        committed_gitlinks: Sequence[str] = (),
        committed_unsafe: Sequence[str] = (),
    ) -> dict[str, Any]:
        ws_status = "invalid" if ws_errs else ("initialized" if ws_id else "uninitialized_starter")
        renderer_rel = "_meta/brain-dashboard.py"
        renderer_bytes = _read_regular_bytes(eval_root, renderer_rel)
        if renderer_bytes is None:
            raise bc.BrainError(f"Committed {renderer_rel} is missing or unreadable in snapshot source")
        renderer_sha256 = bc.sha256_bytes(renderer_bytes)

        template_hashes: list[list[str]] = []
        canonical_file_hashes: list[list[str]] = []
        allowed_doc_files: set[str] = set()
        knowledge_md_files: list[str] = []

        for rel in inv_files:
            if rel == DASHBOARD_REL_PATH:
                continue
            if rel.startswith("_meta/tests/"):
                continue
            if rel.startswith(f"{bc.SESSION_REVIEWS_REL_DIR}/") or rel.startswith(f"{bc.SESSION_OBSERVATIONS_REL_DIR}/"):
                continue
            raw = _read_regular_bytes(eval_root, rel)
            if raw is None:
                continue
            digest = bc.sha256_bytes(raw)
            if rel.startswith("_templates/"):
                template_hashes.append([rel, digest])
                continue
            allowed_doc_files.add(rel)
            if rel not in (renderer_rel, bc.CONFIG_REL_PATH, bc.WORKSPACE_REL_PATH):
                canonical_file_hashes.append([rel, digest])
            if rel.endswith(".md") and not rel.startswith("_meta/"):
                knowledge_md_files.append(rel)

        projects = _parse_projects(eval_root, sorted(allowed_doc_files), areas)
        session_history = _parse_session_history(eval_root, sorted(allowed_doc_files), areas)
        memory = _parse_memory_cards(eval_root, allowed_doc_files)
        lessons = _parse_lessons(eval_root, allowed_doc_files)
        reviews = _collect_portable_session_reviews(
            eval_root,
            ws_id,
            ws_errs=ws_errs,
            inv_files=set(inv_files),
            extra_deny=extra_deny,
            git_root=git_base,
            ref=pinned_ref,
        )
        if reviews["workspace_conflicts"]:
            raise bc.BrainError(
                "Committed workspace identity validation failed: " + "; ".join(reviews["workspace_conflicts"])
            )
        integrity = _collect_portable_integrity(
            eval_root,
            committed_sensitive=committed_sensitive,
            committed_gitlinks=committed_gitlinks,
            committed_unsafe=committed_unsafe,
        )

        area_summaries: list[dict[str, Any]] = []
        for area in areas:
            area_prefix = f"{area}/"
            area_notes = [f for f in knowledge_md_files if f.startswith(area_prefix)]
            area_proj = [p for p in projects if p["area"] == area]
            area_events = [e for e in session_history if e["area"] == area]
            area_summaries.append(
                {
                    "area": area,
                    "agents_path": f"{area}/AGENTS.md" if f"{area}/AGENTS.md" in allowed_doc_files else "",
                    "note_count": len(area_notes),
                    "active_projects": sum(1 for p in area_proj if p["category"] == "active"),
                    "unclassified_projects": sum(1 for p in area_proj if p["category"] == "unclassified"),
                    "closed_projects": sum(1 for p in area_proj if p["category"] == "closed"),
                    "session_event_count": len(area_events),
                }
            )

        overview = {
            "areas_count": len(areas),
            "knowledge_notes_count": len(knowledge_md_files),
            "projects_active": sum(1 for p in projects if p["category"] == "active"),
            "projects_unclassified": sum(1 for p in projects if p["category"] == "unclassified"),
            "projects_closed": sum(1 for p in projects if p["category"] == "closed"),
            "session_events_count": len(session_history),
            "memory_cards_indexed": len(memory["indexed"]),
            "memory_cards_orphan": len(memory["orphans"]),
            "lessons_count": len(lessons),
            "lessons_promoted": sum(1 for ls in lessons if ls["disposition"] == "promoted"),
            "lessons_ledger_only": sum(1 for ls in lessons if ls["disposition"] == "ledger-only"),
            "committed_receipts_count": reviews["committed_receipt_count"],
            "committed_observations_count": reviews["committed_observation_count"],
            "portable_blocking_findings": integrity["blocking_count"],
            "portable_advisory_findings": integrity["advisory_count"],
        }

        digest_payload = {
            "input_scope_version": INPUT_SCOPE_VERSION,
            "renderer_version": RENDERER_VERSION,
            "renderer_sha256": renderer_sha256,
            "config_sha256": bc.sha256_bytes(config_bytes),
            "config_errors": [],
            "workspace_sha256": bc.sha256_bytes(ws_bytes) if ws_bytes is not None else None,
            "workspace_errors": ws_errs,
            "inventory_complete": bool(inv_complete),
            "areas": areas,
            "templates": template_hashes,
            "canonical_files": canonical_file_hashes,
            "committed_receipts": reviews["committed_receipt_hashes"],
            "committed_observations": reviews["committed_observation_hashes"],
            "uncommitted_record_counts": {"receipts": 0, "observations": 0},
            "review_sessions": reviews["sessions"],
            "review_is_shallow": bool(reviews["is_shallow"]),
            "review_non_git_uncommitted": False,
            "review_invalid_records": reviews["invalid_records"],
            "review_workspace_conflicts": reviews["workspace_conflicts"],
            "review_tree_errors": reviews["tree_errors"],
            "portable_findings": integrity["findings"],
            "startup_bytes": integrity["startup_bytes"],
        }
        source_digest = hashlib.sha256(bc.canonical_json_bytes(digest_payload)).hexdigest()
        return {
            "renderer_version": RENDERER_VERSION,
            "input_scope_version": INPUT_SCOPE_VERSION,
            "source_digest": source_digest,
            "output_rel": DASHBOARD_REL_PATH,
            "extra_deny": extra_deny,
            "allowed_doc_files": allowed_doc_files,
            "inventory_complete": bool(inv_complete),
            "workspace_status": ws_status,
            "workspace_id": ws_id,
            "overview": overview,
            "areas": area_summaries,
            "projects": projects,
            "session_history": session_history,
            "session_reviews": reviews,
            "memory": memory,
            "lessons": lessons,
            "portable_integrity": integrity,
            "input_counts": {
                "templates": len(template_hashes),
                "canonical_files": len(canonical_file_hashes),
                "committed_receipts": reviews["committed_receipt_count"],
                "committed_observations": reviews["committed_observation_count"],
            },
        }

    if is_staged_materialized:
        # Materialized staged candidate tree (used strictly by `brain-health.py --staged-scope --release --check`).
        pinned_ref = _resolve_pinned_commit_oid(git_base, commit_ref)
        config, cfg_errs = bc.load_config(root_real)
        if cfg_errs or config is None:
            raise bc.BrainError(f"Invalid or unavailable {bc.CONFIG_REL_PATH} in candidate tree: {'; '.join(cfg_errs)}")
        config_bytes = _read_regular_bytes(root_real, bc.CONFIG_REL_PATH)
        if config_bytes is None:
            raise bc.BrainError(f"Unreadable {bc.CONFIG_REL_PATH} in candidate tree")
        extra_deny = tuple(config["checkpoint"].get("deny_prefixes", ()))
        ws_id, ws_errs = bc.load_workspace(root_real)
        if ws_errs:
            raise bc.BrainError(f"Invalid {bc.WORKSPACE_REL_PATH} in candidate tree: {'; '.join(ws_errs)}")
        ws_bytes = _read_regular_bytes(root_real, bc.WORKSPACE_REL_PATH)
        inv = bc.discover_workspace_files(root_real, extra_deny_prefixes=extra_deny)
        return _collect_from_tree(
            root_real,
            pinned_ref=pinned_ref,
            config_bytes=config_bytes,
            extra_deny=extra_deny,
            ws_id=ws_id,
            ws_errs=ws_errs,
            ws_bytes=ws_bytes,
            inv_files=list(inv.files),
            inv_complete=bool(inv.complete),
            areas=list(inv.areas),
        )

    # Standard mode: generate EXCLUSIVELY from one pinned committed Git commit (fail closed on invalid inputs).
    with tempfile.TemporaryDirectory(prefix=".sb-dash-head-") as td:
        mat = _materialize_committed_head(git_base, Path(td), commit_ref=commit_ref)
        pinned_ref = mat["pinned_oid"]
        stage_root = mat["stage_root"]
        inv = bc.discover_workspace_files(stage_root, extra_deny_prefixes=mat["extra_deny"])
        return _collect_from_tree(
            stage_root,
            pinned_ref=pinned_ref,
            config_bytes=mat["config_bytes"],
            extra_deny=mat["extra_deny"],
            ws_id=mat["ws_id"],
            ws_errs=mat["ws_errs"],
            ws_bytes=mat["ws_bytes"],
            inv_files=list(inv.files),
            inv_complete=bool(inv.complete),
            areas=list(inv.areas),
            committed_sensitive=mat["committed_sensitive"],
            committed_gitlinks=mat["committed_gitlinks"],
            committed_unsafe=mat["committed_unsafe"],
        )


def _redact_secrets(text: str) -> str:
    bh = _load_sibling_module("_sb_dash_brain_health", "brain-health.py")
    cleaned = text
    for _, pat in bh.SECRET_PATTERNS:
        cleaned = pat.sub("[REDACTED]", cleaned)
    cleaned = bh.QUOTED_ASSIGNMENT_SECRET_RE.sub(lambda m: m.group(0).replace(m.group(1), "[REDACTED]"), cleaned)
    cleaned = bh.UNQUOTED_YAML_ENV_SECRET_RE.sub(
        lambda m: m.group(0) if bh.PLACEHOLDER_VALUE_RE.match(m.group(1)) else m.group(0).replace(m.group(1), "[REDACTED]"),
        cleaned,
    )
    return cleaned


def _esc(value: Any) -> str:
    return html.escape(_redact_secrets(str(value)), quote=True)
def _render_link(rel_path: str, label: str, snapshot: dict[str, Any]) -> str:
    href = _safe_rel_href(rel_path, snapshot["output_rel"], snapshot["allowed_doc_files"], snapshot["extra_deny"])
    if href is None:
        return f"<code>{_esc(label)}</code>"
    return f'<a href="{_esc(href)}">{_esc(label)}</a>'


def _badge(label: str, tone: str) -> str:
    return f'<span class="badge badge-{_esc(tone)}">{_esc(label)}</span>'


def render_dashboard_html(snapshot: dict[str, Any]) -> str:
    """Render deterministic, script-free, offline self-contained HTML from `snapshot`."""
    ov = snapshot["overview"]
    reviews = snapshot["session_reviews"]
    integrity = snapshot["portable_integrity"]
    ws_badge = (
        _badge(f"workspace {snapshot['workspace_id'][:8]}...", "ok")
        if snapshot["workspace_status"] == "initialized" and snapshot["workspace_id"]
        else (
            _badge("uninitialized starter", "muted")
            if snapshot["workspace_status"] == "uninitialized_starter"
            else _badge("workspace invalid", "danger")
        )
    )

    # 1. Overview KPI cards
    kpi_items = [
        ("Knowledge Areas", ov["areas_count"], "Registered areas"),
        ("Canonical Notes", ov["knowledge_notes_count"], "Markdown files"),
        ("Active Projects", ov["projects_active"], f"{ov['projects_unclassified']} unclassified / {ov['projects_closed']} closed"),
        ("Filed Events", ov["session_events_count"], "Area history entries"),
        ("Memory Cards", ov["memory_cards_indexed"], f"{ov['memory_cards_orphan']} orphan"),
        ("Lessons", ov["lessons_count"], f"{ov['lessons_promoted']} promoted / {ov['lessons_ledger_only']} ledger-only"),
        ("Committed Receipts", ov["committed_receipts_count"], f"{ov['committed_observations_count']} pending observations"),
        ("Portable Integrity", "PASS" if integrity["passed"] else f"{ov['portable_blocking_findings']} blocking", f"{ov['portable_advisory_findings']} advisory"),
    ]
    kpi_html = "".join(
        f'<div class="kpi"><div class="kpi-label">{_esc(lbl)}</div>'
        f'<div class="kpi-value">{_esc(val)}</div>'
        f'<div class="kpi-sub">{_esc(sub)}</div></div>'
        for lbl, val, sub in kpi_items
    )

    # 2. Active Work (Areas + Projects)
    area_rows = "".join(
        "<tr>"
        f"<td>{_render_link(a['agents_path'], a['area'] + '/', snapshot) if a['agents_path'] else _esc(a['area'] + '/')}</td>"
        f"<td>{a['note_count']}</td>"
        f"<td>{a['active_projects']}</td>"
        f"<td>{a['unclassified_projects']}</td>"
        f"<td>{a['closed_projects']}</td>"
        f"<td>{a['session_event_count']}</td>"
        "</tr>"
        for a in snapshot["areas"]
    )
    if not area_rows:
        area_rows = '<tr><td colspan="6" class="empty">No registered knowledge areas found.</td></tr>'

    proj_tone = {"active": "ok", "unclassified": "warn", "closed": "muted"}
    project_rows = "".join(
        "<tr>"
        f"<td>{_render_link(p['path'], p['title'], snapshot)}<div class=\"subpath\">{_esc(p['path'])}</div></td>"
        f"<td>{_esc(p['area'])}</td>"
        f"<td>{_badge(p['category'], proj_tone.get(p['category'], 'warn'))} <span class=\"meta\">{_esc(p['status_label'])}</span></td>"
        f"<td>{_esc(p['updated'] or '—')}</td>"
        "</tr>"
        for p in snapshot["projects"]
    )
    if not project_rows:
        project_rows = '<tr><td colspan="4" class="empty">No canonical project records found under <code>&lt;area&gt;/projects/</code>.</td></tr>'

    # 3. Session History
    event_rows = "".join(
        "<tr>"
        f"<td><code>{_esc(e['date'])}</code></td>"
        f"<td>{_esc(e['area'])}</td>"
        f"<td>{_render_link(e['path'], e['topic'], snapshot)}</td>"
        f"<td>{_esc(e['summary'] or '—')}</td>"
        "</tr>"
        for e in snapshot["session_history"]
    )
    if not event_rows:
        event_rows = '<tr><td colspan="4" class="empty">No dated session events filed yet under <code>&lt;area&gt;/history/sessions/</code>.</td></tr>'

    # 4. Session Review Status
    rev_status_meta = {
        "reviewed_boundary_source_unavailable": ("verified evidence (local source unknown)", "ok"),
        "known_pending_source_unavailable": ("unresolved observation", "warn"),
        "conflicting_review_evidence": ("conflicting evidence", "danger"),
        "unverified_persistence_history": ("unverified history", "danger"),
    }
    review_rows = ""
    for s in reviews["sessions"]:
        lbl, tone = rev_status_meta.get(s["status"], (s["status"], "warn"))
        bnd_str = (
            f"byte {s['effective_byte_offset']} ({s['effective_prefix_short']}...)"
            if s["effective_byte_offset"] is not None
            else "none"
        )
        details: list[str] = []
        if s["effective_knowledge_commit_short"]:
            details.append(f"K={s['effective_knowledge_commit_short']} ({s['effective_outcome']})")
        if s["unresolved_observations"]:
            obs_str = ", ".join(f"byte {o['byte_offset']} ({o['digest']})" for o in s["unresolved_observations"])
            details.append(f"unresolved obs: {obs_str}")
        if s["conflict_reasons"]:
            details.append("conflict: " + "; ".join(s["conflict_reasons"]))
        if s["unverified_reasons"]:
            details.append("unverified: " + "; ".join(s["unverified_reasons"]))
        review_rows += (
            "<tr>"
            f"<td><code>{_esc(s['source_namespace'])}:{_esc(s['session_id'])}</code></td>"
            f"<td>{_badge(lbl, tone)}</td>"
            f"<td><code>{_esc(bnd_str)}</code></td>"
            f"<td>{s['verified_receipt_count']} verified / {s['unverified_receipt_count']} unverified</td>"
            f"<td>{_esc('; '.join(details) if details else '—')}</td>"
            "</tr>"
        )
    if not review_rows:
        review_rows = (
            '<tr><td colspan="5" class="empty">No committed portable review receipts or observations recorded in Git history. '
            "This does not prove all local conversations have been reviewed.</td></tr>"
        )

    review_notes: list[str] = []
    if not reviews["is_git_repo"] and (
        reviews["uncommitted_receipt_count"] or reviews["uncommitted_observation_count"]
    ):
        review_notes.append("Workspace is not a Git repository; committed receipt ancestry cannot be verified.")
    if reviews["is_shallow"]:
        review_notes.append("Repository is a shallow Git clone; older receipt persistence proofs may be unverifiable.")
    if reviews["uncommitted_receipt_count"] or reviews["uncommitted_observation_count"]:
        review_notes.append(
            f"Uncommitted/staged portable files present in working tree "
            f"({reviews['uncommitted_receipt_count']} receipt(s), {reviews['uncommitted_observation_count']} observation(s)); "
            "uncommitted files never count as review acknowledgement."
        )
    if reviews["workspace_conflicts"]:
        review_notes.append("Workspace identity conflict detected: " + "; ".join(reviews["workspace_conflicts"]))
    if reviews["invalid_records"]:
        review_notes.append(f"{len(reviews['invalid_records'])} committed portable state record(s) failed validation.")
    if reviews["tree_errors"]:
        review_notes.append("Git tree inspection error(s): " + "; ".join(reviews["tree_errors"]))
    review_notes_html = "".join(f'<div class="callout callout-warn">{_esc(n)}</div>' for n in review_notes)

    # 5. Memory
    mem_rows = "".join(
        "<tr>"
        f"<td>{_render_link(m['path'], m['path'], snapshot) if m['exists'] else _badge('missing', 'danger') + ' <code>' + _esc(m['path']) + '</code>'}</td>"
        f"<td>{_badge('indexed', 'ok') if m['exists'] else _badge('dangling', 'danger')}</td>"
        f"<td>{_esc(m['summary'] or '—')}</td>"
        "</tr>"
        for m in snapshot["memory"]["indexed"]
    )
    for orphan in snapshot["memory"]["orphans"]:
        mem_rows += (
            "<tr>"
            f"<td>{_render_link(orphan, orphan, snapshot)}</td>"
            f"<td>{_badge('orphan', 'warn')}</td>"
            f"<td>Not indexed in <code>memory/MEMORY.md</code></td>"
            "</tr>"
        )
    if not mem_rows:
        mem_rows = '<tr><td colspan="3" class="empty">No durable memory cards indexed yet in <code>memory/MEMORY.md</code>.</td></tr>'

    # 6. Lessons
    lesson_rows = ""
    for ls in snapshot["lessons"]:
        if ls["disposition"] == "promoted":
            disp_html = _badge("promoted", "ok") + " " + ", ".join(
                _render_link(t, t, snapshot) for t in ls["promoted_targets"]
            )
        elif ls["disposition"] == "ledger-only":
            disp_html = _badge("ledger-only", "muted")
        else:
            disp_html = _badge(ls["disposition"], "danger")
        lesson_rows += (
            "<tr>"
            f"<td><code>{_esc(ls['date'])}</code></td>"
            f"<td>{_esc(ls['title'])}</td>"
            f"<td>{disp_html}</td>"
            f"<td>{_esc(ls['summary'] or '—')}</td>"
            "</tr>"
        )
    if not lesson_rows:
        lesson_rows = '<tr><td colspan="4" class="empty">No dated lessons recorded yet in <code>skills/lessons.md</code>.</td></tr>'

    # 7. Portable Integrity
    integ_rows = "".join(
        "<tr>"
        f"<td>{_badge(f['severity'], 'danger' if f['severity'] == 'blocking' else 'warn')}</td>"
        f"<td><code>{_esc(f['check'])}</code></td>"
        f"<td><code>{_esc(f['path'])}{':' + str(f['line']) if f.get('line') else ''}</code></td>"
        f"<td>{_esc(f['message'])}</td>"
        "</tr>"
        for f in integrity["findings"]
    )
    if not integ_rows:
        integ_rows = '<tr><td colspan="4" class="empty">Zero portable integrity findings detected from tracked workspace inputs.</td></tr>'

    startup_rows = "".join(
        f"<tr><td><code>{_esc(k)}</code></td><td>{v:,} bytes</td></tr>"
        for k, v in integrity["startup_bytes"].items()
    )
    if not startup_rows:
        startup_rows = '<tr><td colspan="2" class="empty">Startup chain byte sizes unavailable.</td></tr>'

    css = (
        ":root{--bg:#f8fafc;--card:#ffffff;--ink:#0f172a;--muted:#475569;--border:#cbd5e1;"
        "--accent:#1d4ed8;--ok-bg:#dcfce7;--ok-fg:#166534;--warn-bg:#fef3c7;--warn-fg:#92400e;"
        "--danger-bg:#fee2e2;--danger-fg:#991b1b;--muted-bg:#e2e8f0;--muted-fg:#334155}"
        "*{box-sizing:border-box}"
        "body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;"
        "background:var(--bg);color:var(--ink);line-height:1.5;font-size:15px}"
        "header{background:#0f172a;color:#f8fafc;padding:1.25rem 1.5rem;border-bottom:3px solid var(--accent)}"
        ".header-inner,.wrap{max-width:1120px;margin:0 auto}"
        "h1{margin:0;font-size:1.35rem;letter-spacing:-0.01em}"
        ".subtitle{margin:0.35rem 0 0;color:#cbd5e1;font-size:0.9rem}"
        "nav{background:var(--card);border-bottom:1px solid var(--border);position:sticky;top:0;z-index:10}"
        ".nav-inner{max-width:1120px;margin:0 auto;padding:0.55rem 1.5rem;display:flex;flex-wrap:wrap;gap:0.5rem 1rem}"
        "nav a{color:var(--accent);text-decoration:none;font-size:0.9rem;font-weight:600}"
        "nav a:hover{text-decoration:underline}"
        "main{padding:1.25rem 1.5rem 3rem}"
        "section{background:var(--card);border:1px solid var(--border);border-radius:8px;padding:1.1rem 1.25rem;margin-bottom:1.25rem}"
        "h2{margin:0 0 0.75rem;font-size:1.1rem;border-bottom:1px solid var(--border);padding-bottom:0.4rem}"
        "h3{margin:1rem 0 0.5rem;font-size:0.95rem;color:var(--muted)}"
        ".kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:0.75rem}"
        ".kpi{border:1px solid var(--border);border-radius:6px;padding:0.75rem;background:var(--bg)}"
        ".kpi-label{font-size:0.78rem;text-transform:uppercase;letter-spacing:0.04em;color:var(--muted)}"
        ".kpi-value{font-size:1.45rem;font-weight:700;margin:0.15rem 0}"
        ".kpi-sub{font-size:0.8rem;color:var(--muted)}"
        ".table-wrap{overflow-x:auto}"
        "table{width:100%;border-collapse:collapse;font-size:0.9rem}"
        "th,td{text-align:left;padding:0.5rem 0.65rem;border-bottom:1px solid var(--border);vertical-align:top}"
        "th{background:var(--bg);font-size:0.8rem;text-transform:uppercase;letter-spacing:0.03em;color:var(--muted)}"
        ".empty{color:var(--muted);font-style:italic}"
        ".subpath,.meta{font-size:0.8rem;color:var(--muted)}"
        "code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:0.85em;background:var(--bg);padding:0.08rem 0.3rem;border-radius:3px}"
        "header code{background:#1e293b;color:#f8fafc}"
        "a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}"
        ".badge{display:inline-block;padding:0.12rem 0.45rem;border-radius:999px;font-size:0.78rem;font-weight:600;white-space:nowrap}"
        ".badge-ok{background:var(--ok-bg);color:var(--ok-fg)}"
        ".badge-warn{background:var(--warn-bg);color:var(--warn-fg)}"
        ".badge-danger{background:var(--danger-bg);color:var(--danger-fg)}"
        ".badge-muted{background:var(--muted-bg);color:var(--muted-fg)}"
        ".callout{padding:0.65rem 0.85rem;border-radius:6px;margin:0.6rem 0;font-size:0.88rem;border:1px solid var(--border);background:var(--bg);color:var(--muted)}"
        ".callout-warn{background:var(--warn-bg);color:var(--warn-fg);border-color:#fcd34d}"
        ".meta-bar{display:flex;flex-wrap:wrap;gap:0.6rem 1.25rem;align-items:center;margin-top:0.55rem;font-size:0.82rem;color:#cbd5e1}"
        "footer{max-width:1120px;margin:0 auto;padding:0 1.5rem 2rem;font-size:0.82rem;color:var(--muted)}"
    )

    ic = snapshot["input_counts"]
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "  <title>SecondBrain — Offline Checkpoint Snapshot</title>\n"
        f"  <style>{css}</style>\n"
        "</head>\n"
        f'<body data-source-digest="{_esc(snapshot["source_digest"])}" '
        f'data-renderer-version="{_esc(snapshot["renderer_version"])}" '
        f'data-input-scope-version="{_esc(snapshot["input_scope_version"])}">\n'
        "  <header>\n"
        '    <div class="header-inner">\n'
        "      <h1>SecondBrain — Offline Checkpoint Snapshot</h1>\n"
        '      <p class="subtitle">Deterministic static snapshot derived exclusively from committed Git HEAD state (uncommitted worktree edits are excluded).</p>\n'
        '      <div class="meta-bar">\n'
        f"        <span>{ws_badge}</span>\n"
        f"        <span>Renderer <code>v{_esc(snapshot['renderer_version'])}</code> (scope <code>v{_esc(snapshot['input_scope_version'])}</code>)</span>\n"
        f"        <span>Source Digest <code>{_esc(snapshot['source_digest'][:16])}...</code></span>\n"
        f"        <span>Inputs: {ic['canonical_files']} files, {ic['templates']} templates, {ic['committed_receipts']} receipts, {ic['committed_observations']} observations</span>\n"
        "      </div>\n"
        "    </div>\n"
        "  </header>\n"
        "  <nav aria-label=\"Dashboard Sections\">\n"
        '    <div class="nav-inner">\n'
        '      <a href="#overview">Overview</a>\n'
        '      <a href="#active-work">Active Work</a>\n'
        '      <a href="#session-history">Session History</a>\n'
        '      <a href="#session-reviews">Session Review Status</a>\n'
        '      <a href="#memory">Memory</a>\n'
        '      <a href="#lessons">Lessons</a>\n'
        '      <a href="#portable-integrity">Portable Integrity</a>\n'
        "    </div>\n"
        "  </nav>\n"
        '  <main class="wrap">\n'
        '    <section id="overview">\n'
        "      <h2>1. Overview</h2>\n"
        f'      <div class="kpi-grid">{kpi_html}</div>\n'
        '      <div class="callout">This tracked HTML file is generated exclusively from committed Git <code>HEAD</code> state; uncommitted worktree edits and untracked drafts are never included. '
        "Verify freshness read-only with <code>python3 _meta/brain-dashboard.py --check</code> and regenerate with <code>python3 _meta/brain-dashboard.py</code>.</div>\n"
        "    </section>\n"
        '    <section id="active-work">\n'
        "      <h2>2. Active Work</h2>\n"
        "      <h3>Registered Knowledge Areas</h3>\n"
        '      <div class="table-wrap"><table><thead><tr>'
        "<th>Area</th><th>Notes</th><th>Active Projects</th><th>Unclassified</th><th>Closed</th><th>Filed Events</th>"
        f"</tr></thead><tbody>{area_rows}</tbody></table></div>\n"
        "      <h3>Canonical Project Records</h3>\n"
        '      <div class="callout">Projects with missing or ambiguous <code>Status:</code> markers are classified as <strong>unclassified</strong> and never silently counted as closed.</div>\n'
        '      <div class="table-wrap"><table><thead><tr>'
        "<th>Project</th><th>Area</th><th>Status</th><th>Updated</th>"
        f"</tr></thead><tbody>{project_rows}</tbody></table></div>\n"
        "    </section>\n"
        '    <section id="session-history">\n'
        "      <h2>3. Session History</h2>\n"
        '      <div class="callout">Displays dated events filed in canonical <code>&lt;area&gt;/history/sessions/</code> notes. '
        "This is not a complete inventory of AI conversations; unfiled or local-only chats do not appear here.</div>\n"
        '      <div class="table-wrap"><table><thead><tr>'
        "<th>Date</th><th>Area</th><th>Topic</th><th>Summary</th>"
        f"</tr></thead><tbody>{event_rows}</tbody></table></div>\n"
        "    </section>\n"
        '    <section id="session-reviews">\n'
        "      <h2>4. Session Review Status</h2>\n"
        '      <div class="callout">Derived exclusively from committed portable review receipts (<code>state/session-reviews/</code>) and pending observations (<code>state/session-observations/</code>) in Git history. '
        "Raw transcripts and machine-local session stores are never accessed. The absence of portable pending observations does <strong>not</strong> prove all conversations have been reviewed; machine-local session availability and undiscovered subsequent activity remain unknown. "
        "Run <code>python3 _meta/session-ledger.py status</code> locally to inspect local sessions.</div>\n"
        f"      {review_notes_html}\n"
        f'      <div class="kpi-grid">'
        f'<div class="kpi"><div class="kpi-label">Verified Evidence</div><div class="kpi-value">{reviews["counts"]["verified_evidence"]}</div><div class="kpi-sub">Source availability unknown</div></div>'
        f'<div class="kpi"><div class="kpi-label">Unresolved Observations</div><div class="kpi-value">{reviews["counts"]["unresolved_observations"]}</div><div class="kpi-sub">Known pending reviews</div></div>'
        f'<div class="kpi"><div class="kpi-label">Conflicts</div><div class="kpi-value">{reviews["counts"]["conflicts"]}</div><div class="kpi-sub">Divergent review chains</div></div>'
        f'<div class="kpi"><div class="kpi-label">Unverified History</div><div class="kpi-value">{reviews["counts"]["unverified_history"]}</div><div class="kpi-sub">Missing/unreachable commits</div></div>'
        "</div>\n"
        '      <div class="table-wrap" style="margin-top:0.75rem"><table><thead><tr>'
        "<th>Session</th><th>Portable Status</th><th>Verified Boundary</th><th>Committed Receipts</th><th>Details</th>"
        f"</tr></thead><tbody>{review_rows}</tbody></table></div>\n"
        "    </section>\n"
        '    <section id="memory">\n'
        "      <h2>5. Memory</h2>\n"
        '      <div class="table-wrap"><table><thead><tr>'
        "<th>Memory Card</th><th>Index Status</th><th>Summary</th>"
        f"</tr></thead><tbody>{mem_rows}</tbody></table></div>\n"
        "    </section>\n"
        '    <section id="lessons">\n'
        "      <h2>6. Lessons</h2>\n"
        '      <div class="table-wrap"><table><thead><tr>'
        "<th>Date</th><th>Lesson</th><th>Disposition</th><th>Summary</th>"
        f"</tr></thead><tbody>{lesson_rows}</tbody></table></div>\n"
        "    </section>\n"
        '    <section id="portable-integrity">\n'
        "      <h2>7. Portable Integrity</h2>\n"
        '      <div class="callout">Shows only integrity findings reproducible from portable tracked workspace files. '
        "Live Python interpreter paths, hostnames, SQLite FTS5 availability, local locks/journals, and Git remote config are intentionally excluded. "
        "Run <code>python3 _meta/brain-health.py --full</code> locally for live environmental checks.</div>\n"
        '      <div class="table-wrap"><table><thead><tr>'
        "<th>Severity</th><th>Check</th><th>Path</th><th>Message</th>"
        f"</tr></thead><tbody>{integ_rows}</tbody></table></div>\n"
        "      <h3>Startup Context Raw UTF-8 Sizes</h3>\n"
        '      <div class="table-wrap"><table><thead><tr><th>Startup Chain</th><th>Raw UTF-8 Size</th></tr></thead>'
        f"<tbody>{startup_rows}</tbody></table></div>\n"
        "    </section>\n"
        "  </main>\n"
        "  <footer>\n"
        f"    <p>SecondBrain offline checkpoint snapshot &middot; full source digest: <code>{_esc(snapshot['source_digest'])}</code> &middot; no scripts, no external assets, no network requests.</p>\n"
        "  </footer>\n"
        "</body>\n"
        "</html>\n"
    )


class _SnapshotInspector(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.source_digest: str | None = None
        self.has_title = False
        self.has_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low == "title":
            self.has_title = True
        elif low == "script":
            self.has_script = True
        for k, v in attrs:
            if k.lower() == "data-source-digest" and v:
                self.source_digest = v.strip()


def _resolve_output_rel(root_real: Path, output_arg: str | None) -> tuple[str, Path]:
    if output_arg is not None:
        raw = str(output_arg)
        if "\x00" in raw or not raw.strip():
            raise bc.PathSafetyError(f"Invalid dashboard output path: {output_arg!r}")
        p = Path(raw)
        if p.is_absolute():
            if ".." in p.parts:
                raise bc.PathSafetyError(f"Dashboard output path must not contain '..': {output_arg!r}")
            if p.name != "index.html" or p.parent.name != "dashboard":
                raise bc.PathSafetyError(
                    f"Dashboard output is restricted exclusively to '{DASHBOARD_REL_PATH}' (got {output_arg!r})"
                )
            cand_root = p.parent.parent
            try:
                if cand_root != root_real and not os.path.samefile(cand_root, root_real):
                    raise bc.PathSafetyError(
                        f"Dashboard output is restricted exclusively to '{DASHBOARD_REL_PATH}' inside workspace root (got {output_arg!r})"
                    )
            except OSError as exc:
                raise bc.PathSafetyError(f"Dashboard output path is outside workspace root: {output_arg!r}") from exc
            if os.path.lexists(p.parent) and os.path.islink(p.parent):
                raise bc.PathSafetyError(f"Symlink directory rejected for dashboard output: {output_arg!r}")
            if os.path.lexists(p) and os.path.islink(p):
                raise bc.PathSafetyError(f"Symlink leaf rejected for dashboard output: {output_arg!r}")
            rel = DASHBOARD_REL_PATH
        else:
            rel = bc.normalize_rel_posix(raw, strip_whitespace=False, normalize_separators=False)
            if rel != DASHBOARD_REL_PATH:
                raise bc.PathSafetyError(
                    f"Dashboard output is restricted exclusively to '{DASHBOARD_REL_PATH}' (got {output_arg!r})"
                )
    else:
        rel = DASHBOARD_REL_PATH
    safe = bc.resolve_safe_path(root_real, rel, allow_symlink_leaf=False, allow_symlink_dirs=False)
    return rel, safe


def check_dashboard_freshness(
    root: Path,
    *,
    output: str | None = None,
    git_root: Path | None = None,
    commit_ref: str | None = None,
) -> dict[str, Any]:
    """Strictly read-only freshness check distinguishing missing, current, stale, and invalid_or_unverifiable."""
    root_real = root.resolve(strict=True)
    try:
        output_rel, _ = _resolve_output_rel(root_real, output)
    except bc.PathSafetyError as exc:
        return {
            "ok": False,
            "freshness_status": "invalid_or_unverifiable",
            "path": output or DASHBOARD_REL_PATH,
            "expected_digest": None,
            "actual_digest": None,
            "reason": str(exc),
        }

    try:
        snapshot = collect_dashboard_snapshot(
            root_real,
            output_rel=output_rel,
            git_root=git_root,
            allow_staged_materialized=(git_root is not None),
            commit_ref=commit_ref,
        )
    except bc.BrainError as exc:
        return {
            "ok": False,
            "freshness_status": "invalid_or_unverifiable",
            "path": output_rel,
            "expected_digest": None,
            "actual_digest": None,
            "reason": str(exc),
        }
    expected_html = render_dashboard_html(snapshot)
    expected_digest = snapshot["source_digest"]
    if not snapshot["inventory_complete"]:
        return {
            "ok": False,
            "freshness_status": "invalid_or_unverifiable",
            "path": output_rel,
            "expected_digest": expected_digest,
            "actual_digest": None,
            "reason": "Workspace inventory was incomplete; dashboard freshness cannot be verified",
        }

    try:
        rfd, _ = bc.open_regular_within_root(root_real, output_rel)
    except FileNotFoundError:
        return {
            "ok": False,
            "freshness_status": "missing",
            "path": output_rel,
            "expected_digest": expected_digest,
            "actual_digest": None,
            "reason": f"Dashboard snapshot is missing ({output_rel})",
        }
    except (bc.PathSafetyError, OSError) as exc:
        return {
            "ok": False,
            "freshness_status": "invalid_or_unverifiable",
            "path": output_rel,
            "expected_digest": expected_digest,
            "actual_digest": None,
            "reason": f"Dashboard snapshot path is unsafe or not a regular file ({output_rel}): {exc}",
        }
    try:
        chunks: list[bytes] = []
        while True:
            c = os.read(rfd, 65536)
            if not c:
                break
            chunks.append(c)
        raw_text = b"".join(chunks).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "ok": False,
            "freshness_status": "invalid_or_unverifiable",
            "path": output_rel,
            "expected_digest": expected_digest,
            "actual_digest": None,
            "reason": f"Cannot read dashboard snapshot as UTF-8: {exc}",
        }
    finally:
        os.close(rfd)
    inspector = _SnapshotInspector()
    try:
        inspector.feed(raw_text)
    except Exception as exc:
        return {
            "ok": False,
            "freshness_status": "invalid_or_unverifiable",
            "path": output_rel,
            "expected_digest": expected_digest,
            "actual_digest": None,
            "reason": f"Cannot parse dashboard HTML: {exc}",
        }

    actual_digest = inspector.source_digest
    if (
        "<!doctype html>" not in raw_text.lower()
        or not inspector.has_title
        or inspector.has_script
        or not actual_digest
        or not bc.HEX64_RE.match(actual_digest)
    ):
        return {
            "ok": False,
            "freshness_status": "invalid_or_unverifiable",
            "path": output_rel,
            "expected_digest": expected_digest,
            "actual_digest": actual_digest,
            "reason": "Dashboard HTML is missing required structure, contains a script tag, or lacks a valid 64-hex data-source-digest",
        }

    if actual_digest != expected_digest:
        return {
            "ok": False,
            "freshness_status": "stale",
            "path": output_rel,
            "expected_digest": expected_digest,
            "actual_digest": actual_digest,
            "reason": f"Dashboard snapshot is stale (digest {actual_digest[:12]} != expected {expected_digest[:12]})",
        }

    if raw_text != expected_html:
        return {
            "ok": False,
            "freshness_status": "invalid_or_unverifiable",
            "path": output_rel,
            "expected_digest": expected_digest,
            "actual_digest": actual_digest,
            "reason": "Dashboard HTML content does not match deterministic rendering for its declared data-source-digest",
        }

    return {
        "ok": True,
        "freshness_status": "current",
        "path": output_rel,
        "expected_digest": expected_digest,
        "actual_digest": actual_digest,
        "reason": "Dashboard snapshot is current for its declared portable input scope",
    }


def render_dashboard_only(
    root: Path,
    *,
    output: str | None = None,
    commit_ref: str | None = None,
) -> dict[str, Any]:
    """Read-only deterministic render of one pinned committed Git commit without writing to disk."""
    root_real = root.resolve(strict=True)
    output_rel, _ = _resolve_output_rel(root_real, output)
    snapshot = collect_dashboard_snapshot(
        root_real,
        output_rel=output_rel,
        git_root=None,
        allow_staged_materialized=False,
        commit_ref=commit_ref,
    )
    if not snapshot["inventory_complete"]:
        raise bc.BrainError("Cannot render dashboard snapshot while committed inventory is incomplete")
    rendered = render_dashboard_html(snapshot)
    return {
        "ok": True,
        "status": "rendered",
        "path": output_rel,
        "source_digest": snapshot["source_digest"],
        "renderer_version": snapshot["renderer_version"],
        "input_scope_version": snapshot["input_scope_version"],
        "bytes": len(rendered.encode("utf-8")),
        "overview": snapshot["overview"],
        "html": rendered,
    }


def generate_dashboard(
    root: Path,
    *,
    output: str | None = None,
    commit_ref: str | None = None,
) -> dict[str, Any]:
    """Generate and atomically write the deterministic offline dashboard snapshot to dashboard/index.html."""
    root_real = root.resolve(strict=True)
    output_rel, _ = _resolve_output_rel(root_real, output)
    snapshot = collect_dashboard_snapshot(
        root_real,
        output_rel=output_rel,
        git_root=None,
        allow_staged_materialized=False,
        commit_ref=commit_ref,
    )
    if not snapshot["inventory_complete"]:
        raise bc.BrainError("Cannot generate dashboard snapshot while committed inventory is incomplete")
    rendered = render_dashboard_html(snapshot)
    bc.atomic_write_within_root(root_real, output_rel, rendered.encode("utf-8"))
    return {
        "ok": True,
        "status": "generated",
        "path": output_rel,
        "source_digest": snapshot["source_digest"],
        "renderer_version": snapshot["renderer_version"],
        "input_scope_version": snapshot["input_scope_version"],
        "bytes": len(rendered.encode("utf-8")),
        "overview": snapshot["overview"],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="SecondBrain deterministic offline checkpoint dashboard generator and freshness verifier"
    )
    parser.add_argument("--root", type=Path, default=None, help="Override workspace root directory")
    parser.add_argument(
        "--git-root",
        type=Path,
        default=None,
        help="Optional Git repository root for --check validation of a materialized staged candidate tree (--check only)",
    )
    parser.add_argument(
        "--commit",
        default=None,
        help="Optional pinned Git commit OID/ref to render or verify (default: HEAD)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help=f"Output HTML path (restricted strictly to {DASHBOARD_REL_PATH})",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Read-only freshness verification (distinguishes missing, current, stale, invalid_or_unverifiable)",
    )
    parser.add_argument(
        "--render-only",
        action="store_true",
        help="Read-only render from committed Git HEAD without writing to disk (returns HTML in --json mode)",
    )
    parser.add_argument("--json", action="store_true", help="Emit deterministic JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = args.root.resolve() if args.root else bc.default_repo_root()
    git_root = args.git_root.resolve() if args.git_root else None
    try:
        if git_root is not None and not args.check:
            raise bc.BrainError("--git-root is restricted strictly to --check validation")
        if args.check:
            res = check_dashboard_freshness(root, output=args.output, git_root=git_root, commit_ref=args.commit)
            if args.json:
                print(json.dumps(res, indent=2, sort_keys=True))
            else:
                print(f"Dashboard check : {res['freshness_status']} ({res['path']})")
                print(f"Detail          : {res['reason']}")
            return 0 if res["ok"] else 1

        if args.render_only:
            res = render_dashboard_only(root, output=args.output, commit_ref=args.commit)
            if args.json:
                print(json.dumps(res, indent=2, sort_keys=True))
            else:
                sys.stdout.write(res["html"])
            return 0

        res = generate_dashboard(root, output=args.output, commit_ref=args.commit)
        if args.json:
            print(json.dumps(res, indent=2, sort_keys=True))
        else:
            print(f"Dashboard generated : {res['path']} ({res['bytes']:,} bytes)")
            print(f"Source digest       : {res['source_digest']}")
        return 0
    except (bc.BrainError, OSError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
