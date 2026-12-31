#!/usr/bin/env python3
"""SecondBrain Deterministic Local Checkpoint Transaction Engine.

Clean-room Python 3.11+ stdlib implementation providing:
- Strictly local-only deterministic two-commit transactions (Commit K -> Revalidate -> Commit R)
  with zero fetch, pull, push, publication, remote mutation, or transcript export
- Repository state validation (refusing detached HEAD, merge/rebase/cherry-pick/revert/bisect,
  unmerged index, sparse-checkout, missing Git identity, or active `.git/index.lock`)
- Explicit allowlist/denylist scope enforcement and ambiguous/overlapping edit detection
- Isolated `GIT_INDEX_FILE` commit construction paired with atomic compare-and-swap
  (`git update-ref <ref> <new> <expected-old>`) publication
- Safe `.git/index.lock` + SHA-256 compare-and-swap real-index reconciliation preserving
  unrelated staged and unstaged changes while refusing to clobber noncooperating Git clients
- Respect for user-configured Git hooks (`pre-commit`, `prepare-commit-msg`, `commit-msg`,
  `post-commit`, honoring `core.hooksPath`) and `commit.gpgSign` signing policy
- Blocking health verification via `sys.executable` against the exact isolated Commit K/R index
- Minimal machine-local recovery journals (`local/checkpoint-journals/`) with idempotent
  crash recovery and full pre-acknowledgement revalidation
- Post-persistence deterministic offline dashboard refresh (`_meta/brain-dashboard.py`), strictly
  failure-isolated so rendering errors never block or alter Commit K / Commit R persistence
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import importlib.util
import json
import os
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

sys.dont_write_bytecode = True
_META_DIR = Path(__file__).resolve().parent
if str(_META_DIR) not in sys.path:
    sys.path.insert(0, str(_META_DIR))

import brain_common as bc  # noqa: E402

def _load_session_ledger_module():
    mod_name = "_secondbrain_session_ledger"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, _META_DIR / "session-ledger.py")
    if spec is None or spec.loader is None:
        raise bc.BrainError("Cannot load _meta/session-ledger.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


JOURNAL_SCHEMA_VERSION = 1
DASHBOARD_PENDING_MSG = (
    "Dashboard snapshot was not regenerated because checkpoint persistence did not complete."
)
KNOWLEDGE_SAVED_ACK_PENDING_MSG = "Knowledge saved; session review acknowledgement remains pending."


class CheckpointError(bc.BrainError):
    """Raised on checkpoint validation, policy, concurrency, or transaction failure."""


class FaultInjectedCrash(RuntimeError):
    """Raised by deterministic test fault injectors to simulate process crashes."""


@dataclass(frozen=True)
class TargetSnapshot:
    rel_path: str
    exists: bool
    mode: str | None  # "100644", "100755", "120000", or None if deleted
    content_bytes: bytes | None
    content_sha256: str | None
    blob_oid: str | None = None


def _zero_oid(object_format: str) -> str:
    return "0" * (64 if object_format == "sha256" else 40)


def _git_dir_path(root: Path) -> Path:
    proc = bc.git_run(root, ["rev-parse", "--git-dir"], read_only=True)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise CheckpointError(f"Not a valid Git repository: {err or proc.returncode}")
    raw = proc.stdout.decode("utf-8", errors="replace").strip()
    p = Path(raw)
    return p if p.is_absolute() else (root / p).resolve()


def _git_path(root: Path, rel: str) -> Path:
    proc = bc.git_run(root, ["rev-parse", "--git-path", rel], read_only=True)
    if proc.returncode != 0:
        raise CheckpointError(f"Cannot resolve git path '{rel}'")
    raw = proc.stdout.decode("utf-8", errors="replace").strip()
    p = Path(raw)
    return p if p.is_absolute() else (root / p).resolve()


def _git_config_bool(root: Path, key: str, default: bool = False) -> bool:
    """Read a boolean Git config key, failing closed if the configured value is not a valid boolean."""
    raw_proc = bc.git_run(root, ["config", "--get", key], read_only=True)
    if raw_proc.returncode == 1 and not raw_proc.stdout.strip() and not raw_proc.stderr.strip():
        return default
    if raw_proc.returncode != 0:
        err = raw_proc.stderr.decode("utf-8", errors="replace").strip()
        raise CheckpointError(f"Cannot read Git config '{key}': {err or raw_proc.returncode}")
    proc = bc.git_run(root, ["config", "--type=bool", "--get", key], read_only=True)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise CheckpointError(f"Invalid boolean Git config for '{key}' (refusing unsafe default): {err or proc.returncode}")
    return proc.stdout.decode("utf-8", errors="replace").strip().lower() == "true"


def _git_config_str(root: Path, key: str) -> str | None:
    proc = bc.git_run(root, ["config", "--get", key], read_only=True)
    if proc.returncode != 0:
        return None
    val = proc.stdout.decode("utf-8", errors="replace").strip()
    return val or None


def _reject_inherited_git_env_overrides() -> None:
    bad = [k for k in ("GIT_INDEX_FILE", *bc.FORBIDDEN_GIT_ENV_OVERRIDES) if os.environ.get(k)]
    if bad:
        raise CheckpointError(
            f"Inherited Git metadata override environment variable(s) {', '.join(bad)} are unsupported "
            "for deterministic checkpointing; unset them and retry"
        )


def _check_git_repo_ready(root: Path) -> dict[str, Any]:
    """Validate Git repo state and fail safely on any unsupported state."""
    _reject_inherited_git_env_overrides()

    wt = bc.git_run(root, ["rev-parse", "--is-inside-work-tree"], read_only=True)
    if wt.returncode != 0 or wt.stdout.decode("utf-8", errors="replace").strip() != "true":
        raise CheckpointError("Workspace is not inside a Git working tree")

    bare = bc.git_run(root, ["rev-parse", "--is-bare-repository"], read_only=True)
    if bare.returncode == 0 and bare.stdout.decode("utf-8", errors="replace").strip() == "true":
        raise CheckpointError("Bare Git repositories are unsupported for local checkpointing")

    top = bc.git_run(root, ["rev-parse", "--show-toplevel"], read_only=True)
    top_raw = top.stdout.decode("utf-8", errors="replace").strip() if top.returncode == 0 else ""
    if not top_raw:
        raise CheckpointError("Checkpoint root must be the exact Git repository top-level directory")
    try:
        top_real = Path(top_raw).resolve(strict=True)
        root_real = root.resolve(strict=True)
        same_root = top_real.is_dir() and root_real.is_dir() and os.path.samefile(top_real, root_real)
    except OSError:
        same_root = False
    if not same_root:
        raise CheckpointError("Checkpoint root must be the exact Git repository top-level directory")

    sym = bc.git_run(root, ["symbolic-ref", "--quiet", "--no-recurse", "HEAD"], read_only=True)
    if sym.returncode != 0:
        raise CheckpointError(
            "Detached HEAD is unsupported for deterministic checkpointing; check out a local branch first"
        )
    branch_ref = sym.stdout.decode("utf-8", errors="replace").strip()
    if not branch_ref.startswith("refs/heads/"):
        raise CheckpointError(f"Unsupported HEAD symbolic ref '{branch_ref}'; expected a local branch under refs/heads/")
    if bc.git_run(root, ["symbolic-ref", "--quiet", "--no-recurse", branch_ref], read_only=True).returncode == 0:
        raise CheckpointError(
            f"Unsupported chained symbolic branch ref '{branch_ref}'; check out a concrete local branch first"
        )
    if _git_config_bool(root, "core.sparseCheckout", default=False):
        raise CheckpointError("Git sparse-checkout repositories are unsupported for deterministic checkpointing")

    # Reject partial clones / promisor remotes so offline deterministic checkpointing never hits missing objects.
    prom = bc.git_run(root, ["config", "--get-regexp", r"^remote\..*\.promisor$"], read_only=True)
    ext_pc = _git_config_str(root, "extensions.partialClone")
    if ext_pc or (prom.returncode == 0 and b"true" in prom.stdout.lower()):
        raise CheckpointError(
            "Partial Git clones (promisor remotes) are unsupported for offline deterministic checkpointing"
        )

    git_dir = _git_dir_path(root)
    in_progress_markers = (
        ("MERGE_HEAD", "Git merge in progress"),
        ("REBASE_HEAD", "Git rebase in progress"),
        ("rebase-merge", "Git interactive rebase in progress"),
        ("rebase-apply", "Git am/rebase in progress"),
        ("CHERRY_PICK_HEAD", "Git cherry-pick in progress"),
        ("REVERT_HEAD", "Git revert in progress"),
        ("BISECT_LOG", "Git bisect in progress"),
    )
    for marker, label in in_progress_markers:
        if os.path.lexists(_git_path(root, marker)):
            raise CheckpointError(f"Unsupported Git repository state: {label}; finish or abort it first")

    unmerged = bc.git_run(root, ["ls-files", "-u", "-z"], read_only=True)
    if unmerged.returncode != 0:
        raise CheckpointError("Cannot inspect Git index for unmerged entries")
    if unmerged.stdout:
        raise CheckpointError("Unmerged Git index entries detected; resolve conflicts before checkpointing")

    if os.path.lexists(_git_path(root, "index.lock")):
        raise CheckpointError(
            "Git index lock (.git/index.lock) is currently active (another Git client is running); retry after it finishes"
        )

    # Check commit identity (author + committer via config or env).
    name = os.environ.get("GIT_AUTHOR_NAME") or _git_config_str(root, "user.name")
    email = os.environ.get("GIT_AUTHOR_EMAIL") or _git_config_str(root, "user.email")
    if not name or not email:
        raise CheckpointError(
            "Git commit identity is not configured (set git config user.name and user.email before checkpointing)"
        )

    obj_fmt, fmt_err = bc.git_object_format(root)
    if fmt_err or obj_fmt is None:
        raise CheckpointError(fmt_err or "Cannot determine Git object format")

    head_proc = bc.git_run(root, ["rev-parse", "--verify", "--quiet", "HEAD"], read_only=True)
    has_head = head_proc.returncode == 0
    head_oid = head_proc.stdout.decode("utf-8", errors="replace").strip() if has_head else None
    head_tree: str | None = None
    if has_head and head_oid:
        tp = bc.git_run(root, ["rev-parse", f"{head_oid}^{{tree}}"], read_only=True)
        if tp.returncode == 0:
            head_tree = tp.stdout.decode("utf-8", errors="replace").strip()

    shallow_proc = bc.git_run(root, ["rev-parse", "--is-shallow-repository"], read_only=True)
    is_shallow = shallow_proc.returncode == 0 and shallow_proc.stdout.decode("utf-8", errors="replace").strip() == "true"
    gpg_sign = _git_config_bool(root, "commit.gpgSign", default=False)

    return {
        "git_dir": git_dir,
        "branch_ref": branch_ref,
        "has_head": has_head,
        "head_oid": head_oid,
        "head_tree": head_tree,
        "object_format": obj_fmt,
        "is_shallow": is_shallow,
        "gpg_sign": gpg_sign,
    }


def _read_index_bytes_and_sha(root: Path) -> tuple[bytes, str]:
    idx_path = _git_path(root, "index")
    if not os.path.lexists(idx_path):
        return b"", bc.sha256_bytes(b"")
    raw = idx_path.read_bytes()
    return raw, bc.sha256_bytes(raw)


def _read_index_stage_map(root: Path, *, index_file: Path | None = None) -> dict[str, tuple[str, str, str]]:
    """Return `{rel_path: (mode, oid, stage)}` from the target Git index."""
    env_ov = {"GIT_INDEX_FILE": str(index_file)} if index_file is not None else None
    proc = bc.git_run(root, ["ls-files", "--stage", "-z"], read_only=True, env_overrides=env_ov)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise CheckpointError(f"Cannot inspect Git index: {err or proc.returncode}")
    out: dict[str, tuple[str, str, str]] = {}
    for entry in proc.stdout.split(b"\x00"):
        if not entry or b"\t" not in entry:
            continue
        meta, raw_path = entry.split(b"\t", 1)
        parts = meta.decode("utf-8", errors="replace").split()
        if len(parts) < 3:
            continue
        out[raw_path.decode("utf-8", errors="replace")] = (parts[0], parts[1], parts[2])
    return out


def _read_tree_entry_map(root: Path, commit_oid: str | None) -> dict[str, tuple[str, str]]:
    """Return `{rel_path: (mode, oid)}` for blobs/symlinks in `commit_oid`."""
    if not commit_oid:
        return {}
    proc = bc.git_run(root, ["ls-tree", "-r", "-z", commit_oid], read_only=True)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise CheckpointError(f"Cannot inspect tree of {commit_oid}: {err or proc.returncode}")
    out: dict[str, tuple[str, str]] = {}
    for entry in proc.stdout.split(b"\x00"):
        if not entry or b"\t" not in entry:
            continue
        meta, raw_path = entry.split(b"\t", 1)
        parts = meta.decode("utf-8", errors="replace").split()
        if len(parts) < 3:
            continue
        out[raw_path.decode("utf-8", errors="replace")] = (parts[0], parts[2])
    return out


def _snapshot_worktree_target(root: Path, rel_path: str) -> TargetSnapshot:
    """Safely capture a single target path's exact bytes and Git file mode."""
    norm = bc.normalize_rel_posix(rel_path, strip_whitespace=False, normalize_separators=False)
    safe = bc.resolve_safe_path(
        root,
        norm,
        allow_symlink_leaf=True,
        allow_symlink_dirs=False,
        strip_whitespace=False,
    )
    if not os.path.lexists(safe):
        return TargetSnapshot(rel_path=norm, exists=False, mode=None, content_bytes=None, content_sha256=None)

    st_l = os.lstat(safe)
    if stat.S_ISLNK(st_l.st_mode):
        link_target = os.readlink(safe)
        resolved = safe.resolve(strict=False)
        if not resolved.is_relative_to(root.resolve(strict=True)):
            raise CheckpointError(f"Symlink escapes workspace root: {norm}")
        data = link_target.encode("utf-8")
        return TargetSnapshot(
            rel_path=norm,
            exists=True,
            mode="120000",
            content_bytes=data,
            content_sha256=bc.sha256_bytes(data),
        )

    fd, st = bc.open_regular_within_root(root.resolve(strict=True), norm)
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        data = b"".join(chunks)
        mode = "100755" if (st.st_mode & stat.S_IXUSR) else "100644"
        return TargetSnapshot(
            rel_path=norm,
            exists=True,
            mode=mode,
            content_bytes=data,
            content_sha256=bc.sha256_bytes(data),
        )
    finally:
        os.close(fd)


def _git_hash_object_bytes(
    root: Path,
    data: bytes,
    *,
    write: bool,
    rel_path: str | None = None,
    no_filters: bool = False,
) -> str:
    """Hash in-memory bytes via git hash-object, optionally disabling or applying path clean filters."""
    args = ["hash-object"]
    if write:
        args.append("-w")
    if no_filters:
        args.append("--no-filters")
    elif rel_path is not None:
        args.extend(["--path", rel_path])
    args.append("--stdin")
    proc = bc.git_run(root, args, read_only=not write, stdin_bytes=data)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise CheckpointError(f"git hash-object failed: {err or proc.returncode}")
    return proc.stdout.decode("utf-8", errors="replace").strip()
def _hooks_dir(root: Path) -> Path:
    proc = bc.git_run(root, ["config", "--type=path", "--null", "--get", "core.hooksPath"], read_only=True)
    if proc.returncode == 0 and proc.stdout:
        raw_hp = proc.stdout.split(b"\x00", 1)[0].decode("utf-8", errors="surrogateescape")
        if raw_hp:
            return Path(raw_hp) if os.path.isabs(raw_hp) else Path(os.path.join(str(root), raw_hp))
    return _git_path(root, "hooks")
def _live_branch_tip(root: Path, expected_branch_ref: str) -> tuple[bool, str | None]:
    """Read active HEAD symref and HEAD OID directly, verifying symref did not switch mid-read."""
    if _current_head_symref(root) != expected_branch_ref:
        return False, None
    proc = bc.git_run(root, ["rev-parse", "--verify", "--quiet", "HEAD"], read_only=True)
    if proc.returncode != 0:
        return False, None
    oid = proc.stdout.decode("utf-8", errors="replace").strip() or None
    if _current_head_symref(root) != expected_branch_ref:
        return False, None
    return True, oid
def _replay_missed_post_commit_hook(
    root: Path,
    tx_id: str,
    journal: dict[str, Any],
    *,
    state_key: str,
    branch_ref: str,
    expected_oid: str,
    label: str,
) -> tuple[bool, list[str]]:
    """Replay a `not_started` post-commit hook ONLY if live HEAD still points to `expected_oid`
    both before and immediately after persisting `started` state.
    Returns `(hook_ran, warnings)`.
    """
    warns: list[str] = []
    same1, tip1 = _live_branch_tip(root, branch_ref)
    if not (same1 and tip1 == expected_oid):
        warns.append(
            f"{label} ({expected_oid}) post-commit hook never ran before crash and cannot be safely "
            f"replayed because active HEAD moved to {tip1 or 'another branch'}"
        )
        return False, warns
    journal[state_key] = "started"
    _write_journal(root, tx_id, journal)
    same2, tip2 = _live_branch_tip(root, branch_ref)
    if not (same2 and tip2 == expected_oid):
        journal[state_key] = "not_started"
        _write_journal(root, tx_id, journal)
        warns.append(
            f"{label} ({expected_oid}) post-commit hook never ran before crash and cannot be safely "
            f"replayed because active HEAD moved concurrently to {tip2 or 'another branch'}"
        )
        return False, warns
    w = _run_post_commit_hook(root)
    journal[state_key] = "completed"
    _write_journal(root, tx_id, journal)
    if w:
        warns.append(w)
    return True, warns
def _oid_in_branch_reflog(root: Path, branch_ref: str, oid: str) -> bool:
    """Return True if `oid` appears in `branch_ref` or `HEAD` reflog (proving prior publication)."""
    for ref_name in (branch_ref, "HEAD"):
        proc = bc.git_run(root, ["rev-list", "-g", "--format=%H", ref_name], read_only=True)
        if proc.returncode == 0:
            for ln in proc.stdout.decode("utf-8", errors="replace").splitlines():
                if ln.strip() == oid:
                    return True
    return False


def _ref_tx_env() -> dict[str, str]:
    env = os.environ.copy()
    for k in bc.FORBIDDEN_GIT_ENV_OVERRIDES:
        env.pop(k, None)
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = ""
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _read_pipe_line_bounded(fd: int, read_buf: bytearray, timeout_sec: float = 10.0) -> str | None:
    deadline = time.monotonic() + timeout_sec
    while True:
        nl_idx = read_buf.find(b"\n")
        if nl_idx != -1:
            line = bytes(read_buf[:nl_idx])
            del read_buf[: nl_idx + 1]
            return line.decode("utf-8", errors="replace").strip()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            if os.name == "nt":
                from brain_process_windows import pipe_ready
                ready = pipe_ready(fd, remaining)
            else:
                ready, _, _ = select.select([fd], [], [], remaining)
        except (OSError, ValueError):
            return None
        if not ready:
            return None
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            return None
        if not chunk:
            if read_buf:
                line = bytes(read_buf)
                read_buf.clear()
                return line.decode("utf-8", errors="replace").strip()
            return ""
        read_buf.extend(chunk)


def _pgid_alive(target_pgid: int) -> bool:
    try:
        os.killpg(target_pgid, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _cleanup_ref_tx_process(
    proc: subprocess.Popen[bytes],
    *,
    send_abort: bool,
    wait_grace: float,
    stop_hook_children: Callable[[], None] | None = None,
) -> None:
    """Bounded cleanup of a checkpoint-owned `git update-ref --stdin` process group.

    Sends SIGTERM first so Git cleanly removes `.lock` files, then checks whether any child
    in the owned process group survived (e.g. a stalled `reference-transaction` hook trapping
    SIGTERM) and escalates to SIGKILL on that owned process group only.
    """
    pgid: int | None = None
    if os.name == "posix" and hasattr(os, "killpg") and proc.pid > 0:
        try:
            if proc.pid != os.getpgrp():
                pgid = proc.pid
        except OSError:
            pgid = None

    if send_abort and proc.poll() is None and proc.stdin is not None:
        try:
            proc.stdin.write(b"abort\n")
        except OSError:
            pass
    for pipe in (proc.stdin, proc.stdout):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass

    sent_sigterm = False
    if proc.poll() is None:
        try:
            proc.wait(timeout=wait_grace)
        except subprocess.TimeoutExpired:
            if stop_hook_children is not None:
                stop_hook_children()
                try:
                    proc.wait(timeout=3.0)
                    return
                except subprocess.TimeoutExpired:
                    pass
            sent_sigterm = True
            if pgid is not None:
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except OSError:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
            else:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                if pgid is not None:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except OSError:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                else:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=2.0)
                except (OSError, subprocess.TimeoutExpired):
                    pass
    else:
        try:
            proc.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            pass

    # Even after Git exits and releases its lockfiles, a stalled hook in `pgid` may have ignored
    # SIGTERM; wait briefly for compliant children to wind down, then escalate to SIGKILL on `pgid`.
    if pgid is not None and _pgid_alive(pgid):
        if not sent_sigterm:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass
        grace_deadline = time.monotonic() + 0.5
        while time.monotonic() < grace_deadline and _pgid_alive(pgid):
            time.sleep(0.02)
        if _pgid_alive(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
            kill_deadline = time.monotonic() + 1.0
            while time.monotonic() < kill_deadline and _pgid_alive(pgid):
                time.sleep(0.02)


def _start_ref_transaction(resources: contextlib.ExitStack, root: Path, stderr: Any, *args: str):
    command = ["git", "-C", str(root), "update-ref", "--stdin", *args]
    options = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                   env=_ref_tx_env(), bufsize=0)
    if os.name == "nt":
        from brain_process_windows import owned_process
        return resources.enter_context(owned_process(command, **options))
    return subprocess.Popen(command, start_new_session=True, **options), None


@contextlib.contextmanager
def _locked_verified_branch_tip(
    root: Path,
    branch_ref: str,
    expected_tip: str | None,
) -> Any:
    """Hold Git ref locks on BOTH the shared `branch_ref` AND worktree `HEAD` via dereferencing
    `git update-ref --stdin` (`start` + `verify HEAD <expected_tip>` + `prepare`), verify
    `HEAD` still points to `branch_ref` and `branch_ref == expected_tip` while locked, yield
    `(ok, detail, live_tip)`, and `abort` cleanly on exit without mutating refs.
    """
    if not expected_tip:
        yield False, "missing_expected_tip", None
        return
    resources = contextlib.ExitStack()
    try:
        stderr_tmp = resources.enter_context(tempfile.TemporaryFile(mode="w+b"))
        proc, stop_hook_children = _start_ref_transaction(resources, root, stderr_tmp)
    except BaseException:
        resources.close()
        raise
    read_buf = bytearray()
    handshake_ok = False
    try:
        assert proc.stdin is not None and proc.stdout is not None
        out_fd = proc.stdout.fileno()
        try:
            proc.stdin.write(f"start\nverify HEAD {expected_tip}\nprepare\n".encode("utf-8"))
        except OSError:
            out1, out2 = "", None
        else:
            out1 = _read_pipe_line_bounded(out_fd, read_buf)
            out2 = _read_pipe_line_bounded(out_fd, read_buf) if out1 == "start: ok" else None
        if out1 != "start: ok" or out2 != "prepare: ok":
            try:
                stderr_tmp.seek(0)
                err_txt = stderr_tmp.read(4096).decode("utf-8", errors="replace").strip()
            except OSError:
                err_txt = ""
            _, live_now = _live_branch_tip(root, branch_ref)
            reason = "handshake_timeout" if (out1 is None or out2 is None) else (err_txt or out2 or out1)
            yield False, f"ref_lock_or_tip_mismatch:{reason}", live_now
            return
        handshake_ok = True
        # Dereferencing `verify HEAD <expected_tip>` now holds locks on BOTH worktree HEAD and
        # the shared target branch ref (blocking linked worktrees too!). Confirm symbolic branch!
        cur_sym = _current_head_symref(root)
        if cur_sym != branch_ref:
            _, live_now = _live_branch_tip(root, branch_ref)
            yield False, f"head_symref_mismatch:expected={branch_ref},actual={cur_sym}", live_now
            return
        tip_p = bc.git_run(root, ["rev-parse", "--verify", "--quiet", branch_ref], read_only=True)
        live_tip = tip_p.stdout.decode("utf-8", errors="replace").strip() if tip_p.returncode == 0 else None
        if live_tip != expected_tip:
            yield False, f"head_moved:expected={expected_tip},actual={live_tip}", live_tip
            return
        yield True, "verified", live_tip
    finally:
        try:
            _cleanup_ref_tx_process(proc, send_abort=handshake_ok, wait_grace=2.0 if handshake_ok else 0.1,
                                    stop_hook_children=stop_hook_children)
        finally:
            resources.close()

