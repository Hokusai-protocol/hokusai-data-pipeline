# ruff: noqa: ANN101, S608 - self needs no annotation; SQL here takes no outside text
"""Hashed text of a PR's merge-time state, for Rework Risk arm 5 (HOK-3028).

Arm 5 reads the same merge-time state as arms 3 and 4 (``jev_state``: title and
description as at merge, the redacted diff, the same truncation rule). Instead
of asking a model for a judgment, it counts the state's words into fixed hashed
buckets and learns from outcome labels on top.

There is no pretrained encoder. The hash is fixed and has no weights, so
nothing here was trained on any PR and there is no training cutoff to check. A
frozen open encoder was tried first and added less than these counts did on
development repos; see ``docs/arbiter/hok-3028-arm-5.md``.

Raw text is built in memory and never written to disk. The cache holds hashed
counts only. It names repos and is derived from private text, so it stays
outside git.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import scipy.sparse as sp
from sklearn.feature_extraction.text import HashingVectorizer

from src.arbiter import jev_state as js

# --------------------------------------------------------------------------- frozen choices

TEXT_VERSION = "rr-text/0.1.0"
WORD = r"(?u)\b[A-Za-z_][A-Za-z0-9_]+\b"
PATH_WORD = r"(?u)[A-Za-z0-9_]+"
# Block name -> (buckets, longest word sequence counted, word pattern).
BLOCKS: Mapping[str, tuple[int, int, str]] = {
    "prose": (2**18, 2, WORD),  # title and description: words and word pairs
    "paths": (2**16, 1, PATH_WORD),  # each file's path, kind and status
    "added": (2**18, 1, WORD),  # the diff's added lines
    "removed": (2**18, 1, WORD),  # the diff's removed lines
}
WIDTH = sum(buckets for buckets, _, _ in BLOCKS.values())

CACHE_VARIABLE = "HOK3028_ARM5_CACHE"
DEFAULT_CACHE = "~/.hokusai-private/hok-3028-arm5/hashed-text.sqlite"
BLOCK_ROWS = 2048


def frozen_identity() -> dict[str, Any]:
    """Return everything that decides a row's hashed counts."""
    return {
        "text_version": TEXT_VERSION,
        "blocks": {name: list(spec) for name, spec in BLOCKS.items()},
        "state_version": js.STATE_VERSION,
        "diff_budget_chars": js.DIFF_BUDGET_CHARS,
    }


def block_slices() -> dict[str, slice]:
    """Return each block's columns in a hashed row."""
    out, start = {}, 0
    for name, (buckets, _, _) in BLOCKS.items():
        out[name] = slice(start, start + buckets)
        start += buckets
    return out


# --------------------------------------------------------------------------- state to counts


def texts(state: Mapping[str, Any]) -> dict[str, str]:
    """Return the four texts counted from one ``jev_state`` state."""
    change = state["change"]
    added, removed = [], []
    for line in (change.get("diff") or "").split("\n"):
        if line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])
    return {
        "prose": (change.get("title") or "") + "\n" + (change.get("description") or ""),
        "paths": " ".join(
            f"{f['path']} kind_{f['kind']} status_{f['status'].replace(' ', '_')}"
            for f in change.get("files") or ()
        ),
        "added": "\n".join(added),
        "removed": "\n".join(removed),
    }


def _vectorizers() -> dict[str, HashingVectorizer]:
    return {
        name: HashingVectorizer(
            n_features=buckets,
            ngram_range=(1, longest),
            alternate_sign=False,
            norm=None,
            token_pattern=pattern,
            lowercase=True,
        )
        for name, (buckets, longest, pattern) in BLOCKS.items()
    }


def hashed(states: Sequence[Mapping[str, Any]]) -> sp.csr_matrix:
    """Return the hashed counts of each state, one row each, ``WIDTH`` wide."""
    parts = [texts(state) for state in states]
    blocks = [v.transform([p[name] for p in parts]) for name, v in _vectorizers().items()]
    return sp.hstack(blocks, format="csr", dtype=np.float32)


# --------------------------------------------------------------------------- cache


def row_key(repo: str, pr_number: int, merge_sha: str) -> str:
    """Identify one hashed row: a PR under one state version and one text version."""
    return "\x00".join([repo, str(int(pr_number)), merge_sha, js.STATE_VERSION, TEXT_VERSION])


Counts = tuple[np.ndarray, np.ndarray]  # column numbers, counts


