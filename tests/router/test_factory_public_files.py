"""Factory admits exact public baseline files without granting a write path."""

from __future__ import annotations

import hashlib
from copy import deepcopy
from types import SimpleNamespace

import pytest
from factory_support import close, provision
from public_runtime_support import runtime as runtime
from test_cicd_v2_records import REASON, config

from millrace_plus import check_contracts as cc
from millrace_plus import cicd_v2_records as records
from millrace_plus import factory_runtime
from millrace_plus.cicd_candidates import (
    _tree,
    apply_delta,
    retain_candidate_payloads,
    tree_delta,
)
from millrace_plus.cicd_records import CicdError
from millrace_plus.cicd_source import snapshot_policy
from millrace_plus.factory_candidate import capture_tree

PUBLIC_FILES = {
    "frontend/.npmrc": b"engine-strict=true\n",
    "src/credentials.py": b'"""Public fixture implementation module."""\n',
}


def _pin(path, raw):
    return {"source_path": path, "sha256": hashlib.sha256(raw).hexdigest()}


def _config_with_pins(mode="factory"):
    value = config()
    value["source_policy"].update(
        mode=mode,
        immutable_public_files={
            "anchor_head": "a" * 40,
            "entries": [_pin(path, raw) for path, raw in PUBLIC_FILES.items()],
        },
    )
    return value


def test_immutable_public_pins_do_not_authorize_standalone_or_structural_repair():
    selected = _config_with_pins()
    assert records.validate_config(selected) == selected

    with pytest.raises(records.CicdV2Error, match="invalid_source_policy"):
        records.validate_config(_config_with_pins("standalone"))

    selected["repair_paths"] = ["src/credentials.py"]
    with pytest.raises(records.CicdV2Error, match="invalid_repair_paths"):
        records.validate_config(selected)


@pytest.mark.parametrize("path", [".git/config", cc.OWNER_MARKER])
def test_immutable_public_pins_cannot_name_git_or_owner_paths(path):
    selected = _config_with_pins()
    selected["source_policy"]["immutable_public_files"]["entries"] = [
        _pin(path, b"fixture bytes"),
    ]
    with pytest.raises(records.CicdV2Error, match="invalid_source_policy"):
        records.validate_config(selected)


@pytest.mark.parametrize("surface", ["environment_paths", "product_paths"])
def test_immutable_public_pins_remain_source(surface):
    selected = _config_with_pins()
    path_policy = cc.parse(cc.stock_path_policy())
    path_policy["rules"].append(
        {"surface": surface, "prefixes": ["frontend"], **REASON}
    )
    path_policy_ref = cc.make_ref("path-policy.json", cc.encode(path_policy))
    selected["path_policy_ref"] = path_policy_ref
    for command in selected["commands"]:
        command["path_policy_ref"] = path_policy_ref

    with pytest.raises(records.CicdV2Error, match="path_policy_masks_source"):
        records.validate_config(selected, policy=cc.validate_path_policy(path_policy))


