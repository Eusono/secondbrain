#!/usr/bin/env python3
"""Shared stdlib-only helpers for SecondBrain tooling.

Clean-room Python 3.11+ implementation providing:
- Repo-relative path validation and symlink-escape protection
- Safe workspace file and knowledge-area inventory (Git + restricted fallback)
- Portable configuration (`state/config.json`) and workspace UUIDv4 (`state/workspace.json`) helpers
- Canonical template remote URL detection and credential-free redaction
- Explicit checkpoint inclusion/exclusion evaluation
- POSIX file locking and atomic file replacement
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import platform
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Mapping, Sequence

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]


MIN_PYTHON_VERSION = (3, 11)
MIN_PYTHON_STR = "3.11"
SCHEMA_VERSION = 1
RECEIPT_SCHEMA_VERSION = 1
OBSERVATION_SCHEMA_VERSION = 1
PREFIX_FORMAT_VERSION = 1
CONFIG_REL_PATH = "state/config.json"
WORKSPACE_REL_PATH = "state/workspace.json"
SESSION_REVIEWS_REL_DIR = "state/session-reviews"
SESSION_OBSERVATIONS_REL_DIR = "state/session-observations"
SESSION_BINDINGS_REL_PATH = "local/session-bindings.json"
CHECKPOINT_LOCK_REL_PATH = "local/locks/checkpoint.lock"
CHECKPOINT_JOURNAL_REL_DIR = "local/checkpoint-journals"
DASHBOARD_REL_PATH = "dashboard/index.html"
HEX64_RE = re.compile(r"\A[0-9a-f]{64}\Z")
HEX40_RE = re.compile(r"\A[0-9a-f]{40}\Z")
TEMPLATE_REPO_SLUG = "eusono/secondbrain"

RESERVED_TOP_LEVEL_DIRS = frozenset(
    {
        "_inbox",
        "_meta",
        "_templates",
        "dashboard",
        "local",
        "memory",
        "scratch",
        "secrets",
        "skills",
        "state",
        "transcripts",
        "venv",
    }
)

ALWAYS_DENIED_PREFIXES = (
    ".git/",
    ".omp/",
    ".claude/",
    ".gemini/",
    ".cursor/",
    ".venv/",
    "venv/",
    ".pytest_cache/",
    "local/",
    "scratch/",
    "secrets/",
    "transcripts/",
)

SENSITIVE_DIR_NAMES = frozenset(
    {
        ".git",
        ".omp",
        ".claude",
        ".gemini",
        ".cursor",
        ".venv",
        "venv",
        ".pytest_cache",
        "__pycache__",
        "node_modules",
        "local",
        "scratch",
        "secrets",
        "transcripts",
    }
)

SENSITIVE_SUFFIXES = frozenset(
    {
        ".db",
        ".db-journal",
        ".db-shm",
        ".db-wal",
        ".enc",
        ".key",
        ".p12",
        ".pem",
        ".pfx",
        ".pyc",
        ".pyo",
        ".sqlite",
        ".sqlite3",
    }
)

SENSITIVE_BASENAMES = frozenset({".DS_Store", ".env", ".envrc", "Thumbs.db"})

DB_VARIANT_RE = re.compile(r"\.(?:db|sqlite|sqlite3)(?:[.-].+)?$", re.IGNORECASE)

STANDARD_ROOT_FILES = frozenset(
    {
        ".gitattributes",
        ".gitignore",
        "AGENTS.md",
        "CLAUDE.md",
        "GEMINI.md",
        "LICENSE",
        "README.md",
        "constraints-log.md",
        "constraints.md",
    }
)

FORBIDDEN_GIT_ENV_OVERRIDES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_SUPER_PREFIX",
    "GIT_PREFIX",
)

STANDARD_PORTABLE_PREFIXES = (
    ".agents/skills/",
    "_inbox/",
    "_meta/",
    "_templates/",
    "memory/",
    "skills/",
    "state/",
)

ALLOWED_REMOTE_APPROVALS = frozenset({"unconfigured", "denied", "approved"})
ALLOWED_RETRIEVAL_ENGINES = frozenset({"fts5", "direct"})
ALLOWED_RECENCY_MODES = frozenset({"none", "gentle", "strong", "doc_date"})
MAX_SEARCH_LIMIT = 1000
REQUIRED_SEARCH_DB_TABLES = frozenset({"meta", "indexed_files", "sections", "sections_fts"})
REQUIRED_SEARCH_META_COLS = frozenset({"key", "value"})
REQUIRED_SEARCH_INDEXED_FILES_COLS = frozenset(
    {"path", "sha256", "size", "mtime_ns", "ctime_ns", "dev", "ino", "title", "doc_kind", "doc_status", "doc_date"}
)
REQUIRED_SEARCH_SECTIONS_COLS = frozenset(
    {"id", "path", "ordinal", "title", "heading", "body", "identifiers", "start_line", "end_line", "doc_kind", "doc_status", "doc_date"}
)
REQUIRED_SEARCH_FTS_COLS = frozenset({"section_key", "path", "title", "heading", "body", "identifiers"})
REQUIRED_SEARCH_FTS_SHADOW_TABLES = frozenset(
    {"sections_fts_data", "sections_fts_idx", "sections_fts_content", "sections_fts_docsize", "sections_fts_config"}
)
FTS5_VIRTUAL_TABLE_RE = re.compile(r"^\s*CREATE\s+VIRTUAL\s+TABLE\b.+\bUSING\s+fts5\s*\(", re.IGNORECASE | re.DOTALL)

ALLOWED_CRED_REF_KEYS = frozenset(
    {
        "env_var",
        "key_path",
        "location",
        "notes",
        "owner",
        "provider",
        "scope",
        "service",
        "store",
    }
)

FORBIDDEN_CRED_REF_KEYS = frozenset(
    {
        "access_key",
        "api_key",
        "apikey",
        "auth_token",
        "bearer_token",
        "client_secret",
        "credential",
        "passphrase",
        "passwd",
        "password",
        "private_key",
        "secret",
        "secret_key",
        "token",
        "value",
    }
)

DEFAULT_CONFIG: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "retrieval": {
        "engine": "fts5",
        "fallback": "direct",
        "tokenizer": "unicode61",
        "bm25_weights": {
            "title": 4.0,
            "heading": 2.5,
            "body": 1.0,
            "path": 1.5,
        },
        "recency_mode": "none",
        "exclude_paths": [
            "dashboard/",
            "state/session-reviews/",
            "state/session-observations/",
            "_templates/",
            "_meta/tests/",
        ],
        "default_limit": 10,
    },
    "checkpoint": {
        "local_only": True,
        "include_registered_areas": True,
        "extra_allow_roots": [],
        "deny_prefixes": [
            "local/",
            "scratch/",
            "secrets/",
            "transcripts/",
            "personal/code/",
            "work/code/",
            "lab/code/",
            ".git/",
            ".omp/",
            ".claude/",
            ".gemini/",
            ".cursor/",
        ],
    },
    "remote_policy": {
        "approval": "unconfigured",
        "approved_remote_name": None,
        "approved_remote_url": None,
        "auto_remote_in_checkpoint": False,
        "notes": (
            "Checkpointing is always local-only. Remote sync is a separate "
            "owner-authorized action and must never target the public "
            "SecondBrain template repository."
        ),
    },
    "credential_references": [],
}


class BrainError(RuntimeError):
    """Base error for SecondBrain tooling."""


class PathSafetyError(BrainError):
    """Raised when a path escapes the workspace root or is invalid."""


class StateError(BrainError):
    """Raised when portable state or configuration is corrupt or invalid."""


class LockError(BrainError):
    """Raised when a workspace lock cannot be acquired."""


class UnsupportedPlatformError(BrainError):
    """Raised when a platform lacks required POSIX primitives."""


@dataclass(frozen=True)
class InventoryResult:
    """Result of safe workspace file and knowledge-area discovery."""

    files: list[str]
    areas: list[str]
    source: str  # "git" | "filesystem"
    complete: bool
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    excluded_nested_repos: list[str] = field(default_factory=list)
    excluded_sensitive: list[str] = field(default_factory=list)
    excluded_unsafe: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class GitignoreRule:
    """Single compiled gitignore rule for non-Git fallback discovery."""

    negated: bool
    dir_only: bool
    raw_body: str
    rx_primary: re.Pattern[str]
    rx_under: re.Pattern[str] | None = None


def default_repo_root() -> Path:
    """Return the repository root containing `_meta/brain_common.py`."""
    return Path(__file__).resolve().parent.parent


def canonical_json_dumps(data: Any) -> str:
    """Serialize JSON deterministically (sorted keys, UTF-8, LF newline, strict finite JSON)."""
    return json.dumps(data, sort_keys=True, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def canonical_json_bytes(data: Any) -> bytes:
    """Return canonical UTF-8 bytes used for content-addressed SHA-256 digests."""
    return canonical_json_dumps(data).encode("utf-8")


def sha256_bytes(payload: bytes) -> str:
    """Return lowercase 64-hex SHA-256 digest of `payload`."""
    return hashlib.sha256(payload).hexdigest()


def sha256_canonical_json(data: Any) -> str:
    """Return lowercase 64-hex SHA-256 digest of canonical serialized JSON."""
    return sha256_bytes(canonical_json_bytes(data))


def collect_runtime_capabilities(root: Path | None = None) -> dict[str, Any]:
    """Read-only probe of interpreter, SQLite/FTS5, Git, and OS/filesystem capabilities.

    Machine-specific values (such as `python.executable`) are for local runtime diagnostics
    only and must NEVER be written to tracked portable state or dashboard snapshots.
    """
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= MIN_PYTHON_VERSION

    fts5_ok = False
    try:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE _fts5_probe USING fts5(content)")
            fts5_ok = True
        finally:
            conn.close()
    except sqlite3.Error:
        fts5_ok = False

    git_bin = shutil.which("git")
    git_ver = None
    git_name_ok: bool | None = None
    git_email_ok: bool | None = None
    if git_bin:
        try:
            proc = subprocess.run([git_bin, "--version"], capture_output=True, text=True, timeout=5, check=False)
            if proc.returncode == 0:
                git_ver = proc.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            git_ver = None
        if git_ver:
            cwd_args = ["-C", str(root)] if root is not None and root.is_dir() else []
            try:
                env = os.environ.copy()
                env["GIT_OPTIONAL_LOCKS"] = "0"
                p_name = subprocess.run(
                    [git_bin, *cwd_args, "config", "--get", "user.name"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                p_email = subprocess.run(
                    [git_bin, *cwd_args, "config", "--get", "user.email"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                git_name_ok = bool(p_name.returncode == 0 and p_name.stdout.strip())
                git_email_ok = bool(p_email.returncode == 0 and p_email.stdout.strip())
            except (OSError, subprocess.TimeoutExpired):
                git_name_ok = None
                git_email_ok = None

    omp_bin = shutil.which("omp")
    omp_ver = None
    if omp_bin:
        try:
            proc = subprocess.run([omp_bin, "--version"], capture_output=True, text=True, timeout=5, check=False)
            if proc.returncode == 0:
                omp_ver = proc.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            omp_ver = None

    supports_dir_fd = os.open in getattr(os, "supports_dir_fd", set())
    return {
        "python": {
            "executable": sys.executable,
            "version": py_ver,
            "supported_min": MIN_PYTHON_STR,
            "ok": py_ok,
        },
        "sqlite_fts5": {
            "sqlite_version": sqlite3.sqlite_version,
            "fts5_available": fts5_ok,
            "direct_fallback_available": True,
        },
        "platform": {
            "system": platform.system(),
            "machine": platform.machine(),
            "posix_fcntl_available": fcntl is not None,
            "dir_fd_supported": supports_dir_fd,
            "o_nofollow_supported": hasattr(os, "O_NOFOLLOW"),
            "o_directory_supported": hasattr(os, "O_DIRECTORY"),
            "symlinks_supported": hasattr(os, "symlink"),
        },
        "git": {
            "available": bool(git_ver),
            "version": git_ver,
            "user_name_configured": git_name_ok,
            "user_email_configured": git_email_ok,
        },
        "omp_optional": {
            "available": bool(omp_bin),
            "version": omp_ver,
        },
    }

def _strip_url_wrappers(raw: str) -> tuple[str, str]:
    """Split optional Git remote helper prefix (e.g. `git::https://...`) from inner URL."""
    m = re.match(r"^([A-Za-z0-9_+.-]+::)(.+)$", raw)
    if m:
        return m.group(1), m.group(2)
    return "", raw


def is_template_remote_url(url: str) -> bool:
    """Return True if `url` canonically targets the public `Eusono/SecondBrain` repo.

    Never raises `ValueError` on malformed brackets or non-numeric ports.
    """
    raw = url.strip()
    if not raw:
        return False

    _, inner = _strip_url_wrappers(raw)
    path_part = ""

    if "://" in inner:
        try:
            parsed = urllib.parse.urlsplit(inner)
            path_part = urllib.parse.unquote(parsed.path)
        except ValueError:
            after_scheme = inner.split("://", 1)[1]
            slash_idx = after_scheme.find("/")
            if slash_idx == -1:
                return False
            path_part = urllib.parse.unquote(after_scheme[slash_idx:].split("?", 1)[0].split("#", 1)[0])
    else:
        scp = re.match(r"^(?:[^@/\s]+@)?([^:/\s]+):(.+)$", inner)
        if scp:
            raw_path = scp.group(2).split("?", 1)[0].split("#", 1)[0]
            path_part = urllib.parse.unquote(raw_path)
        else:
            path_part = urllib.parse.unquote(inner.split("?", 1)[0].split("#", 1)[0])

    cleaned = path_part.strip().strip("/")
    while cleaned.lower().endswith(".git"):
        cleaned = cleaned[:-4].rstrip("/")
    segments = [seg.lower() for seg in cleaned.split("/") if seg]
    return len(segments) >= 2 and "/".join(segments[-2:]) == TEMPLATE_REPO_SLUG


def redact_remote_url(url: str) -> str:
    """Strip any embedded credentials/userinfo (including wrapped/malformed URLs)."""
    raw = url.strip()
    if not raw:
        return raw

    wrapper, inner = _strip_url_wrappers(raw)

    if "://" in inner:
        # First strip any `userinfo@` immediately following `://` before invoking urlsplit,
        # handling wrapped URLs and malformed ports safely.
        scheme_part, rest = inner.split("://", 1)
        slash_idx = rest.find("/")
        authority = rest if slash_idx == -1 else rest[:slash_idx]
        path_tail = "" if slash_idx == -1 else rest[slash_idx:].split("?", 1)[0].split("#", 1)[0]
        if "@" in authority:
            authority = authority.rsplit("@", 1)[1]
        candidate = f"{scheme_part}://{authority}{path_tail}"
        try:
            parsed = urllib.parse.urlsplit(candidate)
            # Access port inside try/except so malformed ports never raise.
            port = parsed.port
            host = parsed.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            netloc = f"{host}:{port}" if port is not None else host
            rebuilt = urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
            if "@" in netloc or not host:
                return "<redacted remote URL>"
            return f"{wrapper}{rebuilt}"
        except ValueError:
            # Fail safe: never echo potentially credential-bearing malformed authority.
            return "<redacted remote URL>"

    # SCP-style SSH URL: validate authority strictly and reject multiple `@` characters.
    if ":" in inner:
        authority, path_tail = inner.split(":", 1)
        if "/" not in authority and not any(ch.isspace() for ch in authority):
            if "@" in authority:
                if authority.count("@") != 1:
                    return "<redacted remote URL>"
                _, host = authority.split("@", 1)
                if not host or "@" in host:
                    return "<redacted remote URL>"
                clean_path = path_tail.split("?", 1)[0].split("#", 1)[0]
                return f"{wrapper}{host}:{clean_path}"

    if "@" in inner:
        return "<redacted remote URL>"
    return f"{wrapper}{inner.split('?', 1)[0].split('#', 1)[0]}"


def normalize_rel_posix(
    raw_path: str | Path,
    *,
    strip_whitespace: bool = False,
    normalize_separators: bool = False,
) -> str:
    """Validate and normalize a repo-relative POSIX path string.

    - Preserves literal filename whitespace (`strip_whitespace=False`) and literal POSIX
      backslashes (`normalize_separators=False`) so Git paths are never mangled.
    - Rejects NUL bytes, absolute paths, Windows drive prefixes, and `..` segments.
    """
    raw = raw_path.as_posix() if isinstance(raw_path, Path) else str(raw_path)
    if "\x00" in raw:
        raise PathSafetyError("Path contains NUL byte")
    cleaned = raw.replace("\\", "/") if (normalize_separators or os.name == "nt") else raw
    if strip_whitespace:
        cleaned = cleaned.strip()
    if not cleaned or not cleaned.strip():
        raise PathSafetyError("Empty path is not allowed")
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned):
        raise PathSafetyError(f"Absolute path is not allowed: {raw!r}")
    pure = PurePosixPath(cleaned)
    parts: list[str] = []
    for part in pure.parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise PathSafetyError(f"Parent traversal '..' is not allowed: {raw!r}")
        parts.append(part)
    if not parts:
        raise PathSafetyError(f"Path resolves to workspace root: {raw!r}")
    return "/".join(parts)


def resolve_safe_path(
    root: Path,
    rel_path: str | Path,
    *,
    allow_symlink_leaf: bool = False,
    allow_symlink_dirs: bool = False,
    strip_whitespace: bool = False,
) -> Path:
    """Resolve `rel_path` strictly within `root`, rejecting symlink escapes.

    Every existing ancestor directory component is checked via `lstat`, so even a
    non-existent leaf beneath a symlinked parent directory is rejected when
    `allow_symlink_dirs=False`.
    """
    root_real = root.resolve(strict=True)
    rel_posix = normalize_rel_posix(rel_path, strip_whitespace=strip_whitespace)
    parts = rel_posix.split("/")
    current = root_real
    for idx, part in enumerate(parts):
        current = current / part
        is_last = idx == len(parts) - 1
        if os.path.lexists(current):
            if current.is_symlink():
                if not is_last and not allow_symlink_dirs:
                    raise PathSafetyError(f"Symlink directory component rejected: {rel_posix}")
                if is_last and not allow_symlink_leaf:
                    raise PathSafetyError(f"Symlink target rejected: {rel_posix}")
                target_real = current.resolve(strict=False)
                if not target_real.is_relative_to(root_real):
                    raise PathSafetyError(f"Symlink escapes workspace root: {rel_posix}")
    resolved = (root_real / rel_posix).resolve(strict=False)
    if not resolved.is_relative_to(root_real):
        raise PathSafetyError(f"Resolved path escapes workspace root: {rel_posix}")
    return root_real / rel_posix


def is_sensitive_path(
    rel_posix: str,
    extra_deny_prefixes: Sequence[str] = (),
) -> bool:
    """Return True if a repo-relative path belongs to a sensitive/excluded zone.

    Shared consistently across Git inventory, filesystem fallback, and checkpoint
    inclusion evaluation.
    """
    normalized = rel_posix.lstrip("/")
    if not normalized:
        return True

    parts = normalized.split("/")
    basename = parts[-1]

    # Hidden path components: allow only root `.gitignore`, `.gitkeep` leaves,
    # and `.agents/skills/...` adapters.
    for idx, seg in enumerate(parts):
        if not seg.startswith("."):
            continue
        is_last = idx == len(parts) - 1
        if idx == 0 and is_last and seg in (".gitignore", ".gitattributes"):
            continue
        if is_last and seg == ".gitkeep":
            continue
        if idx == 0 and seg == ".agents":
            if len(parts) >= 2 and parts[1] == "skills":
                continue
            return True
        return True

    # Deny sensitive directory names anywhere in the path.
    if any(seg in SENSITIVE_DIR_NAMES for seg in parts):
        return True

    all_prefixes = list(ALWAYS_DENIED_PREFIXES) + [
        p if p.endswith("/") else f"{p}/" for p in extra_deny_prefixes if p
    ]
    for prefix in all_prefixes:
        bare = prefix.rstrip("/")
        if normalized == bare or normalized.startswith(prefix):
            return True

    # Deny local code overlays under any top-level knowledge area (`<area>/code/...`).
    if len(parts) >= 2 and parts[1] == "code":
        return True

    # Deny legacy generated HTML under _meta/.
    if len(parts) == 2 and parts[0] == "_meta" and basename.endswith(".html"):
        return True

    if basename in SENSITIVE_BASENAMES or basename.startswith(".env."):
        return True
    lowered = basename.lower()
    if lowered.endswith(".transcript.jsonl"):
        return True
    if DB_VARIANT_RE.search(lowered):
        return True
    for suffix in SENSITIVE_SUFFIXES:
        if lowered.endswith(suffix):
            return True

    return False


def find_nested_repo_root(
    root_real: Path,
    rel_posix: str,
    cache: dict[str, bool],
) -> str | None:
    """Return the relative nested-repo root if the path itself or any ancestor contains `.git`."""
    parts = rel_posix.split("/")
    for depth in range(1, len(parts) + 1):
        dir_rel = "/".join(parts[:depth])
        is_nested = cache.get(dir_rel)
        if is_nested is None:
            candidate = root_real / dir_rel
            if candidate.is_dir() and not candidate.is_symlink():
                is_nested = os.path.lexists(candidate / ".git")
            else:
                is_nested = False
            cache[dir_rel] = is_nested
        if is_nested:
            return dir_rel
    return None


def git_run(
    root: Path,
    args: Sequence[str],
    *,
    read_only: bool = True,
    timeout: float = 15.0,
    env_overrides: Mapping[str, str | None] | None = None,
    stdin_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run a strictly local git command against `root` with lazy-fetch, remote protocols, and inherited repo redirects disabled."""
    env = os.environ.copy()
    for key in FORBIDDEN_GIT_ENV_OVERRIDES:
        env.pop(key, None)
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = ""
    env["GIT_TERMINAL_PROMPT"] = "0"
    if read_only:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    if env_overrides:
        for key, val in env_overrides.items():
            if val is None:
                env.pop(key, None)
            else:
                env[key] = val
    return subprocess.run(
        ["git", "-C", str(root), *args],
        env=env,
        input=stdin_bytes,
        capture_output=True,
        timeout=timeout,
        check=False,
    )

