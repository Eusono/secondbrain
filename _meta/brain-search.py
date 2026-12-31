#!/usr/bin/env python3
"""SecondBrain Ranked Local Knowledge Search Engine.

Clean-room Python 3.11+ stdlib implementation providing:
- Disposable, auto-reconstructing SQLite FTS5 index under gitignored `local/brain-search.db`
- Deterministic direct-file fallback when FTS5 is unavailable, DB/lock is blocked, or recovery fails
- Portable retrieval configuration sourced strictly from `state/config.json`
- Safe shared inventory + `dir_fd` O_NOFOLLOW boundary enforcement (no ancestor-symlink TOCTOU)
- Linearizable lock protocol (inventory refreshed inside exclusive lock before writes)
- Git-style stat/ctime + racy-window + SHA-256 freshness with metadata cache persistence
- Supplemental exact-identifier retrieval so BM25 candidate truncation never drops exact hits
- Full Unicode `.casefold()` parity across SQLite FTS5 and direct-file fallback
- Zero network calls, zero third-party packages, zero canonical Markdown mutations
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

sys.dont_write_bytecode = True
META_DIR = Path(__file__).resolve().parent
if str(META_DIR) not in sys.path:
    sys.path.insert(0, str(META_DIR))

import brain_common as bc  # noqa: E402

if os.name == "nt":
    from brain_search_windows import open_regular as _open_search_file
else:
    _open_search_file = bc.open_regular_within_root

INDEX_SCHEMA_VERSION = 2
PARSER_VERSION = 3
DB_REL_PATH = "local/brain-search.db"
LOCK_REL_PATH = "local/locks/brain-search.lock"

# POSIX racy-stat safety margin (2.0 seconds). Files whose ctime_ns is within this window of
# the last completed scan timestamp (or in the future) are always re-hashed via SHA-256.
RACY_WINDOW_NS = 2_000_000_000

MAX_QUERY_LENGTH = 512
MAX_QUERY_UNITS = 16
MAX_SECTION_CHARS = 65536
SQLITE_LOCK_TIMEOUT_SEC = 5.0
REQUIRED_DB_TABLES = frozenset({"meta", "indexed_files", "sections", "sections_fts"})
REQUIRED_INDEXED_FILES_COLS = frozenset({"path", "sha256", "size", "mtime_ns", "ctime_ns", "dev", "ino"})

# Markdown parsing regexes (deterministic, UTF-8 only).
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
FENCE_CLOSE_TRAIL_RE = re.compile(r"^[ \t]*$")
COMMONMARK_EOL_RE = re.compile(r"\r\n|\r|\n")
STATUS_META_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*Status:\*\*|Status:)\s*([^\n]+)",
    re.IGNORECASE | re.MULTILINE,
)
ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
DATE_FIELD_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*(?:Updated|Observed|Created|Date|Last Updated):\*\*|(?:Updated|Observed|Created|Date|Last Updated):)\s*(20\d{2}-\d{2}-\d{2})\b",
    re.IGNORECASE | re.MULTILINE,
)
HISTORY_DATE_PATH_RE = re.compile(r"(?:^|/)history/sessions/(20\d{2}-\d{2}-\d{2})\.md$")

# Technical identifier extraction regexes (exact & version-normalized tokens).
TECH_ID_RE = re.compile(
    r"(?<![^\W_])(?:"
    r"[A-Za-z0-9]+(?:[._:/-][A-Za-z0-9]+)+"
    r"|v\d+\.\d+(?:\.\d+)*"
    r")(?![^\W_])",
    re.UNICODE,
)
VERSION_PREFIX_RE = re.compile(r"^v(\d+\.\d+(?:\.\d+)*)$", re.IGNORECASE)
QUOTED_PHRASE_RE = re.compile(r'"([^"]+)"')
UNICODE_SUBTERM_RE = re.compile(r"[^\W_]+", re.UNICODE)

# Alias filenames excluded from search so CLAUDE.md / GEMINI.md symlinks never duplicate AGENTS.md.
DUPLICATE_ALIAS_BASENAMES = frozenset({"CLAUDE.md", "GEMINI.md"})

# Directory prefixes never indexed into knowledge search regardless of user config.
HARD_EXCLUDED_SEARCH_PREFIXES = (
    ".git/",
    "local/",
    "scratch/",
    "secrets/",
    "dashboard/",
    "_meta/tests/",
)


class SearchError(Exception):
    """Raised when search cannot proceed safely (e.g. invalid config, limit, or incomplete inventory)."""


@dataclass(frozen=True)
class CorpusStat:
    """Trusted file stat metadata collected via `dir_fd` + `lstat`."""

    path: str
    size: int
    mtime_ns: int
    ctime_ns: int
    dev: int
    ino: int


@dataclass(frozen=True)
class CorpusFile:
    """Verified Markdown source file with content digest and trusted stat metadata."""

    path: str
    sha256: str
    size: int
    mtime_ns: int
    ctime_ns: int
    dev: int
    ino: int
    text: str


@dataclass(frozen=True)
class ParsedSection:
    """Single heading-delimited section extracted deterministically from a Markdown file."""

    path: str
    ordinal: int
    title: str
    heading: str
    body: str
    identifiers: str
    start_line: int
    end_line: int
    doc_kind: str
    doc_status: str
    doc_date: str


@dataclass(frozen=True)
class ParsedQuery:
    """Structured query representation safe for both SQLite FTS5 and direct-file fallback."""

    raw: str
    phrases: tuple[str, ...]
    units: tuple[str, ...]
    tech_identifiers: tuple[str, ...]
    subterms: tuple[str, ...]


# ---------------------------------------------------------------------------
# Runtime probes & header/schema inspection
# ---------------------------------------------------------------------------

def probe_fts5_available() -> bool:
    """Return True if this Python's bundled SQLite supports FTS5."""
    try:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE _sb_fts5_probe USING fts5(x)")
            return True
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _sqlite_header_status(db_path: Path) -> str:
    """Inspect the first 100 bytes of a SQLite file directly without opening SQLite.

    Returns: 'missing', 'corrupt', 'wal_mode', or 'delete_mode'.
    Never creates `-wal`, `-shm`, or `-journal` sidecars.
    """
    if not os.path.lexists(db_path):
        return "missing"
    if db_path.is_symlink() or not db_path.is_file():
        return "corrupt"
    try:
        with db_path.open("rb") as fh:
            header = fh.read(100)
    except OSError:
        return "corrupt"
    if len(header) < 100 or header[:16] != b"SQLite format 3\x00":
        return "corrupt"
    if header[18] == 2 or header[19] == 2:
        return "wal_mode"
    return "delete_mode"


def _open_readonly_sqlite(db_path: Path, *, immutable: bool = False) -> sqlite3.Connection:
    """Open an existing SQLite DB read-only using percent-encoded `file:` URI."""
    return sqlite3.connect(
        bc.sqlite_ro_uri(db_path, immutable=immutable),
        uri=True,
        timeout=SQLITE_LOCK_TIMEOUT_SEC,
    )


def _verify_db_schema(conn: sqlite3.Connection) -> bool:
    """Verify all required SecondBrain tables and columns exist (shared with health)."""
    return bc.verify_search_db_schema(conn)

