#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 James Morris
"""Reference SQLite state controller, verification runner & audit-log CLI (`pm_ctl.py`).

Provides the single write path for PM state transitions:

- Ledgers are created exclusively (`init`) as owner-only files in a directory no
  other user can write, are refused if their schema objects differ from
  `templates/pm-schema.sql`, and are upgraded only by the explicit `migrate` command.
- Candidates are identified by full commit object IDs. `verify --require-git`
  runs `verification_cmd` in a fresh export of that commit, read with Git
  plumbing that runs no hooks, filters, or configured helpers.
- Every state change writes its audit record in the same SQLite transaction;
  records are then copied to the optional JSONL audit log.
- Lease-generation and expiry fencing guard `claim`/`fail`/`verify`/`merge`.

Note: Database triggers act as deterministic tripwires for cooperative agent
orchestration. They do not confine a process that can write the ledger file,
and `verification_cmd` runs with this process's privileges: run untrusted code
only inside an OS/VM sandbox.
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import datetime as dt
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import NoReturn

SCHEMA_VERSION = 2
APPLICATION_ID = 1347240780
DEFAULT_SCHEMA = Path(__file__).resolve().parent.parent / "templates" / "pm-schema.sql"
MAX_CREDITS = 1e15
MAX_TTL_SECONDS = 7 * 24 * 3600
OID_RE = re.compile(r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
BRANCH_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._/-]{0,199}\Z")
GIT_BOUND_MODES = ("EXECUTED_ISOLATED", "EXECUTED_IN_PLACE", "RECORD_ONLY", "LEGACY")


def die(message: str) -> NoReturn:
    raise SystemExit(message)


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_text(value: object) -> str:
    """Escape control and invisible characters so stored labels cannot rewrite the terminal."""
    out = []
    for ch in str(value):
        if ch.isprintable():
            out.append(ch)
        else:
            out.append(f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else f"\\u{ord(ch):04x}")
    return "".join(out)


# ---------------------------------------------------------------------------
# Argument types: every number is finite and in range, every identifier canonical.
# ---------------------------------------------------------------------------

def arg_credits(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from exc
    if not math.isfinite(value) or value < 0.0 or value > MAX_CREDITS:
        raise argparse.ArgumentTypeError(f"credits must be finite and between 0 and {MAX_CREDITS:g}: {text!r}")
    return value


def arg_ceiling(text: str) -> float:
    value = arg_credits(text)
    if value <= 0.0:
        raise argparse.ArgumentTypeError("ceiling must be greater than 0")
    return value


def arg_count(text: str) -> int:
    try:
        value = int(text, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a whole number: {text!r}") from exc
    if value < 0 or value > 2**31 - 1:
        raise argparse.ArgumentTypeError(f"must be between 0 and {2**31 - 1}: {text!r}")
    return value


def arg_positive(text: str) -> int:
    value = arg_count(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def arg_ttl(text: str) -> int:
    value = arg_positive(text)
    if value > MAX_TTL_SECONDS:
        raise argparse.ArgumentTypeError(f"ttl must be at most {MAX_TTL_SECONDS} seconds")
    return value


def arg_sha(text: str) -> str:
    if not OID_RE.match(text):
        raise argparse.ArgumentTypeError(
            "must be a full lowercase commit object ID (40 or 64 hex digits); branch names, tags, "
            "abbreviations, and revision expressions are not accepted"
        )
    return text


def arg_identity(text: str) -> str:
    """Canonical model or family label: trimmed, case-folded, printable, no inner whitespace."""
    value = text.strip().casefold()
    if not value or any(ch.isspace() or not ch.isprintable() for ch in value):
        raise argparse.ArgumentTypeError(f"model and family labels must be printable with no whitespace: {text!r}")
    if value != value.lower().strip():
        raise argparse.ArgumentTypeError(f"label does not have a stable lower-case form: {text!r}")
    return value


def arg_branch(text: str) -> str:
    if not BRANCH_RE.match(text) or ".." in text or text.endswith(("/", ".", ".lock")) or "//" in text:
        raise argparse.ArgumentTypeError(f"not a plain branch name: {text!r}")
    return text


def arg_text(text: str) -> str:
    if not text.strip():
        raise argparse.ArgumentTypeError("must not be empty")
    return text


# ---------------------------------------------------------------------------
# Ledger file safety and exact schema validation.
# ---------------------------------------------------------------------------

def check_private_dir(path: Path, what: str) -> None:
    try:
        st = os.stat(path)
    except OSError as exc:
        die(f"{what} directory {path} is not accessible: {exc.strerror}")
    if not stat.S_ISDIR(st.st_mode):
        die(f"{what} parent {path} is not a directory")
    if st.st_uid != os.geteuid():
        die(f"{what} directory {path} is not owned by you; keep PM state in a directory you own")
    if st.st_mode & 0o022:
        die(
            f"{what} directory {path} is writable by group or others (mode {stat.S_IMODE(st.st_mode):04o}); "
            "keep PM state in a private directory (chmod go-w), never a shared location such as /tmp"
        )


def check_private_file(path: Path, what: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        die(f"{what} {path} does not exist")
    except OSError as exc:
        die(f"{what} {path} is not accessible: {exc.strerror}")
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        die(f"{what} {path} must be a regular file, not a symlink or special file")
    if st.st_uid != os.geteuid():
        die(f"{what} {path} is not owned by you; refusing to use it")
    if st.st_mode & 0o077:
        die(
            f"{what} {path} is accessible to group or others (mode {stat.S_IMODE(st.st_mode):04o}); "
            f"run: chmod 600 {path}"
        )
    check_private_dir(path.parent, what)


def create_private_file(path: Path, what: str) -> None:
    """Create `path` exclusively with mode 0600 in a private directory; never follow a symlink."""
    parent = path.parent
    missing = [p for p in [parent, *parent.parents] if not p.exists()]
    for directory in reversed(missing):
        os.mkdir(directory, 0o700)
    check_private_dir(parent, what)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except FileExistsError:
        die(f"{what} {path} already exists; refusing to reuse it (use `migrate` to upgrade an old ledger)")
    os.fchmod(fd, 0o600)
    os.close(fd)


def schema_objects(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    rows = conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {(r[0], r[1]): f"{r[2]}\n{r[3] or ''}" for r in rows}


_EXPECTED_CACHE: dict[Path, dict[tuple[str, str], str]] = {}


def expected_objects(schema_path: Path) -> dict[tuple[str, str], str]:
    key = schema_path.resolve()
    if key not in _EXPECTED_CACHE:
        try:
            script = key.read_text(encoding="utf-8")
        except OSError as exc:
            die(f"Cannot read schema {schema_path}: {exc.strerror} (pass --schema)")
        mem = sqlite3.connect(":memory:")
        try:
            mem.executescript(script)
            if mem.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                die(f"Schema {schema_path} is not version {SCHEMA_VERSION}; controller and schema do not match")
            _EXPECTED_CACHE[key] = schema_objects(mem)
        finally:
            mem.close()
    return _EXPECTED_CACHE[key]


def validate_schema(conn: sqlite3.Connection, schema_path: Path, db_path: Path) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    app_id = conn.execute("PRAGMA application_id").fetchone()[0]
    if version != SCHEMA_VERSION or app_id != APPLICATION_ID:
        die(
            f"Ledger {db_path} is not a version-{SCHEMA_VERSION} PM ledger (user_version={version}). "
            f"Upgrade it with: pm_ctl.py --db <new-path> migrate --from {db_path}"
        )
    actual = schema_objects(conn)
    expected = expected_objects(schema_path)
    if actual != expected:
        extra = sorted(f"{t} {n}" for (t, n) in actual.keys() - expected.keys())
        missing = sorted(f"{t} {n}" for (t, n) in expected.keys() - actual.keys())
        changed = sorted(f"{t} {n}" for (t, n) in actual.keys() & expected.keys() if actual[(t, n)] != expected[(t, n)])
        die(
            f"Ledger {db_path} does not match schema {schema_path}; refusing to use it. "
            f"unexpected={extra[:6]} missing={missing[:6]} altered={changed[:6]}"
        )


def configure(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA trusted_schema = OFF;")


def open_rw(db_path: Path, schema_path: Path) -> sqlite3.Connection:
    check_private_file(db_path, "Ledger")
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        configure(conn)
        validate_schema(conn, schema_path, db_path)
        fk_errors = conn.execute("PRAGMA foreign_key_check;").fetchall()
        if fk_errors:
            die(f"Foreign-key integrity violation in {db_path}: {[tuple(r) for r in fk_errors][:5]}")
    except BaseException:
        conn.close()
        raise
    return conn


def open_ro(db_path: Path, schema_path: Path) -> sqlite3.Connection:
    check_private_file(db_path, "Ledger")
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema = OFF;")
        validate_schema(conn, schema_path, db_path)
    except BaseException:
        conn.close()
        raise
    return conn


@contextlib.contextmanager
def write_txn(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield
        conn.execute("COMMIT;")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise


# ---------------------------------------------------------------------------
# Audit: recorded in the ledger with the change, exported to JSONL afterwards.
# ---------------------------------------------------------------------------

def emit_audit(conn: sqlite3.Connection, event: str, payload: dict[str, object]) -> None:
    """Insert an audit record inside the caller's open transaction."""
    conn.execute(
        "INSERT INTO audit_events (ts, event, payload) VALUES (?, ?, ?)",
        (utc_now(), event, json.dumps(payload, sort_keys=True, allow_nan=False)),
    )