def git_object_format(root: Path) -> tuple[str | None, str | None]:
    """Return `(object_format, error_or_None)` where object_format is `'sha1'` or `'sha256'`."""
    try:
        proc = git_run(root, ["rev-parse", "--show-object-format"], read_only=True)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"Cannot determine Git object format: {exc}"
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return None, f"git rev-parse --show-object-format failed: {err or proc.returncode}"
    fmt = proc.stdout.decode("utf-8", errors="replace").strip().lower()
    if fmt not in ("sha1", "sha256"):
        return None, f"Unsupported Git object format: {fmt!r}"
    return fmt, None


def is_valid_git_oid(oid: Any, object_format: str) -> bool:
    """Return True if `oid` is a canonical lowercase hex commit OID for `object_format`."""
    if not isinstance(oid, str):
        return False
    if object_format == "sha1":
        return bool(HEX40_RE.match(oid))
    if object_format == "sha256":
        return bool(HEX64_RE.match(oid))
    return False


def _glob_to_regex(pattern: str) -> str:
    """Translate a gitignore glob body (`*`, `**`, `?`) to a regex without crossing `/` on `*`."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("/**/", i):
            # `a/**/b` matches zero or more intermediate directories (`a/b`, `a/x/b`).
            out.append("(?:/.*/|/)")
            i += 4
        elif pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif i + 3 == n and pattern.startswith("/**", i):
            # Trailing `dir/**` matches contents *inside* `dir/`, not `dir` itself.
            out.append("/.*")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return "".join(out)


def _load_simple_gitignore_patterns(root_real: Path) -> tuple[list[GitignoreRule], str | None]:
    """Read ordered gitignore rules (including `!` negations) for non-Git fallback.

    Returns `(rules, error_or_None)`. Never silently treats an unreadable or
    unsafe `.gitignore` as empty.
    """
    gi_path = root_real / ".gitignore"
    if not os.path.lexists(gi_path):
        return [], None
    try:
        safe_gi = resolve_safe_path(root_real, ".gitignore", allow_symlink_leaf=False, allow_symlink_dirs=False)
    except PathSafetyError as exc:
        return [], f"Unsafe .gitignore path: {exc}"
    if not safe_gi.is_file():
        return [], ".gitignore is not a regular file"
    try:
        lines = safe_gi.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"Cannot read .gitignore during fallback discovery: {exc}"
    rules: list[GitignoreRule] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        if negated:
            line = line[1:]
        dir_only = line.endswith("/")
        body = line.rstrip("/")
        if not body:
            continue
        anchored = body.startswith("/") or "/" in body
        body = body.lstrip("/")
        rx_body = _glob_to_regex(body)
        prefix = "^" if anchored else "(?:^|/)"
        if dir_only:
            rx_dir = re.compile(f"{prefix}{rx_body}(?:/.*)?$")
            rx_under = re.compile(f"{prefix}{rx_body}/")
            rules.append(GitignoreRule(negated, True, body, rx_dir, rx_under))
        else:
            rx_any = re.compile(f"{prefix}{rx_body}$")
            rules.append(GitignoreRule(negated, False, body, rx_any, None))
    return rules, None


def _matches_simple_gitignore(
    rel_posix: str,
    is_dir: bool,
    rules: Sequence[GitignoreRule],
) -> bool:
    """Evaluate ordered gitignore rules (last match wins) for non-Git fallback."""
    ignored = False
    for rule in rules:
        if rule.dir_only:
            matched = bool(rule.rx_primary.search(rel_posix)) if is_dir else bool(rule.rx_under and rule.rx_under.search(rel_posix))
        else:
            matched = bool(rule.rx_primary.search(rel_posix))
        if matched:
            ignored = not rule.negated
    return ignored


def _discover_areas_from_files(root_real: Path, files: Sequence[str]) -> list[str]:
    """Discover knowledge areas dynamically (non-reserved top-level dirs containing AGENTS.md)."""
    areas: set[str] = set()
    for rel in files:
        parts = rel.split("/")
        if len(parts) == 2 and parts[1] == "AGENTS.md":
            top = parts[0]
            if not top.startswith(".") and top not in RESERVED_TOP_LEVEL_DIRS:
                area_dir = root_real / top
                if not area_dir.is_symlink() and not os.path.lexists(area_dir / ".git"):
                    areas.add(top)
    return sorted(areas)


def discover_workspace_files(
    root: Path,
    *,
    extra_deny_prefixes: Sequence[str] = (),
    include_symlinks: bool = False,
) -> InventoryResult:
    """Safely inventory tracked and non-ignored uncommitted workspace files.

    - In a Git checkout, uses `git ls-files -z --cached --others --exclude-standard`.
      A failed or incomplete Git inventory NEVER falls back silently to a filesystem walk.
    - Outside a Git checkout, uses a restricted filesystem walk enforcing equivalent
      sensitive-path, nested-repo, symlink-escape, and unreadable-directory boundaries.
    """
    try:
        root_real = root.resolve(strict=True)
    except OSError as exc:
        return InventoryResult(
            files=[],
            areas=[],
            source="filesystem",
            complete=False,
            errors=[f"Cannot resolve workspace root {root}: {exc}"],
        )

    errors: list[str] = []
    warnings: list[str] = []
    excluded_nested: set[str] = set()
    excluded_sensitive: list[str] = []
    excluded_unsafe: list[str] = []
    nested_cache: dict[str, bool] = {}

    is_git_repo = os.path.lexists(root_real / ".git")

    if is_git_repo:
        try:
            proc = git_run(
                root_real,
                ["ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                read_only=True,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return InventoryResult(
                files=[],
                areas=[],
                source="git",
                complete=False,
                errors=[f"Git inventory execution failed: {exc}"],
            )

        stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            return InventoryResult(
                files=[],
                areas=[],
                source="git",
                complete=False,
                errors=[f"Git inventory failed (exit {proc.returncode}): {stderr_text or 'unknown error'}"],
            )

        complete = True
        if stderr_text:
            complete = False
            errors.append(f"Git inventory reported incomplete traversal: {stderr_text}")

        raw_entries = [item for item in proc.stdout.split(b"\x00") if item]
        seen: set[str] = set()
        accepted: list[str] = []
        safe_dir_cache: dict[str, bool] = {"": True}
        root_str = str(root_real)

        def _parent_dir_safe(parent_rel: str) -> bool:
            cached = safe_dir_cache.get(parent_rel)
            if cached is not None:
                return cached
            parts = parent_rel.split("/")
            cur_rel = ""
            for seg in parts:
                cur_rel = seg if not cur_rel else f"{cur_rel}/{seg}"
                if cur_rel in safe_dir_cache:
                    if not safe_dir_cache[cur_rel]:
                        safe_dir_cache[parent_rel] = False
                        return False
                    continue
                cur_path = f"{root_str}/{cur_rel}"
                try:
                    st_dir = os.lstat(cur_path)
                except OSError:
                    safe_dir_cache[cur_rel] = False
                    safe_dir_cache[parent_rel] = False
                    return False
                if not stat.S_ISDIR(st_dir.st_mode):
                    # Reject symlink directories or non-directory ancestors.
                    safe_dir_cache[cur_rel] = False
                    safe_dir_cache[parent_rel] = False
                    return False
                safe_dir_cache[cur_rel] = True
            return True

        for raw in raw_entries:
            try:
                rel_raw = raw.decode("utf-8")
                rel_posix = normalize_rel_posix(rel_raw, strip_whitespace=False, normalize_separators=False)
            except (UnicodeDecodeError, PathSafetyError) as exc:
                excluded_unsafe.append(repr(raw))
                errors.append(f"Unsafe path returned by Git inventory: {exc}")
                complete = False
                continue

            if rel_posix in seen:
                continue
            seen.add(rel_posix)

            nested_root = find_nested_repo_root(root_real, rel_posix, nested_cache)
            if nested_root is not None:
                excluded_nested.add(nested_root)
                continue

            full_str = f"{root_str}/{rel_posix}"
            try:
                st_leaf = os.lstat(full_str)
            except FileNotFoundError:
                # Tracked file deleted in working tree; skip from active readable corpus.
                # (Staged additions/modifications are audited separately by brain-health.)
                continue
            except OSError as exc:
                excluded_unsafe.append(rel_posix)
                warnings.append(f"Cannot lstat '{rel_posix}': {exc}")
                continue

            if is_sensitive_path(rel_posix, extra_deny_prefixes):
                excluded_sensitive.append(rel_posix)
                continue

            if stat.S_ISDIR(st_leaf.st_mode):
                if os.path.lexists(f"{full_str}/.git"):
                    excluded_nested.add(rel_posix)
                continue

            parent_rel = rel_posix.rsplit("/", 1)[0] if "/" in rel_posix else ""
            if not _parent_dir_safe(parent_rel):
                excluded_unsafe.append(rel_posix)
                warnings.append(f"Symlink directory component rejected: {rel_posix}")
                continue

            if stat.S_ISLNK(st_leaf.st_mode):
                target_real = Path(full_str).resolve(strict=False)
                if not target_real.is_relative_to(root_real):
                    excluded_unsafe.append(rel_posix)
                    warnings.append(f"Symlink escapes workspace root: {rel_posix}")
                    continue
                if include_symlinks:
                    accepted.append(rel_posix)
                continue

            if stat.S_ISREG(st_leaf.st_mode):
                accepted.append(rel_posix)

        accepted.sort()
        areas = _discover_areas_from_files(root_real, accepted)
        return InventoryResult(
            files=accepted,
            areas=areas,
            source="git",
            complete=complete,
            warnings=warnings,
            errors=errors,
            excluded_nested_repos=sorted(excluded_nested),
            excluded_sensitive=sorted(excluded_sensitive),
            excluded_unsafe=sorted(excluded_unsafe),
        )

    # Non-Git fallback: strictly restricted walk preserving equivalent boundaries.
    complete = True
    gi_rules, gi_err = _load_simple_gitignore_patterns(root_real)
    if gi_err is not None:
        complete = False
        errors.append(gi_err)
    accepted = []

    def _on_walk_error(exc: OSError) -> None:
        nonlocal complete
        complete = False
        errors.append(f"Unreadable directory during filesystem discovery: {exc}")

    for dirpath, dirnames, filenames in os.walk(
        root_real,
        topdown=True,
        followlinks=False,
        onerror=_on_walk_error,
    ):
        cur = Path(dirpath)
        rel_dir = "" if cur == root_real else cur.relative_to(root_real).as_posix()

        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            child = cur / dname
            child_rel = dname if not rel_dir else f"{rel_dir}/{dname}"

            if child.is_symlink():
                target = child.resolve(strict=False)
                if not target.is_relative_to(root_real):
                    excluded_unsafe.append(child_rel)
                continue

            if os.path.lexists(child / ".git"):
                excluded_nested.add(child_rel)
                continue

            if not rel_dir and dname == ".agents":
                kept_dirs.append(dname)
                continue
            if rel_dir == ".agents":
                if dname == "skills":
                    kept_dirs.append(dname)
                else:
                    excluded_sensitive.append(child_rel)
                continue

            if is_sensitive_path(child_rel, extra_deny_prefixes):
                excluded_sensitive.append(child_rel)
                continue

            if _matches_simple_gitignore(child_rel, True, gi_rules):
                continue

            kept_dirs.append(dname)

        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            file_rel = fname if not rel_dir else f"{rel_dir}/{fname}"
            child = cur / fname

            if is_sensitive_path(file_rel, extra_deny_prefixes):
                excluded_sensitive.append(file_rel)
                continue

            if _matches_simple_gitignore(file_rel, False, gi_rules):
                continue

            try:
                resolve_safe_path(
                    root_real,
                    file_rel,
                    allow_symlink_leaf=True,
                    allow_symlink_dirs=False,
                    strip_whitespace=False,
                )
            except PathSafetyError as exc:
                excluded_unsafe.append(file_rel)
                warnings.append(str(exc))
                continue

            if child.is_symlink():
                if include_symlinks:
                    accepted.append(file_rel)
                continue

            if child.is_file():
                accepted.append(file_rel)

    accepted.sort()
    areas = _discover_areas_from_files(root_real, accepted)
    return InventoryResult(
        files=accepted,
        areas=areas,
        source="filesystem",
        complete=complete,
        warnings=warnings,
        errors=errors,
        excluded_nested_repos=sorted(excluded_nested),
        excluded_sensitive=sorted(excluded_sensitive),
        excluded_unsafe=sorted(excluded_unsafe),
    )


def _is_real_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_positive_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        as_float = float(value)
    except OverflowError:
        return False
    return math.isfinite(as_float) and as_float > 0


def _find_forbidden_keys_recursive(obj: Any, prefix: str) -> list[str]:
    found: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_s = str(k)
            if key_s.lower() in FORBIDDEN_CRED_REF_KEYS:
                found.append(f"{prefix}.{key_s}")
            found.extend(_find_forbidden_keys_recursive(v, f"{prefix}.{key_s}"))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            found.extend(_find_forbidden_keys_recursive(item, f"{prefix}[{idx}]"))
    return found



ALLOWED_FTS5_BASES = frozenset({"unicode61", "ascii"})
FTS5_SAFE_CHARSET_RE = re.compile(r"^[A-Za-z0-9._:/@+#%$^&*!~|?<>=-]+$")


def validate_fts5_tokenizer(tokenizer: Any) -> tuple[str | None, str | None]:
    """Strictly parse and canonicalize an FTS5 tokenizer specification.

    Prevents untrusted SQL injection through `state/config.json` by allowing only
    a closed grammar: optional `porter`, base `unicode61`|`ascii`, and optional
    `remove_diacritics 0|1|2`, `tokenchars '<safe>'`, or `separators '<safe>'`.
    Returns `(canonical_tokenizer, None)` or `(None, error_message)`.
    """
    if not isinstance(tokenizer, str) or not tokenizer.strip():
        return None, "retrieval.tokenizer must be a non-empty string"
    raw = tokenizer.strip()
    if "\x00" in raw or ";" in raw or '"' in raw or "\n" in raw or "\r" in raw:
        return None, "retrieval.tokenizer contains forbidden control or SQL delimiter characters"

    tokens: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        while i < n and raw[i].isspace():
            i += 1
        if i >= n:
            break
        if raw[i] == "'":
            end = raw.find("'", i + 1)
            if end == -1:
                return None, "retrieval.tokenizer has an unclosed single-quoted option"
            tokens.append(raw[i : end + 1])
            i = end + 1
        else:
            start = i
            while i < n and not raw[i].isspace():
                if raw[i] == "'":
                    return None, "retrieval.tokenizer has misplaced single quote"
                i += 1
            tokens.append(raw[start:i])

    if not tokens:
        return None, "retrieval.tokenizer must be a non-empty string"

    idx = 0
    out: list[str] = []
    if tokens[idx] == "porter":
        out.append("porter")
        idx += 1
        if idx >= len(tokens):
            out.append("unicode61")
            return " ".join(out), None

    base = tokens[idx]
    if base not in ALLOWED_FTS5_BASES:
        return None, f"retrieval.tokenizer base must be one of {sorted(ALLOWED_FTS5_BASES)} (optionally prefixed with 'porter')"
    out.append(base)
    idx += 1

    seen_opts: set[str] = set()
    while idx < len(tokens):
        opt = tokens[idx]
        if opt in seen_opts:
            return None, f"retrieval.tokenizer repeats option '{opt}'"
        seen_opts.add(opt)
        if idx + 1 >= len(tokens):
            return None, f"retrieval.tokenizer option '{opt}' requires a value"
        val = tokens[idx + 1]
        if opt == "remove_diacritics":
            if base != "unicode61":
                return None, "remove_diacritics is only supported with unicode61"
            if val not in ("0", "1", "2"):
                return None, "remove_diacritics value must be '0', '1', or '2'"
            out.extend([opt, val])
        elif opt in ("tokenchars", "separators"):
            if not (len(val) >= 3 and val[0] == "'" and val[-1] == "'"):
                return None, f"retrieval.tokenizer '{opt}' value must be a non-empty single-quoted ASCII charset"
            charset = val[1:-1]
            if not FTS5_SAFE_CHARSET_RE.match(charset):
                return None, f"retrieval.tokenizer '{opt}' charset contains disallowed characters"
            out.extend([opt, f"'{charset}'"])
        else:
            return None, f"Unsupported retrieval.tokenizer option '{opt}'"
        idx += 2

    return " ".join(out), None

def normalize_exclude_entry(entry: str) -> str:
    """Normalize a portable `retrieval.exclude_paths` entry consistently for validation and matching."""
    raw = entry.strip()
    is_dir = raw.endswith("/")
    norm = normalize_rel_posix(raw.rstrip("/"), strip_whitespace=True)
    return f"{norm}/" if is_dir else norm


def sqlite_ro_uri(db_path: Path, *, immutable: bool = False) -> str:
    """Build a properly percent-encoded SQLite read-only file URI safe for '#', '?', and '%' paths."""
    uri = db_path.resolve(strict=False).as_uri()
    return f"{uri}?mode=ro&immutable=1" if immutable else f"{uri}?mode=ro"


def verify_search_db_schema(conn: Any) -> bool:
    """Verify required SecondBrain search tables, FTS5 virtual table type, and all read/write columns."""
    try:
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type IN ('table', 'virtual table')"
        ).fetchall()
        table_sql: dict[str, str] = {str(row[0]): str(row[1] or "") for row in rows}
        tables = set(table_sql.keys())
        if not REQUIRED_SEARCH_DB_TABLES.issubset(tables):
            return False
        if not REQUIRED_SEARCH_FTS_SHADOW_TABLES.issubset(tables):
            return False
        if not FTS5_VIRTUAL_TABLE_RE.match(table_sql.get("sections_fts", "")):
            return False
        meta_cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(meta)").fetchall()}
        if not REQUIRED_SEARCH_META_COLS.issubset(meta_cols):
            return False
        if_cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(indexed_files)").fetchall()}
        if not REQUIRED_SEARCH_INDEXED_FILES_COLS.issubset(if_cols):
            return False
        sec_cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(sections)").fetchall()}
        if not REQUIRED_SEARCH_SECTIONS_COLS.issubset(sec_cols):
            return False
        fts_cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(sections_fts)").fetchall()}
        return REQUIRED_SEARCH_FTS_COLS.issubset(fts_cols)
    except Exception:
        return False

def open_dir_within_root(root_real: Path, rel_dir_posix: str) -> int:
    """Open a directory strictly within `root_real` by walking segments with O_NOFOLLOW + O_DIRECTORY.

    Prevents ancestor-symlink TOCTOU escapes. Caller must `os.close()` the returned descriptor.
    """
    dir_flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        dir_flags |= os.O_DIRECTORY
    step_flags = dir_flags
    if hasattr(os, "O_NOFOLLOW"):
        step_flags |= os.O_NOFOLLOW
    try:
        cur_fd = os.open(str(root_real), dir_flags)
    except OSError as exc:
        raise PathSafetyError(f"Cannot open workspace root directory: {exc}") from exc
    if not rel_dir_posix:
        return cur_fd
    try:
        norm_dir = normalize_rel_posix(rel_dir_posix, strip_whitespace=False, normalize_separators=False)
        for seg in norm_dir.split("/"):
            try:
                next_fd = os.open(seg, step_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise PathSafetyError(f"Symlink or non-directory ancestor rejected: {rel_dir_posix}") from exc
                raise
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def open_regular_within_root(root_real: Path, rel_posix: str) -> tuple[int, os.stat_result]:
    """Open a regular file strictly inside `root_real` without following any ancestor or leaf symlink.

    Returns `(fd, fstat_result)`. Caller must close `fd`.
    """
    if os.name == "nt":
        from brain_search_windows import open_regular
        return open_regular(root_real, rel_posix)
    norm = normalize_rel_posix(rel_posix, strip_whitespace=False, normalize_separators=False)
    slash_idx = norm.rfind("/")
    parent_rel = norm[:slash_idx] if slash_idx != -1 else ""
    leaf = norm[slash_idx + 1 :] if slash_idx != -1 else norm
    leaf_flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        leaf_flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        leaf_flags |= os.O_NONBLOCK
    dir_fd = open_dir_within_root(root_real, parent_rel)
    try:
        try:
            file_fd = os.open(leaf, leaf_flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise PathSafetyError(f"Symlink file rejected: {rel_posix}") from exc
            raise
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise PathSafetyError(f"Non-regular file rejected: {rel_posix}")
        return file_fd, st
    except BaseException:
        os.close(file_fd)
        raise


def open_regular_nofollow_path(path: Path) -> tuple[int, os.stat_result]:
    """Open a regular file at `path` walking ancestor directories and leaf with `O_NOFOLLOW` + `fstat`.

    Rejects both ancestor and leaf symlinks atomically via `dir_fd` traversal. On macOS, permits only
    standard root firmlinks (`/tmp -> private/tmp`, `/var -> private/var`, `/etc -> private/etc`) at depth 0.
    Caller must close the returned file descriptor.
    """
    if os.name == "nt":
        from brain_search_windows import open_regular
        absolute = path.absolute()
        return open_regular(Path(absolute.anchor), "/".join(absolute.parts[1:]), share_write=True)
    raw_str = os.path.abspath(str(path))
    if "\x00" in raw_str:
        raise PathSafetyError("NUL byte rejected in path")
    parts = Path(raw_str).parts
    if len(parts) < 2 or parts[0] != "/":
        raise PathSafetyError(f"Expected absolute file path: {path}")
    segs = parts[1:]
    dir_base_flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        dir_base_flags |= os.O_DIRECTORY
    dir_nofollow_flags = dir_base_flags
    if hasattr(os, "O_NOFOLLOW"):
        dir_nofollow_flags |= os.O_NOFOLLOW
    leaf_flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        leaf_flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        leaf_flags |= os.O_NONBLOCK

    cur_fd = os.open("/", dir_base_flags)
    try:
        for idx, seg in enumerate(segs[:-1]):
            step_flags = dir_nofollow_flags
            if idx == 0 and sys.platform == "darwin" and seg in ("tmp", "var", "etc"):
                try:
                    if os.readlink(f"/{seg}") == f"private/{seg}":
                        step_flags = dir_base_flags
                except OSError:
                    pass
            try:
                next_fd = os.open(seg, step_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise PathSafetyError(f"Symlink directory rejected in path: {seg}") from exc
                raise
            os.close(cur_fd)
            cur_fd = next_fd
        leaf = segs[-1]
        try:
            fd = os.open(leaf, leaf_flags, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise PathSafetyError(f"Symlink file rejected: {leaf}") from exc
            raise
    finally:
        os.close(cur_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PathSafetyError(f"Non-regular file rejected: {path.name}")
        return fd, st
    except BaseException:
        os.close(fd)
        raise

def validate_config(data: Any) -> list[str]:
    """Validate `state/config.json` against Schema v1 without raising on malformed JSON values."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["state/config.json must be a JSON object"]

    if not _is_real_int(data.get("schema_version")) or data.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be integer {SCHEMA_VERSION}")

    retrieval = data.get("retrieval")
    if not isinstance(retrieval, dict):
        errors.append("retrieval must be an object")
    else:
        engine = retrieval.get("engine")
        if not isinstance(engine, str) or engine not in ALLOWED_RETRIEVAL_ENGINES:
            errors.append(f"retrieval.engine must be one of {sorted(ALLOWED_RETRIEVAL_ENGINES)}")
        if retrieval.get("fallback") != "direct":
            errors.append("retrieval.fallback must be 'direct'")
        tok = retrieval.get("tokenizer")
        _, tok_err = validate_fts5_tokenizer(tok)
        if tok_err is not None:
            errors.append(tok_err)
        weights = retrieval.get("bm25_weights")
        if not isinstance(weights, dict):
            errors.append("retrieval.bm25_weights must be an object")
        else:
            for key in ("title", "heading", "body", "path"):
                if not _is_positive_number(weights.get(key)):
                    errors.append(f"retrieval.bm25_weights.{key} must be a positive finite number")
        recency = retrieval.get("recency_mode")
        if not isinstance(recency, str) or recency not in ALLOWED_RECENCY_MODES:
            errors.append(f"retrieval.recency_mode must be one of {sorted(ALLOWED_RECENCY_MODES)}")
        excl = retrieval.get("exclude_paths")
        if not isinstance(excl, list) or not all(isinstance(p, str) and p.strip() for p in excl):
            errors.append("retrieval.exclude_paths must be a list of non-empty strings")
        else:
            for entry in excl:
                try:
                    normalize_exclude_entry(entry)
                except PathSafetyError as exc:
                    errors.append(f"Invalid retrieval.exclude_paths entry '{entry}': {exc}")
        limit = retrieval.get("default_limit")
        if not _is_real_int(limit) or limit < 1 or limit > MAX_SEARCH_LIMIT:
            errors.append(f"retrieval.default_limit must be an integer between 1 and {MAX_SEARCH_LIMIT}")
    checkpoint = data.get("checkpoint")
    if not isinstance(checkpoint, dict):
        errors.append("checkpoint must be an object")
    else:
        if checkpoint.get("local_only") is not True:
            errors.append("checkpoint.local_only must be true")
        if not isinstance(checkpoint.get("include_registered_areas"), bool):
            errors.append("checkpoint.include_registered_areas must be a boolean")
        extra_roots = checkpoint.get("extra_allow_roots")
        if not isinstance(extra_roots, list) or not all(isinstance(p, str) and p.strip() for p in extra_roots):
            errors.append("checkpoint.extra_allow_roots must be a list of non-empty strings")
        else:
            for entry in extra_roots:
                try:
                    norm = normalize_rel_posix(entry.rstrip("/"), strip_whitespace=True)
                    if is_sensitive_path(norm):
                        errors.append(f"checkpoint.extra_allow_roots cannot include sensitive path '{entry}'")
                except PathSafetyError as exc:
                    errors.append(f"Invalid checkpoint.extra_allow_roots entry '{entry}': {exc}")
        deny = checkpoint.get("deny_prefixes")
        if not isinstance(deny, list) or not all(isinstance(p, str) and p.strip() for p in deny):
            errors.append("checkpoint.deny_prefixes must be a list of non-empty strings")
        else:
            normalized_deny: set[str] = set()
            for entry in deny:
                try:
                    nd = normalize_exclude_entry(entry)
                    normalized_deny.add(nd if nd.endswith("/") else f"{nd}/")
                except PathSafetyError as exc:
                    errors.append(f"Invalid checkpoint.deny_prefixes entry '{entry}': {exc}")
            for req in ("local/", "scratch/", "secrets/"):
                if req not in normalized_deny:
                    errors.append(f"checkpoint.deny_prefixes must include '{req}'")

    remote = data.get("remote_policy")
    if not isinstance(remote, dict):
        errors.append("remote_policy must be an object")
    else:
        approval = remote.get("approval")
        if not isinstance(approval, str) or approval not in ALLOWED_REMOTE_APPROVALS:
            errors.append(f"remote_policy.approval must be one of {sorted(ALLOWED_REMOTE_APPROVALS)}")
        if remote.get("auto_remote_in_checkpoint") is not False:
            errors.append("remote_policy.auto_remote_in_checkpoint must be false")
        remote_url = remote.get("approved_remote_url")
        if remote_url is not None and not isinstance(remote_url, str):
            errors.append("remote_policy.approved_remote_url must be a string or null")
        elif isinstance(remote_url, str) and is_template_remote_url(remote_url):
            errors.append("remote_policy.approved_remote_url must never target the SecondBrain template repo")
        if approval == "approved" and (not isinstance(remote_url, str) or not remote_url.strip()):
            errors.append("remote_policy.approval == 'approved' requires a non-empty approved_remote_url")

    cred_refs = data.get("credential_references")
    if not isinstance(cred_refs, list):
        errors.append("credential_references must be a list")
    else:
        for idx, item in enumerate(cred_refs):
            if not isinstance(item, dict):
                errors.append(f"credential_references[{idx}] must be an object")
                continue
            bad_nested = _find_forbidden_keys_recursive(item, f"credential_references[{idx}]")
            for bad_path in bad_nested:
                errors.append(f"{bad_path} is a forbidden secret-value field")
            if not isinstance(item.get("service"), str) or not str(item.get("service")).strip():
                errors.append(f"credential_references[{idx}].service must be a non-empty string")
            for k, v in item.items():
                key_s = str(k)
                if key_s not in ALLOWED_CRED_REF_KEYS:
                    if key_s.lower() not in FORBIDDEN_CRED_REF_KEYS:
                        errors.append(
                            f"credential_references[{idx}] contains unsupported field '{key_s}'; "
                            f"allowed metadata keys: {sorted(ALLOWED_CRED_REF_KEYS)}"
                        )
                elif v is not None and not isinstance(v, str):
                    errors.append(f"credential_references[{idx}].{key_s} must be a string or null")

    upgrade = data.get("upgrade")
    if upgrade is not None:
        if not isinstance(upgrade, dict):
            errors.append("upgrade must be an object when present")
        else:
            suppress = upgrade.get("suppress_engine_drift_advisory")
            if suppress is not None and not isinstance(suppress, bool):
                errors.append("upgrade.suppress_engine_drift_advisory must be a boolean")

    return errors


