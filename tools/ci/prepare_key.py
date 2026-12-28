#!/usr/bin/env python3
"""Preparation cache key for tools/ci/vanilla-data.sh and tools/pr_ready.py.

The key is the first 16 hex digits of SHA-256 over a `git ls-files -s`-style listing of the
preparer inputs. Hashes and presence come from the working tree, so an unstaged edit, an
untracked source file, or a deleted tracked source changes the key. A clean checkout still
matches `git ls-files -s` of the same paths.
"""
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
# Keep this list identical to the hosted parity workflow's clean-checkout key.
PATHS = (
    "crates/horizon-prepare",
    "mods/horizon/src/test/java",
    "research-lock.json",
    "tools/ci/vanilla-data.sh",
    "tools/ci/seed_prepared_extras.py",
    "tools/ci/prepare_vanilla_extras.py",
    "tools/ci/preparation_step.py",
    "tools/ci/prepare_key.py",
    "tools/prepare_output.py",
)


def git(root, *arguments, input=None):
    return subprocess.run(["git", *arguments], cwd=root, capture_output=True, check=True,
                          input=input).stdout


def blob_sha(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def worktree_mode(path, fallback):
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        return "120000"
    if fallback in ("100644", "100755"):
        return fallback
    return "100755" if info.st_mode & 0o111 else "100644"


def quoted_paths(root, command, *arguments):
    listing = git(root, command, *arguments).decode("utf-8")
    raw = git(root, command, "-z", *arguments).decode("utf-8").split("\0")
    raw = [entry for entry in raw if entry]
    quoted = listing.splitlines()
    if len(quoted) != len(raw):
        raise RuntimeError("git listed different path counts with and without -z")
    return list(zip(quoted, raw))


def hash_regular_files(root, paths):
    if not paths:
        return {}
    if any("\n" in path for path in paths):
        hashed = {}
        for path in paths:
            hashed[path] = git(root, "hash-object", "--", path).decode("ascii").strip()
        return hashed
    output = git(root, "hash-object", "--stdin-paths", input=("\n".join(paths) + "\n").encode("utf-8"))
    digests = output.decode("ascii").splitlines()
    if len(digests) != len(paths):
        raise RuntimeError("git hash-object returned the wrong number of digests")
    return dict(zip(paths, digests))


def prepare_listing(root=ROOT):
    """Working-tree listing of the preparer inputs, in `git ls-files -s` form."""
    root = Path(root)
    records = {}
    for quoted, raw in quoted_paths(root, "ls-files", "-s", "--", *PATHS):
        meta, quoted_path = quoted.split("\t", 1)
        mode, _sha, stage = meta.split()
        path = raw.split("\t", 1)[1]
        records[path] = (mode, stage, quoted_path)

    for quoted, path in quoted_paths(root, "ls-files", "--others", "--exclude-standard", "--", *PATHS):
        records.setdefault(path, (None, "0", quoted))

    present = []
    regular = []
    for path, (mode, stage, quoted_path) in records.items():
        full = root / path
        if not os.path.lexists(full):
            continue
        present.append((path, mode, stage, quoted_path, full))
        if not stat.S_ISLNK(os.lstat(full).st_mode):
            regular.append(path)

    hashes = hash_regular_files(root, regular)
    lines = []
    for path, mode, stage, quoted_path, full in present:
        if stat.S_ISLNK(os.lstat(full).st_mode):
            digest = blob_sha(os.readlink(full).encode("utf-8"))
            mode = "120000"
        else:
            digest = hashes[path]
            mode = worktree_mode(full, mode)
        lines.append((path, f"{mode} {digest} {stage}\t{quoted_path}\n"))
    lines.sort(key=lambda item: item[0].encode("utf-8"))
    return "".join(line for _path, line in lines)


def prepare_key(root=ROOT):
    return hashlib.sha256(prepare_listing(root).encode("utf-8")).hexdigest()[:16]


if __name__ == "__main__":
    sys.stdout.write(prepare_key() + "\n")
