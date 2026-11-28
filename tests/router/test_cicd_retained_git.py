from __future__ import annotations

import base64
import hashlib
import os
import shutil
import stat
import subprocess
import time

import pytest

from millrace_plus import cicd_retained_git as retained
from millrace_plus import cicd_v2_records as vr
from millrace_plus.cicd_candidates import tree_delta

GIT = shutil.which("git", path=os.defpath)
pytestmark = pytest.mark.skipif(GIT is None, reason="Git fixture requires Git")
REF = "refs/heads/delivery/selected"
AUTHOR = {
    "name": "Candidate Author",
    "email": "author@example.com",
    "timestamp": 1764000000,
    "offset": "+0530",
}
COMMITTER = {
    "name": "CI Operator",
    "email": "operator@example.com",
    "timestamp": 1764000001,
    "offset": "-1000",
}
MESSAGE = "Retained candidate\n\nExact UTF-8 applies: cafés.\n".encode()


def git(repo, *argv, data=None):
    return subprocess.run(
        [GIT, "-C", str(repo), *argv],
        input=data,
        capture_output=True,
        check=True,
        env={
            "PATH": os.defpath,
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Fixture Author",
            "GIT_AUTHOR_EMAIL": "author@example.com",
            "GIT_COMMITTER_NAME": "Fixture Committer",
            "GIT_COMMITTER_EMAIL": "committer@example.com",
        },
        timeout=15,
    ).stdout


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def new_repo(root, object_format="sha1"):
    root.mkdir()
    git(root, "init", "--template=", "--object-format=" + object_format)
    git(root, "config", "core.filemode", "true")
    return root


def commit(root):
    git(root, "add", "--all")
    git(root, "commit", "--no-gpg-sign", "-m", "fixture")
    return git(root, "rev-parse", "HEAD").strip().decode()


def snapshot(root):
    return {
        item.relative_to(root): (
            stat.S_IMODE(item.lstat().st_mode),
            os.readlink(os.fsencode(item)) if item.is_symlink() else item.read_bytes(),
        )
        for item in root.rglob("*")
        if item.is_symlink() or item.is_file()
    }


def fixture(tmp_path, object_format="sha1"):
    tmp_path = tmp_path.resolve()
    donor = new_repo(tmp_path / "donor", object_format)
    work = tmp_path / "command"
    work.mkdir(mode=0o700)
    (donor / "older").write_bytes(b"retained in the parent history\n")
    old = commit(donor)
    (donor / "older").unlink()
    source = {
        "binary": (b"\xff\0old\xfe", 0o644),
        "delete": (b"deleted file", 0o644),
        "nested/stop": (b"remove execution", 0o755),
        "run": (b"add execution", 0o644),
        "unchanged": (b"same", 0o644),
    }
    for name, (content, mode) in source.items():
        path = donor / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)
    link_target = b"../outside-target"
    os.symlink(link_target, os.fsencode(donor / "link"))
    parent = commit(donor)
    payloads = {}

    def manifest(files):
        entries = []
        for path, (content, mode) in sorted(files.items()):
            content_sha = sha(content)
            payloads[content_sha] = content
            entries.append(
                {
                    "path": path,
                    "mode": stat.S_IFREG | mode,
                    "sha256": content_sha,
                    "payload_ref": {
                        "path": "payloads/" + content_sha,
                        "sha256": content_sha,
                    },
                }
            )
        return vr.validate_tree(
            {
                "format": vr.TREE,
                "repository": "millrace/retained",
                "anchor_head": parent,
                "path_policy_ref": {
                    "path": "policy.json",
                    "sha256": sha(b"test policy"),
                },
                "entries": entries,
                "baseline_links": [
                    {
                        "path": "link",
                        "mode": (donor / "link").lstat().st_mode,
                        "sha256": sha(link_target),
                        "target": base64.b64encode(link_target).decode(),
                    }
                ],
            }
        )

    before = manifest(source)
    edited = source | {
        "binary": (b"\0new\x80\xff", 0o644),
        "nested/stop": (source["nested/stop"][0], 0o644),
        "new\tfile": (b"new data", 0o644),
        "run": (source["run"][0], 0o755),
    }
    del edited["delete"]
    after = manifest(edited)
    store = tmp_path / "sealed.git"
    deadline = time.time() + 60
    return (
        donor,
        store,
        work,
        parent,
        old,
        before,
        after,
        tree_delta(before, after),
        (lambda ref: payloads[ref["sha256"]]),
        deadline,
    )