def load_config(root: Path) -> tuple[dict[str, Any] | None, list[str]]:
    """Load and validate `state/config.json` via safe path resolution. Never mutates files."""
    try:
        cfg_path = resolve_safe_path(root, CONFIG_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False)
    except PathSafetyError as exc:
        return None, [str(exc)]
    if not cfg_path.is_file():
        return None, [f"Missing required portable configuration file: {CONFIG_REL_PATH}"]
    try:
        raw = cfg_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return None, [f"Cannot parse {CONFIG_REL_PATH}: {exc}"]
    errors = validate_config(data)
    if errors:
        return None, errors
    if isinstance(data, dict) and isinstance(data.get("retrieval"), dict):
        excl = data["retrieval"].get("exclude_paths")
        if isinstance(excl, list):
            data["retrieval"]["exclude_paths"] = [normalize_exclude_entry(e) for e in excl]
    if isinstance(data, dict) and isinstance(data.get("checkpoint"), dict):
        deny = data["checkpoint"].get("deny_prefixes")
        if isinstance(deny, list):
            norm_deny: list[str] = []
            for d in deny:
                try:
                    nd = normalize_exclude_entry(d)
                    norm_deny.append(nd if nd.endswith("/") else f"{nd}/")
                except PathSafetyError:
                    norm_deny.append(d)
            data["checkpoint"]["deny_prefixes"] = norm_deny
    return data, []