def export_audit(db_path: Path, schema_path: Path, audit_path: Path | None) -> int:
    """Append unexported audit records to the JSONL log, then mark them exported.

    Delivery is at-least-once: a crash between the append and the mark repeats lines,
    which carry `audit_id` so readers can drop duplicates. Returns the number exported.
    """
    if audit_path is None:
        return 0
    conn = open_rw(db_path, schema_path)
    try:
        with write_txn(conn):
            rows = conn.execute(
                "SELECT id, ts, event, payload FROM audit_events WHERE exported = 0 ORDER BY id"
            ).fetchall()
            if not rows:
                return 0
            if not audit_path.exists():
                missing = [p for p in [audit_path.parent, *audit_path.parent.parents] if not p.exists()]
                for directory in reversed(missing):
                    os.mkdir(directory, 0o700)
            check_private_dir(audit_path.parent, "Audit log")
            fd = os.open(
                audit_path,
                os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
                    die(f"Audit log {audit_path} must be a regular file owned by you with mode 600")
                lines = []
                for row in rows:
                    record = {"audit_id": row["id"], "ts": row["ts"], "event": row["event"], **json.loads(row["payload"])}
                    lines.append(json.dumps(record, sort_keys=False, allow_nan=False) + "\n")
                data = "".join(lines).encode("utf-8")
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
            conn.execute(
                "UPDATE audit_events SET exported = 1 WHERE exported = 0 AND id <= ?", (rows[-1]["id"],)
            )
            return len(rows)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Git: plumbing only. Operations that need just objects never read the
# repository's configuration (see `object_git`). Operations on refs (reading and
# moving the target branch, its reflog, the worktree list) must run in the
# repository itself. A repository's own configuration can name programs for Git
# to run (hooks in the hooks directory or defined in configuration, filesystem
# monitors, signature verifiers, SSH and remote helpers used when a partial
# clone fetches a missing object). Command-line configuration and environment
# variables switch off the routes that Git exposes controls for. Before moving a
# ref, `merge` also refuses any repository-defined `hook.*` configuration because
# Git's event switches can be bypassed. Git has no switch that ignores repository
# configuration altogether, so treat this as defence in depth and keep the
# integration repository's configuration writable only by the orchestrator.
# ---------------------------------------------------------------------------

# Every hook event Git documents. These switches are defence in depth;
# `ensure_no_repository_hooks` separately refuses configured hooks because Git
# versions and configuration precedence do not make the switches a security
# boundary.
GIT_HOOK_EVENTS = (
    "applypatch-msg", "commit-msg", "fsmonitor-watchman", "p4-changelist", "p4-post-changelist",
    "p4-prepare-changelist", "p4-pre-submit", "post-applypatch", "post-checkout", "post-commit",
    "post-index-change", "post-merge", "post-receive", "post-rewrite", "post-update", "pre-applypatch",
    "pre-auto-gc", "pre-commit", "pre-merge-commit", "prepare-commit-msg", "pre-push", "pre-rebase",
    "pre-receive", "proc-receive", "push-to-checkout", "reference-transaction", "sendemail-validate", "update",
)

GIT_HARDENING = (
    *(arg for event in GIT_HOOK_EVENTS for arg in ("-c", f"hook.{event}.enabled=false")),
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "core.untrackedCache=false",
    "-c", "core.attributesFile=/dev/null",
    "-c", "core.pager=cat",
    "-c", "core.sshCommand=false",
    "-c", "core.gitProxy=false",
    "-c", "core.askPass=false",
    "-c", "core.editor=false",
    "-c", "credential.helper=",
    "-c", "gc.auto=0",
    "-c", "maintenance.auto=false",
    "-c", "log.showSignature=false",
    "-c", "gpg.program=false",
    "-c", "gpg.ssh.program=false",
    "-c", "gpg.x509.program=false",
    "-c", "protocol.allow=never",
    "-c", "protocol.ext.allow=never",
    "-c", "protocol.file.allow=never",
    "-c", "protocol.git.allow=never",
    "-c", "protocol.http.allow=never",
    "-c", "protocol.https.allow=never",
    "-c", "protocol.ssh.allow=never",
    "-c", "submodule.recurse=false",
    "-c", "fetch.recurseSubmodules=false",
    "-c", "status.submoduleSummary=false",
)


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            # Never fetch a missing object from a configured remote, and allow no transport at all.
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_ALLOW_PROTOCOL": "pm-ctl-no-transport",
            "GIT_PROTOCOL_FROM_USER": "0",
            "GIT_SSH_COMMAND": "false",
            "GIT_ASKPASS": "false",
            "GIT_EDITOR": "false",
            "GIT_PAGER": "cat",
            "LC_ALL": "C",
        }
    )
    return env


def git_argv(repo: str | Path, *args: str) -> list[str]:
    return ["git", "--no-pager", *GIT_HARDENING, "-C", str(repo), *args]


def run_git(repo: str | Path, *args: str, text: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(git_argv(repo, *args), capture_output=True, text=text, env=git_env(), check=False)


# Object access. Checking that a commit exists, exporting its tree, and testing
# ancestry need only the repository's objects, so they run in a private, empty
# Git directory created here, with the repository's object store attached as an
# alternate. Git then never reads the repository's configuration, hooks, refs,
# grafts, or replacement objects for these operations, whatever they contain.

def git_common_dir(repo: str | Path) -> Path:
    """Locate a repository's common Git directory by reading files, without running Git in it."""
    start = Path(os.path.abspath(repo))
    for candidate in (start, *start.parents):
        dotgit = candidate / ".git"
        if dotgit.is_dir():
            git_dir = dotgit
        elif dotgit.is_file():
            try:
                pointer = dotgit.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError):
                die(f"Cannot read {dotgit}")
            if not pointer.startswith("gitdir:"):
                die(f"{dotgit} is not a Git directory pointer")
            git_dir = (candidate / pointer[len("gitdir:"):].strip()).resolve()
        elif candidate == start and (candidate / "objects").is_dir() and (candidate / "HEAD").is_file():
            git_dir = candidate
        else:
            continue
        common_file = git_dir / "commondir"
        if common_file.is_file():
            try:
                git_dir = (git_dir / common_file.read_text(encoding="utf-8").strip()).resolve()
            except (OSError, UnicodeDecodeError):
                die(f"Cannot read {common_file}")
        if not (git_dir / "objects").is_dir():
            die(f"{git_dir} has no object store")
        return git_dir.resolve()
    die(f"{repo} is not a Git repository")


def resolve_git_common_dir(git_repo: Path) -> str:
    return str(git_common_dir(git_repo))


_PRIVATE_GIT_DIRS: dict[str, Path] = {}


def private_git_dir(object_format: str) -> Path:
    """An empty bare repository owned by this process, holding only trusted configuration."""
    if object_format not in _PRIVATE_GIT_DIRS:
        root = Path(tempfile.mkdtemp(prefix="pm-ctl-git-"))
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        (root / "objects").mkdir()
        (root / "refs").mkdir()
        (root / "HEAD").write_text("ref: refs/heads/none\n", encoding="ascii")
        config = "[core]\n\trepositoryformatversion = 0\n\tbare = true\n"
        if object_format == "sha256":
            config = "[core]\n\trepositoryformatversion = 1\n\tbare = true\n[extensions]\n\tobjectformat = sha256\n"
        (root / "config").write_text(config, encoding="ascii")
        _PRIVATE_GIT_DIRS[object_format] = root
    return _PRIVATE_GIT_DIRS[object_format]