def freeze(parent_import, store, work, before, after, delta, read, deadline):
    return retained.freeze_plan(
        store,
        parent_import,
        base_tree=before,
        candidate_tree=after,
        delta=delta,
        read_payload=read,
        identity={"author": AUTHOR, "committer": COMMITTER},
        message=MESSAGE,
        work=work,
        deadline=deadline,
    )


def raw_commit(plan):
    return (
        f"tree {plan['tree']}\nparent {plan['parent']}\n"
        "author Candidate Author <author@example.com> 1764000000 +0530\n"
        "committer CI Operator <operator@example.com> 1764000001 -1000\n\n"
    ).encode() + MESSAGE


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_retained_commit_after_donor_goes_away(tmp_path, object_format):
    donor, store, work, parent, old, before, after, delta, read, deadline = fixture(
        tmp_path,
        object_format,
    )
    # Neither dirty source, a staged product nor the operator's untracked file
    # belongs to P or the checked retained delta.
    (donor / "unchanged").write_bytes(b"foreign dirty modification")
    (donor / "product").write_bytes(b"foreign staged output")
    git(donor, "add", "product")
    (donor / "notes").write_bytes(b"untracked operator file")
    original = snapshot(donor)
    imported = retained.import_parent(donor, parent, store, work, deadline=deadline)
    assert snapshot(donor) == original
    assert imported["object_format"] == object_format
    assert not (store / "objects/info/alternates").exists()
    assert git(store, "cat-file", "commit", old)
    donor.rename(donor.with_name("unavailable-donor"))

    assert (
        retained.verify_parent(
            store,
            imported,
            before,
            work,
            read,
            deadline=deadline,
        )["parent"]
        == parent
    )
    plan = freeze(imported, store, work, before, after, delta, read, deadline)
    assert plan == freeze(imported, store, work, before, after, delta, read, deadline)
    assert plan["changed_paths"] == [
        "binary",
        "delete",
        "nested/stop",
        "new\tfile",
        "run",
    ]
    frozen = retained.store_state(store)
    initial_entries = retained.store_entries(store)
    assert (
        retained.validate_store_transition(initial_entries, initial_entries, plan, REF)
        == "unchanged"
    )
    assert retained.observe(store, plan, REF, work, deadline=deadline) == "not_applied"
    assert retained.store_state(store) == frozen
    assert retained.execute(store, plan, REF, work, deadline=deadline) == "applied"
    assert (
        retained.validate_store_transition(
            initial_entries, retained.store_entries(store), plan, REF
        )
        == "complete"
    )
    assert git(store, "cat-file", "commit", plan["commit"]) == raw_commit(plan)
    assert plan["commit_bytes_sha256"] == sha(raw_commit(plan))
    assert git(store, "show", plan["commit"] + ":binary") == b"\0new\x80\xff"
    tree = git(store, "ls-tree", "-rz", plan["tree"])
    for mode, path in (("100755", "run"), ("100644", "nested/stop")):
        blob = git(store, "rev-parse", plan["tree"] + ":" + path).strip()
        assert f"{mode} blob ".encode() + blob + b"\t" + path.encode() + b"\0" in tree
    assert all(
        b"\t" + path + b"\0" not in tree for path in (b"delete", b"product", b"notes")
    )
    assert git(store, "show", plan["commit"] + ":link") == b"../outside-target"

    try:
        sealed = retained.seal(store)
        assert sealed["root_mode"] == 0o555
        assert retained.observe(store, plan, REF, work, deadline=deadline) == "applied"
        assert retained.execute(store, plan, REF, work, deadline=deadline) == "applied"
        assert retained.store_state(store) == sealed
    finally:
        # pytest owns this fixture and removes it after the checks.
        store.chmod(0o700)
        for item in store.rglob("*"):
            item.chmod(0o700 if item.is_dir() else 0o600)