def validate_workspace(data: Any) -> tuple[str | None, list[str]]:
    """Validate `state/workspace.json` schema and canonical lowercase UUIDv4 format."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return None, ["state/workspace.json must be a JSON object"]
    if not _is_real_int(data.get("schema_version")) or data.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"state/workspace.json schema_version must be integer {SCHEMA_VERSION}")
    ws_id = data.get("workspace_id")
    if not isinstance(ws_id, str) or not ws_id.strip():
        errors.append("state/workspace.json workspace_id must be a non-empty UUIDv4 string")
        return None, errors
    try:
        parsed = uuid.UUID(ws_id)
    except ValueError:
        errors.append(f"state/workspace.json workspace_id is not a valid UUID: {ws_id!r}")
        return None, errors
    if str(parsed) != ws_id or parsed.int == 0 or parsed.version != 4:
        errors.append(f"state/workspace.json workspace_id must be a canonical lowercase UUIDv4: {ws_id!r}")
        return None, errors
    for forbidden in ("hostname", "path", "root", "cwd", "remote_url"):
        if forbidden in data:
            errors.append(f"state/workspace.json must not contain machine-specific field '{forbidden}'")
    if errors:
        return None, errors
    return ws_id, []


def load_workspace(root: Path) -> tuple[str | None, list[str]]:
    """Read `state/workspace.json` via safe path resolution without creating it."""
    try:
        ws_path = resolve_safe_path(root, WORKSPACE_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False)
    except PathSafetyError as exc:
        return None, [str(exc)]
    if not os.path.lexists(ws_path):
        return None, []
    if not ws_path.is_file():
        return None, [f"{WORKSPACE_REL_PATH} must be a regular file"]
    try:
        raw = ws_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return None, [f"Cannot parse {WORKSPACE_REL_PATH}: {exc}"]
    return validate_workspace(data)


def evaluate_checkpoint_path(
    root: Path,
    rel_path: str,
    config: dict[str, Any],
    registered_areas: Sequence[str],
) -> tuple[bool, str]:
    """Explicit checkpoint inclusion check; `.gitignore` is never relied upon alone."""
    try:
        rel_posix = normalize_rel_posix(rel_path, strip_whitespace=False, normalize_separators=False)
    except PathSafetyError as exc:
        return False, str(exc)

    try:
        resolve_safe_path(
            root,
            rel_posix,
            allow_symlink_leaf=True,
            allow_symlink_dirs=False,
            strip_whitespace=False,
        )
    except PathSafetyError as exc:
        return False, str(exc)

    ckpt_cfg = config.get("checkpoint", {})
    deny_prefixes = tuple(ckpt_cfg.get("deny_prefixes", ()))
    if is_sensitive_path(rel_posix, deny_prefixes):
        return False, f"Excluded sensitive or machine-local path: {rel_posix}"

    root_real = root.resolve(strict=True)
    nested_cache: dict[str, bool] = {}
    nested_root = find_nested_repo_root(root_real, rel_posix, nested_cache)
    if nested_root is not None:
        return False, f"Path is inside or equals nested Git repository '{nested_root}': {rel_posix}"

    if rel_posix in STANDARD_ROOT_FILES:
        return True, "standard root file"

    if rel_posix in (DASHBOARD_REL_PATH, "dashboard/.gitkeep"):
        return True, "tracked dashboard snapshot"

    for prefix in STANDARD_PORTABLE_PREFIXES:
        if rel_posix.startswith(prefix):
            return True, f"portable prefix {prefix}"

    if ckpt_cfg.get("include_registered_areas", True):
        top = rel_posix.split("/", 1)[0]
        if top in set(registered_areas):
            return True, f"registered knowledge area {top}/"

    for extra in ckpt_cfg.get("extra_allow_roots", ()):
        norm_extra = normalize_rel_posix(extra.rstrip("/"), strip_whitespace=True)
        if rel_posix == norm_extra or rel_posix.startswith(norm_extra + "/"):
            return True, f"configured extra_allow_root {norm_extra}"

    return False, f"Path is outside explicit checkpoint allowlist: {rel_posix}"


def fsync_directory(directory: Path) -> None:
    """Fsync parent directory on POSIX so atomic renames are durable."""
    if os.name == "nt":  # pragma: no cover
        return
    fd = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _open_or_create_dir_within_root(root_real: Path, rel_dir_posix: str) -> int:
    """Open or safely create a directory strictly inside `root_real` via `O_DIRECTORY | O_NOFOLLOW`."""
    dir_flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        dir_flags |= os.O_DIRECTORY
    step_flags = dir_flags
    if hasattr(os, "O_NOFOLLOW"):
        step_flags |= os.O_NOFOLLOW
    cur_fd = os.open(str(root_real), dir_flags)
    try:
        if not rel_dir_posix:
            return cur_fd
        norm = normalize_rel_posix(rel_dir_posix, strip_whitespace=False, normalize_separators=False)
        for seg in norm.split("/"):
            try:
                next_fd = os.open(seg, step_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                try:
                    os.mkdir(seg, 0o755, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                try:
                    next_fd = os.open(seg, step_flags, dir_fd=cur_fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise PathSafetyError(f"Symlink or non-directory component rejected: {rel_dir_posix}") from exc
                    raise
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise PathSafetyError(f"Symlink or non-directory component rejected: {rel_dir_posix}") from exc
                raise
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def atomic_write_within_root(
    root_real: Path,
    rel_posix: str,
    content: bytes,
    *,
    allowed_existing_bytes: Sequence[bytes | None] | None = None,
    mode: int | None = None,
) -> None:
    """Atomically replace a regular file inside `root_real` with guarded file access."""
    norm = normalize_rel_posix(rel_posix, strip_whitespace=False, normalize_separators=False)
    if os.name == "nt":
        from brain_search_windows import atomic_write_bytes
        atomic_write_bytes(root_real / norm, content, allowed_existing_bytes=allowed_existing_bytes)
        return
    slash_idx = norm.rfind("/")
    parent_rel = norm[:slash_idx] if slash_idx != -1 else ""
    leaf = norm[slash_idx + 1 :] if slash_idx != -1 else norm
    read_flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        read_flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        read_flags |= os.O_NONBLOCK
    tmp_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        tmp_flags |= os.O_NOFOLLOW

    def _verify_existing(dfd: int) -> None:
        try:
            st_cur = os.lstat(leaf, dir_fd=dfd)
        except FileNotFoundError:
            if allowed_existing_bytes is not None and None not in allowed_existing_bytes:
                raise PathSafetyError(f"Concurrent deletion detected before atomic replace: {rel_posix}")
            return
        if stat.S_ISLNK(st_cur.st_mode) or not stat.S_ISREG(st_cur.st_mode):
            raise PathSafetyError(f"Symlink or non-regular destination rejected: {rel_posix}")
        if allowed_existing_bytes is not None:
            try:
                rfd = os.open(leaf, read_flags, dir_fd=dfd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise PathSafetyError(f"Symlink destination rejected: {rel_posix}") from exc
                raise
            try:
                chunks: list[bytes] = []
                while True:
                    c = os.read(rfd, 65536)
                    if not c:
                        break
                    chunks.append(c)
                cur_bytes = b"".join(chunks)
            finally:
                os.close(rfd)
            if cur_bytes not in allowed_existing_bytes:
                raise PathSafetyError(f"Concurrent modification detected before atomic replace: {rel_posix}")

    dir_fd = _open_or_create_dir_within_root(root_real, parent_rel)
    tmp_name: str | None = None
    try:
        _verify_existing(dir_fd)
        create_mode = (mode & 0o777) if mode is not None else 0o644
        tfd: int | None = None
        for _ in range(16):
            cand = f".{leaf}.{secrets.token_hex(8)}.tmp"
            try:
                tfd = os.open(cand, tmp_flags, create_mode, dir_fd=dir_fd)
                tmp_name = cand
                break
            except FileExistsError:
                continue
        if tfd is None or tmp_name is None:
            raise OSError(f"Failed creating unique temp file for {rel_posix}")
        try:
            view = memoryview(content)
            written = 0
            while written < len(view):
                written += os.write(tfd, view[written:])
            if mode is not None and os.name != "nt" and hasattr(os, "fchmod"):
                os.fchmod(tfd, mode & 0o777)
            os.fsync(tfd)
        finally:
            os.close(tfd)
        _verify_existing(dir_fd)
        os.replace(tmp_name, leaf, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        tmp_name = None
        if os.name != "nt":
            os.fsync(dir_fd)
    except BaseException:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
        raise
    finally:
        os.close(dir_fd)


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically replace `path` on the same filesystem with fsync."""
    if os.name == "nt":
        from brain_search_windows import atomic_write_bytes
        atomic_write_bytes(path.absolute(), text.encode("utf-8"))
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        fsync_directory(path.parent)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

