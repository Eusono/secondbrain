#!/usr/bin/env python3
"""SecondBrain Verified-Prefix Portable OMP Session Ledger.

Clean-room Python 3.11+ stdlib implementation providing:
- Narrow, verified local OMP session store discovery (top-level sessions launched from
  the canonical Brain root; never crawls `$HOME`, never falls back to most-recent mtime)
- Safe `dir_fd` / `O_NOFOLLOW` regular-file inspection bound to open file descriptors
- Full native session ID validation, duplicate-ID conflict detection, foreign-workspace
  and bucket-collision rejection, companion edit-log and subagent exclusion
- Exact raw-prefix SHA-256 verification (byte 0..offset at a complete JSONL record;
  never weakens verification for mutable title slots or checkpoint-closing tails)
- Content-addressed immutable portable review receipts (`state/session-reviews/<sha256>.json`)
  and non-acknowledging pending observations (`state/session-observations/<sha256>.json`)
- Committed-only acknowledgement verification against Git `HEAD` ancestry (detecting
  uncommitted/staged receipts, missing/unreachable knowledge commits, receipt-only
  cherry-picks, rewritten history, and shallow-clone limitations)
- Cross-machine receipt DAG reconciliation (never auto-picking greatest offset or newest
  timestamp; falling back to last proven common boundary on divergence)
- Strictly read-only status inspection (never initializes `state/workspace.json` or
  creates `local/` side effects during read-only status/audit calls)
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import uuid
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

sys.dont_write_bytecode = True
_META_DIR = Path(__file__).resolve().parent
if str(_META_DIR) not in sys.path:
    sys.path.insert(0, str(_META_DIR))

import brain_common as bc  # noqa: E402

SOURCE_NAMESPACE_OMP = "omp"
ALLOWED_SOURCE_NAMESPACES = frozenset({SOURCE_NAMESPACE_OMP})
SUPPORTED_OMP_SESSION_VERSIONS = frozenset({1, 2, 3})
ALLOWED_REVIEW_OUTCOMES = frozenset({"persisted", "no_new_knowledge", "correction_rereview"})
ALLOWED_GIT_OBJECT_FORMATS = frozenset({"sha1", "sha256"})
BINDINGS_SCHEMA_VERSION = 1

RECEIPT_ALLOWED_KEYS = frozenset(
    {
        "schema_version",
        "record_type",
        "prefix_format_version",
        "workspace_id",
        "source_namespace",
        "session_id",
        "previous_receipt_sha256",
        "previous_boundary",
        "reviewed_boundary",
        "knowledge_commit",
        "git_object_format",
        "review_outcome",
        "reconciled_receipt_sha256s",
    }
)

RECEIPT_REQUIRED_KEYS = frozenset(
    {
        "schema_version",
        "record_type",
        "prefix_format_version",
        "workspace_id",
        "source_namespace",
        "session_id",
        "previous_receipt_sha256",
        "previous_boundary",
        "reviewed_boundary",
        "knowledge_commit",
        "git_object_format",
        "review_outcome",
    }
)

OBSERVATION_ALLOWED_KEYS = frozenset(
    {
        "schema_version",
        "record_type",
        "prefix_format_version",
        "workspace_id",
        "source_namespace",
        "session_id",
        "observed_boundary",
    }
)

BOUNDARY_ALLOWED_KEYS = frozenset({"byte_offset", "prefix_sha256"})

EXCLUDED_DIRECT_FILENAMES = frozenset(
    {
        "changes.jsonl",
        "edits.jsonl",
        "edit.jsonl",
    }
)

EXCLUDED_DIRECT_SUFFIXES = (
    ".edit.jsonl",
    ".edits.jsonl",
    ".changes.jsonl",
    ".subagent.jsonl",
    ".edit.log",
)

TRUST_LIMITING_RECORD_TYPES = frozenset(
    {
        "compaction",
        "externalization",
        "externalized",
        "truncation",
        "branch_summary",
    }
)

SUBAGENT_HEADER_BOOL_KEYS = ("isSubagent", "subagent", "is_subagent")
SUBAGENT_HEADER_STR_KEYS = ("parentTask", "parentTaskId", "subagentId", "agentRole", "taskId")
BUCKET_ENCODE_RE = re.compile(r"[/\\:]")


class LedgerError(bc.BrainError):
    """Raised on session ledger operational or validation failures."""


@dataclass(frozen=True)
class PrefixBoundary:
    byte_offset: int
    prefix_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "byte_offset": self.byte_offset,
            "prefix_sha256": self.prefix_sha256,
        }


@dataclass(frozen=True)
class TranscriptInspection:
    path: Path
    filename: str
    dev: int
    ino: int
    file_size: int
    session_id: str
    cwd: str
    format_version: int | None
    has_title_slot: bool
    parent_session: str | None
    valid_jsonl_offset: int
    valid_jsonl_sha256: str
    trusted_offset: int
    trusted_sha256: str
    record_count: int
    has_torn_tail: bool
    malformed_at_offset: int | None
    trust_limit_reasons: tuple[str, ...]
    is_current_env_session: bool = False
    is_fork: bool = False
    raw_header_cwd: str = ""
    cross_root_rebound: bool = False
@dataclass(frozen=True)
class DiscoveryResult:
    store_status: str
    discovery_complete: bool
    store_path: Path | None
    sessions: dict[str, TranscriptInspection]
    duplicate_session_ids: dict[str, list[str]]
    excluded_counts: dict[str, int]
    warnings: list[str]
    errors: list[str]
    current_session_id: str | None = None
    env_validation_note: str | None = None


@dataclass(frozen=True)
class ParsedReceipt:
    digest: str
    rel_path: str
    source_layer: str  # "committed" | "staged" | "worktree"
    payload: dict[str, Any]
    workspace_id: str
    source_namespace: str
    session_id: str
    previous_receipt_sha256: str | None
    previous_boundary: PrefixBoundary | None
    reviewed_boundary: PrefixBoundary
    knowledge_commit: str
    git_object_format: str
    review_outcome: str
    reconciled_receipt_sha256s: tuple[str, ...] = ()


@dataclass(frozen=True)
class ParsedObservation:
    digest: str
    rel_path: str
    source_layer: str  # "committed" | "staged" | "worktree"
    payload: dict[str, Any]
    workspace_id: str
    source_namespace: str
    session_id: str
    observed_boundary: PrefixBoundary


@dataclass(frozen=True)
class VerifiedReceiptChain:
    session_key: str
    source_namespace: str
    session_id: str
    verified_receipts: dict[str, ParsedReceipt]
    unverified_receipts: dict[str, str]  # digest -> reason
    tips: list[str]
    common_boundary: PrefixBoundary | None
    effective_tip_digest: str | None
    effective_boundary: PrefixBoundary | None
    has_conflict: bool
    conflict_reasons: list[str]
    all_boundaries: frozenset[PrefixBoundary]


def _is_real_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_uuidv4(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return str(parsed) == value and parsed.int != 0 and parsed.version == 4


def _is_valid_session_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if not value or value != value.strip() or len(value) > 256:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    for ch in value:
        if ord(ch) < 32 or ord(ch) == 127 or ch in ("/", "\\", "\x00"):
            return False
    return True

def _validate_boundary_dict(obj: Any, field_name: str) -> tuple[PrefixBoundary | None, list[str]]:
    if not isinstance(obj, dict):
        return None, [f"{field_name} must be a JSON object"]
    extra = set(obj.keys()) - BOUNDARY_ALLOWED_KEYS
    if extra:
        return None, [f"{field_name} contains unsupported keys: {sorted(extra)}"]
    offset = obj.get("byte_offset")
    digest = obj.get("prefix_sha256")
    errors: list[str] = []
    if not _is_real_int(offset) or offset <= 0:
        errors.append(f"{field_name}.byte_offset must be a positive integer")
    if not isinstance(digest, str) or not bc.HEX64_RE.match(digest):
        errors.append(f"{field_name}.prefix_sha256 must be a 64-char lowercase hex SHA-256")
    if errors:
        return None, errors
    return PrefixBoundary(byte_offset=int(offset), prefix_sha256=str(digest)), []


def validate_receipt_payload(
    raw_bytes: bytes,
    expected_digest: str | None = None,
    *,
    expected_workspace_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    """Strictly validate a portable review receipt JSON payload and its content-addressed digest."""
    errors: list[str] = []
    try:
        text = raw_bytes.decode("utf-8")
        data = json.loads(text)
    except (UnicodeDecodeError, ValueError) as exc:
        return None, None, [f"Invalid UTF-8/JSON receipt: {exc}"]

    if not isinstance(data, dict):
        return None, None, ["Receipt must be a JSON object"]

    keys = set(data.keys())
    missing = RECEIPT_REQUIRED_KEYS - keys
    extra = keys - RECEIPT_ALLOWED_KEYS
    if missing:
        errors.append(f"Receipt missing required keys: {sorted(missing)}")
    if extra:
        errors.append(f"Receipt contains forbidden/unsupported keys: {sorted(extra)}")
    if errors:
        return None, None, errors

    if not _is_real_int(data.get("schema_version")) or data["schema_version"] != bc.RECEIPT_SCHEMA_VERSION:
        errors.append(f"Receipt schema_version must be integer {bc.RECEIPT_SCHEMA_VERSION}")
    if data.get("record_type") != "session_review_receipt":
        errors.append("Receipt record_type must be 'session_review_receipt'")
    if not _is_real_int(data.get("prefix_format_version")) or data["prefix_format_version"] != bc.PREFIX_FORMAT_VERSION:
        errors.append(f"Receipt prefix_format_version must be integer {bc.PREFIX_FORMAT_VERSION}")

    ws_id = data.get("workspace_id")
    if not _is_valid_uuidv4(ws_id):
        errors.append("Receipt workspace_id must be a canonical lowercase UUIDv4")
    elif expected_workspace_id is not None and ws_id != expected_workspace_id:
        errors.append(f"Receipt workspace_id {ws_id!r} conflicts with workspace {expected_workspace_id!r}")

    ns = data.get("source_namespace")
    if not isinstance(ns, str) or ns not in ALLOWED_SOURCE_NAMESPACES:
        errors.append(f"Receipt source_namespace must be one of {sorted(ALLOWED_SOURCE_NAMESPACES)}")

    sid = data.get("session_id")
    if not _is_valid_session_id(sid):
        errors.append("Receipt session_id must be a non-empty valid native session identifier")

    prev_sha = data.get("previous_receipt_sha256")
    prev_bnd_raw = data.get("previous_boundary")
    prev_bnd: PrefixBoundary | None = None
    if prev_sha is None:
        if prev_bnd_raw is not None:
            errors.append("Genesis receipt (previous_receipt_sha256=null) must have previous_boundary=null")
    else:
        if not isinstance(prev_sha, str) or not bc.HEX64_RE.match(prev_sha):
            errors.append("Receipt previous_receipt_sha256 must be null or 64-char lowercase hex SHA-256")
        if prev_bnd_raw is None:
            errors.append("Chained receipt with previous_receipt_sha256 must include previous_boundary")
        else:
            prev_bnd, b_errs = _validate_boundary_dict(prev_bnd_raw, "previous_boundary")
            errors.extend(b_errs)

    rev_bnd, r_errs = _validate_boundary_dict(data.get("reviewed_boundary"), "reviewed_boundary")
    errors.extend(r_errs)

    outcome = data.get("review_outcome")
    if not isinstance(outcome, str) or outcome not in ALLOWED_REVIEW_OUTCOMES:
        errors.append(f"Receipt review_outcome must be one of {sorted(ALLOWED_REVIEW_OUTCOMES)}")

    if prev_bnd is not None and rev_bnd is not None and outcome in ("persisted", "no_new_knowledge"):
        if rev_bnd.byte_offset < prev_bnd.byte_offset:
            errors.append(
                f"Monotonic receipt cannot rewind byte_offset ({rev_bnd.byte_offset} < {prev_bnd.byte_offset})"
            )
        elif rev_bnd.byte_offset == prev_bnd.byte_offset and rev_bnd.prefix_sha256 != prev_bnd.prefix_sha256:
            errors.append(
                "Changed prefix at identical offset must use review_outcome='correction_rereview'"
            )
        elif rev_bnd.byte_offset == prev_bnd.byte_offset and "reconciled_receipt_sha256s" not in data:
            errors.append(
                "Receipt must advance byte_offset beyond previous_boundary unless reconciling competing tips"
            )

    if "reconciled_receipt_sha256s" in data:
        rec_list = data["reconciled_receipt_sha256s"]
        if (
            not isinstance(rec_list, list)
            or not rec_list
            or not all(isinstance(x, str) and bc.HEX64_RE.match(x) for x in rec_list)
            or rec_list != sorted(set(rec_list))
        ):
            errors.append(
                "reconciled_receipt_sha256s must be a non-empty sorted deduplicated list of 64-hex SHA-256 digests"
            )
        elif prev_sha is not None and prev_sha in rec_list:
            errors.append("reconciled_receipt_sha256s must not duplicate previous_receipt_sha256")

    obj_fmt = data.get("git_object_format")
    if not isinstance(obj_fmt, str) or obj_fmt not in ALLOWED_GIT_OBJECT_FORMATS:
        errors.append(f"Receipt git_object_format must be one of {sorted(ALLOWED_GIT_OBJECT_FORMATS)}")
    else:
        kc = data.get("knowledge_commit")
        if not bc.is_valid_git_oid(kc, obj_fmt):
            errors.append(f"Receipt knowledge_commit must be a valid full {obj_fmt} commit OID")

    if errors:
        return None, None, errors
    try:
        canonical_bytes = bc.canonical_json_bytes(data)
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        return None, None, [f"Cannot canonically serialize receipt: {exc}"]
    actual_digest = bc.sha256_bytes(canonical_bytes)
    if raw_bytes != canonical_bytes:
        errors.append("Receipt file bytes do not match canonical serialized JSON representation")
    if expected_digest is not None and actual_digest != expected_digest:
        errors.append(
            f"Receipt content digest {actual_digest} does not match filename digest {expected_digest}"
        )
    if prev_sha is not None and prev_sha == actual_digest:
        errors.append("Receipt previous_receipt_sha256 cannot reference itself")
    if errors:
        return None, actual_digest, errors
    return data, actual_digest, []


def validate_observation_payload(
    raw_bytes: bytes,
    expected_digest: str | None = None,
    *,
    expected_workspace_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    """Strictly validate a portable non-acknowledging pending observation JSON payload."""
    errors: list[str] = []
    try:
        text = raw_bytes.decode("utf-8")
        data = json.loads(text)
    except (UnicodeDecodeError, ValueError) as exc:
        return None, None, [f"Invalid UTF-8/JSON observation: {exc}"]

    if not isinstance(data, dict):
        return None, None, ["Observation must be a JSON object"]

    keys = set(data.keys())
    missing = OBSERVATION_ALLOWED_KEYS - keys
    extra = keys - OBSERVATION_ALLOWED_KEYS
    if missing:
        errors.append(f"Observation missing required keys: {sorted(missing)}")
    if extra:
        errors.append(f"Observation contains forbidden/unsupported keys: {sorted(extra)}")
    if errors:
        return None, None, errors

    if not _is_real_int(data.get("schema_version")) or data["schema_version"] != bc.OBSERVATION_SCHEMA_VERSION:
        errors.append(f"Observation schema_version must be integer {bc.OBSERVATION_SCHEMA_VERSION}")
    if data.get("record_type") != "session_pending_observation":
        errors.append("Observation record_type must be 'session_pending_observation'")
    if not _is_real_int(data.get("prefix_format_version")) or data["prefix_format_version"] != bc.PREFIX_FORMAT_VERSION:
        errors.append(f"Observation prefix_format_version must be integer {bc.PREFIX_FORMAT_VERSION}")

    ws_id = data.get("workspace_id")
    if not _is_valid_uuidv4(ws_id):
        errors.append("Observation workspace_id must be a canonical lowercase UUIDv4")
    elif expected_workspace_id is not None and ws_id != expected_workspace_id:
        errors.append(f"Observation workspace_id {ws_id!r} conflicts with workspace {expected_workspace_id!r}")

    ns = data.get("source_namespace")
    if not isinstance(ns, str) or ns not in ALLOWED_SOURCE_NAMESPACES:
        errors.append(f"Observation source_namespace must be one of {sorted(ALLOWED_SOURCE_NAMESPACES)}")

    sid = data.get("session_id")
    if not _is_valid_session_id(sid):
        errors.append("Observation session_id must be a non-empty valid native session identifier")

    _, b_errs = _validate_boundary_dict(data.get("observed_boundary"), "observed_boundary")
    errors.extend(b_errs)

    if errors:
        return None, None, errors

    try:
        canonical_bytes = bc.canonical_json_bytes(data)
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        return None, None, [f"Cannot canonically serialize observation: {exc}"]
    actual_digest = bc.sha256_bytes(canonical_bytes)
    if raw_bytes != canonical_bytes:
        errors.append("Observation file bytes do not match canonical serialized JSON representation")
    if expected_digest is not None and actual_digest != expected_digest:
        errors.append(
            f"Observation content digest {actual_digest} does not match filename digest {expected_digest}"
        )
    if errors:
        return None, actual_digest, errors
    return data, actual_digest, []


def build_receipt_payload(
    *,
    workspace_id: str,
    source_namespace: str,
    session_id: str,
    previous_receipt_sha256: str | None,
    previous_boundary: PrefixBoundary | None,
    reviewed_boundary: PrefixBoundary,
    knowledge_commit: str,
    git_object_format: str,
    review_outcome: str,
    reconciled_receipt_sha256s: Sequence[str] = (),
) -> tuple[dict[str, Any], str, bytes]:
    """Construct, validate, and content-address an immutable review receipt."""
    payload: dict[str, Any] = {
        "schema_version": bc.RECEIPT_SCHEMA_VERSION,
        "record_type": "session_review_receipt",
        "prefix_format_version": bc.PREFIX_FORMAT_VERSION,
        "workspace_id": workspace_id,
        "source_namespace": source_namespace,
        "session_id": session_id,
        "previous_receipt_sha256": previous_receipt_sha256,
        "previous_boundary": previous_boundary.to_dict() if previous_boundary is not None else None,
        "reviewed_boundary": reviewed_boundary.to_dict(),
        "knowledge_commit": knowledge_commit,
        "git_object_format": git_object_format,
        "review_outcome": review_outcome,
    }
    if reconciled_receipt_sha256s:
        payload["reconciled_receipt_sha256s"] = sorted(set(reconciled_receipt_sha256s))
    raw = bc.canonical_json_bytes(payload)
    digest = bc.sha256_bytes(raw)
    validated, _, errs = validate_receipt_payload(raw, expected_digest=digest, expected_workspace_id=workspace_id)
    if errs or validated is None:
        raise LedgerError(f"Constructed invalid receipt payload: {'; '.join(errs)}")
    return validated, digest, raw


def build_observation_payload(
    *,
    workspace_id: str,
    source_namespace: str,
    session_id: str,
    observed_boundary: PrefixBoundary,
) -> tuple[dict[str, Any], str, bytes]:
    """Construct, validate, and content-address an immutable non-acknowledging observation."""
    payload: dict[str, Any] = {
        "schema_version": bc.OBSERVATION_SCHEMA_VERSION,
        "record_type": "session_pending_observation",
        "prefix_format_version": bc.PREFIX_FORMAT_VERSION,
        "workspace_id": workspace_id,
        "source_namespace": source_namespace,
        "session_id": session_id,
        "observed_boundary": observed_boundary.to_dict(),
    }
    raw = bc.canonical_json_bytes(payload)
    digest = bc.sha256_bytes(raw)
    validated, _, errs = validate_observation_payload(raw, expected_digest=digest, expected_workspace_id=workspace_id)
    if errs or validated is None:
        raise LedgerError(f"Constructed invalid observation payload: {'; '.join(errs)}")
    return validated, digest, raw


def _parse_receipt_model(raw_bytes: bytes, rel_path: str, source_layer: str, expected_workspace_id: str | None) -> tuple[ParsedReceipt | None, list[str]]:
    stem = Path(rel_path).stem
    if not bc.HEX64_RE.match(stem) or Path(rel_path).suffix != ".json":
        return None, [f"Receipt filename must be '<64-hex>.json': {rel_path}"]
    data, digest, errs = validate_receipt_payload(raw_bytes, expected_digest=stem, expected_workspace_id=expected_workspace_id)
    if errs or data is None or digest is None:
        return None, errs
    prev_b = None
    if data["previous_boundary"] is not None:
        prev_b = PrefixBoundary(
            byte_offset=int(data["previous_boundary"]["byte_offset"]),
            prefix_sha256=str(data["previous_boundary"]["prefix_sha256"]),
        )
    rev_b = PrefixBoundary(
        byte_offset=int(data["reviewed_boundary"]["byte_offset"]),
        prefix_sha256=str(data["reviewed_boundary"]["prefix_sha256"]),
    )
    reconciled = tuple(data.get("reconciled_receipt_sha256s", ()))
    return (
        ParsedReceipt(
            digest=digest,
            rel_path=rel_path,
            source_layer=source_layer,
            payload=data,
            workspace_id=str(data["workspace_id"]),
            source_namespace=str(data["source_namespace"]),
            session_id=str(data["session_id"]),
            previous_receipt_sha256=data["previous_receipt_sha256"],
            previous_boundary=prev_b,
            reviewed_boundary=rev_b,
            knowledge_commit=str(data["knowledge_commit"]),
            git_object_format=str(data["git_object_format"]),
            review_outcome=str(data["review_outcome"]),
            reconciled_receipt_sha256s=reconciled,
        ),
        [],
    )


def _parse_observation_model(raw_bytes: bytes, rel_path: str, source_layer: str, expected_workspace_id: str | None) -> tuple[ParsedObservation | None, list[str]]:
    stem = Path(rel_path).stem
    if not bc.HEX64_RE.match(stem) or Path(rel_path).suffix != ".json":
        return None, [f"Observation filename must be '<64-hex>.json': {rel_path}"]
    data, digest, errs = validate_observation_payload(raw_bytes, expected_digest=stem, expected_workspace_id=expected_workspace_id)
    if errs or data is None or digest is None:
        return None, errs
    obs_b = PrefixBoundary(
        byte_offset=int(data["observed_boundary"]["byte_offset"]),
        prefix_sha256=str(data["observed_boundary"]["prefix_sha256"]),
    )
    return (
        ParsedObservation(
            digest=digest,
            rel_path=rel_path,
            source_layer=source_layer,
            payload=data,
            workspace_id=str(data["workspace_id"]),
            source_namespace=str(data["source_namespace"]),
            session_id=str(data["session_id"]),
            observed_boundary=obs_b,
        ),
        [],
    )


def _candidate_bucket_names(root_raw: Path, root_real: Path, home_real: Path) -> list[str]:
    """Compute narrow candidate OMP session bucket names for canonical Brain root only."""
    names: list[str] = []

    def _add(name: str) -> None:
        if name and name not in names:
            names.append(name)

    candidate_paths: list[Path] = []
    for p in (root_real, root_raw):
        if p not in candidate_paths:
            candidate_paths.append(p)
        # On macOS, OMP normalizes `/private/tmp/...` and `/private/var/...` to `/tmp/...` and `/var/...`.
        if sys.platform == "darwin":
            posix = p.as_posix()
            for priv_pfx, alias_pfx in (("/private/tmp", "/tmp"), ("/private/var", "/var")):
                if posix == priv_pfx or posix.startswith(priv_pfx + "/"):
                    alias_p = Path(alias_pfx + posix[len(priv_pfx) :])
                    if alias_p not in candidate_paths:
                        candidate_paths.append(alias_p)

    for candidate in candidate_paths:
        if candidate == home_real:
            _add("-")
        elif candidate.is_relative_to(home_real):
            rel = candidate.relative_to(home_real).as_posix()
            if rel and rel != ".":
                _add(f"-{BUCKET_ENCODE_RE.sub('-', rel)}")
        abs_stripped = candidate.as_posix().strip("/")
        if abs_stripped:
            # Current OMP single-dash absolute format (`-<path>`) and legacy double-dash format (`--<path>--`).
            _add(f"-{BUCKET_ENCODE_RE.sub('-', abs_stripped)}")
            _add(f"--{BUCKET_ENCODE_RE.sub('-', abs_stripped)}--")
    return names

def _resolve_omp_store_root(
    explicit_store: Path | None,
    env: Mapping[str, str],
) -> tuple[Path | None, str, str | None]:
    """Return `(store_root_or_None, status, reason)`.

    Never crawls `$HOME`. Reports custom/unsupported agent directories honestly.
    """
    if explicit_store is not None:
        raw_store = explicit_store.expanduser()
    elif env.get("SECONDBRAIN_OMP_SESSIONS_DIR"):
        raw_store = Path(env["SECONDBRAIN_OMP_SESSIONS_DIR"]).expanduser()
    else:
        custom_agent_dir = env.get("OMP_CODING_AGENT_DIR") or env.get("PI_CODING_AGENT_DIR")
        default_agent_dir = Path.home() / ".omp" / "agent"
        if custom_agent_dir:
            custom_path = Path(custom_agent_dir).expanduser()
            try:
                same_default = custom_path.resolve(strict=False) == default_agent_dir.resolve(strict=False)
            except OSError:
                same_default = False
            if not same_default:
                return (
                    None,
                    "unsupported_custom_store",
                    "Custom OMP/PI agent directory is configured outside the standard ~/.omp/agent/sessions store; "
                    "pass --omp-sessions-dir explicitly after verifying the store layout.",
                )
        raw_store = default_agent_dir / "sessions"

    if os.name == "nt":
        from brain_search_windows import guarded_directory
        try:
            with guarded_directory(raw_store.absolute()) as store:
                return store, "verified", None
        except (bc.PathSafetyError, NotADirectoryError) as exc:
            return raw_store, "unsafe_symlink_store", f"Unsafe OMP session store path: {exc}"
        except FileNotFoundError:
            return raw_store, "store_unavailable", "OMP session store directory does not exist"
        except PermissionError:
            return raw_store, "permission_denied", "Permission denied accessing OMP session store"
        except OSError as exc:
            return raw_store, "store_unavailable", f"Cannot open OMP session store: {exc}"

    if not os.path.lexists(raw_store):
        return raw_store, "store_unavailable", "OMP session store directory does not exist"
    try:
        st_l = os.lstat(raw_store)
    except PermissionError:
        return raw_store, "permission_denied", "Permission denied accessing OMP session store"
    except OSError as exc:
        return raw_store, "store_unavailable", f"Cannot stat OMP session store: {exc}"
    if stat.S_ISLNK(st_l.st_mode):
        return raw_store, "unsafe_symlink_store", "OMP session store path is a symlink and was rejected"
    if not stat.S_ISDIR(st_l.st_mode):
        return raw_store, "invalid_store", "OMP session store path is not a directory"
    try:
        os.listdir(raw_store)
    except PermissionError:
        return raw_store, "permission_denied", "Permission denied listing OMP session store"
    except OSError as exc:
        return raw_store, "store_unavailable", f"Cannot read OMP session store: {exc}"
    return raw_store.resolve(strict=True), "verified", None


def _is_excluded_direct_filename(name: str) -> bool:
    if name.startswith("."):
        return True
    low = name.lower()
    if not low.endswith(".jsonl"):
        return True
    if low in EXCLUDED_DIRECT_FILENAMES:
        return True
    return any(low.endswith(sfx) for sfx in EXCLUDED_DIRECT_SUFFIXES)

def _open_bucket_dir_fd(store_real: Path, bucket_name: str) -> tuple[int | None, str | None]:
    """Open direct child bucket directory inside `store_real` using O_DIRECTORY | O_NOFOLLOW."""
    if "/" in bucket_name or "\\" in bucket_name or bucket_name in ("", ".", ".."):
        return None, "invalid_bucket_name"
    dir_flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        dir_flags |= os.O_DIRECTORY
    step_flags = dir_flags
    if hasattr(os, "O_NOFOLLOW"):
        step_flags |= os.O_NOFOLLOW
    try:
        store_fd = os.open(str(store_real), dir_flags)
    except PermissionError:
        return None, "permission_denied"
    except OSError as exc:
        return None, f"open_store_error: {exc}"
    try:
        try:
            bucket_fd = os.open(bucket_name, step_flags, dir_fd=store_fd)
            return bucket_fd, None
        except FileNotFoundError:
            return None, "missing"
        except PermissionError:
            return None, "permission_denied"
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                return None, "unsafe_symlink"
            return None, f"open_bucket_error: {exc}"
    finally:
        os.close(store_fd)


def _read_all_from_fd(fd: int) -> bytes:
    """Read entire file contents starting at offset 0 from an already-open file descriptor."""
    os.lseek(fd, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _inspect_transcript_bytes(
    raw: bytes,
    st: os.stat_result,
    *,
    path: Path,
    root_real: Path,
    is_current_env_session: bool = False,
    allowed_header_cwd: str | None = None,
    allow_any_valid_cwd: bool = False,
) -> tuple[TranscriptInspection | None, str | None]:
    """Inspect an exact transcript byte snapshot bound to a validated regular file descriptor."""
    file_size = len(raw)
    if file_size == 0:
        return None, "empty_transcript"
    lines: list[tuple[int, int, bytes, bool]] = []
    pos = 0
    while pos < file_size:
        nl = raw.find(b"\n", pos)
        if nl == -1:
            lines.append((pos, file_size, raw[pos:], False))
            break
        end = nl + 1
        lines.append((pos, end, raw[pos:end], True))
        pos = end

    # Parse header (either line 1 == session, or line 1 == title + line 2 == session).
    header_obj: dict[str, Any] | None = None
    header_line_idx = -1
    has_title_slot = False

    def _parse_json_line(line_bytes: bytes) -> dict[str, Any] | None:
        try:
            obj = json.loads(line_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        return obj if isinstance(obj, dict) else None

    if not lines[0][3]:
        return None, "malformed_header_torn"
    first_obj = _parse_json_line(lines[0][2])
    if first_obj is None:
        return None, "malformed_header"

    if first_obj.get("type") == "session":
        header_obj = first_obj
        header_line_idx = 0
    elif first_obj.get("type") == "title":
        has_title_slot = True
        if len(lines) < 2 or not lines[1][3]:
            return None, "missing_session_header"
        second_obj = _parse_json_line(lines[1][2])
        if second_obj is None or second_obj.get("type") != "session":
            return None, "missing_session_header"
        header_obj = second_obj
        header_line_idx = 1
    else:
        return None, "not_session_transcript"

    # Reject subagent transcripts explicitly.
    for bkey in SUBAGENT_HEADER_BOOL_KEYS:
        if header_obj.get(bkey) is True:
            return None, "subagent_excluded"
    for skey in SUBAGENT_HEADER_STR_KEYS:
        if header_obj.get(skey):
            return None, "subagent_excluded"
    if str(header_obj.get("role", "")).lower() == "subagent" or str(header_obj.get("kind", "")).lower() == "subagent":
        return None, "subagent_excluded"

    # Validate workspace cwd strictly equals canonical Brain root (defeats bucket collisions),
    # unless an explicit verified cross-root binding authorizes `allowed_header_cwd` (or rebind pre-check).
    raw_cwd = header_obj.get("cwd")
    if not isinstance(raw_cwd, str) or not raw_cwd or "\x00" in raw_cwd:
        return None, "missing_workspace_cwd"
    try:
        raw_cwd.encode("utf-8")
        cwd_path = Path(raw_cwd)
        if not cwd_path.is_absolute():
            return None, "non_absolute_cwd"
        cwd_real = cwd_path.resolve(strict=False)
    except (OSError, ValueError, UnicodeEncodeError):
        return None, "invalid_cwd"
    if allowed_header_cwd is not None:
        if raw_cwd != allowed_header_cwd:
            return None, "foreign_workspace"
    elif not allow_any_valid_cwd:
        if cwd_real != root_real:
            try:
                same_ws = os.path.samefile(cwd_real, root_real)
            except OSError:
                same_ws = False
            if not same_ws:
                return None, "foreign_workspace"
    session_id = header_obj.get("id")
    if not _is_valid_session_id(session_id):
        return None, "invalid_session_id"

    # Validate supported format version.
    fmt_ver_raw = header_obj.get("version")
    fmt_ver: int | None = None
    trust_reasons: list[str] = []
    if fmt_ver_raw is not None:
        if not _is_real_int(fmt_ver_raw) or int(fmt_ver_raw) not in SUPPORTED_OMP_SESSION_VERSIONS:
            return None, f"unsupported_format_version:{fmt_ver_raw}"
        fmt_ver = int(fmt_ver_raw)

    parent_session = header_obj.get("parentSession")
    if parent_session is not None and not isinstance(parent_session, str):
        parent_session = None

    # Walk all records from byte 0, hashing exact raw prefix bytes verbatim.
    # Never skip line 1 (mutable title slot) — conservative prefix integrity is required.
    valid_hasher = hashlib.sha256()
    trusted_hasher = hashlib.sha256()
    valid_jsonl_offset = 0
    trusted_offset = 0
    trust_broken = False
    has_torn_tail = False
    malformed_at_offset: int | None = None
    record_count = 0

    seen_record_ids: set[str] = set()
    parent_children: dict[str, int] = {}
    root_record_count = 0
    for idx, (start_off, end_off, line_bytes, has_nl) in enumerate(lines):
        if not has_nl:
            has_torn_tail = True
            trust_broken = True
            trust_reasons.append(f"torn_jsonl_tail_at:{start_off}")
            break
        obj = _parse_json_line(line_bytes)
        if obj is None:
            malformed_at_offset = start_off
            trust_broken = True
            trust_reasons.append(f"malformed_jsonl_record_at:{start_off}")
            break

        # Detect mid-stream trust-limiting conditions before advancing trusted_offset.
        rec_type = str(obj.get("type", ""))
        if idx > header_line_idx:
            if rec_type in TRUST_LIMITING_RECORD_TYPES:
                if not trust_broken:
                    trust_broken = True
                    trust_reasons.append(f"trust_limiting_record:{rec_type}_at:{start_off}")
            elif (
                obj.get("externalized") is True
                or obj.get("truncated") is True
                or obj.get("missingContent") is True
                or obj.get("missing_content") is True
            ):
                if not trust_broken:
                    trust_broken = True
                    trust_reasons.append(f"incomplete_record_content_at:{start_off}")
            else:
                # Detect intra-transcript parentId branch ambiguity, multiple roots, malformed parentId, and duplicate record IDs.
                rec_id = obj.get("id")
                parent_id = obj.get("parentId")
                if "parentId" in obj:
                    if parent_id is None:
                        root_record_count += 1
                        if root_record_count > 1 and not trust_broken:
                            trust_broken = True
                            trust_reasons.append(f"branch_ambiguity_multiple_roots_at:{start_off}")
                    elif isinstance(parent_id, str) and parent_id:
                        if parent_id not in seen_record_ids:
                            if not trust_broken:
                                trust_broken = True
                                trust_reasons.append(f"dangling_parent_id_at:{start_off}")
                        else:
                            cnt = parent_children.get(parent_id, 0) + 1
                            parent_children[parent_id] = cnt
                            if cnt > 1 and not trust_broken:
                                trust_broken = True
                                trust_reasons.append(f"branch_ambiguity_at:{start_off}")
                    else:
                        if not trust_broken:
                            trust_broken = True
                            trust_reasons.append(f"invalid_parent_id_at:{start_off}")
                if isinstance(rec_id, str) and rec_id:
                    if rec_id in seen_record_ids and not trust_broken:
                        trust_broken = True
                        trust_reasons.append(f"duplicate_record_id_at:{start_off}")
                    seen_record_ids.add(rec_id)
        valid_hasher.update(line_bytes)
        valid_jsonl_offset = end_off
        record_count += 1
        if not trust_broken:
            trusted_hasher.update(line_bytes)
            trusted_offset = end_off
    return (
        TranscriptInspection(
            path=path,
            filename=path.name,
            dev=int(st.st_dev),
            ino=int(st.st_ino),
            file_size=file_size,
            session_id=str(session_id),
            cwd=str(cwd_real),
            format_version=fmt_ver,
            has_title_slot=has_title_slot,
            parent_session=parent_session,
            valid_jsonl_offset=valid_jsonl_offset,
            valid_jsonl_sha256=valid_hasher.hexdigest(),
            trusted_offset=trusted_offset,
            trusted_sha256=trusted_hasher.hexdigest(),
            record_count=record_count,
            has_torn_tail=has_torn_tail,
            malformed_at_offset=malformed_at_offset,
            trust_limit_reasons=tuple(trust_reasons),
            is_current_env_session=is_current_env_session,
            is_fork=bool(parent_session),
            raw_header_cwd=raw_cwd,
            cross_root_rebound=bool(allowed_header_cwd is not None),
        ),
        None,
    )


def inspect_transcript_fd(
    fd: int,
    st: os.stat_result,
    *,
    path: Path,
    root_real: Path,
    is_current_env_session: bool = False,
    allowed_header_cwd: str | None = None,
    allow_any_valid_cwd: bool = False,
) -> tuple[TranscriptInspection | None, str | None]:
    """Inspect a validated regular file descriptor for a top-level OMP transcript."""
    raw = _read_all_from_fd(fd)
    return _inspect_transcript_bytes(
        raw,
        st,
        path=path,
        root_real=root_real,
        is_current_env_session=is_current_env_session,
        allowed_header_cwd=allowed_header_cwd,
        allow_any_valid_cwd=allow_any_valid_cwd,
    )

def _matches_committed_boundary(
    raw: bytes,
    insp: TranscriptInspection,
    boundaries: Sequence[PrefixBoundary],
) -> PrefixBoundary | None:
    """Return the first committed portable `PrefixBoundary` verified byte-for-byte against `raw`, else None."""
    for bnd in boundaries:
        if (
            0 < bnd.byte_offset <= insp.file_size
            and bnd.byte_offset <= insp.valid_jsonl_offset
            and bnd.byte_offset <= insp.trusted_offset
            and raw[: bnd.byte_offset].endswith(b"\n")
            and bc.sha256_bytes(raw[: bnd.byte_offset]) == bnd.prefix_sha256
        ):
            return bnd
    return None


def _resolve_verified_cross_root_binding_for_path(
    root_real: Path,
    path: Path,
    expected_session_id: str,
    *,
    ref: str = "HEAD",
) -> tuple[str, list[PrefixBoundary]] | None:
    """Return `(original_header_cwd, committed_boundaries)` ONLY when an explicit local cross-root binding
    for `expected_session_id` matches `path`, committed `workspace_id`, and committed portable evidence in Git `ref`."""
    bindings_data, bindings_errs = load_session_bindings(root_real)
    if bindings_errs or not isinstance(bindings_data, dict):
        return None
    entry = bindings_data.get("bindings", {}).get(f"{SOURCE_NAMESPACE_OMP}:{expected_session_id}")
    if not isinstance(entry, dict) or not entry.get("cross_root_rebound"):
        return None
    orig_cwd = entry.get("original_header_cwd")
    bound_path_raw = entry.get("transcript_path")
    if not isinstance(orig_cwd, str) or not orig_cwd or not isinstance(bound_path_raw, str) or not bound_path_raw:
        return None
    try:
        bound_p = Path(bound_path_raw)
        if path != bound_p and not os.path.samefile(path, bound_p):
            return None
    except OSError:
        return None
    ws_id, ws_conflicts, boundaries_by_sid = _collect_committed_portable_boundaries(root_real, ref=ref)
    if ws_conflicts or ws_id is None or bindings_data.get("workspace_id") != ws_id:
        return None
    bnds = boundaries_by_sid.get(expected_session_id)
    if not bnds:
        return None
    return orig_cwd, bnds


def verify_transcript_boundary(
    path: Path,
    *,
    root_real: Path,
    expected_session_id: str,
    boundary: PrefixBoundary,
    allowed_header_cwd: str | None = None,
) -> tuple[bool, str, os.stat_result | None]:
    """Open `path` safely (ancestor+leaf O_NOFOLLOW + regular file) and verify exact prefix [0..byte_offset].

    For cross-root rebound transcripts, ALWAYS re-verifies the committed portable prefix proof on the SAME
    open file descriptor before accepting any requested boundary.
    """
    eff_cwd = allowed_header_cwd
    cross_root_boundaries: list[PrefixBoundary] | None = None
    if eff_cwd is None:
        resolved_rb = _resolve_verified_cross_root_binding_for_path(root_real, path, expected_session_id)
        if resolved_rb is not None:
            eff_cwd, cross_root_boundaries = resolved_rb
    try:
        fd, st = bc.open_regular_nofollow_path(path)
    except bc.PathSafetyError as exc:
        return False, f"unsafe_transcript_path: {exc}", None
    except FileNotFoundError:
        return False, "transcript_missing", None
    except PermissionError:
        return False, "transcript_permission_denied", None
    except OSError as exc:
        return False, f"transcript_open_error: {exc}", None

    try:
        raw = _read_all_from_fd(fd)
        insp, reason = _inspect_transcript_bytes(
            raw, st, path=path, root_real=root_real, allowed_header_cwd=eff_cwd
        )
        if insp is None:
            return False, f"transcript_invalid:{reason}", st
        if insp.session_id != expected_session_id:
            return False, "session_id_mismatch", st
        if cross_root_boundaries is not None and _matches_committed_boundary(raw, insp, cross_root_boundaries) is None:
            return False, "cross_root_committed_prefix_mismatch", st
        if boundary.byte_offset <= 0 or boundary.byte_offset > insp.file_size:
            return False, "boundary_offset_out_of_range", st
        if boundary.byte_offset > insp.valid_jsonl_offset:
            return False, "boundary_crosses_malformed_or_torn_jsonl", st
        if boundary.byte_offset > insp.trusted_offset:
            return False, "boundary_crosses_trust_limited_region", st

        prefix = raw[: boundary.byte_offset]
        if not prefix.endswith(b"\n"):
            return False, "boundary_not_at_complete_jsonl_record", st
        actual_sha = bc.sha256_bytes(prefix)
        if actual_sha != boundary.prefix_sha256:
            return False, "prefix_sha256_mismatch", st
        return True, "verified", st
    finally:
        os.close(fd)

def verify_prefix_inclusion_on_source(
    path: Path,
    *,
    root_real: Path,
    expected_session_id: str,
    observed_boundary: PrefixBoundary,
    covering_boundary: PrefixBoundary,
    allowed_header_cwd: str | None = None,
) -> bool:
    """Prove via a single open-fd snapshot that `observed_boundary` is a verified trusted prefix of `covering_boundary`."""
    if observed_boundary.byte_offset > covering_boundary.byte_offset:
        return False
    eff_cwd = allowed_header_cwd
    cross_root_boundaries: list[PrefixBoundary] | None = None
    if eff_cwd is None:
        resolved_rb = _resolve_verified_cross_root_binding_for_path(root_real, path, expected_session_id)
        if resolved_rb is not None:
            eff_cwd, cross_root_boundaries = resolved_rb
    try:
        fd, st = bc.open_regular_nofollow_path(path)
    except (bc.PathSafetyError, OSError):
        return False
    try:
        raw = _read_all_from_fd(fd)
        insp, _ = _inspect_transcript_bytes(
            raw, st, path=path, root_real=root_real, allowed_header_cwd=eff_cwd
        )
        if insp is None or insp.session_id != expected_session_id:
            return False
        if cross_root_boundaries is not None and _matches_committed_boundary(raw, insp, cross_root_boundaries) is None:
            return False
        if covering_boundary.byte_offset > insp.trusted_offset:
            return False
        obs_bytes = raw[: observed_boundary.byte_offset]
        cov_bytes = raw[: covering_boundary.byte_offset]
        if not obs_bytes.endswith(b"\n") or not cov_bytes.endswith(b"\n"):
            return False
        return (
            bc.sha256_bytes(obs_bytes) == observed_boundary.prefix_sha256
            and bc.sha256_bytes(cov_bytes) == covering_boundary.prefix_sha256
        )
    finally:
        os.close(fd)

def discover_omp_sessions(
    root: Path,
    *,
    omp_sessions_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> DiscoveryResult:
    """Discover persisted top-level OMP sessions for canonical `root` in verified local store."""
    eff_env = os.environ if env is None else env
    root_raw = root
    root_real = root.resolve(strict=True)
    home_real = Path.home().resolve(strict=False)

    store_real, store_status, store_reason = _resolve_omp_store_root(omp_sessions_dir, eff_env)
    warnings: list[str] = []
    errors: list[str] = []
    excluded_counts: dict[str, int] = {}

    if store_status != "verified" or store_real is None:
        if store_reason:
            warnings.append(store_reason)
        return DiscoveryResult(
            store_status=store_status,
            discovery_complete=False,
            store_path=store_real,
            sessions={},
            duplicate_session_ids={},
            excluded_counts=excluded_counts,
            warnings=warnings,
            errors=errors,
        )

    candidates = _candidate_bucket_names(root_raw, root_real, home_real)
    found_by_id: dict[str, list[TranscriptInspection]] = {}
    seen_inodes: set[tuple[int, int]] = set()
    discovery_complete = True
    any_bucket_found = False

    # Validate PI_SESSION_ID / PI_SESSION_FILE if present (never fall back to mtime!).
    env_sid = (eff_env.get("PI_SESSION_ID") or "").strip() or None
    env_file_raw = (eff_env.get("PI_SESSION_FILE") or "").strip() or None
    env_verified_ino: tuple[int, int] | None = None
    env_note: str | None = None

    if env_file_raw:
        env_path = Path(env_file_raw).expanduser()
        try:
            env_resolved = env_path.resolve(strict=False)
            in_verified_store = env_resolved.is_relative_to(store_real)
        except OSError:
            in_verified_store = False
            env_resolved = env_path
        if not in_verified_store or env_path.parent.is_symlink():
            discovery_complete = False
            env_note = "PI_SESSION_FILE points outside the verified OMP session store or through a symlinked bucket; ignored"
            warnings.append(env_note)
        else:
            try:
                efd, est = bc.open_regular_nofollow_path(env_path)
            except (bc.PathSafetyError, OSError) as exc:
                discovery_complete = False
                env_note = f"PI_SESSION_FILE could not be verified safely: {exc}"
                warnings.append(env_note)
            else:
                try:
                    einsp, ereason = inspect_transcript_fd(
                        efd,
                        est,
                        path=env_resolved,
                        root_real=root_real,
                        is_current_env_session=True,
                    )
                    if einsp is None:
                        if ereason == "foreign_workspace":
                            env_note = "PI_SESSION_FILE belongs to a different workspace"
                        else:
                            env_note = f"PI_SESSION_FILE failed transcript validation ({ereason})"
                            warnings.append(env_note)
                    elif env_sid and einsp.session_id != env_sid:
                        discovery_complete = False
                        env_note = "PI_SESSION_ID does not match header ID in PI_SESSION_FILE"
                        warnings.append(env_note)
                    else:
                        env_verified_ino = (einsp.dev, einsp.ino)
                        # Require direct membership inside one of the computed candidate workspace buckets.
                        if (
                            env_resolved.parent.parent == store_real
                            and env_resolved.parent.name in candidates
                            and not _is_excluded_direct_filename(env_resolved.name)
                        ):
                            seen_inodes.add(env_verified_ino)
                            found_by_id.setdefault(einsp.session_id, []).append(einsp)
                            any_bucket_found = True
                        else:
                            env_note = "PI_SESSION_FILE is not inside a verified candidate workspace bucket"
                            warnings.append(env_note)
                finally:
                    os.close(efd)

    leaf_flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        leaf_flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        leaf_flags |= os.O_NONBLOCK
    for bucket_name in candidates:
        bucket_path = store_real / bucket_name
        handles = ExitStack()
        if os.name == "nt":
            from brain_search_windows import guarded_directory
            try:
                bucket_dir: int | Path = handles.enter_context(guarded_directory(bucket_path))
            except FileNotFoundError:
                continue
            except (bc.PathSafetyError, NotADirectoryError):
                b_err = "unsafe_symlink"
            except PermissionError:
                b_err = "permission_denied"
            except OSError as exc:
                b_err = f"open_bucket_error: {exc}"
            else:
                b_err = None
        else:
            bucket_fd, b_err = _open_bucket_dir_fd(store_real, bucket_name)
            if bucket_fd is not None:
                bucket_dir = bucket_fd
                handles.callback(os.close, bucket_fd)
        if b_err == "missing":
            continue
        if b_err is not None:
            discovery_complete = False
            if b_err == "unsafe_symlink":
                warnings.append(f"Rejected unsafe symlink workspace bucket '{bucket_name}'")
            elif b_err == "permission_denied":
                warnings.append(f"Permission denied accessing workspace bucket '{bucket_name}'")
            else:
                warnings.append(f"Cannot inspect workspace bucket '{bucket_name}': {b_err}")
            continue

        any_bucket_found = True
        with handles:
            try:
                entries = sorted(os.listdir(bucket_dir))
            except PermissionError:
                discovery_complete = False
                warnings.append(f"Permission denied listing workspace bucket '{bucket_name}'")
                continue
            except OSError as exc:
                discovery_complete = False
                warnings.append(f"Cannot list workspace bucket '{bucket_name}': {exc}")
                continue

            for entry_name in entries:
                if _is_excluded_direct_filename(entry_name):
                    excluded_counts["non_transcript_or_companion"] = (
                        excluded_counts.get("non_transcript_or_companion", 0) + 1
                    )
                    continue
                try:
                    if isinstance(bucket_dir, Path):
                        from brain_search_windows import open_regular
                        tfd, _ = open_regular(bucket_dir, entry_name, share_write=True)
                    else:
                        tfd = os.open(entry_name, leaf_flags, dir_fd=bucket_dir)
                except bc.PathSafetyError:
                    excluded_counts["unsafe_symlink"] = excluded_counts.get("unsafe_symlink", 0) + 1
                    warnings.append(f"Excluded reparse-point transcript candidate '{entry_name}'")
                    continue
                except IsADirectoryError:
                    excluded_counts["subdirectory"] = excluded_counts.get("subdirectory", 0) + 1
                    continue
                except PermissionError:
                    discovery_complete = False
                    warnings.append(f"Permission denied reading transcript candidate '{entry_name}'")
                    continue
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        excluded_counts["unsafe_symlink"] = excluded_counts.get("unsafe_symlink", 0) + 1
                        warnings.append(f"Excluded symlink transcript candidate '{entry_name}'")
                        continue
                    if exc.errno == errno.EISDIR:
                        excluded_counts["subdirectory"] = excluded_counts.get("subdirectory", 0) + 1
                        continue
                    if exc.errno in (getattr(errno, "EOPNOTSUPP", -1), getattr(errno, "ENXIO", -1)):
                        try:
                            st_nonreg = os.lstat(bucket_path / entry_name)
                            if not stat.S_ISREG(st_nonreg.st_mode):
                                excluded_counts["non_regular"] = excluded_counts.get("non_regular", 0) + 1
                                continue
                        except OSError:
                            pass
                    discovery_complete = False
                    warnings.append(f"Cannot open transcript candidate '{entry_name}': {exc}")
                    continue
                try:
                    st = os.fstat(tfd)
                    if not stat.S_ISREG(st.st_mode):
                        excluded_counts["non_regular"] = excluded_counts.get("non_regular", 0) + 1
                        continue
                    inode_key = (int(st.st_dev), int(st.st_ino))
                    if inode_key in seen_inodes:
                        continue
                    is_cur = bool(env_verified_ino is not None and inode_key == env_verified_ino)
                    insp, reason = inspect_transcript_fd(
                        tfd,
                        st,
                        path=(bucket_path / entry_name),
                        root_real=root_real,
                        is_current_env_session=is_cur,
                    )
                    if insp is None:
                        key = reason or "excluded"
                        excluded_counts[key] = excluded_counts.get(key, 0) + 1
                        if key.startswith(("malformed_", "unsupported_format_version")):
                            warnings.append(f"Excluded invalid/unsupported transcript '{entry_name}': {key}")
                        continue
                    # If PI_SESSION_ID was supplied without PI_SESSION_FILE, validate exact match.
                    if not env_file_raw and env_sid and insp.session_id == env_sid:
                        insp = TranscriptInspection(**{**asdict(insp), "is_current_env_session": True})
                    seen_inodes.add(inode_key)
                    found_by_id.setdefault(insp.session_id, []).append(insp)
                finally:
                    os.close(tfd)
    # Include explicitly verified cross-root rebound transcripts from local/session-bindings.json
    # ONLY when matching committed workspace_id and committed portable evidence exist in Git HEAD.
    _inject_cross_root_rebound_sessions(
        root_real,
        found_by_id=found_by_id,
        seen_inodes=seen_inodes,
        warnings=warnings,
    )

    sessions: dict[str, TranscriptInspection] = {}
    duplicates: dict[str, list[str]] = {}
    current_sid: str | None = None

    for sid, items in sorted(found_by_id.items()):
        if len(items) > 1:
            duplicates[sid] = sorted(item.filename for item in items)
            warnings.append(
                f"Duplicate native session ID '{sid}' found across {len(items)} distinct files; "
                "refusing automatic selection"
            )
            continue
        item = items[0]
        sessions[sid] = item
        if item.is_current_env_session:
            current_sid = sid

    if env_sid and not env_file_raw and current_sid is None and env_sid not in duplicates:
        env_note = "PI_SESSION_ID did not match any verified transcript for this workspace"

    final_store_status = "verified" if (any_bucket_found or any(s.cross_root_rebound for s in sessions.values())) else "no_workspace_bucket"
    if not discovery_complete:
        final_store_status = "incomplete_discovery"

    return DiscoveryResult(
        store_status=final_store_status,
        discovery_complete=discovery_complete,
        store_path=store_real,
        sessions=sessions,
        duplicate_session_ids=duplicates,
        excluded_counts=excluded_counts,
        warnings=warnings,
        errors=errors,
        current_session_id=current_sid,
        env_validation_note=env_note,
    )


def _git_has_head(root: Path) -> bool:
    proc = bc.git_run(root, ["rev-parse", "--verify", "--quiet", "HEAD"], read_only=True)
    return proc.returncode == 0


def _git_is_shallow(root: Path) -> bool:
    proc = bc.git_run(root, ["rev-parse", "--is-shallow-repository"], read_only=True)
    return proc.returncode == 0 and proc.stdout.decode("utf-8", errors="replace").strip().lower() == "true"


def _read_git_tree_json_records(root: Path, rel_dir: str, ref: str = "HEAD") -> tuple[dict[str, bytes], list[str]]:
    """Read regular `.json` blobs directly from a Git tree ref (never working tree)."""
    if not os.path.lexists(root / ".git") or not _git_has_head(root):
        return {}, []
    proc = bc.git_run(root, ["ls-tree", "-r", "-z", ref, "--", rel_dir], read_only=True)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return {}, [f"Cannot inspect committed {rel_dir} in {ref}: {err or proc.returncode}"]
    records: dict[str, bytes] = {}
    errors: list[str] = []
    for entry in proc.stdout.split(b"\x00"):
        if not entry or b"\t" not in entry:
            continue
        meta, raw_path = entry.split(b"\t", 1)
        parts = meta.decode("utf-8", errors="replace").split()
        if len(parts) < 3:
            continue
        mode, obj_type, blob_oid = parts[0], parts[1], parts[2]
        rel_path = raw_path.decode("utf-8", errors="replace")
        prefix_dir = rel_dir.rstrip("/") + "/"
        if not rel_path.startswith(prefix_dir) or "/" in rel_path[len(prefix_dir) :]:
            errors.append(f"Nested path under {rel_dir}/ is forbidden; portable records must be direct children: {rel_path}")
            continue
        name = Path(rel_path).name
        if name == ".gitkeep":
            continue
        if obj_type != "blob" or mode not in ("100644", "100755"):
            errors.append(f"Committed state entry {rel_path} is not a regular blob (mode={mode})")
            continue
        if Path(rel_path).suffix != ".json":
            errors.append(f"Committed state entry {rel_path} is not a .json record")
            continue
        cat = bc.git_run(root, ["cat-file", "blob", blob_oid], read_only=True)
        if cat.returncode != 0:
            errors.append(f"Cannot read committed blob {blob_oid} for {rel_path}")
            continue
        records[rel_path] = cat.stdout
    return records, errors


def _read_worktree_json_records(root: Path, rel_dir: str) -> tuple[dict[str, bytes], list[str]]:
    """Read regular `.json` files in `rel_dir` from the working tree safely (no symlinks)."""
    records: dict[str, bytes] = {}
    errors: list[str] = []
    try:
        sub_dir = bc.resolve_safe_path(root, rel_dir, allow_symlink_leaf=False, allow_symlink_dirs=False)
    except bc.PathSafetyError as exc:
        return {}, [str(exc)]
    if not sub_dir.exists():
        return {}, []
    if not sub_dir.is_dir():
        return {}, [f"{rel_dir} must be a regular directory"]
    try:
        entries = sorted(sub_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        return {}, [f"Cannot list {rel_dir}: {exc}"]
    for entry in entries:
        if entry.name == ".gitkeep":
            continue
        rel_path = f"{rel_dir}/{entry.name}"
        try:
            fd, _ = bc.open_regular_within_root(root, rel_path)
        except (bc.PathSafetyError, OSError) as exc:
            errors.append(f"Unsafe or unreadable state record {rel_path}: {exc}")
            continue
        try:
            records[rel_path] = _read_all_from_fd(fd)
        finally:
            os.close(fd)
    return records, errors


def _read_staged_only_json_records(root: Path, rel_dir: str) -> dict[str, bytes]:
    """Read staged `.json` blobs under `rel_dir` that differ from or are absent in HEAD."""
    if not os.path.lexists(root / ".git"):
        return {}
    has_head = _git_has_head(root)
    if has_head:
        proc = bc.git_run(root, ["diff", "--cached", "--name-only", "-z", "--diff-filter=ACM", "--", rel_dir], read_only=True)
    else:
        proc = bc.git_run(root, ["ls-files", "--cached", "-z", "--", rel_dir], read_only=True)
    if proc.returncode != 0:
        return {}
    out: dict[str, bytes] = {}
    for item in proc.stdout.split(b"\x00"):
        if not item:
            continue
        rel_path = item.decode("utf-8", errors="replace")
        if Path(rel_path).name == ".gitkeep" or Path(rel_path).suffix != ".json":
            continue
        blob = bc.git_run(root, ["show", f":{rel_path}"], read_only=True)
        if blob.returncode == 0:
            out[rel_path] = blob.stdout
    return out


def _verify_receipt_persistence_in_git(
    root: Path,
    receipt: ParsedReceipt,
    *,
    repo_obj_format: str | None,
    is_shallow: bool,
    ref: str = "HEAD",
) -> tuple[bool, str | None]:
    """Verify that `receipt.knowledge_commit` exists and is an ancestor of the receipt's publication commit."""
    if repo_obj_format is None:
        return False, "git_object_format_unknown"
    if receipt.git_object_format != repo_obj_format:
        return False, f"git_object_format_mismatch:{receipt.git_object_format}!={repo_obj_format}"

    kc = receipt.knowledge_commit
    cat = bc.git_run(root, ["cat-file", "-t", kc], read_only=True)
    if cat.returncode != 0 or cat.stdout.decode("utf-8", errors="replace").strip() != "commit":
        if is_shallow:
            return False, "shallow_clone_missing_knowledge_commit"
        return False, "missing_knowledge_commit"

    # Must be an ancestor of `ref` (HEAD).
    anc_head = bc.git_run(root, ["merge-base", "--is-ancestor", kc, ref], read_only=True)
    if anc_head.returncode != 0:
        if is_shallow:
            return False, "shallow_clone_unverified_knowledge_ancestry"
        return False, "unreachable_or_rewritten_knowledge_commit"

    # Find commits reachable from `ref` where this exact receipt file was first introduced,
    # including merge commits that introduced the file when absent from all parents.
    log_proc = bc.git_run(
        root,
        ["log", "--full-history", "--format=%H", "--diff-filter=A", ref, "--", receipt.rel_path],
        read_only=True,
    )
    if log_proc.returncode != 0:
        return False, "cannot_inspect_receipt_publication_history"
    pub_commits = [line.strip() for line in log_proc.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()]

    merge_proc = bc.git_run(
        root,
        ["log", "--full-history", "--merges", "-m", "--format=%H", "--diff-filter=A", ref, "--", receipt.rel_path],
        read_only=True,
    )
    if merge_proc.returncode == 0:
        seen_pubs = set(pub_commits)
        for m_oid in (ln.strip() for ln in merge_proc.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()):
            if m_oid in seen_pubs:
                continue
            # Confirm `m_oid` truly FIRST introduced this receipt (absent from EVERY parent of `m_oid`).
            par_proc = bc.git_run(root, ["rev-list", "--parents", "-n", "1", m_oid], read_only=True)
            if par_proc.returncode != 0:
                continue
            par_tokens = par_proc.stdout.decode("utf-8", errors="replace").strip().split()
            parents = par_tokens[1:]
            if parents and all(
                bc.git_run(root, ["cat-file", "-e", f"{p}:{receipt.rel_path}"], read_only=True).returncode != 0
                for p in parents
            ):
                seen_pubs.add(m_oid)
                pub_commits.append(m_oid)

    if not pub_commits:
        if is_shallow:
            return False, "shallow_clone_missing_publication_commit"
        return False, "missing_receipt_publication_commit"
    shallow_roots: set[str] = set()
    if is_shallow:
        sp = bc.git_run(root, ["rev-parse", "--git-path", "shallow"], read_only=True)
        if sp.returncode == 0:
            raw_sp = sp.stdout.decode("utf-8", errors="replace").strip()
            sh_path = Path(raw_sp) if Path(raw_sp).is_absolute() else (root / raw_sp)
            if sh_path.is_file():
                try:
                    shallow_roots = {
                        ln.strip() for ln in sh_path.read_text(encoding="utf-8").splitlines() if ln.strip()
                    }
                except OSError:
                    shallow_roots = set()

    # At least one publication commit that introduced this exact receipt digest must have
    # `knowledge_commit` as its strict ancestor (defeats receipt-only cherry-picks, shallow roots,
    # and reversed histories).
    matching_pub_found = False
    skipped_shallow_root = False
    for pub in pub_commits:
        if is_shallow and pub in shallow_roots:
            skipped_shallow_root = True
            continue
        if pub == kc:
            continue
        blob_check = bc.git_run(root, ["show", f"{pub}:{receipt.rel_path}"], read_only=True)
        if blob_check.returncode != 0:
            continue
        if bc.sha256_bytes(blob_check.stdout) != receipt.digest:
            continue
        matching_pub_found = True
        anc_pub = bc.git_run(root, ["merge-base", "--is-ancestor", kc, pub], read_only=True)
        if anc_pub.returncode == 0:
            return True, None
    if skipped_shallow_root and not matching_pub_found:
        return False, "shallow_clone_unverified_publication_ancestry"
    if not matching_pub_found:
        return False, "publication_blob_mismatch"
    if is_shallow:
        return False, "shallow_clone_unverified_publication_ancestry"
    return False, "receipt_only_cherry_pick_or_non_ancestor_knowledge_commit"


