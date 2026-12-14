#!/usr/bin/env python3
"""Deterministic, offline SecondBrain template upgrader and manifest tool.

Manages `_meta/manifest.json` and `_meta/baselines/` for template-derived
SecondBrain repositories that share no Git history with upstream releases.

Key invariants:
- Strictly offline: reads only from a user-supplied local `--from` directory.
- Never modifies user-owned knowledge (`personal/`, `work/`, `lab/`, `memory/`,
  `README.md`, `constraints-log.md`, `skills/lessons.md`, `state/workspace.json`,
  `state/session-reviews/`, `state/session-observations/`, `dashboard/`,
  `scratch/`, `*/code/`).
- Three-way hash verification (`base`, `local`, `target`) for all `dist` files.
- Schema `1 -> 1` additive key merge for `state/config.json`, validated before write.
- Never silently overwrites user-edited `AGENTS.md`, `constraints.md`, or `.gitignore`.
- Recoverable apply: journals original bytes and POSIX modes under
  `local/upgrade-journals/` before mutating, preserves executable `0755` bits,
  and publishes `_meta/manifest.json` last.
"""

from __future__ import annotations

import argparse
import base64
import copy
import difflib
import errno
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True
_META_DIR = Path(__file__).resolve().parent
if str(_META_DIR) not in sys.path:
    sys.path.insert(0, str(_META_DIR))

import brain_common as bc  # noqa: E402

MANIFEST_VERSION = 1
MANIFEST_REL_PATH = "_meta/manifest.json"
BASELINES_REL_DIR = "_meta/baselines"
UPGRADE_JOURNAL_REL_DIR = "local/upgrade-journals"
UPGRADE_ANCESTORS_REL_DIR = "local/upgrade-ancestors"
UPGRADE_LOCK_REL_PATH = "local/locks/upgrade.lock"

HEX64_RE = re.compile(r"\A[0-9a-f]{64}\Z")
SEMVER_RE = re.compile(r"\A\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?\Z")
ALLOWED_MODES = frozenset({"0644", "0755"})
ALLOWED_TIERS = frozenset({"dist", "shared"})

SHARED_FILE_BASELINES: dict[str, str] = {
    "AGENTS.md": f"{BASELINES_REL_DIR}/AGENTS.md.base",
    "constraints.md": f"{BASELINES_REL_DIR}/constraints.md.base",
    "state/config.json": f"{BASELINES_REL_DIR}/state__config.json.base",
    ".gitignore": f"{BASELINES_REL_DIR}/gitignore.base",
}

ALLOWED_DIST_PREFIXES: tuple[str, ...] = (
    "_meta/",
    "skills/rituals/",
    ".agents/skills/brain-",
)

FORBIDDEN_MANIFEST_PREFIXES: tuple[str, ...] = (
    "personal/",
    "work/",
    "lab/",
    "memory/",
    "local/",
    "scratch/",
    "secrets/",
    "dashboard/",
    "_inbox/",
    "_templates/",
    "state/session-reviews/",
    "state/session-observations/",
    ".git/",
)

FORBIDDEN_MANIFEST_EXACT: frozenset[str] = frozenset(
    {
        MANIFEST_REL_PATH,
        "README.md",
        "CLAUDE.md",
        "GEMINI.md",
        "LICENSE",
        "constraints-log.md",
        "skills/lessons.md",
        "state/workspace.json",
    }
)


class UpgradeError(RuntimeError):
    """Structured fatal error during manifest validation, planning, or apply."""


@dataclass
class PlannedAction:
    path: str
    tier: str
    action: str  # add | update | remove | merge_config | keep_local | manual_merge | unchanged | already_removed | conflict
    reason: str
    base_sha256: str | None = None
    local_sha256: str | None = None
    target_sha256: str | None = None
    target_mode: str | None = None
    added_config_keys: list[str] = field(default_factory=list)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _mode_str_from_stat(st: os.stat_result) -> str:
    return "0755" if (st.st_mode & 0o111) else "0644"


def _mode_int(mode_str: str) -> int:
    if mode_str not in ALLOWED_MODES:
        raise UpgradeError(f"Unsupported POSIX mode '{mode_str}'; allowed: {sorted(ALLOWED_MODES)}")
    return int(mode_str, 8)


def check_platform_support() -> list[str]:
    """Return blocking platform errors when POSIX atomic/lock primitives are unavailable."""
    errors: list[str] = []
    if os.name == "nt":
        errors.append(
            "Native Windows is not supported for --apply/--recover yet (requires POSIX flock and O_NOFOLLOW; see Issue #2)."
        )
    if not hasattr(os, "O_NOFOLLOW"):
        errors.append("Platform lacks os.O_NOFOLLOW required for symlink-safe file operations.")
    try:
        import fcntl  # noqa: F401
    except ImportError:
        errors.append("Platform lacks fcntl required for FileLock concurrency protection.")
    return errors


def is_allowed_manifest_path(rel_posix: str, tier: str) -> tuple[bool, str | None]:
    """Validate that `rel_posix` is strictly permitted for the given ownership tier."""
    try:
        norm = bc.normalize_rel_posix(rel_posix, strip_whitespace=False, normalize_separators=False)
    except bc.PathSafetyError as exc:
        return False, str(exc)
    if norm != rel_posix:
        return False, f"Non-canonical manifest path '{rel_posix}' (expected '{norm}')"
    if norm in FORBIDDEN_MANIFEST_EXACT:
        return False, f"Protected user or generated path cannot be manifest-managed: '{norm}'"
    for pref in FORBIDDEN_MANIFEST_PREFIXES:
        if norm.startswith(pref):
            return False, f"Protected path prefix '{pref}' cannot be manifest-managed: '{norm}'"
    if "/code/" in f"/{norm}" or "/__pycache__/" in f"/{norm}" or norm.endswith(".pyc"):
        return False, f"Excluded path cannot be manifest-managed: '{norm}'"

    if tier == "shared":
        if norm not in SHARED_FILE_BASELINES:
            return False, f"Unsupported shared path '{norm}'; allowed: {sorted(SHARED_FILE_BASELINES)}"
        return True, None
    if tier == "dist":
        if not any(norm.startswith(pref) for pref in ALLOWED_DIST_PREFIXES):
            return False, f"Dist path '{norm}' is outside allowed prefixes {ALLOWED_DIST_PREFIXES}"
        return True, None
    return False, f"Unknown tier '{tier}'"


def _read_regular_file_bytes(root_real: Path, rel_posix: str) -> tuple[bytes, str, int] | None:
    """Safely read a regular in-root file without following symlinks.

    Returns `(bytes, normalized_mode_str, raw_mode_int)` or `None` if absent.
    """
    safe_path = bc.resolve_safe_path(root_real, rel_posix, allow_symlink_leaf=False, allow_symlink_dirs=False)
    if not os.path.lexists(safe_path):
        return None
    st = os.lstat(safe_path)
    if stat.S_ISLNK(st.st_mode):
        raise UpgradeError(f"Symlink rejected at managed path: '{rel_posix}'")
    if not stat.S_ISREG(st.st_mode):
        raise UpgradeError(f"Non-regular file rejected at managed path: '{rel_posix}'")
    fd, st_fd = bc.open_regular_nofollow_path(safe_path)
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), _mode_str_from_stat(st_fd), stat.S_IMODE(st_fd.st_mode)
    finally:
        os.close(fd)


