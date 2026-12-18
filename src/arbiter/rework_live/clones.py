# ruff: noqa: ANN101, ANN102 - self and cls need no annotation
"""Warm blobless clones of public repositories, and their history indexes.

The history and author columns need the default branch's full commit history,
so each repository is cloned once with ``--filter=blob:none`` (commits and
trees, no file contents) and fetched again on each request. Blobs for the
PR's changed files are fetched on demand when the diff is read.

One process-wide lock per repository serializes git on its clone; a file lock
does the same across processes sharing the directory. The index of the
default branch is kept for the most recent tips, since rebuilding it reads the
whole history.
"""

from __future__ import annotations

import base64
import fcntl
import os
import shutil
import subprocess
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from src.arbiter.rework_live.features import HistoryIndex, build_history_index
from src.arbiter.rework_live.github import SHA_PATTERN, parse_repo

ROOT_VARIABLE = "REWORK_RISK_CLONE_ROOT"
DEFAULT_ROOT = "/tmp/rework-risk-clones"  # noqa: S108 - a cache, safe to lose
CLONE_TIMEOUT_SECONDS = float(os.getenv("REWORK_RISK_CLONE_TIMEOUT_SECONDS", "300"))
FETCH_TIMEOUT_SECONDS = float(os.getenv("REWORK_RISK_FETCH_TIMEOUT_SECONDS", "120"))
INDEXES_KEPT = int(os.getenv("REWORK_RISK_INDEXES_KEPT", "2"))


class CloneError(RuntimeError):
    """Cloning or fetching failed. ``code`` is safe to return."""

    def __init__(self, code: str, *, retryable: bool) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def _run(
    args: list[str],
    timeout: float,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> bytes:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
        **(extra_env or {}),
    }
    try:
        done = subprocess.run(  # noqa: S603 - fixed git argv, no shell
            ["git", *args],  # noqa: S607 - git from the image's PATH
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise CloneError("clone_timeout", retryable=True) from error
    if done.returncode != 0:
        raise CloneError("clone_failed", retryable=True)
    return done.stdout


class CloneCache:
    """Bare blobless clones under one directory, one per repository."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root or os.getenv(ROOT_VARIABLE, DEFAULT_ROOT))
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._indexes: OrderedDict[tuple[str, str], HistoryIndex] = OrderedDict()
        self._index_guard = threading.Lock()

    def git_dir(self, repo: str) -> Path:
        owner, name = parse_repo(repo)
        return self.root / f"{owner.lower()}__{name.lower()}.git"

    @contextmanager
    def locked(self, repo: str) -> Iterator[Path]:
        """Hold the repository's clone for one scoring step."""
        with self._locks_guard:
            lock = self._locks.setdefault(repo.lower(), threading.Lock())
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        git_dir = self.git_dir(repo)
        with lock, open(git_dir.with_suffix(".lock"), "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield git_dir

    def _auth_env(self) -> dict[str, str] | None:
        """Git config for the first clone only. Public clones need none."""
        return None

    def _after_clone(self, git_dir: Path) -> None:
        """Run once a new clone exists, before the first fetch. Later fetches read its config."""

    def refresh(self, repo: str, git_dir: Path, branches: Iterable[str], pr_number: int) -> None:
        """Clone if needed, then fetch the named branches and the PR's head."""
        owner, name = parse_repo(repo)
        url = f"https://github.com/{owner}/{name}.git"
        if not (git_dir / "HEAD").exists():
            shutil.rmtree(git_dir, ignore_errors=True)
            _run(
                ["clone", "--bare", "--filter=blob:none", "--no-tags", url, str(git_dir)],
                CLONE_TIMEOUT_SECONDS,
                extra_env=self._auth_env(),
            )
            self._after_clone(git_dir)
        _run(
            [
                "-C",
                str(git_dir),
                "fetch",
                "--filter=blob:none",
                "--no-tags",
                "--force",
                url,
                *(f"+refs/heads/{b}:refs/heads/{b}" for b in dict.fromkeys(branches)),
                f"+refs/pull/{pr_number}/head:refs/pull/{pr_number}/head",
            ],
            FETCH_TIMEOUT_SECONDS,
        )

    def rev(self, git_dir: Path, ref: str) -> str:
        sha = _run(["-C", str(git_dir), "rev-parse", "--verify", f"{ref}^{{commit}}"], 30)
        value = sha.decode().strip()
        if not SHA_PATTERN.fullmatch(value):
            raise CloneError("clone_failed", retryable=True)
        return value

    def has_commit(self, git_dir: Path, sha: str) -> bool:
        try:
            _run(["-C", str(git_dir), "cat-file", "-e", f"{sha}^{{commit}}"], 30)
        except CloneError:
            return False
        return True

    def merge_base(self, git_dir: Path, left: str, right: str) -> str | None:
        try:
            value = _run(["-C", str(git_dir), "merge-base", left, right], 60).decode().strip()
        except CloneError:
            return None
        return value if SHA_PATTERN.fullmatch(value) else None

    def prefetch_diff(self, git_dir: Path, base: str, head: str) -> None:
        """Fetch the changed files' blobs in one batch, before features and the reader read them.

        A failed prefetch is not an error here: the reads that follow fetch
        what is still missing, or fail with their own errors.
        """
        try:
            subprocess.run(  # noqa: S603 - fixed git argv, no shell
                ["git", "-C", str(git_dir), "diff", "--no-renames", "--no-ext-diff",  # noqa: S607
                 "--no-textconv", "-p", base, head],
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=FETCH_TIMEOUT_SECONDS,
                check=False,
            )  # fmt: skip
        except subprocess.TimeoutExpired as error:
            raise CloneError("clone_timeout", retryable=True) from error

    def index(self, repo: str, git_dir: Path, tip: str) -> HistoryIndex:
        """Return the history index at ``tip``, built once and kept for the latest tips."""
        key = (repo.lower(), tip)
        with self._index_guard:
            found = self._indexes.get(key)
            if found is not None:
                self._indexes.move_to_end(key)
                return found
        built = build_history_index(git_dir, tip)
        with self._index_guard:
            self._indexes[key] = built
            for old in [k for k in self._indexes if k[0] == key[0] and k != key]:
                del self._indexes[old]  # an older tip of the same repo is never needed again
            while len(self._indexes) > INDEXES_KEPT:
                self._indexes.popitem(last=False)
        return built


class PrivateCloneCache(CloneCache):
    """A clone of one private repository, for one score job only (HOK-3734).

    It lives in its own new directory and ``close`` deletes it, so no private
    code outlives the job, and no other job or repo can reach it. Git reads with
    the installation's short-lived, single-repo token: the first clone gets it
    through the environment, never the command line, and the clone's own config
    then keeps it so that fetches, and git fetching file contents on demand, work
    while the job runs.
    """

    def __init__(self, token: str) -> None:
        super().__init__(Path(tempfile.mkdtemp(prefix="rework-risk-private-")))
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        self._header = f"Authorization: Basic {basic}"

    def _auth_env(self) -> dict[str, str]:
        return {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
            "GIT_CONFIG_VALUE_0": self._header,
        }

    def _after_clone(self, git_dir: Path) -> None:
        config = git_dir / "config"
        with open(config, "a") as handle:
            handle.write(f'[http "https://github.com/"]\n\textraheader = {self._header}\n')
        config.chmod(0o600)

    def close(self) -> None:
        """Delete the clone and everything built from it."""
        shutil.rmtree(self.root, ignore_errors=True)
        with self._index_guard:
            self._indexes.clear()