def test_refuses_mismatched_manifest_or_scope(tmp_path):
    donor, store, work, parent, old, before, after, delta, read, deadline = fixture(
        tmp_path
    )
    imported = retained.import_parent(donor, parent, store, work, deadline=deadline)
    with pytest.raises(vr.CicdV2Error, match="retained_git_parent_out_of_policy"):
        retained.verify_parent(
            store,
            imported,
            before | {"entries": before["entries"][1:]},
            work,
            read,
            deadline=deadline,
        )
    with pytest.raises(vr.CicdV2Error, match="retained_git_parent_mismatch"):
        retained.verify_parent(
            store,
            imported,
            before | {"anchor_head": old},
            work,
            read,
            deadline=deadline,
        )
    with pytest.raises(vr.CicdV2Error, match="retained_git_payload_mismatch"):
        retained.verify_parent(
            store,
            imported,
            before,
            work,
            lambda _ref: b"corrupt",
            deadline=deadline,
        )
    with pytest.raises(vr.CicdV2Error, match="retained_git_link_changed"):
        freeze(
            imported,
            store,
            work,
            before,
            after | {"baseline_links": []},
            delta,
            read,
            deadline,
        )
    with pytest.raises(vr.CicdV2Error, match="retained_git_tree_mismatch"):
        freeze(
            imported,
            store,
            work,
            before,
            after,
            delta | {"changes": delta["changes"][1:]},
            read,
            deadline,
        )


def test_gitlink_refused(tmp_path):
    donor, store, work, parent, _, before, _, _, read, deadline = fixture(tmp_path)
    git(donor, "update-index", "--add", "--cacheinfo", "160000," + parent + ",module")
    git(donor, "commit", "--no-gpg-sign", "-m", "gitlink")
    head = git(donor, "rev-parse", "HEAD").strip().decode()
    imported = retained.import_parent(donor, head, store, work, deadline=deadline)
    with pytest.raises(vr.CicdV2Error, match="retained_git_gitlink"):
        retained.verify_parent(
            store,
            imported,
            before | {"anchor_head": head},
            work,
            read,
            deadline=deadline,
        )


@pytest.mark.parametrize("interruption", ["object_only", "third_tip", "ref_lock"])
def test_partial_or_conflicting_effect_stays_uncertain(tmp_path, interruption):
    donor, store, work, parent, old, before, after, delta, read, deadline = fixture(
        tmp_path
    )
    imported = retained.import_parent(donor, parent, store, work, deadline=deadline)
    plan = freeze(imported, store, work, before, after, delta, read, deadline)
    initial_entries = retained.store_entries(store)
    if interruption == "object_only":
        assert (
            git(
                store,
                "hash-object",
                "-w",
                "-t",
                "commit",
                "--stdin",
                data=raw_commit(plan),
            )
            .strip()
            .decode()
            == plan["commit"]
        )
    elif interruption == "third_tip":
        git(store, "update-ref", REF, old)
    else:
        lock = store / (REF + ".lock")
        lock.parent.mkdir(parents=True)
        lock.touch()
    observed_entries = retained.store_entries(store)
    if interruption == "object_only":
        assert (
            retained.validate_store_transition(
                initial_entries, observed_entries, plan, REF
            )
            == "object_only"
        )
    else:
        with pytest.raises(vr.CicdV2Error, match="retained_git_store_changed"):
            retained.validate_store_transition(
                initial_entries, observed_entries, plan, REF
            )
    state = retained.store_state(store)
    assert retained.observe(store, plan, REF, work, deadline=deadline) == "uncertain"
    assert retained.execute(store, plan, REF, work, deadline=deadline) == "uncertain"
    assert retained.store_state(store) == state