def _compute_receipt_chains(
    root: Path,
    committed_receipts: Sequence[ParsedReceipt],
    *,
    repo_obj_format: str | None,
    is_shallow: bool,
    ref: str = "HEAD",
) -> dict[str, VerifiedReceiptChain]:
    """Validate persistence, predecessor DAGs, cycles, and cross-machine conflicts per session."""
    by_session: dict[str, list[ParsedReceipt]] = {}
    for rec in committed_receipts:
        key = f"{rec.source_namespace}:{rec.session_id}"
        by_session.setdefault(key, []).append(rec)

    chains: dict[str, VerifiedReceiptChain] = {}
    for session_key, recs in sorted(by_session.items()):
        ns = recs[0].source_namespace
        sid = recs[0].session_id
        by_digest = {r.digest: r for r in recs}

        # Step 1: Verify Git persistence for each receipt independently.
        git_valid: dict[str, ParsedReceipt] = {}
        unverified: dict[str, str] = {}
        for digest, rec in sorted(by_digest.items()):
            ok, reason = _verify_receipt_persistence_in_git(
                root,
                rec,
                repo_obj_format=repo_obj_format,
                is_shallow=is_shallow,
                ref=ref,
            )
            if ok:
                git_valid[digest] = rec
            else:
                unverified[digest] = reason or "unverified_persistence"

        # Step 2: Validate predecessor links, boundary continuity, reconciled links, and acyclicity.
        memo_ok: dict[str, tuple[bool, str | None]] = {}
        visiting: set[str] = set()

        def _check_chain_node(digest: str) -> tuple[bool, str | None]:
            if digest in memo_ok:
                return memo_ok[digest]
            if digest in visiting:
                return False, "cyclic_receipt_history"
            rec = git_valid.get(digest)
            if rec is None:
                return False, unverified.get(digest, "missing_predecessor_receipt")
            visiting.add(digest)
            try:
                if rec.previous_receipt_sha256 is not None:
                    parent = git_valid.get(rec.previous_receipt_sha256)
                    if parent is None:
                        if rec.previous_receipt_sha256 in by_digest:
                            res = (False, f"unverified_predecessor:{unverified.get(rec.previous_receipt_sha256, 'invalid')}")
                        else:
                            res = (False, "missing_predecessor_receipt")
                        memo_ok[digest] = res
                        return res
                    if parent.workspace_id != rec.workspace_id or parent.session_id != rec.session_id or parent.source_namespace != rec.source_namespace:
                        res = (False, "predecessor_identity_mismatch")
                        memo_ok[digest] = res
                        return res
                    if rec.previous_boundary != parent.reviewed_boundary:
                        res = (False, "predecessor_boundary_mismatch")
                        memo_ok[digest] = res
                        return res
                    p_ok, p_reason = _check_chain_node(parent.digest)
                    if not p_ok:
                        res = (False, p_reason or "invalid_predecessor_chain")
                        memo_ok[digest] = res
                        return res
                for merged_sha in rec.reconciled_receipt_sha256s:
                    m_rec = git_valid.get(merged_sha)
                    if m_rec is None:
                        res = (False, f"missing_or_unverified_reconciled_receipt:{merged_sha[:12]}")
                        memo_ok[digest] = res
                        return res
                    if m_rec.workspace_id != rec.workspace_id or m_rec.session_id != rec.session_id:
                        res = (False, "reconciled_receipt_identity_mismatch")
                        memo_ok[digest] = res
                        return res
                    if rec.reviewed_boundary.byte_offset < m_rec.reviewed_boundary.byte_offset:
                        res = (
                            False,
                            f"reconciled_receipt_truncates_tip:{rec.reviewed_boundary.byte_offset}<{m_rec.reviewed_boundary.byte_offset}",
                        )
                        memo_ok[digest] = res
                        return res
                    if (
                        rec.previous_boundary is not None
                        and rec.reviewed_boundary.byte_offset < rec.previous_boundary.byte_offset
                    ):
                        res = (
                            False,
                            f"reconciled_receipt_truncates_parent:{rec.reviewed_boundary.byte_offset}<{rec.previous_boundary.byte_offset}",
                        )
                        memo_ok[digest] = res
                        return res
                    m_ok, m_reason = _check_chain_node(m_rec.digest)
                    if not m_ok:
                        res = (False, m_reason or "invalid_reconciled_chain")
                        memo_ok[digest] = res
                        return res
                memo_ok[digest] = (True, None)
                return True, None
            finally:
                visiting.remove(digest)

        verified: dict[str, ParsedReceipt] = {}
        for digest in sorted(git_valid.keys()):
            ok, reason = _check_chain_node(digest)
            if ok:
                verified[digest] = git_valid[digest]
            else:
                unverified[digest] = reason or "invalid_chain"

        # Step 3: Find tips (receipts without any verified child pointing via previous or reconciled).
        covered_by_child: set[str] = set()
        for rec in verified.values():
            if rec.previous_receipt_sha256:
                covered_by_child.add(rec.previous_receipt_sha256)
            for msha in rec.reconciled_receipt_sha256s:
                covered_by_child.add(msha)

        tips = sorted(d for d in verified.keys() if d not in covered_by_child)

        # Compute ancestors (including self) for each verified node to determine common ancestor on divergence.
        ancestors_map: dict[str, set[str]] = {}
        depth_map: dict[str, int] = {}

        def _get_ancestors(digest: str) -> set[str]:
            if digest in ancestors_map:
                return ancestors_map[digest]
            rec = verified[digest]
            anc = {digest}
            d_max = 0
            if rec.previous_receipt_sha256 and rec.previous_receipt_sha256 in verified:
                anc |= _get_ancestors(rec.previous_receipt_sha256)
                d_max = max(d_max, depth_map[rec.previous_receipt_sha256] + 1)
            for msha in rec.reconciled_receipt_sha256s:
                if msha in verified:
                    anc |= _get_ancestors(msha)
                    d_max = max(d_max, depth_map[msha] + 1)
            ancestors_map[digest] = anc
            depth_map[digest] = d_max
            return anc

        for d in verified:
            _get_ancestors(d)

        conflict_reasons: list[str] = []
        has_conflict = False
        effective_tip: str | None = None
        effective_boundary: PrefixBoundary | None = None
        common_boundary: PrefixBoundary | None = None

        if len(tips) == 1:
            effective_tip = tips[0]
            effective_boundary = verified[effective_tip].reviewed_boundary
            common_boundary = effective_boundary
        elif len(tips) > 1:
            has_conflict = True
            conflict_reasons.append(
                f"Competing review histories ({len(tips)} independent tips); "
                "refusing automatic max-offset or timestamp selection"
            )
            common_set = set.intersection(*(_get_ancestors(t) for t in tips))
            if common_set:
                # Pick deepest common ancestor(s). If multiple common ancestors are incomparable,
                # find the maximal element(s); only use common_boundary if unique!
                maximal_common = [
                    c for c in common_set
                    if not any(c != other and c in ancestors_map[other] for other in common_set)
                ]
                if len(maximal_common) == 1:
                    lca = maximal_common[0]
                    common_boundary = verified[lca].reviewed_boundary
                    effective_boundary = common_boundary
                else:
                    conflict_reasons.append("Ambiguous common ancestor among competing histories; falling back to genesis")
                    common_boundary = None
                    effective_boundary = None
            else:
                common_boundary = None
                effective_boundary = None

        all_boundaries: set[PrefixBoundary] = set()
        if effective_tip is not None:
            for d in _get_ancestors(effective_tip):
                all_boundaries.add(verified[d].reviewed_boundary)
                if verified[d].previous_boundary is not None:
                    all_boundaries.add(verified[d].previous_boundary)
        elif common_boundary is not None:
            all_boundaries.add(common_boundary)

        chains[session_key] = VerifiedReceiptChain(
            session_key=session_key,
            source_namespace=ns,
            session_id=sid,
            verified_receipts=verified,
            unverified_receipts=unverified,
            tips=tips,
            common_boundary=common_boundary,
            effective_tip_digest=effective_tip,
            effective_boundary=effective_boundary,
            has_conflict=has_conflict,
            conflict_reasons=conflict_reasons,
            all_boundaries=frozenset(all_boundaries),
        )
    return chains


