#!/usr/bin/env python3
"""SecondBrain Unified Health & Integrity Audit Engine.

Clean-room Python 3.11+ stdlib implementation verifying:
- Safe file inventory, staged-index/gitlink auditing, and sensitive/nested-repo exclusions
- Required baseline files, `@./` imports, symlink parity, and routing table
- Merge conflict markers and unmerged Git index entries
- Repo-relative `[[wikilink]]` and relative Markdown link targets (rejecting decoded NULs)
- Bidirectional `memory/MEMORY.md` index integrity using canonical target resolution
- `skills/lessons.md` promotion/disposition integrity (requiring real local regular files)
- `constraints.md` unique HC IDs and fail-closed worktree + staged `constraints-log.md` guard
- Portable `state/config.json` and optional `state/workspace.json` schema validation
- `.gitignore` precedence (`--no-index`), checkpoint remote safety (with quoted options), and redacted origin advisory
- Plaintext secret hygiene across working tree and staged Git blobs (including `_meta/brain-health.py` and YAML sequences)
- `.agents/skills/` adapter validation and startup context UTF-8 byte advisory
- Unspoofable capability contract checks for Phases 3B–3D (`--release` strict mode)
"""

from __future__ import annotations
import argparse
import ast
import collections
import hashlib
import html.parser
import importlib.util
import json
import os
import posixpath
import re
import sqlite3
import subprocess
import sys
import tempfile
import types
import urllib.parse
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True
_META_DIR = Path(__file__).resolve().parent
if str(_META_DIR) not in sys.path:
    sys.path.insert(0, str(_META_DIR))

import brain_common as bc  # noqa: E402

REQUIRED_FILES = (
    "AGENTS.md",
    "constraints.md",
    "constraints-log.md",
    "README.md",
    ".gitignore",
    "memory/MEMORY.md",
    "skills/lessons.md",
    "skills/rituals/checkpoint.md",
    "skills/rituals/health.md",
    "skills/rituals/brain-upgrade.md",
    "state/config.json",
)

EXPECTED_ADAPTERS = (
    (".agents/skills/brain-checkpoint/SKILL.md", "brain-checkpoint", "skills/rituals/checkpoint.md"),
    (".agents/skills/brain-health/SKILL.md", "brain-health", "skills/rituals/health.md"),
    (".agents/skills/brain-upgrade/SKILL.md", "brain-upgrade", "skills/rituals/brain-upgrade.md"),
)

STARTUP_ADVISORY_BYTES = 32_768
STARTUP_WARNING_BYTES = 65_536
# Bounded per-test-module execution timeout (seconds) for `--release` behavioral verification.
# Sized to accommodate multi-fixture Git transaction suites (test_checkpoint.py ~472s on
# Python 3.15.2 with post-checkpoint dashboard refresh) with headroom while keeping release
# validation strictly bounded; timeouts remain explicit blocking failures.
RELEASE_TEST_SUITE_TIMEOUT_SEC = 900

TEXT_EXTENSIONS = frozenset(
    {".md", ".py", ".json", ".yml", ".yaml", ".txt", ".html", ".htm", ".toml", ".ini", ".cfg", ".sh"}
)

WIKILINK_RE = re.compile(r"\[\[([^\[\]\n]+)\]\]")
MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\n]+)\)")
LESSON_HEADING_RE = re.compile(r"^###\s+(\d{4}-\d{2}-\d{2})\s+(?:—|–|-)\s+\S")
PROMOTED_RE = re.compile(r"^\s*-\s*\*\*Promoted to:\*\*\s*(.+)$")
DISPOSITION_RE = re.compile(r"^\s*-\s*\*\*Disposition:\*\*\s*`?ledger-only`?\b", re.IGNORECASE)
HC_ID_RE = re.compile(r"^\s*-\s*\*\*(HC-\d+)\b")
LOG_ENTRY_RE = re.compile(r"^\s*-\s*\*\*(\d{4}-\d{2}-\d{2}):\*\*\s+\S")
HEX64_RE = re.compile(r"\A[0-9a-f]{64}\Z")

CONFLICT_LINE_RE = re.compile(r"^(?:<{7}(?:\s|$)|={7}$|>{7}(?:\s|$))")

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("provider_api_key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
)

QUOTED_ASSIGNMENT_SECRET_RE = re.compile(
    r"(?i)(?:^|[\s,{])['\"]?(?:password|passwd|api_key|apikey|secret_key|access_token|private_token|client_secret|bearer_token)['\"]?\s*[:=]\s*['\"]([^'\"\s]{8,})['\"]"
)
UNQUOTED_YAML_ENV_SECRET_RE = re.compile(
    r"(?i)^\s*(?:-\s+|export\s+)?(?:password|passwd|api_key|apikey|secret_key|access_token|private_token|client_secret|bearer_token)\s*[:=]\s*([^\s'\"`#;,{}()\[\]]{8,})\s*(?:#.*)?$"
)
PLACEHOLDER_VALUE_RE = re.compile(
    r"(?i)^(?:<[^>]+>|\[[^\]]+\]|\$\{[^}]+\}|\$[A-Z0-9_]+|your[_-]|example|changeme|placeholder|redacted|dummy|fake|test[_-]|x{4,}|0{4,}|not[_-]?set|null|none|true|false)$"
)

GIT_SUBCOMMANDS_REMOTE = frozenset({"push", "pull", "fetch", "rebase"})
PROHIBITION_RE = re.compile(r"\b(?:never|do not|don't|forbid|prohibit|must not)\b", re.IGNORECASE)
def _tokenize_shell_segments(line: str) -> list[list[str]]:
    """Split a shell command line into unquoted `;`/`|`/`&` segments preserving quote & word boundaries.

    - Inside single or double quotes, `;`, `|`, `&`, `#`, and spaces are literal word characters.
    - Outside quotes, `#` begins a comment ONLY at the start of a word (POSIX shell rule),
      so `dir#name` remains a single word rather than commenting out the rest of the line.
    """
    cleaned = line.replace("`", " ")
    segments: list[list[str]] = [[]]
    buf: list[str] = []
    in_word = False
    in_single = False
    in_double = False
    escaped = False
    n = len(cleaned)
    i = 0

    def _flush_word() -> None:
        nonlocal in_word
        if in_word:
            segments[-1].append("".join(buf))
            buf.clear()
            in_word = False

    while i < n:
        ch = cleaned[i]
        if escaped:
            buf.append(ch)
            in_word = True
            escaped = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            else:
                buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\":
                if i + 1 < n and cleaned[i + 1] in ('"', "\\", "$", "`"):
                    buf.append(cleaned[i + 1])
                    i += 2
                    continue
                buf.append(ch)
            elif ch == '"':
                in_double = False
            else:
                buf.append(ch)
            i += 1
            continue

        if ch == "\\":
            escaped = True
            in_word = True
            i += 1
            continue
        if ch == "'":
            in_single = True
            in_word = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            in_word = True
            i += 1
            continue
        if ch == "#" and not in_word:
            break
        if ch.isspace():
            _flush_word()
            i += 1
            continue
        if ch in (";", "|", "&"):
            _flush_word()
            if segments[-1]:
                segments.append([])
            if ch in ("|", "&") and i + 1 < n and cleaned[i + 1] == ch:
                i += 2
            else:
                i += 1
            continue
        buf.append(ch)
        in_word = True
        i += 1

    _flush_word()
    return [seg for seg in segments if seg]


def _contains_git_remote_command(line: str) -> bool:
    """Detect `git [global options...] push|pull|fetch|rebase`, honoring POSIX shell quoting."""
    for tokens in _tokenize_shell_segments(line):
        for idx, tok in enumerate(tokens):
            if tok.lower() != "git":
                continue
            i = idx + 1
            while i < len(tokens):
                t = tokens[i]
                low = t.lower()
                if low in GIT_SUBCOMMANDS_REMOTE:
                    return True
                if t in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--exec-path"):
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
    return False


class _DashboardHTMLInspector(html.parser.HTMLParser):
    """Inspect real HTML elements (ignoring comments) for snapshot markers and forbidden scripts."""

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


def _is_trivial_function_body(func: ast.FunctionDef) -> bool:
    """Return True if a function body contains only docstring/pass/Ellipsis/trivial constant return."""
    stmts = list(func.body)
    if stmts and isinstance(stmts[0], ast.Expr) and isinstance(stmts[0].value, ast.Constant) and isinstance(stmts[0].value.value, str):
        stmts = stmts[1:]
    if not stmts:
        return True
    for stmt in stmts:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
            continue
        if isinstance(stmt, ast.Return):
            val = stmt.value
            if val is None or isinstance(val, ast.Constant):
                continue
            if isinstance(val, (ast.List, ast.Tuple, ast.Set)) and not val.elts:
                continue
            if isinstance(val, ast.Dict) and not val.keys:
                continue
        return False
    return True


def _collect_ast_imports(tree: ast.Module) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".", 1)[0])
    return imported


@dataclass(frozen=True)
class Finding:
    check: str
    severity: str  # "blocking" | "advisory" | "pending_phase"
    path: str
    message: str
    line: int | None = None