def object_git(repo: str | Path, sha: str, need_history: bool = False) -> tuple[list[str], dict[str, str], Path]:
    """Return (argv prefix, environment, cwd) for an objects-only Git command against `repo`."""
    common = git_common_dir(repo)
    if need_history and (common / "shallow").is_file() and (common / "shallow").stat().st_size:
        die(f"{repo} is a shallow repository; its history is incomplete, so ancestry cannot be checked")
    objects = str(common / "objects")
    if any(ch in objects for ch in ':"\n') or objects.startswith('"'):
        objects = '"' + objects.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
    private = private_git_dir("sha256" if len(sha) == 64 else "sha1")
    env = git_env()
    env.update(
        {
            "GIT_DIR": str(private),
            "GIT_OBJECT_DIRECTORY": str(private / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects,
        }
    )
    return (["git", "--no-pager", *GIT_HARDENING], env, private)


def run_object_git(
    repo: str | Path, sha: str, *args: str, text: bool = True, need_history: bool = False
) -> subprocess.CompletedProcess:
    argv, env, cwd = object_git(repo, sha, need_history)
    return subprocess.run([*argv, *args], capture_output=True, text=text, env=env, cwd=cwd, check=False)


def require_commit(repo: str | Path, sha: str) -> None:
    """Confirm `sha` names a commit object in `repo`; a full object ID cannot be shadowed by a ref."""
    res = run_object_git(repo, sha, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{sha}^{{commit}}")
    if res.returncode != 0 or res.stdout.strip() != sha:
        die(f"{sha} is not a commit object in {repo}")


def read_ref(repo: str | Path, ref_name: str) -> str | None:
    res = run_git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", ref_name)
    value = res.stdout.strip()
    return value if res.returncode == 0 and OID_RE.match(value) else None


def is_ancestor(repo: str | Path, ancestor: str, descendant: str) -> bool:
    res = run_object_git(repo, descendant, "merge-base", "--is-ancestor", ancestor, descendant, need_history=True)
    return res.returncode == 0


def inspect_reflog_token(git_repo: str, ref_name: str, token: str) -> tuple[bool, bool]:
    """Return (reflog_has_entries, token_present).

    An empty or missing reflog proves nothing (it may never have existed, or may
    have been expired), so it is reported as unreadable.
    """
    marker = f"pm_ctl:merge:{token}"
    res = run_git(
        git_repo, "log", "-g", "--format=%gs", "--no-show-signature", "--no-patch", "--no-notes",
        "--no-decorate", "--no-mailmap", "--no-color", "--end-of-options", ref_name,
    )
    if res.returncode != 0 or not res.stdout:
        return (False, False)
    return (True, any(line.strip() == marker for line in res.stdout.splitlines()))


def ensure_branch_not_checked_out(git_repo: str | Path, branch: str) -> None:
    wt = run_git(git_repo, "worktree", "list", "--porcelain")
    if wt.returncode != 0:
        die(f"Failed to inspect worktrees in {git_repo}")
    target_line = f"branch refs/heads/{branch}"
    for line in wt.stdout.splitlines():
        if line.strip() == target_line:
            die(
                f"Target branch {branch!r} is currently checked out in a worktree of {git_repo}; "
                "detach HEAD or use a bare/integration repository before update-ref."
            )


def ensure_no_repository_hooks(git_repo: str | Path) -> None:
    """Refuse effective repository configuration containing any `hook.*` key.

    Git 2.54 has no whole-event hook switch, and later Git can interpret
    `hook.<event>.enabled` as a per-hook setting. `git_env` removes inherited
    `GIT_CONFIG_*` values, so command-scope entries are only this process's
    hardening options and may be ignored here.
    """
    res = run_git(
        git_repo,
        "config",
        "--includes",
        "--show-scope",
        "-z",
        "--get-regexp",
        r"^hook\.",
        text=False,
    )
    if res.returncode not in (0, 1):
        die(f"Cannot read the Git configuration of {git_repo}; refusing to move a branch there")

    fields = res.stdout.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 2:
        die(f"Cannot parse the Git configuration of {git_repo}; refusing to move a branch there")

    found: list[str] = []
    for scope, entry in zip(fields[0::2], fields[1::2]):
        if scope != b"command":
            key = entry.split(b"\n", 1)[0].decode("utf-8", "replace")
            found.append(scope.decode("ascii", "replace") + ":" + key)
    if found:
        listed = safe_text(", ".join(found[:6]))
        die(
            f"{git_repo} defines Git hooks in its own configuration ({listed}); repository configuration "
            "can re-enable hooks that pm_ctl switches off, so `merge` will not move a branch there. Remove "
            "the hook.* settings, or integrate in a repository only the orchestrator can write"
        )


EXPORT_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def export_commit_tree(repo: str | Path, sha: str, dest: Path) -> None:
    """Write the committed tree of `sha` into the empty directory `dest` using plumbing only.

    Nothing is checked out and the repository's configuration is never read: blobs
    come from its object store through `object_git`, so no smudge filter, hook,
    attribute, index flag, ignored file, or replacement object is involved.
    Every path component is created and opened through a directory handle that
    refuses symlinks, so a crafted tree (one name used for both a symlink and a
    directory, or names that collide on a case-insensitive filesystem) cannot
    make the export write outside `dest`.
    """
    listing = run_object_git(repo, sha, "ls-tree", "-r", "-z", "--full-tree", sha, text=False)
    if listing.returncode != 0:
        die(f"Cannot list tree of {sha} in {repo}")
    entries: list[tuple[str, str, tuple[str, ...]]] = []
    files: set[tuple[str, ...]] = set()
    directories: set[tuple[str, ...]] = set()
    for raw in listing.stdout.split(b"\0"):
        if not raw:
            continue
        meta, _, raw_path = raw.partition(b"\t")
        mode, kind, oid = meta.decode("ascii").split()
        try:
            rel = raw_path.decode("utf-8")
        except UnicodeDecodeError:
            die("Commit contains a path that is not valid UTF-8; isolated verification is unsupported")
        parts = tuple(rel.split("/"))
        if rel.startswith("/") or any(p in ("", ".", "..") or p.casefold() == ".git" for p in parts):
            die(f"Commit contains an unsafe path: {safe_text(rel)}")
        if kind != "blob" or not OID_RE.match(oid):
            die(f"Commit contains a submodule or non-blob entry ({safe_text(rel)}); use `verify --in-place` instead")
        if mode not in ("100644", "100755", "120000"):
            die(f"Unsupported file mode {mode} for {safe_text(rel)}")
        if parts in files:
            die(f"Commit lists the path {safe_text(rel)} twice")
        files.add(parts)
        directories.update(parts[:i] for i in range(1, len(parts)))
        entries.append((mode, oid, parts))
    clash = files & directories
    if clash:
        die(f"Commit uses {safe_text('/'.join(min(clash)))} as both a file and a directory")

    oid_list = dest.parent / "export-oids.txt"
    oid_list.write_text("".join(f"{oid}\n" for _, oid, _ in entries), encoding="ascii")
    root_fd = os.open(dest, EXPORT_DIR_FLAGS)
    try:
        object_argv, object_env, object_cwd = object_git(repo, sha)
        with open(oid_list, "rb") as oid_input:
            proc = subprocess.Popen(
                [*object_argv, "cat-file", "--batch"], stdin=oid_input, stdout=subprocess.PIPE,
                env=object_env, cwd=object_cwd,
            )
        completed = False
        try:
            assert proc.stdout is not None
            for mode, oid, parts in entries:
                rel = "/".join(parts)
                header = proc.stdout.readline().decode("ascii", errors="replace").split()
                if len(header) != 3 or header[0] != oid or header[1] != "blob" or not header[2].isdigit():
                    die(f"Unexpected object while exporting {safe_text(rel)}")
                size = int(header[2])
                dir_fd = os.dup(root_fd)
                try:
                    for part in parts[:-1]:
                        with contextlib.suppress(FileExistsError):
                            os.mkdir(part, 0o700, dir_fd=dir_fd)
                        try:
                            next_fd = os.open(part, EXPORT_DIR_FLAGS, dir_fd=dir_fd)
                        except OSError:
                            die(f"Commit places {safe_text(rel)} under a name that is not a plain directory")
                        os.close(dir_fd)
                        dir_fd = next_fd
                    try:
                        if mode == "120000":
                            target = proc.stdout.read(size)
                            if len(target) != size:
                                die(f"Truncated object while exporting {safe_text(rel)}")
                            if not target or b"\0" in target:
                                die(f"Commit contains a malformed symlink at {safe_text(rel)}")
                            os.symlink(os.fsdecode(target), parts[-1], dir_fd=dir_fd)
                        else:
                            fd = os.open(
                                parts[-1],
                                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                0o755 if mode == "100755" else 0o644,
                                dir_fd=dir_fd,
                            )
                            with os.fdopen(fd, "wb") as fh:
                                remaining = size
                                while remaining > 0:
                                    chunk = proc.stdout.read(min(remaining, 1 << 20))
                                    if not chunk:
                                        die(f"Truncated object while exporting {safe_text(rel)}")
                                    fh.write(chunk)
                                    remaining -= len(chunk)
                    except FileExistsError:
                        die(f"Commit contains colliding paths at {safe_text(rel)}")
                    except OSError as exc:
                        die(f"Cannot export {safe_text(rel)}: {exc.strerror or exc}")
                finally:
                    os.close(dir_fd)
                if proc.stdout.read(1) != b"\n":
                    die(f"Unexpected object framing while exporting {safe_text(rel)}")
            completed = True
        finally:
            proc.stdout.close()
            if not completed:
                # Already failing: stop Git quietly so its exit status cannot replace the real error.
                proc.kill()
            if proc.wait() != 0 and completed:
                die(f"Cannot read objects of {sha} in {repo}")
    finally:
        os.close(root_fd)
        with contextlib.suppress(FileNotFoundError):
            oid_list.unlink()


def verify_git_worktree(workdir: Path, expected_sha: str) -> None:
    """In-place binding: HEAD is the commit and the worktree holds nothing but its files.

    Weaker than an isolated export: `git status` may run filters configured in the
    worktree, and files can change while `verification_cmd` runs.
    """
    head = run_git(workdir, "rev-parse", "--verify", "HEAD")
    if head.returncode != 0 or head.stdout.strip() != expected_sha:
        die(f"Git HEAD mismatch in {workdir}: expected {expected_sha}, got {head.stdout.strip()!r}")
    dirty = run_git(
        workdir, "status", "--porcelain=v1", "-z", "--ignored=matching", "--untracked-files=all", "--ignore-submodules=none"
    )
    if dirty.returncode != 0 or dirty.stdout.strip("\0") != "":
        die(f"Worktree {workdir} has uncommitted, untracked, or ignored files during verify")
    flags = run_git(workdir, "ls-files", "-v", "-z")
    if flags.returncode != 0:
        die(f"Cannot inspect index flags in {workdir}")
    hidden = [e for e in flags.stdout.split("\0") if e and (e[0].islower() or e[0] == "S")]
    if hidden:
        die(f"Worktree {workdir} has assume-unchanged or skip-worktree entries; verification would not see committed bytes")


# ---------------------------------------------------------------------------
# Commands.
# ---------------------------------------------------------------------------

def remove_ledger_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(f"{db_path}{suffix}")


def create_ledger(db_path: Path, schema_path: Path) -> sqlite3.Connection:
    try:
        script = schema_path.read_text(encoding="utf-8")
    except OSError as exc:
        die(f"Cannot read schema {schema_path}: {exc.strerror}")
    expected_objects(schema_path)
    create_private_file(db_path, "Ledger")
    conn = None
    try:
        conn = sqlite3.connect(db_path, isolation_level=None)
        configure(conn)
        conn.executescript(script)
        configure(conn)
        validate_schema(conn, schema_path, db_path)
        return conn
    except BaseException:
        if conn is not None:
            conn.close()
        remove_ledger_files(db_path)
        raise


def cmd_init(args: argparse.Namespace) -> int:
    conn = create_ledger(args.db, args.schema)
    try:
        with write_txn(conn):
            emit_audit(conn, "db_initialized", {"schema_version": SCHEMA_VERSION})
    finally:
        conn.close()
    print(f"Initialized {args.db}")
    return 0


MIGRATE_TABLES = (
    "milestones", "workstreams", "decisions", "opens", "tasks", "task_deps", "task_failures",
    "escalation_resolutions", "reviews", "checkpoints", "merge_intents", "spend_events",
)


def canonical_label(value: object) -> object:
    return value.strip().casefold() if isinstance(value, str) else value


def cmd_migrate(args: argparse.Namespace) -> int:
    """Copy an older ledger into a new version-2 ledger; the old file is only read."""
    old_path: Path = args.source
    if old_path.resolve() == args.db.resolve():
        die("--from and --db must be different files; migration never rewrites the old ledger")
    check_private_file(old_path, "Old ledger")
    old = sqlite3.connect(f"{old_path.resolve().as_uri()}?mode=ro", uri=True)
    old.row_factory = sqlite3.Row
    old.execute("PRAGMA trusted_schema = OFF;")
    conn = None
    created = False
    try:
        old_version = old.execute("PRAGMA user_version").fetchone()[0]
        if old_version >= SCHEMA_VERSION:
            die(f"{old_path} is already schema version {old_version}; nothing to migrate")
        old_kinds = {r["name"]: r["type"] for r in old.execute("SELECT name, type FROM sqlite_master")}
        absent = [t for t in MIGRATE_TABLES + ("governance_state",) if old_kinds.get(t) != "table"]
        if absent:
            die(f"{old_path} is not a PM ledger (missing tables: {absent})")

        conn = create_ledger(args.db, args.schema)
        created = True
        script = args.schema.read_text(encoding="utf-8")
        conn.execute("PRAGMA foreign_keys = OFF;")
        with write_txn(conn):
            for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
                conn.execute(f'DROP TRIGGER "{name}"')
            task_family = {r["id"]: (r["assigned_model"], r["assigned_family"]) for r in old.execute("SELECT id, assigned_model, assigned_family FROM tasks")}
            struck = {r[0] for r in old.execute("SELECT DISTINCT task_id FROM task_failures WHERE attempt_number >= 3")}
            ms_status = {r["id"]: r["status"] for r in old.execute("SELECT id, status FROM milestones")}
            for table in MIGRATE_TABLES:
                new_cols = [r["name"] for r in conn.execute(f'PRAGMA table_info("{table}")')]
                old_cols = [r["name"] for r in old.execute(f'PRAGMA table_info("{table}")')]
                shared = [c for c in new_cols if c in old_cols]
                for row in old.execute(f'SELECT {", ".join(shared)} FROM "{table}"'):
                    rec = dict(zip(shared, tuple(row)))
                    if table == "tasks":
                        rec["assigned_model"] = canonical_label(rec["assigned_model"])
                        rec["assigned_family"] = canonical_label(rec["assigned_family"])
                        rec["verification_mode"] = "LEGACY" if rec.get("verified_sha") is not None else None
                        rec["ever_escalated"] = int(
                            rec["status"] == "ESCALATED" or rec["escalation_round"] > 0 or rec["id"] in struck
                        )
                    elif table == "reviews":
                        rec["reviewer_model"] = canonical_label(rec["reviewer_model"])
                        rec["reviewer_family"] = canonical_label(rec["reviewer_family"])
                    elif table == "escalation_resolutions":
                        cur_model, cur_family = task_family.get(rec["task_id"], (None, None))
                        if (rec.get("new_model") is None) != (rec.get("new_family") is None):
                            rec["new_model"] = rec.get("new_model") or cur_model
                            rec["new_family"] = rec.get("new_family") or cur_family
                        rec["new_model"] = canonical_label(rec.get("new_model"))
                        rec["new_family"] = canonical_label(rec.get("new_family"))
                        rec["outcome"] = "REQUEUE"
                    elif table == "checkpoints":
                        # Old checkpoints carried no kind. None is treated as a milestone-exit
                        # decision, so the next milestone needs a fresh MILESTONE_EXIT CONTINUE.
                        planned = ms_status.get(rec["milestone_id"]) == "PLANNED"
                        rec["kind"] = "PLAN_APPROVAL" if planned else "STEERING"
                        rec["milestone_status"] = "PLANNED" if planned else "ACTIVE"
                    cols = list(rec)
                    try:
                        conn.execute(
                            f'INSERT INTO "{table}" ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})',
                            [rec[c] for c in cols],
                        )
                    except sqlite3.IntegrityError as exc:
                        die(
                            f"Cannot migrate a row of {table} (key {safe_text(next(iter(rec.values())))}): {exc}. "
                            "Version 2 requires full lowercase commit IDs, finite credits, at most one ACTIVE "
                            "milestone, and at most one unsettled merge intent; fix the old ledger's data first."
                        )
            gov = old.execute("SELECT * FROM governance_state WHERE id = 1").fetchone()
            if gov is not None:
                conn.execute(
                    "UPDATE governance_state SET drift_threshold = ?, audited_through_merge_seq = ?, next_merge_seq = ?, "
                    "require_distinct_family = ? WHERE id = 1",
                    (gov["drift_threshold"], gov["audited_through_merge_seq"], gov["next_merge_seq"], gov["require_distinct_family"]),
                )
            conn.execute(
                "INSERT OR IGNORE INTO task_contributors (task_id, model, family, first_round) "
                "SELECT id, assigned_model, assigned_family, 0 FROM tasks"
            )
            conn.execute(
                "INSERT OR IGNORE INTO task_contributors (task_id, model, family, first_round) "
                "SELECT task_id, new_model, new_family, resolved_round + 1 FROM escalation_resolutions WHERE new_model IS NOT NULL"
            )
        conn.executescript(script)
        configure(conn)
        validate_schema(conn, args.schema, args.db)
        fk_errors = conn.execute("PRAGMA foreign_key_check;").fetchall()
        integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
        if fk_errors or integrity != "ok":
            die(f"Migrated ledger failed integrity checks (foreign keys: {len(fk_errors)}, integrity: {integrity})")
        counts = {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in MIGRATE_TABLES}
        with write_txn(conn):
            emit_audit(conn, "ledger_migrated", {"from_version": old_version, "to_version": SCHEMA_VERSION, "rows": counts})
        conn.close()
        conn = None
    except BaseException:
        if conn is not None:
            conn.close()
        # Remove only what this command created; a pre-existing --db is never touched.
        if created:
            remove_ledger_files(args.db)
        raise
    finally:
        old.close()
    print(json.dumps({"migrated_to": str(args.db), "schema_version": SCHEMA_VERSION, "rows": counts}))
    print(
        "Note: earlier checkpoints were imported as plan-approval or steering decisions; record a "
        "MILESTONE_EXIT checkpoint before activating the next milestone.",
        file=sys.stderr,
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    conn = open_ro(args.db, args.schema)
    try:
        now = utc_now()
        gov = conn.execute("SELECT * FROM governance_state WHERE id = 1").fetchone()
        unaudited = conn.execute(
            """
            SELECT COUNT(*) AS c FROM tasks
            WHERE status = 'MERGED'
              AND assigned_tier IN ('TIER_BOUNDED_IMPL', 'TIER_MECHANICAL')
              AND drift_exempt = 0
              AND merge_seq > ?
            """,
            (gov["audited_through_merge_seq"],),
        ).fetchone()["c"]
        vetoes = conn.execute(
            "SELECT COUNT(*) FROM reviews WHERE review_type = 'DRIFT_SCOPE_AUDIT' AND verdict = 'CHANGES_REQUIRED' "
            "AND covered_through_merge_seq > ?",
            (gov["audited_through_merge_seq"],),
        ).fetchone()[0]
        print(
            f"Drift watermark: audited_through_seq={gov['audited_through_merge_seq']}, "
            f"unaudited_impl_merges={unaudited}/{gov['drift_threshold']}, outstanding_failed_audits={vetoes}"
        )
        pending = conn.execute("SELECT task_id, ff_branch FROM merge_intents WHERE settled = 0").fetchall()
        for r in pending:
            print(f"Unsettled merge: task={safe_text(r['task_id'])} branch={safe_text(r['ff_branch'])} (re-run merge, or merge-release)")
        backlog = conn.execute("SELECT COUNT(*) FROM audit_events WHERE exported = 0").fetchone()[0]
        if backlog:
            print(f"Audit records not yet exported to a log: {backlog}")
        print("In-flight leases:")
        for r in conn.execute(
            "SELECT id, status, lease_owner, lease_generation, escalation_round, attempts, lease_expires_at FROM tasks "
            "WHERE status IN ('IN_PROGRESS', 'VERIFYING', 'REVIEWING') ORDER BY id"
        ):
            exp_flag = " [EXPIRED]" if (r["lease_expires_at"] and r["lease_expires_at"] <= now) else ""
            print(
                f"  {safe_text(r['id'])} ({r['status']}) owner={safe_text(r['lease_owner'])} gen={r['lease_generation']} "
                f"round={r['escalation_round']} attempt={r['attempts']} exp={r['lease_expires_at']}{exp_flag}"
            )
        print("Ready tasks:")
        for r in conn.execute("SELECT id, assigned_tier, assigned_model, title FROM v_ready_tasks"):
            print(f"  {safe_text(r['id'])} [{r['assigned_tier']} -> {safe_text(r['assigned_model'])}]: {safe_text(r['title'])}")
    finally:
        conn.close()
    return 0


def cmd_add_milestone(args: argparse.Namespace) -> int:
    if args.max_credits < args.min_credits:
        die("--max-credits must be at least --min-credits")
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            conn.execute(
                """
                INSERT INTO milestones (id, seq, title, status, est_credits_min, est_credits_max, credit_ceiling, summary)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (args.id, args.seq, args.title, args.status, args.min_credits, args.max_credits, args.ceiling, args.summary),
            )
            emit_audit(conn, "milestone_added", {"milestone_id": args.id, "seq": args.seq, "status": args.status})
    finally:
        conn.close()
    return 0


def cmd_add_workstream(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            conn.execute(
                "INSERT INTO workstreams (id, name, owned_paths, primary_tier, worktree_dir) VALUES (?, ?, ?, ?, ?)",
                (args.id, args.name, args.owned_paths, args.primary_tier, args.worktree_dir),
            )
            emit_audit(conn, "workstream_added", {"workstream_id": args.id})
    finally:
        conn.close()
    return 0


def cmd_add_task(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            conn.execute(
                """
                INSERT INTO tasks (
                    id, milestone_id, workstream_id, title, assigned_tier, assigned_model,
                    assigned_family, remediates_review_id, replaces_task_id, verification_cmd
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    args.id, args.milestone_id, args.workstream_id, args.title, args.tier, args.model,
                    args.family, args.remediates_review_id, args.replaces_task_id, args.verification_cmd,
                ),
            )
            emit_audit(
                conn,
                "task_added",
                {"task_id": args.id, "tier": args.tier, "model": args.model, "family": args.family, "replaces_task_id": args.replaces_task_id},
            )
    finally:
        conn.close()
    return 0


def cmd_add_dep(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            conn.execute("INSERT INTO task_deps (task_id, depends_on_task_id) VALUES (?, ?)", (args.task_id, args.depends_on))
            emit_audit(conn, "dep_added", {"task_id": args.task_id, "depends_on": args.depends_on})
    finally:
        conn.close()
    return 0


def lease_expiry(ttl: int) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=ttl)).strftime("%Y-%m-%dT%H:%M:%SZ")


def cmd_claim(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            ready = conn.execute("SELECT id FROM v_ready_tasks WHERE id = ?", (args.task_id,)).fetchone()
            if not ready:
                die(f"Task {args.task_id} is not ready to claim (unready, paused/killed, or over ceiling)")
            expires = lease_expiry(args.ttl)
            conn.execute(
                """
                UPDATE tasks
                SET status = 'IN_PROGRESS',
                    lease_owner = ?,
                    lease_generation = lease_generation + 1,
                    lease_expires_at = ?,
                    verified_sha = NULL,
                    commit_sha = NULL,
                    verification_mode = NULL,
                    verification_evidence = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (args.owner, expires, utc_now(), args.task_id),
            )
            gen = conn.execute("SELECT lease_generation FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0]
            emit_audit(conn, "task_claimed", {"task_id": args.task_id, "owner": args.owner, "generation": gen})
    finally:
        conn.close()
    print(json.dumps({"task_id": args.task_id, "lease_generation": gen, "lease_expires_at": expires}))
    return 0


def cmd_renew(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            now = utc_now()
            expires = lease_expiry(args.ttl)
            cur = conn.execute(
                """
                UPDATE tasks
                SET lease_expires_at = ?, updated_at = ?
                WHERE id = ? AND lease_owner = ? AND lease_generation = ?
                  AND status IN ('IN_PROGRESS', 'VERIFYING', 'REVIEWING')
                  AND (lease_expires_at IS NULL OR lease_expires_at > ?)
                """,
                (expires, now, args.task_id, args.owner, args.generation, now),
            )
            if cur.rowcount != 1:
                die("Lease renew failed: task not active, expired, or owner/generation mismatch")
            emit_audit(conn, "lease_renewed", {"task_id": args.task_id, "generation": args.generation, "lease_expires_at": expires})
    finally:
        conn.close()
    print(json.dumps({"task_id": args.task_id, "lease_generation": args.generation, "lease_expires_at": expires}))
    return 0


def cmd_fail(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            now = utc_now()
            row = conn.execute(
                "SELECT escalation_round, attempts, lease_owner, lease_generation, lease_expires_at FROM tasks WHERE id = ?",
                (args.task_id,),
            ).fetchone()
            if not row:
                die(f"Unknown task {args.task_id}")
            if (
                row["lease_owner"] != args.owner
                or int(row["lease_generation"]) != args.generation
                or (row["lease_expires_at"] is not None and row["lease_expires_at"] <= now)
            ):
                die("Lease owner/generation mismatch or expired lease on fail")
            next_attempt = int(row["attempts"]) + 1
            conn.execute(
                """
                INSERT INTO task_failures (task_id, escalation_round, attempt_number, candidate_sha, stage, credits_spent, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (args.task_id, int(row["escalation_round"]), next_attempt, args.sha, args.stage, args.credits, args.reason, now),
            )
            new_status = conn.execute("SELECT status FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0]
            emit_audit(
                conn,
                "task_failed",
                {"task_id": args.task_id, "round": int(row["escalation_round"]), "attempt": next_attempt, "stage": args.stage, "new_status": new_status, "credits": args.credits},
            )
    finally:
        conn.close()
    print(json.dumps({"task_id": args.task_id, "attempt": next_attempt, "status": new_status}))
    return 0


def run_verification(command: str, cwd: Path, sha: str, mode: str) -> None:
    if not cwd.is_dir():
        die(f"Verification directory {cwd} does not exist or is not a directory")
    env = dict(os.environ)
    env.update({"PM_VERIFY_SHA": sha, "PM_VERIFY_MODE": mode})
    res = subprocess.run(["sh", "-c", command], cwd=cwd, check=False, env=env)
    if res.returncode != 0:
        die(f"verification_cmd failed with exit code {res.returncode}")


def cmd_verify(args: argparse.Namespace) -> int:
    if args.in_place and not args.require_git:
        die("--in-place only applies together with --require-git")
    if args.record_only and args.in_place:
        die("--record-only runs nothing, so --in-place does not apply")
    if args.record_only and not (args.evidence and args.evidence.strip()):
        die("--record-only requires --evidence naming where the external verification result is kept")
    if args.evidence and not args.record_only:
        die("--evidence is only recorded with --record-only")
    if args.git_repo is not None and not args.require_git:
        die("--git-repo only applies together with --require-git")
    repo = args.git_repo if args.git_repo is not None else args.workdir
    if args.record_only:
        mode = "RECORD_ONLY"
    elif args.require_git:
        mode = "EXECUTED_IN_PLACE" if args.in_place else "EXECUTED_ISOLATED"
    else:
        mode = "EXECUTED_UNBOUND"

    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            now = utc_now()
            row = conn.execute("SELECT verification_cmd FROM tasks WHERE id = ?", (args.task_id,)).fetchone()
            if not row:
                die(f"Unknown task {args.task_id}")
            if args.record_only:
                allowed = conn.execute("SELECT allow_record_only_verify FROM governance_state WHERE id = 1").fetchone()[0]
                if not allowed:
                    die(
                        "verify --record-only is disabled for this ledger; enable it deliberately with "
                        "`governance-set --allow-record-only-verify 1` if verification runs elsewhere"
                    )
            # Atomically enter VERIFYING from IN_PROGRESS or REVIEWING only (rejecting overlapping runs),
            # stamping a monotonic verify_nonce and clearing the prior result BEFORE running anything.
            pre = conn.execute(
                """
                UPDATE tasks
                SET status = 'VERIFYING',
                    verify_nonce = verify_nonce + 1,
                    verified_sha = NULL,
                    commit_sha = NULL,
                    verification_mode = NULL,
                    verification_evidence = NULL,
                    updated_at = ?
                WHERE id = ? AND lease_owner = ? AND lease_generation = ?
                  AND status IN ('IN_PROGRESS', 'REVIEWING')
                  AND (lease_expires_at IS NULL OR lease_expires_at > ?)
                """,
                (now, args.task_id, args.owner, args.generation, now),
            )
            if pre.rowcount != 1:
                die("Task lease invalid, expired, already VERIFYING concurrently, or not active")
            nonce = int(conn.execute("SELECT verify_nonce FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0])
            command = row["verification_cmd"]

        def reset_on_verify_abort(reason: str) -> None:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            with write_txn(conn):
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'IN_PROGRESS', verified_sha = NULL, commit_sha = NULL,
                        verification_mode = NULL, verification_evidence = NULL, updated_at = ?
                    WHERE id = ? AND status = 'VERIFYING' AND verify_nonce = ?
                    """,
                    (utc_now(), args.task_id, nonce),
                )
                if cur.rowcount == 1:
                    emit_audit(conn, "task_verify_aborted", {"task_id": args.task_id, "sha": args.sha, "mode": mode, "reason": reason[:300]})

        try:
            if args.require_git:
                require_commit(repo, args.sha)
            if mode == "EXECUTED_ISOLATED":
                scratch = Path(tempfile.mkdtemp(prefix="pm-verify-", dir=args.scratch_dir))
                try:
                    tree = scratch / "src"
                    tree.mkdir(mode=0o700)
                    export_commit_tree(repo, args.sha, tree)
                    run_verification(command, tree, args.sha, mode)
                finally:
                    shutil.rmtree(scratch, ignore_errors=True)
            elif mode == "EXECUTED_IN_PLACE":
                verify_git_worktree(args.workdir, args.sha)
                run_verification(command, args.workdir, args.sha, mode)
                verify_git_worktree(args.workdir, args.sha)
            elif mode == "EXECUTED_UNBOUND":
                run_verification(command, args.workdir, args.sha, mode)

            with write_txn(conn):
                now2 = utc_now()
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'REVIEWING', verified_sha = ?, commit_sha = ?,
                        verification_mode = ?, verification_evidence = ?, updated_at = ?
                    WHERE id = ? AND lease_owner = ? AND lease_generation = ?
                      AND status = 'VERIFYING' AND verify_nonce = ?
                      AND (lease_expires_at IS NULL OR lease_expires_at > ?)
                    """,
                    (args.sha, args.sha, mode, args.evidence if args.record_only else None, now2,
                     args.task_id, args.owner, args.generation, nonce, now2),
                )
                if cur.rowcount != 1:
                    die("Lease invalidated concurrently during verify")
                emit_audit(
                    conn,
                    "task_verified",
                    {"task_id": args.task_id, "verified_sha": args.sha, "mode": mode, "ran_cmd": not args.record_only,
                     "evidence": args.evidence if args.record_only else None},
                )
        except BaseException as exc:
            reset_on_verify_abort(str(exc) or type(exc).__name__)
            raise
    finally:
        conn.close()
    print(json.dumps({"task_id": args.task_id, "verified_sha": args.sha, "verification_mode": mode}))
    return 0


def cmd_record_review(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            ms_id = args.milestone_id
            if args.task_id is not None:
                trow = conn.execute("SELECT milestone_id FROM tasks WHERE id = ?", (args.task_id,)).fetchone()
                if not trow:
                    die(f"Unknown task {args.task_id}")
                if ms_id is not None and ms_id != trow["milestone_id"]:
                    die(f"--milestone-id {ms_id!r} disagrees with task milestone {trow['milestone_id']!r}")
                ms_id = trow["milestone_id"]

            existing = conn.execute("SELECT * FROM reviews WHERE review_key = ?", (args.review_key,)).fetchone()
            if existing:
                exp_round = args.round if args.round is not None else 0
                exp_att = args.attempt if args.attempt is not None else 0
                same = (
                    existing["milestone_id"] == ms_id
                    and existing["review_type"] == args.type
                    and existing["task_id"] == args.task_id
                    and existing["lease_generation"] == args.generation
                    and int(existing["escalation_round"]) == exp_round
                    and int(existing["attempt_index"]) == exp_att
                    and existing["candidate_sha"] == args.sha
                    and existing["covered_through_merge_seq"] == args.covered_seq
                    and existing["reviewer_tier"] == args.tier
                    and existing["reviewer_model"] == args.model
                    and existing["reviewer_family"] == args.family
                    and existing["verdict"] == args.verdict
                    and int(existing["p0_count"]) == args.p0
                    and int(existing["p1_count"]) == args.p1
                    and abs(float(existing["credits_spent"]) - float(args.credits)) <= 1e-9
                    and existing["report_path"] == args.report
                )
                if not same:
                    die(f"Conflicting review_key reuse for {args.review_key!r} with differing payload")
                replay = {"review_id": existing["id"], "verdict": existing["verdict"], "idempotent_replay": True}
            else:
                replay = None
                if args.task_id is not None:
                    if args.generation is None or args.round is None or args.attempt is None:
                        die("Task reviews require explicit --generation, --round, and --attempt dispatched at review start")
                elif not ms_id:
                    die("Taskless reviews require --milestone-id")
                cur = conn.execute(
                    """
                    INSERT INTO reviews (
                        review_key, milestone_id, review_type, task_id, lease_generation,
                        escalation_round, attempt_index, candidate_sha,
                        covered_through_merge_seq, reviewer_tier, reviewer_model, reviewer_family,
                        verdict, p0_count, p1_count, credits_spent, report_path
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        args.review_key, ms_id, args.type, args.task_id, args.generation,
                        args.round if args.round is not None else 0,
                        args.attempt if args.attempt is not None else 0,
                        args.sha, args.covered_seq, args.tier, args.model, args.family,
                        args.verdict, args.p0, args.p1, args.credits, args.report,
                    ),
                )
                rev_id = cur.lastrowid
                emit_audit(
                    conn,
                    "review_recorded",
                    {"review_id": rev_id, "review_key": args.review_key, "type": args.type, "task_id": args.task_id,
                     "verdict": args.verdict, "sha": args.sha, "model": args.model, "family": args.family, "credits": args.credits},
                )
    finally:
        conn.close()
    print(json.dumps(replay if replay is not None else {"review_id": rev_id, "verdict": args.verdict}))
    return 0


MERGE_UPDATE_SQL = """
    UPDATE tasks
    SET status = 'MERGED', commit_sha = ?, updated_at = ?
    WHERE id = ? AND verified_sha = ? AND lease_owner = ? AND lease_generation = ?
      AND (lease_expires_at IS NULL OR lease_expires_at > ?)
"""
TASK_MERGE_COLUMNS = (
    "SELECT status, commit_sha, merge_seq, milestone_id, lease_owner, lease_generation, lease_expires_at, "
    "verification_mode FROM tasks WHERE id = ?"
)


def settle_spend(conn: sqlite3.Connection, task_id: str, sha: str, milestone_id: str, credits: float) -> None:
    if credits > 0:
        conn.execute(
            "INSERT INTO spend_events (idempotency_key, milestone_id, task_id, credits, note) "
            "VALUES (?, ?, ?, ?, 'merge_settlement') ON CONFLICT(idempotency_key) DO NOTHING",
            (f"merge:{task_id}:{sha}", milestone_id, task_id, credits),
        )


def release_intent(conn: sqlite3.Connection, task_id: str, token: str, reason: str) -> None:
    with write_txn(conn):
        cur = conn.execute(
            "DELETE FROM merge_intents WHERE task_id = ? AND intent_token = ? AND settled = 0 AND ref_applied = 0",
            (task_id, token),
        )
        if cur.rowcount == 1:
            emit_audit(conn, "merge_intent_released", {"task_id": task_id, "reason": reason})


def cmd_merge(args: argparse.Namespace) -> int:
    git_mode = args.git_repo is not None
    if git_mode != bool(args.ff_branch):
        die("--git-repo and --ff-branch must be supplied together")
    repo_str = str(args.git_repo.resolve()) if git_mode else ""
    common_dir = resolve_git_common_dir(args.git_repo) if git_mode else ""
    ref_name = f"refs/heads/{args.ff_branch}" if git_mode else ""
    if git_mode:
        require_commit(repo_str, args.sha)
    conn = open_rw(args.db, args.schema)
    try:
        result = merge_task(conn, args, git_mode, repo_str, common_dir, ref_name)
    finally:
        conn.close()
    print(json.dumps(result))
    return 0


def merge_task(
    conn: sqlite3.Connection, args: argparse.Namespace, git_mode: bool, repo_str: str, common_dir: str, ref_name: str
) -> dict[str, object]:
    # Phase 0: idempotent replay, or recovery of this task's interrupted merge.
    pending: tuple[str, str] | None = None
    with write_txn(conn):
        cur = conn.execute(TASK_MERGE_COLUMNS, (args.task_id,)).fetchone()
        if not cur:
            die(f"Unknown task {args.task_id}")
        intent = conn.execute("SELECT * FROM merge_intents WHERE task_id = ?", (args.task_id,)).fetchone()
        if cur["status"] == "MERGED":
            if cur["commit_sha"] != args.sha:
                die("Task already MERGED at a different commit_sha")
            if common_dir != (intent["git_common_dir"] if intent else "") or (args.ff_branch or "") != (intent["ff_branch"] if intent else ""):
                die("Merge replay arguments disagree with recorded merge target")
            return {"task_id": args.task_id, "merge_seq": cur["merge_seq"], "idempotent_replay": True}

        if intent and int(intent["settled"]) == 0:
            if intent["new_sha"] != args.sha or intent["git_common_dir"] != common_dir or intent["ff_branch"] != args.ff_branch:
                die("Unsettled merge_intent exists with different target parameters")
            tok = str(intent["intent_token"])
            cur_tip = read_ref(repo_str, ref_name)
            if cur_tip is None:
                die(f"Cannot inspect target ref {ref_name} while merge_intent is unsettled")
            reflog_ok, has_token = inspect_reflog_token(repo_str, ref_name, tok)
            if int(intent["ref_applied"]) == 1 or has_token:
                # The reflog proves THIS intent advanced the ref: settle, provided the branch still contains it.
                if not is_ancestor(repo_str, args.sha, cur_tip):
                    die(f"Target ref {ref_name} ({cur_tip}) diverged from applied candidate {args.sha}; manual reconciliation required")
                conn.execute("UPDATE merge_intents SET ref_applied = 1 WHERE task_id = ? AND intent_token = ?", (args.task_id, tok))
                conn.execute("UPDATE tasks SET status = 'MERGED', commit_sha = ?, updated_at = ? WHERE id = ?", (args.sha, utc_now(), args.task_id))
                settle_spend(conn, args.task_id, args.sha, cur["milestone_id"], float(intent["credits"]))
                if conn.execute("UPDATE merge_intents SET settled = 1 WHERE task_id = ? AND intent_token = ?", (args.task_id, tok)).rowcount != 1:
                    die("Failed to settle merge_intent row")
                seq = conn.execute("SELECT merge_seq FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0]
                emit_audit(conn, "task_merged_recovered", {"task_id": args.task_id, "commit_sha": args.sha, "merge_seq": seq})
                return {"task_id": args.task_id, "merge_seq": seq, "recovered": True}
            if cur_tip == intent["old_sha"]:
                pending = (tok, "interrupted merge never moved the target ref (branch still at its recorded start)")
            elif reflog_ok:
                pending = (tok, "interrupted merge never moved the target ref (token absent from reflog)")
            else:
                die(
                    f"Cannot prove whether the interrupted merge moved {ref_name} (the branch moved and its reflog "
                    "is empty or unreadable); inspect the repository, then use `merge-release --assert-unapplied` "
                    "if this merge never advanced it"
                )

    if pending is not None:
        # Proven unapplied: release in its own transaction so a later rejection cannot undo the cleanup.
        release_intent(conn, args.task_id, *pending)

    now = utc_now()
    cur = conn.execute(TASK_MERGE_COLUMNS, (args.task_id,)).fetchone()
    if (
        cur["lease_owner"] != args.owner
        or int(cur["lease_generation"]) != args.generation
        or (cur["lease_expires_at"] is not None and cur["lease_expires_at"] <= now)
    ):
        die("Lease owner/generation mismatch or expired lease on merge")
    merge_params = (args.sha, now, args.task_id, args.sha, args.owner, args.generation, now)

    if not git_mode:
        with write_txn(conn):
            if conn.execute(MERGE_UPDATE_SQL, merge_params).rowcount != 1:
                die("Merge rejected: task not verified at sha or lease mismatch")
            settle_spend(conn, args.task_id, args.sha, cur["milestone_id"], args.credits)
            seq = conn.execute("SELECT merge_seq FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0]
            emit_audit(conn, "task_merged", {"task_id": args.task_id, "commit_sha": args.sha, "merge_seq": seq, "git": False})
        return {"task_id": args.task_id, "merge_seq": seq}

    if cur["verification_mode"] not in GIT_BOUND_MODES:
        die("Git merge requires Git-bound verification of this commit (re-run `verify --require-git`)")
    ensure_branch_not_checked_out(repo_str, args.ff_branch)
    old_sha = read_ref(repo_str, ref_name)
    if old_sha is None:
        die(f"Target branch {ref_name} does not exist in {repo_str}")
    intent_token = uuid.uuid4().hex
    intent_row = (args.task_id, intent_token, common_dir, repo_str, args.ff_branch, old_sha, args.sha, args.credits)
    insert_intent = (
        "INSERT INTO merge_intents (task_id, intent_token, git_common_dir, git_repo, ff_branch, old_sha, new_sha, credits, ref_applied, settled) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )

    if old_sha == args.sha:
        # Branch already at the candidate: settle in one transaction, no Git write needed.
        with write_txn(conn):
            if conn.execute(MERGE_UPDATE_SQL, merge_params).rowcount != 1:
                die("Merge rejected: task not verified at sha or lease mismatch")
            settle_spend(conn, args.task_id, args.sha, cur["milestone_id"], args.credits)
            conn.execute(insert_intent, (*intent_row, 1, 1))
            seq = conn.execute("SELECT merge_seq FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0]
            emit_audit(conn, "task_merged", {"task_id": args.task_id, "commit_sha": args.sha, "merge_seq": seq, "git": True, "ref": ref_name})
        return {"task_id": args.task_id, "merge_seq": seq}

    if not is_ancestor(repo_str, old_sha, args.sha):
        die(f"Candidate {args.sha} is not a fast-forward descendant of {ref_name} ({old_sha})")

    # Txn 1: prove every merge gate passes, then persist the intent (and its audit record) together.
    with write_txn(conn):
        conn.execute("SAVEPOINT sp_precheck_merge;")
        if conn.execute(MERGE_UPDATE_SQL, merge_params).rowcount != 1:
            die("Merge rejected: task not verified at sha or lease mismatch")
        conn.execute("ROLLBACK TO sp_precheck_merge;")
        conn.execute("RELEASE sp_precheck_merge;")
        conn.execute(insert_intent, (*intent_row, 0, 0))
        emit_audit(conn, "merge_intent", {"task_id": args.task_id, "sha": args.sha, "old_sha": old_sha, "git_common_dir": common_dir, "ff_branch": args.ff_branch})

    # Txn 2: hold the writer lock across revalidation AND the reflog-tagged compare-and-swap.
    cas_attempted = False
    cas_refused = False
    conn.execute("BEGIN IMMEDIATE;")
    try:
        now_lock = utc_now()
        if not conn.execute(
            "SELECT 1 FROM merge_intents WHERE task_id = ? AND intent_token = ? AND settled = 0", (args.task_id, intent_token)
        ).fetchone():
            die("Lost merge_intent reservation before CAS")
        conn.execute("DELETE FROM merge_intents WHERE task_id = ? AND intent_token = ?", (args.task_id, intent_token))
        if conn.execute(MERGE_UPDATE_SQL, (args.sha, now_lock, args.task_id, args.sha, args.owner, args.generation, now_lock)).rowcount != 1:
            die("Merge rejected under writer lock: task state or lease changed")
        settle_spend(conn, args.task_id, args.sha, cur["milestone_id"], args.credits)
        conn.execute(insert_intent, (*intent_row, 1, 1))
        seq = conn.execute("SELECT merge_seq FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0]
        emit_audit(conn, "task_merged", {"task_id": args.task_id, "commit_sha": args.sha, "merge_seq": seq, "git": True, "ref": ref_name})

        ensure_branch_not_checked_out(repo_str, args.ff_branch)
        ensure_no_repository_hooks(repo_str)
        cas_attempted = True
        adv = run_git(
            repo_str, "-c", "core.logAllRefUpdates=always", "update-ref", "-m", f"pm_ctl:merge:{intent_token}",
            "--end-of-options", ref_name, args.sha, old_sha,
        )
        if adv.returncode != 0:
            cas_refused = True
            die(f"Compare-and-swap update-ref failed on {ref_name}: the branch moved; rebase, re-verify, and retry")
        conn.execute("COMMIT;")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        if not cas_attempted:
            release_intent(conn, args.task_id, intent_token, "merge rejected before the ref update was attempted")
        elif cas_refused:
            release_intent(conn, args.task_id, intent_token, "compare-and-swap refused; target ref was not moved by this intent")
        # Otherwise the update may have happened (interrupted, or the commit failed after it):
        # keep the reservation so the next `merge` settles or releases it from the evidence.
        raise
    return {"task_id": args.task_id, "merge_seq": seq}


def cmd_merge_release(args: argparse.Namespace) -> int:
    """Release a stuck, unapplied merge reservation. Never moves a Git ref."""
    if args.assert_unapplied and not (args.decided_by and args.reason):
        die("--assert-unapplied requires --decided-by and --reason")
    conn = open_rw(args.db, args.schema)
    try:
        intent = conn.execute("SELECT * FROM merge_intents WHERE task_id = ? AND settled = 0", (args.task_id,)).fetchone()
        if not intent:
            die(f"Task {args.task_id} has no unsettled merge intent")
        ref_name = f"refs/heads/{intent['ff_branch']}"
        tok = str(intent["intent_token"])
        reflog_ok, has_token = inspect_reflog_token(intent["git_repo"], ref_name, tok)
        if int(intent["ref_applied"]) == 1 or has_token:
            die(f"This intent already moved {ref_name}; re-run `merge` with the same arguments to settle it")
        if read_ref(intent["git_repo"], ref_name) == intent["old_sha"]:
            reason = "operator release; branch still at its recorded start"
        elif not reflog_ok:
            if not args.assert_unapplied:
                die(
                    f"Cannot read the reflog of {ref_name} to prove the ref never moved; inspect the repository and, "
                    "if the ref was not advanced by this merge, repeat with --assert-unapplied --decided-by NAME --reason TEXT"
                )
            reason = f"asserted unapplied by {args.decided_by}: {args.reason}"
        else:
            reason = "operator release; token absent from reflog"
        release_intent(conn, args.task_id, tok, reason)
    finally:
        conn.close()
    print(json.dumps({"task_id": args.task_id, "released": True}))
    return 0


def cmd_resolve_escalation(args: argparse.Namespace) -> int:
    if (args.new_model is None) != (args.new_family is None):
        die("--new-model and --new-family must be given together so the task's family cannot go stale")
    if args.cancel and (args.new_tier or args.new_model):
        die("--cancel abandons the task; it cannot also reassign it")
    outcome = "CANCEL" if args.cancel else "REQUEUE"
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            row = conn.execute("SELECT escalation_round FROM tasks WHERE id = ?", (args.task_id,)).fetchone()
            if not row:
                die(f"Unknown task {args.task_id}")
            rnd = int(row["escalation_round"])
            conn.execute(
                """
                INSERT INTO escalation_resolutions (task_id, resolved_round, resolved_by, resolution, outcome, new_tier, new_model, new_family)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (args.task_id, rnd, args.resolved_by, args.resolution, outcome, args.new_tier, args.new_model, args.new_family),
            )
            task = conn.execute("SELECT status, escalation_round FROM tasks WHERE id = ?", (args.task_id,)).fetchone()
            emit_audit(
                conn,
                "escalation_resolved",
                {"task_id": args.task_id, "resolved_round": rnd, "outcome": outcome, "resolved_by": args.resolved_by,
                 "new_model": args.new_model, "new_family": args.new_family, "new_tier": args.new_tier},
            )
    finally:
        conn.close()
    print(json.dumps({"task_id": args.task_id, "escalation_round": int(task["escalation_round"]), "status": task["status"]}))
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (args.task_id,)).fetchone()
            if not row:
                die(f"Unknown task {args.task_id}")
            if row["status"] == "ESCALATED":
                die("Task is ESCALATED; abandon it with `resolve-escalation --cancel` so the decision is recorded")
            conn.execute(
                "UPDATE tasks SET status = 'CANCELLED', lease_owner = NULL, lease_expires_at = NULL, updated_at = ? WHERE id = ?",
                (utc_now(), args.task_id),
            )
            emit_audit(conn, "task_cancelled", {"task_id": args.task_id, "reason": args.reason, "from_status": row["status"]})
    finally:
        conn.close()
    return 0


CHECKPOINT_KIND_BY_STATUS = {
    "PLANNED": "PLAN_APPROVAL",
    "ACTIVE": "STEERING",
    "REVIEW_CHECKPOINT": "STEERING",
    "COMPLETED": "MILESTONE_EXIT",
}


def cmd_checkpoint(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            ms = conn.execute("SELECT status, actual_credits FROM milestones WHERE id = ?", (args.milestone_id,)).fetchone()
            if not ms:
                die(f"Unknown milestone {args.milestone_id}")
            if ms["status"] not in CHECKPOINT_KIND_BY_STATUS:
                die(f"Milestone {args.milestone_id} is {ms['status']}; it takes no further checkpoints")
            kind = args.kind or CHECKPOINT_KIND_BY_STATUS[ms["status"]]
            conn.execute(
                "INSERT INTO checkpoints (milestone_id, kind, milestone_status, decision, decided_by, credits_spent, notes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (args.milestone_id, kind, ms["status"], args.decision, args.decided_by, float(ms["actual_credits"]), args.notes),
            )
            emit_audit(
                conn,
                "checkpoint_recorded",
                {"milestone_id": args.milestone_id, "kind": kind, "milestone_status": ms["status"], "decision": args.decision, "decided_by": args.decided_by},
            )
    finally:
        conn.close()
    print(json.dumps({"milestone_id": args.milestone_id, "kind": kind, "decision": args.decision}))
    return 0


def cmd_milestone_status(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            old = conn.execute("SELECT status FROM milestones WHERE id = ?", (args.milestone_id,)).fetchone()
            if not old:
                die(f"Unknown milestone {args.milestone_id}")
            conn.execute("UPDATE milestones SET status = ? WHERE id = ?", (args.status, args.milestone_id))
            emit_audit(conn, "milestone_status_changed", {"milestone_id": args.milestone_id, "from": old["status"], "status": args.status})
    finally:
        conn.close()
    return 0


def cmd_add_open(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            conn.execute(
                "INSERT INTO opens (id, title, impact, status, target_milestone, closure_experiment) VALUES (?, ?, ?, 'OPEN', ?, ?)",
                (args.id, args.title, args.impact, args.milestone_id, args.experiment),
            )
            emit_audit(conn, "open_added", {"open_id": args.id, "milestone_id": args.milestone_id})
    finally:
        conn.close()
    return 0


def cmd_close_open(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            cur = conn.execute("UPDATE opens SET status = ?, resolution = ? WHERE id = ?", (args.status, args.resolution, args.id))
            if cur.rowcount != 1:
                die(f"Unknown open {args.id}")
            emit_audit(conn, "open_updated", {"open_id": args.id, "status": args.status})
    finally:
        conn.close()
    return 0


def cmd_record_spend(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            ms_id = args.milestone_id
            if args.task_id is not None:
                trow = conn.execute("SELECT milestone_id FROM tasks WHERE id = ?", (args.task_id,)).fetchone()
                if not trow:
                    die(f"Unknown task {args.task_id}")
                if ms_id is not None and ms_id != trow["milestone_id"]:
                    die(f"--milestone-id {ms_id!r} disagrees with task milestone {trow['milestone_id']!r}")
                ms_id = trow["milestone_id"]
            if ms_id is None:
                die("record-spend requires --milestone-id or --task-id")
            existing = conn.execute("SELECT * FROM spend_events WHERE idempotency_key = ?", (args.key,)).fetchone()
            if existing:
                same = (
                    existing["milestone_id"] == ms_id
                    and existing["task_id"] == args.task_id
                    and abs(float(existing["credits"]) - args.credits) <= 1e-9
                )
                if not same:
                    die(f"Conflicting spend key reuse for {args.key!r} with a different milestone, task, or amount")
                replay = True
            else:
                replay = False
                conn.execute(
                    "INSERT INTO spend_events (idempotency_key, milestone_id, task_id, credits, note) VALUES (?, ?, ?, ?, ?)",
                    (args.key, ms_id, args.task_id, args.credits, args.note),
                )
                emit_audit(conn, "spend_recorded", {"key": args.key, "milestone_id": ms_id, "task_id": args.task_id, "credits": args.credits})
    finally:
        conn.close()
    print(json.dumps({"key": args.key, "milestone_id": ms_id, "credits": args.credits, "idempotent_replay": replay}))
    return 0


GOVERNANCE_FLAGS = {
    "allow_record_only_verify": "allow_record_only_verify",
    "require_distinct_family": "require_distinct_family",
    "drift_threshold": "drift_threshold",
    "max_remediation_tasks": "max_remediation_tasks",
}


def cmd_governance_set(args: argparse.Namespace) -> int:
    changes = {col: getattr(args, attr) for attr, col in GOVERNANCE_FLAGS.items() if getattr(args, attr) is not None}
    if not changes:
        die("Nothing to change; pass at least one governance option")
    conn = open_rw(args.db, args.schema)
    try:
        with write_txn(conn):
            before = dict(conn.execute("SELECT * FROM governance_state WHERE id = 1").fetchone())
            assignments = ", ".join(f"{col} = ?" for col in changes)
            conn.execute(
                f"UPDATE governance_state SET {assignments}, updated_at = ? WHERE id = 1",
                (*changes.values(), utc_now()),
            )
            emit_audit(
                conn,
                "governance_changed",
                {"decided_by": args.decided_by, "reason": args.reason,
                 "changes": {col: {"from": before[col], "to": val} for col, val in changes.items()}},
            )
    finally:
        conn.close()
    print(json.dumps({"governance": changes}))
    return 0


def cmd_audit_export(args: argparse.Namespace) -> int:
    if args.audit_log is None:
        die("audit-export requires --audit-log")
    return 0


TIERS = (
    "TIER_PLAN_REVIEW", "TIER_CORE_SYSTEMS", "TIER_BOUNDED_IMPL", "TIER_DRIFT_AUDIT",
    "TIER_MECHANICAL", "TIER_ADVERSARIAL_SEC", "TIER_MECHANICAL_SEC",
)
REVIEWER_TIERS = tuple(t for t in TIERS if t != "TIER_MECHANICAL")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Reference SQLite PM governance controller")
    p.add_argument("--db", type=Path, required=True, help="Ledger file (owner-only, in a directory only you can write)")
    p.add_argument("--audit-log", type=Path, default=None, help="JSONL file that receives exported audit records")
    p.add_argument("--schema", type=Path, default=None, help=f"Schema the ledger must match (default: {DEFAULT_SCHEMA})")
    sub = p.add_subparsers(dest="cmd", required=True)

    s_init = sub.add_parser("init", help="Create a new ledger; refuses an existing path")
    s_init.add_argument("--schema", dest="init_schema", type=Path, default=None)

    s_mig = sub.add_parser("migrate", help="Create a new ledger at --db from an older ledger, which is only read")
    s_mig.add_argument("--from", dest="source", type=Path, required=True)

    sub.add_parser("status")
    sub.add_parser("audit-export", help="Copy audit records not yet exported to --audit-log")

    s_ms = sub.add_parser("add-milestone")
    s_ms.add_argument("--id", required=True, type=arg_text)
    s_ms.add_argument("--seq", type=arg_count, required=True)
    s_ms.add_argument("--title", required=True, type=arg_text)
    s_ms.add_argument("--status", default="PLANNED", choices=["PLANNED", "ACTIVE"])
    s_ms.add_argument("--min-credits", type=arg_count, required=True)
    s_ms.add_argument("--max-credits", type=arg_count, required=True)
    s_ms.add_argument("--ceiling", type=arg_ceiling, default=None)
    s_ms.add_argument("--summary", required=True)

    s_ws = sub.add_parser("add-workstream")
    s_ws.add_argument("--id", required=True, type=arg_text)
    s_ws.add_argument("--name", required=True)
    s_ws.add_argument("--owned-paths", required=True)
    s_ws.add_argument("--primary-tier", required=True)
    s_ws.add_argument("--worktree-dir", required=True)

    s_tk = sub.add_parser("add-task")
    s_tk.add_argument("--id", required=True, type=arg_text)
    s_tk.add_argument("--milestone-id", required=True)
    s_tk.add_argument("--workstream-id", required=True)
    s_tk.add_argument("--title", required=True, type=arg_text)
    s_tk.add_argument("--tier", required=True, choices=TIERS)
    s_tk.add_argument("--model", required=True, type=arg_identity)
    s_tk.add_argument("--family", required=True, type=arg_identity)
    s_tk.add_argument("--remediates-review-id", type=arg_positive, default=None)
    s_tk.add_argument("--replaces-task-id", default=None, help="CANCELLED task whose work this task restarts")
    s_tk.add_argument("--verification-cmd", required=True, type=arg_text)

    s_dep = sub.add_parser("add-dep")
    s_dep.add_argument("--task-id", required=True)
    s_dep.add_argument("--depends-on", required=True)

    s_claim = sub.add_parser("claim")
    s_claim.add_argument("--task-id", required=True)
    s_claim.add_argument("--owner", required=True, type=arg_text)
    s_claim.add_argument("--ttl", type=arg_ttl, default=14400)

    s_rnw = sub.add_parser("renew")
    s_rnw.add_argument("--task-id", required=True)
    s_rnw.add_argument("--owner", required=True)
    s_rnw.add_argument("--generation", type=arg_positive, required=True)
    s_rnw.add_argument("--ttl", type=arg_ttl, default=14400)

    s_fail = sub.add_parser("fail")
    s_fail.add_argument("--task-id", required=True)
    s_fail.add_argument("--owner", required=True)
    s_fail.add_argument("--generation", type=arg_positive, required=True)
    s_fail.add_argument("--stage", required=True, choices=["IMPLEMENT", "VERIFY", "REVIEW"])
    s_fail.add_argument("--reason", required=True)
    s_fail.add_argument("--credits", type=arg_credits, default=0.0)
    s_fail.add_argument("--sha", type=arg_sha, default=None)

    s_ver = sub.add_parser("verify")
    s_ver.add_argument("--task-id", required=True)
    s_ver.add_argument("--owner", required=True)
    s_ver.add_argument("--generation", type=arg_positive, required=True)
    s_ver.add_argument("--sha", required=True, type=arg_sha, help="Full commit object ID of the candidate")
    s_ver.add_argument("--workdir", type=Path, default=Path("."), help="Where to run without --require-git, or the worktree for --in-place")
    s_ver.add_argument("--require-git", action="store_true", help="Bind verification to the commit: run in a fresh export of --sha")
    s_ver.add_argument("--git-repo", type=Path, default=None, help="Repository holding --sha (default: --workdir)")
    s_ver.add_argument("--in-place", action="store_true", help="With --require-git: run in --workdir after checking it is exactly --sha (weaker)")
    s_ver.add_argument("--scratch-dir", type=Path, default=None, help="Parent directory for the temporary export")
    s_ver.add_argument("--record-only", action="store_true", help="Run nothing; record verification done elsewhere (must be enabled)")
    s_ver.add_argument("--evidence", default=None, help="With --record-only: where the external verification result is kept")

    s_rev = sub.add_parser("record-review")
    s_rev.add_argument("--review-key", required=True, type=arg_text)
    s_rev.add_argument("--milestone-id", default=None)
    s_rev.add_argument("--type", required=True, choices=["PROJECT_REALISM", "CROSS_FAMILY_DIFF", "DRIFT_SCOPE_AUDIT", "ADVERSARIAL_SECURITY", "MECHANICAL_SECURITY_SCAN"])
    s_rev.add_argument("--task-id", default=None)
    s_rev.add_argument("--generation", type=arg_positive, default=None)
    s_rev.add_argument("--round", type=arg_count, default=None)
    s_rev.add_argument("--attempt", type=arg_count, default=None)
    s_rev.add_argument("--sha", required=True, type=arg_sha)
    s_rev.add_argument("--covered-seq", type=arg_positive, default=None)
    s_rev.add_argument("--tier", required=True, choices=REVIEWER_TIERS)
    s_rev.add_argument("--model", required=True, type=arg_identity)
    s_rev.add_argument("--family", required=True, type=arg_identity)
    s_rev.add_argument("--verdict", required=True, choices=["PASS", "PASS_WITH_MINOR_NOTES", "CHANGES_REQUIRED"])
    s_rev.add_argument("--p0", type=arg_count, default=0)
    s_rev.add_argument("--p1", type=arg_count, default=0)
    s_rev.add_argument("--credits", type=arg_credits, default=0.0)
    s_rev.add_argument("--report", required=True, type=arg_text)

    s_mrg = sub.add_parser("merge")
    s_mrg.add_argument("--task-id", required=True)
    s_mrg.add_argument("--owner", required=True)
    s_mrg.add_argument("--generation", type=arg_positive, required=True)
    s_mrg.add_argument("--sha", required=True, type=arg_sha)
    s_mrg.add_argument("--git-repo", type=Path, default=None)
    s_mrg.add_argument("--ff-branch", type=arg_branch, default=None)
    s_mrg.add_argument("--credits", type=arg_credits, default=0.0)

    s_rel = sub.add_parser("merge-release", help="Release a stuck merge reservation that never moved the branch")
    s_rel.add_argument("--task-id", required=True)
    s_rel.add_argument("--assert-unapplied", action="store_true", help="Release even though the reflog cannot be read")
    s_rel.add_argument("--decided-by", default=None)
    s_rel.add_argument("--reason", default=None)

    s_esc = sub.add_parser("resolve-escalation")
    s_esc.add_argument("--task-id", required=True)
    s_esc.add_argument("--resolved-by", required=True, type=arg_text)
    s_esc.add_argument("--resolution", required=True, type=arg_text)
    s_esc.add_argument("--cancel", action="store_true", help="Abandon the escalated task instead of re-queuing it")
    s_esc.add_argument("--new-tier", default=None, choices=TIERS)
    s_esc.add_argument("--new-model", default=None, type=arg_identity)
    s_esc.add_argument("--new-family", default=None, type=arg_identity)

    s_can = sub.add_parser("cancel")
    s_can.add_argument("--task-id", required=True)
    s_can.add_argument("--reason", required=True, type=arg_text)

    s_chk = sub.add_parser("checkpoint")
    s_chk.add_argument("--milestone-id", required=True)
    s_chk.add_argument("--decision", required=True, choices=["CONTINUE", "RESCOPE", "PAUSE", "KILL"])
    s_chk.add_argument("--kind", default=None, choices=["PLAN_APPROVAL", "STEERING", "MILESTONE_EXIT"],
                       help="Default follows the milestone's status: PLANNED, ACTIVE/REVIEW_CHECKPOINT, COMPLETED")
    s_chk.add_argument("--decided-by", required=True, type=arg_text)
    s_chk.add_argument("--notes", required=True)

    s_mst = sub.add_parser("milestone-status")
    s_mst.add_argument("--milestone-id", required=True)
    s_mst.add_argument("--status", required=True, choices=["ACTIVE", "REVIEW_CHECKPOINT", "COMPLETED", "DESCOPED"])

    s_opn = sub.add_parser("add-open")
    s_opn.add_argument("--id", required=True, type=arg_text)
    s_opn.add_argument("--title", required=True)
    s_opn.add_argument("--impact", required=True)
    s_opn.add_argument("--milestone-id", required=True)
    s_opn.add_argument("--experiment", required=True)

    s_copn = sub.add_parser("close-open")
    s_copn.add_argument("--id", required=True)
    s_copn.add_argument("--status", default="CLOSED", choices=["CLOSED", "DEFERRED"])
    s_copn.add_argument("--resolution", required=True, type=arg_text)

    s_spd = sub.add_parser("record-spend")
    s_spd.add_argument("--key", required=True, type=arg_text)
    s_spd.add_argument("--milestone-id", default=None, help="Optional with --task-id (taken from the task)")
    s_spd.add_argument("--task-id", default=None)
    s_spd.add_argument("--credits", type=arg_credits, required=True)
    s_spd.add_argument("--note", default="")

    s_gov = sub.add_parser("governance-set", help="Change a ledger-wide policy; the change is audited")
    s_gov.add_argument("--allow-record-only-verify", type=int, choices=[0, 1], default=None)
    s_gov.add_argument("--require-distinct-family", type=int, choices=[0, 1], default=None)
    s_gov.add_argument("--drift-threshold", type=arg_positive, default=None)
    s_gov.add_argument("--max-remediation-tasks", type=arg_positive, default=None)
    s_gov.add_argument("--decided-by", required=True, type=arg_text)
    s_gov.add_argument("--reason", required=True, type=arg_text)
    return p


DISPATCH = {
    "init": cmd_init,
    "migrate": cmd_migrate,
    "status": cmd_status,
    "audit-export": cmd_audit_export,
    "add-milestone": cmd_add_milestone,
    "add-workstream": cmd_add_workstream,
    "add-task": cmd_add_task,
    "add-dep": cmd_add_dep,
    "claim": cmd_claim,
    "renew": cmd_renew,
    "fail": cmd_fail,
    "verify": cmd_verify,
    "record-review": cmd_record_review,
    "merge": cmd_merge,
    "merge-release": cmd_merge_release,
    "resolve-escalation": cmd_resolve_escalation,
    "cancel": cmd_cancel,
    "checkpoint": cmd_checkpoint,
    "milestone-status": cmd_milestone_status,
    "add-open": cmd_add_open,
    "close-open": cmd_close_open,
    "record-spend": cmd_record_spend,
    "governance-set": cmd_governance_set,
}


def flush_audit(args: argparse.Namespace, strict: bool) -> int:
    """Export pending audit records. They stay in the ledger if the log cannot be written."""
    if args.audit_log is None or not args.db.exists():
        return 0
    try:
        export_audit(args.db, args.schema, args.audit_log)
        return 0
    except SystemExit as exc:
        detail = str(exc)
    except (OSError, sqlite3.DatabaseError) as exc:
        detail = str(exc)
    print(
        f"{'error' if strict else 'warning'}: audit records are safe in the ledger but were not exported to "
        f"{args.audit_log}: {detail}",
        file=sys.stderr,
    )
    return 1 if strict else 0


def terminate(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


def main() -> int:
    # Unwind on termination like on Ctrl-C, so an interrupted verification returns the
    # task to IN_PROGRESS and temporary directories are removed.
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, terminate)
    args = build_parser().parse_args()
    args.schema = getattr(args, "init_schema", None) or args.schema or DEFAULT_SCHEMA
    args.db = Path(os.path.abspath(args.db))
    if args.audit_log is not None:
        args.audit_log = Path(os.path.abspath(args.audit_log))
    try:
        rc = DISPATCH[args.cmd](args)
    except sqlite3.IntegrityError as exc:
        print(f"Rejected by a ledger rule: {exc}", file=sys.stderr)
        rc = 1
    except sqlite3.DatabaseError as exc:
        print(f"Ledger error: {exc}", file=sys.stderr)
        rc = 1
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        rc = 1
    finally:
        if args.cmd not in ("status", "audit-export"):
            flush_audit(args, strict=False)
    if args.cmd == "audit-export" and rc == 0:
        rc = flush_audit(args, strict=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