def test_immutable_public_baseline_captures_both_lanes_and_refuses_drift(runtime):
    fixture = provision(
        runtime,
        extra_files=PUBLIC_FILES,
        immutable_public_paths=tuple(PUBLIC_FILES),
    )
    home = factory_runtime.Home(fixture.home)
    public_config = fixture.val / "frontend/.npmrc"
    public_module = fixture.dev / "src/credentials.py"
    renamed_config = public_config.with_name("npm-config.txt")
    new_sensitive_path = fixture.dev / "src/secret-example.py"
    new_sensitive_bytes = b"# unapproved fixture source\n"
    try:
        validation = _tree(home.ci, fixture.val)
        development = capture_tree(home, fixture.dev)
        for tree in (validation, development):
            assert tree["anchor_head"] == fixture.head
            entries = {row["path"]: row for row in tree["entries"]}
            for path, raw in PUBLIC_FILES.items():
                assert entries[path]["sha256"] == hashlib.sha256(raw).hexdigest()
                payload = home.ci.resolve_ref(entries[path]["payload_ref"])
                assert payload.read_bytes() == raw

        removed = validation | {
            "entries": [
                row for row in validation["entries"] if row["path"] != "frontend/.npmrc"
            ],
        }
        with pytest.raises(
            records.CicdV2Error, match="structural_delta_path_forbidden"
        ):
            tree_delta(validation, removed)
        pinned_entry = next(
            row for row in validation["entries"] if row["path"] == "frontend/.npmrc"
        )
        deletion = {
            "format": records.DELTA,
            "base_tree_sha256": records.tree_digest(validation),
            "candidate_tree_sha256": records.tree_digest(removed),
            "changes": [
                {"path": "frontend/.npmrc", "before": pinned_entry, "after": None},
            ],
        }
        with pytest.raises(
            records.CicdV2Error, match="structural_delta_path_forbidden"
        ):
            apply_delta(fixture.val, deletion, home.ci.workspace)
        assert public_config.read_bytes() == PUBLIC_FILES["frontend/.npmrc"]

        alternate = SimpleNamespace(
            config=deepcopy(home.ci.config),
            policy=home.ci.policy,
            workspace=home.ci.workspace,
        )
        alternate_pins = alternate.config["source_policy"]["immutable_public_files"]
        alternate_pins["anchor_head"] = "a" * 40
        with pytest.raises(CicdError, match="immutable_public_anchor_mismatch"):
            retain_candidate_payloads(
                alternate, fixture.val, snapshot_policy(fixture.val, alternate.policy)
            )
        alternate_pins["anchor_head"] = fixture.head

        public_config.write_bytes(b"engine-strict=false\n")
        with pytest.raises(CicdError, match="immutable_public_file_mismatch"):
            _tree(home.ci, fixture.val)
        alternate_pins["entries"][0] = _pin(
            "frontend/.npmrc", public_config.read_bytes()
        )
        with pytest.raises(CicdError, match="immutable_public_file_mismatch"):
            retain_candidate_payloads(
                alternate, fixture.val, snapshot_policy(fixture.val, alternate.policy)
            )
        public_config.write_bytes(PUBLIC_FILES["frontend/.npmrc"])
        alternate_pins["entries"][0] = _pin(
            "frontend/.npmrc", PUBLIC_FILES["frontend/.npmrc"]
        )

        masked_policy = cc.parse(cc.stock_path_policy())
        masked_policy["rules"].append(
            {"surface": "environment_paths", "prefixes": ["src/notes.txt"], **REASON}
        )
        alternate.policy = cc.validate_path_policy(masked_policy)
        with pytest.raises(CicdError, match="path_policy_masks_source"):
            retain_candidate_payloads(
                alternate, fixture.val, snapshot_policy(fixture.val, alternate.policy)
            )

        public_config.unlink()
        with pytest.raises(CicdError, match="immutable_public_file_mismatch"):
            _tree(home.ci, fixture.val)
        public_config.write_bytes(PUBLIC_FILES["frontend/.npmrc"])
        public_config.chmod(0o644)

        public_config.rename(renamed_config)
        with pytest.raises(CicdError, match="immutable_public_file_mismatch"):
            _tree(home.ci, fixture.val)
        renamed_config.rename(public_config)

        public_module.chmod(0o600)
        with pytest.raises(CicdError, match="immutable_public_file_mismatch"):
            capture_tree(home, fixture.dev)
        public_module.chmod(0o644)

        new_sensitive_path.write_bytes(new_sensitive_bytes)
        with pytest.raises(CicdError, match="structural_source_path_forbidden"):
            capture_tree(home, fixture.dev)
        digest = hashlib.sha256(new_sensitive_bytes).hexdigest()
        assert not (home.ci.workspace / "payloads" / digest).exists()
    finally:
        renamed_config.unlink(missing_ok=True)
        new_sensitive_path.unlink(missing_ok=True)
        public_config.write_bytes(PUBLIC_FILES["frontend/.npmrc"])
        public_config.chmod(0o644)
        public_module.chmod(0o644)
        close(fixture, None)