class HealthAuditor:
    """Runs SecondBrain workspace integrity, wiring, staged-blob, and readiness checks."""

    def __init__(
        self,
        root: Path,
        *,
        mode: str = "quick",
        release: bool = False,
        staged_scope: bool = False,
        portable_only: bool = False,
        suppress_engine_drift: bool = False,
    ) -> None:
        self.root = root.resolve(strict=True)
        self.mode = mode
        self.release = release
        self.staged_scope = staged_scope
        self.portable_only = portable_only
        self.suppress_engine_drift = suppress_engine_drift
        self.findings: list[Finding] = []
        self.startup_bytes: dict[str, int] = {}
        self.workspace_status: str = "unknown"
        self.workspace_id: str | None = None
        self.inventory: bc.InventoryResult | None = None
        self.runtime_probes: dict[str, Any] = {}
        self.search_status: dict[str, Any] = {}
        self.session_checkpoint_status: dict[str, Any] = {}
        self.dashboard_status: dict[str, Any] = {}
        self.manifest_status: dict[str, Any] = {}
        self.config: dict[str, Any] | None = None
        self._is_git_repo = os.path.lexists(self.root / ".git")
        self._candidate_index_modes: dict[str, str] | None = None
        self._candidate_materialize_td: tempfile.TemporaryDirectory[str] | None = None

    def _ensure_materialized_candidate_root(self) -> Path:
        """Materialize the exact candidate Git index tree into an ephemeral /tmp dir for `--staged-scope --release`."""
        assert self._candidate_index_modes is not None
        if self._candidate_materialize_td is not None:
            return Path(self._candidate_materialize_td.name)
        td = tempfile.TemporaryDirectory(prefix="sb_cand_release_")
        self._candidate_materialize_td = td
        dest_root = Path(td.name)
        for rel_p, mode in sorted(self._candidate_index_modes.items()):
            if mode not in ("100644", "100755", "120000"):
                continue
            blob_p = bc.git_run(self.root, ["show", f":{rel_p}"], read_only=True)
            if blob_p.returncode != 0:
                continue
            out_p = dest_root / rel_p
            out_p.parent.mkdir(parents=True, exist_ok=True)
            if mode == "120000":
                try:
                    out_p.symlink_to(blob_p.stdout.decode("utf-8"))
                except (OSError, UnicodeDecodeError):
                    pass
            else:
                out_p.write_bytes(blob_p.stdout)
                if mode == "100755":
                    try:
                        out_p.chmod(0o755)
                    except OSError:
                        pass
        return dest_root

    def _check_candidate_ignores(self, probes: tuple[str, ...] | list[str]) -> tuple[set[str] | None, str | None]:
        """Evaluate `probes` against the exact candidate `.gitignore` tree (with no template leakage,
        source `info/exclude`, source effective `core.ignoreCase`, and source `core.excludesFile`)."""
        assert self._candidate_index_modes is not None
        with tempfile.TemporaryDirectory(prefix="sb_gi_probe_") as td_str:
            td = Path(td_str)
            init_p = bc.git_run(td, ["init", "-q", "--template="])
            if init_p.returncode != 0:
                return None, "Cannot initialize ephemeral ignore-probe repo"
            (td / ".git/info/exclude").unlink(missing_ok=True)
            excl_p = bc.git_run(self.root, ["rev-parse", "--git-path", "info/exclude"], read_only=True)
            if excl_p.returncode == 0:
                raw_ep = excl_p.stdout.decode("utf-8", errors="replace").strip()
                info_excl = Path(raw_ep) if os.path.isabs(raw_ep) else (self.root / raw_ep)
                if info_excl.is_file():
                    try:
                        (td / ".git/info").mkdir(parents=True, exist_ok=True)
                        (td / ".git/info/exclude").write_bytes(info_excl.read_bytes())
                    except OSError:
                        pass
            check_ignore_args: list[str] = []
            eff_ic = bc.git_run(self.root, ["config", "--type=bool", "--get", "core.ignoreCase"], read_only=True)
            if eff_ic.returncode == 0:
                ic_val = eff_ic.stdout.decode("utf-8", errors="replace").strip().lower()
                if ic_val in ("true", "false"):
                    check_ignore_args.extend(["-c", f"core.ignoreCase={ic_val}"])
            else:
                check_ignore_args.extend(["-c", "core.ignoreCase=false"])
            eff_excl = bc.git_run(
                self.root,
                ["config", "--type=path", "--null", "--get", "core.excludesFile"],
                read_only=True,
            )
            if eff_excl.returncode == 0:
                eff_val = (
                    eff_excl.stdout.split(b"\x00", 1)[0].decode("utf-8", errors="surrogateescape")
                    if eff_excl.stdout
                    else ""
                )
                if eff_val:
                    resolved_excl = eff_val if os.path.isabs(eff_val) else os.path.join(str(self.root), eff_val)
                    check_ignore_args.extend(["-c", f"core.excludesFile={resolved_excl}"])
                else:
                    check_ignore_args.extend(["-c", "core.excludesFile="])
            for rel_gi, mode_gi in sorted(self._candidate_index_modes.items()):
                if Path(rel_gi).name == ".gitignore" and mode_gi in ("100644", "100755"):
                    blob_p = bc.git_run(self.root, ["show", f":{rel_gi}"], read_only=True)
                    if blob_p.returncode == 0:
                        dst = td / rel_gi
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_bytes(blob_p.stdout)
            chk = bc.git_run(
                td,
                check_ignore_args + ["check-ignore", "--no-index", "--stdin", "-z"],
                stdin_bytes=("\x00".join(probes) + "\x00").encode("utf-8"),
                read_only=True,
            )
            if chk.returncode not in (0, 1):
                err = chk.stderr.decode("utf-8", errors="replace").strip()
                return None, f"Candidate ignore check failed: {err or chk.returncode}"
            ignored = {p for p in chk.stdout.decode("utf-8", errors="replace").split("\x00") if p}
            return ignored, None
    def add(
        self,
        check: str,
        severity: str,
        path: str,
        message: str,
        line: int | None = None,
    ) -> None:
        self.findings.append(Finding(check=check, severity=severity, path=path, message=message, line=line))

    def _read_text(self, rel_posix: str, check: str) -> str | None:
        try:
            full = bc.resolve_safe_path(
                self.root,
                rel_posix,
                allow_symlink_leaf=True,
                allow_symlink_dirs=False,
                strip_whitespace=False,
            )
        except bc.PathSafetyError as exc:
            self.add(check, "blocking", rel_posix, str(exc))
            return None
        if not full.exists():
            return None
        try:
            return full.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            self.add(check, "blocking", rel_posix, f"Unreadable UTF-8 file: {exc}")
            return None

    def _has_head_commit(self) -> tuple[bool, str | None]:
        proc = bc.git_run(self.root, ["rev-parse", "--verify", "--quiet", "HEAD"], read_only=True)
        if proc.returncode == 0:
            return True, None
        sym = bc.git_run(self.root, ["symbolic-ref", "--quiet", "HEAD"], read_only=True)
        if sym.returncode == 0 and proc.returncode == 1 and not proc.stderr.strip():
            return False, None
        err = proc.stderr.decode("utf-8", errors="replace").strip() or f"exit {proc.returncode}"
        return False, f"Cannot inspect Git HEAD: {err}"

    def _index_modes(self) -> tuple[dict[str, str], str | None]:
        """Return `{path: git_mode}` from `git ls-files --stage -z` (stage 0 entries)."""
        if not self._is_git_repo:
            return {}, None
        proc = bc.git_run(self.root, ["ls-files", "--stage", "-z"], read_only=True)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            return {}, f"Cannot inspect Git index stages: {err or proc.returncode}"
        modes: dict[str, str] = {}
        for item in proc.stdout.split(b"\x00"):
            if not item or b"\t" not in item:
                continue
            meta, raw_path = item.split(b"\t", 1)
            meta_parts = meta.decode("utf-8", errors="replace").split()
            if not meta_parts:
                continue
            mode = meta_parts[0]
            path = raw_path.decode("utf-8", errors="replace")
            modes[path] = mode
        return modes, None

    def _staged_active_entries(self) -> tuple[list[tuple[str, str]], str | None]:
        """Return sorted `(path, mode)` pairs staged as Added/Modified/Copied/Renamed/Typechange."""
        if not self._is_git_repo:
            return [], None
        has_head, head_err = self._has_head_commit()
        if head_err is not None:
            return [], head_err
        modes, modes_err = self._index_modes()
        if modes_err is not None:
            return [], modes_err

        if has_head:
            args = ["diff", "--cached", "--name-status", "-z", "--diff-filter=ACMTR"]
            proc = bc.git_run(self.root, args, read_only=True)
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                return [], f"Cannot inspect staged Git entries: {err or proc.returncode}"
            tokens = [t.decode("utf-8", errors="replace") for t in proc.stdout.split(b"\x00") if t]
            paths: list[str] = []
            i = 0
            while i < len(tokens):
                status = tokens[i]
                if status.startswith(("R", "C")) and i + 2 < len(tokens):
                    paths.append(tokens[i + 2])
                    i += 3
                elif i + 1 < len(tokens):
                    paths.append(tokens[i + 1])
                    i += 2
                else:
                    i += 1
            return [(p, modes.get(p, "100644")) for p in sorted(set(paths))], None

        return [(p, modes[p]) for p in sorted(modes)], None

    def _staged_deleted_entries(self) -> tuple[list[str], str | None]:
        """Return sorted repo-relative paths staged for deletion relative to HEAD."""
        if not self._is_git_repo:
            return [], None
        has_head, head_err = self._has_head_commit()
        if head_err is not None:
            return [], head_err
        if not has_head:
            return [], None
        proc = bc.git_run(
            self.root,
            ["diff", "--cached", "--no-renames", "--name-only", "-z", "--diff-filter=D"],
            read_only=True,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            return [], f"Cannot inspect staged Git deletions: {err or proc.returncode}"
        deleted = [t.decode("utf-8", errors="replace") for t in proc.stdout.split(b"\x00") if t]
        return sorted(set(deleted)), None

    def _load_ledger_validator(
        self,
    ) -> tuple[types.ModuleType | None, types.ModuleType | None, str | None, str]:
        """Coherently load `_meta/brain_common.py` and `_meta/session-ledger.py` from the same source layer.

        In `--staged-scope`, loads BOTH modules exclusively from the candidate Git index blobs so staged
        `session-ledger.py` never silently imports unstaged worktree `brain_common.py`. In ordinary
        workspace checks, loads BOTH modules from verified regular worktree files under `self.root`.
        Restores `sys.modules['brain_common']` (preserving absent vs. `None` entries) and the
        original `sys.path` object/contents so loader state does not leak into the host interpreter
        (state hygiene only, not a security sandbox).
        """
        common_rel = "_meta/brain_common.py"
        ledger_rel = "_meta/session-ledger.py"

        if self.staged_scope:
            if self._candidate_index_modes is None:
                return None, None, f"Cannot load candidate {ledger_rel}: candidate Git index is unavailable", ledger_rel
            cand_c_mode = self._candidate_index_modes.get(common_rel)
            if cand_c_mode not in ("100644", "100755"):
                return None, None, f"Candidate {common_rel} is missing or not a regular file in index", common_rel
            cand_l_mode = self._candidate_index_modes.get(ledger_rel)
            if cand_l_mode not in ("100644", "100755"):
                return None, None, f"Candidate {ledger_rel} is missing or not a regular file in index", ledger_rel
            common_src = self._read_candidate_text(common_rel, "portable_state_schema")
            if common_src is None:
                return None, None, f"Candidate {common_rel} is unreadable", common_rel
            ledger_src = self._read_candidate_text(ledger_rel, "portable_state_schema")
            if ledger_src is None:
                return None, None, f"Candidate {ledger_rel} is unreadable", ledger_rel
            common_file = str(self.root / common_rel)
            ledger_file = str(self.root / ledger_rel)
            prefix_label = "candidate "
        else:
            try:
                common_script = bc.resolve_safe_path(
                    self.root, common_rel, allow_symlink_leaf=False, allow_symlink_dirs=False
                )
            except bc.PathSafetyError as exc:
                return None, None, str(exc), common_rel
            if not common_script.is_file():
                return None, None, f"Missing {common_rel} validator dependency", common_rel
            try:
                ledger_script = bc.resolve_safe_path(
                    self.root, ledger_rel, allow_symlink_leaf=False, allow_symlink_dirs=False
                )
            except bc.PathSafetyError as exc:
                return None, None, str(exc), ledger_rel
            if not ledger_script.is_file():
                return None, None, f"Missing {ledger_rel} validator", ledger_rel
            try:
                common_src = common_script.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                return None, None, f"Unreadable {common_rel}: {exc}", common_rel
            try:
                ledger_src = ledger_script.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                return None, None, f"Unreadable {ledger_rel}: {exc}", ledger_rel
            common_file = str(common_script)
            ledger_file = str(ledger_script)
            prefix_label = ""

        mod_name = f"_health_session_ledger_{bc.sha256_bytes(ledger_src.encode('utf-8'))[:16]}"
        had_prev_bc = "brain_common" in sys.modules
        prev_bc = sys.modules.get("brain_common")
        prev_sys_path_obj = sys.path
        prev_sys_path_items = list(sys.path)
        stage_rel = common_rel
        try:
            cand_bc = types.ModuleType("brain_common")
            cand_bc.__file__ = common_file
            sys.modules["brain_common"] = cand_bc
            exec(compile(common_src, common_rel, "exec"), cand_bc.__dict__)

            stage_rel = ledger_rel
            mod = types.ModuleType(mod_name)
            mod.__file__ = ledger_file
            sys.modules[mod_name] = mod
            exec(compile(ledger_src, ledger_rel, "exec"), mod.__dict__)
            return mod, cand_bc, None, ledger_rel
        except Exception as exc:
            return None, None, f"Failed to load {prefix_label}{stage_rel}: {exc}", stage_rel
        finally:
            sys.modules.pop(mod_name, None)
            if had_prev_bc:
                sys.modules["brain_common"] = prev_bc
            else:
                sys.modules.pop("brain_common", None)
            prev_sys_path_obj[:] = prev_sys_path_items
            sys.path = prev_sys_path_obj

    def check_portable_state_and_config(self) -> None:
        if self.staged_scope and self._is_git_repo:
            modes, modes_err = self._index_modes()
            if modes_err is not None:
                self.add("inventory_integrity", "blocking", ".", modes_err)
            else:
                self._candidate_index_modes = modes

        if self.staged_scope:
            if self._candidate_index_modes is None:
                self.config = None
                self.workspace_status = "invalid"
                self.workspace_id = None
                self.add(
                    "portable_state_schema",
                    "blocking",
                    ".",
                    "Cannot audit portable state in staged scope: candidate Git index is unavailable",
                )
                return
            if bc.CONFIG_REL_PATH not in self._candidate_index_modes:
                self.config = None
                self.add("portable_state_schema", "blocking", bc.CONFIG_REL_PATH, f"Missing {bc.CONFIG_REL_PATH} in candidate commit index")
            else:
                cfg_p = bc.git_run(self.root, ["show", f":{bc.CONFIG_REL_PATH}"], read_only=True)
                if cfg_p.returncode != 0:
                    self.config = None
                    self.add("portable_state_schema", "blocking", bc.CONFIG_REL_PATH, "Cannot read indexed state/config.json")
                else:
                    try:
                        cfg_data = json.loads(cfg_p.stdout.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        self.config = None
                        self.add("portable_state_schema", "blocking", bc.CONFIG_REL_PATH, f"Cannot parse indexed {bc.CONFIG_REL_PATH}: {exc}")
                    else:
                        cfg_errs = bc.validate_config(cfg_data)
                        if cfg_errs:
                            self.config = None
                            for err in cfg_errs:
                                self.add("portable_state_schema", "blocking", bc.CONFIG_REL_PATH, f"{err} (staged Git blob)")
                        else:
                            self.config = cfg_data
            if bc.WORKSPACE_REL_PATH not in self._candidate_index_modes:
                self.workspace_status = "uninitialized_starter"
                self.workspace_id = None
            else:
                ws_p = bc.git_run(self.root, ["show", f":{bc.WORKSPACE_REL_PATH}"], read_only=True)
                if ws_p.returncode != 0:
                    self.workspace_status = "invalid"
                    self.add("portable_state_schema", "blocking", bc.WORKSPACE_REL_PATH, "Cannot read indexed state/workspace.json")
                else:
                    try:
                        ws_data = json.loads(ws_p.stdout.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        self.workspace_status = "invalid"
                        self.add("portable_state_schema", "blocking", bc.WORKSPACE_REL_PATH, f"Cannot parse indexed {bc.WORKSPACE_REL_PATH}: {exc}")
                    else:
                        ws_id, ws_errs = bc.validate_workspace(ws_data)
                        if ws_errs:
                            self.workspace_status = "invalid"
                            for err in ws_errs:
                                self.add("portable_state_schema", "blocking", bc.WORKSPACE_REL_PATH, f"{err} (staged Git blob)")
                        else:
                            self.workspace_status = "initialized"
                            self.workspace_id = ws_id
        else:
            config, cfg_errors = bc.load_config(self.root)
            self.config = config
            for err in cfg_errors:
                self.add("portable_state_schema", "blocking", bc.CONFIG_REL_PATH, err)

            ws_id, ws_errors = bc.load_workspace(self.root)
            if ws_errors:
                self.workspace_status = "invalid"
                for err in ws_errors:
                    self.add("portable_state_schema", "blocking", bc.WORKSPACE_REL_PATH, err)
            elif ws_id is None:
                self.workspace_status = "uninitialized_starter"
            else:
                self.workspace_status = "initialized"
                self.workspace_id = ws_id

            if self._is_git_repo:
                staged_active, _ = self._staged_active_entries()
                staged_paths = {p for p, _ in staged_active}
                if bc.CONFIG_REL_PATH in staged_paths:
                    sp = bc.git_run(self.root, ["show", f":{bc.CONFIG_REL_PATH}"], read_only=True)
                    if sp.returncode == 0:
                        try:
                            s_errs = bc.validate_config(json.loads(sp.stdout.decode("utf-8")))
                        except (UnicodeDecodeError, ValueError) as exc:
                            s_errs = [f"Cannot parse staged {bc.CONFIG_REL_PATH}: {exc}"]
                        for err in s_errs:
                            self.add("portable_state_schema", "blocking", bc.CONFIG_REL_PATH, f"{err} (staged Git blob)")
                if bc.WORKSPACE_REL_PATH in staged_paths:
                    sp = bc.git_run(self.root, ["show", f":{bc.WORKSPACE_REL_PATH}"], read_only=True)
                    if sp.returncode == 0:
                        try:
                            _, s_errs = bc.validate_workspace(json.loads(sp.stdout.decode("utf-8")))
                        except (UnicodeDecodeError, ValueError) as exc:
                            s_errs = [f"Cannot parse staged {bc.WORKSPACE_REL_PATH}: {exc}"]
                        for err in s_errs:
                            self.add("portable_state_schema", "blocking", bc.WORKSPACE_REL_PATH, f"{err} (staged Git blob)")

        ledger_rel = "_meta/session-ledger.py"
        ledger_mod, ledger_bc_mod, ledger_load_err, ledger_err_path = self._load_ledger_validator()
        receipt_validator: Any = None
        observation_validator: Any = None
        if ledger_mod is None:
            self.add(
                "portable_state_schema",
                "blocking",
                ledger_err_path,
                f"Session ledger validator unavailable: {ledger_load_err or 'session-ledger validator unavailable'}",
            )
        else:
            rv = getattr(ledger_mod, "validate_receipt_payload", None)
            ov = getattr(ledger_mod, "validate_observation_payload", None)
            if callable(rv):
                receipt_validator = rv
            else:
                self.add(
                    "portable_state_schema",
                    "blocking",
                    ledger_rel,
                    "Session ledger validator must export callable validate_receipt_payload",
                )
            if callable(ov):
                observation_validator = ov
            else:
                self.add(
                    "portable_state_schema",
                    "blocking",
                    ledger_rel,
                    "Session ledger validator must export callable validate_observation_payload",
                )

        def _validate_state_blob(
            sub_rel: str,
            entry_rel: str,
            stem: str,
            raw_bytes: bytes,
            *,
            context: str = "",
        ) -> None:
            sfx = f" ({context})" if context else ""
            try:
                payload = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                self.add("portable_state_schema", "blocking", entry_rel, f"Invalid JSON state record{sfx}: {exc}")
                return
            if not isinstance(payload, dict):
                self.add("portable_state_schema", "blocking", entry_rel, f"State record must be a JSON object{sfx}")
                return
            if self.workspace_id is None and self.workspace_status == "uninitialized_starter":
                self.add(
                    "portable_state_schema",
                    "blocking",
                    entry_rel,
                    f"Portable session record exists while state/workspace.json is absent{sfx}",
                )
            elif self.workspace_id and payload.get("workspace_id") not in (None, self.workspace_id):
                self.add(
                    "portable_state_schema",
                    "blocking",
                    entry_rel,
                    f"Conflicting workspace_id in state record relative to state/workspace.json{sfx}",
                )
                return
            if not HEX64_RE.match(stem):
                self.add(
                    "portable_state_schema",
                    "blocking",
                    entry_rel,
                    f"Portable session record filename must be a 64-hex SHA-256 digest (<sha256>.json){sfx}",
                )
                return
            if ledger_mod is None:
                self.add(
                    "portable_state_schema",
                    "blocking",
                    entry_rel,
                    f"Cannot validate portable session record schema{sfx}: {ledger_load_err or 'session-ledger validator unavailable'}",
                )
                return
            validator = receipt_validator if sub_rel == bc.SESSION_REVIEWS_REL_DIR else observation_validator
            validator_name = (
                "validate_receipt_payload" if sub_rel == bc.SESSION_REVIEWS_REL_DIR else "validate_observation_payload"
            )
            if validator is None:
                self.add(
                    "portable_state_schema",
                    "blocking",
                    entry_rel,
                    f"Session ledger validator lacks callable {validator_name}{sfx}",
                )
                return
            had_prev_bc = "brain_common" in sys.modules
            prev_bc = sys.modules.get("brain_common")
            prev_sys_path_obj = sys.path
            prev_sys_path_items = list(sys.path)
            try:
                if ledger_bc_mod is not None:
                    sys.modules["brain_common"] = ledger_bc_mod
                _, _, errs = validator(
                    raw_bytes,
                    expected_digest=stem,
                    expected_workspace_id=self.workspace_id,
                )
            except Exception as exc:
                self.add(
                    "portable_state_schema",
                    "blocking",
                    entry_rel,
                    f"Session ledger validator raised error during {validator_name}{sfx}: {exc}",
                )
                return
            finally:
                if had_prev_bc:
                    sys.modules["brain_common"] = prev_bc
                else:
                    sys.modules.pop("brain_common", None)
                prev_sys_path_obj[:] = prev_sys_path_items
                sys.path = prev_sys_path_obj
            for err in errs:
                self.add("portable_state_schema", "blocking", entry_rel, f"{err}{sfx}")

        def _validate_indexed_state_dir(sub_rel: str, idx_modes: dict[str, str], *, require_entries: bool) -> None:
            if sub_rel in idx_modes:
                self.add("portable_state_schema", "blocking", sub_rel, f"{sub_rel} must be a regular directory")
            prefix_dir = f"{sub_rel}/"
            matched = [(spath, mode) for spath, mode in sorted(idx_modes.items()) if spath.startswith(prefix_dir)]
            if require_entries and not matched:
                self.add(
                    "portable_state_schema",
                    "blocking",
                    sub_rel,
                    f"Missing required state directory entries in candidate index: {sub_rel}",
                )
                return
            for spath, mode in matched:
                rel_under = spath[len(prefix_dir) :]
                if "/" in rel_under:
                    self.add(
                        "portable_state_schema",
                        "blocking",
                        spath,
                        f"Nested path under {sub_rel}/ is forbidden; portable records must be direct children",
                    )
                    continue
                if rel_under == ".gitkeep":
                    if mode not in ("100644", "100755"):
                        self.add(
                            "portable_state_schema",
                            "blocking",
                            spath,
                            "Indexed state directory entry may contain only .gitkeep or regular .json records",
                        )
                    continue
                if mode not in ("100644", "100755") or Path(spath).suffix != ".json":
                    self.add(
                        "portable_state_schema",
                        "blocking",
                        spath,
                        "Indexed state directory entry may contain only .gitkeep or regular .json records",
                    )
                    continue
                blob_p = bc.git_run(self.root, ["show", f":{spath}"], read_only=True)
                if blob_p.returncode != 0:
                    self.add(
                        "portable_state_schema",
                        "blocking",
                        spath,
                        "Cannot read indexed portable state blob from Git index",
                    )
                    continue
                _validate_state_blob(sub_rel, spath, Path(spath).stem, blob_p.stdout, context="staged Git blob")

        if self.staged_scope and self._candidate_index_modes is not None:
            for sub_rel in (bc.SESSION_REVIEWS_REL_DIR, bc.SESSION_OBSERVATIONS_REL_DIR):
                _validate_indexed_state_dir(sub_rel, self._candidate_index_modes, require_entries=True)
        else:
            idx_modes: dict[str, str] | None = None
            idx_err: str | None = None
            if self._is_git_repo:
                idx_modes, idx_err = self._index_modes()
            for sub_rel in (bc.SESSION_REVIEWS_REL_DIR, bc.SESSION_OBSERVATIONS_REL_DIR):
                try:
                    sub_dir = bc.resolve_safe_path(
                        self.root,
                        sub_rel,
                        allow_symlink_leaf=False,
                        allow_symlink_dirs=False,
                    )
                except bc.PathSafetyError as exc:
                    self.add("portable_state_schema", "blocking", sub_rel, str(exc))
                    continue
                if not sub_dir.exists():
                    self.add("portable_state_schema", "blocking", sub_rel, f"Missing required state directory: {sub_rel}")
                    continue
                if not sub_dir.is_dir():
                    self.add("portable_state_schema", "blocking", sub_rel, f"{sub_rel} must be a regular directory")
                    continue
                try:
                    entries = sorted(sub_dir.iterdir(), key=lambda p: p.name)
                except OSError as exc:
                    self.add("portable_state_schema", "blocking", sub_rel, f"Cannot read directory: {exc}")
                    continue
                for entry in entries:
                    entry_rel = f"{sub_rel}/{entry.name}"
                    if entry.name == ".gitkeep":
                        continue
                    if self.portable_only and entry_rel not in (idx_modes or {}):
                        if self._is_git_repo:
                            ign_p = bc.git_run(self.root, ["check-ignore", "--no-index", "-q", entry_rel], read_only=True)
                            if ign_p.returncode == 0:
                                continue
                        elif bc.is_sensitive_path(entry_rel):
                            continue
                    try:
                        safe_entry = bc.resolve_safe_path(
                            self.root,
                            entry_rel,
                            allow_symlink_leaf=False,
                            allow_symlink_dirs=False,
                        )
                    except bc.PathSafetyError as exc:
                        self.add("portable_state_schema", "blocking", entry_rel, str(exc))
                        continue
                    if not safe_entry.is_file() or safe_entry.suffix != ".json":
                        self.add(
                            "portable_state_schema",
                            "blocking",
                            entry_rel,
                            "State directory may contain only .gitkeep or regular .json records",
                        )
                        continue
                    try:
                        raw_bytes = safe_entry.read_bytes()
                    except OSError as exc:
                        self.add("portable_state_schema", "blocking", entry_rel, f"Unreadable state record: {exc}")
                        continue
                    _validate_state_blob(sub_rel, entry_rel, safe_entry.stem, raw_bytes)
                if self._is_git_repo:
                    if idx_err is not None:
                        self.add("portable_state_schema", "blocking", sub_rel, idx_err)
                    elif idx_modes is not None:
                        _validate_indexed_state_dir(sub_rel, idx_modes, require_entries=False)
    def check_inventory(self) -> None:
        if self._is_git_repo:
            prom = bc.git_run(self.root, ["config", "--get-regexp", r"^remote\..*\.promisor$"], read_only=True)
            ext_pc = bc.git_run(self.root, ["config", "--get", "extensions.partialClone"], read_only=True)
            if (ext_pc.returncode == 0 and ext_pc.stdout.strip()) or (
                prom.returncode == 0 and b"true" in prom.stdout.lower()
            ):
                has_head, _ = self._has_head_commit()
                if has_head:
                    miss = bc.git_run(self.root, ["rev-list", "--objects", "--missing=print", "HEAD"], read_only=True)
                    if miss.returncode != 0 or any(
                        ln.startswith(b"?") for ln in miss.stdout.splitlines()
                    ):
                        self.add(
                            "inventory_integrity",
                            "blocking",
                            ".git",
                            "Partial Git clone has missing promisor objects; offline health inspection cannot verify full repository",
                        )
            if self.staged_scope and self._candidate_index_modes is None:
                modes, modes_err = self._index_modes()
                if modes_err is not None:
                    self.add("inventory_integrity", "blocking", ".", modes_err)
                else:
                    self._candidate_index_modes = modes
        extra_deny: tuple[str, ...] = ()
        if self.config and isinstance(self.config.get("checkpoint"), dict):
            extra_deny = tuple(self.config["checkpoint"].get("deny_prefixes", ()))
        inv = bc.discover_workspace_files(self.root, extra_deny_prefixes=extra_deny)
        self.inventory = inv
        if not inv.complete:
            for err in inv.errors:
                self.add("inventory_integrity", "blocking", ".", err)
            if not inv.errors:
                self.add("inventory_integrity", "blocking", ".", "Workspace file discovery was incomplete")
        # Accepted safety boundary: staged-scope content validation remains intentionally subject
        # to workspace-wide containment checks (rejecting escaping symlinks anywhere in the tree).
        for unsafe_path in inv.excluded_unsafe:
            self.add(
                "inventory_integrity",
                "blocking",
                unsafe_path,
                "Unsafe path or symlink escaping workspace root detected",
            )
        if inv.source == "git":
            reported_sensitive: set[str] = set()
            for sens in inv.excluded_sensitive:
                reported_sensitive.add(sens)
                self.add(
                    "inventory_integrity",
                    "blocking",
                    sens,
                    "Sensitive or machine-local path is tracked or not ignored by Git",
                )
            staged, staged_err = self._staged_active_entries()
            if staged_err is not None:
                self.add("inventory_integrity", "blocking", ".", staged_err)
            else:
                for spath, mode in staged:
                    if mode == "160000":
                        self.add(
                            "inventory_integrity",
                            "blocking",
                            spath,
                            "Staged Git submodule/gitlink (mode 160000) is forbidden; keep nested repos excluded",
                        )
                        continue
                    try:
                        norm = bc.normalize_rel_posix(spath, strip_whitespace=False, normalize_separators=False)
                    except bc.PathSafetyError as exc:
                        self.add("inventory_integrity", "blocking", spath, f"Unsafe staged path: {exc}")
                        continue
                    if norm not in reported_sensitive and bc.is_sensitive_path(norm, extra_deny):
                        self.add(
                            "inventory_integrity",
                            "blocking",
                            norm,
                            "Sensitive or machine-local path is staged in Git index (even if removed from worktree)",
                        )

    def check_required_files_and_imports(self) -> None:
        if self.staged_scope and self._candidate_index_modes is not None:
            for rel in REQUIRED_FILES:
                mode = self._candidate_index_modes.get(rel)
                if mode is None:
                    self.add("required_files", "blocking", rel, f"Missing required baseline file in candidate index: {rel}")
                    continue
                if mode not in ("100644", "100755"):
                    self.add(
                        "required_files",
                        "blocking",
                        rel,
                        f"Required baseline file must be a regular file in candidate index (got mode {mode}): {rel}",
                    )
                    continue
                size_p = bc.git_run(self.root, ["cat-file", "-s", f":{rel}"], read_only=True)
                if size_p.returncode != 0:
                    err = size_p.stderr.decode("utf-8", errors="replace").strip()
                    self.add("required_files", "blocking", rel, f"Cannot inspect candidate blob size: {err or size_p.returncode}")
                    continue
                try:
                    blob_size = int(size_p.stdout.decode("utf-8", errors="replace").strip())
                except ValueError:
                    blob_size = 0
                if blob_size == 0:
                    self.add("required_files", "blocking", rel, f"Required baseline file is empty in candidate index: {rel}")
        else:
            for rel in REQUIRED_FILES:
                try:
                    full = bc.resolve_safe_path(self.root, rel, allow_symlink_leaf=False, allow_symlink_dirs=False)
                except bc.PathSafetyError as exc:
                    self.add("required_files", "blocking", rel, str(exc))
                    continue
                if not full.is_file():
                    self.add("required_files", "blocking", rel, f"Missing required baseline file: {rel}")
                    continue
                try:
                    if full.stat().st_size == 0:
                        self.add("required_files", "blocking", rel, f"Required baseline file is empty: {rel}")
                except OSError as exc:
                    self.add("required_files", "blocking", rel, f"Cannot stat required file: {exc}")

            if self._is_git_repo:
                staged_deleted, del_err = self._staged_deleted_entries()
                if del_err is not None:
                    self.add("required_files", "blocking", ".", del_err)
                else:
                    for rel in REQUIRED_FILES:
                        if rel in staged_deleted:
                            self.add(
                                "required_files",
                                "blocking",
                                rel,
                                f"Required baseline file '{rel}' is staged for deletion in Git index",
                            )

        agents_text = self._read_candidate_text("AGENTS.md", "imports_wiring")
        if agents_text is None:
            return
        lines = [line.strip() for _, line in bc.iter_non_fenced_lines(agents_text)]
        for expected_import in ("@./constraints.md", "@./memory/MEMORY.md"):
            if expected_import not in lines:
                self.add(
                    "imports_wiring",
                    "blocking",
                    "AGENTS.md",
                    f"Missing required startup import line: {expected_import}",
                )
        lowered = agents_text.lower()
        if "literally" not in lowered and "fallback" not in lowered and "explicitly" not in lowered:
            self.add(
                "imports_wiring",
                "blocking",
                "AGENTS.md",
                "AGENTS.md must include manual-read fallback instructions when @ imports are not expanded",
            )

    def check_symlink_parity(self) -> None:
        if self.staged_scope and self._candidate_index_modes is not None:
            cand_areas = sorted(
                {
                    rel.split("/", 1)[0]
                    for rel, mode in self._candidate_index_modes.items()
                    if rel.endswith("/AGENTS.md")
                    and rel.count("/") == 1
                    and mode in ("100644", "100755")
                    and not rel.startswith(".")
                    and rel.split("/", 1)[0] not in bc.RESERVED_TOP_LEVEL_DIRS
                }
            )
            target_dir_rels = [""] + cand_areas
            for dir_rel in target_dir_rels:
                agents_rel = "AGENTS.md" if not dir_rel else f"{dir_rel}/AGENTS.md"
                agents_mode = self._candidate_index_modes.get(agents_rel)
                if agents_mode not in ("100644", "100755"):
                    self.add("symlink_parity", "blocking", agents_rel, f"Missing canonical context file in candidate index: {agents_rel}")
                    continue
                agents_bytes = self._read_candidate_text(agents_rel, "symlink_parity")
                for alias in ("CLAUDE.md", "GEMINI.md"):
                    alias_rel = alias if not dir_rel else f"{dir_rel}/{alias}"
                    alias_mode = self._candidate_index_modes.get(alias_rel)
                    if alias_mode is None:
                        self.add(
                            "symlink_parity",
                            "advisory",
                            alias_rel,
                            f"Missing optional alias symlink {alias_rel} -> AGENTS.md",
                        )
                        continue
                    if alias_mode == "120000":
                        resolved_rel, resolved_mode, escaped = self._resolve_indexed_raw_path(dir_rel, alias)
                        if escaped:
                            self.add(
                                "symlink_parity",
                                "blocking",
                                alias_rel,
                                f"Candidate symlink {alias_rel} escapes workspace root",
                            )
                        elif resolved_rel is None or resolved_mode not in ("100644", "100755"):
                            self.add(
                                "symlink_parity",
                                "blocking",
                                alias_rel,
                                f"Broken candidate symlink {alias_rel}",
                            )
                        elif resolved_rel != agents_rel:
                            self.add(
                                "symlink_parity",
                                "blocking",
                                alias_rel,
                                f"Candidate symlink {alias_rel} points to {resolved_rel}, expected {agents_rel}",
                            )
                    elif alias_mode in ("100644", "100755"):
                        alias_text = self._read_candidate_text(alias_rel, "symlink_parity")
                        if agents_bytes is not None and alias_text != agents_bytes:
                            self.add(
                                "symlink_parity",
                                "blocking",
                                alias_rel,
                                f"{alias_rel} is a diverged regular file copy in candidate index instead of a symlink to AGENTS.md",
                            )
                        else:
                            self.add(
                                "symlink_parity",
                                "advisory",
                                alias_rel,
                                f"{alias_rel} is a regular file copy (symlink preferred where supported)",
                            )
                    else:
                        self.add(
                            "symlink_parity",
                            "blocking",
                            alias_rel,
                            f"{alias_rel} has unsupported Git mode {alias_mode} in candidate index",
                        )
            return

        placeholder_modes: dict[str, str] = {}
        if os.name == "nt" and self._is_git_repo:
            symlinks = bc.git_run(self.root, ["config", "--bool", "--get", "core.symlinks"], read_only=True)
            if symlinks.returncode == 0 and symlinks.stdout.strip() == b"false":
                placeholder_modes, err = self._index_modes()
                if err is not None:
                    self.add("symlink_parity", "blocking", ".", err)
        areas = self.inventory.areas if self.inventory else []
        target_dirs = [Path(".")] + [Path(a) for a in areas]
        for rel_dir in target_dirs:
            dir_path = self.root / rel_dir
            agents_rel = "AGENTS.md" if rel_dir == Path(".") else f"{rel_dir.as_posix()}/AGENTS.md"
            agents_path = dir_path / "AGENTS.md"
            if not agents_path.is_file():
                self.add("symlink_parity", "blocking", agents_rel, f"Missing canonical context file: {agents_rel}")
                continue
            agents_bytes = self._read_text(agents_rel, "symlink_parity")
            for alias in ("CLAUDE.md", "GEMINI.md"):
                alias_rel = alias if rel_dir == Path(".") else f"{rel_dir.as_posix()}/{alias}"
                alias_path = dir_path / alias
                if not os.path.lexists(alias_path):
                    self.add(
                        "symlink_parity",
                        "advisory",
                        alias_rel,
                        f"Missing optional alias symlink {alias_rel} -> AGENTS.md",
                    )
                    continue
                if alias_path.is_symlink():
                    link_target = os.readlink(alias_path)
                    try:
                        resolved = alias_path.resolve(strict=True)
                    except OSError:
                        self.add(
                            "symlink_parity",
                            "blocking",
                            alias_rel,
                            f"Broken symlink {alias_rel} -> {link_target}",
                        )
                        continue
                    if not resolved.is_relative_to(self.root):
                        self.add(
                            "symlink_parity",
                            "blocking",
                            alias_rel,
                            f"Symlink {alias_rel} escapes workspace root ({link_target})",
                        )
                    elif resolved != agents_path.resolve(strict=True):
                        self.add(
                            "symlink_parity",
                            "blocking",
                            alias_rel,
                            f"Symlink {alias_rel} points to {link_target}, expected AGENTS.md",
                        )
                elif placeholder_modes.get(alias_rel) == "120000":
                    try:
                        fd, _ = bc.open_regular_within_root(self.root, alias_rel)
                        with os.fdopen(fd, "rb") as placeholder:
                            valid_placeholder = placeholder.read(len(b"AGENTS.md") + 1) == b"AGENTS.md"
                    except (bc.PathSafetyError, OSError):
                        valid_placeholder = False
                    if not valid_placeholder:
                        self.add("symlink_parity", "blocking", alias_rel,
                                 f"Invalid Git symlink placeholder {alias_rel}; expected exactly AGENTS.md")
                elif alias_path.is_file():
                    alias_text = self._read_text(alias_rel, "symlink_parity")
                    if agents_bytes is not None and alias_text != agents_bytes:
                        self.add(
                            "symlink_parity",
                            "blocking",
                            alias_rel,
                            f"{alias_rel} is a diverged regular file copy instead of a symlink to AGENTS.md",
                        )
                    else:
                        self.add(
                            "symlink_parity",
                            "advisory",
                            alias_rel,
                            f"{alias_rel} is a regular file copy (symlink preferred where supported)",
                        )
                else:
                    self.add("symlink_parity", "blocking", alias_rel, f"{alias_rel} is neither a symlink nor regular file")

    def _extract_routed_dirs(self, agents_text: str) -> set[str]:
        routed: set[str] = set()
        for _, line in bc.iter_non_fenced_lines(agents_text):
            for match in re.finditer(r"`([A-Za-z0-9_.-]+)(?:/[^`]*)?`", line):
                top = match.group(1).strip()
                if top:
                    routed.add(top)
        return routed

    def check_routing_table(self) -> None:
        agents_text = self._read_candidate_text("AGENTS.md", "routing_table")
        if agents_text is None:
            return
        routed = self._extract_routed_dirs(agents_text)
        ignored_top = {"local", "scratch", "secrets", "transcripts", "venv", "__pycache__", "node_modules"}
        if self.staged_scope and self._candidate_index_modes is not None:
            top_dirs = sorted(
                {
                    rel.split("/", 1)[0]
                    for rel in self._candidate_index_modes
                    if "/" in rel and not rel.split("/", 1)[0].startswith(".") and rel.split("/", 1)[0] not in ignored_top
                }
            )
            for name in top_dirs:
                if name not in routed:
                    self.add(
                        "routing_table",
                        "blocking",
                        f"{name}/",
                        f"Top-level folder '{name}/' in candidate index is not documented in AGENTS.md Routing Table",
                    )
            return
        if self.portable_only:
            inv_files = self.inventory.files if self.inventory else []
            top_dirs = sorted(
                {
                    rel.split("/", 1)[0]
                    for rel in inv_files
                    if "/" in rel
                    and rel != bc.DASHBOARD_REL_PATH
                    and not rel.startswith("_meta/tests/")
                    and not rel.split("/", 1)[0].startswith(".")
                    and rel.split("/", 1)[0] not in ignored_top
                }
            )
            for name in top_dirs:
                if name not in routed:
                    self.add(
                        "routing_table",
                        "blocking",
                        f"{name}/",
                        f"Top-level folder '{name}/' is not documented in AGENTS.md Routing Table",
                    )
            return
        try:
            children = sorted(self.root.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            self.add("routing_table", "blocking", ".", f"Cannot list workspace root: {exc}")
            return
        for entry in children:
            if not entry.is_dir() or entry.is_symlink():
                continue
            name = entry.name
            if name.startswith(".") or name in ignored_top:
                continue
            if os.path.lexists(entry / ".git"):
                continue
            if name not in routed:
                self.add(
                    "routing_table",
                    "blocking",
                    f"{name}/",
                    f"Top-level folder '{name}/' is not documented in AGENTS.md Routing Table",
                )
    def check_merge_conflicts(self) -> None:
        if self._is_git_repo:
            try:
                proc = bc.git_run(self.root, ["ls-files", "-u", "-z"], read_only=True)
                if proc.returncode != 0:
                    err = proc.stderr.decode("utf-8", errors="replace").strip()
                    self.add("merge_conflicts", "blocking", ".", f"Cannot inspect Git unmerged index: {err}")
                elif proc.stdout:
                    unmerged = sorted(
                        {
                            item.decode("utf-8", errors="replace").split("\t", 1)[-1]
                            for item in proc.stdout.split(b"\x00")
                            if item
                        }
                    )
                    for path in unmerged:
                        self.add("merge_conflicts", "blocking", path, "Unmerged Git index entry detected")
            except (OSError, subprocess.TimeoutExpired) as exc:
                self.add("merge_conflicts", "blocking", ".", f"Cannot inspect Git unmerged index: {exc}")

        if self.staged_scope and self._candidate_index_modes is not None:
            conflict_files = sorted(
                rel for rel, mode in self._candidate_index_modes.items() if mode in ("100644", "100755")
            )
        elif self.inventory:
            conflict_files = list(self.inventory.files)
        else:
            return
        for rel in conflict_files:
            if self.portable_only and (rel == bc.DASHBOARD_REL_PATH or rel.startswith("_meta/tests/")):
                continue
            suf = Path(rel).suffix.lower()
            if suf not in TEXT_EXTENSIONS and suf != "":
                continue
            if self.staged_scope and self._candidate_index_modes is not None:
                proc = bc.git_run(self.root, ["show", f":{rel}"], read_only=True)
                if proc.returncode != 0:
                    err = proc.stderr.decode("utf-8", errors="replace").strip()
                    self.add("merge_conflicts", "blocking", rel, f"Cannot read candidate indexed blob: {err or proc.returncode}")
                    continue
                if b"\x00" in proc.stdout:
                    continue
                try:
                    text = proc.stdout.decode("utf-8")
                except UnicodeDecodeError:
                    continue
            else:
                if suf == "":
                    try:
                        raw = (self.root / rel).read_bytes()
                    except OSError:
                        continue
                    if b"\x00" in raw:
                        continue
                    try:
                        text = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                else:
                    if rel == bc.DASHBOARD_REL_PATH:
                        try:
                            text = (self.root / rel).read_bytes().decode("utf-8")
                        except (OSError, UnicodeDecodeError):
                            continue
                    else:
                        text = self._read_text(rel, "merge_conflicts")
            if text is None:
                continue
            for line_no, line in bc.iter_non_fenced_lines(text):
                if CONFLICT_LINE_RE.match(line):
                    if rel == bc.DASHBOARD_REL_PATH and not self.release:
                        self.add(
                            "dashboard_freshness",
                            "advisory",
                            rel,
                            "Derived dashboard snapshot (dashboard/index.html) contains conflict-marker text and must be regenerated (no canonical knowledge is lost; run 'python3 _meta/brain-dashboard.py')",
                            line=line_no,
                        )
                    else:
                        self.add(
                            "merge_conflicts",
                            "blocking",
                            rel,
                            "Unmerged Git conflict marker detected",
                            line=line_no,
                        )
                    break
    def _resolve_indexed_raw_path(
        self,
        source_dir_rel: str,
        raw_rel: str,
        *,
        max_symlinks: int = 16,
    ) -> tuple[str | None, str | None, bool]:
        """Resolve `raw_rel` against `source_dir_rel` strictly inside `_candidate_index_modes`.

        Walks POSIX components left-to-right, expanding mode-`120000` indexed symlinks BEFORE
        applying subsequent `..` segments and preserving exact whitespace in symlink targets.
        Returns `(canonical_rel_or_None, mode_or_None, escaped_root)`.
        """
        assert self._candidate_index_modes is not None
        if not raw_rel or "\x00" in raw_rel or raw_rel.startswith("/"):
            return None, None, False

        want_dir = raw_rel.endswith("/")
        cur_parts: list[str] = [p for p in source_dir_rel.split("/") if p and p != "."]
        pending: collections.deque[str] = collections.deque(p for p in raw_rel.split("/") if p != "")
        symlinks_followed = 0

        while pending:
            seg = pending.popleft()
            if seg == ".":
                if cur_parts:
                    cur_dir = "/".join(cur_parts)
                    if not any(p.startswith(cur_dir + "/") for p in self._candidate_index_modes):
                        return None, None, False
                if not pending:
                    want_dir = True
                continue
            if seg == "..":
                if not cur_parts:
                    return None, None, True
                cur_dir = "/".join(cur_parts)
                if not any(p.startswith(cur_dir + "/") for p in self._candidate_index_modes):
                    return None, None, False
                cur_parts.pop()
                continue
            cur_parts.append(seg)
            cur_rel = "/".join(cur_parts)
            mode = self._candidate_index_modes.get(cur_rel)
            if mode == "120000":
                symlinks_followed += 1
                if symlinks_followed > max_symlinks:
                    return None, None, False
                proc = bc.git_run(self.root, ["show", f":{cur_rel}"], read_only=True)
                if proc.returncode != 0:
                    return None, None, False
                try:
                    # Preserve exact target text including trailing whitespace!
                    link_target = proc.stdout.decode("utf-8")
                except UnicodeDecodeError:
                    return None, None, False
                if not link_target or "\x00" in link_target or link_target.startswith("/"):
                    return None, None, link_target.startswith("/") if link_target else False
                if link_target.endswith("/") and not pending:
                    want_dir = True
                cur_parts.pop()
                target_segs = [s for s in link_target.split("/") if s != ""]
                for s in reversed(target_segs):
                    pending.appendleft(s)

        if not cur_parts:
            return None, None, False
        final_rel = "/".join(cur_parts)
        mode = self._candidate_index_modes.get(final_rel)
        if mode is not None:
            if want_dir:
                return None, None, False
            return final_rel, mode, False
        prefix = final_rel + "/"
        if any(p.startswith(prefix) for p in self._candidate_index_modes):
            return final_rel, "040000", False
        return None, None, False

    def _candidate_path_exists(self, rel_posix: str, *, require_file: bool = False) -> bool:
        if self.staged_scope and self._candidate_index_modes is not None:
            target_rel, target_mode, _ = self._resolve_indexed_raw_path("", rel_posix)
            if target_rel is None or target_mode is None:
                return False
            return target_mode in ("100644", "100755") if require_file else True
        full = self.root / rel_posix
        return full.is_file() if require_file else full.exists()

    def _read_candidate_text(self, rel_posix: str, check: str) -> str | None:
        if self.staged_scope and self._candidate_index_modes is not None:
            if rel_posix not in self._candidate_index_modes:
                return None
            proc = bc.git_run(self.root, ["show", f":{rel_posix}"], read_only=True)
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                self.add(check, "blocking", rel_posix, f"Cannot read candidate indexed blob: {err or proc.returncode}")
                return None
            try:
                return proc.stdout.decode("utf-8")
            except UnicodeDecodeError as exc:
                self.add(check, "blocking", rel_posix, f"Candidate indexed blob is not valid UTF-8: {exc}")
                return None
        return self._read_text(rel_posix, check)

    def _resolve_wikilink_target(self, raw_target: str) -> tuple[bool, str, str | None]:
        target = raw_target.split("|", 1)[0].split("#", 1)[0].strip()
        if not target:
            return True, "", None
        try:
            norm = bc.normalize_rel_posix(target, strip_whitespace=True)
        except bc.PathSafetyError as exc:
            return False, str(exc), None
        candidates = [norm]
        if not Path(norm).suffix and not self._candidate_path_exists(norm):
            candidates.append(f"{norm}.md")
        for cand in candidates:
            if self.portable_only and cand == bc.DASHBOARD_REL_PATH:
                return True, bc.DASHBOARD_REL_PATH, bc.DASHBOARD_REL_PATH
            if self.staged_scope and self._candidate_index_modes is not None:
                resolved_rel, resolved_mode, escaped = self._resolve_indexed_raw_path("", cand)
                if escaped:
                    return False, f"Wikilink escapes workspace root: [[{raw_target}]]", None
                if resolved_rel is not None and resolved_mode is not None:
                    return True, resolved_rel, resolved_rel
                continue
            try:
                resolved = bc.resolve_safe_path(self.root, cand, allow_symlink_leaf=True, strip_whitespace=True)
            except bc.PathSafetyError as exc:
                return False, str(exc), None
            if resolved.exists():
                canon = resolved.resolve(strict=False)
                rel_canon = canon.relative_to(self.root).as_posix() if canon.is_relative_to(self.root) else cand
                return True, rel_canon, rel_canon
        return False, f"Broken wikilink target: [[{raw_target}]]", None

    def _resolve_markdown_link_target(self, source_rel: str, raw_target: str) -> tuple[bool, str, str | None]:
        target = raw_target.strip()
        if not target:
            return True, "", None
        if target.startswith("<") and ">" in target:
            target = target[1 : target.index(">")].strip()
        else:
            parts = target.split()
            if not parts:
                return True, "", None
            target = parts[0]

        lowered = target.lower()
        if lowered.startswith(("http://", "https://", "mailto:", "#")):
            return True, "", None
        if lowered.startswith(("javascript:", "file:", "data:")):
            return False, f"Disallowed link scheme in Markdown link: {target}", None

        path_part = target.split("#", 1)[0].split("?", 1)[0]
        if not path_part:
            return True, "", None
        path_part = urllib.parse.unquote(path_part)
        if "\x00" in path_part:
            return False, f"Markdown link target contains NUL byte: {target}", None
        if path_part.startswith("/") or re.match(r"^[A-Za-z]:", path_part):
            return False, f"Non-portable absolute Markdown link: {target}", None

        if self.staged_scope and self._candidate_index_modes is not None:
            source_dir_rel = posixpath.dirname(source_rel)
            resolved_rel, resolved_mode, escaped = self._resolve_indexed_raw_path(source_dir_rel, path_part)
            if escaped:
                return False, f"Markdown link escapes workspace root: {target}", None
            if resolved_rel is None or resolved_mode is None:
                return False, f"Broken relative Markdown link: {target}", None
            return True, resolved_rel, resolved_rel
        source_dir = (self.root / source_rel).parent
        try:
            candidate = (source_dir / path_part).resolve(strict=False)
        except (OSError, ValueError) as exc:
            return False, f"Invalid Markdown link path '{target}': {exc}", None
        if not candidate.is_relative_to(self.root):
            return False, f"Markdown link escapes workspace root: {target}", None
        rel_resolved = candidate.relative_to(self.root).as_posix()
        if self.portable_only and rel_resolved == bc.DASHBOARD_REL_PATH:
            return True, bc.DASHBOARD_REL_PATH, bc.DASHBOARD_REL_PATH
        if rel_resolved == "." or not self._candidate_path_exists(rel_resolved):
            return False, f"Broken relative Markdown link: {target}", None
        return True, rel_resolved, rel_resolved

    def _resolve_local_file_target(
        self,
        source_rel: str,
        raw_target: str,
        *,
        is_wiki: bool,
    ) -> tuple[bool, str]:
        # Derived dashboard output is never a valid canonical lesson promotion target.
        cand_norm: str | None = None
        if is_wiki:
            base_w = raw_target.split("|", 1)[0].split("#", 1)[0].strip()
            if base_w:
                try:
                    cand_norm = bc.normalize_rel_posix(base_w, strip_whitespace=True)
                except bc.PathSafetyError:
                    cand_norm = None
        else:
            raw_m = raw_target.strip()
            if raw_m.startswith("<") and ">" in raw_m:
                raw_m = raw_m[1 : raw_m.index(">")].strip()
            elif raw_m:
                raw_m = raw_m.split()[0]
            path_m = urllib.parse.unquote(raw_m.split("#", 1)[0].split("?", 1)[0])
            if path_m and "\x00" not in path_m and not path_m.startswith("/") and not re.match(r"^[A-Za-z]:", path_m):
                joined_m = posixpath.normpath(posixpath.join(posixpath.dirname(source_rel), path_m))
                if joined_m not in (".", "..") and not joined_m.startswith("../"):
                    try:
                        cand_norm = bc.normalize_rel_posix(joined_m, strip_whitespace=False, normalize_separators=False)
                    except bc.PathSafetyError:
                        cand_norm = None
        if cand_norm == bc.DASHBOARD_REL_PATH or (cand_norm is not None and cand_norm.startswith("dashboard/")):
            return (
                False,
                f"Derived dashboard output '{bc.DASHBOARD_REL_PATH}' is not a valid canonical lesson promotion target; promote to durable knowledge or standing instructions instead",
            )

        if is_wiki:
            ok, msg, rel_resolved = self._resolve_wikilink_target(raw_target)
        else:
            ok, msg, rel_resolved = self._resolve_markdown_link_target(source_rel, raw_target)
        if not ok:
            return False, msg
        if rel_resolved is None:
            return False, f"Promotion target must name an existing local file, not '{raw_target.strip()}'"
        if rel_resolved == bc.DASHBOARD_REL_PATH or rel_resolved.startswith("dashboard/"):
            return (
                False,
                f"Derived dashboard output '{bc.DASHBOARD_REL_PATH}' is not a valid canonical lesson promotion target; promote to durable knowledge or standing instructions instead",
            )
        if not self._candidate_path_exists(rel_resolved, require_file=True):
            return False, f"Promotion target must be a regular file, not a directory: '{rel_resolved}'"
        return True, rel_resolved

    def check_link_integrity(self) -> None:
        if self.staged_scope and self._candidate_index_modes is not None:
            files_to_scan = sorted(self._candidate_index_modes.keys())
        elif self.inventory:
            files_to_scan = list(self.inventory.files)
        else:
            return
        for rel in files_to_scan:
            if self.portable_only and (rel == bc.DASHBOARD_REL_PATH or rel.startswith("_meta/tests/")):
                continue
            if Path(rel).suffix.lower() != ".md":
                continue
            text = self._read_candidate_text(rel, "link_integrity")
            if text is None:
                continue
            for line_no, line in bc.iter_non_fenced_lines(text):
                clean = bc.strip_inline_code(line)
                for m in WIKILINK_RE.finditer(clean):
                    ok, msg, _ = self._resolve_wikilink_target(m.group(1))
                    if not ok:
                        self.add("link_integrity", "blocking", rel, msg, line=line_no)
                for m in MD_LINK_RE.finditer(clean):
                    ok, msg, _ = self._resolve_markdown_link_target(rel, m.group(1))
                    if not ok:
                        self.add("link_integrity", "blocking", rel, msg, line=line_no)

    def check_memory_index_truth(self) -> None:
        index_rel = "memory/MEMORY.md"
        if self.portable_only:
            extra_deny: tuple[str, ...] = ()
            if self.config and isinstance(self.config.get("checkpoint"), dict):
                extra_deny = tuple(self.config["checkpoint"].get("deny_prefixes", ()))
            if bc.is_sensitive_path(index_rel, extra_deny) or (
                self.inventory is not None and index_rel in self.inventory.excluded_sensitive
            ):
                self.add(
                    "memory_index_truth",
                    "advisory",
                    index_rel,
                    f"Memory index validation excluded by portable exclusion policy ({index_rel} is excluded from dashboard input scope; contents were not validated)",
                )
                return
        text = self._read_candidate_text(index_rel, "memory_index_truth")
        if text is None:
            return

        indexed_targets: dict[str, list[int]] = {}
        for line_no, line in bc.iter_non_fenced_lines(text):
            clean = bc.strip_inline_code(line)
            for m in WIKILINK_RE.finditer(clean):
                raw = m.group(1)
                ok, msg, resolved = self._resolve_wikilink_target(raw)
                if ok and resolved:
                    if resolved.startswith("memory/") and resolved != index_rel:
                        indexed_targets.setdefault(resolved, []).append(line_no)
                elif not ok:
                    base = raw.split("|", 1)[0].split("#", 1)[0].strip()
                    if base.startswith("memory/") and base != index_rel:
                        indexed_targets.setdefault(base, []).append(line_no)
                    else:
                        self.add("memory_index_truth", "blocking", index_rel, msg, line=line_no)

            for m in MD_LINK_RE.finditer(clean):
                raw = m.group(1)
                ok, msg, resolved = self._resolve_markdown_link_target(index_rel, raw)
                if ok and resolved:
                    if resolved.startswith("memory/") and resolved != index_rel:
                        indexed_targets.setdefault(resolved, []).append(line_no)
                elif not ok:
                    if not self.staged_scope:
                        stripped = raw.strip()
                        parts = stripped.split()
                        if parts and not parts[0].lower().startswith(("http://", "https://", "mailto:", "#")):
                            rel_guess = urllib.parse.unquote(parts[0].split("#", 1)[0].split("?", 1)[0])
                            if "\x00" not in rel_guess:
                                try:
                                    cand = (self.root / "memory" / rel_guess).resolve(strict=False)
                                except (OSError, ValueError):
                                    cand = None
                                if cand is not None and cand.is_relative_to(self.root):
                                    rel_target = cand.relative_to(self.root).as_posix()
                                    if rel_target.startswith("memory/") and rel_target != index_rel:
                                        indexed_targets.setdefault(rel_target, []).append(line_no)
                                        continue
                    self.add("memory_index_truth", "blocking", index_rel, msg, line=line_no)

        for target, lines in sorted(indexed_targets.items()):
            if len(lines) > 1:
                self.add(
                    "memory_index_truth",
                    "blocking",
                    index_rel,
                    f"Duplicate index pointer to {target} (lines {', '.join(map(str, lines))})",
                    line=lines[1],
                )
            if not self._candidate_path_exists(target, require_file=True):
                self.add(
                    "memory_index_truth",
                    "blocking",
                    index_rel,
                    f"Dangling memory index pointer: {target} does not exist",
                    line=lines[0],
                )

        if self.staged_scope and self._candidate_index_modes is not None:
            card_source = sorted(
                rel for rel, mode in self._candidate_index_modes.items() if mode in ("100644", "100755")
            )
        elif self.inventory:
            card_source = list(self.inventory.files)
        else:
            card_source = []
        actual_cards = sorted(
            rel for rel in card_source if rel.startswith("memory/") and rel.endswith(".md") and rel != index_rel
        )
        for card in actual_cards:
            if card not in indexed_targets:
                self.add(
                    "memory_index_truth",
                    "blocking",
                    card,
                    f"Orphan memory card '{card}' is not indexed in {index_rel}",
                )
    def check_lesson_promotion(self) -> None:
        lessons_rel = "skills/lessons.md"
        if self.portable_only:
            extra_deny: tuple[str, ...] = ()
            if self.config and isinstance(self.config.get("checkpoint"), dict):
                extra_deny = tuple(self.config["checkpoint"].get("deny_prefixes", ()))
            if bc.is_sensitive_path(lessons_rel, extra_deny) or (
                self.inventory is not None and lessons_rel in self.inventory.excluded_sensitive
            ):
                self.add(
                    "lesson_promotion",
                    "advisory",
                    lessons_rel,
                    f"Lesson promotion validation excluded by portable exclusion policy ({lessons_rel} is excluded from dashboard input scope; contents were not validated)",
                )
                return
        text = self._read_candidate_text(lessons_rel, "lesson_promotion")
        if text is None:
            return

        current_heading: str | None = None
        current_line: int = 0
        has_valid_disposition = False

        def _finalize() -> None:
            if current_heading is not None and not has_valid_disposition:
                self.add(
                    "lesson_promotion",
                    "blocking",
                    lessons_rel,
                    (
                        f"Lesson '{current_heading}' is missing '- **Promoted to:** [[path]]' "
                        "or '- **Disposition:** ledger-only'"
                    ),
                    line=current_line,
                )

        for line_no, line in bc.iter_non_fenced_lines(text):
            if LESSON_HEADING_RE.match(line):
                _finalize()
                current_heading = line.strip()
                current_line = line_no
                has_valid_disposition = False
                continue
            if current_heading is None:
                continue

            if DISPOSITION_RE.match(line):
                has_valid_disposition = True
                continue

            promo_match = PROMOTED_RE.match(line)
            if promo_match:
                rhs = bc.strip_inline_code(promo_match.group(1))
                wiki_targets = WIKILINK_RE.findall(rhs)
                md_targets = MD_LINK_RE.findall(rhs)
                if not wiki_targets and not md_targets:
                    self.add(
                        "lesson_promotion",
                        "blocking",
                        lessons_rel,
                        f"Lesson '{current_heading}' has 'Promoted to:' without a valid [[wikilink]] or Markdown link",
                        line=line_no,
                    )
                    continue
                all_ok = True
                for raw in wiki_targets:
                    ok, msg = self._resolve_local_file_target(lessons_rel, raw, is_wiki=True)
                    if not ok:
                        all_ok = False
                        self.add("lesson_promotion", "blocking", lessons_rel, msg, line=line_no)
                for raw in md_targets:
                    ok, msg = self._resolve_local_file_target(lessons_rel, raw, is_wiki=False)
                    if not ok:
                        all_ok = False
                        self.add("lesson_promotion", "blocking", lessons_rel, msg, line=line_no)
                if all_ok:
                    has_valid_disposition = True

        _finalize()

    @staticmethod
    def _extract_hard_lines_section(text: str) -> str | None:
        lines = text.splitlines()
        start_idx: int | None = None
        for idx, line in enumerate(lines):
            if re.match(r"^##\s+Won't do\b", line, re.IGNORECASE):
                start_idx = idx + 1
                break
        if start_idx is None:
            return None
        collected: list[str] = []
        for line in lines[start_idx:]:
            if re.match(r"^##\s+", line):
                break
            stripped = line.strip()
            if stripped and stripped != "---":
                collected.append(stripped)
        return "\n".join(collected)

    @staticmethod
    def _extract_log_entries(text: str) -> list[str]:
        return [
            line.strip()
            for _, line in bc.iter_non_fenced_lines(text)
            if LOG_ENTRY_RE.match(line)
        ]

    def _read_head_blob(self, rel_posix: str) -> tuple[str | None, bool, str | None]:
        ls_proc = bc.git_run(self.root, ["ls-tree", "-z", "HEAD", "--", rel_posix], read_only=True)
        if ls_proc.returncode != 0:
            err = ls_proc.stderr.decode("utf-8", errors="replace").strip()
            return None, False, f"Cannot check HEAD tree for {rel_posix}: {err or ls_proc.returncode}"
        if not ls_proc.stdout.strip():
            return None, False, None
        show_proc = bc.git_run(self.root, ["show", f"HEAD:{rel_posix}"], read_only=True)
        if show_proc.returncode != 0:
            err = show_proc.stderr.decode("utf-8", errors="replace").strip()
            return None, True, f"Cannot read HEAD:{rel_posix}: {err or show_proc.returncode}"
        try:
            return show_proc.stdout.decode("utf-8"), True, None
        except UnicodeDecodeError as exc:
            return None, True, f"HEAD:{rel_posix} is not valid UTF-8: {exc}"

    def _read_staged_blob(self, rel_posix: str) -> tuple[str | None, bool, str | None]:
        modes, modes_err = self._index_modes()
        if modes_err is not None:
            return None, False, modes_err
        if rel_posix not in modes:
            return None, False, None
        show_proc = bc.git_run(self.root, ["show", f":{rel_posix}"], read_only=True)
        if show_proc.returncode != 0:
            err = show_proc.stderr.decode("utf-8", errors="replace").strip()
            return None, True, f"Cannot read staged blob :{rel_posix}: {err or show_proc.returncode}"
        try:
            return show_proc.stdout.decode("utf-8"), True, None
        except UnicodeDecodeError as exc:
            return None, True, f"Staged blob :{rel_posix} is not valid UTF-8: {exc}"

    def _check_log_diff_against_head(
        self,
        *,
        hard_section: str,
        current_logs: list[str],
        head_hard: str,
        head_log_text: str | None,
        head_log_exists: bool,
        scope_label: str,
    ) -> None:
        if hard_section == head_hard:
            return
        if not head_log_exists or head_log_text is None:
            if not current_logs:
                self.add(
                    "constraints_log_guard",
                    "blocking",
                    "constraints-log.md",
                    f"Hard lines in constraints.md changed ({scope_label}) without a dated entry in constraints-log.md",
                )
            return

        head_logs = self._extract_log_entries(head_log_text)
        head_counts = collections.Counter(head_logs)
        curr_counts = collections.Counter(current_logs)
        if not all(curr_counts[entry] >= cnt for entry, cnt in head_counts.items()):
            self.add(
                "constraints_log_guard",
                "blocking",
                "constraints-log.md",
                f"Existing dated entries in constraints-log.md were altered or removed ({scope_label}); append a new dated entry instead",
            )
            return

        genuinely_new = set(current_logs) - set(head_logs)
        if not genuinely_new:
            self.add(
                "constraints_log_guard",
                "blocking",
                "constraints-log.md",
                (
                    f"Hard lines in constraints.md changed relative to HEAD ({scope_label}) without adding a "
                    "genuinely new dated entry in constraints-log.md"
                ),
            )

    def check_constraints_log_guard(self) -> None:
        constraints_text = self._read_candidate_text("constraints.md", "constraints_log_guard")
        log_text = self._read_candidate_text("constraints-log.md", "constraints_log_guard")
        if constraints_text is None or log_text is None:
            return
        hard_section = self._extract_hard_lines_section(constraints_text)
        if hard_section is None or not hard_section.strip():
            self.add(
                "constraints_log_guard",
                "blocking",
                "constraints.md",
                "Missing '## Won't do (hard lines)' section in constraints.md",
            )
            return

        seen_ids: dict[str, int] = {}
        for line_no, line in enumerate(constraints_text.splitlines(), start=1):
            m = HC_ID_RE.match(line)
            if m:
                hc_id = m.group(1)
                if hc_id in seen_ids:
                    self.add(
                        "constraints_log_guard",
                        "blocking",
                        "constraints.md",
                        f"Duplicate constraint ID {hc_id} (first seen at line {seen_ids[hc_id]})",
                        line=line_no,
                    )
                else:
                    seen_ids[hc_id] = line_no
        if not seen_ids:
            self.add(
                "constraints_log_guard",
                "blocking",
                "constraints.md",
                "No stable HC-NN constraint IDs found in constraints.md",
            )

        current_logs = self._extract_log_entries(log_text)
        if not current_logs:
            self.add(
                "constraints_log_guard",
                "blocking",
                "constraints-log.md",
                "constraints-log.md must contain at least one dated entry ('- **YYYY-MM-DD:** ...')",
            )
            return

        if not self._is_git_repo:
            return

        has_head, head_err = self._has_head_commit()
        if head_err is not None:
            self.add("constraints_log_guard", "blocking", "constraints.md", head_err)
            return
        if not has_head:
            return

        head_c_text, head_c_exists, head_c_err = self._read_head_blob("constraints.md")
        if head_c_err is not None:
            self.add("constraints_log_guard", "blocking", "constraints.md", head_c_err)
            return
        if not head_c_exists or head_c_text is None:
            return

        head_hard = self._extract_hard_lines_section(head_c_text)
        if head_hard is None:
            return

        head_log_text, head_log_exists, head_log_err = self._read_head_blob("constraints-log.md")
        if head_log_err is not None:
            self.add("constraints_log_guard", "blocking", "constraints-log.md", head_log_err)
            return

        # 1) Check worktree pair against HEAD.
        self._check_log_diff_against_head(
            hard_section=hard_section,
            current_logs=current_logs,
            head_hard=head_hard,
            head_log_text=head_log_text,
            head_log_exists=head_log_exists,
            scope_label="worktree",
        )

        # 2) Also check staged commit scope if `constraints.md` is staged!
        staged_entries, staged_err = self._staged_active_entries()
        if staged_err is not None:
            self.add("constraints_log_guard", "blocking", "constraints.md", staged_err)
            return
        staged_paths = {p for p, _ in staged_entries}
        staged_deleted, del_err = self._staged_deleted_entries()
        if del_err is not None:
            self.add("constraints_log_guard", "blocking", "constraints.md", del_err)
            return
        for req_c in ("constraints.md", "constraints-log.md"):
            if req_c in staged_deleted:
                self.add(
                    "constraints_log_guard",
                    "blocking",
                    req_c,
                    f"{req_c} is staged for deletion in Git index; cannot remove contract or history",
                )
        if "constraints.md" in staged_paths:
            staged_c, _, staged_c_err = self._read_staged_blob("constraints.md")
            if staged_c_err is not None or staged_c is None:
                self.add(
                    "constraints_log_guard",
                    "blocking",
                    "constraints.md",
                    staged_c_err or "Cannot read staged constraints.md",
                )
                return
            staged_hard = self._extract_hard_lines_section(staged_c)
            if staged_hard is None:
                self.add("constraints_log_guard", "blocking", "constraints.md", "Staged constraints.md missing hard lines section")
                return
            staged_log, staged_log_exists, staged_log_err = self._read_staged_blob("constraints-log.md")
            if staged_log_err is not None:
                self.add("constraints_log_guard", "blocking", "constraints-log.md", staged_log_err)
                return
            staged_log_entries = self._extract_log_entries(staged_log) if (staged_log_exists and staged_log) else []
            self._check_log_diff_against_head(
                hard_section=staged_hard,
                current_logs=staged_log_entries,
                head_hard=head_hard,
                head_log_text=head_log_text,
                head_log_exists=head_log_exists,
                scope_label="staged commit",
            )

    def check_gitignore_and_remote_safety(self) -> None:
        gi_text = self._read_candidate_text(".gitignore", "gitignore_and_remote_safety")
        if gi_text is None:
            return

        must_ignore = (
            "local/brain-search.db",
            "local/session-bindings.json",
            "scratch/temp.md",
            "secrets/test.txt",
            "work/secrets/fixture.md",
            ".env",
            ".envrc",
            "test.key",
            "test.pem",
            "state/example.key",
            "state/session-reviews/.env",
            ".agents/skills/brain-health/example.pem",
            "work/example.db.bak",
            "personal/code/repo/file.md",
            "work/code/repo/file.md",
            "learning/code/repo/file.md",
        )
        must_track = (
            ".agents/skills/brain-checkpoint/SKILL.md",
            ".agents/skills/brain-health/SKILL.md",
            ".agents/skills/brain-upgrade/SKILL.md",
            "state/config.json",
            "dashboard/index.html",
            "AGENTS.md",
            "work/AGENTS.md",
        )

        if self._is_git_repo and self.staged_scope and self._candidate_index_modes is not None:
            ignored, ign_err = self._check_candidate_ignores(list(must_ignore) + list(must_track))
            if ign_err is not None or ignored is None:
                self.add("gitignore_and_remote_safety", "blocking", ".gitignore", ign_err or "Candidate ignore check failed")
            else:
                for probe in must_ignore:
                    if probe not in ignored:
                        self.add(
                            "gitignore_and_remote_safety",
                            "blocking",
                            ".gitignore",
                            f"Candidate .gitignore does not ignore required excluded path '{probe}'",
                        )
                for probe in must_track:
                    if probe in ignored:
                        self.add(
                            "gitignore_and_remote_safety",
                            "blocking",
                            ".gitignore",
                            f"Candidate .gitignore accidentally ignores required tracked path '{probe}'",
                        )
        elif self._is_git_repo:
            for probe in must_ignore:
                proc = bc.git_run(self.root, ["check-ignore", "--no-index", "-q", probe], read_only=True)
                if proc.returncode != 0:
                    self.add(
                        "gitignore_and_remote_safety",
                        "blocking",
                        ".gitignore",
                        f".gitignore does not ignore required excluded path '{probe}'",
                    )
            for probe in must_track:
                proc = bc.git_run(self.root, ["check-ignore", "--no-index", "-q", probe], read_only=True)
                if proc.returncode == 0:
                    self.add(
                        "gitignore_and_remote_safety",
                        "blocking",
                        ".gitignore",
                        f".gitignore accidentally ignores required tracked path '{probe}'",
                    )
        else:
            for required_rule in ("/local/", "/scratch/", "**/secrets/", ".env", ".envrc", "*.key", "*.pem", "!/.agents/skills/"):
                if required_rule not in gi_text:
                    self.add(
                        "gitignore_and_remote_safety",
                        "blocking",
                        ".gitignore",
                        f".gitignore is missing required rule '{required_rule}'",
                    )

        ckpt_rel = "skills/rituals/checkpoint.md"
        ckpt_text = self._read_candidate_text(ckpt_rel, "gitignore_and_remote_safety")
        if ckpt_text is not None:
            fence_char = ""
            fence_len = 0
            for line_no, line in enumerate(ckpt_text.splitlines(), start=1):
                stripped = line.lstrip(" ")
                if not fence_char:
                    m = re.match(r"^(`{3,}|~{3,})", stripped)
                    if m:
                        fence_char = m.group(1)[0]
                        fence_len = len(m.group(1))
                        continue
                    if _contains_git_remote_command(line) and not PROHIBITION_RE.search(line):
                        self.add(
                            "gitignore_and_remote_safety",
                            "blocking",
                            ckpt_rel,
                            "Checkpoint ritual appears to instruct a remote Git operation (must be strictly local-only)",
                            line=line_no,
                        )
                else:
                    if re.match(rf"^{re.escape(fence_char)}{{{fence_len},}}\s*$", stripped):
                        fence_char = ""
                        fence_len = 0
                        continue
                    if not stripped.startswith("#") and _contains_git_remote_command(line):
                        self.add(
                            "gitignore_and_remote_safety",
                            "blocking",
                            ckpt_rel,
                            "Checkpoint ritual code block contains remote Git command (must be strictly local-only)",
                            line=line_no,
                        )

        if self._is_git_repo and not self.portable_only:
            proc = bc.git_run(self.root, ["remote", "get-url", "origin"], read_only=True)
            if proc.returncode == 0:
                url = proc.stdout.decode("utf-8", errors="replace").strip()
                if bc.is_template_remote_url(url):
                    safe_url = bc.redact_remote_url(url)
                    self.add(
                        "gitignore_and_remote_safety",
                        "advisory",
                        ".git/config",
                        (
                            "Git remote 'origin' still points to the public SecondBrain template "
                            f"({safe_url}). Run 'git remote remove origin' before using for private notes."
                        ),
                    )

    def _scan_text_for_secrets(self, rel: str, text: str, *, context_label: str = "") -> None:
        suffix = f" ({context_label})" if context_label else ""
        for line_no, line in enumerate(text.splitlines(), start=1):
            for label, pattern in SECRET_PATTERNS:
                if pattern.search(line):
                    self.add(
                        "secret_hygiene",
                        "blocking",
                        rel,
                        f"Potential plaintext secret detected ({label}){suffix}; remove value immediately",
                        line=line_no,
                    )
            quoted = QUOTED_ASSIGNMENT_SECRET_RE.search(line)
            if quoted:
                val = quoted.group(1)
                if not PLACEHOLDER_VALUE_RE.match(val):
                    self.add(
                        "secret_hygiene",
                        "blocking",
                        rel,
                        f"Potential plaintext credential assignment detected{suffix}; store references only",
                        line=line_no,
                    )
                continue
            unquoted = UNQUOTED_YAML_ENV_SECRET_RE.search(line)
            if unquoted:
                val = unquoted.group(1)
                if not PLACEHOLDER_VALUE_RE.match(val):
                    self.add(
                        "secret_hygiene",
                        "blocking",
                        rel,
                        f"Potential unquoted plaintext credential detected{suffix}; store references only",
                        line=line_no,
                    )

    def check_secret_hygiene(self) -> None:
        if self.staged_scope and self._candidate_index_modes is not None:
            for rel, mode in sorted(self._candidate_index_modes.items()):
                if mode not in ("100644", "100755") or Path(rel).suffix.lower() not in TEXT_EXTENSIONS:
                    continue
                if rel == bc.DASHBOARD_REL_PATH:
                    proc_d = bc.git_run(self.root, ["show", f":{rel}"], read_only=True)
                    if proc_d.returncode == 0:
                        self._scan_text_for_secrets(
                            rel,
                            proc_d.stdout.decode("utf-8", errors="replace"),
                            context_label="candidate Git blob",
                        )
                    continue
                text = self._read_candidate_text(rel, "secret_hygiene")
                if text is not None:
                    self._scan_text_for_secrets(rel, text, context_label="candidate Git blob")
        elif self.inventory:
            for rel in self.inventory.files:
                if self.portable_only and (rel == bc.DASHBOARD_REL_PATH or rel.startswith("_meta/tests/")):
                    continue
                if Path(rel).suffix.lower() not in TEXT_EXTENSIONS:
                    continue
                if rel == bc.DASHBOARD_REL_PATH:
                    try:
                        raw_d = (self.root / rel).read_bytes()
                    except OSError:
                        continue
                    self._scan_text_for_secrets(rel, raw_d.decode("utf-8", errors="replace"))
                    continue
                text = self._read_text(rel, "secret_hygiene")
                if text is not None:
                    self._scan_text_for_secrets(rel, text)

        if self._is_git_repo and not self.portable_only:
            staged, staged_err = self._staged_active_entries()
            if staged_err is not None:
                self.add("secret_hygiene", "blocking", ".", staged_err)
                return
            for spath, mode in staged:
                # Only regular file entries (`100644` / `100755`) have blob content to scan;
                # gitlinks (`160000`) are flagged by `check_inventory`.
                if mode not in ("100644", "100755"):
                    continue
                proc = bc.git_run(self.root, ["show", f":{spath}"], read_only=True)
                if proc.returncode != 0:
                    err = proc.stderr.decode("utf-8", errors="replace").strip()
                    self.add(
                        "secret_hygiene",
                        "blocking",
                        spath,
                        f"Cannot read staged Git blob for secret audit: {err or proc.returncode}",
                    )
                    continue
                if b"\x00" in proc.stdout:
                    continue
                try:
                    blob_text = proc.stdout.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                self._scan_text_for_secrets(spath, blob_text, context_label="staged Git blob")

    def check_harness_adapters(self) -> None:
        for adapter_rel, expected_name, ritual_rel in EXPECTED_ADAPTERS:
            text = self._read_candidate_text(adapter_rel, "harness_adapters")
            if text is None:
                self.add("harness_adapters", "blocking", adapter_rel, f"Missing harness skill adapter: {adapter_rel}")
                continue
            fm_match = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
            if not fm_match:
                self.add("harness_adapters", "blocking", adapter_rel, "Skill adapter missing YAML frontmatter block")
                continue
            fm_body = fm_match.group(1)
            name_m = re.search(r"^name:\s*(\S+)\s*$", fm_body, re.MULTILINE)
            desc_m = re.search(r"^description:\s*(.+)$", fm_body, re.MULTILINE)
            if not name_m or name_m.group(1) != expected_name:
                self.add(
                    "harness_adapters",
                    "blocking",
                    adapter_rel,
                    f"Skill adapter frontmatter 'name' must equal '{expected_name}'",
                )
            if not desc_m or not desc_m.group(1).strip():
                self.add(
                    "harness_adapters",
                    "blocking",
                    adapter_rel,
                    "Skill adapter frontmatter must include a non-empty 'description'",
                )
            if ritual_rel not in text:
                self.add(
                    "harness_adapters",
                    "blocking",
                    adapter_rel,
                    f"Skill adapter must reference canonical ritual '{ritual_rel}'",
                )
            if not self._candidate_path_exists(ritual_rel, require_file=True):
                self.add(
                    "harness_adapters",
                    "blocking",
                    adapter_rel,
                    f"Skill adapter points to missing ritual '{ritual_rel}'",
                )

    def check_startup_context_budget(self) -> None:
        core_files = ("AGENTS.md", "constraints.md", "memory/MEMORY.md")
        core_total = 0
        for rel in core_files:
            fp = self.root / rel
            size = fp.stat().st_size if fp.is_file() else 0
            self.startup_bytes[rel] = size
            core_total += size
        self.startup_bytes["core_total"] = core_total

        areas = self.inventory.areas if self.inventory else []
        max_chain = core_total
        max_chain_label = "core"
        for area in areas:
            area_rel = f"{area}/AGENTS.md"
            fp = self.root / area_rel
            size = fp.stat().st_size if fp.is_file() else 0
            self.startup_bytes[area_rel] = size
            chain_total = core_total + size
            self.startup_bytes[f"chain:{area}"] = chain_total
            if chain_total > max_chain:
                max_chain = chain_total
                max_chain_label = area_rel

        self.startup_bytes["max_chain_total"] = max_chain
        if max_chain > STARTUP_WARNING_BYTES:
            self.add(
                "startup_context_budget",
                "advisory",
                max_chain_label,
                (
                    f"Startup chain raw UTF-8 size is {max_chain:,} bytes (> {STARTUP_WARNING_BYTES:,} B warning "
                    "threshold; estimate of raw file bytes, not model token window)"
                ),
            )
        elif max_chain > STARTUP_ADVISORY_BYTES:
            self.add(
                "startup_context_budget",
                "advisory",
                max_chain_label,
                (
                    f"Startup chain raw UTF-8 size is {max_chain:,} bytes (> {STARTUP_ADVISORY_BYTES:,} B advisory "
                    "threshold; estimate of raw file bytes, not model token window)"
                ),
            )

    def _verify_test_suite(
        self,
        *,
        phase: str,
        test_rel: str,
        timeout_sec: float = RELEASE_TEST_SUITE_TIMEOUT_SEC,
    ) -> bool:
        """Verify a phase test file safely exists, defines real tests, and executes >=1 non-skipped passing test in `--release`."""
        severity = "blocking" if self.release else "pending_phase"
        if self.staged_scope and self._candidate_index_modes is not None:
            cand_t_mode = self._candidate_index_modes.get(test_rel)
            if cand_t_mode is None:
                self.add(
                    "phase_capabilities",
                    severity,
                    test_rel,
                    f"[{phase} pending] Required phase verification test suite is absent ({test_rel})",
                )
                return False
            if cand_t_mode not in ("100644", "100755"):
                self.add("phase_capabilities", "blocking", test_rel, f"Candidate test suite must be a regular file (got mode {cand_t_mode})")
                return False
            test_text = self._read_candidate_text(test_rel, "phase_capabilities")
            test_path = (self._ensure_materialized_candidate_root() / test_rel) if self.release else (self.root / test_rel)
        else:
            try:
                test_path = bc.resolve_safe_path(
                    self.root,
                    test_rel,
                    allow_symlink_leaf=False,
                    allow_symlink_dirs=False,
                )
            except bc.PathSafetyError as exc:
                self.add("phase_capabilities", "blocking", test_rel, str(exc))
                return False
            if not test_path.is_file():
                self.add(
                    "phase_capabilities",
                    severity,
                    test_rel,
                    f"[{phase} pending] Required phase verification test suite is absent ({test_rel})",
                )
                return False
            test_text = self._read_text(test_rel, "phase_capabilities")
        if test_text is None or not test_text.strip():
            self.add("phase_capabilities", severity, test_rel, f"[{phase} pending] Test suite {test_rel} is empty")
            return False
        try:
            tree = ast.parse(test_text, filename=test_rel)
        except SyntaxError as exc:
            self.add("phase_capabilities", "blocking", test_rel, f"Syntax error in {test_rel}: {exc}")
            return False
        has_test_method = False
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name.startswith("test_") and not _is_trivial_function_body(item):
                        has_test_method = True
                        break
        if not has_test_method:
            self.add(
                "phase_capabilities",
                severity,
                test_rel,
                f"[{phase} pending] Test suite {test_rel} contains no non-trivial unittest test_* methods",
            )
            return False

        if self.release and os.environ.get("_SECONDBRAIN_RELEASE_PROBE") != "1":
            env = os.environ.copy()
            for k in (*bc.FORBIDDEN_GIT_ENV_OVERRIDES, "GIT_INDEX_FILE"):
                env.pop(k, None)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["_SECONDBRAIN_RELEASE_PROBE"] = "1"
            runner = (
                "import json, sys, unittest\n"
                "from pathlib import Path\n"
                "class _R(unittest.TextTestResult):\n"
                "    def __init__(self, *a, **k):\n"
                "        super().__init__(*a, **k)\n"
                "        self.passed_count = 0\n"
                "    def addSuccess(self, test):\n"
                "        super().addSuccess(test)\n"
                "        self.passed_count += 1\n"
                "p = Path(sys.argv[1])\n"
                "suite = unittest.defaultTestLoader.discover(str(p.parent), pattern=p.name)\n"
                "res = unittest.TextTestRunner(stream=sys.stderr, verbosity=0, resultclass=_R).run(suite)\n"
                "print(json.dumps({'ok': res.wasSuccessful(), 'run': res.testsRun, "
                "'passed': res.passed_count, 'skipped': len(res.skipped), "
                "'expected_failures': len(res.expectedFailures), "
                "'errors': len(res.errors), 'failures': len(res.failures)}))\n"
            )
            run_cwd = str(self._ensure_materialized_candidate_root()) if (self.staged_scope and self._candidate_index_modes is not None) else str(self.root)
            try:
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", runner, str(test_path)],
                    cwd=run_cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                self.add(
                    "phase_capabilities",
                    "blocking",
                    test_rel,
                    f"Release test execution timed out after {timeout_sec:g}s for {test_rel} (incomplete validation): {exc}",
                )
                return False
            except OSError as exc:
                self.add("phase_capabilities", "blocking", test_rel, f"Release test execution failed for {test_rel}: {exc}")
                return False
            summary = None
            for raw_line in reversed(proc.stdout.splitlines()):
                line = raw_line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        summary = json.loads(line)
                        break
                    except ValueError:
                        pass
            if not isinstance(summary, dict):
                self.add(
                    "phase_capabilities",
                    "blocking",
                    test_rel,
                    f"Release behavioral verification did not return a valid test summary for {test_rel} (exit {proc.returncode})",
                )
                return False
            passed_count = int(summary.get("passed", 0))
            if proc.returncode != 0 or not summary.get("ok") or passed_count < 1:
                self.add(
                    "phase_capabilities",
                    "blocking",
                    test_rel,
                    (
                        f"Release behavioral verification failed for {test_rel} "
                        f"(ok={summary.get('ok')}, passed={passed_count}, run={summary.get('run')}, "
                        f"skipped={summary.get('skipped')}, expected_failures={summary.get('expected_failures')})"
                    ),
                )
                return False
        return True

    def _verify_python_capability(
        self,
        *,
        phase: str,
        rel: str,
        desc: str,
        required_imports: tuple[str, ...],
        min_functions: int,
        forbidden_tokens: tuple[str, ...] = (),
        test_rel: str,
    ) -> bool:
        severity = "blocking" if self.release else "pending_phase"
        if self.staged_scope and self._candidate_index_modes is not None:
            cand_mode = self._candidate_index_modes.get(rel)
            if cand_mode is None:
                self.add("phase_capabilities", severity, rel, f"[{phase} pending] {desc} is not yet implemented ({rel} absent)")
                return False
            if cand_mode not in ("100644", "100755"):
                self.add("phase_capabilities", "blocking", rel, f"Candidate {rel} must be a regular file (got mode {cand_mode})")
                return False
            text = self._read_candidate_text(rel, "phase_capabilities")
        else:
            try:
                full = bc.resolve_safe_path(
                    self.root,
                    rel,
                    allow_symlink_leaf=False,
                    allow_symlink_dirs=False,
                )
            except bc.PathSafetyError as exc:
                self.add("phase_capabilities", "blocking", rel, str(exc))
                return False
            if not full.is_file():
                self.add("phase_capabilities", severity, rel, f"[{phase} pending] {desc} is not yet implemented ({rel} absent)")
                return False
            text = self._read_text(rel, "phase_capabilities")
        if text is None or not text.strip():
            self.add("phase_capabilities", severity, rel, f"[{phase} pending] {rel} is empty or unreadable")
            return False
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            self.add("phase_capabilities", "blocking", rel, f"Syntax error in {rel}: {exc}")
            return False
        for bad in forbidden_tokens:
            if bad in text:
                self.add(
                    "phase_capabilities",
                    severity,
                    rel,
                    f"[{phase} pending] {rel} still contains pre-phase legacy marker '{bad}'",
                )
                return False

        top_funcs = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        main_fn = top_funcs.get("main")
        if main_fn is None or _is_trivial_function_body(main_fn):
            self.add(
                "phase_capabilities",
                severity,
                rel,
                f"[{phase} pending] {rel} lacks a non-trivial top-level main() CLI implementation",
            )
            return False

        nontrivial_count = sum(1 for fn in top_funcs.values() if not _is_trivial_function_body(fn))
        if nontrivial_count < min_functions:
            self.add(
                "phase_capabilities",
                severity,
                rel,
                f"[{phase} pending] {rel} appears to be a stub ({nontrivial_count} non-trivial functions; expected >= {min_functions})",
            )
            return False

        imports = _collect_ast_imports(tree)
        missing_imports = [imp for imp in required_imports if imp not in imports]
        if missing_imports:
            self.add(
                "phase_capabilities",
                severity,
                rel,
                f"[{phase} pending] {rel} lacks required runtime imports: {', '.join(missing_imports)}",
            )
            return False

        if not self._verify_test_suite(phase=phase, test_rel=test_rel):
            return False

        if self.release:
            cli_target = (
                (self._ensure_materialized_candidate_root() / rel)
                if (self.staged_scope and self._candidate_index_modes is not None)
                else full
            )
            env = os.environ.copy()
            for k in (*bc.FORBIDDEN_GIT_ENV_OVERRIDES, "GIT_INDEX_FILE"):
                env.pop(k, None)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            try:
                proc = subprocess.run(
                    [sys.executable, "-B", str(cli_target), "--help"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                self.add("phase_capabilities", "blocking", rel, f"Release CLI probe failed for {rel}: {exc}")
                return False
            if proc.returncode != 0 or "usage:" not in proc.stdout.lower():
                self.add(
                    "phase_capabilities",
                    "blocking",
                    rel,
                    f"Release CLI `--help` check failed for {rel} (exit {proc.returncode})",
                )
                return False
        return True
    def check_phase_capabilities(self) -> None:
        """Distinguish scheduled future-phase capabilities from Phase 3A failures.

        Requires AST non-triviality, HTML element inspection, and actual offline behavioral
        unittest + CLI execution in `--release` so stub files cannot pass.
        """
        severity = "blocking" if self.release else "pending_phase"

        self._verify_python_capability(
            phase="Phase 3B",
            rel="_meta/brain-search.py",
            desc="Ranked SQLite FTS5 search with direct-file fallback",
            required_imports=("sqlite3", "argparse", "brain_common"),
            min_functions=3,
            test_rel="_meta/tests/test_search.py",
        )
        self._verify_python_capability(
            phase="Phase 3C",
            rel="_meta/session-ledger.py",
            desc="Verified-prefix portable OMP session ledger",
            required_imports=("hashlib", "argparse", "brain_common"),
            min_functions=3,
            test_rel="_meta/tests/test_session_ledger.py",
        )
        self._verify_python_capability(
            phase="Phase 3C",
            rel="_meta/brain-checkpoint.py",
            desc="Deterministic Commit K / Commit R checkpoint helper",
            required_imports=("subprocess", "argparse", "brain_common"),
            min_functions=3,
            test_rel="_meta/tests/test_checkpoint.py",
        )
        dash_gen_ok = self._verify_python_capability(
            phase="Phase 3D",
            rel="_meta/brain-dashboard.py",
            desc="Deterministic offline checkpoint dashboard generator",
            required_imports=("html", "hashlib", "argparse", "brain_common"),
            min_functions=3,
            forbidden_tokens=("brain-stats.jsonl",),
            test_rel="_meta/tests/test_dashboard.py",
        )

        dash_info: dict[str, Any] = {
            "entry_point": "_meta/brain-dashboard.py",
            "generator_ok": dash_gen_ok,
            "snapshot_path": bc.DASHBOARD_REL_PATH,
            "snapshot_present": False,
            "freshness": "missing",
            "source_digest": None,
        }
        dash_read_err: str | None = None
        if self.staged_scope and self._candidate_index_modes is not None:
            dash_mode = self._candidate_index_modes.get(bc.DASHBOARD_REL_PATH)
            has_dash_html = dash_mode is not None
            if dash_mode is None:
                html_text = None
            elif dash_mode not in ("100644", "100755"):
                html_text = None
                dash_read_err = f"Candidate {bc.DASHBOARD_REL_PATH} is not a regular file (mode {dash_mode})"
            else:
                d_proc = bc.git_run(self.root, ["show", f":{bc.DASHBOARD_REL_PATH}"], read_only=True)
                if d_proc.returncode != 0:
                    html_text = None
                    dash_read_err = f"Cannot read candidate {bc.DASHBOARD_REL_PATH} from Git index"
                else:
                    try:
                        html_text = d_proc.stdout.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        html_text = None
                        dash_read_err = f"Derived dashboard snapshot is not valid UTF-8: {exc}"
        else:
            try:
                dash_html = bc.resolve_safe_path(
                    self.root, bc.DASHBOARD_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False
                )
            except bc.PathSafetyError as exc:
                has_dash_html = os.path.lexists(self.root / bc.DASHBOARD_REL_PATH)
                html_text = None
                dash_read_err = str(exc)
            else:
                has_dash_html = os.path.lexists(dash_html)
                if not has_dash_html:
                    html_text = None
                elif not dash_html.is_file():
                    html_text = None
                    dash_read_err = f"{bc.DASHBOARD_REL_PATH} is not a regular file"
                else:
                    try:
                        html_text = dash_html.read_bytes().decode("utf-8")
                    except (OSError, UnicodeDecodeError) as exc:
                        html_text = None
                        dash_read_err = f"Derived dashboard snapshot is unreadable or invalid UTF-8: {exc}"

        if not has_dash_html:
            self.add(
                "phase_capabilities",
                severity,
                bc.DASHBOARD_REL_PATH,
                f"[Phase 3D pending] Tracked deterministic offline checkpoint snapshot is absent ({bc.DASHBOARD_REL_PATH})",
            )
        elif html_text is None:
            dash_info["snapshot_present"] = True
            dash_info["freshness"] = "invalid_or_unverifiable"
            if self.release:
                self.add(
                    "phase_capabilities",
                    "blocking",
                    bc.DASHBOARD_REL_PATH,
                    f"Release dashboard snapshot check failed: {dash_read_err or 'unreadable snapshot'}",
                )
            else:
                self.add(
                    "dashboard_freshness",
                    "advisory",
                    bc.DASHBOARD_REL_PATH,
                    f"Derived dashboard snapshot ({bc.DASHBOARD_REL_PATH}) is corrupt or unreadable ({dash_read_err}; no canonical knowledge is lost; run 'python3 _meta/brain-dashboard.py' to regenerate)",
                )
        else:
            dash_info["snapshot_present"] = True
            inspector = _DashboardHTMLInspector()
            parse_ok = True
            try:
                inspector.feed(html_text)
            except Exception:
                parse_ok = False
            if (
                not parse_ok
                or "<!doctype html>" not in html_text.lower()
                or not inspector.has_title
                or inspector.has_script
                or not inspector.source_digest
                or not HEX64_RE.match(inspector.source_digest)
            ):
                dash_info["freshness"] = "invalid_or_unverifiable"
                if self.release:
                    self.add(
                        "phase_capabilities",
                        "blocking",
                        bc.DASHBOARD_REL_PATH,
                        (
                            "[Phase 3D pending] dashboard/index.html must be a script-free HTML snapshot "
                            "with a 64-hex element data-source-digest attribute"
                        ),
                    )
                elif dash_gen_ok:
                    self.add(
                        "dashboard_freshness",
                        "advisory",
                        bc.DASHBOARD_REL_PATH,
                        "Derived dashboard snapshot (dashboard/index.html) is corrupt or invalid (no canonical knowledge is lost; run 'python3 _meta/brain-dashboard.py' to regenerate)",
                    )
                else:
                    self.add(
                        "phase_capabilities",
                        "pending_phase",
                        bc.DASHBOARD_REL_PATH,
                        (
                            "[Phase 3D pending] dashboard/index.html must be a script-free HTML snapshot "
                            "with a 64-hex element data-source-digest attribute"
                        ),
                    )
            else:
                dash_info["source_digest"] = inspector.source_digest
                dash_script_ready = False
                if dash_gen_ok:
                    dash_script_ready = True
                elif not self.release and not self.staged_scope:
                    try:
                        dp = bc.resolve_safe_path(
                            self.root, "_meta/brain-dashboard.py", allow_symlink_leaf=False, allow_symlink_dirs=False
                        )
                        if dp.is_file():
                            dp_txt = dp.read_text(encoding="utf-8")
                            dash_script_ready = "brain-stats.jsonl" not in dp_txt and "def check_dashboard_freshness" in dp_txt
                    except (bc.PathSafetyError, OSError, UnicodeDecodeError):
                        dash_script_ready = False
                should_probe_freshness = (dash_gen_ok and self.release) or (dash_script_ready and not self.staged_scope)
                if should_probe_freshness:
                    dash_cmd_extra: list[str] = []
                    if self.staged_scope and self._candidate_index_modes is not None:
                        probe_root = self._ensure_materialized_candidate_root()
                        dash_gen_path = probe_root / "_meta/brain-dashboard.py"
                        if self._is_git_repo:
                            dash_cmd_extra = ["--git-root", str(self.root)]
                    else:
                        probe_root = self.root
                        dash_gen_path = bc.resolve_safe_path(
                            self.root,
                            "_meta/brain-dashboard.py",
                            allow_symlink_leaf=False,
                            allow_symlink_dirs=False,
                        )
                    env = os.environ.copy()
                    for k in (*bc.FORBIDDEN_GIT_ENV_OVERRIDES, "GIT_INDEX_FILE"):
                        env.pop(k, None)
                    env["PYTHONDONTWRITEBYTECODE"] = "1"
                    try:
                        proc = subprocess.run(
                            [
                                sys.executable,
                                "-B",
                                str(dash_gen_path),
                                "--root",
                                str(probe_root),
                                *dash_cmd_extra,
                                "--check",
                                "--json",
                            ],
                            env=env,
                            capture_output=True,
                            text=True,
                            timeout=20,
                            check=False,
                        )
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        dash_info["freshness"] = "invalid_or_unverifiable"
                        self.add(
                            "phase_capabilities",
                            "blocking" if self.release else "advisory",
                            bc.DASHBOARD_REL_PATH,
                            f"Derived dashboard freshness check failed to execute (no canonical knowledge is lost): {exc}",
                        )
                    else:
                        chk_data: dict[str, Any] = {}
                        try:
                            chk_data = json.loads(proc.stdout)
                        except ValueError:
                            chk_data = {}
                        f_status = str(chk_data.get("freshness_status") or ("current" if proc.returncode == 0 else "invalid_or_unverifiable"))
                        dash_info["freshness"] = f_status
                        if proc.returncode != 0 or f_status != "current":
                            if self.release:
                                self.add(
                                    "phase_capabilities",
                                    "blocking",
                                    bc.DASHBOARD_REL_PATH,
                                    f"Release dashboard freshness `--check` failed ({f_status}, exit {proc.returncode}): {chk_data.get('reason', 'regenerate dashboard/index.html')}",
                                )
                            elif f_status == "stale":
                                self.add(
                                    "dashboard_freshness",
                                    "advisory",
                                    bc.DASHBOARD_REL_PATH,
                                    "Derived dashboard snapshot (dashboard/index.html) is stale relative to current workspace inputs (no canonical knowledge is lost; run 'python3 _meta/brain-dashboard.py' to refresh)",
                                )
                            else:
                                self.add(
                                    "dashboard_freshness",
                                    "advisory",
                                    bc.DASHBOARD_REL_PATH,
                                    f"Derived dashboard snapshot check reported '{f_status}' (no canonical knowledge is lost; run 'python3 _meta/brain-dashboard.py' to regenerate)",
                                )
                else:
                    dash_info["freshness"] = "not_probed_in_staged_quick" if self.staged_scope else "not_probed_generator_incomplete"
        self.dashboard_status = dash_info
        p4_rel = "_meta/tests/test_multi_machine_acceptance.py"
        if self.release:
            self._verify_test_suite(
                phase="Phase 4",
                test_rel=p4_rel,
            )
        else:
            try:
                p4_path = bc.resolve_safe_path(self.root, p4_rel, allow_symlink_leaf=False, allow_symlink_dirs=False)
            except bc.PathSafetyError:
                p4_path = None
            if p4_path is None or not p4_path.is_file():
                self.add(
                    "phase_capabilities",
                    "pending_phase",
                    p4_rel,
                    f"[Phase 4 pending] Multi-machine acceptance suite is not yet implemented ({p4_rel} absent)",
                )

    def check_runtime_probes(self) -> None:
        caps = bc.collect_runtime_capabilities(self.root)
        self.runtime_probes = caps

        py_info = caps["python"]
        if not py_info["ok"]:
            self.add(
                "runtime_probes",
                "blocking",
                ".",
                (
                    f"Python {py_info['version']} ({py_info['executable']}) is below required minimum "
                    f"{py_info['supported_min']}. Use a maintained Python 3.11+ interpreter "
                    "(e.g. Homebrew or Python.org on macOS) by invoking it explicitly."
                ),
            )

        sqlite_info = caps["sqlite_fts5"]
        if not sqlite_info["fts5_available"]:
            self.add(
                "runtime_probes",
                "advisory",
                ".",
                "SQLite FTS5 is unavailable in this Python build (search will use direct-file fallback)",
            )

        plat_info = caps["platform"]
        if not plat_info["posix_fcntl_available"]:
            self.add(
                "runtime_probes",
                "advisory",
                ".",
                f"POSIX fcntl file locking is unavailable on {plat_info['system']}; concurrent lock guarantees are limited",
            )

        git_info = caps["git"]
        if not git_info["available"]:
            self.add("runtime_probes", "advisory", ".", "git binary not found in PATH")
        elif git_info["user_name_configured"] is False or git_info["user_email_configured"] is False:
            self.add(
                "runtime_probes",
                "advisory",
                ".",
                "Git commit identity (user.name / user.email) is not configured; local checkpointing requires it",
            )

    def check_session_and_checkpoint_wiring(self) -> None:
        """Read-only verification of Phase 3C session ledger & checkpoint engine wiring.

        Never creates `state/workspace.json`, `local/session-bindings.json`, locks, or commits.
        """
        ledger_rel = "_meta/session-ledger.py"
        ckpt_rel = "_meta/brain-checkpoint.py"
        ledger_ok = False
        ckpt_ok = False

        for rel, req_funcs, is_ledger in (
            (ledger_rel, {"main", "evaluate_ledger_status", "capture_review_boundaries", "discover_omp_sessions"}, True),
            (ckpt_rel, {"main", "run_checkpoint", "recover_checkpoint", "inspect_checkpoint_status"}, False),
        ):
            if self.staged_scope and self._candidate_index_modes is not None:
                cand_mode = self._candidate_index_modes.get(rel)
                if cand_mode is None:
                    self.add("session_checkpoint_wiring", "blocking", rel, f"Missing implemented Phase 3C tool in candidate index: {rel}")
                    continue
                if cand_mode not in ("100644", "100755"):
                    self.add(
                        "session_checkpoint_wiring",
                        "blocking",
                        rel,
                        f"Phase 3C tool must be a regular file in candidate index (got mode {cand_mode}): {rel}",
                    )
                    continue
                src = self._read_candidate_text(rel, "session_checkpoint_wiring")
            else:
                try:
                    safe_p = bc.resolve_safe_path(self.root, rel, allow_symlink_leaf=False, allow_symlink_dirs=False)
                except bc.PathSafetyError as exc:
                    self.add("session_checkpoint_wiring", "blocking", rel, str(exc))
                    continue
                if not safe_p.is_file():
                    self.add("session_checkpoint_wiring", "blocking", rel, f"Missing implemented Phase 3C tool: {rel}")
                    continue
                src = self._read_text(rel, "session_checkpoint_wiring")
            if src is None or not src.strip():
                self.add("session_checkpoint_wiring", "blocking", rel, f"Implemented Phase 3C tool is empty: {rel}")
                continue
            try:
                tree = ast.parse(src, filename=rel)
                funcs = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
                if req_funcs.issubset(funcs):
                    if is_ledger:
                        ledger_ok = True
                    else:
                        ckpt_ok = True
                else:
                    missing = sorted(req_funcs - funcs)
                    self.add(
                        "session_checkpoint_wiring",
                        "blocking",
                        rel,
                        f"{rel} is missing required Phase 3C functions: {', '.join(missing)}",
                    )
            except SyntaxError as exc:
                self.add("session_checkpoint_wiring", "blocking", rel, f"Syntax error in {rel}: {exc}")

        if self._is_git_repo:
            p3c_arts = (
                bc.SESSION_BINDINGS_REL_PATH,
                bc.CHECKPOINT_LOCK_REL_PATH,
                f"{bc.CHECKPOINT_JOURNAL_REL_DIR}/sample.json",
            )
            if self.staged_scope and self._candidate_index_modes is not None:
                ignored_p3c, ign_p3c_err = self._check_candidate_ignores(p3c_arts)
                if ign_p3c_err is not None or ignored_p3c is None:
                    self.add("session_checkpoint_wiring", "blocking", ".gitignore", ign_p3c_err or "Candidate ignore check failed")
                else:
                    for local_art in p3c_arts:
                        if local_art not in ignored_p3c:
                            self.add(
                                "session_checkpoint_wiring",
                                "blocking",
                                ".gitignore",
                                f"Machine-local Phase 3C artifact '{local_art}' is not ignored by candidate .gitignore",
                            )
                        if local_art in self._candidate_index_modes:
                            self.add(
                                "session_checkpoint_wiring",
                                "blocking",
                                local_art,
                                f"Machine-local Phase 3C artifact '{local_art}' is tracked in candidate Git index",
                            )
            else:
                for local_art in p3c_arts:
                    ign = bc.git_run(self.root, ["check-ignore", "--no-index", "-q", local_art], read_only=True)
                    if ign.returncode != 0:
                        self.add(
                            "session_checkpoint_wiring",
                            "blocking",
                            ".gitignore",
                            f"Machine-local Phase 3C artifact '{local_art}' is not ignored by .gitignore",
                        )
                    ls = bc.git_run(self.root, ["ls-files", "-z", "--", local_art], read_only=True)
                    if ls.returncode == 0 and ls.stdout.strip():
                        self.add(
                            "session_checkpoint_wiring",
                            "blocking",
                            local_art,
                            f"Machine-local Phase 3C artifact '{local_art}' is tracked in Git",
                        )
        pending_journals = 0
        try:
            jdir = bc.resolve_safe_path(
                self.root, bc.CHECKPOINT_JOURNAL_REL_DIR, allow_symlink_leaf=False, allow_symlink_dirs=False
            )
            if jdir.is_dir():
                pending_journals = sum(1 for p in jdir.iterdir() if p.is_file() and p.suffix == ".json")
                if pending_journals > 0:
                    self.add(
                        "session_checkpoint_wiring",
                        "advisory",
                        bc.CHECKPOINT_JOURNAL_REL_DIR,
                        f"{pending_journals} pending local checkpoint recovery journal(s) present; run _meta/brain-checkpoint.py --recover",
                    )
        except bc.PathSafetyError as exc:
            self.add("session_checkpoint_wiring", "blocking", bc.CHECKPOINT_JOURNAL_REL_DIR, str(exc))

        wt_receipts = 0
        wt_observations = 0
        for sub_rel, is_rev in ((bc.SESSION_REVIEWS_REL_DIR, True), (bc.SESSION_OBSERVATIONS_REL_DIR, False)):
            sub_p = self.root / sub_rel
            if sub_p.is_dir() and not sub_p.is_symlink():
                cnt = sum(1 for p in sub_p.iterdir() if p.is_file() and p.suffix == ".json")
                if is_rev:
                    wt_receipts = cnt
                else:
                    wt_observations = cnt

        self.session_checkpoint_status = {
            "ledger_entry_point": ledger_rel,
            "ledger_entry_ok": ledger_ok,
            "checkpoint_entry_point": ckpt_rel,
            "checkpoint_entry_ok": ckpt_ok,
            "worktree_receipt_files": wt_receipts,
            "worktree_observation_files": wt_observations,
            "pending_recovery_journals": pending_journals,
        }
    def check_search_wiring(self) -> None:
        """Read-only verification of Phase 3B search wiring, FTS5 probe, fallback, and index hygiene.

        Never creates, initializes, or modifies `local/brain-search.db`.
        """
        search_rel = "_meta/brain-search.py"
        fts5_ok = False
        try:
            conn = sqlite3.connect(":memory:")
            try:
                conn.execute("CREATE VIRTUAL TABLE _fts5_health_probe USING fts5(x)")
                fts5_ok = True
            finally:
                conn.close()
        except sqlite3.Error:
            fts5_ok = False

        has_direct_fallback = False
        entry_ok = False
        src_search: str | None = None
        if self.staged_scope and self._candidate_index_modes is not None:
            s_mode = self._candidate_index_modes.get(search_rel)
            if s_mode is None:
                self.add("search_wiring", "blocking", search_rel, f"Missing implemented search tool in candidate index: {search_rel}")
            elif s_mode not in ("100644", "100755"):
                self.add("search_wiring", "blocking", search_rel, f"Search tool must be a regular file in candidate index (got mode {s_mode})")
            else:
                src_search = self._read_candidate_text(search_rel, "search_wiring")
        else:
            try:
                safe_search = bc.resolve_safe_path(
                    self.root,
                    search_rel,
                    allow_symlink_leaf=False,
                    allow_symlink_dirs=False,
                )
            except bc.PathSafetyError as exc:
                self.add("search_wiring", "blocking", search_rel, str(exc))
                safe_search = None
            if safe_search is not None and safe_search.is_file():
                src_search = self._read_text(search_rel, "search_wiring")
            elif safe_search is not None:
                self.add("search_wiring", "blocking", search_rel, f"Missing implemented search tool: {search_rel}")

        if src_search is not None:
            if not src_search.strip():
                self.add(
                    "search_wiring",
                    "blocking",
                    search_rel,
                    f"Implemented search entry point is empty: {search_rel}",
                )
            else:
                try:
                    tree = ast.parse(src_search, filename=search_rel)
                    funcs = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
                    has_direct_fallback = "search_direct_corpus" in funcs
                    entry_ok = {"main", "perform_search", "search_direct_corpus", "inspect_index_status"}.issubset(funcs)
                    if not entry_ok:
                        self.add(
                            "search_wiring",
                            "blocking",
                            search_rel,
                            "Search script is missing required entry/fallback functions",
                        )
                except SyntaxError as exc:
                    self.add("search_wiring", "blocking", search_rel, f"Syntax error in {search_rel}: {exc}")
        # Verify search DB and sidecar paths are never tracked and never symlink escapes.
        db_rel = "local/brain-search.db"
        db_status = "missing_auto_rebuilds_on_use"
        if self._is_git_repo:
            search_sides = (db_rel, f"{db_rel}-wal", f"{db_rel}-shm", f"{db_rel}-journal")
            if self.staged_scope and self._candidate_index_modes is not None:
                ignored_s, ign_s_err = self._check_candidate_ignores(search_sides)
                if ign_s_err is not None or ignored_s is None:
                    self.add("search_wiring", "blocking", ".gitignore", ign_s_err or "Candidate ignore check failed")
                else:
                    for side in search_sides:
                        if side not in ignored_s:
                            self.add("search_wiring", "blocking", ".gitignore", f"Search artifact '{side}' is not ignored by candidate .gitignore")
                        if side in self._candidate_index_modes:
                            self.add("search_wiring", "blocking", side, f"Machine-local search artifact '{side}' is tracked in candidate Git index")
            else:
                for side in search_sides:
                    ign = bc.git_run(self.root, ["check-ignore", "--no-index", "-q", side], read_only=True)
                    if ign.returncode != 0:
                        self.add("search_wiring", "blocking", ".gitignore", f"Search artifact '{side}' is not ignored")
                    ls = bc.git_run(self.root, ["ls-files", "-z", "--", side], read_only=True)
                    if ls.returncode == 0 and ls.stdout.strip():
                        self.add("search_wiring", "blocking", side, f"Machine-local search artifact '{side}' is tracked in Git")
        try:
            db_path = bc.resolve_safe_path(self.root, db_rel, allow_symlink_leaf=False, allow_symlink_dirs=False)
        except bc.PathSafetyError as exc:
            db_status = "unsafe_symlink"
            self.add("search_wiring", "blocking", db_rel, str(exc))
            db_path = None

        if db_path is not None and os.path.lexists(db_path):
            if not db_path.is_file():
                db_status = "invalid_not_file"
                self.add("search_wiring", "blocking", db_rel, f"{db_rel} exists but is not a regular file")
            else:
                # Inspect the 100-byte SQLite header directly first so health NEVER creates
                # `-wal` or `-shm` sidecars on a WAL-mode database.
                header = b""
                try:
                    with db_path.open("rb") as fh:
                        header = fh.read(100)
                except OSError:
                    header = b""
                if len(header) < 100 or header[:16] != b"SQLite format 3\x00":
                    db_status = "present_corrupt_or_incomplete"
                    self.add(
                        "search_wiring",
                        "advisory",
                        db_rel,
                        "Existing local/brain-search.db is not a valid SQLite database; next search will rebuild or fall back",
                    )
                elif header[18] == 2 or header[19] == 2:
                    db_status = "present_wal_mode_requires_rebuild"
                    self.add(
                        "search_wiring",
                        "advisory",
                        db_rel,
                        "Existing local/brain-search.db uses WAL journal mode; next search will rebuild in DELETE mode",
                    )
                else:
                    rconn: sqlite3.Connection | None = None
                    try:
                        rconn = sqlite3.connect(bc.sqlite_ro_uri(db_path, immutable=True), uri=True, timeout=1.0)
                        qc = rconn.execute("PRAGMA quick_check").fetchone()
                        schema_ok = bc.verify_search_db_schema(rconn)
                        gen = (
                            rconn.execute("SELECT value FROM meta WHERE key = 'generation_complete'").fetchone()
                            if schema_ok
                            else None
                        )
                        if qc and qc[0] == "ok" and schema_ok and gen and gen[0] == "1":
                            db_status = "present_valid"
                        else:
                            db_status = "present_corrupt_or_incomplete"
                            self.add(
                                "search_wiring",
                                "advisory",
                                db_rel,
                                "Existing local/brain-search.db is incomplete or corrupt; next search will rebuild or fall back",
                            )
                    except sqlite3.Error:
                        db_status = "present_corrupt_or_incomplete"
                        self.add(
                            "search_wiring",
                            "advisory",
                            db_rel,
                            "Existing local/brain-search.db cannot be read; next search will rebuild or fall back",
                        )
                    finally:
                        if rconn is not None:
                            try:
                                rconn.close()
                            except sqlite3.Error:
                                pass
        canonical_tok = None
        if self.config and isinstance(self.config.get("retrieval"), dict):
            canonical_tok, _ = bc.validate_fts5_tokenizer(self.config["retrieval"].get("tokenizer"))

        self.search_status = {
            "entry_point": search_rel,
            "entry_ok": entry_ok,
            "fts5_available": fts5_ok,
            "direct_fallback_available": has_direct_fallback,
            "db_status": db_status,
            "tokenizer": canonical_tok,
        }

    def check_manifest_engine_drift(self) -> None:
        """Non-blocking advisory comparing manifest-owned `dist` files against `_meta/manifest.json`."""
        manifest_rel = "_meta/manifest.json"
        raw_bytes: bytes | None = None
        read_err: str | None = None

        if self.staged_scope and self._candidate_index_modes is not None:
            mode = self._candidate_index_modes.get(manifest_rel)
            if mode is None:
                raw_bytes = None
            elif mode not in ("100644", "100755"):
                read_err = f"Staged {manifest_rel} is not a regular file (mode {mode})"
            else:
                proc = bc.git_run(self.root, ["show", f":{manifest_rel}"], read_only=True)
                if proc.returncode != 0:
                    read_err = f"Cannot read staged {manifest_rel}"
                else:
                    raw_bytes = proc.stdout
        else:
            try:
                safe_m = bc.resolve_safe_path(
                    self.root, manifest_rel, allow_symlink_leaf=False, allow_symlink_dirs=False
                )
                if not os.path.lexists(safe_m):
                    raw_bytes = None
                elif not safe_m.is_file():
                    read_err = f"{manifest_rel} is not a regular file"
                else:
                    raw_bytes = safe_m.read_bytes()
            except (bc.PathSafetyError, OSError) as exc:
                read_err = str(exc)

        if read_err is not None:
            self.manifest_status = {
                "status": "invalid",
                "template_version": None,
                "modified_dist": [],
                "missing_dist": [],
                "suppressed": False,
            }
            self.add("engine_drift", "advisory", manifest_rel, f"Cannot read {manifest_rel}: {read_err}")
            return

        if raw_bytes is None:
            self.manifest_status = {
                "status": "unmanaged",
                "template_version": None,
                "modified_dist": [],
                "missing_dist": [],
                "suppressed": False,
            }
            self.add(
                "engine_drift",
                "advisory",
                manifest_rel,
                "No _meta/manifest.json installed (unmanaged workspace); automatic template upgrades require a manifest-backed release.",
            )
            return

        try:
            manifest = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            self.manifest_status = {
                "status": "invalid",
                "template_version": None,
                "modified_dist": [],
                "missing_dist": [],
                "suppressed": False,
            }
            self.add("engine_drift", "advisory", manifest_rel, f"Cannot parse _meta/manifest.json: {exc}")
            return

        files = manifest.get("files") if isinstance(manifest, dict) else None
        template_version = manifest.get("template_version") if isinstance(manifest, dict) else None
        if not isinstance(files, dict) or not files:
            self.manifest_status = {
                "status": "invalid",
                "template_version": template_version,
                "modified_dist": [],
                "missing_dist": [],
                "suppressed": False,
            }
            self.add("engine_drift", "advisory", manifest_rel, "_meta/manifest.json missing valid 'files' mapping")
            return

        modified_dist: list[str] = []
        missing_dist: list[str] = []
        malformed_entries: list[str] = []

        for rel_posix, entry in sorted(files.items()):
            if not isinstance(rel_posix, str) or not isinstance(entry, dict):
                malformed_entries.append(str(rel_posix))
                continue
            tier = entry.get("tier")
            if tier not in ("dist", "shared"):
                malformed_entries.append(rel_posix)
                continue
            expected_sha = entry.get("sha256")
            if not isinstance(expected_sha, str) or not HEX64_RE.match(expected_sha):
                malformed_entries.append(rel_posix)
                continue
            if tier == "shared":
                expected_baselines = {
                    "AGENTS.md": "_meta/baselines/AGENTS.md.base",
                    "constraints.md": "_meta/baselines/constraints.md.base",
                    "state/config.json": "_meta/baselines/state__config.json.base",
                    ".gitignore": "_meta/baselines/gitignore.base",
                }
                baseline_ref = entry.get("baseline")
                expected_base = expected_baselines.get(rel_posix)
                base_entry = files.get(baseline_ref) if isinstance(baseline_ref, str) else None
                if (
                    expected_base is None
                    or baseline_ref != expected_base
                    or not isinstance(base_entry, dict)
                    or base_entry.get("tier") != "dist"
                    or base_entry.get("sha256") != expected_sha
                ):
                    malformed_entries.append(rel_posix)
                continue
            data_bytes: bytes | None = None
            if self.staged_scope and self._candidate_index_modes is not None:
                if rel_posix not in self._candidate_index_modes:
                    missing_dist.append(rel_posix)
                    continue
                proc = bc.git_run(self.root, ["show", f":{rel_posix}"], read_only=True)
                if proc.returncode != 0:
                    missing_dist.append(rel_posix)
                    continue
                data_bytes = proc.stdout
            else:
                try:
                    safe_p = bc.resolve_safe_path(
                        self.root, rel_posix, allow_symlink_leaf=False, allow_symlink_dirs=False
                    )
                except bc.PathSafetyError:
                    modified_dist.append(rel_posix)
                    continue
                if not safe_p.is_file():
                    missing_dist.append(rel_posix)
                    continue
                try:
                    data_bytes = safe_p.read_bytes()
                except OSError:
                    missing_dist.append(rel_posix)
                    continue
            actual_sha = hashlib.sha256(data_bytes).hexdigest()
            if actual_sha != expected_sha:
                modified_dist.append(rel_posix)

        if malformed_entries:
            self.manifest_status = {
                "status": "invalid",
                "template_version": template_version,
                "modified_dist": sorted(set(modified_dist)),
                "missing_dist": sorted(set(missing_dist)),
                "suppressed": False,
            }
            self.add(
                "engine_drift",
                "advisory",
                manifest_rel,
                f"_meta/manifest.json contains {len(malformed_entries)} malformed entry/entries: {', '.join(malformed_entries[:5])}",
            )
            return

        cfg_suppressed = bool(
            isinstance(self.config, dict)
            and isinstance(self.config.get("upgrade"), dict)
            and self.config["upgrade"].get("suppress_engine_drift_advisory") is True
        )
        suppressed = self.suppress_engine_drift or cfg_suppressed
        drifted = sorted(set(modified_dist) | set(missing_dist))
        self.manifest_status = {
            "status": "clean" if not drifted else "drifted",
            "template_version": template_version,
            "modified_dist": sorted(set(modified_dist)),
            "missing_dist": sorted(set(missing_dist)),
            "suppressed": suppressed,
        }
        if drifted and not suppressed:
            preview = ", ".join(drifted[:5])
            suffix = f" (+{len(drifted) - 5} more)" if len(drifted) > 5 else ""
            self.add(
                "engine_drift",
                "advisory",
                manifest_rel,
                (
                    f"{len(drifted)} manifest-owned core file(s) differ from template v{template_version}: "
                    f"{preview}{suffix}. Custom edits are allowed, but /brain-upgrade will flag them as conflicts "
                    "instead of auto-updating them (mute via state/config.json upgrade.suppress_engine_drift_advisory: true)."
                ),
            )

    def check_python_minimum(self) -> None:
        """Always enforce Python 3.11+ minimum in both --quick and --full modes."""
        if sys.version_info < bc.MIN_PYTHON_VERSION:
            py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
            self.add(
                "runtime_minimum",
                "blocking",
                ".",
                (
                    f"Python {py_ver} ({sys.executable}) is below required minimum {bc.MIN_PYTHON_STR}. "
                    "Use a maintained Python 3.11+ interpreter (e.g. Homebrew or Python.org on macOS) "
                    "by invoking it explicitly."
                ),
            )

    def run(self) -> dict[str, Any]:
        try:
            if not self.portable_only:
                self.check_python_minimum()
            self.check_portable_state_and_config()
            self.check_inventory()
            self.check_required_files_and_imports()
            self.check_symlink_parity()
            self.check_routing_table()
            self.check_merge_conflicts()
            self.check_link_integrity()
            self.check_memory_index_truth()
            self.check_lesson_promotion()
            self.check_constraints_log_guard()
            self.check_gitignore_and_remote_safety()
            self.check_secret_hygiene()
            self.check_harness_adapters()
            self.check_startup_context_budget()
            self.check_manifest_engine_drift()
            if not self.portable_only:
                self.check_search_wiring()
                self.check_session_and_checkpoint_wiring()
                self.check_phase_capabilities()
                if self.mode == "full":
                    self.check_runtime_probes()
        finally:
            if self._candidate_materialize_td is not None:
                self._candidate_materialize_td.cleanup()
                self._candidate_materialize_td = None
        blocking = [f for f in self.findings if f.severity == "blocking"]
        advisories = [f for f in self.findings if f.severity == "advisory"]
        pending = [f for f in self.findings if f.severity == "pending_phase"]

        status = "fail" if blocking else ("pass_with_pending_phases" if pending else "pass")
        return {
            "status": status,
            "passed": len(blocking) == 0,
            "mode": self.mode,
            "release_strict": self.release,
            "workspace_status": self.workspace_status,
            "workspace_id": self.workspace_id,
            "inventory": {
                "source": self.inventory.source if self.inventory else "none",
                "complete": self.inventory.complete if self.inventory else False,
                "file_count": len(self.inventory.files) if self.inventory else 0,
                "areas": self.inventory.areas if self.inventory else [],
                "excluded_nested_repos": self.inventory.excluded_nested_repos if self.inventory else [],
            },
            "search": self.search_status,
            "session_checkpoint": self.session_checkpoint_status,
            "dashboard": self.dashboard_status,
            "manifest": self.manifest_status,
            "startup_bytes": self.startup_bytes,
            "counts": {
                "blocking": len(blocking),
                "advisory": len(advisories),
                "pending_phase": len(pending),
            },
            "findings": [asdict(f) for f in self.findings],
            "runtime_probes": self.runtime_probes,
        }

def _format_finding(f: dict[str, Any]) -> str:
    loc = f"{f['path']}:{f['line']}" if f.get("line") else f["path"]
    return f"[{f['check']}] {loc} — {f['message']}"


def print_human(report: dict[str, Any]) -> None:
    print("=" * 68)
    print("SecondBrain Health Audit")
    print("=" * 68)
    mode_label = f"--{report['mode']}" + (" --release" if report["release_strict"] else "")
    print(f"Mode               : {mode_label}")
    print(f"Status             : {report['status']}")
    print(f"Workspace Identity : {report['workspace_status']}" + (f" ({report['workspace_id']})" if report["workspace_id"] else ""))
    inv = report["inventory"]
    print(
        f"Inventory          : {inv['file_count']} files via {inv['source']} "
        f"(complete={inv['complete']}, areas={', '.join(inv['areas']) or 'none'})"
    )
    if report.get("search"):
        sr = report["search"]
        print(
            f"Search             : entry_ok={sr.get('entry_ok')} | fts5={sr.get('fts5_available')} | "
            f"direct_fallback={sr.get('direct_fallback_available')} | db={sr.get('db_status')}"
        )
    if report.get("session_checkpoint"):
        sc = report["session_checkpoint"]
        print(
            f"Session/Checkpoint : ledger_ok={sc.get('ledger_entry_ok')} | "
            f"checkpoint_ok={sc.get('checkpoint_entry_ok')} | "
            f"pending_journals={sc.get('pending_recovery_journals', 0)}"
        )
    sb = report["startup_bytes"]
    print(
        f"Startup Context    : core {sb.get('core_total', 0):,} B | "
        f"max area chain {sb.get('max_chain_total', 0):,} B (raw UTF-8 file bytes; advisory cap 32,768 B)"
    )
    counts = report["counts"]
    print(
        f"Findings           : {counts['blocking']} blocking | "
        f"{counts['advisory']} advisory | {counts['pending_phase']} pending future-phase"
    )
    print("-" * 68)

    for severity, heading in (
        ("blocking", "BLOCKING FAILURES"),
        ("pending_phase", "PENDING FUTURE-PHASE CAPABILITIES (not yet implemented)"),
        ("advisory", "ADVISORIES"),
    ):
        items = [f for f in report["findings"] if f["severity"] == severity]
        if items:
            print(f"{heading}:")
            for item in items:
                print(f"  - {_format_finding(item)}")

    if report["runtime_probes"]:
        print("RUNTIME PROBES:")
        for key, val in report["runtime_probes"].items():
            print(f"  - {key}: {val}")

    if report["passed"] and counts["pending_phase"] == 0:
        print("Result: PASS")
    elif report["passed"]:
        print("Result: PASS (Phase 3A–3C integrity checks green; Phase 3D–4 capabilities still pending)")
    else:
        print("Result: FAIL")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SecondBrain unified health and integrity checker")
    parser.add_argument("--root", type=Path, default=None, help="Override workspace root directory")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--quick", action="store_true", help="Run fast deterministic workspace checks (default)")
    group.add_argument("--full", action="store_true", help="Run workspace checks plus local runtime probes")
    parser.add_argument(
        "--release",
        action="store_true",
        help="Strict release mode: treat unimplemented future-phase capabilities as blocking failures",
    )
    parser.add_argument(
        "--staged-scope",
        action="store_true",
        help="Resolve Markdown links, memory index, and lesson promotions strictly against the candidate Git index tree",
    )
    parser.add_argument(
        "--suppress-engine-drift",
        action="store_true",
        help="Suppress non-blocking advisory for locally modified manifest-owned core files",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON report")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = args.root.resolve() if args.root else bc.default_repo_root()
    mode = "full" if args.full else "quick"
    auditor = HealthAuditor(
        root,
        mode=mode,
        release=args.release,
        staged_scope=args.staged_scope,
        suppress_engine_drift=args.suppress_engine_drift,
    )
    report = auditor.run()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print_human(report)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