def _verify_final_post_bindings(
    root: Path,
    sl: Any,
    *,
    branch_ref: str,
    expected_tip: str | None,
    frozen_sessions: Sequence[Mapping[str, Any]],
    omp_sessions_dir: Path | None,
    env: Mapping[str, str] | None,
) -> tuple[bool, str, str | None]:
    """Post-binding finalization barrier shared by live Commit R and published-R recovery.

    1. Refreshes OMP session discovery AFTER binding updates and requires complete discovery
       with ZERO duplicate native session IDs anywhere in the store.
    2. Re-verifies every frozen transcript prefix on disk.
    3. Re-checks live HEAD symref and tip OID AFTER all transcript reads finish.
    Returns `(ok, detail, live_tip_oid)`.
    """
    frozen_list = [fs for fs in frozen_sessions if isinstance(fs, Mapping) and fs.get("session_id")]
    if frozen_list:
        disc_after = sl.discover_omp_sessions(root, omp_sessions_dir=omp_sessions_dir, env=env)
        if not disc_after.discovery_complete:
            _, tip_now = _live_branch_tip(root, branch_ref)
            return False, f"incomplete_discovery:{disc_after.store_status}", tip_now
        if disc_after.duplicate_session_ids:
            _, tip_now = _live_branch_tip(root, branch_ref)
            return False, f"duplicate_session_ids:{sorted(disc_after.duplicate_session_ids)}", tip_now
        for fs in frozen_list:
            sid = str(fs["session_id"])
            insp = disc_after.sessions.get(sid)
            fs_bnd = fs.get("reviewed_boundary")
            if insp is None or not isinstance(fs_bnd, Mapping):
                _, tip_now = _live_branch_tip(root, branch_ref)
                return False, f"session_unavailable:{sid}", tip_now
            ok_pr, reason_pr, _ = sl.verify_transcript_boundary(
                insp.path,
                root_real=root,
                expected_session_id=sid,
                boundary=sl.PrefixBoundary(
                    byte_offset=int(fs_bnd["byte_offset"]),
                    prefix_sha256=str(fs_bnd["prefix_sha256"]),
                ),
            )
            if not ok_pr:
                _, tip_now = _live_branch_tip(root, branch_ref)
                return False, f"prefix_changed:{sid}:{reason_pr}", tip_now

    # Re-check active HEAD symref and tip OID AFTER all transcript discovery and prefix reads!
    same_fin, live_fin = _live_branch_tip(root, branch_ref)
    if not (same_fin and expected_tip is not None and live_fin == expected_tip):
        return (
            False,
            f"head_moved:expected={expected_tip},actual={live_fin or 'another branch'}",
            live_fin,
        )
    return True, "verified", live_fin





def _find_executable_hook(root: Path, hook_name: str) -> Path | None:
    hp = _hooks_dir(root) / hook_name
    try:
        if hp.is_file() and os.access(hp, os.X_OK):
            return hp
    except OSError:
        return None
    return None


def _hook_subprocess_env(root: Path, *, iso_index: Path | None = None) -> dict[str, str]:
    """Build local-only Git environment for owner-installed hooks (hooks remain owner-trusted, not OS-sandboxed)."""
    env = os.environ.copy()
    for k in (*bc.FORBIDDEN_GIT_ENV_OVERRIDES, "GIT_INDEX_FILE"):
        env.pop(k, None)
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = ""
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_DIR"] = str(_git_dir_path(root))
    env["GIT_WORK_TREE"] = str(root)
    if iso_index is not None:
        env["GIT_INDEX_FILE"] = str(iso_index)
    return env