def load_session_bindings(root: Path) -> tuple[dict[str, Any] | None, list[str]]:
    """Read `local/session-bindings.json` without creating or mutating it."""
    try:
        path = bc.resolve_safe_path(root, bc.SESSION_BINDINGS_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False)
    except bc.PathSafetyError as exc:
        return None, [str(exc)]
    try:
        if os.name == "nt":
            fd, _ = bc.open_regular_nofollow_path(path)
            with os.fdopen(fd, encoding="utf-8") as handle:
                data = json.load(handle)
        else:
            if not os.path.lexists(path):
                return None, []
            if not path.is_file():
                return None, [f"{bc.SESSION_BINDINGS_REL_PATH} must be a regular file"]
            data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, []
    except (bc.PathSafetyError, OSError, UnicodeDecodeError, ValueError) as exc:
        return None, [f"Cannot parse {bc.SESSION_BINDINGS_REL_PATH}: {exc}"]
    if not isinstance(data, dict) or data.get("schema_version") != BINDINGS_SCHEMA_VERSION:
        return None, [f"Unsupported or malformed {bc.SESSION_BINDINGS_REL_PATH}"]
    if not isinstance(data.get("bindings"), dict):
        return None, [f"{bc.SESSION_BINDINGS_REL_PATH}.bindings must be an object"]
    bad_entries = [k for k, v in data["bindings"].items() if not isinstance(v, dict)]
    if bad_entries:
        sanitized = dict(data)
        sanitized["bindings"] = {k: v for k, v in data["bindings"].items() if isinstance(v, dict)}
        return sanitized, [f"Malformed non-object binding entries ignored: {sorted(map(str, bad_entries))}"]
    return data, []

