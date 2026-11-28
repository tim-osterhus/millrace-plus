"""Deterministic Git plumbing for a settled candidate's retained tree."""

from __future__ import annotations

import base64
import hashlib
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from . import cicd_v2_records as vr

IMPORT = "millrace-plus-cicd-retained-git-import/v1"
PLAN = "millrace-plus-cicd-retained-tree-plan/v1"
MODE_MAPPING = {
    "rule": "owner_execute_bit",
    "regular": "100644",
    "executable": "100755",
    "symlink": "120000",
}
_FORMAT_LENGTH = {"sha1": 40, "sha256": 64}
_CONFIG = b"[core]\n\trepositoryformatversion = %d\n\tbare = true\n"
_STORE_CONFIGS = {
    "sha1": _CONFIG % 0,
    "sha256": _CONFIG % 1 + b"[extensions]\n\tobjectformat = sha256\n",
}
_HEAD = b"ref: refs/heads/millrace-retained-unborn\n"
_AMBIENT = "retained_git_ambient"
_COMMAND = "retained_git_command_failed"
_OBJECT = "retained_git_object_missing"
_STORE_CHANGED = "retained_git_store_changed"
_PLAN_FIELDS = (
    "format",
    "store",
    "parent",
    "tree",
    "commit",
    "object_format",
    "import_sha256",
    "base_tree_sha256",
    "candidate_tree_sha256",
    "delta_sha256",
    "mode_mapping",
    "author",
    "committer",
    "message_b64",
    "commit_bytes_sha256",
    "changed_paths",
)
PayloadReader = Callable[[dict[str, Any]], bytes]
StoreEntries = dict[str, tuple[str, int, str | None]]


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _oid(value: object, object_format: str, code: str) -> str:
    result = vr._revision(value, code)
    if len(result) != _FORMAT_LENGTH[object_format]:
        raise vr.CicdV2Error(code)
    return result


def _remaining(deadline: float) -> float:
    remaining = deadline - time.time()
    if not math.isfinite(remaining) or remaining <= 0:
        raise vr.CicdV2Error("invocation_deadline_expired")
    return remaining


def _directory(path: Path) -> None:
    try:
        if path.resolve(strict=True) == path and path.is_dir():
            return
    except (OSError, RuntimeError) as exc:
        raise vr.CicdV2Error(_AMBIENT) from exc
    raise vr.CicdV2Error(_AMBIENT)


def _private_work(work: Path, metadata: Path) -> None:
    _directory(work)
    if work.is_relative_to(metadata) or metadata.is_relative_to(work):
        raise vr.CicdV2Error(_AMBIENT)
    for scope in (work, *work.parents):
        if os.path.lexists(scope / ".git") or (
            os.path.lexists(scope / "HEAD") and os.path.lexists(scope / "objects")
        ):
            raise vr.CicdV2Error(_AMBIENT)
    if work.stat().st_mode & 0o077 or next(work.iterdir(), None) is not None:
        raise vr.CicdV2Error(_AMBIENT)


def _file(path: Path, *, isolated: bool = True) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise vr.CicdV2Error(_AMBIENT) from exc
    if not stat.S_ISREG(info.st_mode) or (isolated and info.st_nlink != 1):
        raise vr.CicdV2Error(_AMBIENT)
    return info


def _layout(metadata: Path, *, isolated: bool) -> None:
    _directory(metadata)
    _directory(metadata / "objects")
    for name in ("config", "HEAD"):
        _file(metadata / name)
    for name in (
        "commondir",
        "config.worktree",
        "shallow",
        "info/grafts",
        "objects/info/alternates",
        "objects/info/http-alternates",
    ):
        if os.path.lexists(metadata / name):
            raise vr.CicdV2Error(_AMBIENT)
    for path, mode in _store_paths(metadata / "objects", isolated=isolated):
        if stat.S_ISREG(mode) and path.name.endswith(".promisor"):
            raise vr.CicdV2Error(_AMBIENT)