def _invoke_hook(root: Path, hook: Path, args: Sequence[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    if os.name != "nt":
        return subprocess.run([str(hook), *args], cwd=root, env=env, capture_output=True,
                              text=True, timeout=30, check=False)
    from brain_process_windows import owned_process
    command = ["git", "-C", str(root), "hook", "run", hook.name]
    if args:
        command.extend(("--", *args))
    with owned_process(command, cwd=root, env=env, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, text=True) as (proc, _):
        stdout, stderr = proc.communicate(timeout=30)
        return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def _run_pre_commit_hook(root: Path, iso_index: Path) -> None:
    hook = _find_executable_hook(root, "pre-commit")
    if hook is None:
        return
    env = _hook_subprocess_env(root, iso_index=iso_index)
    proc = _invoke_hook(root, hook, (), env)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise CheckpointError(f"pre-commit hook rejected checkpoint (exit {proc.returncode}): {detail}")


def _run_message_hooks(root: Path, message: str, iso_index: Path) -> str:
    prep = _find_executable_hook(root, "prepare-commit-msg")
    cmsg = _find_executable_hook(root, "commit-msg")
    if prep is None and cmsg is None:
        return message

    env = _hook_subprocess_env(root, iso_index=iso_index)

    with tempfile.NamedTemporaryFile("w+", encoding="utf-8", prefix=".sb-commit-msg-", delete=False) as tf:
        tf.write(message if message.endswith("\n") else message + "\n")
        msg_path = Path(tf.name)
    try:
        if prep is not None:
            proc = _invoke_hook(root, prep, (str(msg_path), "message"), env)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                raise CheckpointError(f"prepare-commit-msg hook failed (exit {proc.returncode}): {detail}")
        if cmsg is not None:
            proc = _invoke_hook(root, cmsg, (str(msg_path),), env)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                raise CheckpointError(f"commit-msg hook rejected message (exit {proc.returncode}): {detail}")
        return msg_path.read_text(encoding="utf-8").strip()
    finally:
        try:
            msg_path.unlink(missing_ok=True)
        except OSError:
            pass


def _run_post_commit_hook(root: Path) -> str | None:
    hook = _find_executable_hook(root, "post-commit")
    if hook is None:
        return None
    env = _hook_subprocess_env(root)
    proc = _invoke_hook(root, hook, (), env)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return f"post-commit hook exited {proc.returncode}: {detail}"
    return None

def _run_blocking_health_check(root: Path, iso_index: Path) -> dict[str, Any]:
    """Run `_meta/brain-health.py --quick --staged-scope --json` via `sys.executable` against `iso_index`."""
    health_script = bc.resolve_safe_path(root, "_meta/brain-health.py", allow_symlink_leaf=False, allow_symlink_dirs=False)
    if not health_script.is_file():
        raise CheckpointError("Missing _meta/brain-health.py for blocking integrity audit")
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GIT_INDEX_FILE"] = str(iso_index)
    proc = subprocess.run(
        [sys.executable, "-B", str(health_script), "--root", str(root), "--quick", "--staged-scope", "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    try:
        report = json.loads(proc.stdout)
    except ValueError as exc:
        raise CheckpointError(
            f"Blocking health check did not return valid JSON (exit {proc.returncode}): {proc.stderr.strip()}"
        ) from exc
    if proc.returncode != 0 or not report.get("passed"):
        blockers = [f for f in report.get("findings", []) if f.get("severity") == "blocking"]
        summary = "; ".join(f"{b.get('check')}:{b.get('path')} — {b.get('message')}" for b in blockers[:5])
        raise CheckpointError(f"Blocking health audit failed ({len(blockers)} blocking finding(s)): {summary}")
    return report

def _dashboard_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    for k in (*bc.FORBIDDEN_GIT_ENV_OVERRIDES, "GIT_INDEX_FILE", "PYTHONPATH", "PYTHONSTARTUP"):
        env.pop(k, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = ""
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _inspect_dashboard_status(root: Path) -> str:
    """Read-only inspection of `dashboard/index.html` freshness via `_meta/brain-dashboard.py --check`."""
    try:
        dash_script = bc.resolve_safe_path(root, "_meta/brain-dashboard.py", allow_symlink_leaf=False, allow_symlink_dirs=False)
    except bc.PathSafetyError as exc:
        return f"unavailable ({exc})"
    if not dash_script.is_file():
        return "unavailable (missing _meta/brain-dashboard.py)"
    try:
        proc = subprocess.run(
            [sys.executable, "-B", str(dash_script), "--root", str(root), "--check", "--json"],
            env=_dashboard_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"unavailable ({exc})"
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return f"invalid_or_unverifiable (exit {proc.returncode})"
    if not isinstance(data, dict):
        return f"invalid_or_unverifiable (non-object JSON response, exit {proc.returncode})"
    status = str(data.get("freshness_status") or ("current" if proc.returncode == 0 else "invalid_or_unverifiable"))
    return f"{status} ({bc.DASHBOARD_REL_PATH})"


def _materialize_committed_meta_code(root: Path, commit_oid: str, dst_dir: Path) -> Path:
    """Extract committed `_meta/*.py` modules from `commit_oid` into `dst_dir` so Commit D never runs worktree code."""
    ls_p = bc.git_run(root, ["ls-tree", "-z", commit_oid, "_meta/"], read_only=True)
    if ls_p.returncode != 0:
        err = ls_p.stderr.decode("utf-8", errors="replace").strip()
        raise CheckpointError(f"Cannot inspect committed _meta/ code at {commit_oid}: {err or ls_p.returncode}")
    required = ("brain_common.py", "brain-dashboard.py", "brain-health.py", "session-ledger.py")
    blobs_to_read: list[tuple[str, str]] = []
    for rec in ls_p.stdout.split(b"\x00"):
        if not rec or b"\t" not in rec:
            continue
        meta_b, path_b = rec.split(b"\t", 1)
        parts = meta_b.decode("utf-8", errors="replace").split()
        if len(parts) < 3:
            continue
        mode, obj_type, oid = parts[0], parts[1], parts[2]
        rel = path_b.decode("utf-8", errors="replace")
        if not rel.startswith("_meta/"):
            continue
        name = rel[len("_meta/") :]
        if "/" in name or not name.endswith(".py"):
            continue
        if obj_type != "blob" or mode not in ("100644", "100755"):
            if name in required:
                raise CheckpointError(f"Committed _meta/{name} at {commit_oid} must be a regular file blob")
            continue
        blobs_to_read.append((name, oid))
    found_names = {n for n, _ in blobs_to_read}
    missing = [r for r in required if r not in found_names]
    if missing:
        raise CheckpointError(f"Committed {commit_oid} is missing required _meta/ module(s): {', '.join(missing)}")
    meta_dir = dst_dir / "_meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    for name, oid in blobs_to_read:
        cat_p = bc.git_run(root, ["cat-file", "blob", oid], read_only=True)
        if cat_p.returncode != 0:
            raise CheckpointError(f"Cannot read committed _meta/{name} blob {oid}")
        (meta_dir / name).write_bytes(cat_p.stdout)
    return meta_dir / "brain-dashboard.py"


def _render_verified_dashboard_from_head(root: Path, commit_oid: str | None = None) -> tuple[bytes, str]:
    """Render deterministic script-free dashboard HTML strictly from committed Git commit code & tree."""
    if commit_oid is None:
        hp = bc.git_run(root, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], read_only=True)
        if hp.returncode != 0 or not hp.stdout.strip():
            raise CheckpointError("Committed Git HEAD is unavailable for dashboard verification")
        commit_oid = hp.stdout.decode("utf-8", errors="replace").strip()
    with tempfile.TemporaryDirectory(prefix=".sb-dash-code-") as td:
        committed_dash_script = _materialize_committed_meta_code(root, commit_oid, Path(td))
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(committed_dash_script),
                "--root",
                str(root),
                "--commit",
                commit_oid,
                "--render-only",
                "--json",
            ],
            env=_dashboard_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise CheckpointError(detail) from exc
    if not isinstance(data, dict):
        raise CheckpointError(f"non-object JSON response ({type(data).__name__}, exit {proc.returncode})")
    if proc.returncode != 0 or not data.get("ok"):
        detail = str(data.get("error") or proc.stderr.strip() or f"exit {proc.returncode}")
        raise CheckpointError(detail)
    html_text = data.get("html")
    digest = data.get("source_digest")
    if (
        not isinstance(html_text, str)
        or not isinstance(digest, str)
        or not bc.HEX64_RE.match(digest)
        or "<!doctype html>" not in html_text.lower()
        or "<script" in html_text.lower()
        or f'data-source-digest="{digest}"' not in html_text
    ):
        raise CheckpointError("Renderer produced unverifiable or non-conforming dashboard HTML")
    return html_text.encode("utf-8"), digest


def _read_head_blob_bytes(root: Path, head_oid: str, rel_path: str) -> tuple[bytes | None, tuple[str, str] | None]:
    """Return `(blob_bytes, (mode, blob_oid))` for `rel_path` in `head_oid`, or `(None, None)` if absent."""
    tree = _read_tree_entry_map(root, head_oid)
    ent = tree.get(rel_path)
    if ent is None:
        return None, None
    mode, blob_oid = ent
    cat_p = bc.git_run(root, ["cat-file", "blob", blob_oid], read_only=True)
    if cat_p.returncode != 0:
        raise CheckpointError(f"Cannot read committed blob {rel_path} at {head_oid}")
    return cat_p.stdout, (mode, blob_oid)


def _read_worktree_regular_bytes_nofollow(root: Path, rel_path: str) -> tuple[bool, bytes | None]:
    """Read `rel_path` strictly via `dir_fd` `O_NOFOLLOW`; returns `(exists, bytes)` or raises on unsafe symlink/type."""
    try:
        fd, _ = bc.open_regular_within_root(root, rel_path)
    except FileNotFoundError:
        return False, None
    try:
        chunks: list[bytes] = []
        while True:
            c = os.read(fd, 65536)
            if not c:
                break
            chunks.append(c)
        return True, b"".join(chunks)
    finally:
        os.close(fd)


def _execute_conditional_commit_d(
    root: Path,
    *,
    branch_ref: str,
    gpg_sign: bool,
    commit_d_message: str = "docs(dashboard): update checkpoint snapshot",
    fault_injector: Callable[[str], None] | None = None,
) -> tuple[str, str | None, dict[str, Any], str | None]:
    """Conditionally generate, verify, and commit `dashboard/index.html` strictly AFTER Commit K/R.

    Failure-isolated: NEVER raises, NEVER invalidates Commit K or Commit R, NEVER acknowledges sessions,
    NEVER commits arbitrary/filtered HTML, and preserves published Commit D visibility & recoverability
    if post-publication worktree write, index reconciliation, or post-commit hook fails.
    Returns `(dashboard_status, commit_d_oid, dashboard_detail, warning_or_None)`.
    """
    dash_rel = bc.DASHBOARD_REL_PATH
    has_existing = False
    try:
        has_existing, _ = _read_worktree_regular_bytes_nofollow(root, dash_rel)
    except (bc.PathSafetyError, OSError):
        has_existing = False
    fallback_state = "stale" if has_existing else "unavailable"
    iso_index_d: Path | None = None
    published_d_oid: str | None = None
    try:
        # 1. Verify safe destination path & pin branch HEAD after K/R.
        bc.resolve_safe_path(root, dash_rel, allow_symlink_leaf=False, allow_symlink_dirs=False)
        cur_sym = _current_head_symref(root)
        if cur_sym != branch_ref:
            detail = f"Active HEAD moved concurrently (expected '{branch_ref}', got '{cur_sym}')"
            msg = f"Knowledge persistence succeeded, but dashboard Commit D skipped; {dash_rel} remains {fallback_state} ({detail})."
            return f"failed_{fallback_state}", None, {"status": f"failed_{fallback_state}", "path": dash_rel, "committed": False, "error": detail}, msg
        head_p = bc.git_run(root, ["rev-parse", "--verify", "--quiet", f"{branch_ref}^{{commit}}"], read_only=True)
        if head_p.returncode != 0 or not head_p.stdout.strip():
            detail = f"Cannot resolve branch tip '{branch_ref}'"
            msg = f"Knowledge persistence succeeded, but dashboard Commit D failed; {dash_rel} remains {fallback_state} ({detail})."
            return f"failed_{fallback_state}", None, {"status": f"failed_{fallback_state}", "path": dash_rel, "committed": False, "error": detail}, msg
        head_after_kr = head_p.stdout.decode("utf-8", errors="replace").strip()

        # 2. Render verified deterministic HTML using COMMITTED renderer & committed tree at `head_after_kr`!
        rendered_bytes, digest = _render_verified_dashboard_from_head(root, head_after_kr)

        # 3. Inspect committed HEAD, real index, and dir_fd O_NOFOLLOW worktree state of dashboard/index.html.
        head_dash_bytes, head_dash_ent = _read_head_blob_bytes(root, head_after_kr, dash_rel)
        _, idx_sha_before = _read_index_bytes_and_sha(root)
        stage_map = _read_index_stage_map(root)
        idx_ent = stage_map.get(dash_rel)
        idx_pair = (idx_ent[0], idx_ent[1]) if idx_ent is not None else None
        if idx_pair != head_dash_ent:
            detail = f"Unrelated staged change exists on {dash_rel}; refusing Commit D to protect staged work"
            msg = f"Knowledge persistence succeeded, but dashboard Commit D skipped; {dash_rel} has unrelated staged changes."
            return "skipped_unrelated_staged", None, {"status": "skipped_unrelated_staged", "path": dash_rel, "source_digest": digest, "committed": False, "error": detail}, msg

        wt_exists, wt_bytes = _read_worktree_regular_bytes_nofollow(root, dash_rel)
        if wt_exists and wt_bytes != head_dash_bytes and wt_bytes != rendered_bytes:
            detail = f"Uncommitted arbitrary modification detected in {dash_rel}; refusing to overwrite or commit unverified HTML"
            msg = f"Knowledge persistence succeeded, but dashboard Commit D refused arbitrary modified {dash_rel}; run 'python3 _meta/brain-dashboard.py' after reviewing local edits."
            return "rejected_arbitrary_html", None, {"status": "rejected_arbitrary_html", "path": dash_rel, "source_digest": digest, "committed": False, "error": detail}, msg

        # 4. Conditional commit: skip Commit D when committed dashboard/index.html is already byte-identical!
        if head_dash_bytes == rendered_bytes:
            if not wt_exists:
                bc.atomic_write_within_root(root, dash_rel, rendered_bytes, allowed_existing_bytes=(None, rendered_bytes))
            return (
                "unchanged",
                None,
                {"status": "unchanged", "path": dash_rel, "source_digest": digest, "committed": False},
                None,
            )

        # 5. Hash exact raw bytes WITHOUT Git clean filters and verify stored blob matches byte-for-byte!
        blob_oid = _git_hash_object_bytes(root, rendered_bytes, write=True, no_filters=True)
        blob_chk = bc.git_run(root, ["cat-file", "blob", blob_oid], read_only=True)
        if blob_chk.returncode != 0 or blob_chk.stdout != rendered_bytes:
            raise CheckpointError("Commit D raw blob verification failed: stored Git object differs from rendered bytes")

        tfd, tname = tempfile.mkstemp(prefix=".sb-iso-d-", dir=str(_git_dir_path(root)))
        os.close(tfd)
        iso_index_d = Path(tname)
        updates_d: list[tuple[str, str | None, str | None]] = [(dash_rel, "100644", blob_oid)]
        tree_d = _build_isolated_index(root, head_after_kr, iso_index_d, updates_d)

        # Run blocking staged-scope health check, pre-commit hook, and commit message hooks; verify index immutability after BOTH!
        _run_blocking_health_check(root, iso_index_d)
        _run_pre_commit_hook(root, iso_index_d)
        wt_after_pre = bc.git_run(
            root, ["write-tree"], read_only=False, env_overrides={"GIT_INDEX_FILE": str(iso_index_d)}
        )
        if wt_after_pre.returncode != 0 or wt_after_pre.stdout.decode("utf-8", errors="replace").strip() != tree_d:
            raise CheckpointError(
                "pre-commit hook modified isolated Commit D index; refusing to commit modified dashboard state"
            )
        final_msg_d = _run_message_hooks(root, commit_d_message, iso_index_d)
        wt_after_msg = bc.git_run(
            root, ["write-tree"], read_only=False, env_overrides={"GIT_INDEX_FILE": str(iso_index_d)}
        )
        if wt_after_msg.returncode != 0 or wt_after_msg.stdout.decode("utf-8", errors="replace").strip() != tree_d:
            raise CheckpointError(
                "commit message hook modified isolated Commit D index; refusing to commit modified dashboard state"
            )

        # Verify isolated tree differs from head_after_kr ONLY in dashboard/index.html with exact verified blob!
        head_tree = _read_tree_entry_map(root, head_after_kr)
        d_tree = _read_tree_entry_map(root, tree_d)
        if d_tree.get(dash_rel) != ("100644", blob_oid):
            raise CheckpointError("Commit D tree verification failed: dashboard/index.html blob mismatch")
        changed_paths = {p for p in (set(head_tree) | set(d_tree)) if head_tree.get(p) != d_tree.get(p)}
        if changed_paths != {dash_rel}:
            raise CheckpointError(f"Commit D tree unexpectedly modified non-dashboard paths: {sorted(changed_paths)}")

        commit_d_oid = _create_commit_object(root, tree_d, head_after_kr, final_msg_d, gpg_sign=gpg_sign)
        pub_ok, pub_detail = _publish_branch_cas(
            root, branch_ref, commit_d_oid, head_after_kr, "secondbrain checkpoint: Commit D (dashboard snapshot)"
        )
        if not pub_ok:
            raise CheckpointError(f"Commit D CAS publication refused: {pub_detail}")
        published_d_oid = commit_d_oid

        # 6. Post-publication phase: Commit D IS already in Git history; NEVER hide `published_d_oid` on later errors!
        warns: list[str] = []
        wt_ok = False
        wt_err: str | None = None
        rec_ok = False
        rec_detail = ""
        try:
            if fault_injector is not None:
                fault_injector("after_d_publish_before_d_reconcile")
            bc.atomic_write_within_root(
                root,
                dash_rel,
                rendered_bytes,
                allowed_existing_bytes=(None, head_dash_bytes, rendered_bytes),
            )
            wt_ok = True
        except Exception as exc:
            wt_err = str(exc)
            warns.append(f"Commit D ({published_d_oid[:12]}) published, but worktree update failed: {wt_err}")

        try:
            if wt_ok:
                expected_unrelated = {k: v for k, v in stage_map.items() if k != dash_rel}
                rec_ok, rec_detail, _, _ = _reconcile_real_index_atomic(
                    root,
                    branch_ref=branch_ref,
                    expected_published_oid=published_d_oid,
                    expected_index_sha256=idx_sha_before,
                    updates=updates_d,
                    expected_unrelated_entries=expected_unrelated,
                )
                if not rec_ok:
                    warns.append(
                        f"Commit D ({published_d_oid[:12]}) published, but real-index reconciliation was skipped: {rec_detail}"
                    )
        except Exception as exc:
            rec_ok = False
            rec_detail = str(exc)
            warns.append(f"Commit D ({published_d_oid[:12]}) published, but real-index reconciliation failed: {rec_detail}")

        try:
            post_warn = _run_post_commit_hook(root)
            if post_warn:
                warns.append(f"Commit D {post_warn}")
        except Exception as exc:
            warns.append(f"Commit D post-commit hook error: {exc}")

        if not wt_ok or not rec_ok:
            d_tx_id = f"d-{uuid.uuid4().hex[:12]}"
            d_journal = {
                "schema_version": 1,
                "tx_id": d_tx_id,
                "stage": "d_published_reconcile_pending",
                "branch_ref": branch_ref,
                "commit_d_oid": published_d_oid,
                "dash_rel": dash_rel,
                "blob_oid": blob_oid,
                "expected_prev_dash_sha256": bc.sha256_bytes(head_dash_bytes) if head_dash_bytes is not None else None,
                "worktree_written": wt_ok,
                "index_reconciled": rec_ok,
                "last_error": wt_err or rec_detail,
            }
            try:
                _write_journal(root, d_tx_id, d_journal)
            except Exception as j_exc:
                warns.append(f"Failed writing Commit D reconciliation journal: {j_exc}")
            warns.append("Run 'python3 _meta/brain-checkpoint.py --recover' to reconcile dashboard/index.html without affecting Commit K/R.")
            return (
                "committed_reconcile_pending",
                published_d_oid,
                {
                    "status": "committed_reconcile_pending",
                    "commit_d": published_d_oid,
                    "path": dash_rel,
                    "source_digest": digest,
                    "committed": True,
                    "worktree_written": wt_ok,
                    "index_reconciled": rec_ok,
                    "recovery_required": True,
                    "error": wt_err or rec_detail,
                },
                "; ".join(warns),
            )

        combined_warn = "; ".join(warns) if warns else None
        return (
            "committed",
            published_d_oid,
            {
                "status": "committed",
                "commit_d": published_d_oid,
                "path": dash_rel,
                "source_digest": digest,
                "committed": True,
                "worktree_written": True,
                "index_reconciled": True,
            },
            combined_warn,
        )
    except Exception as exc:
        detail = str(exc)
        if published_d_oid is not None:
            msg = f"Commit D ({published_d_oid[:12]}) was published, but post-publication step failed ({detail}); run --recover."
            return (
                "committed_reconcile_pending",
                published_d_oid,
                {
                    "status": "committed_reconcile_pending",
                    "commit_d": published_d_oid,
                    "path": dash_rel,
                    "committed": True,
                    "recovery_required": True,
                    "error": detail,
                },
                msg,
            )
        msg = f"Knowledge persistence succeeded, but dashboard regeneration/Commit D failed; {dash_rel} remains {fallback_state} ({detail})."
        return (
            f"failed_{fallback_state}",
            None,
            {"status": f"failed_{fallback_state}", "path": dash_rel, "committed": False, "error": detail},
            msg,
        )
    finally:
        if iso_index_d is not None:
            try:
                iso_index_d.unlink(missing_ok=True)
            except OSError:
                pass
def _apply_updates_to_index(
    root: Path,
    index_file: Path,
    updates: Sequence[tuple[str, str | None, str | None]],
) -> None:
    """Apply `(rel_path, mode_or_None, blob_oid_or_None)` entries to `index_file`."""
    env_ov = {"GIT_INDEX_FILE": str(index_file)}
    for rel_path, mode, blob_oid in updates:
        if mode is None or blob_oid is None:
            proc = bc.git_run(
                root,
                ["update-index", "--force-remove", "--", rel_path],
                read_only=False,
                env_overrides=env_ov,
            )
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                raise CheckpointError(f"git update-index --force-remove failed for {rel_path}: {err}")
        else:
            proc = bc.git_run(
                root,
                ["update-index", "--add", "--cacheinfo", f"{mode},{blob_oid},{rel_path}"],
                read_only=False,
                env_overrides=env_ov,
            )
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                raise CheckpointError(f"git update-index --cacheinfo failed for {rel_path}: {err}")


def _build_isolated_index(
    root: Path,
    base_oid: str | None,
    iso_index: Path,
    updates: Sequence[tuple[str, str | None, str | None]],
) -> str:
    """Populate `iso_index` from `base_oid`, apply `updates`, and return resulting tree OID."""
    env_ov = {"GIT_INDEX_FILE": str(iso_index)}
    if iso_index.exists():
        iso_index.unlink()
    if base_oid:
        rt = bc.git_run(root, ["read-tree", base_oid], read_only=False, env_overrides=env_ov)
        if rt.returncode != 0:
            err = rt.stderr.decode("utf-8", errors="replace").strip()
            raise CheckpointError(f"git read-tree {base_oid} failed: {err}")
    _apply_updates_to_index(root, iso_index, updates)
    wt = bc.git_run(root, ["write-tree"], read_only=False, env_overrides=env_ov)
    if wt.returncode != 0:
        err = wt.stderr.decode("utf-8", errors="replace").strip()
        raise CheckpointError(f"git write-tree failed: {err}")
    return wt.stdout.decode("utf-8", errors="replace").strip()


def _create_commit_object(
    root: Path,
    tree_oid: str,
    parent_oid: str | None,
    message: str,
    *,
    gpg_sign: bool,
) -> str:
    args = ["commit-tree", tree_oid]
    if parent_oid:
        args.extend(["-p", parent_oid])
    if gpg_sign:
        args.append("-S")
    msg_bytes = (message if message.endswith("\n") else message + "\n").encode("utf-8")
    proc = bc.git_run(root, args, read_only=False, stdin_bytes=msg_bytes)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        if gpg_sign:
            raise CheckpointError(
                f"Signed commit creation failed while commit.gpgSign=true (refusing unsigned fallback): {err}"
            )
        raise CheckpointError(f"git commit-tree failed: {err or proc.returncode}")
    return proc.stdout.decode("utf-8", errors="replace").strip()


def _current_head_symref(root: Path) -> str | None:
    """Return the direct, non-recursive symbolic target of `HEAD`, or `None` if detached/unreadable."""
    sym = bc.git_run(root, ["symbolic-ref", "--quiet", "--no-recurse", "HEAD"], read_only=True)
    if sym.returncode != 0:
        return None
    return sym.stdout.decode("utf-8", errors="replace").strip() or None

def _publish_branch_cas(
    root: Path,
    branch_ref: str,
    new_oid: str,
    expected_old_oid: str,
    reflog_msg: str,
) -> tuple[bool, str]:
    """Atomically publish `new_oid` to `branch_ref` ONLY while `HEAD` still points to `branch_ref`.

    Uses a dereferencing `git update-ref --stdin` transaction (`start` -> `update HEAD <new> <old>`
    -> `prepare`) which locks both `HEAD` and the dereferenced branch ref before `commit`. While
    those locks are held (blocking concurrent `git switch` / branch updates), verifies `HEAD` still
    symbolically targets `branch_ref`, `branch_ref` is not itself a symref, and `branch_ref` still
    matches `expected_old_oid`; otherwise aborts without publishing to any branch.
    """
    if any(ch in val for val in (branch_ref, new_oid, expected_old_oid) for ch in ("\r", "\n", "\x00")):
        return False, "Invalid control character in publication ref or OID"
    cur_sym = _current_head_symref(root)
    if cur_sym != branch_ref:
        return False, f"Active HEAD moved concurrently (expected '{branch_ref}', got '{cur_sym}')"

    expected_is_unborn = bool(expected_old_oid) and set(expected_old_oid) == {"0"}
    resources = contextlib.ExitStack()
    try:
        stderr_tmp = resources.enter_context(tempfile.TemporaryFile(mode="w+b"))
        proc, stop_hook_children = _start_ref_transaction(resources, root, stderr_tmp, "-m", reflog_msg)
    except BaseException:
        resources.close()
        raise
    read_buf = bytearray()
    handshake_ok = False
    commit_sent = False
    cleaned_up = False

    def _read_stderr() -> str:
        try:
            stderr_tmp.seek(0)
            return stderr_tmp.read(4096).decode("utf-8", errors="replace").strip()
        except OSError:
            return ""

    try:
        assert proc.stdin is not None and proc.stdout is not None
        out_fd = proc.stdout.fileno()
        try:
            proc.stdin.write(f"start\nupdate HEAD {new_oid} {expected_old_oid}\nprepare\n".encode("utf-8"))
        except OSError:
            out1, out2 = "", None
        else:
            out1 = _read_pipe_line_bounded(out_fd, read_buf)
            out2 = _read_pipe_line_bounded(out_fd, read_buf) if out1 == "start: ok" else None
        if out1 != "start: ok" or out2 != "prepare: ok":
            _cleanup_ref_tx_process(proc, send_abort=False, wait_grace=0.1, stop_hook_children=stop_hook_children)
            cleaned_up = True
            err_txt = _read_stderr()
            reason = "handshake_timeout" if (out1 is None or out2 is None) else (err_txt or out2 or out1 or f"update-ref exit {proc.returncode}")
            return False, reason

        handshake_ok = True
        # Both worktree HEAD and dereferenced branch ref are now locked; verify active branch before commit.
        locked_sym = _current_head_symref(root)
        if locked_sym != branch_ref:
            return False, f"Active HEAD moved concurrently (expected '{branch_ref}', got '{locked_sym}')"
        br_sym = bc.git_run(root, ["symbolic-ref", "--quiet", "--no-recurse", branch_ref], read_only=True)
        if br_sym.returncode == 0:
            return False, f"Refused to publish through chained symbolic branch ref '{branch_ref}'"
        tip_p = bc.git_run(root, ["rev-parse", "--verify", "--quiet", branch_ref], read_only=True)
        if expected_is_unborn:
            if tip_p.returncode == 0:
                actual_tip = tip_p.stdout.decode("utf-8", errors="replace").strip()
                return False, f"Branch '{branch_ref}' was created concurrently at {actual_tip}"
        else:
            actual_tip = tip_p.stdout.decode("utf-8", errors="replace").strip() if tip_p.returncode == 0 else None
            if actual_tip != expected_old_oid:
                return False, f"Branch '{branch_ref}' moved concurrently (expected {expected_old_oid}, got {actual_tip})"

        commit_sent = True
        try:
            proc.stdin.write(b"commit\n")
        except OSError:
            out3 = ""
        else:
            out3 = _read_pipe_line_bounded(out_fd, read_buf)
        _cleanup_ref_tx_process(proc, send_abort=False, wait_grace=2.0 if out3 == "commit: ok" else 0.1,
                                stop_hook_children=stop_hook_children)
        cleaned_up = True
        if out3 == "commit: ok" and proc.returncode == 0:
            return True, ""

        err_txt = _read_stderr()
        detail = "commit_timeout" if out3 is None else (err_txt or out3 or f"update-ref exit {proc.returncode}")
        # Once `commit` has been sent, any missing acknowledgement or abnormal exit is ambiguous
        # even if the branch tip later matches `expected_old_oid`; preserve the recovery journal.
        raise CheckpointError(
            f"Commit publication could not be conclusively verified after commit on '{branch_ref}' ({detail}); "
            "recovery journal preserved — run --recover"
        )
    finally:
        try:
            if not cleaned_up:
                _cleanup_ref_tx_process(
                    proc,
                    send_abort=handshake_ok and not commit_sent,
                    wait_grace=2.0 if handshake_ok else 0.1,
                    stop_hook_children=stop_hook_children,
                )
        finally:
            resources.close()


def _reconcile_real_index_atomic(
    root: Path,
    *,
    branch_ref: str,
    expected_published_oid: str,
    expected_index_sha256: str,
    updates: Sequence[tuple[str, str | None, str | None]],
    expected_unrelated_entries: Mapping[str, tuple[str, str, str]],
    timeout_seconds: float = 2.0,
    lock_owner_callback: Callable[[dict[str, int] | None], None] | None = None,
) -> tuple[bool, str, str | None, dict[str, tuple[str, str, str]] | None]:
    """Atomically reconcile `.git/index` for committed `updates` while holding `.git/index.lock`.

    Returns `(ok, message, new_index_sha256, new_stage_map)`.
    Verifies active HEAD symref, branch tip, and real-index SHA-256 both before building and
    immediately before `os.replace`, preventing silent clobbering by noncooperating writers.
    """
    if any(os.environ.get(k) for k in ("GIT_INDEX_FILE", *bc.FORBIDDEN_GIT_ENV_OVERRIDES)):
        return False, "Refused real-index reconciliation while inherited Git override env vars are set", None, None

    idx_path = _git_path(root, "index")
    lock_path = _git_path(root, "index.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    deadline = time.monotonic() + timeout_seconds
    lock_fd: int | None = None
    while True:
        try:
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            lock_fd = os.open(str(lock_path), flags, 0o600)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                return (
                    False,
                    "Concurrent Git client holds .git/index.lock; refused to force real-index reconciliation",
                    None,
                    None,
                )
            time.sleep(0.05)
        except OSError as exc:
            return False, f"Cannot create .git/index.lock: {exc}", None, None

    replaced = False
    tmp_work_idx: Path | None = None
    lock_st: os.stat_result | None = None
    try:
        lock_st = os.fstat(lock_fd)
        if lock_owner_callback is not None:
            lock_owner_callback({"dev": int(lock_st.st_dev), "ino": int(lock_st.st_ino), "pid": os.getpid()})
        cur_sym = _current_head_symref(root)
        if cur_sym != branch_ref:
            return (
                False,
                f"Active HEAD changed concurrently before index reconciliation (expected '{branch_ref}', got '{cur_sym}')",
                None,
                None,
            )
        tip_p = bc.git_run(root, ["rev-parse", "--verify", "--quiet", branch_ref], read_only=True)
        if tip_p.returncode != 0 or tip_p.stdout.decode("utf-8", errors="replace").strip() != expected_published_oid:
            return (
                False,
                f"Branch '{branch_ref}' moved concurrently before index reconciliation; refused real-index overwrite",
                None,
                None,
            )

        current_bytes = idx_path.read_bytes() if os.path.lexists(idx_path) else b""
        current_sha = bc.sha256_bytes(current_bytes)
        if current_sha != expected_index_sha256:
            return (
                False,
                "Concurrent noncooperating Git client modified .git/index during checkpoint; "
                "refused real-index overwrite to protect staged changes",
                None,
                None,
            )

        tfd, tname = tempfile.mkstemp(prefix=".sb-reconcile-idx-", dir=str(idx_path.parent))
        os.close(tfd)
        tmp_work_idx = Path(tname)
        if current_bytes:
            tmp_work_idx.write_bytes(current_bytes)
        else:
            tmp_work_idx.unlink(missing_ok=True)

        _apply_updates_to_index(root, tmp_work_idx, updates)

        updated_paths = {u[0] for u in updates}
        new_stage_map = _read_index_stage_map(root, index_file=tmp_work_idx)
        for path, prev_tuple in expected_unrelated_entries.items():
            if path in updated_paths:
                continue
            if new_stage_map.get(path) != prev_tuple:
                return (
                    False,
                    f"Real-index reconciliation safety check failed: unrelated entry '{path}' changed unexpectedly",
                    None,
                    None,
                )

        new_bytes = tmp_work_idx.read_bytes()
        new_sha = bc.sha256_bytes(new_bytes)

        view = memoryview(new_bytes)
        written = 0
        while written < len(view):
            n = os.write(lock_fd, view[written:])
            if n <= 0:
                return False, "Short or zero-byte write while writing reconciled .git/index.lock", None, None
            written += n
        if os.fstat(lock_fd).st_size != len(new_bytes):
            return False, "Reconciled .git/index.lock size mismatch after write; refused replacement", None, None
        os.fsync(lock_fd)
        # Final recheck IMMEDIATELY before os.replace (catches noncooperating writers, branch switch, OR same-branch tip advance).
        if _current_head_symref(root) != branch_ref:
            return (
                False,
                "Active HEAD changed concurrently right before index replacement; refused real-index overwrite",
                None,
                None,
            )
        recheck_tip = bc.git_run(root, ["rev-parse", "--verify", "--quiet", branch_ref], read_only=True)
        if recheck_tip.returncode != 0 or recheck_tip.stdout.decode("utf-8", errors="replace").strip() != expected_published_oid:
            return (
                False,
                f"Branch '{branch_ref}' tip advanced concurrently right before index replacement; refused real-index overwrite",
                None,
                None,
            )
        recheck_bytes = idx_path.read_bytes() if os.path.lexists(idx_path) else b""
        if bc.sha256_bytes(recheck_bytes) != expected_index_sha256:
            return (
                False,
                "Concurrent noncooperating writer replaced .git/index during index reconciliation; "
                "refused real-index overwrite to protect newly staged changes",
                None,
                None,
            )
        try:
            cur_lock_st = os.lstat(lock_path)
        except OSError:
            return False, "Lock file .git/index.lock disappeared unexpectedly before replace", None, None
        if (cur_lock_st.st_dev, cur_lock_st.st_ino) != (lock_st.st_dev, lock_st.st_ino):
            return False, "Lock file .git/index.lock inode changed unexpectedly before replace", None, None

        os.close(lock_fd)
        lock_fd = None

        os.replace(lock_path, idx_path)
        replaced = True
        bc.fsync_directory(idx_path.parent)
        return True, "reconciled", new_sha, new_stage_map
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass
        if not replaced and lock_st is not None:
            try:
                cur_st = os.lstat(lock_path)
                if (cur_st.st_dev, cur_st.st_ino) == (lock_st.st_dev, lock_st.st_ino):
                    lock_path.unlink(missing_ok=True)
            except OSError:
                pass
        if lock_owner_callback is not None:
            try:
                lock_owner_callback(None)
            except OSError:
                pass
        if tmp_work_idx is not None:
            try:
                tmp_work_idx.unlink(missing_ok=True)
            except OSError:
                pass


def _journal_dir(root: Path) -> Path:
    return bc.resolve_safe_path(root, bc.CHECKPOINT_JOURNAL_REL_DIR, allow_symlink_leaf=False, allow_symlink_dirs=False)


def _list_pending_journals(root: Path) -> list[Path]:
    jdir = _journal_dir(root)
    if not jdir.exists():
        return []
    if not jdir.is_dir():
        raise CheckpointError(f"{bc.CHECKPOINT_JOURNAL_REL_DIR} must be a regular directory")
    return sorted(p for p in jdir.iterdir() if p.is_file() and p.suffix == ".json")


def _write_journal(root: Path, tx_id: str, data: dict[str, Any]) -> Path:
    jdir = _journal_dir(root)
    jdir.mkdir(parents=True, exist_ok=True)
    jpath = bc.resolve_safe_path(
        root,
        f"{bc.CHECKPOINT_JOURNAL_REL_DIR}/{tx_id}.json",
        allow_symlink_leaf=False,
        allow_symlink_dirs=False,
    )
    bc.atomic_write_text(jpath, bc.canonical_json_dumps(data))
    return jpath


def _remove_journal(root: Path, tx_id: str) -> None:
    try:
        jpath = bc.resolve_safe_path(
            root,
            f"{bc.CHECKPOINT_JOURNAL_REL_DIR}/{tx_id}.json",
            allow_symlink_leaf=False,
            allow_symlink_dirs=False,
        )
    except bc.PathSafetyError as exc:
        raise CheckpointError(f"Unsafe recovery journal path for '{tx_id}': {exc}") from exc
    try:
        jpath.unlink(missing_ok=True)
    except OSError as exc:
        raise CheckpointError(f"Failed to remove recovery journal '{jpath.name}': {exc}") from exc

def _parse_review_boundary_arg(spec: str) -> tuple[str, int, str]:
    """Parse `<session_id>:<byte_offset>:<64-hex-sha256>` from the right so colons in IDs survive."""
    parts = spec.rsplit(":", 2)
    if len(parts) != 3:
        raise CheckpointError(
            f"Invalid --review-boundary format {spec!r}; expected '<session_id>:<byte_offset>:<64-hex-sha256>'"
        )
    sid, off_s, sha = parts
    try:
        offset = int(off_s)
    except ValueError as exc:
        raise CheckpointError(f"Invalid byte offset in --review-boundary {spec!r}") from exc
    if offset <= 0 or not bc.HEX64_RE.match(sha):
        raise CheckpointError(f"Invalid offset or SHA-256 in --review-boundary {spec!r}")
    return sid, offset, sha


def _write_content_addressed_file(root: Path, rel_path: str, expected_bytes: bytes) -> bool:
    """Write a content-addressed JSON file if absent; return True iff newly created."""
    safe = bc.resolve_safe_path(root, rel_path, allow_symlink_leaf=False, allow_symlink_dirs=False)
    if os.path.lexists(safe):
        if not safe.is_file():
            raise CheckpointError(f"Existing non-regular file blocks portable record {rel_path}")
        existing = safe.read_bytes()
        if existing != expected_bytes:
            raise CheckpointError(
                f"Existing portable record {rel_path} has different bytes than its content-addressed payload"
            )
        return False
    bc.atomic_write_text(safe, expected_bytes.decode("utf-8"))
    return True


def _verify_commit_contains_targets(
    root: Path,
    commit_oid: str,
    target_records: Sequence[Mapping[str, Any]],
) -> tuple[bool, str]:
    """Verify `commit_oid` tree contains exact expected blobs/modes (or deletions) for all targets."""
    tree_map = _read_tree_entry_map(root, commit_oid)
    for item in target_records:
        rel = str(item["rel_path"])
        exists = bool(item["exists"])
        if exists:
            expected_mode = str(item["mode"])
            expected_blob = str(item["blob_oid"])
            actual = tree_map.get(rel)
            if actual != (expected_mode, expected_blob):
                return False, f"Committed tree mismatch for '{rel}': expected {(expected_mode, expected_blob)}, got {actual}"
        else:
            if rel in tree_map:
                return False, f"Deleted target '{rel}' still present in commit {commit_oid}"
    return True, "verified"


def _prepare_and_execute_commit_r(
    *,
    root: Path,
    sl: Any,
    tx_id: str,
    journal: dict[str, Any],
    branch_ref: str,
    knowledge_commit_oid: str,
    parent_commit_oid: str | None = None,
    object_format: str,
    gpg_sign: bool,
    workspace_id: str,
    frozen_sessions: Sequence[Mapping[str, Any]],
    pending_observations: Sequence[Mapping[str, Any]],
    workspace_needs_commit_in_r: bool,
    receipt_message: str,
    real_index_sha256: str,
    real_index_entries: Mapping[str, tuple[str, str, str]],
    omp_sessions_dir: Path | None,
    env: Mapping[str, str] | None,
    fault_injector: Callable[[str], None] | None,
    knowledge_was_created: bool,
    on_r_published: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Phase 2 (Revalidation) + Phase 3 (Commit R) shared by live checkpoint and `--recover`."""
    base_parent_oid = parent_commit_oid or knowledge_commit_oid
    # --- Revalidation Gate ---
    if _current_head_symref(root) != branch_ref:
        journal["stage"] = "k_published_r_pending"
        journal["last_error"] = f"Active HEAD moved away from '{branch_ref}' before Commit R"
        _write_journal(root, tx_id, journal)
        return {
            "ok": False,
            "status": "knowledge_saved_ack_pending",
            "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
            "detail": journal["last_error"],
            "commit_k": knowledge_commit_oid if knowledge_was_created else None,
            "knowledge_commit": knowledge_commit_oid,
            "commit_r": None,
            "recovery_required": True,
            "dashboard_status": DASHBOARD_PENDING_MSG,
            "remote_operations": 0,
        }

    tip_proc = bc.git_run(root, ["rev-parse", "--verify", "--quiet", branch_ref], read_only=True)
    if tip_proc.returncode != 0 or tip_proc.stdout.decode("utf-8", errors="replace").strip() != base_parent_oid:
        journal["stage"] = "k_published_r_pending"
        journal["last_error"] = "Branch tip moved concurrently before Commit R"
        _write_journal(root, tx_id, journal)
        return {
            "ok": False,
            "status": "knowledge_saved_ack_pending",
            "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
            "detail": journal["last_error"],
            "commit_k": knowledge_commit_oid if knowledge_was_created else None,
            "knowledge_commit": knowledge_commit_oid,
            "commit_r": None,
            "recovery_required": True,
            "dashboard_status": DASHBOARD_PENDING_MSG,
            "remote_operations": 0,
        }
    ok_k, k_msg = _verify_commit_contains_targets(root, knowledge_commit_oid, journal.get("target_records", []))
    if not ok_k:
        journal["stage"] = "k_published_r_pending"
        journal["last_error"] = f"Knowledge commit revalidation failed: {k_msg}"
        _write_journal(root, tx_id, journal)
        return {
            "ok": False,
            "status": "knowledge_saved_ack_pending",
            "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
            "detail": journal["last_error"],
            "commit_k": knowledge_commit_oid if knowledge_was_created else None,
            "knowledge_commit": knowledge_commit_oid,
            "commit_r": None,
            "recovery_required": True,
            "dashboard_status": DASHBOARD_PENDING_MSG,
            "remote_operations": 0,
        }

    ws_now, ws_errs = bc.load_workspace(root)
    if ws_errs or ws_now != workspace_id:
        journal["stage"] = "k_published_r_pending"
        journal["last_error"] = "Workspace identity changed or became invalid before Commit R"
        _write_journal(root, tx_id, journal)
        return {
            "ok": False,
            "status": "knowledge_saved_ack_pending",
            "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
            "detail": journal["last_error"],
            "commit_k": knowledge_commit_oid if knowledge_was_created else None,
            "knowledge_commit": knowledge_commit_oid,
            "commit_r": None,
            "recovery_required": True,
            "dashboard_status": DASHBOARD_PENDING_MSG,
            "remote_operations": 0,
        }

    ledger_now = sl.evaluate_ledger_status(root, omp_sessions_dir=omp_sessions_dir, env=env, ref=base_parent_oid)
    if ledger_now["workspace_conflicts"]:
        journal["stage"] = "k_published_r_pending"
        journal["last_error"] = "Workspace conflicts detected during pre-R revalidation"
        _write_journal(root, tx_id, journal)
        return {
            "ok": False,
            "status": "knowledge_saved_ack_pending",
            "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
            "detail": journal["last_error"],
            "commit_k": knowledge_commit_oid if knowledge_was_created else None,
            "knowledge_commit": knowledge_commit_oid,
            "commit_r": None,
            "recovery_required": True,
            "dashboard_status": DASHBOARD_PENDING_MSG,
            "remote_operations": 0,
        }

    by_sid_now = {s["session_id"]: s for s in ledger_now["sessions"]}
    disc_now = sl.discover_omp_sessions(root, omp_sessions_dir=omp_sessions_dir, env=env)

    # Revalidate every frozen session boundary and previous receipt history!
    receipt_specs: list[tuple[str, bytes, str, str]] = []  # (rel_path, raw_bytes, digest, sid)
    verified_inspections: list[Any] = []

    for fs in frozen_sessions:
        sid = str(fs["session_id"])
        ns = str(fs["source_namespace"])
        rev_bnd = sl.PrefixBoundary(
            byte_offset=int(fs["reviewed_boundary"]["byte_offset"]),
            prefix_sha256=str(fs["reviewed_boundary"]["prefix_sha256"]),
        )
        prev_sha = fs.get("previous_receipt_sha256")
        prev_bnd_raw = fs.get("previous_boundary")
        prev_bnd = (
            sl.PrefixBoundary(int(prev_bnd_raw["byte_offset"]), str(prev_bnd_raw["prefix_sha256"]))
            if prev_bnd_raw is not None
            else None
        )
        reconciled_shas = list(fs.get("reconciled_receipt_sha256s", []))
        outcome = str(fs["review_outcome"])

        # Revalidate receipt history matches expected predecessor(s).
        sr_now = by_sid_now.get(sid)
        if reconciled_shas:
            expected_tips = sorted([prev_sha, *reconciled_shas])
            actual_tips = sorted(sr_now["receipt_tips"]) if sr_now else []
            if actual_tips != expected_tips:
                journal["stage"] = "k_published_r_pending"
                journal["last_error"] = f"Receipt history changed concurrently for session '{sid}'"
                _write_journal(root, tx_id, journal)
                return {
                    "ok": False,
                    "status": "knowledge_saved_ack_pending",
                    "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
                    "detail": journal["last_error"],
                    "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                    "knowledge_commit": knowledge_commit_oid,
                    "commit_r": None,
                    "recovery_required": True,
                    "dashboard_status": DASHBOARD_PENDING_MSG,
                    "remote_operations": 0,
                }
        else:
            actual_tip = sr_now["effective_tip_receipt"] if sr_now else None
            if actual_tip != prev_sha:
                journal["stage"] = "k_published_r_pending"
                journal["last_error"] = f"Receipt tip changed concurrently for session '{sid}'"
                _write_journal(root, tx_id, journal)
                return {
                    "ok": False,
                    "status": "knowledge_saved_ack_pending",
                    "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
                    "detail": journal["last_error"],
                    "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                    "knowledge_commit": knowledge_commit_oid,
                    "commit_r": None,
                    "recovery_required": True,
                    "dashboard_status": DASHBOARD_PENDING_MSG,
                    "remote_operations": 0,
                }

        # Revalidate frozen transcript prefix on verified regular file descriptor.
        local_insp = disc_now.sessions.get(sid)
        if local_insp is None:
            journal["stage"] = "k_published_r_pending"
            journal["last_error"] = f"Transcript for session '{sid}' unavailable or duplicated during pre-R revalidation"
            _write_journal(root, tx_id, journal)
            return {
                "ok": False,
                "status": "knowledge_saved_ack_pending",
                "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
                "detail": journal["last_error"],
                "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                "knowledge_commit": knowledge_commit_oid,
                "commit_r": None,
                "recovery_required": True,
                "dashboard_status": DASHBOARD_PENDING_MSG,
                "remote_operations": 0,
            }

        ok_v, v_reason, _ = sl.verify_transcript_boundary(
            local_insp.path,
            root_real=root,
            expected_session_id=sid,
            boundary=rev_bnd,
        )
        if not ok_v:
            err_detail = f"Frozen transcript prefix failed revalidation for session '{sid}': {v_reason}"
            _remove_journal(root, tx_id)
            return {
                "ok": False,
                "status": "knowledge_saved_ack_pending",
                "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
                "detail": err_detail,
                "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                "knowledge_commit": knowledge_commit_oid,
                "commit_r": None,
                "recovery_required": False,
                "dashboard_status": DASHBOARD_PENDING_MSG,
                "remote_operations": 0,
            }

        verified_inspections.append(local_insp)
        _, rec_digest, rec_bytes = sl.build_receipt_payload(
            workspace_id=workspace_id,
            source_namespace=ns,
            session_id=sid,
            previous_receipt_sha256=prev_sha,
            previous_boundary=prev_bnd,
            reviewed_boundary=rev_bnd,
            knowledge_commit=knowledge_commit_oid,
            git_object_format=object_format,
            review_outcome=outcome,
            reconciled_receipt_sha256s=reconciled_shas,
        )
        rec_rel = f"{bc.SESSION_REVIEWS_REL_DIR}/{rec_digest}.json"
        receipt_specs.append((rec_rel, rec_bytes, rec_digest, sid))

    obs_specs: list[tuple[str, bytes, str, str]] = []
    for po in pending_observations:
        sid = str(po["session_id"])
        ns = str(po["source_namespace"])
        obs_bnd = sl.PrefixBoundary(
            byte_offset=int(po["observed_boundary"]["byte_offset"]),
            prefix_sha256=str(po["observed_boundary"]["prefix_sha256"]),
        )
        _, obs_digest, obs_bytes = sl.build_observation_payload(
            workspace_id=workspace_id,
            source_namespace=ns,
            session_id=sid,
            observed_boundary=obs_bnd,
        )
        obs_rel = f"{bc.SESSION_OBSERVATIONS_REL_DIR}/{obs_digest}.json"
        obs_specs.append((obs_rel, obs_bytes, obs_digest, sid))

    # --- Build Commit R in Isolated Index (based on base_parent_oid) ---
    k_tree_map = _read_tree_entry_map(root, base_parent_oid)
    r_updates: list[tuple[str, str | None, str | None]] = []
    r_files_to_write: list[tuple[str, bytes]] = []

    if workspace_needs_commit_in_r:
        ws_snap = _snapshot_worktree_target(root, bc.WORKSPACE_REL_PATH)
        if not ws_snap.exists or ws_snap.content_bytes is None:
            raise CheckpointError("state/workspace.json vanished before Commit R")
        ws_blob = _git_hash_object_bytes(root, ws_snap.content_bytes, write=True)
        if k_tree_map.get(bc.WORKSPACE_REL_PATH) != ("100644", ws_blob):
            r_updates.append((bc.WORKSPACE_REL_PATH, "100644", ws_blob))

    for rec_rel, rec_bytes, _, _ in receipt_specs:
        blob_oid = _git_hash_object_bytes(root, rec_bytes, write=True)
        if k_tree_map.get(rec_rel) != ("100644", blob_oid):
            r_updates.append((rec_rel, "100644", blob_oid))
            r_files_to_write.append((rec_rel, rec_bytes))

    for obs_rel, obs_bytes, _, _ in obs_specs:
        blob_oid = _git_hash_object_bytes(root, obs_bytes, write=True)
        if k_tree_map.get(obs_rel) != ("100644", blob_oid):
            r_updates.append((obs_rel, "100644", blob_oid))
            r_files_to_write.append((obs_rel, obs_bytes))

    # Check generated Commit R paths against BOTH real index AND worktree BEFORE writing anything!
    for rel_p, exp_mode, exp_blob in r_updates:
        idx_ent = real_index_entries.get(rel_p)
        idx_pair = (idx_ent[0], idx_ent[1]) if idx_ent is not None else None
        base_pair = k_tree_map.get(rel_p)
        if idx_pair is not None and idx_pair != base_pair and idx_pair != (exp_mode, exp_blob):
            err_msg = (
                f"Conflicting pre-staged bytes in real Git index for generated Commit R path '{rel_p}'; "
                "refusing to overwrite owner staged content"
            )
            journal["stage"] = "k_published_r_pending"
            journal["last_error"] = err_msg
            _write_journal(root, tx_id, journal)
            return {
                "ok": False,
                "status": "knowledge_saved_ack_pending",
                "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
                "detail": err_msg,
                "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                "knowledge_commit": knowledge_commit_oid,
                "commit_r": None,
                "recovery_required": True,
                "dashboard_status": DASHBOARD_PENDING_MSG,
                "remote_operations": 0,
            }
    for rel_p, raw_b in r_files_to_write:
        safe_p = bc.resolve_safe_path(root, rel_p, allow_symlink_leaf=False, allow_symlink_dirs=False)
        if os.path.lexists(safe_p):
            if not safe_p.is_file() or safe_p.read_bytes() != raw_b:
                err_msg = f"Conflicting existing worktree file at generated Commit R path '{rel_p}'"
                journal["stage"] = "k_published_r_pending"
                journal["last_error"] = err_msg
                _write_journal(root, tx_id, journal)
                return {
                    "ok": False,
                    "status": "knowledge_saved_ack_pending",
                    "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
                    "detail": err_msg,
                    "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                    "knowledge_commit": knowledge_commit_oid,
                    "commit_r": None,
                    "recovery_required": True,
                    "dashboard_status": DASHBOARD_PENDING_MSG,
                    "remote_operations": 0,
                }

    if not r_updates:
        if verified_inspections:
            sl.update_session_bindings(root, workspace_id, verified_inspections)
        ok_noupd, noupd_detail, live_noupd = _verify_final_post_bindings(
            root,
            sl,
            branch_ref=branch_ref,
            expected_tip=base_parent_oid,
            frozen_sessions=frozen_sessions,
            omp_sessions_dir=omp_sessions_dir,
            env=env,
        )
        if ok_noupd:
            with _locked_verified_branch_tip(root, branch_ref, base_parent_oid) as (lk_ok, lk_detail, lk_tip):
                if lk_ok:
                    _remove_journal(root, tx_id)
                else:
                    ok_noupd = False
                    noupd_detail = lk_detail
                    live_noupd = lk_tip
        if not ok_noupd:
            return {
                "ok": False,
                "status": "r_published_verification_mismatch",
                "message": (
                    f"Finalization check failed before clearing no-update Commit R journal "
                    f"({noupd_detail}); retaining journal"
                ),
                "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                "knowledge_commit": knowledge_commit_oid,
                "actual_branch_tip": live_noupd,
                "commit_r": None,
                "receipts_committed_in_git": False,
                "recovery_required": True,
                "dashboard_status": DASHBOARD_PENDING_MSG,
                "remote_operations": 0,
            }
        return {
            "ok": True,
            "status": "completed",
            "commit_k": knowledge_commit_oid if knowledge_was_created else None,
            "knowledge_commit": knowledge_commit_oid,
            "commit_r": None,
            "acknowledged_sessions": [s for _, _, _, s in receipt_specs],
            "recorded_receipts": [d for _, _, d, _ in receipt_specs],
            "recorded_observations": [d for _, _, d, _ in obs_specs],
            "dashboard_status": DASHBOARD_PENDING_MSG,
            "remote_operations": 0,
        }
    newly_created_wt_files: list[str] = []
    published_r = False
    try:
        for rel_p, raw_b in r_files_to_write:
            if _write_content_addressed_file(root, rel_p, raw_b):
                newly_created_wt_files.append(rel_p)

        with tempfile.TemporaryDirectory(prefix=".sb-iso-r-") as td:
            iso_r = Path(td) / "index"
            tree_r = _build_isolated_index(root, base_parent_oid, iso_r, r_updates)
            _run_blocking_health_check(root, iso_r)
            _run_pre_commit_hook(root, iso_r)
            wt_check = bc.git_run(root, ["write-tree"], read_only=False, env_overrides={"GIT_INDEX_FILE": str(iso_r)})
            if wt_check.returncode != 0 or wt_check.stdout.decode("utf-8", errors="replace").strip() != tree_r:
                raise CheckpointError("pre-commit hook modified isolated Commit R index unexpectedly; aborting Commit R")
            final_r_msg = _run_message_hooks(root, receipt_message, iso_r)

        commit_r_oid = _create_commit_object(root, tree_r, base_parent_oid, final_r_msg, gpg_sign=gpg_sign)

        # Revalidate frozen transcript prefixes AGAIN after hooks & signing, immediately before Commit R publication!
        disc_pre_pub = sl.discover_omp_sessions(root, omp_sessions_dir=omp_sessions_dir, env=env)
        if frozen_sessions and not disc_pre_pub.discovery_complete:
            raise CheckpointError("OMP session discovery became incomplete during Commit R hooks; aborting acknowledgement")
        for fs in frozen_sessions:
            sid = str(fs["session_id"])
            rev_bnd = sl.PrefixBoundary(
                byte_offset=int(fs["reviewed_boundary"]["byte_offset"]),
                prefix_sha256=str(fs["reviewed_boundary"]["prefix_sha256"]),
            )
            insp_pre = disc_pre_pub.sessions.get(sid)
            if insp_pre is None:
                raise CheckpointError(f"Transcript for session '{sid}' unavailable after Commit R hooks")
            ok_post_hk, reason_post_hk, _ = sl.verify_transcript_boundary(
                insp_pre.path,
                root_real=root,
                expected_session_id=sid,
                boundary=rev_bnd,
            )
            if not ok_post_hk:
                for rel_p in newly_created_wt_files:
                    try:
                        (root / rel_p).unlink(missing_ok=True)
                    except OSError:
                        pass
                _remove_journal(root, tx_id)
                return {
                    "ok": False,
                    "status": "knowledge_saved_ack_pending",
                    "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
                    "detail": f"Frozen transcript prefix changed during Commit R hooks/signing for '{sid}': {reason_post_hk}",
                    "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                    "knowledge_commit": knowledge_commit_oid,
                    "commit_r": None,
                    "recovery_required": False,
                    "dashboard_status": DASHBOARD_PENDING_MSG,
                    "remote_operations": 0,
                }

        if fault_injector is not None:
            fault_injector("before_r_publish")

        r_expected_paths: list[str] = [bc.WORKSPACE_REL_PATH]
        for rel_p, _, _ in r_updates:
            if rel_p not in r_expected_paths:
                r_expected_paths.append(rel_p)
        for rel_p, _, _, _ in receipt_specs:
            if rel_p not in r_expected_paths:
                r_expected_paths.append(rel_p)
        for rel_p, _, _, _ in obs_specs:
            if rel_p not in r_expected_paths:
                r_expected_paths.append(rel_p)
        journal["stage"] = "publishing_r"
        journal["commit_r_oid"] = commit_r_oid
        journal["r_updates"] = [{"rel_path": u[0], "mode": u[1], "blob_oid": u[2]} for u in r_updates]
        journal["r_expected_paths"] = r_expected_paths
        journal["r_expected_receipts"] = [
            {"session_id": sid, "receipt_digest": rec_digest} for _, _, rec_digest, sid in receipt_specs
        ]
        journal["real_index_sha256_before_r"] = real_index_sha256
        journal["post_commit_r_hook_state"] = "not_started"
        _write_journal(root, tx_id, journal)

        ok_pub, pub_err = _publish_branch_cas(
            root,
            branch_ref,
            commit_r_oid,
            base_parent_oid,
            "checkpoint: session reviews",
        )
        if not ok_pub:
            for rel_p in newly_created_wt_files:
                try:
                    (root / rel_p).unlink(missing_ok=True)
                except OSError:
                    pass
            journal["stage"] = "k_published_r_pending"
            journal["commit_r_oid"] = None
            journal["last_error"] = f"Commit R publication rejected (CAS mismatch): {pub_err}"
            _write_journal(root, tx_id, journal)
            return {
                "ok": False,
                "status": "knowledge_saved_ack_pending",
                "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
                "detail": journal["last_error"],
                "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                "knowledge_commit": knowledge_commit_oid,
                "commit_r": None,
                "recovery_required": True,
                "dashboard_status": DASHBOARD_PENDING_MSG,
                "remote_operations": 0,
            }

        published_r = True
        journal["r_published_confirmed"] = True
        _write_journal(root, tx_id, journal)
        if on_r_published is not None:
            on_r_published()
        if fault_injector is not None:
            fault_injector("after_r_publish_before_r_reconcile")
        def _record_r_lock(owner: dict[str, int] | None) -> None:
            if owner is None:
                journal.pop("owned_index_lock", None)
            else:
                journal["owned_index_lock"] = owner
            _write_journal(root, tx_id, journal)

        ok_rec, rec_msg, _, _ = _reconcile_real_index_atomic(
            root,
            branch_ref=branch_ref,
            expected_published_oid=commit_r_oid,
            expected_index_sha256=real_index_sha256,
            updates=r_updates,
            expected_unrelated_entries=real_index_entries,
            lock_owner_callback=_record_r_lock,
        )
        if not ok_rec:
            actual_tip = bc.git_run(root, ["rev-parse", "--verify", "--quiet", branch_ref], read_only=True)
            actual_tip_oid = actual_tip.stdout.decode("utf-8", errors="replace").strip() if actual_tip.returncode == 0 else None
            r_reachable = False
            if actual_tip_oid:
                if actual_tip_oid == commit_r_oid:
                    r_reachable = True
                else:
                    anc_r = bc.git_run(root, ["merge-base", "--is-ancestor", commit_r_oid, actual_tip_oid], read_only=True)
                    r_reachable = anc_r.returncode == 0
            r_tree_now = _read_tree_entry_map(root, commit_r_oid)
            tip_tree_now = _read_tree_entry_map(root, actual_tip_oid) if actual_tip_oid else {}
            receipts_present_at_tip = bool(
                r_reachable
                and bool(receipt_specs)
                and all(
                    r_tree_now.get(rel_p) is not None and tip_tree_now.get(rel_p) == r_tree_now.get(rel_p)
                    for rel_p, _, _, _ in receipt_specs
                )
            )
            journal["stage"] = "r_published_index_reconcile_pending"
            journal["last_error"] = rec_msg
            _write_journal(root, tx_id, journal)
            if receipts_present_at_tip:
                status_msg = (
                    f"Commit R ({commit_r_oid}) IS reachable on {branch_ref} and receipts are present at tip "
                    f"({actual_tip_oid}), but real Git index reconciliation failed and requires recovery: {rec_msg}"
                )
            elif r_reachable:
                status_msg = (
                    f"Commit R ({commit_r_oid}) is an ancestor of {branch_ref} ({actual_tip_oid}), "
                    f"but expected receipt(s) are no longer present at the current tip and real Git index "
                    f"reconciliation failed: {rec_msg}"
                )
            else:
                status_msg = (
                    f"Commit R ({commit_r_oid}) was displaced on {branch_ref} (current tip={actual_tip_oid}; "
                    f"receipts are NOT currently acknowledged on {branch_ref}) and real Git index reconciliation "
                    f"failed: {rec_msg}"
                )
            return {
                "ok": False,
                "status": "r_published_index_reconcile_pending",
                "message": status_msg,
                "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                "knowledge_commit": knowledge_commit_oid,
                "commit_r": commit_r_oid,
                "actual_branch_tip": actual_tip_oid,
                "commit_r_reachable_on_branch": r_reachable,
                "receipts_committed_in_git": receipts_present_at_tip,
                "recovery_required": True,
                "dashboard_status": DASHBOARD_PENDING_MSG,
                "remote_operations": 0,
            }

        # Track post-commit hook execution state separately so recovery distinguishes hooks that never
        # started from interrupted hooks whose outcome is unknown.
        journal["post_commit_r_hook_state"] = "started"
        _write_journal(root, tx_id, journal)
        post_hook_warn = _run_post_commit_hook(root)
        journal["post_commit_r_hook_state"] = "completed"
        _write_journal(root, tx_id, journal)
        if _current_head_symref(root) != branch_ref:
            detail = (
                f"Active HEAD moved away from '{branch_ref}' after Commit R ({commit_r_oid}) post-commit hook; "
                "cannot confirm session acknowledgement"
            )
            _remove_journal(root, tx_id)
            return {
                "ok": False,
                "status": "r_published_verification_mismatch",
                "message": detail,
                "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                "knowledge_commit": knowledge_commit_oid,
                "commit_r": commit_r_oid,
                "recovery_required": False,
                "dashboard_status": DASHBOARD_PENDING_MSG,
                "remote_operations": 0,
            }

        tip_after_hook_p = bc.git_run(root, ["rev-parse", "--verify", "--quiet", branch_ref], read_only=True)
        tip_after_hook = (
            tip_after_hook_p.stdout.decode("utf-8", errors="replace").strip() if tip_after_hook_p.returncode == 0 else None
        )
        r_still_reachable = False
        if tip_after_hook:
            if tip_after_hook == commit_r_oid:
                r_still_reachable = True
            else:
                anc_r_hk = bc.git_run(root, ["merge-base", "--is-ancestor", commit_r_oid, tip_after_hook], read_only=True)
                r_still_reachable = anc_r_hk.returncode == 0
        if not r_still_reachable:
            detail = (
                f"Commit R ({commit_r_oid}) is no longer reachable from active tip {tip_after_hook} "
                f"on '{branch_ref}' after post-commit hook; Commit R outcome cannot be confirmed"
            )
            _remove_journal(root, tx_id)
            return {
                "ok": False,
                "status": "r_published_verification_mismatch",
                "message": detail,
                "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                "knowledge_commit": knowledge_commit_oid,
                "commit_r": commit_r_oid,
                "actual_branch_tip": tip_after_hook,
                "commit_r_reachable_on_branch": False,
                "receipts_committed_in_git": False,
                "recovery_required": False,
                "dashboard_status": DASHBOARD_PENDING_MSG,
                "remote_operations": 0,
            }

        r_tree_expected = _read_tree_entry_map(root, commit_r_oid)
        tip_tree_after_hook = _read_tree_entry_map(root, tip_after_hook) if tip_after_hook else {}

        # Verify EVERY reported portable record (workspace.json, ALL receipts, ALL observations including reused ones)
        # matches Commit R's exact committed blob at active tip!
        expected_portable_paths: list[str] = [bc.WORKSPACE_REL_PATH]
        for rel_p, _ in r_files_to_write:
            if rel_p not in expected_portable_paths:
                expected_portable_paths.append(rel_p)
        for rel_p, _, _, _ in receipt_specs:
            if rel_p not in expected_portable_paths:
                expected_portable_paths.append(rel_p)
        for rel_p, _, _, _ in obs_specs:
            if rel_p not in expected_portable_paths:
                expected_portable_paths.append(rel_p)

        for rel_p in expected_portable_paths:
            expected_entry = r_tree_expected.get(rel_p)
            if not tip_after_hook or expected_entry is None or tip_tree_after_hook.get(rel_p) != expected_entry:
                detail = (
                    f"Portable record '{rel_p}' is missing or altered at active tip {tip_after_hook} "
                    f"after Commit R ({commit_r_oid}) post-commit hook; Commit R outcome cannot be confirmed"
                )
                _remove_journal(root, tx_id)
                return {
                    "ok": False,
                    "status": "r_published_verification_mismatch",
                    "message": detail,
                    "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                    "knowledge_commit": knowledge_commit_oid,
                    "commit_r": commit_r_oid,
                    "actual_branch_tip": tip_after_hook,
                    "receipts_committed_in_git": False,
                    "recovery_required": False,
                    "dashboard_status": DASHBOARD_PENDING_MSG,
                    "remote_operations": 0,
                }

        # Also verify Commit K saved targets are STILL intact at active tip after Commit R's post-commit hook!
        target_records_j = journal.get("target_records", [])
        if target_records_j:
            ok_k_after_r, k_after_r_msg = (
                _verify_commit_contains_targets(root, tip_after_hook, target_records_j)
                if tip_after_hook
                else (False, "Active branch tip disappeared after Commit R post-commit hook")
            )
            if not ok_k_after_r:
                detail = (
                    f"Saved knowledge targets are missing or altered at active tip {tip_after_hook} "
                    f"after Commit R ({commit_r_oid}) post-commit hook: {k_after_r_msg}"
                )
                _remove_journal(root, tx_id)
                return {
                    "ok": False,
                    "status": "r_published_verification_mismatch",
                    "message": detail,
                    "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                    "knowledge_commit": knowledge_commit_oid,
                    "commit_r": commit_r_oid,
                    "actual_branch_tip": tip_after_hook,
                    "receipts_committed_in_git": False,
                    "recovery_required": False,
                    "dashboard_status": DASHBOARD_PENDING_MSG,
                    "remote_operations": 0,
                }

        # Verify committed workspace identity, receipt state, and live prefix integrity at active HEAD!
        post_ledger = sl.evaluate_ledger_status(root, omp_sessions_dir=omp_sessions_dir, env=env, ref="HEAD")
        if post_ledger["workspace_conflicts"] or post_ledger["workspace_id"] != workspace_id:
            detail = (
                f"Workspace identity verification failed at active HEAD {tip_after_hook} "
                f"(expected {workspace_id}, got {post_ledger['workspace_id']}, "
                f"conflicts={post_ledger['workspace_conflicts']})"
            )
            _remove_journal(root, tx_id)
            return {
                "ok": False,
                "status": "r_published_verification_mismatch",
                "message": detail,
                "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                "knowledge_commit": knowledge_commit_oid,
                "commit_r": commit_r_oid,
                "actual_branch_tip": tip_after_hook,
                "receipts_committed_in_git": False,
                "recovery_required": False,
                "dashboard_status": DASHBOARD_PENDING_MSG,
                "remote_operations": 0,
            }
        if receipt_specs and not bool(post_ledger.get("discovery", {}).get("discovery_complete", False)):
            detail = (
                f"OMP session discovery was incomplete during post-commit verification at active HEAD {tip_after_hook} "
                f"(store_status={post_ledger.get('discovery', {}).get('store_status')}); "
                "cannot confirm session acknowledgement"
            )
            _remove_journal(root, tx_id)
            return {
                "ok": False,
                "status": "r_published_verification_mismatch",
                "message": detail,
                "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                "knowledge_commit": knowledge_commit_oid,
                "commit_r": commit_r_oid,
                "actual_branch_tip": tip_after_hook,
                "receipts_committed_in_git": False,
                "recovery_required": False,
                "dashboard_status": DASHBOARD_PENDING_MSG,
                "remote_operations": 0,
            }
        post_by_sid = {s["session_id"]: s for s in post_ledger["sessions"]}
        for _, _, rec_digest, sid in receipt_specs:
            sr = post_by_sid.get(sid)
            if sr is None or sr["effective_tip_receipt"] != rec_digest or sr.get("prefix_verified") is not True:
                detail = (
                    f"Post-commit verification failed for '{sid}' at active HEAD {tip_after_hook} "
                    f"(Commit R={commit_r_oid}, tip={sr.get('effective_tip_receipt') if sr else None}, "
                    f"prefix_verified={sr.get('prefix_verified') if sr else None}, "
                    f"detail={sr.get('prefix_verify_detail') if sr else None})"
                )
                _remove_journal(root, tx_id)
                return {
                    "ok": False,
                    "status": "r_published_verification_mismatch",
                    "message": detail,
                    "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                    "knowledge_commit": knowledge_commit_oid,
                    "commit_r": commit_r_oid,
                    "actual_branch_tip": tip_after_hook,
                    "recovery_required": False,
                    "dashboard_status": DASHBOARD_PENDING_MSG,
                    "remote_operations": 0,
                }

        if verified_inspections:
            sl.update_session_bindings(root, workspace_id, verified_inspections)

        # Fresh post-binding discovery, prefix verification, and Git-ref-locked journal clearance!
        ok_post_b, post_b_detail, live_post_b = _verify_final_post_bindings(
            root,
            sl,
            branch_ref=branch_ref,
            expected_tip=tip_after_hook,
            frozen_sessions=frozen_sessions,
            omp_sessions_dir=omp_sessions_dir,
            env=env,
        )
        if ok_post_b:
            with _locked_verified_branch_tip(root, branch_ref, tip_after_hook) as (lk_ok, lk_detail, lk_tip):
                if lk_ok:
                    _remove_journal(root, tx_id)
                else:
                    ok_post_b = False
                    post_b_detail = lk_detail
                    live_post_b = lk_tip
        if not ok_post_b:
            detail = f"Post-binding finalization check failed ({post_b_detail}); cannot confirm acknowledgement"
            err_b: dict[str, Any] = {
                "ok": False,
                "status": "r_published_verification_mismatch",
                "message": detail,
                "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                "knowledge_commit": knowledge_commit_oid,
                "commit_r": commit_r_oid,
                "actual_branch_tip": live_post_b,
                "receipts_committed_in_git": False,
                "recovery_required": True,
                "dashboard_status": DASHBOARD_PENDING_MSG,
                "remote_operations": 0,
            }
            if post_hook_warn:
                err_b["warnings"] = [post_hook_warn]
            return err_b
        out: dict[str, Any] = {
            "ok": True,
            "status": "completed",
            "commit_k": knowledge_commit_oid if knowledge_was_created else None,
            "knowledge_commit": knowledge_commit_oid,
            "commit_r": commit_r_oid,
            "acknowledged_sessions": [s for _, _, _, s in receipt_specs],
            "recorded_receipts": [d for _, _, d, _ in receipt_specs],
            "recorded_observations": [d for _, _, d, _ in obs_specs],
            "dashboard_status": DASHBOARD_PENDING_MSG,
            "remote_operations": 0,
        }
        if post_hook_warn:
            out["warnings"] = [post_hook_warn]
        return out
    except FaultInjectedCrash:
        raise
    except CheckpointError as exc:
        if not published_r:
            for rel_p in newly_created_wt_files:
                try:
                    (root / rel_p).unlink(missing_ok=True)
                except OSError:
                    pass
            journal["stage"] = "k_published_r_pending"
            journal["last_error"] = str(exc)
            _write_journal(root, tx_id, journal)
            return {
                "ok": False,
                "status": "knowledge_saved_ack_pending",
                "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
                "detail": str(exc),
                "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                "knowledge_commit": knowledge_commit_oid,
                "commit_r": None,
                "recovery_required": True,
                "dashboard_status": DASHBOARD_PENDING_MSG,
                "remote_operations": 0,
            }
        raise


def run_checkpoint(
    root: Path,
    *,
    paths: Sequence[str] = (),
    message: str | None = None,
    receipt_message: str = "chore(checkpoint): record session review receipts",
    review_sessions: Sequence[str] = (),
    review_boundaries: Sequence[str] = (),
    record_observations: bool = True,
    no_new_knowledge: bool = False,
    no_omp: bool = False,
    dry_run: bool = False,
    omp_sessions_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    lock_timeout: float = 10.0,
    fault_injector: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Execute a deterministic local-only SecondBrain checkpoint transaction."""
    root_real = root.resolve(strict=True)
    sl = _load_session_ledger_module()

    config, cfg_errs = bc.load_config(root_real)
    if cfg_errs or config is None:
        raise CheckpointError("Invalid state/config.json: " + "; ".join(cfg_errs))
    if config.get("checkpoint", {}).get("local_only") is not True:
        raise CheckpointError("checkpoint.local_only must be true")
    if config.get("remote_policy", {}).get("auto_remote_in_checkpoint") is not False:
        raise CheckpointError("remote_policy.auto_remote_in_checkpoint must be false")
    created_ws_tracker = [False]
    published_any_tracker = [False]

    def _execute_core() -> dict[str, Any]:
        pending_journals = _list_pending_journals(root_real)
        if pending_journals:
            raise CheckpointError(
                f"Pending checkpoint recovery journal(s) found ({len(pending_journals)}); "
                "run `_meta/brain-checkpoint.py --recover` first"
            )
        repo_state = _check_git_repo_ready(root_real)
        branch_ref: str = repo_state["branch_ref"]
        has_head: bool = repo_state["has_head"]
        head_oid: str | None = repo_state["head_oid"]
        head_tree: str | None = repo_state["head_tree"]
        obj_fmt: str = repo_state["object_format"]
        gpg_sign: bool = repo_state["gpg_sign"]

        extra_deny = tuple(config.get("checkpoint", {}).get("deny_prefixes", ()))
        inv = bc.discover_workspace_files(root_real, extra_deny_prefixes=extra_deny)
        if not inv.complete:
            raise CheckpointError("Incomplete workspace inventory: " + "; ".join(inv.errors))

        # Validate explicit authorized target paths and detect ambiguous/overlapping edits!
        head_tree_map = _read_tree_entry_map(root_real, head_oid)
        _, real_index_sha_before = _read_index_bytes_and_sha(root_real)
        real_index_entries = _read_index_stage_map(root_real)

        normalized_paths: list[str] = []
        seen_p: set[str] = set()
        for raw_p in paths:
            norm = bc.normalize_rel_posix(raw_p, strip_whitespace=False, normalize_separators=False)
            if norm in seen_p:
                continue
            seen_p.add(norm)
            if norm.startswith(f"{bc.SESSION_REVIEWS_REL_DIR}/") or norm.startswith(
                f"{bc.SESSION_OBSERVATIONS_REL_DIR}/"
            ):
                raise CheckpointError(
                    f"Portable session record '{norm}' is managed by Commit R and cannot be passed in Commit K --path"
                )
            allowed, why = bc.evaluate_checkpoint_path(root_real, norm, config, inv.areas)
            if not allowed:
                raise CheckpointError(f"Unauthorized checkpoint path '{norm}': {why}")
            normalized_paths.append(norm)

        target_snapshots: list[TargetSnapshot] = []
        use_index_mode = os.name == "nt" and bool(normalized_paths) and not _git_config_bool(
            root_real, "core.filemode", default=True
        )
        windows_placeholders = os.name == "nt" and bool(normalized_paths) and not _git_config_bool(
            root_real, "core.symlinks", default=True
        )
        for norm in normalized_paths:
            snap = _snapshot_worktree_target(root_real, norm)
            head_ent = head_tree_map.get(norm)
            idx_ent = real_index_entries.get(norm)
            if idx_ent is not None and snap.mode == "100644":
                if use_index_mode and idx_ent[0] == "100755":
                    snap = replace(snap, mode="100755")
                elif windows_placeholders and idx_ent[0] == "120000":
                    raise CheckpointError(f"Refused to checkpoint a Git symlink placeholder as a regular file: {norm}")

            # Ambiguous / overlapping edit detection:
            # If path is already staged with a change vs HEAD AND worktree differs from staged index -> REFUSE!
            idx_pair = (idx_ent[0], idx_ent[1]) if idx_ent is not None else None
            if idx_pair != head_ent:
                if snap.exists and snap.content_bytes is not None:
                    wt_blob = _git_hash_object_bytes(
                        root_real,
                        snap.content_bytes,
                        write=False,
                        rel_path=(norm if snap.mode != "120000" else None),
                    )
                    wt_pair = (snap.mode, wt_blob)
                else:
                    wt_pair = None
                if wt_pair != idx_pair:
                    raise CheckpointError(
                        f"Ambiguous overlapping staged + unstaged edits on targeted path '{norm}'; "
                        "resolve staged vs worktree state before checkpointing"
                    )
            target_snapshots.append(snap)

        # Decision 3: Reject arbitrary or manually modified `dashboard/index.html` passed via `--path`.
        verified_manual_dash_bytes: bytes | None = None
        if bc.DASHBOARD_REL_PATH in normalized_paths:
            if len(normalized_paths) > 1:
                raise CheckpointError(
                    f"Do not combine {bc.DASHBOARD_REL_PATH} with knowledge paths in Commit K; "
                    "conditional Commit D commits verified deterministic dashboard output after Commit K/R."
                )
            if head_oid is None:
                raise CheckpointError(
                    f"Cannot commit {bc.DASHBOARD_REL_PATH} before an initial commit exists in HEAD"
                )
            dash_snap = target_snapshots[0]
            if not dash_snap.exists or dash_snap.content_bytes is None:
                raise CheckpointError(
                    f"Refused to commit deleted or unreadable {bc.DASHBOARD_REL_PATH} via manual checkpoint"
                )
            expected_dash_bytes, _ = _render_verified_dashboard_from_head(root_real, head_oid)
            if dash_snap.content_bytes != expected_dash_bytes:
                raise CheckpointError(
                    f"Refused to commit arbitrary or modified {bc.DASHBOARD_REL_PATH}; "
                    "dashboard snapshots must match verified deterministic committed-HEAD rendering."
                )
            verified_manual_dash_bytes = expected_dash_bytes
        ws_id, ws_errs = bc.load_workspace(root_real)
        if ws_errs:
            raise CheckpointError("Invalid state/workspace.json: " + "; ".join(ws_errs))

        # Parse explicit --review-boundary overrides.
        explicit_boundaries: dict[str, Any] = {}
        for spec in review_boundaries:
            sid, offset, sha = _parse_review_boundary_arg(spec)
            if sid in explicit_boundaries:
                raise CheckpointError(f"Duplicate --review-boundary specified for session '{sid}'")
            explicit_boundaries[sid] = sl.PrefixBoundary(byte_offset=offset, prefix_sha256=sha)

        requested_sids = sorted(set(review_sessions) | set(explicit_boundaries.keys()))
        if no_omp and requested_sids:
            raise CheckpointError("--no-omp cannot be combined with --review-session or --review-boundary")

        # Evaluate OMP session ledger (read-only).
        omp_tracking_status = "disabled_by_flag"
        frozen_sessions: list[dict[str, Any]] = []
        pending_observations: list[dict[str, Any]] = []
        ledger_warnings: list[str] = []

        if not no_omp:
            ledger_rep = sl.evaluate_ledger_status(root_real, omp_sessions_dir=omp_sessions_dir, env=env)
            if ledger_rep["workspace_conflicts"]:
                raise CheckpointError(
                    "Workspace identity conflicts detected: " + "; ".join(ledger_rep["workspace_conflicts"])
                )
            disc_info = ledger_rep["discovery"]
            ledger_warnings.extend(disc_info.get("warnings", []))
            store_st = disc_info["store_status"]
            if store_st in (
                "store_unavailable",
                "permission_denied",
                "unsafe_symlink_store",
                "unsupported_custom_store",
                "invalid_store",
            ):
                omp_tracking_status = f"unavailable:{store_st}"
                if requested_sids:
                    raise CheckpointError(
                        f"Cannot acknowledge requested OMP session(s): OMP store status is '{store_st}'"
                    )
            elif not disc_info["discovery_complete"]:
                omp_tracking_status = "incomplete_discovery"
                if requested_sids:
                    raise CheckpointError(
                        "Cannot acknowledge OMP sessions while session discovery is incomplete "
                        "(cannot rule out duplicate native session IDs or unreadable candidate buckets)"
                    )
            else:
                omp_tracking_status = disc_info["status"]
                disc = sl.discover_omp_sessions(root_real, omp_sessions_dir=omp_sessions_dir, env=env)
                by_sid = {s["session_id"]: s for s in ledger_rep["sessions"]}

                for sid in requested_sids:
                    if sid in disc.duplicate_session_ids:
                        raise CheckpointError(f"Duplicate native session ID '{sid}'; refusing acknowledgement")
                    insp = disc.sessions.get(sid)
                    if insp is None:
                        raise CheckpointError(f"Requested session '{sid}' not found in verified local OMP store")

                    sr = by_sid.get(sid)
                    if sr and sr["status"] == "conflicting_review_evidence":
                        if not (sr["receipt_tips"] and set(sr["source_compatible_tips"]) == set(sr["receipt_tips"])):
                            raise CheckpointError(
                                f"Session '{sid}' has unresolved conflicting review evidence; source verification failed"
                            )

                    if sid in explicit_boundaries:
                        target_bnd = explicit_boundaries[sid]
                        ok_b, b_reason, _ = sl.verify_transcript_boundary(
                            insp.path,
                            root_real=root_real,
                            expected_session_id=sid,
                            boundary=target_bnd,
                        )
                        if not ok_b:
                            raise CheckpointError(
                                f"Explicit frozen boundary failed verification for session '{sid}': {b_reason}"
                            )
                    else:
                        if insp.trusted_offset <= 0:
                            raise CheckpointError(
                                f"Session '{sid}' has no trustworthy contiguous prefix to acknowledge "
                                f"({'; '.join(insp.trust_limit_reasons)})"
                            )
                        target_bnd = sl.PrefixBoundary(
                            byte_offset=insp.trusted_offset,
                            prefix_sha256=insp.trusted_sha256,
                        )

                    # Determine predecessor linkage & outcome.
                    eff_tip = sr["effective_tip_receipt"] if sr else None
                    eff_bnd = sr["effective_boundary"] if sr else None
                    reconciled_shas: list[str] = []
                    requires_correction = False

                    if sr and sr["status"] == "conflicting_review_evidence":
                        tips = list(sr["receipt_tips"])
                        tip_blobs, _ = sl._read_git_tree_json_records(root_real, bc.SESSION_REVIEWS_REL_DIR)
                        parsed_tips: list[Any] = []
                        for t_sha in tips:
                            t_rel = f"{bc.SESSION_REVIEWS_REL_DIR}/{t_sha}.json"
                            t_rec, _ = sl._parse_receipt_model(tip_blobs[t_rel], t_rel, "committed", ws_id)
                            assert t_rec is not None
                            parsed_tips.append(t_rec)
                        max_tip_offset = max(t.reviewed_boundary.byte_offset for t in parsed_tips)
                        if target_bnd.byte_offset < max_tip_offset:
                            raise CheckpointError(
                                f"Reconciliation boundary ({target_bnd.byte_offset} B) for session '{sid}' "
                                f"is shorter than competing tip coverage ({max_tip_offset} B); "
                                "reconciliation must cover every superseded tip"
                            )
                        parsed_tips.sort(key=lambda t: (-t.reviewed_boundary.byte_offset, t.digest))
                        eff_tip = parsed_tips[0].digest
                        eff_bnd = parsed_tips[0].reviewed_boundary.to_dict()
                        reconciled_shas = sorted(t.digest for t in parsed_tips[1:])
                    elif eff_bnd is not None and sr and sr["prefix_verified"] is False:
                        requires_correction = True
                    elif (
                        eff_bnd is not None
                        and not reconciled_shas
                        and target_bnd.byte_offset <= int(eff_bnd["byte_offset"])
                    ):
                        if (
                            target_bnd.byte_offset == int(eff_bnd["byte_offset"])
                            and target_bnd.prefix_sha256 == str(eff_bnd["prefix_sha256"])
                        ):
                            # Already acknowledged through this exact boundary.
                            continue
                        requires_correction = True

                    outcome = (
                        "correction_rereview"
                        if requires_correction
                        else ("no_new_knowledge" if no_new_knowledge else "persisted")
                    )

                    frozen_sessions.append(
                        {
                            "source_namespace": sl.SOURCE_NAMESPACE_OMP,
                            "session_id": sid,
                            "previous_receipt_sha256": eff_tip,
                            "previous_boundary": eff_bnd,
                            "reconciled_receipt_sha256s": reconciled_shas,
                            "reviewed_boundary": target_bnd.to_dict(),
                            "review_outcome": outcome,
                        }
                    )

                # Prepare portable non-acknowledging pending observations for unreviewed local sessions.
                if record_observations:
                    ack_by_sid = {fs["session_id"]: int(fs["reviewed_boundary"]["byte_offset"]) for fs in frozen_sessions}
                    for sid, insp in sorted(disc.sessions.items()):
                        if insp.trusted_offset <= 0:
                            continue
                        sr = by_sid.get(sid)
                        # If being acknowledged up to trusted_offset right now, no observation needed.
                        if ack_by_sid.get(sid) == insp.trusted_offset:
                            continue
                        # If already reviewed up to trusted_offset with verified prefix and no conflict, no observation needed.
                        if (
                            sr is not None
                            and sr["status"] == "reviewed_verified"
                            and sr["effective_boundary"] is not None
                            and int(sr["effective_boundary"]["byte_offset"]) == insp.trusted_offset
                        ):
                            continue
                        # Record observation at trusted_offset if session has unreviewed trusted bytes.
                        if sr is None or sr["needs_review"] or (ack_by_sid.get(sid, 0) < insp.trusted_offset):
                            pending_observations.append(
                                {
                                    "source_namespace": sl.SOURCE_NAMESPACE_OMP,
                                    "session_id": sid,
                                    "observed_boundary": {
                                        "byte_offset": insp.trusted_offset,
                                        "prefix_sha256": insp.trusted_sha256,
                                    },
                                }
                            )

        # Lazily create workspace.json ONLY if not dry-run and we have durable work to persist.
        has_work = bool(target_snapshots or frozen_sessions or pending_observations)
        if not has_work:
            return {
                "ok": True,
                "status": "nothing_to_checkpoint",
                "commit_k": None,
                "commit_r": None,
                "omp_tracking_status": omp_tracking_status,
                "warnings": ledger_warnings,
                "dashboard_status": _inspect_dashboard_status(root_real),
                "remote_operations": 0,
            }

        # Never silently regenerate a tracked workspace identity that was deleted from the working tree!
        if ws_id is None and bc.WORKSPACE_REL_PATH in head_tree_map:
            raise CheckpointError(
                "Tracked state/workspace.json is missing from the working tree; "
                "restore it from Git rather than regenerating a conflicting workspace UUID"
            )

        ws_created = False
        published_any = False
        if ws_id is None and not dry_run:
            ws_id, ws_created = bc.ensure_workspace_identity(root_real)
            if ws_created:
                created_ws_tracker[0] = True

        def _cleanup_unpublished_workspace() -> None:
            if created_ws_tracker[0] and not published_any_tracker[0]:
                try:
                    ws_p = bc.resolve_safe_path(
                        root_real, bc.WORKSPACE_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False
                    )
                    ws_p.unlink(missing_ok=True)
                except (bc.PathSafetyError, OSError):
                    pass
        # (covers both lazy creation AND prior `session-ledger.py init-workspace`!).
        ws_needs_commit = False
        ws_snap_current: TargetSnapshot | None = None
        if ws_id is not None and not dry_run:
            ws_snap_current = _snapshot_worktree_target(root_real, bc.WORKSPACE_REL_PATH)
            if ws_snap_current.exists and ws_snap_current.content_bytes is not None:
                ws_blob_now = _git_hash_object_bytes(root_real, ws_snap_current.content_bytes, write=False)
                ws_needs_commit = head_tree_map.get(bc.WORKSPACE_REL_PATH) != (ws_snap_current.mode, ws_blob_now)
                if ws_needs_commit and bc.WORKSPACE_REL_PATH not in seen_p:
                    idx_ws = real_index_entries.get(bc.WORKSPACE_REL_PATH)
                    idx_ws_pair = (idx_ws[0], idx_ws[1]) if idx_ws is not None else None
                    if idx_ws_pair != head_tree_map.get(bc.WORKSPACE_REL_PATH) and idx_ws_pair != (
                        ws_snap_current.mode,
                        ws_blob_now,
                    ):
                        raise CheckpointError(
                            "Ambiguous overlapping staged + unstaged edits on state/workspace.json; resolve before checkpointing"
                        )

        k_snapshots = list(target_snapshots)
        ws_in_k = False
        if ws_needs_commit and target_snapshots and bc.WORKSPACE_REL_PATH not in seen_p and ws_snap_current is not None:
            k_snapshots.append(ws_snap_current)
            ws_in_k = True

        # Check whether Commit K actually changes the tree relative to HEAD!
        k_updates_dry: list[tuple[str, str | None, str | None]] = []
        target_records: list[dict[str, Any]] = []
        for snap in k_snapshots:
            snap_now = _snapshot_worktree_target(root_real, snap.rel_path)
            if (
                snap_now.exists != snap.exists
                or snap_now.mode != snap.mode
                or snap_now.content_sha256 != snap.content_sha256
            ):
                raise CheckpointError(
                    f"Concurrent modification detected on targeted path '{snap.rel_path}' before Commit K; aborting"
                )
            if snap.exists and snap.content_bytes is not None:
                is_dash_target = snap.rel_path == bc.DASHBOARD_REL_PATH
                blob_oid = _git_hash_object_bytes(
                    root_real,
                    snap.content_bytes,
                    write=not dry_run,
                    rel_path=(snap.rel_path if (snap.mode != "120000" and not is_dash_target) else None),
                    no_filters=is_dash_target,
                )
                if is_dash_target and not dry_run:
                    cat_d = bc.git_run(root_real, ["cat-file", "blob", blob_oid], read_only=True)
                    if cat_d.returncode != 0 or cat_d.stdout != verified_manual_dash_bytes:
                        raise CheckpointError(
                            f"Stored Git blob for {bc.DASHBOARD_REL_PATH} failed exact byte-for-byte verification"
                        )
                k_updates_dry.append((snap.rel_path, snap.mode, blob_oid))
                target_records.append(
                    {
                        "rel_path": snap.rel_path,
                        "exists": True,
                        "mode": snap.mode,
                        "blob_oid": blob_oid,
                    }
                )
            else:
                k_updates_dry.append((snap.rel_path, None, None))
                target_records.append(
                    {
                        "rel_path": snap.rel_path,
                        "exists": False,
                        "mode": None,
                        "blob_oid": None,
                    }
                )

        if dry_run:
            # Check blocking health read-only in dry-run without mutating any objects/refs.
            health_script = bc.resolve_safe_path(
                root_real, "_meta/brain-health.py", allow_symlink_leaf=False, allow_symlink_dirs=False
            )
            env_h = os.environ.copy()
            env_h["PYTHONDONTWRITEBYTECODE"] = "1"
            hproc = subprocess.run(
                [sys.executable, "-B", str(health_script), "--root", str(root_real), "--quick", "--json"],
                env=env_h,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            hrep = json.loads(hproc.stdout) if hproc.stdout.strip().startswith("{") else {"passed": False}
            if hproc.returncode != 0 or not hrep.get("passed"):
                raise CheckpointError("Blocking health audit failed during --dry-run")
            return {
                "ok": True,
                "status": "dry_run",
                "branch_ref": branch_ref,
                "expected_base_oid": head_oid,
                "workspace_id": ws_id,
                "planned_commit_k_paths": [s.rel_path for s in k_snapshots],
                "planned_review_sessions": [fs["session_id"] for fs in frozen_sessions],
                "planned_observations": [po["session_id"] for po in pending_observations],
                "omp_tracking_status": omp_tracking_status,
                "warnings": ledger_warnings,
                "dashboard_status": _inspect_dashboard_status(root_real),
                "remote_operations": 0,
            }

        # Build isolated index for Commit K and determine whether Commit K is needed.
        tx_id = str(uuid.uuid4())
        commit_k_needed = False
        tree_k: str | None = None
        final_k_msg: str | None = None

        if k_updates_dry:
            with tempfile.TemporaryDirectory(prefix=".sb-iso-k-") as td:
                iso_k = Path(td) / "index"
                tree_k = _build_isolated_index(root_real, head_oid, iso_k, k_updates_dry)
                if not has_head or tree_k != head_tree:
                    commit_k_needed = True
                    _run_blocking_health_check(root_real, iso_k)
                    _run_pre_commit_hook(root_real, iso_k)
                    wt_check = bc.git_run(
                        root_real, ["write-tree"], read_only=False, env_overrides={"GIT_INDEX_FILE": str(iso_k)}
                    )
                    if wt_check.returncode != 0 or wt_check.stdout.decode("utf-8", errors="replace").strip() != tree_k:
                        raise CheckpointError("pre-commit hook modified isolated Commit K index unexpectedly; aborting")
                    k_msg = (message or "docs(checkpoint): save verified workspace knowledge").strip()
                    if not k_msg:
                        raise CheckpointError("Commit K message must be non-empty")
                    final_k_msg = _run_message_hooks(root_real, k_msg, iso_k)

        # Ensure we never fabricate an empty Commit K or falsely treat empty diff as persistence!
        knowledge_commit_oid: str | None = None
        knowledge_was_created = False
        validated_k_tip: str | None = None

        if commit_k_needed:
            assert tree_k is not None and final_k_msg is not None
            # Re-verify targeted files on disk one last time right before Commit K creation!
            for snap in k_snapshots:
                snap_now = _snapshot_worktree_target(root_real, snap.rel_path)
                if (
                    snap_now.exists != snap.exists
                    or snap_now.mode != snap.mode
                    or snap_now.content_sha256 != snap.content_sha256
                ):
                    raise CheckpointError(
                        f"Concurrent modification detected on '{snap.rel_path}' right before Commit K publication"
                    )

            commit_k_oid = _create_commit_object(root_real, tree_k, head_oid, final_k_msg, gpg_sign=gpg_sign)

            if fault_injector is not None:
                fault_injector("before_k_publish")

            journal: dict[str, Any] = {
                "schema_version": JOURNAL_SCHEMA_VERSION,
                "tx_id": tx_id,
                "workspace_id": ws_id,
                "branch_ref": branch_ref,
                "expected_base_oid": head_oid,
                "object_format": obj_fmt,
                "gpg_sign": gpg_sign,
                "commit_k_oid": commit_k_oid,
                "knowledge_was_created": True,
                "target_records": target_records,
                "k_updates": [{"rel_path": u[0], "mode": u[1], "blob_oid": u[2]} for u in k_updates_dry],
                "real_index_sha256_before": real_index_sha_before,
                "frozen_sessions": frozen_sessions,
                "pending_observations": pending_observations,
                "workspace_needs_commit_in_r": bool(ws_needs_commit and not ws_in_k),
                "receipt_message": receipt_message,
                "stage": "publishing_k",
                "post_commit_k_hook_state": "not_started",
            }
            _write_journal(root_real, tx_id, journal)

            expected_old = head_oid if head_oid else _zero_oid(obj_fmt)
            ok_pub, pub_err = _publish_branch_cas(
                root_real,
                branch_ref,
                commit_k_oid,
                expected_old,
                "checkpoint: knowledge",
            )
            if not ok_pub:
                _remove_journal(root_real, tx_id)
                _cleanup_unpublished_workspace()
                raise CheckpointError(
                    f"Commit K publication rejected because branch '{branch_ref}' moved concurrently: {pub_err}"
                )

            published_any = True
            published_any_tracker[0] = True
            knowledge_commit_oid = commit_k_oid
            knowledge_was_created = True
            journal["k_published_confirmed"] = True
            _write_journal(root_real, tx_id, journal)
            if fault_injector is not None:
                fault_injector("after_k_publish_before_k_reconcile")

            def _record_k_lock(owner: dict[str, int] | None) -> None:
                if owner is None:
                    journal.pop("owned_index_lock", None)
                else:
                    journal["owned_index_lock"] = owner
                _write_journal(root_real, tx_id, journal)

            ok_rec, rec_msg, new_idx_sha, new_idx_entries = _reconcile_real_index_atomic(
                root_real,
                branch_ref=branch_ref,
                expected_published_oid=commit_k_oid,
                expected_index_sha256=real_index_sha_before,
                updates=k_updates_dry,
                expected_unrelated_entries=real_index_entries,
                lock_owner_callback=_record_k_lock,
            )
            if not ok_rec or new_idx_sha is None or new_idx_entries is None:
                journal["stage"] = "k_published_index_reconcile_pending"
                journal["last_error"] = rec_msg
                _write_journal(root_real, tx_id, journal)
                return {
                    "ok": False,
                    "status": "k_published_index_reconcile_pending",
                    "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG if frozen_sessions else f"Commit K published ({commit_k_oid}), index reconciliation pending",
                    "detail": rec_msg,
                    "commit_k": commit_k_oid,
                    "knowledge_commit": commit_k_oid,
                    "commit_r": None,
                    "recovery_required": True,
                    "omp_tracking_status": omp_tracking_status,
                    "warnings": ledger_warnings,
                    "dashboard_status": DASHBOARD_PENDING_MSG,
                    "remote_operations": 0,
                }

            real_index_sha_before = new_idx_sha
            real_index_entries = new_idx_entries
            journal["stage"] = "k_reconciled"
            journal["real_index_sha256_after_k"] = new_idx_sha
            _write_journal(root_real, tx_id, journal)

            # Track Commit K post-commit hook execution state separately before running it.
            journal["post_commit_k_hook_state"] = "started"
            _write_journal(root_real, tx_id, journal)
            post_k_warn = _run_post_commit_hook(root_real)
            journal["post_commit_k_hook_state"] = "completed"
            _write_journal(root_real, tx_id, journal)
            if post_k_warn:
                ledger_warnings.append(post_k_warn)
            if _current_head_symref(root_real) != branch_ref:
                _remove_journal(root_real, tx_id)
                return {
                    "ok": False,
                    "status": "k_published_post_hook_diverged",
                    "message": (
                        f"Active HEAD moved away from '{branch_ref}' after Commit K ({commit_k_oid}) post-commit hook; "
                        "cannot confirm knowledge persistence"
                    ),
                    "commit_k": commit_k_oid,
                    "knowledge_commit": commit_k_oid,
                    "commit_r": None,
                    "recovery_required": False,
                    "omp_tracking_status": omp_tracking_status,
                    "warnings": ledger_warnings,
                    "dashboard_status": DASHBOARD_PENDING_MSG,
                    "remote_operations": 0,
                }
            tip_after_k_p = bc.git_run(root_real, ["rev-parse", "--verify", "--quiet", branch_ref], read_only=True)
            tip_after_k = (
                tip_after_k_p.stdout.decode("utf-8", errors="replace").strip() if tip_after_k_p.returncode == 0 else None
            )
            k_still_reachable = False
            if tip_after_k:
                if tip_after_k == commit_k_oid:
                    k_still_reachable = True
                else:
                    anc_k = bc.git_run(root_real, ["merge-base", "--is-ancestor", commit_k_oid, tip_after_k], read_only=True)
                    k_still_reachable = anc_k.returncode == 0
            ok_targets_after_k, targets_after_k_msg = (
                _verify_commit_contains_targets(root_real, tip_after_k, target_records)
                if (k_still_reachable and tip_after_k)
                else (False, f"Commit K ({commit_k_oid}) is no longer reachable at {branch_ref} tip {tip_after_k}")
            )
            if not k_still_reachable or not ok_targets_after_k:
                _remove_journal(root_real, tx_id)
                return {
                    "ok": False,
                    "status": "k_published_post_hook_diverged",
                    "message": (
                        f"Post-commit hook modified '{branch_ref}' after Commit K ({commit_k_oid}): "
                        f"{targets_after_k_msg}"
                    ),
                    "commit_k": commit_k_oid,
                    "knowledge_commit": commit_k_oid,
                    "actual_branch_tip": tip_after_k,
                    "commit_r": None,
                    "recovery_required": False,
                    "omp_tracking_status": omp_tracking_status,
                    "warnings": ledger_warnings,
                    "dashboard_status": DASHBOARD_PENDING_MSG,
                    "remote_operations": 0,
                }

            validated_k_tip = tip_after_k
            if fault_injector is not None:
                fault_injector("after_k_reconcile_before_r")
        else:
            # No Commit K tree delta: reuse verified HEAD commit ONLY when appropriate!
            if not has_head or head_oid is None:
                raise CheckpointError("Cannot acknowledge sessions without an existing committed knowledge base in HEAD")
            if target_records:
                ok_reuse, reuse_msg = _verify_commit_contains_targets(root_real, head_oid, target_records)
                if not ok_reuse:
                    raise CheckpointError(f"Cannot reuse HEAD as knowledge commit: {reuse_msg}")
            elif not no_new_knowledge and frozen_sessions:
                raise CheckpointError(
                    "No knowledge file changes were staged for Commit K; pass --no-new-knowledge explicitly for a "
                    "genuine no-new-knowledge session review, or provide --path targets"
                )
            knowledge_commit_oid = head_oid
            journal = {
                "schema_version": JOURNAL_SCHEMA_VERSION,
                "tx_id": tx_id,
                "workspace_id": ws_id,
                "branch_ref": branch_ref,
                "expected_base_oid": head_oid,
                "object_format": obj_fmt,
                "gpg_sign": gpg_sign,
                "commit_k_oid": knowledge_commit_oid,
                "knowledge_was_created": False,
                "target_records": target_records,
                "k_updates": [],
                "real_index_sha256_before": real_index_sha_before,
                "frozen_sessions": frozen_sessions,
                "pending_observations": pending_observations,
                "workspace_needs_commit_in_r": bool(ws_needs_commit),
                "receipt_message": receipt_message,
                "stage": "k_reused",
            }
            if frozen_sessions or pending_observations or ws_needs_commit:
                _write_journal(root_real, tx_id, journal)

        # If no Commit R work exists, guard live K-only journal clearance with Git ref locks!
        if not frozen_sessions and not pending_observations and not (ws_needs_commit and not ws_in_k):
            if knowledge_was_created:
                k_cleared = False
                k_lk_detail = ""
                k_lk_tip: str | None = validated_k_tip
                with _locked_verified_branch_tip(root_real, branch_ref, validated_k_tip) as (lk_ok, lk_detail, lk_tip):
                    if lk_ok:
                        _remove_journal(root_real, tx_id)
                        k_cleared = True
                    else:
                        k_lk_detail = lk_detail
                        k_lk_tip = lk_tip
                if not k_cleared:
                    return {
                        "ok": False,
                        "status": "k_published_post_hook_diverged",
                        "message": (
                            f"Active HEAD moved concurrently from validated Commit K tip {validated_k_tip} "
                            f"({k_lk_detail}) before finalization; retaining journal"
                        ),
                        "commit_k": knowledge_commit_oid,
                        "knowledge_commit": knowledge_commit_oid,
                        "actual_branch_tip": k_lk_tip,
                        "commit_r": None,
                        "recovery_required": True,
                        "omp_tracking_status": omp_tracking_status,
                        "warnings": ledger_warnings,
                        "dashboard_status": DASHBOARD_PENDING_MSG,
                        "remote_operations": 0,
                    }
            else:
                _remove_journal(root_real, tx_id)
            dash_st, commit_d_oid, dash_info, dash_warn = _execute_conditional_commit_d(
                root_real, branch_ref=branch_ref, gpg_sign=gpg_sign, fault_injector=fault_injector
            )
            final_warnings = list(ledger_warnings) + ([dash_warn] if dash_warn else [])
            return {
                "ok": True,
                "status": "completed",
                "commit_k": knowledge_commit_oid if knowledge_was_created else None,
                "knowledge_commit": knowledge_commit_oid,
                "commit_r": None,
                "commit_d": commit_d_oid,
                "acknowledged_sessions": [],
                "recorded_receipts": [],
                "recorded_observations": [],
                "omp_tracking_status": omp_tracking_status,
                "warnings": final_warnings,
                "dashboard_status": dash_st,
                "dashboard": dash_info,
                "remote_operations": 0,
            }

        assert ws_id is not None and knowledge_commit_oid is not None
        res_r = _prepare_and_execute_commit_r(
            root=root_real,
            sl=sl,
            tx_id=tx_id,
            journal=journal,
            branch_ref=branch_ref,
            knowledge_commit_oid=knowledge_commit_oid,
            parent_commit_oid=knowledge_commit_oid,
            object_format=obj_fmt,
            gpg_sign=gpg_sign,
            workspace_id=ws_id,
            frozen_sessions=frozen_sessions,
            pending_observations=pending_observations,
            workspace_needs_commit_in_r=bool(ws_needs_commit and not ws_in_k),
            receipt_message=receipt_message,
            real_index_sha256=real_index_sha_before,
            real_index_entries=real_index_entries,
            omp_sessions_dir=omp_sessions_dir,
            env=env,
            fault_injector=fault_injector,
            knowledge_was_created=knowledge_was_created,
            on_r_published=lambda: published_any_tracker.__setitem__(0, True),
        )
        res_r["omp_tracking_status"] = omp_tracking_status
        if ledger_warnings:
            res_r["warnings"] = list(res_r.get("warnings", [])) + ledger_warnings
        if res_r.get("ok") and res_r.get("status") == "completed":
            dash_st, commit_d_oid, dash_info, dash_warn = _execute_conditional_commit_d(
                root_real, branch_ref=branch_ref, gpg_sign=gpg_sign, fault_injector=fault_injector
            )
            res_r["commit_d"] = commit_d_oid
            res_r["dashboard_status"] = dash_st
            res_r["dashboard"] = dash_info
            if dash_warn:
                res_r["warnings"] = list(res_r.get("warnings", [])) + [dash_warn]
        else:
            res_r.setdefault("commit_d", None)
        return res_r

    def _should_rollback_new_workspace() -> bool:
        if not created_ws_tracker[0] or published_any_tracker[0]:
            return False
        try:
            if _list_pending_journals(root_real):
                return False
        except (bc.BrainError, OSError):
            return False
        return True

    def _run_with_ws_rollback() -> dict[str, Any]:
        try:
            res = _execute_core()
        except BaseException:
            if _should_rollback_new_workspace():
                try:
                    ws_p = bc.resolve_safe_path(
                        root_real, bc.WORKSPACE_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False
                    )
                    ws_p.unlink(missing_ok=True)
                except (bc.PathSafetyError, OSError):
                    pass
            raise
        if (
            _should_rollback_new_workspace()
            and not res.get("commit_r")
            and not res.get("ok")
            and not res.get("recovery_required")
        ):
            try:
                ws_p = bc.resolve_safe_path(
                    root_real, bc.WORKSPACE_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False
                )
                ws_p.unlink(missing_ok=True)
            except (bc.PathSafetyError, OSError):
                pass
        return res

    if dry_run:
        return _run_with_ws_rollback()

    lock_path = bc.resolve_safe_path(
        root_real, bc.CHECKPOINT_LOCK_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False
    )
    with bc.FileLock(lock_path, timeout_seconds=lock_timeout):
        return _run_with_ws_rollback()
def _index_matches_updates(
    stage_map: Mapping[str, tuple[str, str, str]],
    updates: Sequence[tuple[str, str | None, str | None]],
) -> bool:
    for rel, mode, blob in updates:
        actual = stage_map.get(rel)
        if mode is None or blob is None:
            if actual is not None:
                return False
        else:
            if actual != (mode, blob, "0"):
                return False
    return True


def recover_checkpoint(
    root: Path,
    *,
    abandon_pending_ack: bool = False,
    omp_sessions_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    lock_timeout: float = 10.0,
) -> dict[str, Any]:
    """Idempotently recover any pending machine-local checkpoint transaction journal."""
    root_real = root.resolve(strict=True)
    sl = _load_session_ledger_module()
    lock_path = bc.resolve_safe_path(
        root_real, bc.CHECKPOINT_LOCK_REL_PATH, allow_symlink_leaf=False, allow_symlink_dirs=False
    )
    with bc.FileLock(lock_path, timeout_seconds=lock_timeout):
        _reject_inherited_git_env_overrides()
        journals = _list_pending_journals(root_real)
        if not journals:
            return {
                "ok": True,
                "status": "clean_no_pending_recovery",
                "recovered_transactions": [],
                "dashboard_status": DASHBOARD_PENDING_MSG,
                "remote_operations": 0,
            }

        # Clean up ONLY an abandoned `.git/index.lock` whose exact (dev, ino) was recorded by our own crashed journal!
        idx_lock_p = _git_path(root_real, "index.lock")
        if os.path.lexists(idx_lock_p):
            try:
                st_lk = os.lstat(idx_lock_p)
            except OSError:
                st_lk = None
            if st_lk is not None and not stat.S_ISLNK(st_lk.st_mode):
                for jp in journals:
                    try:
                        jd = json.loads(jp.read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError, ValueError):
                        continue
                    owned = jd.get("owned_index_lock")
                    if (
                        isinstance(owned, dict)
                        and owned.get("dev") == int(st_lk.st_dev)
                        and owned.get("ino") == int(st_lk.st_ino)
                    ):
                        idx_lock_p.unlink(missing_ok=True)
                        jd.pop("owned_index_lock", None)
                        bc.atomic_write_text(jp, bc.canonical_json_dumps(jd))
                        break

        repo_state = _check_git_repo_ready(root_real)
        recovered: list[dict[str, Any]] = []

        for jpath in journals:
            try:
                journal = json.loads(jpath.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise CheckpointError(f"Corrupt recovery journal {jpath.name}: {exc}") from exc

            tx_id = str(journal.get("tx_id") or jpath.stem)
            branch_ref = str(journal["branch_ref"])
            if branch_ref != repo_state["branch_ref"]:
                raise CheckpointError(
                    f"Recovery journal '{tx_id}' belongs to branch '{branch_ref}', "
                    f"but HEAD is on '{repo_state['branch_ref']}'"
                )

            head_oid = repo_state["head_oid"]
            commit_k_oid = journal.get("commit_k_oid")
            commit_r_oid = journal.get("commit_r_oid")
            ws_id = journal.get("workspace_id")
            obj_fmt = str(journal.get("object_format") or repo_state["object_format"])
            gpg_sign = bool(journal.get("gpg_sign", repo_state["gpg_sign"]))
            stage = str(journal.get("stage", ""))
            _, cur_idx_sha = _read_index_bytes_and_sha(root_real)
            cur_idx_map = _read_index_stage_map(root_real)

            # Dedicated recovery for published Commit D awaiting worktree/index reconciliation (never affects K/R!).
            if stage == "d_published_reconcile_pending":
                d_oid = str(journal.get("commit_d_oid") or "")
                d_rel = str(journal.get("dash_rel") or bc.DASHBOARD_REL_PATH)
                d_blob = str(journal.get("blob_oid") or "")
                prev_sha = journal.get("expected_prev_dash_sha256")
                d_reachable = False
                if d_oid and head_oid:
                    if head_oid == d_oid:
                        d_reachable = True
                    else:
                        anc_d = bc.git_run(root_real, ["merge-base", "--is-ancestor", d_oid, head_oid], read_only=True)
                        d_reachable = anc_d.returncode == 0
                if not d_reachable:
                    if abandon_pending_ack:
                        _remove_journal(root_real, tx_id)
                        recovered.append(
                            {"tx_id": tx_id, "action": "abandoned_displaced_commit_d", "commit_d": d_oid}
                        )
                        continue
                    return {
                        "ok": False,
                        "status": "recovery_blocked_commit_d_displaced",
                        "message": f"Published Commit D {d_oid[:12]} is not reachable from active HEAD; inspect branch or rerun with --abandon-pending-ack",
                        "commit_d": d_oid,
                        "recovery_required": True,
                        "remote_operations": 0,
                    }
                head_d_bytes, head_d_ent = _read_head_blob_bytes(root_real, head_oid, d_rel) if head_oid else (None, None)
                if head_d_ent != ("100644", d_blob) or head_d_bytes is None:
                    _remove_journal(root_real, tx_id)
                    recovered.append(
                        {"tx_id": tx_id, "action": "cleared_superseded_commit_d", "commit_d": d_oid}
                    )
                    continue
                allowed_wt: list[bytes | None] = [None, head_d_bytes]
                wt_exists_d, wt_cur_d = _read_worktree_regular_bytes_nofollow(root_real, d_rel)
                if wt_exists_d and wt_cur_d is not None and prev_sha and bc.sha256_bytes(wt_cur_d) == prev_sha:
                    allowed_wt.append(wt_cur_d)
                bc.atomic_write_within_root(root_real, d_rel, head_d_bytes, allowed_existing_bytes=tuple(allowed_wt))
                expected_unrelated_d = {k: v for k, v in cur_idx_map.items() if k != d_rel}
                rec_d_ok, rec_d_detail, _, _ = _reconcile_real_index_atomic(
                    root_real,
                    branch_ref=branch_ref,
                    expected_published_oid=head_oid,
                    expected_index_sha256=cur_idx_sha,
                    updates=[(d_rel, "100644", d_blob)],
                    expected_unrelated_entries=expected_unrelated_d,
                )
                if not rec_d_ok:
                    return {
                        "ok": False,
                        "status": "recovery_retry_commit_d_reconcile",
                        "message": f"Commit D ({d_oid[:12]}) index reconciliation could not acquire clean index: {rec_d_detail}",
                        "commit_d": d_oid,
                        "recovery_required": True,
                        "remote_operations": 0,
                    }
                _remove_journal(root_real, tx_id)
                recovered.append(
                    {"tx_id": tx_id, "action": "reconciled_published_commit_d", "commit_d": d_oid}
                )
                continue
            r_published = False
            if commit_r_oid and head_oid:
                if head_oid == commit_r_oid:
                    r_published = True
                else:
                    anc = bc.git_run(root_real, ["merge-base", "--is-ancestor", commit_r_oid, head_oid], read_only=True)
                    r_published = anc.returncode == 0

            if commit_r_oid and not r_published:
                r_was_previously_published = bool(
                    journal.get("r_published_confirmed")
                    or journal.get("post_commit_r_hook_state") in ("started", "completed")
                    or stage in ("publishing_r", "r_published_index_reconcile_pending")
                    or _oid_in_branch_reflog(root_real, branch_ref, commit_r_oid)
                )
                if r_was_previously_published:
                    if abandon_pending_ack:
                        _remove_journal(root_real, tx_id)
                        recovered.append(
                            {
                                "tx_id": tx_id,
                                "action": "abandoned_displaced_commit_r",
                                "commit_k": commit_k_oid if journal.get("knowledge_was_created") else None,
                                "commit_r": commit_r_oid,
                                "actual_branch_tip": head_oid,
                            }
                        )
                        continue
                    return {
                        "ok": False,
                        "status": "recovery_blocked_commit_r_superseded",
                        "message": (
                            f"Previously published Commit R ({commit_r_oid}) was rolled back or displaced from "
                            f"'{branch_ref}' ({head_oid}); refusing to silently republish receipts. "
                            "Re-run with --abandon-pending-ack to clear the stale journal, then re-review and checkpoint."
                        ),
                        "commit_k": commit_k_oid if journal.get("knowledge_was_created") else None,
                        "commit_r": commit_r_oid,
                        "actual_branch_tip": head_oid,
                        "receipts_committed_in_git": False,
                        "recovery_required": True,
                        "dashboard_status": DASHBOARD_PENDING_MSG,
                        "remote_operations": 0,
                    }

            if r_published and commit_r_oid:
                if not journal.get("r_published_confirmed"):
                    journal["r_published_confirmed"] = True
                    _write_journal(root_real, tx_id, journal)
                r_updates = [
                    (str(u["rel_path"]), u.get("mode"), u.get("blob_oid")) for u in journal.get("r_updates", [])
                ]
                r_tree = _read_tree_entry_map(root_real, commit_r_oid)
                head_tree = _read_tree_entry_map(root_real, head_oid) if head_oid else {}
                missing_or_altered: list[str] = []
                # Check `state/workspace.json`, ALL `r_updates`, AND ALL `r_expected_paths` (including reused observations)!
                rec_expected_paths: list[str] = [bc.WORKSPACE_REL_PATH]
                for rel_p in journal.get("r_expected_paths", []):
                    if isinstance(rel_p, str) and rel_p not in rec_expected_paths:
                        rec_expected_paths.append(rel_p)
                for rel_p, mode, blob in r_updates:
                    if mode and blob and rel_p not in rec_expected_paths:
                        rec_expected_paths.append(rel_p)
                for rel_p in rec_expected_paths:
                    r_ent = r_tree.get(rel_p)
                    if r_ent is None or head_tree.get(rel_p) != r_ent:
                        if rel_p not in missing_or_altered:
                            missing_or_altered.append(rel_p)
                # Also verify saved Commit K targets and active HEAD ledger integrity (including per-session receipts & prefix)!
                target_records_r = journal.get("target_records", [])
                if target_records_r and head_oid:
                    ok_tr_r, _ = _verify_commit_contains_targets(root_real, head_oid, target_records_r)
                    if not ok_tr_r:
                        missing_or_altered.append("<saved_knowledge_targets>")
                rec_ledger = sl.evaluate_ledger_status(root_real, omp_sessions_dir=omp_sessions_dir, env=env, ref="HEAD")
                if rec_ledger["workspace_conflicts"] or (ws_id and rec_ledger["workspace_id"] != ws_id):
                    if bc.WORKSPACE_REL_PATH not in missing_or_altered:
                        missing_or_altered.append(bc.WORKSPACE_REL_PATH)
                frozen_r = [
                    fs for fs in journal.get("frozen_sessions", []) if isinstance(fs, dict) and fs.get("session_id")
                ]
                if frozen_r and not bool(rec_ledger.get("discovery", {}).get("discovery_complete", False)):
                    missing_or_altered.append("<discovery_incomplete>")
                rec_by_sid = {s["session_id"]: s for s in rec_ledger["sessions"]}
                expected_rec_map = {
                    str(item["session_id"]): str(item["receipt_digest"])
                    for item in journal.get("r_expected_receipts", [])
                    if isinstance(item, dict) and item.get("session_id") and item.get("receipt_digest")
                }
                for fs in frozen_r:
                    fs_sid = str(fs["session_id"])
                    sr = rec_by_sid.get(fs_sid)
                    exp_dig = expected_rec_map.get(fs_sid)
                    fs_bnd = fs.get("reviewed_boundary")
                    sr_bnd = sr.get("effective_boundary") if sr else None
                    valid_bnd_match = (
                        isinstance(fs_bnd, dict)
                        and isinstance(sr_bnd, dict)
                        and isinstance(fs_bnd.get("byte_offset"), int)
                        and isinstance(fs_bnd.get("prefix_sha256"), str)
                        and sr_bnd.get("byte_offset") == fs_bnd.get("byte_offset")
                        and sr_bnd.get("prefix_sha256") == fs_bnd.get("prefix_sha256")
                        and sr_bnd.get("prefix_format_version") == fs_bnd.get("prefix_format_version")
                    )
                    if (
                        sr is None
                        or sr.get("effective_tip_receipt") is None
                        or (exp_dig is not None and sr.get("effective_tip_receipt") != exp_dig)
                        or not valid_bnd_match
                        or sr.get("prefix_verified") is not True
                    ):
                        missing_or_altered.append(f"session:{fs_sid}")
                if missing_or_altered:
                    if abandon_pending_ack:
                        # Reconcile any unchanged published entries in HEAD BEFORE clearing the journal so
                        # abandonment never leaves staged deletions behind!
                        still_at_head_r = [
                            (rp, m, b)
                            for rp, m, b in r_updates
                            if m and b and r_tree.get(rp) == (m, b) and head_tree.get(rp) == (m, b)
                        ]
                        for rel_p, mode, blob in still_at_head_r:
                            cat = bc.git_run(root_real, ["cat-file", "blob", blob], read_only=True)
                            if cat.returncode == 0:
                                _write_content_addressed_file(root_real, rel_p, cat.stdout)
                        if head_oid and still_at_head_r and not _index_matches_updates(cur_idx_map, still_at_head_r):
                            expected_sha_r = str(journal.get("real_index_sha256_before_r") or "")

                            def _record_ab_r_lock(owner: dict[str, int] | None) -> None:
                                if owner is None:
                                    journal.pop("owned_index_lock", None)
                                else:
                                    journal["owned_index_lock"] = owner
                                _write_journal(root_real, tx_id, journal)

                            ok_ab_rec, ab_rec_msg, _, _ = _reconcile_real_index_atomic(
                                root_real,
                                branch_ref=branch_ref,
                                expected_published_oid=head_oid,
                                expected_index_sha256=expected_sha_r,
                                updates=still_at_head_r,
                                expected_unrelated_entries=cur_idx_map,
                                lock_owner_callback=_record_ab_r_lock,
                            )
                            if not ok_ab_rec:
                                return {
                                    "ok": False,
                                    "status": "recovery_blocked_index_conflict",
                                    "message": (
                                        f"Commit R ({commit_r_oid}) has unchanged published entries at HEAD ({head_oid}), "
                                        f"and index reconciliation failed during abandonment: {ab_rec_msg}"
                                    ),
                                    "commit_r": commit_r_oid,
                                    "actual_branch_tip": head_oid,
                                    "recovery_required": True,
                                    "dashboard_status": DASHBOARD_PENDING_MSG,
                                    "remote_operations": 0,
                                }
                        ab_r_warnings: list[str] = []
                        ab_r_hook_state = str(journal.get("post_commit_r_hook_state", "not_started"))
                        if ab_r_hook_state == "not_started":
                            _, ab_hk_warns = _replay_missed_post_commit_hook(
                                root_real,
                                tx_id,
                                journal,
                                state_key="post_commit_r_hook_state",
                                branch_ref=branch_ref,
                                expected_oid=commit_r_oid,
                                label="Commit R",
                            )
                            ab_r_warnings.extend(ab_hk_warns)
                        elif ab_r_hook_state == "started":
                            ab_r_warnings.append(
                                f"Commit R ({commit_r_oid}) post-commit hook was interrupted before completion; outcome is unknown"
                            )
                        _remove_journal(root_real, tx_id)
                        ab_r_entry: dict[str, Any] = {
                            "tx_id": tx_id,
                            "action": "abandoned_superseded_commit_r",
                            "commit_k": commit_k_oid if journal.get("knowledge_was_created") else None,
                            "commit_r": commit_r_oid,
                            "actual_branch_tip": head_oid,
                            "superseded_paths": missing_or_altered,
                        }
                        if ab_r_warnings:
                            ab_r_entry["warnings"] = ab_r_warnings
                        recovered.append(ab_r_entry)
                        continue
                    return {
                        "ok": False,
                        "status": "recovery_blocked_commit_r_superseded",
                        "message": (
                            f"Commit R ({commit_r_oid}) is an ancestor of HEAD ({head_oid}), but descendant commit(s) "
                            f"removed or altered portable/knowledge record(s) {missing_or_altered}; sessions are NOT acknowledged. "
                            "Re-run with --abandon-pending-ack to clear the stale journal, then re-review and checkpoint."
                        ),
                        "commit_r": commit_r_oid,
                        "actual_branch_tip": head_oid,
                        "receipts_committed_in_git": False,
                        "recovery_required": True,
                        "dashboard_status": DASHBOARD_PENDING_MSG,
                        "remote_operations": 0,
                    }

                for rel_p, mode, blob in r_updates:
                    if mode and blob and r_tree.get(rel_p) == (mode, blob) and head_tree.get(rel_p) == (mode, blob):
                        cat = bc.git_run(root_real, ["cat-file", "blob", blob], read_only=True)
                        if cat.returncode == 0:
                            _write_content_addressed_file(root_real, rel_p, cat.stdout)

                if head_oid and not _index_matches_updates(cur_idx_map, r_updates):
                    expected_sha_r = str(journal.get("real_index_sha256_before_r") or "")

                    def _record_rec_r_lock(owner: dict[str, int] | None) -> None:
                        if owner is None:
                            journal.pop("owned_index_lock", None)
                        else:
                            journal["owned_index_lock"] = owner
                        _write_journal(root_real, tx_id, journal)

                    ok_rec, rec_msg, _, _ = _reconcile_real_index_atomic(
                        root_real,
                        branch_ref=branch_ref,
                        expected_published_oid=head_oid,
                        expected_index_sha256=expected_sha_r,
                        updates=r_updates,
                        expected_unrelated_entries=cur_idx_map,
                        lock_owner_callback=_record_rec_r_lock,
                    )
                    if not ok_rec:
                        return {
                            "ok": False,
                            "status": "recovery_blocked_index_conflict",
                            "message": f"Commit R ({commit_r_oid}) is already committed, but index recovery is blocked: {rec_msg}",
                            "commit_r": commit_r_oid,
                            "recovery_required": True,
                            "dashboard_status": DASHBOARD_PENDING_MSG,
                            "remote_operations": 0,
                        }

                rec_r_warnings: list[str] = []
                r_hook_state = str(journal.get("post_commit_r_hook_state", "not_started"))
                r_hook_ran = False
                if r_hook_state == "not_started":
                    r_hook_ran, r_hk_warns = _replay_missed_post_commit_hook(
                        root_real,
                        tx_id,
                        journal,
                        state_key="post_commit_r_hook_state",
                        branch_ref=branch_ref,
                        expected_oid=commit_r_oid,
                        label="Commit R",
                    )
                    rec_r_warnings.extend(r_hk_warns)
                if r_hook_ran:
                    # Revalidate HEAD & portable records after running the missed Commit R post-commit hook!
                    if _current_head_symref(root_real) != branch_ref:
                        _remove_journal(root_real, tx_id)
                        r_div_err: dict[str, Any] = {
                            "ok": False,
                            "status": "r_published_verification_mismatch",
                            "message": (
                                f"Active HEAD moved away from '{branch_ref}' after recovered Commit R ({commit_r_oid}) "
                                "post-commit hook; cannot confirm session acknowledgement"
                            ),
                            "commit_r": commit_r_oid,
                            "recovery_required": False,
                            "dashboard_status": DASHBOARD_PENDING_MSG,
                            "remote_operations": 0,
                        }
                        if rec_r_warnings:
                            r_div_err["warnings"] = list(rec_r_warnings)
                        return r_div_err
                    post_tip_p = bc.git_run(root_real, ["rev-parse", "--verify", "--quiet", branch_ref], read_only=True)
                    post_tip = (
                        post_tip_p.stdout.decode("utf-8", errors="replace").strip() if post_tip_p.returncode == 0 else None
                    )
                    r_still_ok = bool(
                        post_tip
                        and (
                            post_tip == commit_r_oid
                            or bc.git_run(root_real, ["merge-base", "--is-ancestor", commit_r_oid, post_tip], read_only=True).returncode == 0
                        )
                    )
                    post_head_tree = _read_tree_entry_map(root_real, post_tip) if post_tip else {}
                    post_hook_bad: list[str] = []
                    if not r_still_ok:
                        post_hook_bad.append(f"commit_r_unreachable:{commit_r_oid}")
                    for rel_p in rec_expected_paths:
                        r_ent = r_tree.get(rel_p)
                        if r_ent is None or post_head_tree.get(rel_p) != r_ent:
                            post_hook_bad.append(rel_p)
                    if target_records_r and post_tip:
                        ok_tr_post, _ = _verify_commit_contains_targets(root_real, post_tip, target_records_r)
                        if not ok_tr_post:
                            post_hook_bad.append("<saved_knowledge_targets>")
                    post_rec_ledger = sl.evaluate_ledger_status(root_real, omp_sessions_dir=omp_sessions_dir, env=env, ref="HEAD")
                    if post_rec_ledger["workspace_conflicts"] or (ws_id and post_rec_ledger["workspace_id"] != ws_id):
                        post_hook_bad.append(bc.WORKSPACE_REL_PATH)
                    if frozen_r and not bool(post_rec_ledger.get("discovery", {}).get("discovery_complete", False)):
                        post_hook_bad.append("<discovery_incomplete>")
                    post_by_sid = {s["session_id"]: s for s in post_rec_ledger["sessions"]}
                    for fs in frozen_r:
                        fs_sid = str(fs["session_id"])
                        sr = post_by_sid.get(fs_sid)
                        exp_dig = expected_rec_map.get(fs_sid)
                        fs_bnd = fs.get("reviewed_boundary")
                        sr_bnd = sr.get("effective_boundary") if sr else None
                        valid_post_bnd = (
                            isinstance(fs_bnd, dict)
                            and isinstance(sr_bnd, dict)
                            and isinstance(fs_bnd.get("byte_offset"), int)
                            and isinstance(fs_bnd.get("prefix_sha256"), str)
                            and sr_bnd.get("byte_offset") == fs_bnd.get("byte_offset")
                            and sr_bnd.get("prefix_sha256") == fs_bnd.get("prefix_sha256")
                            and sr_bnd.get("prefix_format_version") == fs_bnd.get("prefix_format_version")
                        )
                        if (
                            sr is None
                            or sr.get("effective_tip_receipt") is None
                            or (exp_dig is not None and sr.get("effective_tip_receipt") != exp_dig)
                            or not valid_post_bnd
                            or sr.get("prefix_verified") is not True
                        ):
                            post_hook_bad.append(f"session:{fs_sid}")
                    if post_hook_bad:
                        _remove_journal(root_real, tx_id)
                        r_post_err: dict[str, Any] = {
                            "ok": False,
                            "status": "r_published_verification_mismatch",
                            "message": (
                                f"Recovered Commit R ({commit_r_oid}) post-commit hook invalidated state "
                                f"at active tip {post_tip}: {post_hook_bad}"
                            ),
                            "commit_r": commit_r_oid,
                            "actual_branch_tip": post_tip,
                            "commit_r_reachable_on_branch": r_still_ok,
                            "receipts_committed_in_git": False,
                            "recovery_required": False,
                            "dashboard_status": DASHBOARD_PENDING_MSG,
                            "remote_operations": 0,
                        }
                        if rec_r_warnings:
                            r_post_err["warnings"] = list(rec_r_warnings)
                        return r_post_err
                    if post_tip:
                        head_oid = post_tip
                elif r_hook_state == "started":
                    rec_r_warnings.append(
                        f"Commit R ({commit_r_oid}) post-commit hook was interrupted before completion; outcome is unknown"
                    )

                # Live-tip recheck immediately before clearing the published-R recovery journal!
                same_fin_sym, live_fin_tip = _live_branch_tip(root_real, branch_ref)
                if not same_fin_sym or not live_fin_tip:
                    fin_err: dict[str, Any] = {
                        "ok": False,
                        "status": "recovery_blocked_commit_r_superseded",
                        "message": f"Active HEAD moved away from '{branch_ref}' before published-R recovery completed",
                        "commit_r": commit_r_oid,
                        "actual_branch_tip": live_fin_tip,
                        "receipts_committed_in_git": False,
                        "recovery_required": True,
                        "dashboard_status": DASHBOARD_PENDING_MSG,
                        "remote_operations": 0,
                    }
                    if rec_r_warnings:
                        fin_err["warnings"] = list(rec_r_warnings)
                    return fin_err
                if live_fin_tip != head_oid:
                    fin_r_reach = (
                        live_fin_tip == commit_r_oid
                        or bc.git_run(root_real, ["merge-base", "--is-ancestor", commit_r_oid, live_fin_tip], read_only=True).returncode == 0
                    )
                    fin_tree = _read_tree_entry_map(root_real, live_fin_tip)
                    fin_bad = [rp for rp in rec_expected_paths if r_tree.get(rp) is None or fin_tree.get(rp) != r_tree.get(rp)]
                    if not fin_r_reach:
                        fin_bad.insert(0, f"commit_r_unreachable:{commit_r_oid}")
                    if target_records_r:
                        ok_fin_tr, _ = _verify_commit_contains_targets(root_real, live_fin_tip, target_records_r)
                        if not ok_fin_tr:
                            fin_bad.append("<saved_knowledge_targets>")
                    # Full ledger revalidation at the refreshed tip (catches competing receipts / workspace conflicts)!
                    fin_ledger = sl.evaluate_ledger_status(root_real, omp_sessions_dir=omp_sessions_dir, env=env, ref="HEAD")
                    if fin_ledger["workspace_conflicts"] or (ws_id and fin_ledger["workspace_id"] != ws_id):
                        if bc.WORKSPACE_REL_PATH not in fin_bad:
                            fin_bad.append(bc.WORKSPACE_REL_PATH)
                    if frozen_r and not bool(fin_ledger.get("discovery", {}).get("discovery_complete", False)):
                        fin_bad.append("<discovery_incomplete>")
                    fin_by_sid = {s["session_id"]: s for s in fin_ledger["sessions"]}
                    for fs in frozen_r:
                        fs_sid = str(fs["session_id"])
                        sr = fin_by_sid.get(fs_sid)
                        exp_dig = expected_rec_map.get(fs_sid)
                        fs_bnd = fs.get("reviewed_boundary")
                        sr_bnd = sr.get("effective_boundary") if sr else None
                        valid_fin_bnd = (
                            isinstance(fs_bnd, dict)
                            and isinstance(sr_bnd, dict)
                            and isinstance(fs_bnd.get("byte_offset"), int)
                            and isinstance(fs_bnd.get("prefix_sha256"), str)
                            and sr_bnd.get("byte_offset") == fs_bnd.get("byte_offset")
                            and sr_bnd.get("prefix_sha256") == fs_bnd.get("prefix_sha256")
                            and sr_bnd.get("prefix_format_version") == fs_bnd.get("prefix_format_version")
                        )
                        if (
                            sr is None
                            or sr.get("effective_tip_receipt") is None
                            or (exp_dig is not None and sr.get("effective_tip_receipt") != exp_dig)
                            or not valid_fin_bnd
                            or sr.get("prefix_verified") is not True
                        ):
                            fin_bad.append(f"session:{fs_sid}")
                    if fin_bad:
                        fin_err2: dict[str, Any] = {
                            "ok": False,
                            "status": "recovery_blocked_commit_r_superseded",
                            "message": (
                                f"Active HEAD advanced concurrently to {live_fin_tip} and invalidated "
                                f"Commit R ({commit_r_oid}) state: {fin_bad}"
                            ),
                            "commit_r": commit_r_oid,
                            "actual_branch_tip": live_fin_tip,
                            "receipts_committed_in_git": False,
                            "recovery_required": True,
                            "dashboard_status": DASHBOARD_PENDING_MSG,
                            "remote_operations": 0,
                        }
                        if rec_r_warnings:
                            fin_err2["warnings"] = list(rec_r_warnings)
                        return fin_err2

                if ws_id:
                    disc_pre = sl.discover_omp_sessions(root_real, omp_sessions_dir=omp_sessions_dir, env=env)
                    sids = {fs["session_id"] for fs in frozen_r}
                    insps = [disc_pre.sessions[s] for s in sorted(sids) if s in disc_pre.sessions]
                    if insps:
                        sl.update_session_bindings(root_real, ws_id, insps)

                # Fresh post-binding discovery, prefix verification, and Git-ref-locked journal clearance!
                ok_pre_rm, pre_rm_detail, live_pre_rm = _verify_final_post_bindings(
                    root_real,
                    sl,
                    branch_ref=branch_ref,
                    expected_tip=live_fin_tip,
                    frozen_sessions=frozen_r,
                    omp_sessions_dir=omp_sessions_dir,
                    env=env,
                )
                if ok_pre_rm:
                    with _locked_verified_branch_tip(root_real, branch_ref, live_fin_tip) as (lk_ok, lk_detail, lk_tip):
                        if lk_ok:
                            _remove_journal(root_real, tx_id)
                        else:
                            ok_pre_rm = False
                            pre_rm_detail = lk_detail
                            live_pre_rm = lk_tip
                if not ok_pre_rm:
                    stale_r_err: dict[str, Any] = {
                        "ok": False,
                        "status": "recovery_blocked_commit_r_superseded",
                        "message": (
                            f"Final pre-clearance verification failed for Commit R ({commit_r_oid}) "
                            f"({pre_rm_detail}); retaining journal for revalidation"
                        ),
                        "commit_r": commit_r_oid,
                        "actual_branch_tip": live_pre_rm,
                        "receipts_committed_in_git": False,
                        "recovery_required": True,
                        "dashboard_status": DASHBOARD_PENDING_MSG,
                        "remote_operations": 0,
                    }
                    if rec_r_warnings:
                        stale_r_err["warnings"] = list(rec_r_warnings)
                    return stale_r_err
                rec_entry: dict[str, Any] = {
                    "tx_id": tx_id,
                    "action": "completed_r_index_reconciliation",
                    "commit_k": commit_k_oid if journal.get("knowledge_was_created") else None,
                    "commit_r": commit_r_oid,
                }
                if rec_r_warnings:
                    rec_entry["warnings"] = rec_r_warnings
                recovered.append(rec_entry)
                continue
            k_published = False
            if commit_k_oid and head_oid:
                if head_oid == commit_k_oid:
                    k_published = True
                else:
                    anc = bc.git_run(root_real, ["merge-base", "--is-ancestor", commit_k_oid, head_oid], read_only=True)
                    k_published = anc.returncode == 0

            if not k_published:
                # If `commit_k_oid` was already created and `publishing_k` reached disk before a crash,
                # we cannot rule out publication + rollback when reflogs are disabled; retain journal unless
                # explicitly abandoned (or unless no commit_k_oid was ever created).
                k_was_or_may_have_been_published = bool(
                    commit_k_oid
                    or journal.get("k_published_confirmed")
                    or stage != "publishing_k"
                    or (head_oid != journal.get("expected_base_oid"))
                )
                if k_was_or_may_have_been_published:
                    if abandon_pending_ack:
                        _remove_journal(root_real, tx_id)
                        recovered.append(
                            {
                                "tx_id": tx_id,
                                "action": "abandoned_displaced_commit_k",
                                "commit_k": commit_k_oid if journal.get("knowledge_was_created") else None,
                                "commit_r": None,
                                "actual_branch_tip": head_oid,
                            }
                        )
                        continue
                    return {
                        "ok": False,
                        "status": "recovery_blocked_k_targets_superseded",
                        "message": (
                            f"Commit K ({commit_k_oid}) publication state is displaced or indeterminate relative to "
                            f"'{branch_ref}' ({head_oid}); retaining journal. Re-run with --abandon-pending-ack "
                            "to explicitly clear the stale journal."
                        ),
                        "commit_k": commit_k_oid if journal.get("knowledge_was_created") else None,
                        "actual_branch_tip": head_oid,
                        "commit_r": None,
                        "recovery_required": True,
                        "dashboard_status": DASHBOARD_PENDING_MSG,
                        "remote_operations": 0,
                    }
                _remove_journal(root_real, tx_id)
                recovered.append(
                    {
                        "tx_id": tx_id,
                        "action": "cleaned_unpublished_transaction",
                        "commit_k": None,
                        "commit_r": None,
                    }
                )
                continue

            # Persist confirmation immediately once recovery proves Commit K was published!
            if not journal.get("k_published_confirmed"):
                journal["k_published_confirmed"] = True
                _write_journal(root_real, tx_id, journal)
            assert commit_k_oid is not None and head_oid is not None
            ok_k, k_msg = _verify_commit_contains_targets(root_real, commit_k_oid, journal.get("target_records", []))
            if not ok_k:
                raise CheckpointError(f"Recovery revalidation failed for Commit K {commit_k_oid}: {k_msg}")

            k_updates = [(str(u["rel_path"]), u.get("mode"), u.get("blob_oid")) for u in journal.get("k_updates", [])]
            if k_updates and not _index_matches_updates(cur_idx_map, k_updates):
                head_tree_k = _read_tree_entry_map(root_real, head_oid)
                k_updates_at_head = all(
                    (head_tree_k.get(rp) is None if (m is None or b is None) else head_tree_k.get(rp) == (m, b))
                    for rp, m, b in k_updates
                )
                if not k_updates_at_head:
                    if not abandon_pending_ack:
                        return {
                            "ok": False,
                            "status": "recovery_blocked_k_targets_superseded",
                            "message": (
                                f"Commit K ({commit_k_oid}) is an ancestor of HEAD ({head_oid}), but descendant commit(s) "
                                "altered Commit K paths before index reconciliation; re-run with --abandon-pending-ack "
                                "to clear the stale journal."
                            ),
                            "commit_k": commit_k_oid,
                            "actual_branch_tip": head_oid,
                            "recovery_required": True,
                            "dashboard_status": DASHBOARD_PENDING_MSG,
                            "remote_operations": 0,
                        }
                else:
                    expected_sha_k = str(journal.get("real_index_sha256_before") or "")

                    def _record_rec_k_lock(owner: dict[str, int] | None) -> None:
                        if owner is None:
                            journal.pop("owned_index_lock", None)
                        else:
                            journal["owned_index_lock"] = owner
                        _write_journal(root_real, tx_id, journal)

                    ok_rec, rec_msg, new_sha, new_map = _reconcile_real_index_atomic(
                        root_real,
                        branch_ref=branch_ref,
                        expected_published_oid=head_oid,
                        expected_index_sha256=expected_sha_k,
                        updates=k_updates,
                        expected_unrelated_entries=cur_idx_map,
                        lock_owner_callback=_record_rec_k_lock,
                    )
                    if not ok_rec or new_sha is None or new_map is None:
                        return {
                            "ok": False,
                            "status": "recovery_blocked_index_conflict",
                            "message": f"Commit K ({commit_k_oid}) is committed, but index recovery is blocked: {rec_msg}",
                            "commit_k": commit_k_oid,
                            "recovery_required": True,
                            "dashboard_status": DASHBOARD_PENDING_MSG,
                            "remote_operations": 0,
                        }
                    cur_idx_sha = new_sha
                    cur_idx_map = new_map
                    journal["stage"] = "k_reconciled"
                    _write_journal(root_real, tx_id, journal)

            # Execute Commit K's post-commit hook during recovery if it never started before the crash!
            rec_k_warnings: list[str] = []
            if journal.get("knowledge_was_created"):
                k_hook_state = str(journal.get("post_commit_k_hook_state", "not_started"))
                k_hook_ran = False
                if k_hook_state == "not_started":
                    k_hook_ran, k_hk_warns = _replay_missed_post_commit_hook(
                        root_real,
                        tx_id,
                        journal,
                        state_key="post_commit_k_hook_state",
                        branch_ref=branch_ref,
                        expected_oid=commit_k_oid,
                        label="Commit K",
                    )
                    rec_k_warnings.extend(k_hk_warns)
                if k_hook_ran:
                    # Refresh branch tip and index state in case K's hook made a benign update or diverged.
                    if _current_head_symref(root_real) != branch_ref:
                        _remove_journal(root_real, tx_id)
                        k_div_err: dict[str, Any] = {
                            "ok": False,
                            "status": "k_published_post_hook_diverged",
                            "message": (
                                f"Active HEAD moved away from '{branch_ref}' after recovered Commit K ({commit_k_oid}) "
                                "post-commit hook; cannot confirm knowledge persistence"
                            ),
                            "commit_k": commit_k_oid,
                            "commit_r": None,
                            "recovery_required": False,
                            "dashboard_status": DASHBOARD_PENDING_MSG,
                            "remote_operations": 0,
                        }
                        if rec_k_warnings:
                            k_div_err["warnings"] = list(rec_k_warnings)
                        return k_div_err
                    tip_k_p = bc.git_run(root_real, ["rev-parse", "--verify", "--quiet", branch_ref], read_only=True)
                    head_oid = tip_k_p.stdout.decode("utf-8", errors="replace").strip() if tip_k_p.returncode == 0 else None
                    k_ok_after_hk = bool(
                        head_oid
                        and (
                            head_oid == commit_k_oid
                            or bc.git_run(root_real, ["merge-base", "--is-ancestor", commit_k_oid, head_oid], read_only=True).returncode == 0
                        )
                    )
                    ok_tgt_after_hk, msg_tgt_after_hk = (
                        _verify_commit_contains_targets(root_real, head_oid, journal.get("target_records", []))
                        if (k_ok_after_hk and head_oid)
                        else (False, f"Commit K ({commit_k_oid}) is no longer reachable at {branch_ref} tip {head_oid}")
                    )
                    if not k_ok_after_hk or not ok_tgt_after_hk:
                        _remove_journal(root_real, tx_id)
                        k_tgt_err: dict[str, Any] = {
                            "ok": False,
                            "status": "k_published_post_hook_diverged",
                            "message": (
                                f"Recovered Commit K ({commit_k_oid}) post-commit hook invalidated state: "
                                f"{msg_tgt_after_hk}"
                            ),
                            "commit_k": commit_k_oid,
                            "actual_branch_tip": head_oid,
                            "commit_r": None,
                            "recovery_required": False,
                            "dashboard_status": DASHBOARD_PENDING_MSG,
                            "remote_operations": 0,
                        }
                        if rec_k_warnings:
                            k_tgt_err["warnings"] = list(rec_k_warnings)
                        return k_tgt_err
                    _, cur_idx_sha = _read_index_bytes_and_sha(root_real)
                    cur_idx_map = _read_index_stage_map(root_real)
                elif k_hook_state == "started":
                    rec_k_warnings.append(
                        f"Commit K ({commit_k_oid}) post-commit hook was interrupted before completion; outcome is unknown"
                    )

            frozen_sessions = journal.get("frozen_sessions", [])
            pending_obs = journal.get("pending_observations", [])
            ws_in_r = bool(journal.get("workspace_needs_commit_in_r", False))

            if abandon_pending_ack:
                _remove_journal(root_real, tx_id)
                ab_entry: dict[str, Any] = {
                    "tx_id": tx_id,
                    "action": "abandoned_unpublished_commit_r",
                    "message": KNOWLEDGE_SAVED_ACK_PENDING_MSG,
                    "commit_k": commit_k_oid if journal.get("knowledge_was_created") else None,
                    "commit_r": None,
                }
                if rec_k_warnings:
                    ab_entry["warnings"] = rec_k_warnings
                recovered.append(ab_entry)
                continue

            if stage == "k_published_r_aborted_prefix_changed" or (not frozen_sessions and not pending_obs and not ws_in_r):
                # Always revalidate live branch symref, Commit K reachability, and saved targets BEFORE clearing journal!
                same_ko_sym, live_ko_tip = _live_branch_tip(root_real, branch_ref)
                ko_reachable = bool(
                    same_ko_sym
                    and live_ko_tip
                    and (
                        live_ko_tip == commit_k_oid
                        or bc.git_run(root_real, ["merge-base", "--is-ancestor", commit_k_oid, live_ko_tip], read_only=True).returncode == 0
                    )
                )
                target_records_k_only = journal.get("target_records", [])
                ok_k_only, k_only_msg = (
                    _verify_commit_contains_targets(root_real, live_ko_tip, target_records_k_only)
                    if (ko_reachable and live_ko_tip)
                    else (False, f"Commit K ({commit_k_oid}) is no longer reachable at live '{branch_ref}' tip {live_ko_tip}")
                )
                if not ko_reachable or not ok_k_only:
                    ko_err: dict[str, Any] = {
                        "ok": False,
                        "status": "recovery_blocked_k_targets_superseded",
                        "message": (
                            f"Commit K ({commit_k_oid}) validation failed at live HEAD ({live_ko_tip}): {k_only_msg}. "
                            "Re-run with --abandon-pending-ack to clear the stale journal."
                        ),
                        "commit_k": commit_k_oid if journal.get("knowledge_was_created") else None,
                        "actual_branch_tip": live_ko_tip,
                        "commit_r": None,
                        "recovery_required": True,
                        "dashboard_status": DASHBOARD_PENDING_MSG,
                        "remote_operations": 0,
                    }
                    if rec_k_warnings:
                        ko_err["warnings"] = list(rec_k_warnings)
                    return ko_err
                # Guard K-only journal clearance with Git HEAD + branch_ref locks!
                cleared_k = False
                lk_k_detail = ""
                lk_k_tip: str | None = live_ko_tip
                with _locked_verified_branch_tip(root_real, branch_ref, live_ko_tip) as (lk_ok, lk_detail, lk_tip):
                    if lk_ok:
                        _remove_journal(root_real, tx_id)
                        cleared_k = True
                    else:
                        lk_k_detail = lk_detail
                        lk_k_tip = lk_tip
                if not cleared_k:
                    stale_ko_err: dict[str, Any] = {
                        "ok": False,
                        "status": "recovery_blocked_k_targets_superseded",
                        "message": (
                            f"Active HEAD moved concurrently from validated tip {live_ko_tip} "
                            f"({lk_k_detail}) before K-only journal clearance; retaining journal"
                        ),
                        "commit_k": commit_k_oid if journal.get("knowledge_was_created") else None,
                        "actual_branch_tip": lk_k_tip,
                        "commit_r": None,
                        "recovery_required": True,
                        "dashboard_status": DASHBOARD_PENDING_MSG,
                        "remote_operations": 0,
                    }
                    if rec_k_warnings:
                        stale_ko_err["warnings"] = list(rec_k_warnings)
                    return stale_ko_err
                k_entry: dict[str, Any] = {
                    "tx_id": tx_id,
                    "action": "completed_k_reconciliation_only",
                    "commit_k": commit_k_oid if journal.get("knowledge_was_created") else None,
                    "commit_r": None,
                }
                if rec_k_warnings:
                    k_entry["warnings"] = rec_k_warnings
                recovered.append(k_entry)
                continue

            # Re-read live tip, require Commit K ancestry, and verify saved targets at the live recovery parent!
            same_rp_sym, live_rp_tip = _live_branch_tip(root_real, branch_ref)
            rp_k_reachable = bool(
                same_rp_sym
                and live_rp_tip
                and (
                    live_rp_tip == commit_k_oid
                    or bc.git_run(root_real, ["merge-base", "--is-ancestor", commit_k_oid, live_rp_tip], read_only=True).returncode == 0
                )
            )
            if not rp_k_reachable or not live_rp_tip:
                kp_anc_err: dict[str, Any] = {
                    "ok": False,
                    "status": "recovery_blocked_k_targets_superseded",
                    "message": (
                        f"Commit K ({commit_k_oid}) is no longer an ancestor of live '{branch_ref}' tip "
                        f"({live_rp_tip or 'another branch'}); refused to publish Commit R referencing unreachable "
                        "knowledge history. Re-run with --abandon-pending-ack to clear the stale journal."
                    ),
                    "commit_k": commit_k_oid if journal.get("knowledge_was_created") else None,
                    "actual_branch_tip": live_rp_tip,
                    "commit_r": None,
                    "recovery_required": True,
                    "dashboard_status": DASHBOARD_PENDING_MSG,
                    "remote_operations": 0,
                }
                if rec_k_warnings:
                    kp_anc_err["warnings"] = list(rec_k_warnings)
                return kp_anc_err
            head_oid = live_rp_tip
            target_records_k = journal.get("target_records", [])
            if head_oid != commit_k_oid and target_records_k:
                ok_parent_k, parent_k_msg = _verify_commit_contains_targets(root_real, head_oid, target_records_k)
                if not ok_parent_k:
                    kp_err: dict[str, Any] = {
                        "ok": False,
                        "status": "recovery_blocked_k_targets_superseded",
                        "message": (
                            f"Commit K ({commit_k_oid}) is an ancestor of HEAD ({head_oid}), but descendant commit(s) "
                            f"removed or altered saved target(s): {parent_k_msg}. "
                            "Refused to publish Commit R claiming those targets persisted; re-run with "
                            "--abandon-pending-ack to clear the stale journal and re-checkpoint."
                        ),
                        "commit_k": commit_k_oid if journal.get("knowledge_was_created") else None,
                        "actual_branch_tip": head_oid,
                        "commit_r": None,
                        "recovery_required": True,
                        "dashboard_status": DASHBOARD_PENDING_MSG,
                        "remote_operations": 0,
                    }
                    if rec_k_warnings:
                        kp_err["warnings"] = list(rec_k_warnings)
                    return kp_err

            assert ws_id is not None
            res_r = _prepare_and_execute_commit_r(
                root=root_real,
                sl=sl,
                tx_id=tx_id,
                journal=journal,
                branch_ref=branch_ref,
                knowledge_commit_oid=commit_k_oid,
                parent_commit_oid=head_oid,
                object_format=obj_fmt,
                gpg_sign=gpg_sign,
                workspace_id=ws_id,
                frozen_sessions=frozen_sessions,
                pending_observations=pending_obs,
                workspace_needs_commit_in_r=ws_in_r,
                receipt_message=str(journal.get("receipt_message") or "chore(checkpoint): record session review receipts"),
                real_index_sha256=cur_idx_sha,
                real_index_entries=cur_idx_map,
                omp_sessions_dir=omp_sessions_dir,
                env=env,
                fault_injector=None,
                knowledge_was_created=bool(journal.get("knowledge_was_created", False)),
            )
            if not res_r.get("ok"):
                # Retain retryable R failures (recovery_required=True) so caller can fix transient issues and retry --recover!
                if rec_k_warnings:
                    res_r["warnings"] = list(rec_k_warnings) + list(res_r.get("warnings", []))
                return res_r
            done_entry: dict[str, Any] = {
                "tx_id": tx_id,
                "action": "completed_commit_r_after_revalidation",
                "commit_k": res_r.get("commit_k"),
                "commit_r": res_r.get("commit_r"),
                "acknowledged_sessions": res_r.get("acknowledged_sessions", []),
            }
            merged_warns = list(rec_k_warnings) + list(res_r.get("warnings", []))
            if merged_warns:
                done_entry["warnings"] = merged_warns
            recovered.append(done_entry)

        rec_dash_st = _inspect_dashboard_status(root_real)
        rec_dash_token = rec_dash_st.split(" ", 1)[0]
        rec_dash_info: dict[str, Any] = {"status": rec_dash_st, "path": bc.DASHBOARD_REL_PATH, "committed": False}
        rec_out: dict[str, Any] = {
            "ok": True,
            "status": "recovered",
            "recovered_transactions": recovered,
            "commit_d": None,
            "dashboard_status": rec_dash_st,
            "dashboard": rec_dash_info,
            "remote_operations": 0,
        }
        if rec_dash_token in ("stale", "missing", "invalid_or_unverifiable"):
            rec_out["warnings"] = [
                f"Recovery finished without mutating {bc.DASHBOARD_REL_PATH} ({rec_dash_st}); "
                "run 'python3 _meta/brain-dashboard.py' or a normal checkpoint to refresh."
            ]
        return rec_out

def inspect_checkpoint_status(root: Path) -> dict[str, Any]:
    """Strictly read-only inspection of checkpoint readiness and pending local journals."""
    root_real = root.resolve(strict=True)
    journals: list[dict[str, Any]] = []
    for jp in _list_pending_journals(root_real):
        try:
            data = json.loads(jp.read_text(encoding="utf-8"))
            journals.append(
                {
                    "file": jp.name,
                    "tx_id": data.get("tx_id"),
                    "stage": data.get("stage"),
                    "branch_ref": data.get("branch_ref"),
                    "commit_k_oid": data.get("commit_k_oid"),
                    "commit_r_oid": data.get("commit_r_oid"),
                    "last_error": data.get("last_error"),
                }
            )
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            journals.append({"file": jp.name, "error": str(exc)})

    repo_ready = True
    repo_error: str | None = None
    repo_info: dict[str, Any] = {}
    try:
        st = _check_git_repo_ready(root_real)
        repo_info = {
            "branch_ref": st["branch_ref"],
            "has_head": st["has_head"],
            "head_oid": st["head_oid"],
            "object_format": st["object_format"],
            "is_shallow": st["is_shallow"],
            "gpg_sign": st["gpg_sign"],
        }
    except CheckpointError as exc:
        repo_ready = False
        repo_error = str(exc)

    return {
        "repo_ready": repo_ready,
        "repo_error": repo_error,
        "git": repo_info,
        "pending_journals": journals,
        "recovery_required": bool(journals),
        "dashboard_status": _inspect_dashboard_status(root_real),
        "remote_operations": 0,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="SecondBrain deterministic local-only Commit K / Commit R checkpoint engine"
    )
    parser.add_argument("--root", type=Path, default=None, help="Override workspace root directory")
    parser.add_argument(
        "--omp-sessions-dir",
        type=Path,
        default=None,
        help="Override verified OMP sessions directory (default: ~/.omp/agent/sessions)",
    )
    parser.add_argument("--path", action="append", default=[], help="Authorized repo-relative file path for Commit K (repeatable)")
    parser.add_argument("-m", "--message", default=None, help="Commit K Conventional Commit message")
    parser.add_argument(
        "--receipt-message",
        default="chore(checkpoint): record session review receipts",
        help="Commit R Conventional Commit message",
    )
    parser.add_argument(
        "--review-session",
        action="append",
        default=[],
        help="Full native OMP session ID reviewed and ready for acknowledgement (repeatable)",
    )
    parser.add_argument(
        "--review-boundary",
        action="append",
        default=[],
        help="Pre-captured frozen boundary '<session_id>:<byte_offset>:<sha256>' (repeatable)",
    )
    parser.add_argument(
        "--no-record-observations",
        action="store_true",
        help="Do not persist pending session observations in Commit R",
    )
    parser.add_argument(
        "--no-new-knowledge",
        action="store_true",
        help="Explicitly attest to a genuine no-new-knowledge session review against verified HEAD",
    )
    parser.add_argument("--no-omp", action="store_true", help="Run ordinary local checkpoint without OMP session tracking")
    parser.add_argument("--dry-run", action="store_true", help="Validate scope and integrity without mutating Git state")
    parser.add_argument("--recover", action="store_true", help="Recover any pending local checkpoint transaction journal")
    parser.add_argument(
        "--abandon-pending-ack",
        action="store_true",
        help="With --recover: safely clear an unpublished Commit R journal without modifying Git history",
    )
    parser.add_argument("--status", action="store_true", help="Read-only inspection of checkpoint readiness and recovery journals")
    parser.add_argument("--json", action="store_true", help="Emit deterministic JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = args.root.resolve() if args.root else bc.default_repo_root()

    try:
        if args.status:
            res = inspect_checkpoint_status(root)
            if args.json:
                print(json.dumps(res, indent=2, sort_keys=True))
            else:
                print(f"Checkpoint ready : {res['repo_ready']}" + (f" ({res['repo_error']})" if res["repo_error"] else ""))
                print(f"Pending journals : {len(res['pending_journals'])}")
                print(f"Dashboard        : {res['dashboard_status']}")
            return 0 if (res["repo_ready"] and not res["recovery_required"]) else 1

        if args.recover:
            res = recover_checkpoint(
                root,
                abandon_pending_ack=args.abandon_pending_ack,
                omp_sessions_dir=args.omp_sessions_dir,
            )
        else:
            res = run_checkpoint(
                root,
                paths=args.path,
                message=args.message,
                receipt_message=args.receipt_message,
                review_sessions=args.review_session,
                review_boundaries=args.review_boundary,
                record_observations=not args.no_record_observations,
                no_new_knowledge=args.no_new_knowledge,
                no_omp=args.no_omp,
                dry_run=args.dry_run,
                omp_sessions_dir=args.omp_sessions_dir,
            )
    except (bc.BrainError, OSError) as exc:
        err_obj = {"ok": False, "status": "error", "error": str(exc), "remote_operations": 0}
        if args.json:
            print(json.dumps(err_obj, indent=2, sort_keys=True))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        print(f"Checkpoint status : {res.get('status')}")
        if res.get("message"):
            print(f"Message           : {res['message']}")
        if res.get("commit_k"):
            print(f"Commit K          : {res['commit_k']}")
        if res.get("commit_r"):
            print(f"Commit R          : {res['commit_r']}")
        if res.get("commit_d"):
            print(f"Commit D          : {res['commit_d']}")
        if res.get("acknowledged_sessions"):
            print(f"Acknowledged      : {', '.join(res['acknowledged_sessions'])}")
        for w in res.get("warnings", []):
            print(f"Warning           : {w}")
        for tx in res.get("recovered_transactions", []):
            if isinstance(tx, dict):
                print(f"Recovered         : {tx.get('tx_id')} ({tx.get('action')})")
                for w in tx.get("warnings", []):
                    print(f"Warning           : {w}")
        print(f"Dashboard         : {res.get('dashboard_status', DASHBOARD_PENDING_MSG)}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