class FileLock:
    """Exclusive or shared OS lock on a sibling lock file under `local/locks/`."""

    def __init__(
        self,
        lock_path: Path,
        timeout_seconds: float = 10.0,
        poll_seconds: float = 0.05,
        *,
        shared: bool = False,
    ) -> None:
        self.lock_path = lock_path
        self.timeout_seconds = timeout_seconds
        self.poll_seconds = poll_seconds
        self.shared = shared
        self._fd: int | None = None

    def _acquire_windows(self) -> None:
        from brain_search_windows import open_lock, try_lock
        try:
            fd = open_lock(self.lock_path.absolute())
        except (OSError, PathSafetyError) as exc:
            raise LockError(f"Cannot open lock file {self.lock_path}: {exc}") from exc
        deadline = time.monotonic() + self.timeout_seconds
        try:
            while not try_lock(fd, shared=self.shared):
                if time.monotonic() >= deadline:
                    raise LockError(f"Timed out waiting for lock {self.lock_path}")
                time.sleep(self.poll_seconds)
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def acquire(self) -> None:
        if os.name == "nt":
            self._acquire_windows()
            return
        if fcntl is None:  # pragma: no cover
            raise UnsupportedPlatformError("POSIX fcntl file locking is unavailable on this platform")
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise LockError(f"Cannot create lock directory {self.lock_path.parent}: {exc}") from exc
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(str(self.lock_path), flags, 0o600)
        except OSError as exc:
            raise LockError(f"Cannot open lock file {self.lock_path}: {exc}") from exc
        mode = fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                self._fd = fd
                return
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    os.close(fd)
                    raise LockError(f"Failed acquiring lock {self.lock_path}: {exc}") from exc
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise LockError(f"Timed out waiting for lock {self.lock_path}") from exc
                time.sleep(self.poll_seconds)

    def release(self) -> None:
        if self._fd is not None:
            fd = self._fd
            self._fd = None
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def ensure_workspace_identity(root: Path) -> tuple[str, bool]:
    """Return existing workspace UUIDv4 or lazily create `state/workspace.json` under lock."""
    lock_path = resolve_safe_path(
        root,
        "local/locks/workspace.lock",
        allow_symlink_leaf=False,
        allow_symlink_dirs=False,
    )
    ws_path = resolve_safe_path(
        root,
        WORKSPACE_REL_PATH,
        allow_symlink_leaf=False,
        allow_symlink_dirs=False,
    )
    with FileLock(lock_path):
        existing_id, errors = load_workspace(root)
        if errors:
            raise StateError("; ".join(errors))
        if existing_id is not None:
            return existing_id, False
        new_id = str(uuid.uuid4())
        payload = {
            "schema_version": SCHEMA_VERSION,
            "workspace_id": new_id,
        }
        ws_path = resolve_safe_path(
            root,
            WORKSPACE_REL_PATH,
            allow_symlink_leaf=False,
            allow_symlink_dirs=False,
        )
        atomic_write_text(ws_path, canonical_json_dumps(payload))
        return new_id, True


def iter_non_fenced_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield `(1-based line_no, line)` outside Markdown fenced code blocks."""
    fence_char = ""
    fence_len = 0
    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip(" ")
        if not fence_char:
            m = re.match(r"^(`{3,}|~{3,})", stripped)
            if m:
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                continue
            yield line_no, line
        else:
            close_re = rf"^{re.escape(fence_char)}{{{fence_len},}}\s*$"
            if re.match(close_re, stripped):
                fence_char = ""
                fence_len = 0


def strip_inline_code(line: str) -> str:
    """Replace inline Markdown backtick spans with spaces to avoid false link parses."""
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "`":
            ticks = 1
            while i + ticks < n and line[i + ticks] == "`":
                ticks += 1
            closer = "`" * ticks
            end = line.find(closer, i + ticks)
            if end != -1:
                out.append(" " * (end + ticks - i))
                i = end + ticks
                continue
        out.append(line[i])
        i += 1
    return "".join(out)