class _Git:
    """Fixed local commands with a deadline, fixed Git and no ambient settings."""

    def __init__(self, metadata: Path, work: Path, deadline: float) -> None:
        _private_work(work, metadata)
        executable = shutil.which("git", path=os.defpath)
        if executable is None:
            raise vr.CicdV2Error("retained_git_unavailable")
        self.metadata = metadata
        self.work = work
        self.deadline = deadline
        self.argv = [
            executable,
            "--no-pager",
            "--git-dir=" + str(metadata),
            "-c",
            "core.hooksPath=" + os.devnull,
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.splitIndex=false",
            "-c",
            "core.commitGraph=false",
            "-c",
            "core.multiPackIndex=false",
            "-c",
            "protocol.allow=never",
        ]
        self.env = {
            "PATH": os.defpath,
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CEILING_DIRECTORIES": str(work.parent),
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_DIR": str(metadata),
            "GIT_INDEX_FILE": str(work / "index"),
        }

    def run(
        self,
        *args: str,
        data: bytes | None = None,
        source: BinaryIO | None = None,
        output: BinaryIO | None = None,
        env: dict[str, str] | None = None,
        code: str = _COMMAND,
        clean_stderr: bool = False,
    ) -> bytes:
        try:
            result = subprocess.run(
                [*self.argv, *args],
                cwd=self.work,
                env=self.env | (env or {}),
                input=data,
                stdin=(source or subprocess.DEVNULL) if data is None else None,
                stdout=output or subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=_remaining(self.deadline),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise vr.CicdV2Error(code) from exc
        if result.returncode != 0 or (clean_stderr and result.stderr):
            raise vr.CicdV2Error(code)
        return result.stdout or b""

    def oid(
        self,
        object_format: str,
        *args: str,
        data: bytes | None = None,
    ) -> str:
        return _oid(
            self.run(*args, data=data).strip().decode("ascii"), object_format, _COMMAND
        )


def _store_format(store: Path) -> str:
    _layout(store, isolated=True)
    raw = (store / "config").read_bytes()
    for object_format, expected in _STORE_CONFIGS.items():
        if raw == expected and (store / "HEAD").read_bytes() == _HEAD:
            return object_format
    raise vr.CicdV2Error(_AMBIENT)


def _store_git(store: Path, work: Path, deadline: float) -> tuple[_Git, str]:
    object_format = _store_format(store)
    for root in ("refs", "logs"):
        # Git may update loose refs. Never open a redirected ref directory or file.
        if os.path.lexists(store / root):
            for _ in _store_paths(store / root):
                pass
    for name in ("packed-refs", "packed-refs.lock"):
        if os.path.lexists(store / name):
            _file(store / name)
    return _Git(store, work, deadline), object_format


def _object_type(git: _Git, oid: str) -> bytes:
    name, kind = (
        git.run(
            "cat-file",
            "--batch-check=%(objectname) %(objecttype)",
            data=oid.encode("ascii") + b"\n",
            code=_OBJECT,
            clean_stderr=True,
        )
        .strip()
        .split(b" ", 1)
    )
    if name != oid.encode("ascii"):
        raise vr.CicdV2Error(_OBJECT)
    return kind


def _closure(git: _Git, oid: str, object_format: str) -> dict[str, Any]:
    git.run(
        "fsck", "--full", "--strict", "--no-reflogs", "--no-dangling", oid, code=_OBJECT
    )
    names = git.run(
        "rev-list",
        "--objects",
        "--no-object-names",
        "--missing=error",
        oid,
        code=_OBJECT,
    ).splitlines()
    identities = sorted(
        _oid(raw.decode("ascii"), object_format, _OBJECT) for raw in names
    )
    if oid not in identities or len(set(identities)) != len(identities):
        raise vr.CicdV2Error(_OBJECT)
    return {
        "objects_sha256": _sha(
            "".join(name + "\n" for name in identities).encode("ascii")
        ),
        "object_count": len(identities),
    }


def import_parent(
    donor_root: Path,
    parent: str,
    store: Path,
    work: Path,
    *,
    deadline: float,
) -> dict[str, Any]:
    """Import the exact parent closure through a self-contained, non-thin pack."""
    _directory(donor_root)
    _directory(store.parent)
    if store.is_relative_to(donor_root) or work.is_relative_to(donor_root):
        raise vr.CicdV2Error(_AMBIENT)
    if os.path.lexists(store):
        raise vr.CicdV2Error("retained_git_store_exists")
    metadata = donor_root / ".git"
    _layout(metadata, isolated=False)
    # Parse this file without entering the donor's config scope, then refuse
    # config sources that could redirect reads or trigger a fetch.
    donor = _Git(metadata, work, deadline)
    config = _donor_config(donor, metadata / "config")
    if any(
        key.startswith((b"include.", b"includeif."))
        or key == b"core.worktree"
        or key.endswith(b".promisor")
        or (
            key.startswith(b"extensions.")
            and key
            not in (
                b"extensions.objectformat",
                b"extensions.refstorage",
            )
        )
        for key in config
    ):
        raise vr.CicdV2Error(_AMBIENT)
    object_format = (
        donor.run("rev-parse", "--show-object-format").strip().decode("ascii")
    )
    if object_format not in _FORMAT_LENGTH:
        raise vr.CicdV2Error(_AMBIENT)
    _oid(parent, object_format, "retained_git_parent_not_commit")
    if _object_type(donor, parent) != b"commit":
        raise vr.CicdV2Error("retained_git_parent_not_commit")

    git = _Git(store, work, deadline)
    with tempfile.TemporaryFile(dir=work) as pack:
        donor.run(
            "pack-objects",
            "--revs",
            "--stdout",
            "--no-use-bitmap-index",
            "--threads=1",
            data=(parent + "\n").encode(),
            output=pack,
            code=_OBJECT,
        )
        try:
            store.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise vr.CicdV2Error("retained_git_store_exists") from exc
        git.run("init", "--bare", "--template=", "--object-format=" + object_format)
        (store / "config").write_bytes(_STORE_CONFIGS[object_format])
        (store / "HEAD").write_bytes(_HEAD)
        pack.seek(0)
        git.run(
            "index-pack",
            "--stdin",
            "--strict",
            "--threads=1",
            source=pack,
            code=_OBJECT,
        )

    closure = _closure(git, parent, object_format)
    all_objects = git.run(
        "cat-file", "--batch-all-objects", "--batch-check=%(objectname)", code=_OBJECT
    )
    if _sha(all_objects) != closure["objects_sha256"]:
        raise vr.CicdV2Error(_OBJECT)
    info = metadata.stat()
    return {
        "format": IMPORT,
        "parent": parent,
        "object_format": object_format,
        "donor": {
            "root": str(donor_root),
            "git_dir": str(metadata),
            "filesystem_identity": {"device": info.st_dev, "inode": info.st_ino},
        },
        "store": str(store),
        **closure,
    }


def _donor_config(git: _Git, path: Path) -> list[bytes]:
    # "config --file" does not need a repository. Keep even its optional Git
    # setup outside the donor by using a deliberately absent explicit Git dir.
    argv = [
        git.argv[0],
        "--git-dir=" + os.devnull,
        "config",
        "--file=" + str(path),
        "--no-includes",
        "--null",
        "--name-only",
        "--list",
    ]
    env = git.env | {"GIT_DIR": os.devnull}
    try:
        raw = subprocess.run(
            argv,
            cwd=git.work,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=_remaining(git.deadline),
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise vr.CicdV2Error(_AMBIENT) from exc
    return raw.lower().split(b"\0")


def _payload(entry: dict[str, Any], read_payload: PayloadReader) -> bytes:
    try:
        raw = read_payload(entry["payload_ref"])
    except OSError as exc:
        raise vr.CicdV2Error("retained_git_payload_mismatch") from exc
    if not isinstance(raw, bytes) or _sha(raw) != entry["sha256"]:
        raise vr.CicdV2Error("retained_git_payload_mismatch")
    return raw


def _mode(entry: dict[str, Any]) -> str:
    return MODE_MAPPING["executable" if entry["mode"] & stat.S_IXUSR else "regular"]


def _blob_oid(raw: bytes, object_format: str) -> str:
    return hashlib.new(object_format, f"blob {len(raw)}\0".encode() + raw).hexdigest()


def _manifest_entries(
    git: _Git,
    tree_id: str,
    manifest: dict[str, Any],
    object_format: str,
    read_payload: PayloadReader,
    *,
    parent: bool,
) -> str:
    mismatch = (
        "retained_git_parent_mismatch" if parent else "retained_git_tree_mismatch"
    )
    outside = "retained_git_parent_out_of_policy" if parent else mismatch
    entries = {entry["path"]: entry for entry in manifest["entries"]}
    links = {link["path"]: link for link in manifest["baseline_links"]}
    paths = entries.keys() | links.keys()
    directories = {
        str(directory)
        for path in paths
        for directory in PurePosixPath(path).parents
        if directory != PurePosixPath(".")
    }
    expected_paths = paths | directories
    listing = git.run("ls-tree", "-r", "-t", "-z", "--full-tree", tree_id)
    seen = set()
    for row in listing.split(b"\0")[:-1]:
        metadata, name = row.split(b"\t", 1)
        mode, kind, oid = metadata.decode("ascii").split(" ")
        if mode == "160000" or kind == "commit":
            raise vr.CicdV2Error("retained_git_gitlink")
        try:
            path = name.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise vr.CicdV2Error(outside) from exc
        if path in seen or path not in expected_paths:
            raise vr.CicdV2Error(outside)
        seen.add(path)
        if path in directories:
            if path in paths or mode != "040000" or kind != "tree":
                raise vr.CicdV2Error(mismatch)
            continue
        _oid(oid, object_format, mismatch)
        if path in entries:
            entry = entries[path]
            if (mode, kind, oid) != (
                _mode(entry),
                "blob",
                _blob_oid(_payload(entry, read_payload), object_format),
            ):
                raise vr.CicdV2Error(mismatch)
        elif (mode, kind) != (MODE_MAPPING["symlink"], "blob") or git.run(
            "cat-file", "blob", oid
        ) != base64.b64decode(links[path]["target"]):
            raise vr.CicdV2Error(mismatch)
    if seen != expected_paths:
        raise vr.CicdV2Error(mismatch)
    return _sha(listing)


def _verify_parent(
    git: _Git,
    object_format: str,
    record: dict[str, Any],
    prior_tree: dict[str, Any],
    read_payload: PayloadReader,
) -> dict[str, Any]:
    code = "retained_git_parent_mismatch"
    parent = _oid(record.get("parent"), object_format, code)
    if (
        record.get("format") != IMPORT
        or record.get("store") != str(git.metadata)
        or record.get("object_format") != object_format
        or prior_tree["anchor_head"] != parent
    ):
        raise vr.CicdV2Error(code)
    if _object_type(git, parent) != b"commit":
        raise vr.CicdV2Error("retained_git_parent_not_commit")
    closure = _closure(git, parent, object_format)
    if any(record.get(key) != value for key, value in closure.items()):
        raise vr.CicdV2Error(code)
    tree = git.oid(object_format, "rev-parse", "--verify", parent + "^{tree}")
    listing_sha256 = _manifest_entries(
        git,
        tree,
        prior_tree,
        object_format,
        read_payload,
        parent=True,
    )
    return {"parent": parent, "parent_tree": tree, "entries_sha256": listing_sha256}


def verify_parent(
    store: Path,
    record: dict[str, Any],
    prior_tree: dict[str, Any],
    work: Path,
    read_payload: PayloadReader,
    *,
    deadline: float,
) -> dict[str, Any]:
    """Verify every tracked parent entry against the retained prior manifest."""
    git, object_format = _store_git(store, work, deadline)
    return _verify_parent(
        git, object_format, record, vr.validate_tree(prior_tree), read_payload
    )


def _identity(value: object) -> tuple[dict[str, Any], str]:
    code = "invalid_retained_git_identity"
    fields = vr._fields(value, ("name", "email", "timestamp", "offset"), code)
    name, email = fields["name"], fields["email"]
    timestamp, offset = fields["timestamp"], fields["offset"]
    if (
        not all(
            isinstance(text, str)
            and text.strip() == text
            and re.fullmatch(r"[^<>\x00-\x1f\x7f]+", text)
            for text in (name, email)
        )
        or type(timestamp) is not int
        or not 0 <= timestamp <= 2**63 - 1
        or not isinstance(offset, str)
        or not re.fullmatch(r"[+-](?:[01]\d|2[0-3])[0-5]\d", offset)
    ):
        raise vr.CicdV2Error(code)
    return fields, f"{name} <{email}> {timestamp} {offset}"


def _message(raw: bytes) -> bytes:
    code = "invalid_retained_git_message"
    if not isinstance(raw, bytes) or not raw.endswith(b"\n") or b"\0" in raw:
        raise vr.CicdV2Error(code)
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise vr.CicdV2Error(code) from exc
    return raw


def _commit_bytes(plan: dict[str, Any], message: bytes) -> bytes:
    _, author = _identity(plan["author"])
    _, committer = _identity(plan["committer"])
    try:
        return (
            f"tree {plan['tree']}\nparent {plan['parent']}\n"
            f"author {author}\ncommitter {committer}\n\n"
        ).encode() + _message(message)
    except UnicodeEncodeError as exc:
        raise vr.CicdV2Error("invalid_retained_git_identity") from exc


def _verify_identity(git: _Git, kind: str, value: object) -> dict[str, Any]:
    fields, expected = _identity(value)
    code = "invalid_retained_git_identity"
    actual = git.run(
        "var",
        f"GIT_{kind}_IDENT",
        env={
            f"GIT_{kind}_NAME": fields["name"],
            f"GIT_{kind}_EMAIL": fields["email"],
            f"GIT_{kind}_DATE": f"@{fields['timestamp']} {fields['offset']}",
        },
        code=code,
    )
    if actual != (expected + "\n").encode():
        raise vr.CicdV2Error(code)
    return fields


def _changed_paths(
    base_tree: dict[str, Any],
    candidate_tree: dict[str, Any],
    delta: dict[str, Any],
) -> list[dict[str, Any]]:
    mismatch = "retained_git_tree_mismatch"
    before = {entry["path"]: entry for entry in base_tree["entries"]}
    after = {entry["path"]: entry for entry in candidate_tree["entries"]}
    changes = [
        {"path": path, "before": before.get(path), "after": after.get(path)}
        for path in sorted(before.keys() | after.keys())
        if before.get(path) != after.get(path)
    ]
    if (
        delta["base_tree_sha256"] != vr.digest(base_tree)
        or delta["candidate_tree_sha256"] != vr.digest(candidate_tree)
        or changes != delta["changes"]
    ):
        raise vr.CicdV2Error(mismatch)
    for change in changes:
        old, new = change["before"], change["after"]
        if (
            old is not None
            and new is not None
            and old["mode"] != new["mode"]
            and old["sha256"] == new["sha256"]
            and _mode(old) == _mode(new)
        ):
            raise vr.CicdV2Error("retained_git_mode_unrepresentable")
    return changes


def _write_tree(
    git: _Git,
    parent: str,
    changes: list[dict[str, Any]],
    object_format: str,
    read_payload: PayloadReader,
) -> str:
    try:
        git.run("read-tree", parent)
        removed, added = [], []
        for change in changes:
            name = change["path"].encode("utf-8")
            entry = change["after"]
            if entry is None:
                removed.append(b"0 " + b"0" * len(parent) + b"\t" + name + b"\0")
            else:
                raw = _payload(entry, read_payload)
                blob = git.oid(
                    object_format,
                    "hash-object",
                    "-w",
                    "--no-filters",
                    "--stdin",
                    data=raw,
                )
                added.append(f"{_mode(entry)} {blob}\t".encode() + name + b"\0")
        git.run("update-index", "-z", "--index-info", data=b"".join(removed + added))
        return git.oid(object_format, "write-tree")
    finally:
        (git.work / "index").unlink(missing_ok=True)


def freeze_plan(
    store: Path,
    record: dict[str, Any],
    *,
    base_tree: dict[str, Any],
    candidate_tree: dict[str, Any],
    delta: dict[str, Any],
    read_payload: PayloadReader,
    identity: dict[str, Any],
    message: bytes,
    work: Path,
    deadline: float,
) -> dict[str, Any]:
    """Prepare tree objects and freeze the exact unsigned commit before approval."""
    git, object_format = _store_git(store, work, deadline)
    if base_tree.get("baseline_links") != candidate_tree.get("baseline_links"):
        raise vr.CicdV2Error("retained_git_link_changed")
    delta = vr.validate_delta(delta)
    for link in base_tree.get("baseline_links", []):
        for change in delta["changes"]:
            path, target = change["path"], link["path"]
            if vr._within(path, target) or vr._within(target, path):
                raise vr.CicdV2Error("retained_git_link_changed")
    base_tree = vr.validate_tree(base_tree)
    candidate_tree = vr.validate_tree(candidate_tree)
    if any(
        base_tree[key] != candidate_tree[key]
        for key in ("anchor_head", "repository", "path_policy_ref")
    ):
        raise vr.CicdV2Error("retained_git_tree_mismatch")
    parent = _verify_parent(git, object_format, record, base_tree, read_payload)[
        "parent"
    ]
    deltas = _changed_paths(base_tree, candidate_tree, delta)
    fields = vr._fields(
        identity, ("author", "committer"), "invalid_retained_git_identity"
    )
    author = _verify_identity(git, "AUTHOR", fields["author"])
    committer = _verify_identity(git, "COMMITTER", fields["committer"])
    message = _message(message)
    tree = _write_tree(git, parent, deltas, object_format, read_payload)
    _manifest_entries(
        git, tree, candidate_tree, object_format, read_payload, parent=False
    )
    plan = {
        "format": PLAN,
        "store": str(store),
        "parent": parent,
        "tree": tree,
        "object_format": object_format,
        "import_sha256": vr.digest(record),
        "base_tree_sha256": delta["base_tree_sha256"],
        "candidate_tree_sha256": delta["candidate_tree_sha256"],
        "delta_sha256": vr.digest(delta),
        "mode_mapping": dict(MODE_MAPPING),
        "author": author,
        "committer": committer,
        "message_b64": base64.b64encode(message).decode("ascii"),
        "changed_paths": [change["path"] for change in deltas],
    }
    raw = _commit_bytes(plan, message)
    return plan | {
        "commit_bytes_sha256": _sha(raw),
        "commit": git.oid(
            object_format, "hash-object", "-t", "commit", "--stdin", data=raw
        ),
    }


def _planned_bytes(
    git: _Git, plan: dict[str, Any], object_format: str, ref: str
) -> bytes:
    code = "retained_git_commit_changed"
    vr._record(plan, _PLAN_FIELDS, PLAN, code)
    if (
        plan["store"] != str(git.metadata)
        or plan["object_format"] != object_format
        or plan["mode_mapping"] != MODE_MAPPING
        or not isinstance(ref, str)
        or not ref.startswith("refs/heads/")
    ):
        raise vr.CicdV2Error(code)
    git.run("check-ref-format", ref, code=code)
    for key in ("parent", "tree", "commit"):
        _oid(plan[key], object_format, code)
    try:
        message = base64.b64decode(plan["message_b64"], validate=True)
    except (TypeError, ValueError) as exc:
        raise vr.CicdV2Error(code) from exc
    if base64.b64encode(message).decode("ascii") != plan["message_b64"]:
        raise vr.CicdV2Error(code)
    raw = _commit_bytes(plan, message)
    if (
        _sha(raw) != plan["commit_bytes_sha256"]
        or git.oid(
            object_format,
            "hash-object",
            "-t",
            "commit",
            "--stdin",
            data=raw,
        )
        != plan["commit"]
    ):
        raise vr.CicdV2Error(code)
    return raw


def _observe(
    git: _Git, plan: dict[str, Any], ref: str, raw: bytes, object_format: str
) -> str:
    if any(
        os.path.lexists(git.metadata / lock)
        for lock in ("HEAD.lock", "packed-refs.lock", ref + ".lock")
    ):
        return "uncertain"
    listing = git.run(
        "for-each-ref",
        "--format=%(refname) %(objectname) %(symref)",
        clean_stderr=True,
    )
    commit = plan["commit"]
    kind = _object_type(git, commit)
    if not listing and kind == b"missing" and not os.path.lexists(git.metadata / ref):
        if (
            _object_type(git, plan["parent"]) != b"commit"
            or _object_type(git, plan["tree"]) != b"tree"
        ):
            return "uncertain"
        # Verify both prerequisite closures before any possible write.
        _closure(git, plan["parent"], object_format)
        git.run(
            "fsck",
            "--full",
            "--strict",
            "--no-reflogs",
            "--no-dangling",
            plan["tree"],
            code=_OBJECT,
        )
        return "not_applied"
    if (
        listing != f"{ref} {commit} \n".encode()
        or kind != b"commit"
        or git.run("cat-file", "commit", commit) != raw
    ):
        return "uncertain"
    _closure(git, commit, object_format)
    return "applied"


def observe(
    store: Path,
    plan: dict[str, Any],
    ref: str,
    work: Path,
    *,
    deadline: float,
) -> str:
    """Inspect the saved effect only from the isolated store."""
    git, object_format = _store_git(store, work, deadline)
    raw = _planned_bytes(git, plan, object_format, ref)
    try:
        return _observe(git, plan, ref, raw, object_format)
    except (OSError, vr.CicdV2Error):
        return "uncertain"


def execute(
    store: Path,
    plan: dict[str, Any],
    ref: str,
    work: Path,
    *,
    deadline: float,
) -> str:
    """Write the approved commit and create its one exact ref; replay is read-only."""
    git, object_format = _store_git(store, work, deadline)
    raw = _planned_bytes(git, plan, object_format, ref)
    try:
        status = _observe(git, plan, ref, raw, object_format)
        if status != "not_applied":
            return status
        commit = git.oid(
            object_format,
            "hash-object",
            "-t",
            "commit",
            "-w",
            "--stdin",
            data=raw,
        )
        if commit != plan["commit"]:
            raise vr.CicdV2Error("retained_git_commit_changed")
        git.run(
            "update-ref",
            "--stdin",
            data=f"option no-deref\ncreate {ref} {commit}\n".encode(),
        )
        return _observe(git, plan, ref, raw, object_format)
    except (OSError, vr.CicdV2Error):
        return "uncertain"


def _walk_error(exc: OSError) -> None:
    raise exc


def _store_paths(
    root: Path,
    *,
    isolated: bool = True,
) -> Iterator[tuple[Path, int]]:
    _directory(root)
    for parent, directories, files in os.walk(root, onerror=_walk_error):
        for name in sorted(directories):
            path = Path(parent) / name
            mode = path.lstat().st_mode
            if not stat.S_ISDIR(mode):
                raise vr.CicdV2Error(_AMBIENT)
            yield path, mode
        for name in sorted(files):
            path = Path(parent) / name
            yield path, _file(path, isolated=isolated).st_mode


def store_entries(store: Path) -> StoreEntries:
    """Capture path, kind, permission mode and content digest of the bare store."""
    _store_format(store)
    entries: StoreEntries = {
        ".": ("directory", stat.S_IMODE(store.stat().st_mode), None)
    }
    for path, mode in _store_paths(store):
        kind, stamp = "directory", None
        if stat.S_ISREG(mode):
            kind = "file"
            with path.open("rb") as stream:
                stamp = hashlib.file_digest(stream, "sha256").hexdigest()
        entries[str(path.relative_to(store))] = (kind, stat.S_IMODE(mode), stamp)
    return dict(sorted(entries.items()))


def store_state(store: Path) -> dict[str, Any]:
    """Fingerprint the entire bare store, including raw refs and objects."""
    entries = store_entries(store)
    _, root_mode, _ = entries.pop(".")
    return {
        "root_mode": root_mode,
        "entries_sha256": vr.digest(
            [(path, mode, stamp) for path, (_, mode, stamp) in entries.items()]
        ),
        "entry_count": len(entries),
    }


def _matches_loose_commit(
    plan: dict[str, Any],
    path: Path,
    stamp: str | None,
) -> bool:
    message = base64.b64decode(plan["message_b64"], validate=True)
    raw = _commit_bytes(plan, message)
    expected = f"commit {len(raw)}\0".encode() + raw
    _file(path)
    with path.open("rb") as stream:
        # A Git zlib representation fits comfortably within this bound.
        packed = stream.read(2 * len(expected) + 1024)
        if stream.read(1) or _sha(packed) != stamp:
            return False
    decompressor = zlib.decompressobj()
    return (
        decompressor.decompress(packed, len(expected) + 1) == expected
        and decompressor.eof
        and not decompressor.unused_data
        and _sha(raw) == plan["commit_bytes_sha256"]
        and hashlib.new(plan["object_format"], expected).hexdigest() == plan["commit"]
    )


def validate_store_transition(
    before: StoreEntries,
    after: StoreEntries,
    plan: dict[str, Any],
    ref: str,
) -> str:
    """Check that execution touched only its approved commit and create-only ref."""
    if any(after.get(path) != facts for path, facts in before.items()):
        raise vr.CicdV2Error(_STORE_CHANGED)
    added = after.keys() - before.keys()
    if not added:
        return "unchanged"
    object_format = vr._enum(plan["object_format"], _FORMAT_LENGTH, _STORE_CHANGED)
    commit = _oid(plan["commit"], object_format, _STORE_CHANGED)
    object_path = f"objects/{commit[:2]}/{commit[2:]}"
    root = Path(vr._absolute(plan["store"], _STORE_CHANGED))
    ref = vr._relative(ref, _STORE_CHANGED)
    if not ref.startswith("refs/heads/") or object_path not in added:
        raise vr.CicdV2Error(_STORE_CHANGED)
    new_files = {object_path}
    if ref in added:
        new_files.add(ref)
        if after[ref][0] != "file" or after[ref][2] != _sha((commit + "\n").encode()):
            raise vr.CicdV2Error(_STORE_CHANGED)
    new_dirs = {
        str(directory)
        for path in new_files
        for directory in PurePosixPath(path).parents
        if str(directory) not in before
    }
    if (
        added != new_files | new_dirs
        or any(after[path][0] != "directory" for path in new_dirs)
        or after[object_path][0] != "file"
    ):
        raise vr.CicdV2Error(_STORE_CHANGED)
    try:
        exact = _matches_loose_commit(plan, root / object_path, after[object_path][2])
    except (OSError, ValueError, zlib.error) as exc:
        raise vr.CicdV2Error(_STORE_CHANGED) from exc
    if not exact:
        raise vr.CicdV2Error(_STORE_CHANGED)
    return "complete" if ref in new_files else "object_only"


def seal(store: Path) -> dict[str, Any]:
    """Make the verified job-owned object store read-only for handoff."""
    _store_format(store)
    entries = list(_store_paths(store))
    if any(path.name.endswith(".lock") for path, _ in entries):
        raise vr.CicdV2Error(_AMBIENT)
    for path, mode in entries:
        path.chmod(0o555 if stat.S_ISDIR(mode) else 0o444)
    store.chmod(0o555)
    return store_state(store)