def _read_db_meta(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        rows = conn.execute("SELECT key, value FROM meta").fetchall()
        return {str(k): str(v) for k, v in rows}
    except sqlite3.Error:
        return {}


# ---------------------------------------------------------------------------
# Portable retrieval config & deterministic fingerprinting
# ---------------------------------------------------------------------------

def _normalized_excludes(retrieval_cfg: dict[str, Any]) -> list[str]:
    """Return sorted, normalized exclusion prefixes from portable retrieval config."""
    out: list[str] = []
    for raw in retrieval_cfg.get("exclude_paths", []):
        if isinstance(raw, str) and raw.strip():
            try:
                out.append(bc.normalize_exclude_entry(raw))
            except bc.PathSafetyError:
                continue
    return sorted(set(out))


def _normalized_deny_prefixes(cfg: dict[str, Any]) -> list[str]:
    """Return sorted, normalized `checkpoint.deny_prefixes` from portable config."""
    out: list[str] = []
    cp = cfg.get("checkpoint")
    if isinstance(cp, dict):
        for raw in cp.get("deny_prefixes", []):
            if isinstance(raw, str) and raw.strip():
                try:
                    nd = bc.normalize_exclude_entry(raw)
                    out.append(nd if nd.endswith("/") else f"{nd}/")
                except bc.PathSafetyError:
                    continue
    return sorted(set(out))


def _config_fingerprint(
    retrieval_cfg: dict[str, Any],
    canonical_tokenizer: str,
    deny_prefixes: Sequence[str] = (),
) -> str:
    """Deterministic SHA-256 fingerprint of all portable retrieval inputs affecting the index."""
    payload = {
        "schema_version": INDEX_SCHEMA_VERSION,
        "parser_version": PARSER_VERSION,
        "tokenizer": canonical_tokenizer,
        "bm25_weights": {
            "title": float(retrieval_cfg["bm25_weights"]["title"]),
            "heading": float(retrieval_cfg["bm25_weights"]["heading"]),
            "body": float(retrieval_cfg["bm25_weights"]["body"]),
            "path": float(retrieval_cfg["bm25_weights"]["path"]),
        },
        "recency_mode": str(retrieval_cfg["recency_mode"]),
        "exclude_paths": _normalized_excludes(retrieval_cfg),
        "deny_prefixes": sorted(set(deny_prefixes)),
        "hard_exclusions": list(HARD_EXCLUDED_SEARCH_PREFIXES),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()

def _is_excluded_from_search(rel_posix: str, exclude_patterns: Sequence[str]) -> bool:
    """Check whether a normalized repo-relative path is excluded from knowledge search."""
    if not rel_posix.lower().endswith(".md"):
        return True
    base = rel_posix.rsplit("/", 1)[-1]
    if base in DUPLICATE_ALIAS_BASENAMES:
        return True
    if bc.is_sensitive_path(rel_posix):
        return True
    for pref in HARD_EXCLUDED_SEARCH_PREFIXES:
        if rel_posix == pref.rstrip("/") or rel_posix.startswith(pref):
            return True
    for pat in exclude_patterns:
        if not pat:
            continue
        if pat.endswith("/"):
            if rel_posix == pat.rstrip("/") or rel_posix.startswith(pat):
                return True
        elif rel_posix == pat or rel_posix.startswith(f"{pat}/"):
            return True
    return False


# ---------------------------------------------------------------------------
# Safe inventory & `dir_fd` O_NOFOLLOW boundary-enforced file access
# ---------------------------------------------------------------------------

def _collect_corpus_stats(
    root_real: Path,
    retrieval_cfg: dict[str, Any],
    deny_prefixes: Sequence[str] = (),
) -> tuple[list[CorpusStat], bc.InventoryResult]:
    """Run Phase 3A safe inventory and stat searchable Markdown files pinned to `root_real`.

    Groups paths by parent directory and traverses every directory segment with `O_NOFOLLOW | O_DIRECTORY`
    from `root_real` so ancestor symlinks cannot be followed even under concurrent filesystem mutation.
    Raises `SearchError` on incomplete or failed inventory.
    """
    inv = bc.discover_workspace_files(
        root_real,
        include_symlinks=False,
        extra_deny_prefixes=tuple(deny_prefixes),
    )
    if not inv.complete:
        detail = "; ".join(inv.errors) or "unknown inventory failure"
        raise SearchError(f"Workspace file inventory is incomplete ({inv.source}): {detail}")

    exclude_patterns = sorted(set(_normalized_excludes(retrieval_cfg)) | set(deny_prefixes))
    by_parent: dict[str, list[tuple[str, str]]] = {}
    for rel in inv.files:
        if _is_excluded_from_search(rel, exclude_patterns):
            continue
        slash_idx = rel.rfind("/")
        parent_rel = rel[:slash_idx] if slash_idx != -1 else ""
        leaf = rel[slash_idx + 1 :] if slash_idx != -1 else rel
        by_parent.setdefault(parent_rel, []).append((rel, leaf))

    stats: list[CorpusStat] = []
    if os.name == "nt":
        for rel in sorted(rel for siblings in by_parent.values() for rel, _ in siblings):
            try:
                fd, st = _open_search_file(root_real, rel)
            except (bc.PathSafetyError, FileNotFoundError, IsADirectoryError, NotADirectoryError):
                continue
            except OSError as exc:
                raise SearchError(f"Cannot stat searchable file '{rel}': {exc}") from exc
            os.close(fd)
            stats.append(CorpusStat(rel, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_dev, st.st_ino))
        return stats, inv

    for parent_rel in sorted(by_parent.keys()):
        try:
            dir_fd = bc.open_dir_within_root(root_real, parent_rel)
        except (bc.PathSafetyError, FileNotFoundError):
            # Parent dir was removed or replaced by a symlink between inventory and stat: skip safely.
            continue
        except OSError as exc:
            raise SearchError(f"Cannot traverse searchable directory '{parent_rel or '.'}': {exc}") from exc

        try:
            for rel, leaf in by_parent[parent_rel]:
                try:
                    st = os.lstat(leaf, dir_fd=dir_fd)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise SearchError(f"Cannot stat searchable file '{rel}': {exc}") from exc
                if not stat.S_ISREG(st.st_mode):
                    continue
                stats.append(
                    CorpusStat(
                        path=rel,
                        size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                        ctime_ns=st.st_ctime_ns,
                        dev=st.st_dev,
                        ino=st.st_ino,
                    )
                )
        finally:
            os.close(dir_fd)

    stats.sort(key=lambda item: item.path)
    return stats, inv


def _read_corpus_file(root_real: Path, rel_posix: str) -> CorpusFile | None:
    """Read a workspace Markdown file, skipping vanished files and rejected links."""
    try:
        fd, st = _open_search_file(root_real, rel_posix)
    except (bc.PathSafetyError, FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None
    except OSError as exc:
        raise SearchError(f"Cannot read searchable file '{rel_posix}': {exc}") from exc

    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise SearchError(f"Cannot read searchable file '{rel_posix}': {exc}") from exc

    sha = hashlib.sha256(raw).hexdigest()
    text = raw.decode("utf-8", errors="replace")
    return CorpusFile(
        path=rel_posix,
        sha256=sha,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        ctime_ns=st.st_ctime_ns,
        dev=st.st_dev,
        ino=st.st_ino,
        text=text,
    )


def _read_corpus_sha_and_stat(root_real: Path, rel_posix: str) -> tuple[str, os.stat_result, bytes] | None:
    """Open strictly within `root_real` via `dir_fd` + `O_NOFOLLOW`, returning `(sha256, fstat, raw_bytes)`."""
    try:
        fd, st = bc.open_regular_within_root(root_real, rel_posix)
    except (bc.PathSafetyError, FileNotFoundError):
        return None
    except OSError as exc:
        raise SearchError(f"Cannot read searchable file '{rel_posix}': {exc}") from exc

    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise SearchError(f"Cannot read searchable file '{rel_posix}': {exc}") from exc
    return hashlib.sha256(raw).hexdigest(), st, raw


def _validate_local_search_paths(root_real: Path) -> tuple[Path, Path]:
    """Verify `local/brain-search.db` and `local/locks/brain-search.lock` have zero symlink components."""
    db_path = bc.resolve_safe_path(root_real, DB_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False)
    lock_path = bc.resolve_safe_path(root_real, LOCK_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False)
    # Also verify existing `local` and `local/locks` directories with O_NOFOLLOW if already present.
    for rel_dir in ("local", "local/locks"):
        cand = root_real / rel_dir
        if os.path.lexists(cand):
            fd = bc.open_dir_within_root(root_real, rel_dir)
            os.close(fd)
    return db_path, lock_path


# ---------------------------------------------------------------------------
# Deterministic Markdown section parser & metadata classifier
# ---------------------------------------------------------------------------

def _classify_doc_kind(rel_posix: str) -> str:
    """Classify canonical Markdown file role without relying on filesystem metadata."""
    base = rel_posix.rsplit("/", 1)[-1]
    if base in ("AGENTS.md", "README.md") or rel_posix == "memory/MEMORY.md":
        return "index"
    if rel_posix in ("constraints.md", "constraints-log.md"):
        return "governance"
    if "/history/sessions/" in rel_posix or rel_posix.startswith("history/sessions/"):
        return "history"
    if rel_posix == "skills/lessons.md":
        return "lesson"
    if rel_posix.startswith("skills/rituals/"):
        return "ritual"
    if rel_posix.startswith(".agents/skills/"):
        return "skill_adapter"
    if rel_posix.startswith("memory/"):
        return "memory"
    if "/projects/" in rel_posix:
        return "project"
    if "/runbooks/" in rel_posix:
        return "runbook"
    if rel_posix.startswith("_meta/guides/"):
        return "guide"
    return "note"


def _step_fence_state(line: str, fence_char: str, fence_len: int) -> tuple[str, int, bool]:
    """Update CommonMark fenced-code state. Returns `(new_char, new_len, is_fence_line)`.

    A closing fence must use the same delimiter char, at least `fence_len` delimiters,
    and contain only optional whitespace after the delimiter run.
    """
    fm = FENCE_RE.match(line)
    if not fm:
        return fence_char, fence_len, False
    marker = fm.group(1)
    rest = line[fm.end() :]
    if not fence_char:
        # CommonMark: backtick fence info strings cannot contain backticks.
        if marker[0] == "`" and "`" in rest:
            return "", 0, False
        return marker[0], len(marker), True
    if marker[0] == fence_char and len(marker) >= fence_len and FENCE_CLOSE_TRAIL_RE.match(rest):
        return "", 0, True
    return fence_char, fence_len, False

def _split_markdown_lines(text: str) -> list[str]:
    """Split strictly on CommonMark line endings (CRLF, LF, CR), never U+0085/U+2028/U+2029."""
    if not text:
        return []
    lines = COMMONMARK_EOL_RE.split(text)
    if text.endswith(("\n", "\r")):
        lines.pop()
    return lines


def _strip_fenced_blocks(text: str) -> str:
    """Remove fenced code blocks (CommonMark ``` / ~~~ rules) before scanning metadata."""
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in _split_markdown_lines(text):
        fence_char, fence_len, is_fence = _step_fence_state(line, fence_char, fence_len)
        if is_fence or fence_char:
            continue
        out.append(line)
    return "\n".join(out)


def _valid_iso_date(candidate: str) -> str | None:
    """Validate YYYY-MM-DD against the real calendar so invalid dates like 2099-99-99 never poison recency."""
    if not candidate or len(candidate) != 10:
        return None
    try:
        return dt.date.fromisoformat(candidate).isoformat()
    except ValueError:
        return None


def _extract_doc_status(text: str, doc_kind: str) -> str:
    unfenced = _strip_fenced_blocks(text)
    m = STATUS_META_RE.search(unfenced[:2500])
    if m:
        val = m.group(1).strip().strip("`*_").lower()
        if re.search(r"\b(?:not|no\s+longer|non)[\s-]+active\b", val):
            return "inactive"
        if "?" in val:
            return "tentative"
        words = re.findall(r"[a-z]+", val)
        non_active_or_prov = (
            "inactive",
            "superseded",
            "archived",
            "obsolete",
            "deprecated",
            "closed",
            "done",
            "draft",
            "planned",
            "proposed",
            "tentative",
            "pending",
            "tbd",
            "unknown",
            "unsure",
            "maybe",
        )
        if words:
            if words[0] in non_active_or_prov:
                return words[0]
            word_set = set(words)
            for key in non_active_or_prov:
                if key in word_set:
                    return key
            if words[0] == "active" and re.match(r"^active(?:\b|$)", val):
                return "active"
        return val[:32] if val else "none"
    if doc_kind == "history":
        return "historical_event"
    return "none"

def _extract_doc_date(rel_posix: str, text: str) -> str:
    m_path = HISTORY_DATE_PATH_RE.search(rel_posix)
    if m_path:
        valid = _valid_iso_date(m_path.group(1))
        if valid:
            return valid
    unfenced = _strip_fenced_blocks(text)
    for m_field in DATE_FIELD_RE.finditer(unfenced[:3000]):
        valid = _valid_iso_date(m_field.group(1))
        if valid:
            return valid
    valid_dates = [d for d in (_valid_iso_date(cand) for cand in ISO_DATE_RE.findall(unfenced[:4000])) if d]
    return max(valid_dates) if valid_dates else ""

def _extract_identifiers_blob(path: str, title: str, heading: str, body: str) -> str:
    """Extract normalized technical identifiers + version aliases for auxiliary matching."""
    combined = f"{path}\n{title}\n{heading}\n{body}"
    found: set[str] = set()
    for match in TECH_ID_RE.findall(combined):
        tok = match.strip(".,:;!?()[]{}\"'`")
        if not tok:
            continue
        found.add(tok)
        vm = VERSION_PREFIX_RE.match(tok)
        if vm:
            found.add(vm.group(1))
    return " ".join(sorted(found))


def parse_markdown_sections(rel_posix: str, text: str) -> tuple[str, str, str, str, list[ParsedSection]]:
    """Deterministically split a Markdown document into heading-delimited sections."""
    doc_kind = _classify_doc_kind(rel_posix)
    doc_status = _extract_doc_status(text, doc_kind)
    doc_date = _extract_doc_date(rel_posix, text)

    lines = _split_markdown_lines(text)
    title = Path(rel_posix).stem.replace("-", " ").replace("_", " ")
    fence_char = ""
    fence_len = 0
    for line in lines:
        fence_char, fence_len, is_fence = _step_fence_state(line, fence_char, fence_len)
        if is_fence or fence_char:
            continue
        hm = HEADING_RE.match(line)
        if hm and len(hm.group(1)) == 1:
            title = hm.group(2).strip()
            break

    raw_sections: list[tuple[str, int, int, list[str]]] = []
    cur_heading = title
    cur_start = 1
    cur_lines: list[str] = []
    fence_char = ""
    fence_len = 0

    for idx, line in enumerate(lines, start=1):
        fence_char, fence_len, is_fence = _step_fence_state(line, fence_char, fence_len)
        if is_fence or fence_char:
            cur_lines.append(line)
            continue
        hm = HEADING_RE.match(line)
        if hm:
            if cur_lines and any(ln.strip() for ln in cur_lines):
                raw_sections.append((cur_heading, cur_start, idx - 1, cur_lines))
            cur_heading = hm.group(2).strip()
            cur_start = idx
            cur_lines = [line]
            continue
        cur_lines.append(line)

    if cur_lines and any(ln.strip() for ln in cur_lines):
        raw_sections.append((cur_heading, cur_start, max(cur_start, len(lines)), cur_lines))
    if not raw_sections:
        raw_sections.append((title, 1, max(1, len(lines)), lines))

    parsed: list[ParsedSection] = []
    for ordinal, (heading, start_line, end_line, sec_lines) in enumerate(raw_sections):
        body = "\n".join(sec_lines)[:MAX_SECTION_CHARS]
        ident_blob = _extract_identifiers_blob(rel_posix, title, heading, body)
        parsed.append(
            ParsedSection(
                path=rel_posix,
                ordinal=ordinal,
                title=title,
                heading=heading,
                body=body,
                identifiers=ident_blob,
                start_line=start_line,
                end_line=end_line,
                doc_kind=doc_kind,
                doc_status=doc_status,
                doc_date=doc_date,
            )
        )

    return title, doc_kind, doc_status, doc_date, parsed


# ---------------------------------------------------------------------------
# SQLite FTS5 Schema, Atomic Cold Build, Incremental Refresh & Stat Cache
# ---------------------------------------------------------------------------

def _init_schema(conn: sqlite3.Connection, canonical_tokenizer: str) -> None:
    """Initialize SQLite schema with validated allowlisted FTS5 tokenizer."""
    tok_checked, tok_err = bc.validate_fts5_tokenizer(canonical_tokenizer)
    if tok_err or not tok_checked:
        raise SearchError(f"Refusing unsafe FTS5 tokenizer: {tok_err}")

    conn.execute("PRAGMA journal_mode = DELETE")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")

    conn.execute(
        """
        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE indexed_files (
            path TEXT PRIMARY KEY,
            sha256 TEXT NOT NULL,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            ctime_ns INTEGER NOT NULL,
            dev INTEGER NOT NULL,
            ino INTEGER NOT NULL,
            title TEXT NOT NULL,
            doc_kind TEXT NOT NULL,
            doc_status TEXT NOT NULL,
            doc_date TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE sections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            title TEXT NOT NULL,
            heading TEXT NOT NULL,
            body TEXT NOT NULL,
            identifiers TEXT NOT NULL,
            start_line INTEGER NOT NULL,
            end_line INTEGER NOT NULL,
            doc_kind TEXT NOT NULL,
            doc_status TEXT NOT NULL,
            doc_date TEXT NOT NULL,
            UNIQUE(path, ordinal),
            FOREIGN KEY(path) REFERENCES indexed_files(path) ON DELETE CASCADE
        )
        """
    )
    conn.execute("CREATE INDEX idx_sections_path ON sections(path)")
    conn.execute(
        f"CREATE VIRTUAL TABLE sections_fts USING fts5("
        f"section_key UNINDEXED, path, title, heading, body, identifiers, "
        f"tokenize=\"{tok_checked}\""
        f")"
    )


def _insert_corpus_file(conn: sqlite3.Connection, cf: CorpusFile) -> int:
    title, doc_kind, doc_status, doc_date, sections = parse_markdown_sections(cf.path, cf.text)
    conn.execute(
        """
        INSERT INTO indexed_files(
            path, sha256, size, mtime_ns, ctime_ns, dev, ino, title, doc_kind, doc_status, doc_date
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cf.path,
            cf.sha256,
            cf.size,
            cf.mtime_ns,
            cf.ctime_ns,
            cf.dev,
            cf.ino,
            title,
            doc_kind,
            doc_status,
            doc_date,
        ),
    )
    for sec in sections:
        cur = conn.execute(
            """
            INSERT INTO sections(
                path, ordinal, title, heading, body, identifiers,
                start_line, end_line, doc_kind, doc_status, doc_date
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sec.path,
                sec.ordinal,
                sec.title,
                sec.heading,
                sec.body,
                sec.identifiers,
                sec.start_line,
                sec.end_line,
                sec.doc_kind,
                sec.doc_status,
                sec.doc_date,
            ),
        )
        sec_id = int(cur.lastrowid)
        sec_key = f"{sec.path}#{sec.ordinal}"
        # Store `.casefold()`-ed text in `sections_fts` so full Unicode casefolding (e.g. Straße <-> STRASSE)
        # matches in FTS5 identically to direct-file search; display fields always come verbatim from `sections`.
        conn.execute(
            """
            INSERT INTO sections_fts(rowid, section_key, path, title, heading, body, identifiers)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sec_id,
                sec_key,
                sec.path.casefold(),
                sec.title.casefold(),
                sec.heading.casefold(),
                sec.body.casefold(),
                sec.identifiers.casefold(),
            ),
        )
    return len(sections)


def _delete_corpus_paths(conn: sqlite3.Connection, paths: Sequence[str]) -> None:
    for rel in paths:
        rowids = [row[0] for row in conn.execute("SELECT id FROM sections WHERE path = ?", (rel,)).fetchall()]
        for rid in rowids:
            conn.execute("DELETE FROM sections_fts WHERE rowid = ?", (rid,))
        conn.execute("DELETE FROM sections WHERE path = ?", (rel,))
        conn.execute("DELETE FROM indexed_files WHERE path = ?", (rel,))


def _write_meta(
    conn: sqlite3.Connection,
    *,
    config_fp: str,
    canonical_tokenizer: str,
    file_count: int,
    section_count: int,
    completed_ns: int,
    generation_complete: bool,
) -> None:
    entries = {
        "schema_version": str(INDEX_SCHEMA_VERSION),
        "parser_version": str(PARSER_VERSION),
        "config_fingerprint": config_fp,
        "tokenizer": canonical_tokenizer,
        "file_count": str(file_count),
        "section_count": str(section_count),
        "index_completed_ns": str(completed_ns),
        "generation_complete": "1" if generation_complete else "0",
    }
    for k, v in entries.items():
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (k, v))


def _atomic_cold_rebuild(
    root_real: Path,
    db_path: Path,
    corpus_stats: Sequence[CorpusStat],
    *,
    config_fp: str,
    canonical_tokenizer: str,
    scan_started_ns: int,
) -> tuple[int, int]:
    """Build a fresh SQLite FTS5 index in a staging file under `local/` and swap atomically."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".brain-search-build-", suffix=".db.tmp", dir=str(db_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)

    conn: sqlite3.Connection | None = None
    total_sections = 0
    indexed_count = 0
    try:
        conn = sqlite3.connect(str(tmp_path), timeout=SQLITE_LOCK_TIMEOUT_SEC)
        _init_schema(conn, canonical_tokenizer)
        with conn:
            _write_meta(
                conn,
                config_fp=config_fp,
                canonical_tokenizer=canonical_tokenizer,
                file_count=0,
                section_count=0,
                completed_ns=scan_started_ns,
                generation_complete=False,
            )
            for st_item in corpus_stats:
                cf = _read_corpus_file(root_real, st_item.path)
                if cf is None:
                    continue
                total_sections += _insert_corpus_file(conn, cf)
                indexed_count += 1
            _write_meta(
                conn,
                config_fp=config_fp,
                canonical_tokenizer=canonical_tokenizer,
                file_count=indexed_count,
                section_count=total_sections,
                completed_ns=scan_started_ns,
                generation_complete=True,
            )
        conn.close()
        conn = None
        for suffix in ("-wal", "-shm", "-journal"):
            for base in (tmp_path, db_path):
                side = Path(f"{base}{suffix}")
                if side.exists():
                    try:
                        side.unlink()
                    except OSError:
                        pass
        os.replace(tmp_path, db_path)
        bc.fsync_directory(db_path.parent)
        return indexed_count, total_sections
    except BaseException:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        for suffix in ("", "-wal", "-shm", "-journal"):
            cand = Path(f"{tmp_path}{suffix}")
            if cand.exists():
                try:
                    cand.unlink()
                except OSError:
                    pass
        raise


def _analyze_freshness(
    root_real: Path,
    conn: sqlite3.Connection,
    corpus_stats: Sequence[CorpusStat],
    *,
    config_fp: str,
    canonical_tokenizer: str,
    scan_started_ns: int,
    verify_hashes: bool,
) -> dict[str, Any]:
    """Compare live `corpus_stats` against an open SQLite DB without mutating anything.

    Returns dict with keys:
      - `needs_cold_rebuild`: bool
      - `reason`: str
      - `content_changed`: list[CorpusFile] (new or modified content)
      - `deleted`: list[str]
      - `stat_stale`: list[tuple[str, os.stat_result]] (SHA verified unchanged, stat metadata needs persistence)
      - `advance_watermark`: bool (verified racy-window files cleared; advance `index_completed_ns`)
      - `files_hashed`: int
    """
    if not _verify_db_schema(conn):
        return {"needs_cold_rebuild": True, "reason": "schema_incomplete", "files_hashed": 0}

    meta = _read_db_meta(conn)
    if (
        meta.get("generation_complete") != "1"
        or meta.get("schema_version") != str(INDEX_SCHEMA_VERSION)
        or meta.get("parser_version") != str(PARSER_VERSION)
        or meta.get("config_fingerprint") != config_fp
        or meta.get("tokenizer") != canonical_tokenizer
    ):
        return {"needs_cold_rebuild": True, "reason": "meta_or_config_changed", "files_hashed": 0}

    try:
        index_completed_ns = int(meta.get("index_completed_ns", "0"))
    except (ValueError, TypeError, OverflowError):
        return {"needs_cold_rebuild": True, "reason": "corrupt_watermark", "files_hashed": 0}

    try:
        db_rows = conn.execute(
            "SELECT path, sha256, size, mtime_ns, ctime_ns, dev, ino FROM indexed_files"
        ).fetchall()
    except sqlite3.Error:
        return {"needs_cold_rebuild": True, "reason": "indexed_files_unreadable", "files_hashed": 0}

    try:
        db_map: dict[str, tuple[str, int, int, int, int, int]] = {}
        for r in db_rows:
            if not all(isinstance(v, int) and not isinstance(v, bool) for v in r[2:7]):
                return {"needs_cold_rebuild": True, "reason": "corrupt_stat_values", "files_hashed": 0}
            db_map[str(r[0])] = (str(r[1]), int(r[2]), int(r[3]), int(r[4]), int(r[5]), int(r[6]))
    except (ValueError, TypeError, OverflowError):
        return {"needs_cold_rebuild": True, "reason": "corrupt_stat_values", "files_hashed": 0}
    current_paths: set[str] = set()
    content_changed: list[CorpusFile] = []
    stat_stale: list[tuple[str, os.stat_result]] = []
    advance_watermark = False
    files_hashed = 0

    for item in corpus_stats:
        current_paths.add(item.path)
        db_entry = db_map.get(item.path)
        if db_entry is None:
            cf = _read_corpus_file(root_real, item.path)
            if cf is not None:
                files_hashed += 1
                content_changed.append(cf)
            continue

        db_sha, db_size, db_mtime, db_ctime, db_dev, db_ino = db_entry
        stat_changed = (
            item.size != db_size
            or item.mtime_ns != db_mtime
            or item.ctime_ns != db_ctime
            or item.dev != db_dev
            or item.ino != db_ino
        )
        in_racy_window = item.ctime_ns >= (index_completed_ns - RACY_WINDOW_NS)
        future_ctime = item.ctime_ns > scan_started_ns

        if not verify_hashes and not stat_changed and not in_racy_window and not future_ctime:
            continue

        # Must read bytes strictly via `dir_fd` + `O_NOFOLLOW` and verify SHA-256!
        res = _read_corpus_sha_and_stat(root_real, item.path)
        if res is None:
            # File disappeared or became a symlink; treat as deleted if previously indexed.
            current_paths.discard(item.path)
            continue
        live_sha, live_st, raw_bytes = res
        files_hashed += 1
        if live_sha != db_sha:
            content_changed.append(
                CorpusFile(
                    path=item.path,
                    sha256=live_sha,
                    size=live_st.st_size,
                    mtime_ns=live_st.st_mtime_ns,
                    ctime_ns=live_st.st_ctime_ns,
                    dev=live_st.st_dev,
                    ino=live_st.st_ino,
                    text=raw_bytes.decode("utf-8", errors="replace"),
                )
            )
        else:
            # Content verified identical: persist new stat tuple or clear past racy window once
            # so subsequent queries never keep rehashing the same untouched file!
            live_stat_differs = (
                live_st.st_size != db_size
                or live_st.st_mtime_ns != db_mtime
                or live_st.st_ctime_ns != db_ctime
                or live_st.st_dev != db_dev
                or live_st.st_ino != db_ino
            )
            if live_stat_differs:
                stat_stale.append((item.path, live_st))
            if in_racy_window and not future_ctime and scan_started_ns > (live_st.st_ctime_ns + RACY_WINDOW_NS):
                advance_watermark = True

    deleted = sorted(set(db_map.keys()) - current_paths)
    return {
        "needs_cold_rebuild": False,
        "reason": "ok",
        "content_changed": content_changed,
        "deleted": deleted,
        "stat_stale": stat_stale,
        "advance_watermark": advance_watermark,
        "files_hashed": files_hashed,
    }


def _apply_stat_cache_refresh(
    db_path: Path,
    stat_stale: Sequence[tuple[str, os.stat_result]],
    scan_started_ns: int,
) -> None:
    """Persist verified stat tuples and advance `index_completed_ns` without touching FTS rows."""
    conn = sqlite3.connect(str(db_path), timeout=SQLITE_LOCK_TIMEOUT_SEC)
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("PRAGMA synchronous = NORMAL")
        with conn:
            for rel, st in stat_stale:
                conn.execute(
                    """
                    UPDATE indexed_files
                    SET size = ?, mtime_ns = ?, ctime_ns = ?, dev = ?, ino = ?
                    WHERE path = ?
                    """,
                    (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_dev, st.st_ino, rel),
                )
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('index_completed_ns', ?)",
                (str(scan_started_ns),),
            )
    finally:
        conn.close()


def _apply_incremental_refresh(
    db_path: Path,
    *,
    content_changed: Sequence[CorpusFile],
    deleted: Sequence[str],
    stat_stale: Sequence[tuple[str, os.stat_result]],
    config_fp: str,
    canonical_tokenizer: str,
    scan_started_ns: int,
) -> tuple[int, int]:
    """Apply incremental adds/edits/deletes and stat updates inside a single ACID transaction."""
    conn = sqlite3.connect(str(db_path), timeout=SQLITE_LOCK_TIMEOUT_SEC)
    try:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            _delete_corpus_paths(conn, list(deleted) + [cf.path for cf in content_changed])
            for cf in content_changed:
                _insert_corpus_file(conn, cf)
            for rel, st in stat_stale:
                conn.execute(
                    """
                    UPDATE indexed_files
                    SET size = ?, mtime_ns = ?, ctime_ns = ?, dev = ?, ino = ?
                    WHERE path = ?
                    """,
                    (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_dev, st.st_ino, rel),
                )
            file_count = int(conn.execute("SELECT COUNT(*) FROM indexed_files").fetchone()[0])
            section_count = int(conn.execute("SELECT COUNT(*) FROM sections").fetchone()[0])
            _write_meta(
                conn,
                config_fp=config_fp,
                canonical_tokenizer=canonical_tokenizer,
                file_count=file_count,
                section_count=section_count,
                completed_ns=scan_started_ns,
                generation_complete=True,
            )
        return file_count, section_count
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Query parsing, Unicode-consistent matching & deterministic reranking
# ---------------------------------------------------------------------------

def parse_user_query(raw_query: str) -> ParsedQuery:
    """Safely parse untrusted user input into phrases, atomic units, identifiers, and subterms."""
    trimmed = raw_query.strip()[:MAX_QUERY_LENGTH]
    phrases = [p.strip() for p in QUOTED_PHRASE_RE.findall(trimmed) if p.strip()]
    remainder = QUOTED_PHRASE_RE.sub(" ", trimmed)

    units: list[str] = []
    seen_units: set[str] = set()
    tech_ids: list[str] = []
    seen_tech: set[str] = set()
    subterms: list[str] = []
    seen_sub: set[str] = set()

    for ph in phrases:
        key = ph.casefold()
        if key not in seen_units and len(units) < MAX_QUERY_UNITS:
            seen_units.add(key)
            units.append(ph)
        if VERSION_PREFIX_RE.match(ph) or (
            " " not in ph and any(c in ph for c in (".", "-", "_", "/", ":"))
        ):
            if key not in seen_tech:
                seen_tech.add(key)
                tech_ids.append(ph)
        for st in UNICODE_SUBTERM_RE.findall(ph):
            sk = st.casefold()
            if sk not in seen_sub:
                seen_sub.add(sk)
                subterms.append(sk)
    for raw_tok in remainder.split():
        cleaned = raw_tok.strip(".,:;!?()[]{}\"'`<>")
        if not cleaned:
            continue
        subs = UNICODE_SUBTERM_RE.findall(cleaned)
        if not subs:
            continue
        uk = cleaned.casefold()
        if uk not in seen_units and len(units) < MAX_QUERY_UNITS:
            seen_units.add(uk)
            units.append(cleaned)
        if (
            len(subs) >= 2
            or VERSION_PREFIX_RE.match(cleaned)
            or any(c in cleaned for c in (".", "-", "_", "/", ":"))
        ):
            if uk not in seen_tech:
                seen_tech.add(uk)
                tech_ids.append(cleaned)
        for st in subs:
            sk = st.casefold()
            if sk not in seen_sub:
                seen_sub.add(sk)
                subterms.append(sk)

    return ParsedQuery(
        raw=trimmed,
        phrases=tuple(phrases),
        units=tuple(units),
        tech_identifiers=tuple(tech_ids),
        subterms=tuple(subterms[:32]),
    )


def _fts_quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _extract_tokenizer_chars(canonical_tokenizer: str) -> tuple[set[str], set[str]]:
    """Parse `tokenchars` and `separators` from a validated FTS5 tokenizer specification."""
    tc_m = re.search(r"\btokenchars\s+'([^']+)'", canonical_tokenizer)
    sep_m = re.search(r"\bseparators\s+'([^']+)'", canonical_tokenizer)
    tokenchars = set(tc_m.group(1)) if tc_m else set()
    separators = set(sep_m.group(1)) if sep_m else set()
    return tokenchars, separators


def _fts_unit_expr(unit: str) -> str:
    """Quote intact casefolded text so SQLite FTS5 applies the table's exact configured tokenizer."""
    unit_cf = unit.casefold().replace("\x00", "").strip()
    if not unit_cf or not any(ch.isalnum() for ch in unit_cf):
        return ""
    return _fts_quote(unit_cf)


def _bounded_verbatim_match(needle: str, haystack_cf: str) -> bool:
    """Unicode-aware casefolded verbatim substring check with alphanumeric boundaries."""
    needle_cf = needle.casefold()
    if not needle_cf or needle_cf not in haystack_cf:
        return False
    escaped = re.escape(needle_cf)
    prefix = r"(?<![^\W_])" if needle_cf[0].isalnum() else ""
    suffix = r"(?![^\W_])" if needle_cf[-1].isalnum() else ""
    return re.search(f"{prefix}{escaped}{suffix}", haystack_cf, re.UNICODE) is not None


def _compile_unit_pattern(unit: str) -> tuple[re.Pattern[str], tuple[str, ...]]:
    """Compile a Unicode casefolded matcher for an atomic query unit."""
    subs = tuple(s.casefold() for s in UNICODE_SUBTERM_RE.findall(unit))
    if not subs:
        return re.compile(r"(?!x)"), ()
    if len(subs) == 1:
        rx = re.compile(rf"(?<![^\W_]){re.escape(subs[0])}(?![^\W_])", re.UNICODE)
    else:
        joined = r"[\W_]+".join(re.escape(s) for s in subs)
        rx = re.compile(rf"(?<![^\W_]){joined}(?![^\W_])", re.UNICODE)
    return rx, subs


def _casefold_boundary_maps(text: str) -> tuple[dict[int, int], set[int]]:
    """Build exact character-boundary maps between `text.casefold()` offsets and `text` offsets.

    Returns `(start_map, end_set)` where `start_map[cf_start] = orig_idx` and `end_set` holds
    valid folded character end offsets — preventing matches inside multi-char casefold expansions
    like `ß` -> `ss`.
    """
    start_map: dict[int, int] = {}
    end_set: set[int] = set()
    cur_cf = 0
    for orig_idx, ch in enumerate(text):
        start_map[cur_cf] = orig_idx
        cur_cf += len(ch.casefold())
        end_set.add(cur_cf)
    return start_map, end_set


def _search_boundary_aligned(
    rx: re.Pattern[str],
    cf: str,
    start_map: dict[int, int],
    end_set: set[int],
) -> int:
    """Search `rx` in `cf`, resuming at `m.start() + 1` after rejected casefold-internal matches."""
    pos = 0
    n = len(cf)
    while pos <= n:
        m = rx.search(cf, pos)
        if m is None:
            return -1
        if m.start() in start_map and m.end() in end_set:
            return start_map[m.start()]
        pos = m.start() + 1
    return -1


def _find_snippet_offset(flat: str, cf: str, start_map: dict[int, int], end_set: set[int], candidate: str) -> int:
    """Find the first valid bounded occurrence of `candidate` at real original-character boundaries."""
    cand_cf = candidate.casefold()
    if not cand_cf:
        return -1
    escaped = re.escape(cand_cf)
    prefix = r"(?<![^\W_])" if cand_cf[0].isalnum() else ""
    suffix = r"(?![^\W_])" if cand_cf[-1].isalnum() else ""
    exact_rx = re.compile(f"{prefix}{escaped}{suffix}", re.UNICODE)
    hit = _search_boundary_aligned(exact_rx, cf, start_map, end_set)
    if hit != -1:
        return hit
    # Fallback for punctuation-delimited units whose query punctuation differs slightly in text
    # (e.g. searching `203.0.113.42` against `203-0-113-42`), still pinned to real char boundaries.
    rx, _ = _compile_unit_pattern(candidate)
    return _search_boundary_aligned(rx, cf, start_map, end_set)

def _make_snippet(body: str, pq: ParsedQuery, max_len: int = 180) -> str:
    flat = " ".join(body.split())
    if len(flat) <= max_len:
        return flat
    cf = flat.casefold()
    start_map, end_set = _casefold_boundary_maps(flat)
    pos = -1
    for candidate in (*pq.tech_identifiers, *pq.phrases, *pq.units, *pq.subterms):
        found = _find_snippet_offset(flat, cf, start_map, end_set, candidate)
        if found != -1:
            pos = found
            break
    if pos == -1 or pos < max_len // 3:
        return flat[: max_len - 3].rstrip() + "..."
    start = max(0, pos - 50)
    end = min(len(flat), start + max_len - 6)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(flat) else ""
    return prefix + flat[start:end].strip() + suffix

def _authority_note(doc_kind: str, doc_status: str) -> str:
    if doc_kind == "history":
        return "historical_event — verify current state in canonical owning project/note"
    if doc_kind == "index":
        return "discovery_index — follow pointer to canonical owning document"
    if doc_status in ("inactive", "superseded", "archived", "obsolete", "deprecated", "closed", "done"):
        return f"non_active_record ({doc_status}) — verify current owner before citing as active fact"
    if doc_status in ("draft", "planned", "proposed"):
        return f"provisional_record ({doc_status}) — not yet active canonical state"
    if doc_kind == "project":
        if doc_status == "active":
            return "canonical_active_owner"
        return f"unverified_project_status ({doc_status}) — confirm Status field before citing as active"
    if doc_kind in ("memory", "runbook", "governance"):
        if doc_status in ("active", "none"):
            return "canonical_active_owner"
        return f"unverified_record_status ({doc_status}) — verify current state in owning file"
    return "supporting_note"

def _compute_recency_boost(recency_mode: str, doc_date: str, max_corpus_date: str) -> float:
    """Deterministic portable recency boost derived solely from canonical document dates."""
    if recency_mode == "none" or not doc_date or not max_corpus_date:
        return 0.0
    try:
        d_doc = dt.date.fromisoformat(doc_date)
        d_max = dt.date.fromisoformat(max_corpus_date)
    except ValueError:
        return 0.0
    delta_days = max(0, (d_max - d_doc).days)
    if recency_mode in ("gentle", "doc_date"):
        return 0.25 * (1.0 / (1.0 + (delta_days / 180.0)))
    if recency_mode == "strong":
        return 1.25 * (1.0 / (1.0 + (delta_days / 90.0)))
    return 0.0


def _score_candidate(
    *,
    base_bm25: float,
    path: str,
    title: str,
    heading: str,
    body: str,
    identifiers: str,
    doc_kind: str,
    doc_date: str,
    max_corpus_date: str,
    recency_mode: str,
    pq: ParsedQuery,
) -> tuple[float, list[str]]:
    """Compute deterministic final relevance score independent of SQLite rowids or mtimes."""
    full_text_cf = f"{path}\n{title}\n{heading}\n{body}".casefold()
    combined_full_cf = f"{full_text_cf}\n{identifiers.casefold()}"
    header_text_cf = f"{path}\n{title}\n{heading}".casefold()

    exact_hits: list[str] = []
    exact_id_bonus = 0.0
    for ident in pq.tech_identifiers:
        if _bounded_verbatim_match(ident, full_text_cf):
            exact_hits.append(ident)
            exact_id_bonus += 3.0
            if _bounded_verbatim_match(ident, header_text_cf):
                exact_id_bonus += 1.2
        else:
            vm = VERSION_PREFIX_RE.match(ident)
            if vm and _bounded_verbatim_match(vm.group(1), combined_full_cf):
                exact_hits.append(ident)
                exact_id_bonus += 2.2
            elif _bounded_verbatim_match(ident, identifiers.casefold()):
                exact_hits.append(ident)
                exact_id_bonus += 2.0

    phrase_hits = sum(1 for ph in pq.phrases if _bounded_verbatim_match(ph, full_text_cf))
    phrase_ratio = (phrase_hits / len(pq.phrases)) if pq.phrases else 0.0

    matched_units = 0
    header_units = 0
    for unit in pq.units:
        pat, _ = _compile_unit_pattern(unit)
        if pat.search(combined_full_cf):
            matched_units += 1
            if pat.search(header_text_cf):
                header_units += 1
    unit_cov = (matched_units / len(pq.units)) if pq.units else 0.0
    header_unit_cov = (header_units / len(pq.units)) if pq.units else 0.0

    sub_matched = sum(
        1 for st in pq.subterms if re.search(rf"(?<![^\W_]){re.escape(st)}(?![^\W_])", combined_full_cf, re.UNICODE)
    )
    sub_cov = (sub_matched / len(pq.subterms)) if pq.subterms else 0.0

    recency_boost = _compute_recency_boost(recency_mode, doc_date, max_corpus_date)

    # Slight structural tie preference for canonical owning documents over pointer indexes
    # (MEMORY.md / AGENTS.md / README.md) so short index lines do not outrank full owning cards.
    index_penalty = -0.35 if doc_kind == "index" else 0.0

    score = (
        round(base_bm25, 6)
        + (2.5 * unit_cov)
        + (0.8 * header_unit_cov)
        + (0.5 * sub_cov)
        + exact_id_bonus
        + (2.0 * phrase_ratio)
        + recency_boost
        + index_penalty
    )
    return round(score, 6), exact_hits


# ---------------------------------------------------------------------------
# SQLite FTS5 query execution (with supplemental exact-identifier union)
# ---------------------------------------------------------------------------

def _sql_exact_match(needle: str | None, haystack: str | None) -> int:
    if not needle or not haystack:
        return 0
    return 1 if _bounded_verbatim_match(str(needle), str(haystack).casefold()) else 0


def _query_sqlite_fts(
    conn: sqlite3.Connection,
    pq: ParsedQuery,
    *,
    retrieval_cfg: dict[str, Any],
    canonical_tokenizer: str,
    area: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    if not pq.units and not pq.subterms:
        return []

    weights = retrieval_cfg["bm25_weights"]
    w_path = float(weights["path"])
    w_title = float(weights["title"])
    w_heading = float(weights["heading"])
    w_body = float(weights["body"])
    w_ident = max(w_title, w_heading)
    bm25_expr = f"bm25(sections_fts, 0.0, {w_path:.6f}, {w_title:.6f}, {w_heading:.6f}, {w_body:.6f}, {w_ident:.6f})"

    area_clause = ""
    area_params: tuple[Any, ...] = ()
    if area:
        area_prefix = f"{area.strip('/')}/"
        # Exact case-sensitive prefix match identical to `sec.path.startswith(area_prefix)` in direct mode!
        area_clause = " AND substr(s.path, 1, ?) = ?"
        area_params = (len(area_prefix), area_prefix)

    # Align area-scoped recency reference date with direct mode and reject invalid calendar dates.
    date_rows = conn.execute(
        f"SELECT DISTINCT s.doc_date FROM sections s WHERE s.doc_date != ''{area_clause}",
        area_params,
    ).fetchall()
    valid_dates = [d for d in (_valid_iso_date(str(r[0])) for r in date_rows) if d]
    max_corpus_date = max(valid_dates) if valid_dates else ""

    tokenchars, separators = _extract_tokenizer_chars(canonical_tokenizer)
    tok_words = set(canonical_tokenizer.split())
    needs_unbounded_exact_scan = bool(tokenchars) or bool(separators) or ("ascii" in tok_words)
    unit_exprs = [e for e in (_fts_unit_expr(u) for u in pq.units) if e]
    tier1_match = " AND ".join(unit_exprs) if unit_exprs else ""
    tier2_match = " OR ".join(unit_exprs) if len(unit_exprs) > 1 else ""
    cand_limit = max(limit * 8, 80)

    def _run_fts(match_expr: str, extra_where: str = "", extra_params: tuple[Any, ...] = (), cap: int = cand_limit) -> list[tuple[Any, ...]]:
        if not match_expr:
            return []
        sql = (
            f"SELECT s.id, s.path, s.ordinal, s.title, s.heading, s.body, s.identifiers, "
            f"s.start_line, s.end_line, s.doc_kind, s.doc_status, s.doc_date, "
            f"{bm25_expr} AS raw_bm25 "
            f"FROM sections_fts "
            f"JOIN sections s ON s.id = sections_fts.rowid "
            f"WHERE sections_fts MATCH ?{area_clause}{extra_where} "
            f"ORDER BY raw_bm25 ASC, s.path ASC, s.ordinal ASC "
            f"LIMIT ?"
        )
        return conn.execute(sql, (match_expr, *area_params, *extra_params, cap)).fetchall()

    rows_by_id: dict[int, tuple[Any, ...]] = {}
    for row in _run_fts(tier1_match):
        rows_by_id[int(row[0])] = row
    if len(rows_by_id) < limit and tier2_match:
        for row in _run_fts(tier2_match):
            rid = int(row[0])
            if rid not in rows_by_id:
                rows_by_id[rid] = row

    # Supplemental exact-boundary query for technical identifiers and quoted phrases so
    # high-frequency punctuation/substring decoys (`203-0-113-42`, `X203.0.113.42X`) never prune
    # an exact hit, and custom `tokenchars` (e.g. `203.0.113.42/24` glued into one token) never
    # hides a bounded exact match behind FTS5's MATCH gate!
    exact_targets: list[str] = []
    seen_targets: set[str] = set()
    for item in (*pq.tech_identifiers, *pq.phrases):
        k = item.casefold()
        if k not in seen_targets:
            seen_targets.add(k)
            exact_targets.append(item)
    if exact_targets:
        conn.create_function("sb_exact_match", 2, _sql_exact_match, deterministic=True)
        supp_cap = max(limit * 4, 40)
        for ident in exact_targets[:8]:
            ident_expr = _fts_unit_expr(ident)
            supp_where = (
                " AND sb_exact_match(?, s.path || char(10) || s.title || char(10) || s.heading || char(10) || s.body) = 1"
            )
            fts_supp_rows = _run_fts(ident_expr, supp_where, (ident,), cap=supp_cap) if ident_expr else []
            for row in fts_supp_rows:
                rid = int(row[0])
                if rid not in rows_by_id:
                    rows_by_id[rid] = row
            # When custom tokenchars/separators or `ascii` tokenizer are active (which can glue
            # punctuation or non-ASCII delimiters onto tokens), OR when FTS MATCH returned zero rows,
            # scan `sections` directly via `sb_exact_match` (deterministically ordered, no MATCH gate).
            if needs_unbounded_exact_scan or not fts_supp_rows:
                scan_sql = (
                    f"SELECT s.id, s.path, s.ordinal, s.title, s.heading, s.body, s.identifiers, "
                    f"s.start_line, s.end_line, s.doc_kind, s.doc_status, s.doc_date, "
                    f"0.0 AS raw_bm25 "
                    f"FROM sections s "
                    f"WHERE 1=1{area_clause}{supp_where} "
                    f"ORDER BY s.path ASC, s.ordinal ASC "
                    f"LIMIT ?"
                )
                for row in conn.execute(scan_sql, (*area_params, ident, supp_cap)).fetchall():
                    rid = int(row[0])
                    if rid not in rows_by_id:
                        rows_by_id[rid] = row

    recency_mode = str(retrieval_cfg["recency_mode"])
    scored: list[dict[str, Any]] = []
    for row in rows_by_id.values():
        _, path, ordinal, title, heading, body, identifiers, start_line, end_line, doc_kind, doc_status, doc_date, raw_bm25 = row
        # SQLite FTS5 bm25() returns negative scores where more negative = better.
        base_bm25 = max(0.0, -float(raw_bm25))
        score, exact_ids = _score_candidate(
            base_bm25=base_bm25,
            path=str(path),
            title=str(title),
            heading=str(heading),
            body=str(body),
            identifiers=str(identifiers),
            doc_kind=str(doc_kind),
            doc_date=str(doc_date),
            max_corpus_date=max_corpus_date,
            recency_mode=recency_mode,
            pq=pq,
        )
        scored.append(
            {
                "path": str(path),
                "title": str(title),
                "heading": str(heading),
                "section_key": f"{path}#{ordinal}",
                "ordinal": int(ordinal),
                "start_line": int(start_line),
                "end_line": int(end_line),
                "score": score,
                "doc_kind": str(doc_kind),
                "doc_status": str(doc_status),
                "doc_date": str(doc_date) or None,
                "authority_note": _authority_note(str(doc_kind), str(doc_status)),
                "exact_id_matches": exact_ids,
                "snippet": _make_snippet(str(body), pq),
            }
        )

    scored.sort(key=lambda r: (-r["score"], r["path"], r["ordinal"], r["start_line"]))
    return scored[:limit]


# ---------------------------------------------------------------------------
# Deterministic direct-file fallback (zero SQLite dependency, full Unicode parity)
# ---------------------------------------------------------------------------

def search_direct_corpus(
    root_real: Path,
    corpus_stats: Sequence[CorpusStat],
    pq: ParsedQuery,
    *,
    retrieval_cfg: dict[str, Any],
    area: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    """Deterministic direct-file search with guarded file access and Unicode matching."""
    if not pq.units and not pq.subterms:
        return []

    area_prefix = f"{area.strip('/')}/" if area else None
    all_sections: list[ParsedSection] = []
    max_corpus_date = ""
    for st_item in corpus_stats:
        if area_prefix and not st_item.path.startswith(area_prefix):
            continue
        cf = _read_corpus_file(root_real, st_item.path)
        if cf is None:
            continue
        _, _, _, doc_date, secs = parse_markdown_sections(cf.path, cf.text)
        valid_d = _valid_iso_date(doc_date)
        if valid_d and valid_d > max_corpus_date:
            max_corpus_date = valid_d
        all_sections.extend(secs)
    n_docs = len(all_sections)
    if n_docs == 0:
        return []

    unit_patterns = [(u, _compile_unit_pattern(u)[0]) for u in pq.units]
    df: dict[str, int] = {u: 0 for u, _ in unit_patterns}
    candidates: list[tuple[ParsedSection, dict[str, tuple[int, int, int, int]]]] = []

    for sec in all_sections:
        p_cf = sec.path.casefold()
        t_cf = sec.title.casefold()
        h_cf = sec.heading.casefold()
        b_cf = f"{sec.body}\n{sec.identifiers}".casefold()

        unit_counts: dict[str, tuple[int, int, int, int]] = {}
        matched_any = False
        for u, pat in unit_patterns:
            c_p = len(pat.findall(p_cf))
            c_t = len(pat.findall(t_cf))
            c_h = len(pat.findall(h_cf))
            c_b = len(pat.findall(b_cf))
            if c_p or c_t or c_h or c_b:
                matched_any = True
                df[u] += 1
                unit_counts[u] = (c_p, c_t, c_h, c_b)
        if matched_any:
            candidates.append((sec, unit_counts))

    weights = retrieval_cfg["bm25_weights"]
    w_path = float(weights["path"])
    w_title = float(weights["title"])
    w_heading = float(weights["heading"])
    w_body = float(weights["body"])
    recency_mode = str(retrieval_cfg["recency_mode"])

    scored: list[dict[str, Any]] = []
    for sec, unit_counts in candidates:
        bm25_like_sum = 0.0
        for u, (c_p, c_t, c_h, c_b) in unit_counts.items():
            idf = math.log(1.0 + (n_docs - df[u] + 0.5) / (df[u] + 0.5))
            raw_tf = (
                w_path * math.log1p(c_p)
                + w_title * math.log1p(c_t)
                + w_heading * math.log1p(c_h)
                + w_body * math.log1p(c_b)
            )
            saturated_tf = (raw_tf * 2.2) / (raw_tf + 1.2)
            bm25_like_sum += idf * saturated_tf

        score, exact_ids = _score_candidate(
            base_bm25=bm25_like_sum,
            path=sec.path,
            title=sec.title,
            heading=sec.heading,
            body=sec.body,
            identifiers=sec.identifiers,
            doc_kind=sec.doc_kind,
            doc_date=sec.doc_date,
            max_corpus_date=max_corpus_date,
            recency_mode=recency_mode,
            pq=pq,
        )
        scored.append(
            {
                "path": sec.path,
                "title": sec.title,
                "heading": sec.heading,
                "section_key": f"{sec.path}#{sec.ordinal}",
                "ordinal": sec.ordinal,
                "start_line": sec.start_line,
                "end_line": sec.end_line,
                "score": score,
                "doc_kind": sec.doc_kind,
                "doc_status": sec.doc_status,
                "doc_date": sec.doc_date or None,
                "authority_note": _authority_note(sec.doc_kind, sec.doc_status),
                "exact_id_matches": exact_ids,
                "snippet": _make_snippet(sec.body, pq),
            }
        )

    scored.sort(key=lambda r: (-r["score"], r["path"], r["ordinal"], r["start_line"]))
    return scored[:limit]


# ---------------------------------------------------------------------------
# Read-only status inspection (NEVER initializes or writes files/sidecars)
# ---------------------------------------------------------------------------

def inspect_index_status(root: Path) -> dict[str, Any]:
    """Read-only inspection of search configuration and index freshness (never creates/modifies files)."""
    root_real = root.resolve(strict=True)
    cfg, cfg_errors = bc.load_config(root_real)
    if cfg_errors or cfg is None:
        raise SearchError("; ".join(cfg_errors))

    retrieval_cfg = cfg["retrieval"]
    deny_prefixes = _normalized_deny_prefixes(cfg)
    canonical_tok, tok_err = bc.validate_fts5_tokenizer(retrieval_cfg["tokenizer"])
    if tok_err or not canonical_tok:
        raise SearchError(tok_err or "Invalid tokenizer")

    config_fp = _config_fingerprint(retrieval_cfg, canonical_tok, deny_prefixes)
    fts5_ok = probe_fts5_available()
    scan_started_ns = time.time_ns()
    corpus_stats, inv = _collect_corpus_stats(root_real, retrieval_cfg, deny_prefixes)
    try:
        db_path = bc.resolve_safe_path(root_real, DB_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False)
    except bc.PathSafetyError as exc:
        return {
            "fts5_available": fts5_ok,
            "db_path": DB_REL_PATH,
            "db_exists": False,
            "db_status": "unsafe_db_path",
            "status": "unsafe_db_path",
            "error": str(exc),
            "inventory_source": inv.source,
            "corpus_files": len(corpus_stats),
        }

    hdr = _sqlite_header_status(db_path)
    if hdr == "missing":
        return {
            "fts5_available": fts5_ok,
            "db_path": DB_REL_PATH,
            "db_exists": False,
            "db_status": "missing",
            "status": "missing_auto_rebuilds_on_use",
            "inventory_source": inv.source,
            "corpus_files": len(corpus_stats),
            "tokenizer": canonical_tok,
            "config_fingerprint": config_fp[:16],
        }
    if hdr in ("corrupt", "wal_mode"):
        return {
            "fts5_available": fts5_ok,
            "db_path": DB_REL_PATH,
            "db_exists": True,
            "db_status": "wal_mode" if hdr == "wal_mode" else "corrupt",
            "status": "needs_rebuild_wal_mode" if hdr == "wal_mode" else "corrupt_or_incomplete",
            "inventory_source": inv.source,
            "corpus_files": len(corpus_stats),
            "tokenizer": canonical_tok,
            "config_fingerprint": config_fp[:16],
        }

    conn: sqlite3.Connection | None = None
    try:
        conn = _open_readonly_sqlite(db_path, immutable=True)
        diff = _analyze_freshness(
            root_real,
            conn,
            corpus_stats,
            config_fp=config_fp,
            canonical_tokenizer=canonical_tok,
            scan_started_ns=scan_started_ns,
            verify_hashes=False,
        )
        if diff["needs_cold_rebuild"]:
            db_status = "needs_rebuild"
            status = f"needs_rebuild ({diff['reason']})"
        elif diff["content_changed"] or diff["deleted"]:
            db_status = "stale"
            status = "stale_needs_refresh"
        else:
            db_status = "fresh"
            status = "fresh"
        return {
            "fts5_available": fts5_ok,
            "db_path": DB_REL_PATH,
            "db_exists": True,
            "db_status": db_status,
            "status": status,
            "inventory_source": inv.source,
            "corpus_files": len(corpus_stats),
            "changed_files": len(diff.get("content_changed", [])),
            "deleted_files": len(diff.get("deleted", [])),
            "tokenizer": canonical_tok,
            "config_fingerprint": config_fp[:16],
            "db_bytes": db_path.stat().st_size,
        }
    except sqlite3.Error as exc:
        return {
            "fts5_available": fts5_ok,
            "db_path": DB_REL_PATH,
            "db_exists": True,
            "db_status": "corrupt",
            "status": "corrupt_or_unreadable",
            "error": str(exc),
            "inventory_source": inv.source,
            "corpus_files": len(corpus_stats),
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


# ---------------------------------------------------------------------------
# Public Search Entry Point
# ---------------------------------------------------------------------------

def perform_search(
    root: Path,
    query: str,
    *,
    area: str | None = None,
    limit: int | None = None,
    engine: str = "auto",
    rebuild: bool = False,
    verify_hashes: bool = False,
    lock_timeout: float = SQLITE_LOCK_TIMEOUT_SEC,
    _force_fts5_unavailable: bool = False,
) -> dict[str, Any]:
    t_start = time.perf_counter()
    root_real = root.resolve(strict=True)

    cfg, cfg_errors = bc.load_config(root_real)
    if cfg_errors or cfg is None:
        raise SearchError(f"Invalid portable configuration ({bc.CONFIG_REL_PATH}): {'; '.join(cfg_errors)}")

    retrieval_cfg = cfg["retrieval"]
    deny_prefixes = _normalized_deny_prefixes(cfg)
    canonical_tok, tok_err = bc.validate_fts5_tokenizer(retrieval_cfg["tokenizer"])
    if tok_err or not canonical_tok:
        raise SearchError(f"Invalid retrieval.tokenizer: {tok_err}")

    if engine not in ("auto", "fts5", "direct"):
        raise SearchError(f"Unsupported engine '{engine}'; expected auto, fts5, or direct")

    effective_limit = int(retrieval_cfg["default_limit"]) if limit is None else limit
    if (
        isinstance(effective_limit, bool)
        or not isinstance(effective_limit, int)
        or effective_limit < 1
        or effective_limit > bc.MAX_SEARCH_LIMIT
    ):
        raise SearchError(f"limit must be an integer between 1 and {bc.MAX_SEARCH_LIMIT}")

    if area is not None:
        area_clean = area.strip().strip("/")
        if area_clean:
            try:
                area = bc.normalize_rel_posix(area_clean, strip_whitespace=True)
            except bc.PathSafetyError as exc:
                raise SearchError(f"Invalid --area filter '{area}': {exc}") from exc
        else:
            area = None

    pq = parse_user_query(query)
    config_fp = _config_fingerprint(retrieval_cfg, canonical_tok, deny_prefixes)

    requested_engine = str(retrieval_cfg["engine"]) if engine == "auto" else engine
    fts5_available = False if _force_fts5_unavailable else probe_fts5_available()
    def _run_direct(
        fallback_reason: str | None,
        corpus_stats: Sequence[CorpusStat] | None = None,
        inv: bc.InventoryResult | None = None,
    ) -> dict[str, Any]:
        if corpus_stats is None or inv is None:
            corpus_stats, inv = _collect_corpus_stats(root_real, retrieval_cfg, deny_prefixes)
        results = search_direct_corpus(
            root_real,
            corpus_stats,
            pq,
            retrieval_cfg=retrieval_cfg,
            area=area,
            limit=effective_limit,
        )
        return {
            "query": pq.raw,
            "engine": "direct-fallback" if fallback_reason else "direct-file",
            "fallback_reason": fallback_reason,
            "fts5_available": fts5_available,
            "area_filter": area,
            "limit": effective_limit,
            "inventory_source": inv.source,
            "corpus_files": len(corpus_stats),
            "result_count": len(results),
            "elapsed_ms": round((time.perf_counter() - t_start) * 1000.0, 2),
            "index": {
                "path": DB_REL_PATH,
                "action": "bypassed_direct",
                "tokenizer": canonical_tok,
                "config_fingerprint": config_fp[:16],
            },
            "results": results,
        }

    if requested_engine == "direct":
        return _run_direct(None)
    if os.name == "nt":
        return _run_direct("windows_index_locking_unavailable")
    if not fts5_available:
        return _run_direct("fts5_unavailable")

    # Validate local/ paths before touching locks or SQLite; unreadable/unsafe local/ falls back cleanly.
    try:
        db_path, lock_path = _validate_local_search_paths(root_real)
    except bc.PathSafetyError as exc:
        return _run_direct(f"unsafe_local_path: {exc}")
    except OSError as exc:
        return _run_direct(f"unreadable_local_path: {exc}")
    fallback_reason: str | None = None
    index_meta: dict[str, Any] = {
        "path": DB_REL_PATH,
        "action": "unknown",
        "tokenizer": canonical_tok,
        "config_fingerprint": config_fp[:16],
    }

    # --- Phase 1: Parallel Shared-Lock Fast Path (zero exclusive contention on clean corpora) ---
    query_error = False
    if not rebuild:
        try:
            with bc.FileLock(lock_path, timeout_seconds=lock_timeout, shared=True):
                scan_started_ns = time.time_ns()
                corpus_stats, inv = _collect_corpus_stats(root_real, retrieval_cfg, deny_prefixes)
                if _sqlite_header_status(db_path) == "delete_mode":
                    rconn: sqlite3.Connection | None = None
                    try:
                        rconn = _open_readonly_sqlite(db_path)
                        diff = _analyze_freshness(
                            root_real,
                            rconn,
                            corpus_stats,
                            config_fp=config_fp,
                            canonical_tokenizer=canonical_tok,
                            scan_started_ns=scan_started_ns,
                            verify_hashes=verify_hashes,
                        )
                        if (
                            not diff["needs_cold_rebuild"]
                            and not diff["content_changed"]
                            and not diff["deleted"]
                            and not diff["stat_stale"]
                            and not diff["advance_watermark"]
                        ):
                            results = _query_sqlite_fts(
                                rconn,
                                pq,
                                retrieval_cfg=retrieval_cfg,
                                canonical_tokenizer=canonical_tok,
                                area=area,
                                limit=effective_limit,
                            )
                            return {
                                "query": pq.raw,
                                "engine": "sqlite-fts5",
                                "fallback_reason": None,
                                "fts5_available": fts5_available,
                                "area_filter": area,
                                "limit": effective_limit,
                                "inventory_source": inv.source,
                                "corpus_files": len(corpus_stats),
                                "result_count": len(results),
                                "elapsed_ms": round((time.perf_counter() - t_start) * 1000.0, 2),
                                "index": {
                                    "path": DB_REL_PATH,
                                    "action": "fresh",
                                    "files_hashed": diff["files_hashed"],
                                    "tokenizer": canonical_tok,
                                    "config_fingerprint": config_fp[:16],
                                },
                                "results": results,
                            }
                    except sqlite3.Error:
                        query_error = True
                    finally:
                        if rconn is not None:
                            try:
                                rconn.close()
                            except sqlite3.Error:
                                pass
        except (bc.LockError, bc.UnsupportedPlatformError, bc.PathSafetyError, OSError) as exc:
            return _run_direct(f"Could not acquire shared index lock ({exc}); fell back to direct-file search")

    # --- Phase 2: Exclusive-Lock Linearizable Refresh / Rebuild + Verified Query ---
    # CRITICAL: Inventory is ALWAYS collected fresh AFTER acquiring the exclusive lock so a
    # paused process can NEVER overwrite a newer index generation with stale inventory.
    try:
        with bc.FileLock(lock_path, timeout_seconds=lock_timeout, shared=False):
            # Re-verify `local/` directory integrity under exclusive lock before any write.
            db_path, _ = _validate_local_search_paths(root_real)
            scan_started_ns = time.time_ns()
            corpus_stats, inv = _collect_corpus_stats(root_real, retrieval_cfg, deny_prefixes)

            do_cold = rebuild or query_error or (_sqlite_header_status(db_path) != "delete_mode")
            diff: dict[str, Any] | None = None
            if not do_cold:
                rconn = None
                try:
                    rconn = _open_readonly_sqlite(db_path)
                    diff = _analyze_freshness(
                        root_real,
                        rconn,
                        corpus_stats,
                        config_fp=config_fp,
                        canonical_tokenizer=canonical_tok,
                        scan_started_ns=scan_started_ns,
                        verify_hashes=verify_hashes,
                    )
                    if diff["needs_cold_rebuild"]:
                        do_cold = True
                except sqlite3.Error:
                    do_cold = True
                finally:
                    if rconn is not None:
                        try:
                            rconn.close()
                        except sqlite3.Error:
                            pass

            recovered = False
            if do_cold:
                f_cnt, s_cnt = _atomic_cold_rebuild(
                    root_real,
                    db_path,
                    corpus_stats,
                    config_fp=config_fp,
                    canonical_tokenizer=canonical_tok,
                    scan_started_ns=scan_started_ns,
                )
                index_meta.update(
                    {
                        "action": "cold_rebuild",
                        "files_indexed": f_cnt,
                        "sections_indexed": s_cnt,
                        "recovered_from_error": query_error,
                    }
                )
            else:
                assert diff is not None
                changed = diff["content_changed"]
                deleted = diff["deleted"]
                stat_stale = diff["stat_stale"]
                adv = diff["advance_watermark"]
                index_meta["files_hashed"] = diff["files_hashed"]

                if not changed and not deleted and not stat_stale and not adv:
                    index_meta["action"] = "fresh"
                elif not changed and not deleted:
                    try:
                        _apply_stat_cache_refresh(db_path, stat_stale, scan_started_ns)
                        index_meta["action"] = "stat_cache_refreshed"
                        index_meta["stat_rows_updated"] = len(stat_stale)
                    except sqlite3.Error:
                        recovered = True
                        f_cnt, s_cnt = _atomic_cold_rebuild(
                            root_real,
                            db_path,
                            corpus_stats,
                            config_fp=config_fp,
                            canonical_tokenizer=canonical_tok,
                            scan_started_ns=scan_started_ns,
                        )
                        index_meta.update(
                            {
                                "action": "cold_rebuild",
                                "files_indexed": f_cnt,
                                "sections_indexed": s_cnt,
                                "recovered_from_error": True,
                            }
                        )
                else:
                    try:
                        f_cnt, s_cnt = _apply_incremental_refresh(
                            db_path,
                            content_changed=changed,
                            deleted=deleted,
                            stat_stale=stat_stale,
                            config_fp=config_fp,
                            canonical_tokenizer=canonical_tok,
                            scan_started_ns=scan_started_ns,
                        )
                        index_meta.update(
                            {
                                "action": "incremental_refresh",
                                "files_updated": len(changed),
                                "files_deleted": len(deleted),
                                "files_indexed": f_cnt,
                                "sections_indexed": s_cnt,
                            }
                        )
                    except sqlite3.Error:
                        recovered = True
                        f_cnt, s_cnt = _atomic_cold_rebuild(
                            root_real,
                            db_path,
                            corpus_stats,
                            config_fp=config_fp,
                            canonical_tokenizer=canonical_tok,
                            scan_started_ns=scan_started_ns,
                        )
                        index_meta.update(
                            {
                                "action": "cold_rebuild",
                                "files_indexed": f_cnt,
                                "sections_indexed": s_cnt,
                                "recovered_from_error": True,
                            }
                        )

            # Query the verified DB under the exclusive lock; if an undetected FTS shadow-table
            # corruption breaks the query on a non-cold-rebuilt DB, force ONE atomic cold rebuild!
            for attempt in range(2):
                qconn: sqlite3.Connection | None = None
                try:
                    qconn = _open_readonly_sqlite(db_path)
                    results = _query_sqlite_fts(
                        qconn,
                        pq,
                        retrieval_cfg=retrieval_cfg,
                        canonical_tokenizer=canonical_tok,
                        area=area,
                        limit=effective_limit,
                    )
                    return {
                        "query": pq.raw,
                        "engine": "sqlite-fts5",
                        "fallback_reason": None,
                        "fts5_available": fts5_available,
                        "area_filter": area,
                        "limit": effective_limit,
                        "inventory_source": inv.source,
                        "corpus_files": len(corpus_stats),
                        "result_count": len(results),
                        "elapsed_ms": round((time.perf_counter() - t_start) * 1000.0, 2),
                        "index": index_meta,
                        "results": results,
                    }
                except sqlite3.Error as exc:
                    if attempt == 0 and not do_cold and not recovered:
                        recovered = True
                        f_cnt, s_cnt = _atomic_cold_rebuild(
                            root_real,
                            db_path,
                            corpus_stats,
                            config_fp=config_fp,
                            canonical_tokenizer=canonical_tok,
                            scan_started_ns=scan_started_ns,
                        )
                        index_meta.update(
                            {
                                "action": "cold_rebuild",
                                "files_indexed": f_cnt,
                                "sections_indexed": s_cnt,
                                "recovered_from_error": True,
                            }
                        )
                        continue
                    fallback_reason = f"SQLite FTS5 query error after recovery ({exc}); fell back to direct-file search"
                    break
                finally:
                    if qconn is not None:
                        try:
                            qconn.close()
                        except sqlite3.Error:
                            pass
    except (bc.LockError, bc.UnsupportedPlatformError, bc.PathSafetyError, sqlite3.Error, OSError) as exc:
        fallback_reason = f"SQLite index unavailable ({exc}); fell back to direct-file search"

    return _run_direct(fallback_reason)


# ---------------------------------------------------------------------------
# CLI Interface
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="SecondBrain ranked local knowledge search (SQLite FTS5 + direct-file fallback)."
    )
    parser.add_argument("query", nargs="*", help="Search query terms (quote phrases as needed).")
    parser.add_argument("--root", type=Path, default=None, help="Override Brain workspace root directory.")
    parser.add_argument("--area", type=str, default=None, help="Restrict search to a top-level area (e.g. work, personal, lab).")
    parser.add_argument("--limit", type=int, default=None, help=f"Maximum results to return (1-{bc.MAX_SEARCH_LIMIT}).")
    parser.add_argument(
        "--engine",
        choices=("auto", "fts5", "direct"),
        default="auto",
        help="Retrieval engine selection (default: auto from state/config.json).",
    )
    parser.add_argument("--rebuild", action="store_true", help="Force a clean atomic rebuild of local/brain-search.db before searching.")
    parser.add_argument(
        "--verify-hashes",
        action="store_true",
        help="Force full-corpus SHA-256 content verification regardless of stat/ctime cache.",
    )
    parser.add_argument("--status", action="store_true", help="Inspect search configuration and index status read-only (never creates DB).")
    parser.add_argument("--json", action="store_true", help="Emit deterministic machine-readable JSON output.")
    return parser


def _print_human(report: dict[str, Any]) -> None:
    print("=" * 68)
    print(f"SecondBrain Search: {report['query']!r}")
    print("=" * 68)
    print(
        f"Engine : {report['engine']} (fts5_available={report['fts5_available']}, "
        f"index={report['index'].get('action')})"
    )
    if report.get("fallback_reason"):
        print(f"Fallback: {report['fallback_reason']}")
    print(
        f"Corpus : {report['corpus_files']} files ({report['inventory_source']}) | "
        f"Matches: {report['result_count']} | Elapsed: {report['elapsed_ms']} ms"
    )
    print("-" * 68)
    if not report["results"]:
        print("No matching sections found.")
        return
    for idx, r in enumerate(report["results"], start=1):
        date_str = f" | date={r['doc_date']}" if r.get("doc_date") else ""
        print(f"{idx}. [{r['score']:.3f}] {r['path']}:{r['start_line']}-{r['end_line']} ({r['doc_kind']}{date_str})")
        print(f"   Title  : {r['title']}  >  {r['heading']}")
        print(f"   Source : {r['authority_note']}")
        if r.get("exact_id_matches"):
            print(f"   IDs    : {', '.join(r['exact_id_matches'])}")
        print(f"   Snippet: {r['snippet']}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = (args.root or META_DIR.parent).resolve()

    if args.status:
        try:
            st = inspect_index_status(root)
        except SearchError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(st, indent=2, sort_keys=True))
        else:
            for k, v in st.items():
                print(f"{k}: {v}")
        return 0

    query_str = " ".join(args.query).strip()
    if not query_str:
        parser.error("A non-empty search query is required unless --status is given.")

    try:
        report = perform_search(
            root,
            query_str,
            area=args.area,
            limit=args.limit,
            engine=args.engine,
            rebuild=args.rebuild,
            verify_hashes=args.verify_hashes,
        )
    except SearchError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_human(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