def _collect_committed_portable_boundaries(
    root_real: Path,
    *,
    ref: str = "HEAD",
) -> tuple[str | None, list[str], dict[str, list[PrefixBoundary]]]:
    """Collect committed portable evidence boundaries per session_id strictly from Git `ref`."""
    wt_ws_id, ws_errors = bc.load_workspace(root_real)
    is_git = os.path.lexists(root_real / ".git")
    has_head = _git_has_head(root_real) if is_git else False
    is_shallow = _git_is_shallow(root_real) if (is_git and has_head) else False
    repo_obj_fmt, obj_fmt_err = bc.git_object_format(root_real) if is_git else (None, None)

    workspace_conflicts: list[str] = list(ws_errors)
    if obj_fmt_err:
        workspace_conflicts.append(obj_fmt_err)
    if not (is_git and has_head):
        return None, workspace_conflicts + ["Committed Git HEAD is unavailable"], {}

    ref_ws_id: str | None = None
    ls_ws = bc.git_run(root_real, ["ls-tree", "-z", ref, "--", bc.WORKSPACE_REL_PATH], read_only=True)
    if ls_ws.returncode != 0:
        workspace_conflicts.append(f"Cannot inspect committed {bc.WORKSPACE_REL_PATH} in {ref}")
    elif ls_ws.stdout.strip():
        entry = ls_ws.stdout.split(b"\x00")[0]
        meta = entry.split(b"\t", 1)[0].decode("utf-8", errors="replace").split()
        if len(meta) >= 3 and meta[1] == "blob" and meta[0] in ("100644", "100755"):
            cat_ws = bc.git_run(root_real, ["cat-file", "blob", meta[2]], read_only=True)
            if cat_ws.returncode == 0:
                try:
                    ws_payload = json.loads(cat_ws.stdout.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    workspace_conflicts.append(f"Committed {bc.WORKSPACE_REL_PATH} is invalid JSON: {exc}")
                else:
                    parsed_ws, ref_errs = bc.validate_workspace(ws_payload)
                    if ref_errs or parsed_ws is None:
                        workspace_conflicts.extend(ref_errs or ["missing workspace_id"])
                    else:
                        ref_ws_id = parsed_ws
        else:
            workspace_conflicts.append(f"Committed {bc.WORKSPACE_REL_PATH} in {ref} must be a regular blob")

    if ref_ws_id is None:
        workspace_conflicts.append(f"Committed {bc.WORKSPACE_REL_PATH} is absent or invalid in {ref}")
        return None, workspace_conflicts, {}
    if wt_ws_id is not None and wt_ws_id != ref_ws_id:
        workspace_conflicts.append(f"Workspace identity conflict: worktree ({wt_ws_id}) != committed {ref} ({ref_ws_id})")
        return ref_ws_id, workspace_conflicts, {}

    committed_rec_blobs, rec_errs = _read_git_tree_json_records(root_real, bc.SESSION_REVIEWS_REL_DIR, ref=ref)
    committed_obs_blobs, obs_errs = _read_git_tree_json_records(root_real, bc.SESSION_OBSERVATIONS_REL_DIR, ref=ref)
    if rec_errs or obs_errs:
        workspace_conflicts.extend(rec_errs + obs_errs)

    recs: list[ParsedReceipt] = []
    for rel, raw in sorted(committed_rec_blobs.items()):
        rec, errs = _parse_receipt_model(raw, rel, "committed", ref_ws_id)
        if not errs and rec is not None and rec.source_namespace == SOURCE_NAMESPACE_OMP:
            recs.append(rec)
    obs_list: list[ParsedObservation] = []
    for rel, raw in sorted(committed_obs_blobs.items()):
        obs, errs = _parse_observation_model(raw, rel, "committed", ref_ws_id)
        if not errs and obs is not None and obs.source_namespace == SOURCE_NAMESPACE_OMP:
            obs_list.append(obs)

    chains = _compute_receipt_chains(
        root_real,
        [] if workspace_conflicts else recs,
        repo_obj_format=repo_obj_fmt,
        is_shallow=is_shallow,
        ref=ref,
    )
    by_sid: dict[str, list[PrefixBoundary]] = {}
    for skey, chain in chains.items():
        ns, sid = skey.split(":", 1)
        if ns != SOURCE_NAMESPACE_OMP:
            continue
        bnds: list[PrefixBoundary] = []
        if chain.effective_boundary is not None:
            bnds.append(chain.effective_boundary)
        for tip_dig in chain.tips:
            tb = chain.verified_receipts[tip_dig].reviewed_boundary
            if tb not in bnds:
                bnds.append(tb)
        if bnds:
            by_sid[sid] = bnds
    for obs in obs_list:
        bnds = by_sid.setdefault(obs.session_id, [])
        if obs.observed_boundary not in bnds:
            bnds.append(obs.observed_boundary)
    return ref_ws_id, workspace_conflicts, by_sid


def _inject_cross_root_rebound_sessions(
    root_real: Path,
    *,
    found_by_id: dict[str, list[TranscriptInspection]],
    seen_inodes: set[tuple[int, int]],
    warnings: list[str],
    ref: str = "HEAD",
) -> None:
    """Discover explicitly rebound cross-root transcripts listed in `local/session-bindings.json`."""
    bindings_data, bindings_errs = load_session_bindings(root_real)
    if bindings_errs or not isinstance(bindings_data, dict):
        return
    raw_bindings = bindings_data.get("bindings", {})
    cross_entries = [
        (k, v)
        for k, v in sorted(raw_bindings.items())
        if isinstance(v, dict) and v.get("cross_root_rebound") is True
    ]
    if not cross_entries:
        return
    ws_id, ws_conflicts, boundaries_by_sid = _collect_committed_portable_boundaries(root_real, ref=ref)
    if ws_conflicts or ws_id is None or bindings_data.get("workspace_id") != ws_id:
        return
    for _, entry in cross_entries:
        sid = entry.get("session_id")
        orig_cwd = entry.get("original_header_cwd")
        tpath_raw = entry.get("transcript_path")
        if (
            not _is_valid_session_id(sid)
            or not isinstance(orig_cwd, str)
            or not orig_cwd
            or not isinstance(tpath_raw, str)
            or not tpath_raw
        ):
            continue
        expected_boundaries = boundaries_by_sid.get(sid)
        if not expected_boundaries:
            warnings.append(f"Ignored cross-root binding for '{sid}': no committed portable evidence in Git HEAD")
            continue
        tpath = Path(tpath_raw)
        if _is_excluded_direct_filename(tpath.name):
            continue
        try:
            tfd, st = bc.open_regular_nofollow_path(tpath)
        except (bc.PathSafetyError, OSError) as exc:
            warnings.append(f"Cross-root rebound transcript unavailable for '{sid}': {exc}")
            continue
        try:
            inode_key = (int(st.st_dev), int(st.st_ino))
            if inode_key in seen_inodes:
                continue
            raw = _read_all_from_fd(tfd)
            insp, reason = _inspect_transcript_bytes(
                raw,
                st,
                path=tpath,
                root_real=root_real,
                allowed_header_cwd=orig_cwd,
            )
            if insp is None:
                warnings.append(f"Cross-root rebound transcript rejected for '{sid}': {reason}")
                continue
            if insp.session_id != sid:
                warnings.append(f"Cross-root rebound transcript session ID mismatch for '{sid}' (got '{insp.session_id}')")
                continue
            if _matches_committed_boundary(raw, insp, expected_boundaries) is None:
                warnings.append(
                    f"Cross-root rebound transcript rejected for '{sid}': bytes no longer match committed portable prefix evidence"
                )
                continue
            seen_inodes.add(inode_key)
            found_by_id.setdefault(insp.session_id, []).append(insp)
        finally:
            os.close(tfd)

def rebind_cross_root_transcript(
    root: Path,
    transcript_path: Path,
    *,
    expected_session_id: str | None = None,
    ref: str = "HEAD",
) -> dict[str, Any]:
    """Explicitly rebind a restored transcript from another checkout root using committed portable evidence.

    Requirements enforced:
    - Valid matching committed `workspace_id` in Git HEAD (zero workspace conflicts).
    - Regular non-symlink transcript file (original bytes preserved verbatim, never modified).
    - Matching native `session_id` with committed receipt or observation evidence in Git HEAD.
    - Cryptographic byte-exact prefix verification against committed portable boundary evidence.
    - Persists local-only binding in `local/session-bindings.json`; NEVER acknowledges a session.
    """
    root_real = root.resolve(strict=True)
    ws_id, ws_conflicts, boundaries_by_sid = _collect_committed_portable_boundaries(root_real, ref=ref)
    if ws_conflicts or ws_id is None:
        raise LedgerError("Cannot rebind transcript: " + "; ".join(ws_conflicts or ["workspace identity unavailable"]))

    tpath = Path(transcript_path).expanduser()
    if _is_excluded_direct_filename(tpath.name):
        raise LedgerError(f"Refused to bind excluded companion/non-transcript filename: {tpath.name}")
    try:
        fd, st = bc.open_regular_nofollow_path(tpath)
    except (bc.PathSafetyError, OSError) as exc:
        raise LedgerError(f"Cannot safely open transcript '{tpath}': {exc}") from exc
    try:
        raw = _read_all_from_fd(fd)
        resolved_tpath = tpath.resolve(strict=True)
        insp, reason = _inspect_transcript_bytes(
            raw,
            st,
            path=resolved_tpath,
            root_real=root_real,
            allow_any_valid_cwd=True,
        )
    finally:
        os.close(fd)

    if insp is None:
        raise LedgerError(f"Transcript failed structural validation ({reason})")

    sid = insp.session_id
    if expected_session_id is not None and sid != expected_session_id:
        raise LedgerError(
            f"Refused cross-root rebind: transcript session_id '{sid}' does not match expected '{expected_session_id}'"
        )
    expected_boundaries = boundaries_by_sid.get(sid)
    if not expected_boundaries:
        raise LedgerError(
            f"Refused cross-root rebind for session '{sid}': no matching committed portable receipt "
            f"or observation evidence exists in Git {ref} for workspace {ws_id}"
        )

    matched_boundary = _matches_committed_boundary(raw, insp, expected_boundaries)
    if matched_boundary is None:
        raise LedgerError(
            f"Refused cross-root rebind for session '{sid}': transcript bytes failed prefix SHA-256 verification "
            "against all committed portable boundaries"
        )

    is_same_root = False
    try:
        hdr_cwd_real = Path(insp.raw_header_cwd).resolve(strict=False)
        is_same_root = hdr_cwd_real == root_real or os.path.samefile(hdr_cwd_real, root_real)
    except OSError:
        is_same_root = False

    lock_path = bc.resolve_safe_path(root_real, "local/locks/session-bindings.lock", allow_symlink_leaf=False, allow_symlink_dirs=False)
    bindings_path = bc.resolve_safe_path(root_real, bc.SESSION_BINDINGS_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False)
    with bc.FileLock(lock_path):
        existing, errs = load_session_bindings(root_real)
        if errs:
            existing = None
        if existing is not None and existing.get("workspace_id") not in (None, ws_id):
            raise LedgerError(
                f"Conflicting workspace_id in {bc.SESSION_BINDINGS_REL_PATH} "
                f"({existing.get('workspace_id')} != {ws_id}); refusing overwrite"
            )
        entries = dict(existing.get("bindings", {})) if isinstance(existing, dict) else {}
        key = f"{SOURCE_NAMESPACE_OMP}:{sid}"
        entry: dict[str, Any] = {
            "source_namespace": SOURCE_NAMESPACE_OMP,
            "session_id": sid,
            "transcript_path": str(resolved_tpath),
            "dev": insp.dev,
            "ino": insp.ino,
            "last_verified_size": insp.file_size,
            "last_verified_offset": insp.trusted_offset,
            "last_verified_prefix_sha256": insp.trusted_sha256,
            "cross_root_rebound": not is_same_root,
            "original_header_cwd": insp.raw_header_cwd,
            "verified_portable_boundary": matched_boundary.to_dict(),
        }
        entries[key] = entry
        payload = {
            "schema_version": BINDINGS_SCHEMA_VERSION,
            "workspace_id": ws_id,
            "bindings": entries,
        }
        bc.atomic_write_text(bindings_path, bc.canonical_json_dumps(payload))

    return {
        "ok": True,
        "workspace_id": ws_id,
        "session_id": sid,
        "transcript_path": str(resolved_tpath),
        "cross_root_rebound": not is_same_root,
        "verified_portable_boundary": matched_boundary.to_dict(),
        "acknowledged": False,
    }


def update_session_bindings(
    root: Path,
    workspace_id: str,
    inspections: Sequence[TranscriptInspection],
) -> None:
    """Persist machine-local bindings under lock (`local/session-bindings.json`)."""
    lock_path = bc.resolve_safe_path(root, "local/locks/session-bindings.lock", allow_symlink_leaf=False, allow_symlink_dirs=False)
    bindings_path = bc.resolve_safe_path(root, bc.SESSION_BINDINGS_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False)
    with bc.FileLock(lock_path):
        existing, errs = load_session_bindings(root)
        if errs:
            existing = None
        if existing is not None and existing.get("workspace_id") not in (None, workspace_id):
            raise LedgerError(
                f"Conflicting workspace_id in {bc.SESSION_BINDINGS_REL_PATH} "
                f"({existing.get('workspace_id')} != {workspace_id}); refusing silent overwrite"
            )
        entries = dict(existing.get("bindings", {})) if isinstance(existing, dict) else {}
        for insp in inspections:
            key = f"{SOURCE_NAMESPACE_OMP}:{insp.session_id}"
            prev_entry = entries.get(key) if isinstance(entries.get(key), dict) else {}
            new_entry: dict[str, Any] = {
                "source_namespace": SOURCE_NAMESPACE_OMP,
                "session_id": insp.session_id,
                "transcript_path": str(insp.path),
                "dev": insp.dev,
                "ino": insp.ino,
                "last_verified_size": insp.file_size,
                "last_verified_offset": insp.trusted_offset,
                "last_verified_prefix_sha256": insp.trusted_sha256,
            }
            if insp.cross_root_rebound or prev_entry.get("cross_root_rebound"):
                new_entry["cross_root_rebound"] = True
                if insp.raw_header_cwd:
                    new_entry["original_header_cwd"] = insp.raw_header_cwd
                elif prev_entry.get("original_header_cwd"):
                    new_entry["original_header_cwd"] = prev_entry["original_header_cwd"]
                if prev_entry.get("verified_portable_boundary"):
                    new_entry["verified_portable_boundary"] = prev_entry["verified_portable_boundary"]
            entries[key] = new_entry
        payload = {
            "schema_version": BINDINGS_SCHEMA_VERSION,
            "workspace_id": workspace_id,
            "bindings": entries,
        }
        bc.atomic_write_text(bindings_path, bc.canonical_json_dumps(payload))

def evaluate_ledger_status(
    root: Path,
    *,
    omp_sessions_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    ref: str = "HEAD",
) -> dict[str, Any]:
    """Strictly read-only comprehensive evaluation of OMP sessions, receipts, and observations.

    Never creates `state/workspace.json`, `local/session-bindings.json`, or any files.
    """
    root_real = root.resolve(strict=True)
    wt_ws_id, ws_errors = bc.load_workspace(root_real)

    is_git = os.path.lexists(root_real / ".git")
    has_head = _git_has_head(root_real) if is_git else False
    is_shallow = _git_is_shallow(root_real) if (is_git and has_head) else False
    repo_obj_fmt, obj_fmt_err = bc.git_object_format(root_real) if is_git else (None, None)

    workspace_conflicts: list[str] = list(ws_errors)
    if obj_fmt_err:
        workspace_conflicts.append(obj_fmt_err)

    # Validate committed `state/workspace.json` directly inside Git tree `ref`!
    ref_ws_present = False
    ref_ws_id: str | None = None
    if is_git and has_head:
        ls_ws = bc.git_run(root_real, ["ls-tree", "-z", ref, "--", bc.WORKSPACE_REL_PATH], read_only=True)
        if ls_ws.returncode != 0:
            err = ls_ws.stderr.decode("utf-8", errors="replace").strip()
            workspace_conflicts.append(f"Cannot inspect {bc.WORKSPACE_REL_PATH} in {ref}: {err or ls_ws.returncode}")
        elif ls_ws.stdout.strip():
            ref_ws_present = True
            entry = ls_ws.stdout.split(b"\x00")[0]
            meta = entry.split(b"\t", 1)[0].decode("utf-8", errors="replace").split()
            if len(meta) < 3 or meta[1] != "blob" or meta[0] not in ("100644", "100755"):
                workspace_conflicts.append(
                    f"Committed {bc.WORKSPACE_REL_PATH} in {ref} must be a regular file blob"
                )
            else:
                cat_ws = bc.git_run(root_real, ["cat-file", "blob", meta[2]], read_only=True)
                if cat_ws.returncode != 0:
                    workspace_conflicts.append(f"Cannot read committed {bc.WORKSPACE_REL_PATH} blob in {ref}")
                else:
                    try:
                        ws_payload = json.loads(cat_ws.stdout.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        workspace_conflicts.append(f"Committed {bc.WORKSPACE_REL_PATH} in {ref} is invalid JSON: {exc}")
                    else:
                        parsed_ref_ws_id, ref_ws_errs = bc.validate_workspace(ws_payload)
                        if ref_ws_errs or parsed_ref_ws_id is None:
                            workspace_conflicts.extend(
                                f"Committed {bc.WORKSPACE_REL_PATH} in {ref}: {e}" for e in (ref_ws_errs or ["missing workspace_id"])
                            )
                        else:
                            ref_ws_id = parsed_ref_ws_id

    if ref_ws_id is not None and wt_ws_id is not None and ref_ws_id != wt_ws_id:
        workspace_conflicts.append(
            f"Workspace identity conflict: worktree {bc.WORKSPACE_REL_PATH} ({wt_ws_id}) != committed {ref} ({ref_ws_id})"
        )

    ws_id = ref_ws_id if ref_ws_id is not None else wt_ws_id
    workspace_status = "invalid" if workspace_conflicts else ("uninitialized_starter" if ws_id is None else "initialized")

    # 1. Load committed receipts & observations strictly from Git `ref` (HEAD).
    committed_rec_blobs, comm_rec_errs = _read_git_tree_json_records(root_real, bc.SESSION_REVIEWS_REL_DIR, ref=ref)
    committed_obs_blobs, comm_obs_errs = _read_git_tree_json_records(root_real, bc.SESSION_OBSERVATIONS_REL_DIR, ref=ref)

    # Committed portable records require a valid committed `state/workspace.json` in the SAME Git tree `ref`!
    committed_ws_valid_for_ref = (
        (not (is_git and has_head))
        or (ref_ws_id is not None and (wt_ws_id is None or wt_ws_id == ref_ws_id))
    )
    if (is_git and has_head) and (committed_rec_blobs or committed_obs_blobs) and not ref_ws_present:
        workspace_conflicts.append(
            f"Committed portable session records exist at {ref} while {bc.WORKSPACE_REL_PATH} is absent from {ref}; "
            "workspace identity is inconsistent"
        )
        workspace_status = "invalid"

    committed_receipts: list[ParsedReceipt] = []
    invalid_committed_records: list[dict[str, Any]] = []
    seen_record_ws_ids: set[str] = set()
    expected_committed_ws = ref_ws_id if (is_git and has_head) else ws_id

    for rel, raw in sorted(committed_rec_blobs.items()):
        if not committed_ws_valid_for_ref:
            invalid_committed_records.append(
                {
                    "path": rel,
                    "layer": "committed",
                    "errors": [f"Committed workspace identity in {ref} is missing or invalid"],
                }
            )
            continue
        rec, errs = _parse_receipt_model(raw, rel, "committed", expected_committed_ws)
        if errs or rec is None:
            invalid_committed_records.append({"path": rel, "layer": "committed", "errors": errs})
            if any("conflicts with workspace" in e for e in errs):
                workspace_conflicts.extend(errs)
        else:
            seen_record_ws_ids.add(rec.workspace_id)
            committed_receipts.append(rec)

    committed_observations: list[ParsedObservation] = []
    for rel, raw in sorted(committed_obs_blobs.items()):
        if not committed_ws_valid_for_ref:
            invalid_committed_records.append(
                {
                    "path": rel,
                    "layer": "committed",
                    "errors": [f"Committed workspace identity in {ref} is missing or invalid"],
                }
            )
            continue
        obs, errs = _parse_observation_model(raw, rel, "committed", expected_committed_ws)
        if errs or obs is None:
            invalid_committed_records.append({"path": rel, "layer": "committed", "errors": errs})
            if any("conflicts with workspace" in e for e in errs):
                workspace_conflicts.extend(errs)
        else:
            seen_record_ws_ids.add(obs.workspace_id)
            committed_observations.append(obs)

    if ws_id is None and seen_record_ws_ids:
        workspace_conflicts.append(
            "Portable session records exist while state/workspace.json is absent; workspace identity is inconsistent"
        )
    if len(seen_record_ws_ids) > 1:
        workspace_conflicts.append(
            f"Multiple conflicting workspace_ids found across portable session records: {sorted(seen_record_ws_ids)}"
        )

    # 2. Detect uncommitted/staged receipts & observations (NEVER treated as acknowledgement!).
    wt_rec_blobs, wt_rec_errs = _read_worktree_json_records(root_real, bc.SESSION_REVIEWS_REL_DIR)
    wt_obs_blobs, wt_obs_errs = _read_worktree_json_records(root_real, bc.SESSION_OBSERVATIONS_REL_DIR)
    staged_rec_blobs = _read_staged_only_json_records(root_real, bc.SESSION_REVIEWS_REL_DIR)
    staged_obs_blobs = _read_staged_only_json_records(root_real, bc.SESSION_OBSERVATIONS_REL_DIR)

    uncommitted_receipts: list[str] = []
    staged_receipts: list[str] = []
    uncommitted_observations: list[str] = []
    invalid_worktree_records: list[dict[str, Any]] = []

    for rel, raw in sorted(wt_rec_blobs.items()):
        rec, errs = _parse_receipt_model(raw, rel, "worktree", ws_id)
        if errs or rec is None:
            invalid_worktree_records.append({"path": rel, "layer": "worktree", "errors": errs})
            if any("conflicts with workspace" in e for e in errs):
                workspace_conflicts.extend(errs)
        if rel not in committed_rec_blobs or committed_rec_blobs[rel] != raw:
            uncommitted_receipts.append(rel)

    for rel, raw in sorted(staged_rec_blobs.items()):
        if rel not in committed_rec_blobs or committed_rec_blobs[rel] != raw:
            staged_receipts.append(rel)
        rec, errs = _parse_receipt_model(raw, rel, "staged", ws_id)
        if errs or rec is None:
            invalid_worktree_records.append({"path": rel, "layer": "staged", "errors": errs})
            if any("conflicts with workspace" in e for e in errs):
                workspace_conflicts.extend(errs)

    for rel, raw in sorted(wt_obs_blobs.items()):
        obs, errs = _parse_observation_model(raw, rel, "worktree", ws_id)
        if errs or obs is None:
            invalid_worktree_records.append({"path": rel, "layer": "worktree", "errors": errs})
            if any("conflicts with workspace" in e for e in errs):
                workspace_conflicts.extend(errs)
        if rel not in committed_obs_blobs or committed_obs_blobs[rel] != raw:
            uncommitted_observations.append(rel)

    for rel, raw in sorted(staged_obs_blobs.items()):
        obs, errs = _parse_observation_model(raw, rel, "staged", ws_id)
        if errs or obs is None:
            invalid_worktree_records.append({"path": rel, "layer": "staged", "errors": errs})

    # 3. Check local session bindings for workspace conflict or physical identity changes.
    bindings_data, bindings_errs = load_session_bindings(root_real)
    if bindings_data is not None and ws_id is not None and bindings_data.get("workspace_id") not in (None, ws_id):
        workspace_conflicts.append(
            f"Conflicting workspace_id in {bc.SESSION_BINDINGS_REL_PATH} relative to {bc.WORKSPACE_REL_PATH}"
        )
    bindings_map: dict[str, Any] = bindings_data.get("bindings", {}) if isinstance(bindings_data, dict) else {}

    # 4. Build verified committed receipt chains (never trust receipts when workspace identity conflicts!).
    trusted_committed_receipts = [] if workspace_conflicts else committed_receipts
    chains = _compute_receipt_chains(
        root_real,
        trusted_committed_receipts,
        repo_obj_format=repo_obj_fmt,
        is_shallow=is_shallow,
        ref=ref,
    )

    # Group committed observations per session.
    obs_by_session: dict[str, list[ParsedObservation]] = {}
    for obs in committed_observations:
        skey = f"{obs.source_namespace}:{obs.session_id}"
        obs_by_session.setdefault(skey, []).append(obs)

    # 5. Discover local OMP transcripts.
    discovery = discover_omp_sessions(root_real, omp_sessions_dir=omp_sessions_dir, env=env)

    all_session_keys = sorted(
        set(chains.keys())
        | set(obs_by_session.keys())
        | {f"{SOURCE_NAMESPACE_OMP}:{sid}" for sid in discovery.sessions.keys()}
        | {f"{SOURCE_NAMESPACE_OMP}:{sid}" for sid in discovery.duplicate_session_ids.keys()}
    )

    session_reports: list[dict[str, Any]] = []
    for skey in all_session_keys:
        ns, sid = skey.split(":", 1)
        chain = chains.get(skey)
        local_insp = discovery.sessions.get(sid) if ns == SOURCE_NAMESPACE_OMP else None
        dup_files = discovery.duplicate_session_ids.get(sid) if ns == SOURCE_NAMESPACE_OMP else None
        sess_obs = obs_by_session.get(skey, [])
        binding = bindings_map.get(skey)

        effective_boundary = chain.effective_boundary if chain is not None else None
        effective_tip = chain.effective_tip_digest if chain is not None else None
        has_conflict = bool(chain and chain.has_conflict) or bool(dup_files)
        conflict_reasons: list[str] = list(chain.conflict_reasons) if chain else []
        if dup_files:
            conflict_reasons.append(f"Duplicate native session ID across local files: {dup_files}")

        # Verify committed boundary against local transcript (if available).
        prefix_verified: bool | None = None
        prefix_verify_detail: str | None = None
        binding_rebound = False
        binding_inode_changed = False
        source_compatible_tips: list[str] = []

        if local_insp is not None and isinstance(binding, dict):
            if binding.get("dev") != local_insp.dev or binding.get("ino") != local_insp.ino:
                binding_inode_changed = True
        if local_insp is not None and effective_boundary is not None:
            ok_v, v_reason, _ = verify_transcript_boundary(
                local_insp.path,
                root_real=root_real,
                expected_session_id=sid,
                boundary=effective_boundary,
            )
            prefix_verified = ok_v
            prefix_verify_detail = v_reason
            if ok_v and binding_inode_changed:
                binding_rebound = True
        if local_insp is not None and chain is not None and chain.has_conflict:
            for tip_digest in chain.tips:
                tip_rec = chain.verified_receipts[tip_digest]
                ok_t, _, _ = verify_transcript_boundary(
                    local_insp.path,
                    root_real=root_real,
                    expected_session_id=sid,
                    boundary=tip_rec.reviewed_boundary,
                )
                if ok_t:
                    source_compatible_tips.append(tip_digest)

        # Evaluate unresolved pending observations (offset alone NEVER resolves an observation!).
        resolved_obs: list[str] = []
        unresolved_obs: list[dict[str, Any]] = []
        for obs in sess_obs:
            ob = obs.observed_boundary
            covered = False
            if chain is not None and not chain.has_conflict and effective_boundary is not None:
                if ob in chain.all_boundaries:
                    covered = True
                elif local_insp is not None and verify_prefix_inclusion_on_source(
                    local_insp.path,
                    root_real=root_real,
                    expected_session_id=sid,
                    observed_boundary=ob,
                    covering_boundary=effective_boundary,
                ):
                    covered = True
            if covered:
                resolved_obs.append(obs.digest)
            else:
                unresolved_obs.append(
                    {
                        "digest": obs.digest,
                        "observed_boundary": ob.to_dict(),
                        "reason": (
                            "coverage_unproven_without_source_or_exact_boundary_match"
                            if (effective_boundary is not None and local_insp is None)
                            else "not_yet_covered_by_verified_committed_receipt"
                        ),
                    }
                )

        # Determine exact Section 13 status classification.
        unverified_receipts = dict(chain.unverified_receipts) if chain else {}
        unknown_subsequent_activity = False
        needs_review = False
        unreviewed_tail_bytes = 0
        status: str

        if has_conflict:
            status = "conflicting_review_evidence"
            needs_review = True
        elif chain is not None and unverified_receipts and effective_boundary is None:
            status = "unverified_persistence_history"
            needs_review = True
            if local_insp is None:
                unknown_subsequent_activity = True
        elif local_insp is not None:
            if effective_boundary is None:
                status = "pending_source_available"
                needs_review = True
                unreviewed_tail_bytes = local_insp.file_size
            elif not prefix_verified:
                # Transcript prefix changed / replaced / truncated / mutable title slot modified!
                status = "pending_source_available"
                needs_review = True
                unreviewed_tail_bytes = local_insp.file_size
                conflict_reasons.append(f"Reviewed prefix mismatch on local transcript ({prefix_verify_detail})")
            else:
                if local_insp.file_size > effective_boundary.byte_offset:
                    status = "new_unreviewed_tail"
                    needs_review = True
                    unreviewed_tail_bytes = local_insp.file_size - effective_boundary.byte_offset
                elif unresolved_obs:
                    status = "pending_source_available"
                    needs_review = True
                else:
                    status = "reviewed_verified"
                    needs_review = False
        else:
            # Local source is unavailable on this machine.
            unknown_subsequent_activity = True
            if unresolved_obs:
                status = "known_pending_source_unavailable"
                needs_review = True
            elif effective_boundary is not None:
                status = "reviewed_source_unavailable"
                needs_review = False
            else:
                status = "unverified_persistence_history"
                needs_review = True

        # Local source metadata (never written into portable state).
        local_source_info: dict[str, Any] | None = None
        if local_insp is not None:
            local_source_info = {
                "filename": local_insp.filename,
                "file_size": local_insp.file_size,
                "valid_jsonl_offset": local_insp.valid_jsonl_offset,
                "trusted_offset": local_insp.trusted_offset,
                "trusted_prefix_sha256": local_insp.trusted_sha256,
                "record_count": local_insp.record_count,
                "has_title_slot": local_insp.has_title_slot,
                "has_torn_tail": local_insp.has_torn_tail,
                "malformed_at_offset": local_insp.malformed_at_offset,
                "trust_limit_reasons": list(local_insp.trust_limit_reasons),
                "is_current_session": local_insp.is_current_env_session,
                "is_fork": local_insp.is_fork,
                "parent_session": local_insp.parent_session,
                "binding_inode_changed": binding_inode_changed,
                "binding_rebound": binding_rebound,
            }

        session_reports.append(
            {
                "session_key": skey,
                "source_namespace": ns,
                "session_id": sid,
                "status": status,
                "needs_review": needs_review,
                "unknown_subsequent_activity": unknown_subsequent_activity,
                "source_available": local_insp is not None,
                "effective_tip_receipt": effective_tip,
                "effective_boundary": effective_boundary.to_dict() if effective_boundary else None,
                "common_boundary": chain.common_boundary.to_dict() if (chain and chain.common_boundary) else None,
                "prefix_verified": prefix_verified,
                "prefix_verify_detail": prefix_verify_detail,
                "unreviewed_tail_bytes": unreviewed_tail_bytes,
                "verified_receipt_count": len(chain.verified_receipts) if chain else 0,
                "receipt_tips": list(chain.tips) if chain else [],
                "source_compatible_tips": source_compatible_tips,
                "unverified_receipts": unverified_receipts,
                "conflict_reasons": conflict_reasons,
                "resolved_observations": resolved_obs,
                "unresolved_observations": unresolved_obs,
                "local_source": local_source_info,
            }
        )

    status_counts: dict[str, int] = {}
    for sr in session_reports:
        st_name = sr["status"]
        status_counts[st_name] = status_counts.get(st_name, 0) + 1

    # Global completeness honesty: local discovery NEVER proves global completeness across machines.
    discovery_status = (
        "verified_local_only" if discovery.discovery_complete else "unsupported_or_incomplete_discovery"
    )
    if discovery.store_status in ("store_unavailable", "permission_denied", "unsafe_symlink_store", "unsupported_custom_store", "invalid_store"):
        discovery_status = "unsupported_or_incomplete_discovery"

    return {
        "schema_version": bc.SCHEMA_VERSION,
        "workspace_status": workspace_status,
        "workspace_id": ws_id,
        "workspace_conflicts": workspace_conflicts,
        "git": {
            "is_git_repo": is_git,
            "has_head": has_head,
            "is_shallow": is_shallow,
            "object_format": repo_obj_fmt,
        },
        "discovery": {
            "status": discovery_status,
            "store_status": discovery.store_status,
            "discovery_complete": discovery.discovery_complete,
            "global_completeness_claimed": False,
            "current_session_id": discovery.current_session_id,
            "env_validation_note": discovery.env_validation_note,
            "duplicate_session_ids": discovery.duplicate_session_ids,
            "excluded_counts": discovery.excluded_counts,
            "warnings": discovery.warnings,
            "errors": discovery.errors,
        },
        "portable_records": {
            "committed_receipts": len(committed_receipts),
            "committed_observations": len(committed_observations),
            "uncommitted_receipts": uncommitted_receipts,
            "staged_receipts": staged_receipts,
            "uncommitted_observations": uncommitted_observations,
            "invalid_committed_records": invalid_committed_records,
            "invalid_worktree_records": invalid_worktree_records,
            "read_errors": comm_rec_errs + comm_obs_errs + wt_rec_errs + wt_obs_errs + bindings_errs,
        },
        "counts": {
            "total_sessions": len(session_reports),
            "needs_review": sum(1 for sr in session_reports if sr["needs_review"]),
            "by_status": status_counts,
        },
        "sessions": session_reports,
    }


def capture_review_boundaries(
    root: Path,
    *,
    session_ids: Sequence[str] | None = None,
    omp_sessions_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    ref: str = "HEAD",
) -> dict[str, Any]:
    """Capture verified frozen review boundaries BEFORE acknowledgement (read-only).

    Only captures up to `trusted_offset` (never crosses torn, malformed, compacted,
    externalized, truncated, or branch-ambiguous regions). Never advances past the
    frozen boundary if more bytes are appended later.
    """
    root_real = root.resolve(strict=True)
    report = evaluate_ledger_status(root_real, omp_sessions_dir=omp_sessions_dir, env=env, ref=ref)
    if report["workspace_conflicts"]:
        raise LedgerError("Workspace identity conflict: " + "; ".join(report["workspace_conflicts"]))

    discovery = discover_omp_sessions(root_real, omp_sessions_dir=omp_sessions_dir, env=env)
    requested = set(session_ids) if session_ids is not None else None

    captured: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    by_sid = {sr["session_id"]: sr for sr in report["sessions"]}

    if requested is not None:
        for req_sid in sorted(requested):
            if req_sid in discovery.duplicate_session_ids:
                skipped.append({"session_id": req_sid, "reason": "duplicate_native_session_id"})
                continue
            if req_sid not in discovery.sessions:
                skipped.append({"session_id": req_sid, "reason": "source_unavailable_or_unverified"})
                continue

    for sid, insp in sorted(discovery.sessions.items()):
        if requested is not None and sid not in requested:
            continue
        sr = by_sid.get(sid)
        if insp.trusted_offset <= 0:
            skipped.append(
                {
                    "session_id": sid,
                    "reason": "no_trustworthy_prefix_available",
                    "details": list(insp.trust_limit_reasons),
                }
            )
            continue

        eff_bnd = sr["effective_boundary"] if sr else None
        eff_tip = sr["effective_tip_receipt"] if sr else None
        has_conflict = bool(sr and sr["status"] == "conflicting_review_evidence")
        prefix_verified = sr["prefix_verified"] if sr else None
        reconcile_tips: list[str] = []

        if has_conflict and sr:
            # Source verification required to reconcile competing tips!
            if set(sr["source_compatible_tips"]) == set(sr["receipt_tips"]) and sr["receipt_tips"]:
                reconcile_tips = list(sr["receipt_tips"])
            else:
                skipped.append(
                    {
                        "session_id": sid,
                        "reason": "unresolved_conflicting_review_evidence",
                        "details": sr["conflict_reasons"],
                    }
                )
                continue

        # Already fully reviewed through trusted_offset with verified prefix and no conflicts/unresolved obs?
        if (
            not has_conflict
            and eff_bnd is not None
            and prefix_verified is True
            and eff_bnd["byte_offset"] == insp.trusted_offset
            and eff_bnd["prefix_sha256"] == insp.trusted_sha256
            and not (sr and sr["unresolved_observations"])
        ):
            skipped.append({"session_id": sid, "reason": "already_reviewed_through_trusted_boundary"})
            continue

        previous_receipt_sha256 = eff_tip
        previous_boundary = eff_bnd
        extra_reconciled: list[str] = []
        requires_correction = False

        if reconcile_tips:
            previous_receipt_sha256 = reconcile_tips[0]
            # Look up tip boundary from committed tree if needed.
            committed_blobs, _ = _read_git_tree_json_records(root_real, bc.SESSION_REVIEWS_REL_DIR, ref=ref)
            tip_rel = f"{bc.SESSION_REVIEWS_REL_DIR}/{previous_receipt_sha256}.json"
            tip_rec, _ = _parse_receipt_model(committed_blobs[tip_rel], tip_rel, "committed", report["workspace_id"])
            assert tip_rec is not None
            previous_boundary = tip_rec.reviewed_boundary.to_dict()
            extra_reconciled = reconcile_tips[1:]
        elif eff_bnd is not None and prefix_verified is False:
            # Prefix changed in place or truncated — append correction receipt.
            requires_correction = True

        captured.append(
            {
                "source_namespace": SOURCE_NAMESPACE_OMP,
                "session_id": sid,
                "transcript_path": str(insp.path),
                "dev": insp.dev,
                "ino": insp.ino,
                "file_size": insp.file_size,
                "previous_receipt_sha256": previous_receipt_sha256,
                "previous_boundary": previous_boundary,
                "reconciled_receipt_sha256s": extra_reconciled,
                "reviewed_boundary": {
                    "byte_offset": insp.trusted_offset,
                    "prefix_sha256": insp.trusted_sha256,
                },
                "requires_correction_outcome": requires_correction,
                "partial_due_to_trust_limits": insp.trusted_offset < insp.file_size,
                "trust_limit_reasons": list(insp.trust_limit_reasons),
            }
        )

    return {
        "workspace_id": report["workspace_id"],
        "discovery": report["discovery"],
        "captured": captured,
        "skipped": skipped,
    }


def _print_human_status(report: dict[str, Any]) -> None:
    print("=" * 68)
    print("SecondBrain Session Ledger Status")
    print("=" * 68)
    ws = report["workspace_status"]
    ws_id = report["workspace_id"]
    print(f"Workspace Identity : {ws}" + (f" ({ws_id})" if ws_id else ""))
    disc = report["discovery"]
    print(f"Discovery          : {disc['status']} (store={disc['store_status']}, complete={disc['discovery_complete']})")
    print("Global Coverage    : Local-only (clone restores last shared checkpoint, not unshared local sessions)")
    pr = report["portable_records"]
    print(
        f"Portable Records   : {pr['committed_receipts']} committed receipts | "
        f"{pr['committed_observations']} committed observations | "
        f"{len(pr['uncommitted_receipts'])} uncommitted receipts (non-acknowledging)"
    )
    cnt = report["counts"]
    print(f"Sessions           : {cnt['total_sessions']} total | {cnt['needs_review']} needing review")
    if report["workspace_conflicts"]:
        print("WORKSPACE CONFLICTS:")
        for c in report["workspace_conflicts"]:
            print(f"  - {c}")
    if disc["warnings"]:
        print("DISCOVERY WARNINGS:")
        for w in disc["warnings"]:
            print(f"  - {w}")
    if report["sessions"]:
        print("-" * 68)
        for sr in report["sessions"]:
            bnd = sr["effective_boundary"]
            bnd_s = f"{bnd['byte_offset']} B ({bnd['prefix_sha256'][:12]}…)" if bnd else "none"
            tail_s = f" | unreviewed_tail={sr['unreviewed_tail_bytes']} B" if sr["unreviewed_tail_bytes"] else ""
            unk_s = " | unknown_subsequent_activity" if sr["unknown_subsequent_activity"] else ""
            print(f"  - [{sr['status']}] {sr['session_key']} | reviewed={bnd_s}{tail_s}{unk_s}")
            for reason in sr["conflict_reasons"]:
                print(f"      conflict: {reason}")
            for uo in sr["unresolved_observations"]:
                print(
                    f"      unresolved observation {uo['digest'][:12]}… @ {uo['observed_boundary']['byte_offset']} B "
                    f"({uo['reason']})"
                )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="SecondBrain portable verified-prefix OMP session ledger"
    )
    parser.add_argument("--root", type=Path, default=None, help="Override workspace root directory")
    parser.add_argument(
        "--omp-sessions-dir",
        type=Path,
        default=None,
        help="Override verified OMP sessions directory (default: ~/.omp/agent/sessions)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Read-only inspection of sessions, receipts, and observations")
    p_status.add_argument("--json", action="store_true", help="Emit deterministic JSON output")

    p_cap = sub.add_parser("capture", help="Read-only capture of verified frozen review boundaries")
    p_cap.add_argument("--session", action="append", default=None, help="Specific native session ID to capture (repeatable)")
    p_cap.add_argument("--json", action="store_true", help="Emit deterministic JSON output")

    p_init = sub.add_parser("init-workspace", help="Lazily initialize state/workspace.json if absent")
    p_init.add_argument("--json", action="store_true", help="Emit deterministic JSON output")

    p_verify = sub.add_parser("verify-boundary", help="Verify a transcript against a specific byte offset and SHA-256")
    p_verify.add_argument("--session", required=True, help="Full native session ID")
    p_verify.add_argument("--offset", required=True, type=int, help="Byte offset at complete JSONL record")
    p_verify.add_argument("--sha256", required=True, help="Expected 64-hex SHA-256 prefix digest")
    p_verify.add_argument("--json", action="store_true", help="Emit deterministic JSON output")

    p_rebind = sub.add_parser("rebind", help="Update local/session-bindings.json for verified local or restored cross-root transcripts")
    p_rebind.add_argument(
        "--transcript",
        action="append",
        default=None,
        help="Explicit local path to a restored transcript for cross-root verification & local binding (repeatable; never acknowledges)",
    )
    p_rebind.add_argument(
        "--session-id",
        default=None,
        help="Optional expected native session ID to enforce when rebinding a single --transcript",
    )
    p_rebind.add_argument("--json", action="store_true", help="Emit deterministic JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = args.root.resolve() if args.root else bc.default_repo_root()

    if args.command == "status":
        report = evaluate_ledger_status(root, omp_sessions_dir=args.omp_sessions_dir)
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            _print_human_status(report)
        has_errors = bool(report["workspace_conflicts"] or report["portable_records"]["invalid_committed_records"])
        return 1 if has_errors else 0

    if args.command == "capture":
        try:
            cap = capture_review_boundaries(
                root,
                session_ids=args.session,
                omp_sessions_dir=args.omp_sessions_dir,
            )
        except LedgerError as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
            else:
                print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(cap, indent=2, sort_keys=True))
        else:
            print(f"Captured {len(cap['captured'])} session boundary/boundaries ({len(cap['skipped'])} skipped).")
            for item in cap["captured"]:
                rb = item["reviewed_boundary"]
                print(f"  - {item['session_id']}: {rb['byte_offset']} B ({rb['prefix_sha256'][:12]}…)")
        return 0

    if args.command == "init-workspace":
        try:
            ws_id, created = bc.ensure_workspace_identity(root)
        except bc.BrainError as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
            else:
                print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        out = {"ok": True, "workspace_id": ws_id, "created": created}
        if args.json:
            print(json.dumps(out, indent=2, sort_keys=True))
        else:
            state = "initialized" if created else "already initialized"
            print(f"Workspace {state}: {ws_id}")
        return 0

    if args.command == "verify-boundary":
        root_real = root.resolve(strict=True)
        disc = discover_omp_sessions(root_real, omp_sessions_dir=args.omp_sessions_dir)
        insp = disc.sessions.get(args.session)
        if insp is None:
            res = {"ok": False, "reason": "session_not_found_or_ambiguous"}
        else:
            bnd = PrefixBoundary(byte_offset=args.offset, prefix_sha256=args.sha256)
            ok, reason, _ = verify_transcript_boundary(
                insp.path,
                root_real=root_real,
                expected_session_id=args.session,
                boundary=bnd,
            )
            res = {"ok": ok, "reason": reason, "session_id": args.session, "boundary": bnd.to_dict()}
        if args.json:
            print(json.dumps(res, indent=2, sort_keys=True))
        else:
            print(f"verify-boundary: ok={res['ok']} ({res['reason']})")
        return 0 if res["ok"] else 1

    if args.command == "rebind":
        root_real = root.resolve(strict=True)
        if args.transcript:
            if args.session_id and len(args.transcript) != 1:
                msg = "--session-id may only be specified with a single --transcript path"
                if args.json:
                    print(json.dumps({"ok": False, "error": msg, "acknowledged": False}, indent=2, sort_keys=True))
                else:
                    print(f"ERROR: {msg}", file=sys.stderr)
                return 1
            rebound: list[dict[str, Any]] = []
            try:
                for tp in args.transcript:
                    rebound.append(
                        rebind_cross_root_transcript(root_real, Path(tp), expected_session_id=args.session_id)
                    )
            except (bc.BrainError, OSError) as exc:
                if args.json:
                    print(json.dumps({"ok": False, "error": str(exc), "acknowledged": False}, indent=2, sort_keys=True))
                else:
                    print(f"ERROR: {exc}", file=sys.stderr)
                return 1
            out = {
                "ok": True,
                "workspace_id": rebound[0]["workspace_id"],
                "bound_sessions": sorted({r["session_id"] for r in rebound}),
                "rebound": rebound,
                "acknowledged": False,
            }
            if args.json:
                print(json.dumps(out, indent=2, sort_keys=True))
            else:
                print(
                    f"Rebound {len(rebound)} verified transcript(s) locally for workspace {out['workspace_id']} "
                    "(local-only binding; zero sessions acknowledged)."
                )
            return 0

        ws_id, ws_errs = bc.load_workspace(root_real)
        if ws_errs or ws_id is None:
            msg = "; ".join(ws_errs) if ws_errs else "Workspace is not initialized (state/workspace.json absent)"
            if args.json:
                print(json.dumps({"ok": False, "error": msg}, indent=2, sort_keys=True))
            else:
                print(f"ERROR: {msg}", file=sys.stderr)
            return 1
        disc = discover_omp_sessions(root_real, omp_sessions_dir=args.omp_sessions_dir)
        try:
            update_session_bindings(root_real, ws_id, list(disc.sessions.values()))
        except (bc.BrainError, OSError) as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
            else:
                print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        out = {"ok": True, "workspace_id": ws_id, "bound_sessions": sorted(disc.sessions.keys()), "acknowledged": False}
        if args.json:
            print(json.dumps(out, indent=2, sort_keys=True))
        else:
            print(f"Bound {len(out['bound_sessions'])} local session(s) for workspace {ws_id}.")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