def test_git_overrides_do_not_redirect_reads_or_writes(tmp_path, monkeypatch):
    donor, store, work, parent, _, before, after, delta, read, deadline = fixture(
        tmp_path
    )
    substitute = new_repo(donor.with_name("unrelated"))
    (substitute / "substitute").write_bytes(b"unrelated")
    commit(substitute)
    original = snapshot(substitute)
    monkeypatch.setenv("GIT_DIR", str(substitute / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(substitute / ".git" / "index"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(substitute / ".git" / "objects"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.bare")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    monkeypatch.setenv("PATH", str(substitute))

    with pytest.raises(vr.CicdV2Error, match="retained_git_ambient"):
        retained.import_parent(
            donor, parent, store, donor / "nested", deadline=deadline
        )
    imported = retained.import_parent(donor, parent, store, work, deadline=deadline)
    plan = freeze(imported, store, work, before, after, delta, read, deadline)
    assert retained.execute(store, plan, REF, work, deadline=deadline) == "applied"
    assert snapshot(substitute) == original

    alternate = store / "objects/info/alternates"
    alternate.write_text(str(substitute / ".git/objects") + "\n")
    with pytest.raises(vr.CicdV2Error, match="retained_git_ambient"):
        retained.observe(store, plan, REF, work, deadline=deadline)


def test_missing_parent_closure_blocks_execution(tmp_path):
    donor, store, work, parent, _, before, after, delta, read, deadline = fixture(
        tmp_path
    )
    imported = retained.import_parent(donor, parent, store, work, deadline=deadline)
    plan = freeze(imported, store, work, before, after, delta, read, deadline)
    next((store / "objects/pack").glob("*.pack")).unlink()
    state = retained.store_state(store)
    assert retained.observe(store, plan, REF, work, deadline=deadline) == "uncertain"
    assert retained.execute(store, plan, REF, work, deadline=deadline) == "uncertain"
    assert retained.store_state(store) == state


def test_refuses_mode_only_change_outside_git_mapping(tmp_path):
    donor, store, work, parent, _, before, _, _, read, deadline = fixture(tmp_path)
    imported = retained.import_parent(donor, parent, store, work, deadline=deadline)
    initial_entries = retained.store_entries(store)
    after = before | {
        "entries": [
            row | {"mode": row["mode"] | stat.S_IXGRP}
            if row["path"] == "binary"
            else row
            for row in before["entries"]
        ],
    }
    with pytest.raises(vr.CicdV2Error, match="retained_git_mode_unrepresentable"):
        freeze(
            imported,
            store,
            work,
            before,
            after,
            tree_delta(before, after),
            read,
            deadline,
        )
    assert retained.store_entries(store) == initial_entries


def test_store_transition_refuses_foreign_or_corrupt_changes(tmp_path):
    donor, store, work, parent, _, before, after, delta, read, deadline = fixture(
        tmp_path
    )
    imported = retained.import_parent(donor, parent, store, work, deadline=deadline)
    plan = freeze(imported, store, work, before, after, delta, read, deadline)
    initial_entries = retained.store_entries(store)
    assert retained.execute(store, plan, REF, work, deadline=deadline) == "applied"
    complete_entries = retained.store_entries(store)
    file_kind, config_mode, config_stamp = initial_entries["config"]
    removal = complete_entries.copy()
    del removal["config"]
    foreign = ("file", 0o444, sha(b"other"))
    for observed in (
        complete_entries | {"refs/heads/other": foreign},
        complete_entries | {"objects/00/" + "0" * 38: foreign},
        complete_entries | {"config": (file_kind, config_mode, sha(b"new config"))},
        complete_entries | {"config": (file_kind, config_mode ^ 0o100, config_stamp)},
        complete_entries | {REF: foreign},
        removal,
    ):
        with pytest.raises(vr.CicdV2Error, match="retained_git_store_changed"):
            retained.validate_store_transition(initial_entries, observed, plan, REF)

    loose_commit = store / "objects" / plan["commit"][:2] / plan["commit"][2:]
    loose_commit.chmod(0o600)
    loose_commit.write_bytes(b"invalid Git object bytes")
    with pytest.raises(vr.CicdV2Error, match="retained_git_store_changed"):
        retained.validate_store_transition(
            initial_entries, retained.store_entries(store), plan, REF
        )