class TextCache:
    """Hashed counts by row key in one SQLite file. A null entry marks a row with no state."""

    def __init__(self, path: str | Path | None = None) -> None:
        path = Path(path or os.environ.get(CACHE_VARIABLE, DEFAULT_CACHE)).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._db = sqlite3.connect(path)
        path.chmod(0o600)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS hashed (key TEXT PRIMARY KEY, columns BLOB, counts BLOB)"
        )

    def get(self, keys: Sequence[str]) -> dict[str, Counts | None]:
        found: dict[str, Counts | None] = {}
        for start in range(0, len(keys), 500):
            part = list(keys[start : start + 500])
            marks = ",".join("?" * len(part))
            query = f"SELECT key, columns, counts FROM hashed WHERE key IN ({marks})"
            for key, columns, counts in self._db.execute(query, part):
                found[key] = (
                    None
                    if columns is None
                    else (
                        np.frombuffer(columns, dtype=np.uint32),
                        np.frombuffer(counts, dtype=np.float32),
                    )
                )
        return found

    def put(self, items: Iterable[tuple[str, Counts | None]]) -> None:
        self._db.executemany(
            "INSERT OR REPLACE INTO hashed VALUES (?, ?, ?)",
            [
                (k, None, None)
                if v is None
                else (k, v[0].astype(np.uint32).tobytes(), v[1].astype(np.float32).tobytes())
                for k, v in items
            ],
        )
        self._db.commit()


def matrix_counts(matrix: sp.csr_matrix) -> list[Counts]:
    """Split a hashed matrix into one cache entry per row."""
    return [
        (
            matrix.indices[matrix.indptr[i] : matrix.indptr[i + 1]],
            matrix.data[matrix.indptr[i] : matrix.indptr[i + 1]],
        )
        for i in range(matrix.shape[0])
    ]


# --------------------------------------------------------------------------- rows to counts


def _row_counts(item: tuple[str, str, int, str, str, str]) -> Counts | None:
    """Build one row's state and hash it. Runs in a worker, so raw text never leaves it."""
    corpus_root, repo, number, base_sha, merge_sha, as_of = item
    try:
        built = js.state_for_row(
            corpus_root=Path(corpus_root),
            repo=repo,
            pr_number=number,
            base_sha=base_sha,
            merge_sha=merge_sha,
            as_of=as_of,
        )
    except js.StateUnavailableError:
        return None
    return matrix_counts(hashed([built.state]))[0]


def _blocks(items: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def hash_rows(
    rows: pd.DataFrame,
    *,
    corpus_root: Path,
    cache: TextCache | None = None,
    workers: int = 8,
) -> tuple[sp.csr_matrix, np.ndarray]:
    """Return every row's hashed counts and which rows have a state.

    Rows already in the cache cost nothing. For the rest the state is rebuilt in
    memory from the corpus clone and the private capture, hashed, and only the
    counts are stored. A row with no state gets an empty row and ``False``.
    """
    cache = cache or TextCache()
    keys = [
        row_key(repo, number, sha)
        for repo, number, sha in zip(
            rows["repo"], rows["pr_number"], rows["merge_sha"], strict=True
        )
    ]
    found = cache.get(keys)
    missing = [i for i, key in enumerate(keys) if key not in found]
    if missing:
        todo = rows.iloc[missing]
        bases: dict[tuple[str, int], str] = {}
        for repo, group in todo.groupby("repo"):
            numbers = {int(n) for n in group["pr_number"]}
            for number, sha in js.base_shas(corpus_root, repo, numbers).items():
                bases[(repo, number)] = sha
        items = []
        for i, repo, number, sha, as_of in zip(
            missing, todo["repo"], todo["pr_number"], todo["merge_sha"], todo["as_of"], strict=True
        ):
            base = bases.get((repo, int(number)))
            if base is None:
                found[keys[i]] = None
                cache.put([(keys[i], None)])
                continue
            stamp = as_of.strftime("%Y-%m-%dT%H:%M:%SZ")
            items.append((i, (str(corpus_root), repo, int(number), base, sha, stamp)))
        pool = ProcessPoolExecutor(max_workers=workers) if workers > 1 and items else None
        try:
            for block in _blocks(items, BLOCK_ROWS):
                work = [item for _, item in block]
                counts = (
                    pool.map(_row_counts, work, chunksize=16) if pool else map(_row_counts, work)
                )
                done = [(keys[i], c) for (i, _), c in zip(block, counts, strict=True)]
                cache.put(done)
                found.update(done)
        finally:
            if pool:
                pool.shutdown()
    known = np.array([found.get(key) is not None for key in keys], dtype=bool)
    entries = [found[key] for key, ok in zip(keys, known, strict=True) if ok]
    lengths = np.zeros(len(keys), dtype=np.int64)
    lengths[known] = [len(columns) for columns, _ in entries]
    matrix = sp.csr_matrix(
        (
            np.concatenate([c for _, c in entries]) if entries else np.zeros(0, dtype=np.float32),
            np.concatenate([c for c, _ in entries]) if entries else np.zeros(0, dtype=np.uint32),
            np.concatenate([[0], np.cumsum(lengths)]),
        ),
        shape=(len(rows), WIDTH),
        dtype=np.float32,
    )
    return matrix, known