def _open_existing_dir_nofollow(root_real: Path, parent_rel: str) -> int | None:
    """Open an existing directory inside `root_real` walking every component with `O_NOFOLLOW | O_DIRECTORY`."""
    dir_flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        dir_flags |= os.O_DIRECTORY
    nofollow_flags = dir_flags
    if hasattr(os, "O_NOFOLLOW"):
        nofollow_flags |= os.O_NOFOLLOW

    cur_fd = os.open(str(root_real), dir_flags)
    try:
        if not parent_rel:
            return cur_fd
        for seg in parent_rel.split("/"):
            try:
                next_fd = os.open(seg, nofollow_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                os.close(cur_fd)
                return None
            except OSError as exc:
                os.close(cur_fd)
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise bc.PathSafetyError(f"Symlink or non-directory rejected in path: '{parent_rel}'") from exc
                raise
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        try:
            os.close(cur_fd)
        except OSError:
            pass
        raise


def _unlink_regular_within_root(root_real: Path, rel_posix: str, expected_bytes: bytes | None = None) -> None:
    """Safely remove a regular file strictly inside `root_real` anchored to an `O_NOFOLLOW` parent `dir_fd`."""
    norm = bc.normalize_rel_posix(rel_posix, strip_whitespace=False, normalize_separators=False)
    slash_idx = norm.rfind("/")
    parent_rel = norm[:slash_idx] if slash_idx != -1 else ""
    leaf = norm[slash_idx + 1 :] if slash_idx != -1 else norm

    dir_fd = _open_existing_dir_nofollow(root_real, parent_rel)
    if dir_fd is None:
        return
    read_flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        read_flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        read_flags |= os.O_NONBLOCK
    try:
        try:
            st = os.lstat(leaf, dir_fd=dir_fd)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise bc.PathSafetyError(f"Symlink or non-regular file rejected for removal: '{norm}'")
        try:
            rfd = os.open(leaf, read_flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise bc.PathSafetyError(f"Symlink file rejected for removal: '{norm}'") from exc
            raise
        try:
            st_fd = os.fstat(rfd)
            if not stat.S_ISREG(st_fd.st_mode):
                raise bc.PathSafetyError(f"Non-regular file rejected for removal: '{norm}'")
            chunks: list[bytes] = []
            while True:
                c = os.read(rfd, 65536)
                if not c:
                    break
                chunks.append(c)
            cur_bytes = b"".join(chunks)
        finally:
            os.close(rfd)
        if expected_bytes is not None and cur_bytes != expected_bytes:
            raise UpgradeError(f"Concurrent modification detected before removing '{norm}'")
        os.unlink(leaf, dir_fd=dir_fd)
        if os.name != "nt":
            os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def validate_manifest_data(data: Any) -> list[str]:
    """Validate `_meta/manifest.json` structure and path safety."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["Manifest must be a JSON object"]
    if data.get("manifest_version") != MANIFEST_VERSION or isinstance(data.get("manifest_version"), bool):
        errors.append(f"manifest_version must be integer {MANIFEST_VERSION}")
    ver = data.get("template_version")
    if not isinstance(ver, str) or not SEMVER_RE.match(ver):
        errors.append("template_version must be a valid SemVer string (e.g. '1.1.0')")
    cfg_ver = data.get("config_schema_version")
    if cfg_ver != bc.SCHEMA_VERSION or isinstance(cfg_ver, bool):
        errors.append(f"config_schema_version must be integer {bc.SCHEMA_VERSION}")
    bdir = data.get("baselines_dir")
    if bdir != BASELINES_REL_DIR:
        errors.append(f"baselines_dir must be '{BASELINES_REL_DIR}'")

    files = data.get("files")
    if not isinstance(files, dict) or not files:
        errors.append("files must be a non-empty object mapping relative paths to entries")
        return errors

    for rel_posix, entry in files.items():
        if not isinstance(rel_posix, str):
            errors.append("Manifest file keys must be strings")
            continue
        if not isinstance(entry, dict):
            errors.append(f"Manifest entry for '{rel_posix}' must be an object")
            continue
        tier = entry.get("tier")
        if not isinstance(tier, str) or tier not in ALLOWED_TIERS:
            errors.append(f"Manifest entry '{rel_posix}' has invalid tier '{tier}'")
            continue
        ok, path_err = is_allowed_manifest_path(rel_posix, tier)
        if not ok:
            errors.append(path_err or f"Disallowed path '{rel_posix}'")
            continue
        mode = entry.get("mode")
        if not isinstance(mode, str) or mode not in ALLOWED_MODES:
            errors.append(f"Manifest entry '{rel_posix}' has invalid mode '{mode}'")
        sha = entry.get("sha256")
        if not isinstance(sha, str) or not HEX64_RE.match(sha):
            errors.append(f"Manifest entry '{rel_posix}' has invalid sha256")
            continue
        if tier == "shared":
            expected_base = SHARED_FILE_BASELINES[rel_posix]
            if entry.get("baseline") != expected_base:
                errors.append(f"Shared entry '{rel_posix}' must declare baseline '{expected_base}'")
            elif expected_base not in files or not isinstance(files.get(expected_base), dict):
                errors.append(f"Shared entry '{rel_posix}' baseline '{expected_base}' missing from manifest files")
            elif files[expected_base].get("tier") != "dist":
                errors.append(f"Baseline '{expected_base}' must have tier 'dist'")
            elif files[expected_base].get("sha256") != sha:
                errors.append(f"Baseline '{expected_base}' sha256 does not match shared entry '{rel_posix}'")

    return errors


def load_manifest_with_bytes(root: Path) -> tuple[dict[str, Any] | None, bytes | None, list[str]]:
    """Safely load, return raw bytes, and validate `_meta/manifest.json` from `root`."""
    root_real = root.resolve()
    try:
        info = _read_regular_file_bytes(root_real, MANIFEST_REL_PATH)
    except (bc.PathSafetyError, UpgradeError, OSError) as exc:
        return None, None, [str(exc)]
    if info is None:
        return None, None, [f"Missing {MANIFEST_REL_PATH}"]
    raw, _, _ = info
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, raw, [f"Cannot parse {MANIFEST_REL_PATH}: {exc}"]
    errs = validate_manifest_data(data)
    if errs:
        return None, raw, errs
    return data, raw, []


def load_manifest(root: Path) -> tuple[dict[str, Any] | None, list[str]]:
    """Safely load and validate `_meta/manifest.json` from `root`."""
    data, _, errs = load_manifest_with_bytes(root)
    return data, errs


def discover_canonical_dist_files(root: Path) -> list[str]:
    """Deterministically discover canonical `dist` files in `root` for manifest generation/checking."""
    root_real = root.resolve()
    found: set[str] = set()

    # 1. `_meta/*.py`, `_meta/guides/*.md`, `_meta/tests/*.py`, `_meta/baselines/*.base`
    meta_dir = root_real / "_meta"
    if meta_dir.is_dir():
        for p in sorted(meta_dir.iterdir()):
            if p.is_file() and not p.is_symlink() and p.suffix == ".py":
                found.add(f"_meta/{p.name}")
        for sub, suffix in (("guides", ".md"), ("tests", ".py"), ("baselines", ".base")):
            sub_dir = meta_dir / sub
            if sub_dir.is_dir() and not sub_dir.is_symlink():
                for p in sorted(sub_dir.iterdir()):
                    if p.is_file() and not p.is_symlink() and p.suffix == suffix:
                        found.add(f"_meta/{sub}/{p.name}")

    # 2. `skills/rituals/*.md`
    rituals_dir = root_real / "skills" / "rituals"
    if rituals_dir.is_dir() and not rituals_dir.is_symlink():
        for p in sorted(rituals_dir.iterdir()):
            if p.is_file() and not p.is_symlink() and p.suffix == ".md":
                found.add(f"skills/rituals/{p.name}")

    # 3. `.agents/skills/brain-*/SKILL.md`
    skills_dir = root_real / ".agents" / "skills"
    if skills_dir.is_dir() and not skills_dir.is_symlink():
        for child in sorted(skills_dir.iterdir()):
            if child.is_dir() and not child.is_symlink() and child.name.startswith("brain-"):
                skill_md = child / "SKILL.md"
                if skill_md.is_file() and not skill_md.is_symlink():
                    found.add(f".agents/skills/{child.name}/SKILL.md")

    return sorted(found)


def write_manifest_and_baselines(root: Path, template_version: str) -> dict[str, Any]:
    """Generate `_meta/baselines/*.base` and `_meta/manifest.json` deterministically for a release."""
    if not SEMVER_RE.match(template_version):
        raise UpgradeError(f"Invalid --version '{template_version}'; expected SemVer like '1.1.0'")
    root_real = root.resolve()

    # Copy canonical shared files into `_meta/baselines/*.base` first.
    shared_bytes: dict[str, tuple[bytes, str]] = {}
    for shared_rel, base_rel in sorted(SHARED_FILE_BASELINES.items()):
        info = _read_regular_file_bytes(root_real, shared_rel)
        if info is None:
            raise UpgradeError(f"Required shared file missing: '{shared_rel}'")
        content, mode_str, _ = info
        shared_bytes[shared_rel] = (content, mode_str)
        bc.atomic_write_within_root(root_real, base_rel, content, mode=0o644)

    files_map: dict[str, dict[str, Any]] = {}
    for dist_rel in discover_canonical_dist_files(root_real):
        info = _read_regular_file_bytes(root_real, dist_rel)
        if info is None:
            continue
        content, mode_str, _ = info
        files_map[dist_rel] = {
            "tier": "dist",
            "mode": mode_str,
            "sha256": _sha256_bytes(content),
        }

    for shared_rel, base_rel in sorted(SHARED_FILE_BASELINES.items()):
        content, mode_str = shared_bytes[shared_rel]
        files_map[shared_rel] = {
            "tier": "shared",
            "mode": mode_str,
            "sha256": _sha256_bytes(content),
            "baseline": base_rel,
        }

    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "template_version": template_version,
        "config_schema_version": bc.SCHEMA_VERSION,
        "baselines_dir": BASELINES_REL_DIR,
        "files": dict(sorted(files_map.items())),
    }
    errs = validate_manifest_data(manifest)
    if errs:
        raise UpgradeError("Generated manifest failed validation: " + "; ".join(errs))

    payload = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    bc.atomic_write_within_root(root_real, MANIFEST_REL_PATH, payload, mode=0o644)
    return manifest


def check_manifest_integrity(root: Path, *, check_shared: bool = True) -> dict[str, Any]:
    """Verify `_meta/manifest.json` matches files on disk in `root`."""
    root_real = root.resolve()
    manifest, errs = load_manifest(root_real)
    if manifest is None:
        return {"ok": False, "template_version": None, "errors": errs, "modified_dist": [], "missing_dist": []}

    errors: list[str] = []
    modified_dist: list[str] = []
    missing_dist: list[str] = []
    modified_shared: list[str] = []

    files = manifest["files"]
    for rel_posix, entry in sorted(files.items()):
        tier = entry["tier"]
        try:
            info = _read_regular_file_bytes(root_real, rel_posix)
        except (bc.PathSafetyError, UpgradeError, OSError) as exc:
            errors.append(f"{rel_posix}: {exc}")
            continue
        if info is None:
            if tier == "dist":
                missing_dist.append(rel_posix)
                errors.append(f"Missing manifest dist file: '{rel_posix}'")
            elif check_shared:
                errors.append(f"Missing manifest shared file: '{rel_posix}'")
            continue
        raw, mode_str, _ = info
        actual_sha = _sha256_bytes(raw)
        if tier == "dist":
            if actual_sha != entry["sha256"]:
                modified_dist.append(rel_posix)
                errors.append(f"Hash mismatch for dist file '{rel_posix}'")
            elif os.name != "nt" and mode_str != entry["mode"]:
                modified_dist.append(rel_posix)
                errors.append(f"Mode mismatch for dist file '{rel_posix}': expected {entry['mode']}, got {mode_str}")
        elif check_shared and actual_sha != entry["sha256"]:
            modified_shared.append(rel_posix)
            errors.append(f"Hash mismatch for shared file '{rel_posix}' (re-run --write-manifest for release parity)")

    if check_shared:
        discovered = set(discover_canonical_dist_files(root_real))
        declared_dist = {k for k, v in files.items() if v["tier"] == "dist"}
        undeclared = sorted(discovered - declared_dist)
        for rel_posix in undeclared:
            errors.append(f"Undeclared canonical dist file not in manifest: '{rel_posix}'")

    return {
        "ok": len(errors) == 0,
        "template_version": manifest["template_version"],
        "file_count": len(files),
        "modified_dist": sorted(set(modified_dist)),
        "missing_dist": sorted(set(missing_dist)),
        "modified_shared": sorted(set(modified_shared)),
        "errors": errors,
    }


def _merge_dicts_additive(
    local_obj: dict[str, Any],
    target_obj: dict[str, Any],
    prefix: str = "",
) -> tuple[dict[str, Any], list[str]]:
    """Recursively add keys present in `target_obj` that are missing from `local_obj` without overwriting values."""
    merged = copy.deepcopy(local_obj)
    added_keys: list[str] = []
    for key, target_val in target_obj.items():
        full_key = f"{prefix}.{key}" if prefix else key
        if key not in merged:
            merged[key] = copy.deepcopy(target_val)
            added_keys.append(full_key)
        elif isinstance(merged[key], dict) and isinstance(target_val, dict):
            sub_merged, sub_added = _merge_dicts_additive(merged[key], target_val, full_key)
            merged[key] = sub_merged
            added_keys.extend(sub_added)
    return merged, added_keys


def merge_config_additive(
    base_raw: bytes,
    local_raw: bytes,
    target_raw: bytes,
) -> tuple[bytes | None, list[str], str | None]:
    """Perform schema `1 -> 1` additive merge on `state/config.json`.

    Returns `(merged_bytes_or_none, added_keys, error_message_or_none)`.
    """
    try:
        base_cfg = json.loads(base_raw.decode("utf-8"))
        local_cfg = json.loads(local_raw.decode("utf-8"))
        target_cfg = json.loads(target_raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, [], f"Invalid JSON while merging state/config.json: {exc}"

    if not all(isinstance(obj, dict) for obj in (base_cfg, local_cfg, target_cfg)):
        return None, [], "state/config.json must be a JSON object across base, local, and target"

    b_ver = base_cfg.get("schema_version")
    l_ver = local_cfg.get("schema_version")
    t_ver = target_cfg.get("schema_version")
    if b_ver != bc.SCHEMA_VERSION or l_ver != bc.SCHEMA_VERSION or t_ver != bc.SCHEMA_VERSION:
        return (
            None,
            [],
            f"Unsupported state/config.json schema migration ({b_ver} / {l_ver} -> {t_ver}); only schema {bc.SCHEMA_VERSION} -> {bc.SCHEMA_VERSION} additive merge is supported",
        )

    merged, added_keys = _merge_dicts_additive(local_cfg, target_cfg)
    cfg_errs = bc.validate_config(merged)
    if cfg_errs:
        return None, [], "Merged state/config.json failed validation: " + "; ".join(cfg_errs)

    if not added_keys:
        return None, [], None
    merged_bytes = (json.dumps(merged, indent=2) + "\n").encode("utf-8")
    return merged_bytes, added_keys, None


def verify_source_release(source_root: Path) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Verify `<source>/_meta/manifest.json` and read all declared source files with SHA-256 checks."""
    src_real = source_root.resolve()
    if not src_real.is_dir():
        raise UpgradeError(f"Source release directory does not exist: {source_root}")
    manifest, errs = load_manifest(src_real)
    if manifest is None:
        raise UpgradeError("Invalid source release manifest: " + "; ".join(errs))

    blobs: dict[str, bytes] = {}
    for rel_posix, entry in sorted(manifest["files"].items()):
        info = _read_regular_file_bytes(src_real, rel_posix)
        if info is None:
            raise UpgradeError(f"Source release is missing declared file '{rel_posix}'")
        raw, _, _ = info
        actual_sha = _sha256_bytes(raw)
        if actual_sha != entry["sha256"]:
            raise UpgradeError(
                f"Source release file '{rel_posix}' failed SHA-256 verification "
                f"(expected {entry['sha256'][:12]}..., got {actual_sha[:12]}...)"
            )
        blobs[rel_posix] = raw

    # Always validate source `state/config.json` schema before planning any update.
    if bc.CONFIG_REL_PATH in blobs:
        try:
            src_cfg = json.loads(blobs[bc.CONFIG_REL_PATH].decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise UpgradeError(f"Source release {bc.CONFIG_REL_PATH} is not valid JSON: {exc}") from exc
        cfg_errs = bc.validate_config(src_cfg)
        if cfg_errs:
            raise UpgradeError(
                f"Source release {bc.CONFIG_REL_PATH} failed schema validation: " + "; ".join(cfg_errs)
            )
    return manifest, blobs


def check_git_preflight(target_root: Path, touched_paths: set[str]) -> list[str]:
    """Ensure no in-progress Git merge/rebase or staged changes conflict with `touched_paths`."""
    errors: list[str] = []
    if not os.path.lexists(target_root / ".git"):
        return errors

    git_dir_proc = bc.git_run(target_root, ["rev-parse", "--git-dir"], read_only=True)
    if git_dir_proc.returncode != 0:
        return ["Unable to inspect target Git repository metadata"]
    git_dir_raw = git_dir_proc.stdout.decode("utf-8", errors="replace").strip()
    git_dir = Path(git_dir_raw) if os.path.isabs(git_dir_raw) else (target_root / git_dir_raw)

    for marker in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG"):
        if (git_dir / marker).exists():
            errors.append(f"Refusing upgrade while Git operation is in progress ({marker} present)")
    for marker_dir in ("rebase-merge", "rebase-apply"):
        if (git_dir / marker_dir).exists():
            errors.append(f"Refusing upgrade while Git rebase is in progress ({marker_dir} present)")

    unmerged = bc.git_run(target_root, ["diff", "--name-only", "--diff-filter=U"], read_only=True)
    if unmerged.returncode == 0 and unmerged.stdout.strip():
        errors.append("Refusing upgrade while unmerged Git conflict entries exist in index")

    staged = bc.git_run(target_root, ["diff", "--cached", "--name-only", "-z"], read_only=True)
    if staged.returncode != 0:
        errors.append("Unable to inspect staged Git changes")
    else:
        staged_paths = {p for p in staged.stdout.decode("utf-8", errors="replace").split("\x00") if p}
        overlap = sorted(staged_paths & touched_paths)
        if overlap:
            errors.append(
                "Refusing upgrade because staged Git changes overlap upgrade paths: " + ", ".join(overlap)
            )
    return errors


def build_upgrade_plan(
    source_root: Path,
    target_root: Path,
) -> tuple[dict[str, Any], dict[str, bytes], dict[str, bytes]]:
    """Compute a deterministic 3-way upgrade plan without modifying disk.

    Returns `(plan_report, source_blobs, merged_config_blobs)`.
    """
    src_real = source_root.resolve()
    tgt_real = target_root.resolve()
    if src_real == tgt_real:
        raise UpgradeError("Source release directory and target repository must be different directories")

    target_manifest, src_blobs = verify_source_release(src_real)
    base_manifest, base_manifest_bytes, base_errs = load_manifest_with_bytes(tgt_real)
    if base_manifest is None or base_manifest_bytes is None:
        raise UpgradeError(
            "Target repository has no valid `_meta/manifest.json` ("
            + "; ".join(base_errs)
            + "). Pre-manifest `v1.0.0` repositories are not auto-upgradeable."
        )

    base_files = base_manifest["files"]
    target_files = target_manifest["files"]
    actions: list[PlannedAction] = []
    merged_blobs: dict[str, bytes] = {}

    # 1. Evaluate all files declared in target manifest.
    for rel_posix, t_entry in sorted(target_files.items()):
        tier = t_entry["tier"]
        t_sha = t_entry["sha256"]
        t_mode = t_entry["mode"]
        b_entry = base_files.get(rel_posix)
        b_sha = b_entry["sha256"] if b_entry else None

        info = _read_regular_file_bytes(tgt_real, rel_posix)
        local_bytes = info[0] if info is not None else None
        local_mode = info[1] if info is not None else None
        l_sha = _sha256_bytes(local_bytes) if local_bytes is not None else None

        if tier == "dist":
            if b_entry is None:
                if local_bytes is None:
                    actions.append(
                        PlannedAction(rel_posix, tier, "add", "New template distribution file", None, None, t_sha, t_mode)
                    )
                elif l_sha == t_sha:
                    if os.name != "nt" and local_mode != t_mode:
                        actions.append(
                            PlannedAction(rel_posix, tier, "update", f"Align POSIX mode to {t_mode}", None, l_sha, t_sha, t_mode)
                        )
                    else:
                        actions.append(
                            PlannedAction(rel_posix, tier, "unchanged", "Already matches target release", None, l_sha, t_sha, t_mode)
                        )
                else:
                    actions.append(
                        PlannedAction(
                            rel_posix,
                            tier,
                            "conflict",
                            "Destination path already exists with different content",
                            None,
                            l_sha,
                            t_sha,
                            t_mode,
                        )
                    )
            else:
                if local_bytes is None:
                    actions.append(
                        PlannedAction(
                            rel_posix,
                            tier,
                            "conflict",
                            "Previously tracked distribution file is missing locally",
                            b_sha,
                            None,
                            t_sha,
                            t_mode,
                        )
                    )
                elif l_sha == t_sha:
                    if os.name != "nt" and local_mode != t_mode:
                        actions.append(
                            PlannedAction(rel_posix, tier, "update", f"Align POSIX mode to {t_mode}", b_sha, l_sha, t_sha, t_mode)
                        )
                    else:
                        actions.append(
                            PlannedAction(rel_posix, tier, "unchanged", "Already matches target release", b_sha, l_sha, t_sha, t_mode)
                        )
                elif l_sha == b_sha:
                    actions.append(
                        PlannedAction(
                            rel_posix,
                            tier,
                            "update",
                            "Unmodified local distribution file; safe atomic update",
                            b_sha,
                            l_sha,
                            t_sha,
                            t_mode,
                        )
                    )
                else:
                    actions.append(
                        PlannedAction(
                            rel_posix,
                            tier,
                            "conflict",
                            "Local edits detected in template-owned distribution file",
                            b_sha,
                            l_sha,
                            t_sha,
                            t_mode,
                        )
                    )
        else:
            # tier == "shared"
            if local_bytes is None:
                actions.append(
                    PlannedAction(
                        rel_posix,
                        tier,
                        "conflict",
                        "Required shared file is missing locally",
                        b_sha,
                        None,
                        t_sha,
                        t_mode,
                    )
                )
            elif l_sha == t_sha:
                actions.append(
                    PlannedAction(rel_posix, tier, "unchanged", "Shared file already matches target release", b_sha, l_sha, t_sha, t_mode)
                )
            elif b_sha is not None and l_sha == b_sha:
                actions.append(
                    PlannedAction(
                        rel_posix,
                        tier,
                        "update",
                        "Unmodified shared file; safe atomic update",
                        b_sha,
                        l_sha,
                        t_sha,
                        t_mode,
                    )
                )
            elif rel_posix == bc.CONFIG_REL_PATH:
                # Attempt schema 1 -> 1 additive merge using installed baseline copy.
                base_rel = (b_entry or {}).get("baseline") or SHARED_FILE_BASELINES[rel_posix]
                base_info = _read_regular_file_bytes(tgt_real, base_rel)
                if base_info is None:
                    actions.append(
                        PlannedAction(
                            rel_posix,
                            tier,
                            "conflict",
                            f"Missing installed config baseline '{base_rel}' for safe merge",
                            b_sha,
                            l_sha,
                            t_sha,
                            t_mode,
                        )
                    )
                else:
                    merged_bytes, added_keys, merge_err = merge_config_additive(
                        base_info[0], local_bytes, src_blobs[rel_posix]
                    )
                    if merge_err is not None:
                        actions.append(
                            PlannedAction(rel_posix, tier, "conflict", merge_err, b_sha, l_sha, t_sha, t_mode)
                        )
                    elif merged_bytes is not None:
                        merged_blobs[rel_posix] = merged_bytes
                        actions.append(
                            PlannedAction(
                                rel_posix,
                                tier,
                                "merge_config",
                                f"Additive schema-1 config merge ({len(added_keys)} new key(s))",
                                b_sha,
                                l_sha,
                                _sha256_bytes(merged_bytes),
                                t_mode,
                                added_config_keys=added_keys,
                            )
                        )
                    else:
                        actions.append(
                            PlannedAction(
                                rel_posix,
                                tier,
                                "keep_local",
                                "User-customized state/config.json already contains all target schema-1 keys",
                                b_sha,
                                l_sha,
                                t_sha,
                                t_mode,
                            )
                        )
            else:
                actions.append(
                    PlannedAction(
                        rel_posix,
                        tier,
                        "manual_merge",
                        "User-customized shared file preserved; inspect --diff-shared to review new capabilities",
                        b_sha,
                        l_sha,
                        t_sha,
                        t_mode,
                    )
                )

    # 2. Evaluate removed/renamed `dist` files present in base manifest but absent in target manifest.
    target_lower_map = {k.lower(): k for k in target_files}
    for rel_posix, b_entry in sorted(base_files.items()):
        if rel_posix in target_files:
            continue
        if b_entry["tier"] != "dist":
            continue
        b_sha = b_entry["sha256"]
        if rel_posix.lower() in target_lower_map:
            actions.append(
                PlannedAction(
                    rel_posix,
                    "dist",
                    "conflict",
                    f"Case-only rename collision with '{target_lower_map[rel_posix.lower()]}'; resolve manually",
                    b_sha,
                    None,
                    None,
                    None,
                )
            )
            continue
        info = _read_regular_file_bytes(tgt_real, rel_posix)
        if info is None:
            actions.append(
                PlannedAction(rel_posix, "dist", "already_removed", "Obsolete dist file already absent", b_sha, None, None, None)
            )
            continue
        l_sha = _sha256_bytes(info[0])
        if l_sha == b_sha:
            actions.append(
                PlannedAction(
                    rel_posix,
                    "dist",
                    "remove",
                    "Unmodified obsolete dist file removed in target release",
                    b_sha,
                    l_sha,
                    None,
                    None,
                )
            )
        else:
            actions.append(
                PlannedAction(
                    rel_posix,
                    "dist",
                    "conflict",
                    "Obsolete dist file was modified locally; refusing to delete silently",
                    b_sha,
                    l_sha,
                    None,
                    None,
                )
            )

    conflicts = [a for a in actions if a.action == "conflict"]
    manual_merges = [a for a in actions if a.action == "manual_merge"]
    counts: dict[str, int] = {}
    for act in actions:
        counts[act.action] = counts.get(act.action, 0) + 1

    report = {
        "from_version": base_manifest["template_version"],
        "to_version": target_manifest["template_version"],
        "source_root": str(src_real),
        "target_root": str(tgt_real),
        "can_apply": len(conflicts) == 0,
        "counts": counts,
        "conflicts": [asdict(a) for a in conflicts],
        "manual_merges": [asdict(a) for a in manual_merges],
        "actions": [asdict(a) for a in actions],
        "target_manifest": target_manifest,
        "base_manifest_sha256": _sha256_bytes(base_manifest_bytes),
    }
    return report, src_blobs, merged_blobs


def compute_shared_diffs(source_root: Path, target_root: Path) -> dict[str, dict[str, str]]:
    """Compute unified `base -> release` and `base -> local` diffs for all shared files."""
    src_real = source_root.resolve()
    tgt_real = target_root.resolve()
    _, src_blobs = verify_source_release(src_real)
    base_manifest, base_errs = load_manifest(tgt_real)
    if base_manifest is None:
        raise UpgradeError("Cannot diff shared files without installed manifest: " + "; ".join(base_errs))

    diffs: dict[str, dict[str, str]] = {}
    for shared_rel, base_rel in sorted(SHARED_FILE_BASELINES.items()):
        # Prefer preserved pre-apply merge ancestor if present under `local/upgrade-ancestors/`.
        anc_rel = f"{UPGRADE_ANCESTORS_REL_DIR}/{Path(base_rel).name}"
        base_info = _read_regular_file_bytes(tgt_real, anc_rel) or _read_regular_file_bytes(tgt_real, base_rel)
        local_info = _read_regular_file_bytes(tgt_real, shared_rel)
        target_bytes = src_blobs.get(shared_rel)
        if base_info is None or local_info is None or target_bytes is None:
            diffs[shared_rel] = {
                "base_to_release": "(unavailable: missing baseline, local, or target file)\n",
                "base_to_local": "(unavailable: missing baseline, local, or target file)\n",
            }
            continue
        base_lines = base_info[0].decode("utf-8", errors="replace").splitlines(keepends=True)
        local_lines = local_info[0].decode("utf-8", errors="replace").splitlines(keepends=True)
        target_lines = target_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
        b2r = "".join(
            difflib.unified_diff(
                base_lines,
                target_lines,
                fromfile=f"base/{shared_rel}",
                tofile=f"release/{shared_rel}",
            )
        )
        b2l = "".join(
            difflib.unified_diff(
                base_lines,
                local_lines,
                fromfile=f"base/{shared_rel}",
                tofile=f"local/{shared_rel}",
            )
        )
        diffs[shared_rel] = {
            "base_to_release": b2r,
            "base_to_local": b2l,
        }
    return diffs


def _write_journal(target_root: Path, journal_data: dict[str, Any], *, journal_rel: str | None = None) -> Path:
    """Atomically write a journal strictly inside `local/upgrade-journals/` anchored via `dir_fd`."""
    tgt_real = target_root.resolve()
    local_dir = bc.resolve_safe_path(tgt_real, "local", allow_symlink_leaf=False, allow_symlink_dirs=False)
    initial_write = journal_rel is None
    if journal_rel is None:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        journal_rel = f"{UPGRADE_JOURNAL_REL_DIR}/upgrade-{ts}-{secrets.token_hex(4)}.json"
    payload = (json.dumps(journal_data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    bc.atomic_write_within_root(tgt_real, journal_rel, payload, mode=0o600)
    if initial_write:
        bc.fsync_directory(tgt_real)
        bc.fsync_directory(local_dir)
    return tgt_real / journal_rel


def _is_journal_managed_path(rel_posix: str) -> bool:
    if rel_posix == MANIFEST_REL_PATH:
        return True
    ok_d, _ = is_allowed_manifest_path(rel_posix, "dist")
    if ok_d:
        return True
    ok_s, _ = is_allowed_manifest_path(rel_posix, "shared")
    return ok_s


def _validate_journal_data(data: Any) -> list[str]:
    if not isinstance(data, dict):
        return ["Journal root must be a JSON object"]
    entries = data.get("entries")
    if not isinstance(entries, list):
        return ["Journal 'entries' must be a list"]
    errors: list[str] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            errors.append(f"entries[{idx}] must be an object")
            continue
        rel = entry.get("path")
        if not isinstance(rel, str) or not _is_journal_managed_path(rel):
            errors.append(f"entries[{idx}].path is not an upgrade-managed path: '{rel}'")
        existed = entry.get("existed")
        if not isinstance(existed, bool):
            errors.append(f"entries[{idx}].existed must be a boolean")
        completed = entry.get("completed")
        if completed is not None and not isinstance(completed, bool):
            errors.append(f"entries[{idx}].completed must be a boolean when present")
        state = entry.get("state")
        if state is not None and (not isinstance(state, str) or state not in ("pending", "in_flight", "completed")):
            errors.append(f"entries[{idx}].state must be one of pending, in_flight, completed")
        after_existed = entry.get("after_existed")
        after_sha = entry.get("after_sha256")
        if not isinstance(after_existed, bool):
            errors.append(f"entries[{idx}].after_existed must be a boolean")
        elif after_existed:
            if not isinstance(after_sha, str) or not HEX64_RE.match(after_sha):
                errors.append(f"entries[{idx}].after_sha256 must be a valid SHA-256 when after_existed=true")
        else:
            if after_sha is not None:
                errors.append(f"entries[{idx}].after_sha256 must be null when after_existed=false")
        after_mode_int = entry.get("after_mode_int")
        if after_mode_int is not None and (
            isinstance(after_mode_int, bool) or not isinstance(after_mode_int, int) or not (0 <= after_mode_int <= 0o7777)
        ):
            errors.append(f"entries[{idx}].after_mode_int must be an integer 0..0o7777")
        if existed:
            orig_b64 = entry.get("orig_b64")
            if not isinstance(orig_b64, str):
                errors.append(f"entries[{idx}].orig_b64 must be a base64 string when existed=true")
            else:
                try:
                    base64.b64decode(orig_b64.encode("ascii"), validate=True)
                except Exception:
                    errors.append(f"entries[{idx}].orig_b64 is not valid base64")
            mode_int = entry.get("orig_mode_int")
            mode_str = entry.get("orig_mode")
            if mode_int is not None:
                if isinstance(mode_int, bool) or not isinstance(mode_int, int) or not (0 <= mode_int <= 0o7777):
                    errors.append(f"entries[{idx}].orig_mode_int must be an integer 0..0o7777")
            elif not isinstance(mode_str, str) or mode_str not in ALLOWED_MODES:
                errors.append(f"entries[{idx}].orig_mode must be one of {sorted(ALLOWED_MODES)}")
    return errors


def _restore_from_journal(target_root: Path, journal_rel: str) -> dict[str, Any]:
    """Restore completed entries in `journal_rel`, refusing to overwrite newer concurrent edits or permissions."""
    tgt_real = target_root.resolve()
    j_info = _read_regular_file_bytes(tgt_real, journal_rel)
    if j_info is None:
        raise UpgradeError(f"Upgrade journal disappeared before recovery: '{journal_rel}'")
    raw_journal = j_info[0]

    try:
        data = json.loads(raw_journal.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpgradeError(f"Invalid upgrade journal JSON ({journal_rel}): {exc}") from exc

    j_errs = _validate_journal_data(data)
    if j_errs:
        raise UpgradeError(f"Invalid upgrade journal ({journal_rel}): " + "; ".join(j_errs))

    entries = data["entries"]
    restored: list[str] = []
    skipped_modified: list[str] = []

    # Restore in-flight and completed entries in reverse order; skip strictly unstarted (`pending`) entries.
    for entry in reversed(entries):
        state = entry.get("state")
        if state == "pending" or (state is None and entry.get("completed") is False):
            continue
        rel = entry["path"]
        existed = entry["existed"]
        after_existed = entry["after_existed"]
        expected_after_sha = entry.get("after_sha256")
        expected_after_mode = entry.get("after_mode_int")
        try:
            cur_info = _read_regular_file_bytes(tgt_real, rel)
            cur_sha = _sha256_bytes(cur_info[0]) if cur_info is not None else None

            if existed:
                orig_bytes = base64.b64decode(entry["orig_b64"].encode("ascii"))
                orig_sha = _sha256_bytes(orig_bytes)
                orig_mode_int = (
                    entry["orig_mode_int"]
                    if isinstance(entry.get("orig_mode_int"), int)
                    else _mode_int(entry["orig_mode"])
                )
                # Already matches original state.
                if cur_info is not None and cur_sha == orig_sha and (os.name == "nt" or cur_info[2] == orig_mode_int):
                    continue
                # Verify current state matches recorded post-action state (bytes + permissions) before restoring.
                if not after_existed:
                    if cur_info is not None:
                        skipped_modified.append(rel)
                        continue
                    bc.atomic_write_within_root(
                        tgt_real, rel, orig_bytes, allowed_existing_bytes=(None,), mode=orig_mode_int
                    )
                else:
                    if cur_info is None or cur_sha != expected_after_sha:
                        skipped_modified.append(rel)
                        continue
                    if os.name != "nt" and expected_after_mode is not None and cur_info[2] != expected_after_mode:
                        skipped_modified.append(rel)
                        continue
                    bc.atomic_write_within_root(
                        tgt_real, rel, orig_bytes, allowed_existing_bytes=(cur_info[0],), mode=orig_mode_int
                    )
                restored.append(rel)
            else:
                if cur_info is None:
                    continue
                if not after_existed or cur_sha != expected_after_sha:
                    skipped_modified.append(rel)
                    continue
                if os.name != "nt" and expected_after_mode is not None and cur_info[2] != expected_after_mode:
                    skipped_modified.append(rel)
                    continue
                _unlink_regular_within_root(tgt_real, rel, expected_bytes=cur_info[0])
                restored.append(rel)
        except (bc.PathSafetyError, UpgradeError, OSError):
            skipped_modified.append(rel)
            continue

    if not skipped_modified:
        _unlink_regular_within_root(tgt_real, journal_rel, expected_bytes=raw_journal)
    return {
        "journal": str(tgt_real / journal_rel),
        "restored": restored,
        "skipped_modified": skipped_modified,
        "recovered_cleanly": len(skipped_modified) == 0,
    }


def recover_pending_journals(target_root: Path) -> dict[str, Any]:
    """Recover any pending upgrade journals in `local/upgrade-journals/`."""
    plat_errs = check_platform_support()
    if plat_errs:
        raise UpgradeError("; ".join(plat_errs))
    tgt_real = target_root.resolve()
    lock_path = tgt_real / UPGRADE_LOCK_REL_PATH
    with bc.FileLock(lock_path, timeout_seconds=10.0, shared=False):
        jdir = bc.resolve_safe_path(
            tgt_real, UPGRADE_JOURNAL_REL_DIR, allow_symlink_leaf=False, allow_symlink_dirs=False
        )
        if not os.path.lexists(jdir) or not jdir.is_dir():
            return {"ok": True, "journals_processed": 0, "results": []}
        journal_rels = sorted(
            f"{UPGRADE_JOURNAL_REL_DIR}/{p.name}"
            for p in jdir.iterdir()
            if not p.is_symlink() and p.is_file() and p.suffix == ".json"
        )
        results = [_restore_from_journal(tgt_real, jr) for jr in journal_rels]
        ok = all(r["recovered_cleanly"] for r in results)
        return {"ok": ok, "journals_processed": len(results), "results": results}


def apply_upgrade(source_root: Path, target_root: Path) -> dict[str, Any]:
    """Execute a preflighted, locked, journaled upgrade and run `brain-health.py --quick`."""
    plat_errs = check_platform_support()
    if plat_errs:
        raise UpgradeError("; ".join(plat_errs))

    tgt_real = target_root.resolve()
    src_real = source_root.resolve()
    lock_path = tgt_real / UPGRADE_LOCK_REL_PATH

    with bc.FileLock(lock_path, timeout_seconds=10.0, shared=False):
        jdir = bc.resolve_safe_path(
            tgt_real, UPGRADE_JOURNAL_REL_DIR, allow_symlink_leaf=False, allow_symlink_dirs=False
        )
        if jdir.is_dir() and any(not p.is_symlink() and p.is_file() and p.suffix == ".json" for p in jdir.iterdir()):
            raise UpgradeError(
                f"Pending upgrade recovery journal(s) exist in {UPGRADE_JOURNAL_REL_DIR}; run --recover first"
            )

        plan, src_blobs, merged_blobs = build_upgrade_plan(src_real, tgt_real)
        if not plan["can_apply"]:
            raise UpgradeError(
                f"Upgrade blocked by {len(plan['conflicts'])} conflict(s); inspect --dry-run output before applying"
            )

        mutating_actions = [
            a for a in plan["actions"] if a["action"] in ("add", "update", "merge_config", "remove")
        ]
        touched_paths = {a["path"] for a in mutating_actions} | {MANIFEST_REL_PATH}

        git_errs = check_git_preflight(tgt_real, touched_paths)
        if git_errs:
            raise UpgradeError("; ".join(git_errs))

        # Build recovery journal and re-verify planned local hashes (including manifest) before touching disk.
        journal_entries: list[dict[str, Any]] = []
        verified_preimages: dict[str, bytes | None] = {}
        manifest_payload = (json.dumps(plan["target_manifest"], indent=2, sort_keys=True) + "\n").encode("utf-8")

        for act in mutating_actions:
            rel = act["path"]
            cur_info = _read_regular_file_bytes(tgt_real, rel)
            cur_bytes = cur_info[0] if cur_info is not None else None
            cur_sha = _sha256_bytes(cur_bytes) if cur_bytes is not None else None
            if cur_sha != act["local_sha256"]:
                raise UpgradeError(f"Concurrent modification detected before apply on '{rel}'")
            verified_preimages[rel] = cur_bytes

            after_bytes: bytes | None = None
            after_existed = act["action"] != "remove"
            after_mode_int: int | None = None
            if act["action"] == "merge_config":
                after_bytes = merged_blobs[rel]
                after_mode_int = _mode_int(act["target_mode"])
            elif act["action"] in ("add", "update"):
                after_bytes = src_blobs[rel]
                after_mode_int = _mode_int(act["target_mode"])
            journal_entries.append(
                {
                    "path": rel,
                    "existed": cur_info is not None,
                    "orig_b64": base64.b64encode(cur_info[0]).decode("ascii") if cur_info is not None else None,
                    "orig_mode": cur_info[1] if cur_info is not None else None,
                    "orig_mode_int": cur_info[2] if cur_info is not None else None,
                    "after_existed": after_existed,
                    "after_sha256": _sha256_bytes(after_bytes) if after_bytes is not None else None,
                    "after_mode_int": after_mode_int,
                    "state": "pending",
                    "completed": False,
                }
            )

        cur_manifest_info = _read_regular_file_bytes(tgt_real, MANIFEST_REL_PATH)
        cur_manifest_bytes = cur_manifest_info[0] if cur_manifest_info is not None else None
        if cur_manifest_bytes is None or _sha256_bytes(cur_manifest_bytes) != plan["base_manifest_sha256"]:
            raise UpgradeError(f"Concurrent modification detected before apply on '{MANIFEST_REL_PATH}'")
        journal_entries.append(
            {
                "path": MANIFEST_REL_PATH,
                "existed": True,
                "orig_b64": base64.b64encode(cur_manifest_bytes).decode("ascii"),
                "orig_mode": cur_manifest_info[1],
                "orig_mode_int": cur_manifest_info[2],
                "after_existed": True,
                "after_sha256": _sha256_bytes(manifest_payload),
                "after_mode_int": 0o644,
                "state": "pending",
                "completed": False,
            }
        )

        # Preserve pre-upgrade ancestor baselines for any user-customized `manual_merge` shared files
        # ONLY if no unresolved ancestor is already preserved, so retries never erase the true merge base.
        # Deletion of resolved ancestors is deferred until after manifest commit succeeds.
        manual_merge_paths = {m["path"] for m in plan["manual_merges"]}
        for shared_rel, base_rel in sorted(SHARED_FILE_BASELINES.items()):
            if shared_rel in manual_merge_paths:
                anc_rel = f"{UPGRADE_ANCESTORS_REL_DIR}/{Path(base_rel).name}"
                existing_anc = _read_regular_file_bytes(tgt_real, anc_rel)
                if existing_anc is None:
                    old_base_info = _read_regular_file_bytes(tgt_real, base_rel)
                    if old_base_info is not None:
                        bc.atomic_write_within_root(tgt_real, anc_rel, old_base_info[0], mode=0o644)

        journal_doc = {
            "from_version": plan["from_version"],
            "to_version": plan["to_version"],
            "created_at": datetime.now(timezone.utc).isoformat(),
            "entries": journal_entries,
        }
        journal_path = _write_journal(tgt_real, journal_doc)
        journal_rel = f"{UPGRADE_JOURNAL_REL_DIR}/{journal_path.name}"

        # Apply mutations using verified pre-images, persisting `in_flight` before each mutation and
        # `completed` after; publish `_meta/manifest.json` last.
        try:
            for idx, act in enumerate(mutating_actions):
                rel = act["path"]
                action_kind = act["action"]
                pre_bytes = verified_preimages[rel]
                journal_entries[idx]["state"] = "in_flight"
                _write_journal(tgt_real, journal_doc, journal_rel=journal_rel)
                if action_kind in ("add", "update"):
                    content = src_blobs[rel]
                    mode = _mode_int(act["target_mode"])
                    bc.atomic_write_within_root(
                        tgt_real, rel, content, allowed_existing_bytes=(pre_bytes,), mode=mode
                    )
                elif action_kind == "merge_config":
                    content = merged_blobs[rel]
                    mode = _mode_int(act["target_mode"])
                    bc.atomic_write_within_root(
                        tgt_real, rel, content, allowed_existing_bytes=(pre_bytes,), mode=mode
                    )
                elif action_kind == "remove":
                    if pre_bytes is not None:
                        _unlink_regular_within_root(tgt_real, rel, expected_bytes=pre_bytes)
                journal_entries[idx]["state"] = "completed"
                journal_entries[idx]["completed"] = True
                _write_journal(tgt_real, journal_doc, journal_rel=journal_rel)

            # Publish manifest last.
            journal_entries[-1]["state"] = "in_flight"
            _write_journal(tgt_real, journal_doc, journal_rel=journal_rel)
            bc.atomic_write_within_root(
                tgt_real,
                MANIFEST_REL_PATH,
                manifest_payload,
                allowed_existing_bytes=(cur_manifest_bytes,),
                mode=0o644,
            )
            journal_entries[-1]["state"] = "completed"
            journal_entries[-1]["completed"] = True
            _write_journal(tgt_real, journal_doc, journal_rel=journal_rel)
        except BaseException as exc:
            rollback = _restore_from_journal(tgt_real, journal_rel)
            raise UpgradeError(
                f"Upgrade failed mid-apply ({exc}); rollback recovered_cleanly={rollback['recovered_cleanly']}"
            ) from exc

        # Clean completion: remove journal via anchored dir_fd unlink + fsync, then clear any resolved ancestors.
        _unlink_regular_within_root(tgt_real, journal_rel)
        for shared_rel, base_rel in sorted(SHARED_FILE_BASELINES.items()):
            if shared_rel not in manual_merge_paths:
                anc_rel = f"{UPGRADE_ANCESTORS_REL_DIR}/{Path(base_rel).name}"
                _unlink_regular_within_root(tgt_real, anc_rel)

    # Run installed `brain-health.py --quick --json` in a fresh subprocess outside the upgrade lock.
    health_script = tgt_real / "_meta" / "brain-health.py"
    health_summary: dict[str, Any] = {"ran": False, "passed": False, "returncode": None}
    if health_script.is_file():
        proc = subprocess.run(
            [sys.executable, str(health_script), "--root", str(tgt_real), "--quick", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        health_summary["ran"] = True
        health_summary["returncode"] = proc.returncode
        try:
            parsed = json.loads(proc.stdout)
            health_summary["passed"] = bool(parsed.get("passed"))
            health_summary["counts"] = parsed.get("counts")
        except ValueError:
            health_summary["passed"] = proc.returncode == 0
            health_summary["stderr"] = proc.stderr.strip()

    return {
        "applied": True,
        "from_version": plan["from_version"],
        "to_version": plan["to_version"],
        "counts": plan["counts"],
        "manual_merges": plan["manual_merges"],
        "health": health_summary,
    }


def _print_plan_human(plan: dict[str, Any]) -> None:
    print("=" * 68)
    print(f"SecondBrain Upgrade Preview: {plan['from_version']} -> {plan['to_version']}")
    print("=" * 68)
    print(f"Source : {plan['source_root']}")
    print(f"Target : {plan['target_root']}")
    counts = plan["counts"]
    summary_parts = [f"{k}={v}" for k, v in sorted(counts.items())]
    print(f"Summary: {', '.join(summary_parts) or 'no actions'}")
    print("-" * 68)
    for act in plan["actions"]:
        if act["action"] in ("unchanged", "already_removed"):
            continue
        extra = ""
        if act.get("added_config_keys"):
            extra = f" [+{', '.join(act['added_config_keys'])}]"
        print(f"  [{act['action']:12s}] {act['path']} — {act['reason']}{extra}")
    if plan["conflicts"]:
        print("-" * 68)
        print(f"BLOCKED: {len(plan['conflicts'])} conflict(s) must be resolved before --apply.")
    elif plan["manual_merges"]:
        print("-" * 68)
        print(
            f"NOTE: {len(plan['manual_merges'])} user-customized shared file(s) will be preserved; "
            "run --diff-shared to review new template capabilities."
        )
    else:
        print("-" * 68)
        print("Ready to apply cleanly with --apply.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SecondBrain deterministic offline upgrader & manifest tool")
    parser.add_argument("--from", dest="source", type=Path, default=None, help="Local SecondBrain release directory")
    parser.add_argument("--target", type=Path, default=None, help="Target SecondBrain workspace root (default: repo root)")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true", help="Preview upgrade actions without modifying disk (default with --from)")
    mode_group.add_argument("--apply", action="store_true", help="Apply preflighted upgrade with journaled rollback")
    mode_group.add_argument("--diff-shared", action="store_true", help="Show base->release and base->local diffs for shared files")
    mode_group.add_argument("--recover", action="store_true", help="Recover from an interrupted upgrade journal")
    mode_group.add_argument("--write-manifest", action="store_true", help="Generate _meta/manifest.json and _meta/baselines/*.base")
    mode_group.add_argument("--check-manifest", action="store_true", help="Verify _meta/manifest.json matches working tree")
    parser.add_argument("--version", type=str, default=None, help="SemVer release version for --write-manifest (e.g. 1.1.0)")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    target_root = args.target.resolve() if args.target else bc.default_repo_root()

    try:
        if args.write_manifest:
            if not args.version:
                parser.error("--write-manifest requires --version <SemVer>")
            manifest = write_manifest_and_baselines(target_root, args.version)
            if args.json:
                print(json.dumps({"ok": True, "template_version": manifest["template_version"], "files": len(manifest["files"])}, indent=2))
            else:
                print(f"Wrote {MANIFEST_REL_PATH} (v{manifest['template_version']}, {len(manifest['files'])} entries) and {BASELINES_REL_DIR}/")
            return 0

        if args.check_manifest:
            res = check_manifest_integrity(target_root, check_shared=True)
            if args.json:
                print(json.dumps(res, indent=2, sort_keys=True))
            else:
                if res["ok"]:
                    print(f"Manifest OK: v{res['template_version']} ({res['file_count']} entries verified)")
                else:
                    print("Manifest check FAILED:")
                    for err in res["errors"]:
                        print(f"  - {err}")
            return 0 if res["ok"] else 1

        if args.recover:
            res = recover_pending_journals(target_root)
            if args.json:
                print(json.dumps(res, indent=2, sort_keys=True))
            else:
                print(f"Processed {res['journals_processed']} upgrade journal(s); ok={res['ok']}")
            return 0 if res["ok"] else 1

        if args.source is None:
            parser.error("Provide --from <release-dir>, --check-manifest, --write-manifest, or --recover")

        if args.diff_shared:
            diffs = compute_shared_diffs(args.source, target_root)
            if args.json:
                print(json.dumps(diffs, indent=2, sort_keys=True))
            else:
                for rel, d in diffs.items():
                    print(f"=== {rel} (base -> release) ===")
                    print(d["base_to_release"] or "(no upstream changes)\n")
                    print(f"=== {rel} (base -> local) ===")
                    print(d["base_to_local"] or "(no local changes)\n")
            return 0

        if args.apply:
            res = apply_upgrade(args.source, target_root)
            if args.json:
                print(json.dumps(res, indent=2, sort_keys=True))
            else:
                print(f"Applied SecondBrain upgrade {res['from_version']} -> {res['to_version']}.")
                print(f"Post-apply health (--quick): passed={res['health'].get('passed')} (rc={res['health'].get('returncode')})")
                if res["manual_merges"]:
                    print("Preserved user-customized shared files (review with --diff-shared):")
                    for m in res["manual_merges"]:
                        print(f"  - {m['path']}")
                print("Next step: review changes and run /brain-checkpoint to commit and refresh dashboard/index.html.")
            return 0 if res["health"].get("passed", False) else 1

        # Default: --dry-run
        plan, _, _ = build_upgrade_plan(args.source, target_root)
        output_plan = {k: v for k, v in plan.items() if k != "target_manifest"}
        if args.json:
            print(json.dumps(output_plan, indent=2, sort_keys=True))
        else:
            _print_plan_human(output_plan)
        return 0 if output_plan["can_apply"] else 2
    except (UpgradeError, bc.PathSafetyError, OSError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
