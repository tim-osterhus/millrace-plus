"""v0.23.3 retained-tree candidate delivery: contracts and real F1→E journeys.

The journeys use the composed F1 fixture (actual Core/OS, inert roles), settle
one CI-route job, park Factory through public controls, then register and run
the separate candidate delivery graph in E with the normal CLI and Core
controls. They verify the exact commit object, both workareas (source,
products, HEAD, index, refs, reflogs and object store) and replay.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest
from public_runtime_support import runtime as runtime  # noqa: F401 - fixture

from millrace_plus import cicd_candidate_delivery as cd
from millrace_plus import cicd_effects as effects
from millrace_plus.cicd_v2_records import CicdV2Error, digest
from millrace_plus.local_intake import canonical

SHA = "a" * 64
OID = "b" * 40


def _retained(**changes):
    value = {
        "repository_root": "/owned/ci/project/main/candidate-delivery/x/store.git",
        "branch": "refs/heads/millrace/delivery",
        "base_head": OID,
        "mode": "retained_tree",
        "candidate_tree_sha256": SHA,
        "parent_head": OID,
    }
    value.update(changes)
    return value


def _request(target, *, input_id=None, candidate_id=SHA):
    request = {
        "format": effects.REQUEST,
        "operation": "execute",
        "delivery_id": "c" * 64,
        "effect_id": "0" * 64,
        "kind": "commit",
        "input_id": input_id,
        "candidate_id": candidate_id,
        "patch_sha256": "d" * 64,
        "source_after_sha256": "e" * 64,
        "config_sha256": "f" * 64,
        "permission_ref": {"path": "permission.json", "sha256": "1" * 64},
        "target": target,
        "prior_effect_refs": [],
        "evidence_refs": [{"path": "basis.json", "sha256": "2" * 64}],
    }
    request["effect_id"] = effects.effect_identity(request)
    return request


# ------------------------------------------------------------ contract cases


@pytest.mark.parametrize(("template_name", "graph_digest"), [
    ("TEMPLATE", cd.definition_sha256),
    ("HOSTED_TEMPLATE", cd.hosted_definition_sha256),
])
def test_packaged_graph_accepts_hardlinks_but_records_do_not(
    tmp_path, monkeypatch, template_name, graph_digest
):
    raw = (getattr(cd, template_name) / "workflow.json").read_bytes()
    cache = tmp_path.resolve() / "cached-workflow.json"
    cache.write_bytes(raw)
    installed = cache.parent / "workflow.json"
    installed.hardlink_to(cache)
    monkeypatch.setattr(cd, template_name, installed.parent)

    assert graph_digest() == hashlib.sha256(raw).hexdigest()
    with pytest.raises(CicdV2Error, match="unsafe_record_path"):
        cd._read(installed)

    installed.unlink()
    installed.symlink_to(cache)
    with pytest.raises(CicdV2Error, match="unsafe_record_path"):
        graph_digest()


@pytest.mark.parametrize("replacements", [1, 2], ids=["retry", "retry_exhausted"])
def test_record_read_reopens_once_after_atomic_replacement(
    tmp_path, monkeypatch, replacements
):
    record = tmp_path.resolve() / "state.json"
    record.write_bytes(b"old")
    for index in range(replacements):
        record.with_suffix(f".{index}.new").write_bytes(b"new")

    original_open = os.open
    opens = 0

    def open_then_replace(path, *args, **kwargs):
        nonlocal opens
        fd = original_open(path, *args, **kwargs)
        if path == record:
            if opens < replacements:
                os.replace(record.with_suffix(f".{opens}.new"), record)
            opens += 1
        return fd

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", open_then_replace)
        if replacements == 1:
            assert cd._read(record) == b"new"
        else:
            with pytest.raises(CicdV2Error, match="unsafe_record_path"):
                cd._read(record)
    assert opens == 2


def test_retained_tree_target_has_exact_scoped_fieldset():
    assert effects._target(_retained()) == _retained()
    for broken in (
        _retained(extra=1),
        {k: v for k, v in _retained().items() if k != "parent_head"},
        _retained(branch="millrace/delivery"),
        _retained(branch="refs/heads/"),
        _retained(repository_root="relative/store.git"),
        _retained(candidate_tree_sha256="short"),
        _retained(patch_sha256=SHA),
    ):
        with pytest.raises(CicdV2Error):
            effects._target(broken)


def test_candidate_subject_only_for_retained_tree_commit():
    request = _request(_retained())
    assert effects.validate_request(request) == request
    with pytest.raises(CicdV2Error, match="unsupported_until_full_ci_d1"):
        effects.validate_request(_request(_retained(), input_id="i", candidate_id=None))
    working = {
        "repository_root": "/owned/repo", "branch": "main", "base_head": OID,
        "mode": "working_tree", "patch_sha256": "d" * 64,
        "source_after_sha256": "e" * 64,
    }
    with pytest.raises(CicdV2Error, match="unsupported_until_full_ci_d1"):
        effects.validate_request(_request(working))
    # The standalone working_tree request keeps its original contract.
    standalone = _request(working, input_id="input-1", candidate_id=None)
    assert effects.validate_request(standalone) == standalone
    changed = _request(dict(working, patch_sha256="9" * 64), input_id="i",
                       candidate_id=None)
    with pytest.raises(CicdV2Error, match="effect_target_mismatch"):
        effects.validate_request(changed)
    with pytest.raises(CicdV2Error):
        effects.validate_request(_request(_retained(mode="working_tree")))


def test_standalone_policy_still_refuses_retained_tree_selector():
    config = {"source_policy": {"mode": "standalone"}, "target_root": "/owned/repo",
              "commands": []}
    policy = {
        "mode": "authorized",
        "effects": [{"kind": "commit", "target": {
            "repository_root": "/owned/repo", "branch": "main",
            "mode": "retained_tree"}}],
        "adapters": {}, "authority_ref": {"path": "a.json", "sha256": SHA},
        "wait_policy_ref": None,
    }
    with pytest.raises(CicdV2Error, match="unsupported_until_full_ci_d1"):
        effects.validate_policy(policy, config)


def test_decision_and_state_keep_null_input_subject():
    decision = {
        "format": cd.DECISION, "request_id": "r1", "candidate_id": SHA,
        "input_id": None, "kind": "approve_delivery", "expected_state_version": 2,
        "basis_sha256": SHA, "permission_ref": {"path": "p.json", "sha256": SHA},
        "evidence_refs": [],
    }
    assert cd.validate_decision(decision) == decision
    for change in (
        {"input_id": "input"},
        {"permission_ref": None},
        {"kind": "continue"},
        {"kind": "close"},  # close carries no permission
    ):
        with pytest.raises((CicdV2Error, cd.DeliveryError)):
            cd.validate_decision(decision | change)
    assert cd.validate_decision(decision | {"kind": "close", "permission_ref": None})
    state = {
        "format": cd.STATE, "candidate_id": SHA, "input_id": None, "version": 1,
        "phase": "freeze_delivery", "admission_ref": {"path": "a.json", "sha256": SHA},
        "execution": {"execution_home": "/e", "instance_id": "i", "state_home": "/s"},
        "basis_ref": None, "delivery_refs": [], "decision_refs": [],
        "applied_decision_ids": [], "hold_ref": None, "settlement_ref": None,
    }
    assert cd.validate_state(state) == state
    with pytest.raises(cd.DeliveryError, match="delivery_input_subject_forbidden"):
        cd.validate_state(state | {"input_id": "input"})


def test_delivery_graph_is_bundled_with_exact_controls():
    graph = json.loads((cd.TEMPLATE / "workflow.json").read_bytes())
    nodes = graph["planes"]["main"]["nodes"]
    assert set(nodes) == {
        "reconcile", "freeze_delivery", "guard_delivery", "prepare_effect",
        "execute_effect", "inspect_effect", "hold", "settle",
    }
    assert graph["control_files"] == ["scripts/step.py"]
    assert nodes["settle"]["on"] == {
        "SETTLED": {"finish": "succeeded"}, "CLOSED": {"finish": "failed"},
    }
    assert cd.definition_sha256() == hashlib.sha256(
        (cd.TEMPLATE / "workflow.json").read_bytes()
    ).hexdigest()


def test_cli_parses_candidate_forms_without_changing_event_forms():
    from millrace_plus.cicd_cli import _parser

    parser = _parser()
    args = parser.parse_args([
        "init-delivery", "--workflow-home", "/h", "--execution-home", "/e",
        "--admission", "/a.json",
    ])
    assert (args.execution_home, args.admission) == (Path("/e"), Path("/a.json"))
    args = parser.parse_args(["status", "--workflow-home", "/h", "--candidate", SHA])
    assert args.candidate == SHA and args.event is None
    args = parser.parse_args([
        "decide", "--workflow-home", "/h", "--candidate", SHA, "--request-id", "r",
        "--decision", "approve_delivery", "--evidence", "/d.json",
    ])
    assert args.candidate == SHA
    args = parser.parse_args([
        "decide", "--workflow-home", "/h", "--event", "e", "--request-id", "r",
        "--decision", "close", "--evidence", "/d.json",
    ])
    assert args.event == "e" and args.candidate is None
    from millrace_plus.cicd_records import CicdError

    for argv in (
        ["status", "--workflow-home", "/h", "--event", "e", "--candidate", SHA],
        ["cancel", "--workflow-home", "/h", "--candidate", SHA, "--request-id", "r"],
        ["init-delivery", "--workflow-home", "/h", "--admission", "/a.json"],
    ):
        with pytest.raises(CicdError, match="usage_error"):
            parser.parse_args(argv)


def test_unsettled_or_held_delivery_blocks_new_admission(tmp_path):
    from millrace_plus import check_contracts as cc

    class Home:
        workspace = tmp_path

        def resolve_ref(self, ref):
            path = tmp_path / ref["path"]
            assert hashlib.sha256(path.read_bytes()).hexdigest() == ref["sha256"]
            return path

        def read_ref(self, ref):
            return json.loads(self.resolve_ref(ref).read_bytes())

    def record(name, value):
        raw = canonical(value)
        (tmp_path / name).write_bytes(raw)
        return cc.make_ref(name, raw)

    home = Home()
    admission = record("a.json", {})
    report = record("r.json", {"hold_reason": "effect_inspection_required"})
    committed = record("c.json", {"format": cd.RECEIPT, "status": "local_committed",
                                  "unresolved_effect": False})
    closed = record("d.json", {"format": cd.RECEIPT, "status": "closed",
                               "unresolved_effect": False})
    unknown = record("u.json", {"format": cd.RECEIPT, "status": "closed"})
    other = "9" * 64
    state = {
        "format": cd.STATE, "candidate_id": other, "input_id": None, "version": 1,
        "phase": "hold", "admission_ref": admission,
        "execution": {"execution_home": "/e", "instance_id": "i", "state_home": "/s"},
        "basis_ref": None, "delivery_refs": [], "decision_refs": [],
        "applied_decision_ids": [], "hold_ref": None, "settlement_ref": None,
    }
    (tmp_path / "candidate-delivery").mkdir()
    path = tmp_path / "candidate-delivery" / (other + ".state.json")
    path.write_bytes(canonical(state))
    with pytest.raises(cd.DeliveryError, match="delivery_active_in_home"):
        cd._blocking_holds(home, SHA)
    path.write_bytes(canonical(state | {"hold_ref": report}))  # held, unsettled
    with pytest.raises(cd.DeliveryError, match="delivery_active_in_home"):
        cd._blocking_holds(home, SHA)
    for bad in (
        state | {"settlement_ref": unknown, "hold_ref": report},  # unproven
        state | {"settlement_ref": committed, "hold_ref": report},  # stale hold
    ):
        path.write_bytes(canonical(bad))
        with pytest.raises(cd.DeliveryError, match="delivery_hold_active"):
            cd._blocking_holds(home, SHA)
    # A resolved commit, or a safe administrative closure that keeps its own
    # durable hold record with no unresolved write, lets a later candidate in.
    for good in (
        state | {"settlement_ref": committed},
        state | {"settlement_ref": closed, "hold_ref": report},
    ):
        path.write_bytes(canonical(good))
        cd._blocking_holds(home, SHA)


def _f1_records():
    def ref(name):
        return {"path": name + ".json",
                "sha256": hashlib.sha256(name.encode()).hexdigest()}

    source = "5" * 64
    closure = [ref("completion-1"), ref("restore-done"), ref("lad-park")]
    common = {
        "candidate_ref": ref("candidate"), "verification_refs": [ref("verification")],
        "review_ref": ref("review"), "closure_refs": closure,
        "restoration_ref": ref("restoration"),
    }
    entry = {"path": "src/calc.py", "mode": 33188, "sha256": "6" * 64,
             "payload_ref": ref("payload")}
    foreign = {"path": "foreign.txt", "mode": 33188, "sha256": "7" * 64,
               "payload_ref": ref("foreign")}
    tree = {"entries": [entry], "baseline_links": []}
    accepted = {"subject_ref": ref("candidate"), "command_id": "calc"}
    check = {
        "candidate_id": SHA, "input_id": None, "materialization_id": "m-1",
        "command_id": "calc", "head_sha": OID, "status": "passed",
        "matched_failure_ids": [], "source_before_sha256": source,
        "source_after_sha256": source,
    }
    values = {
        "cid": SHA,
        "anchor": OID,
        "candidate": {"delta_ref": ref("delta")},
        "outcome_ref": ref("outcome"),
        "outcome": common | {"accepted_base_ref": ref("base-0"),
                             "terminal_receipt_ref": ref("terminal")},
        "disposition_ref": ref("disposition"),
        "disposition": common | {"prior_base_ref": ref("base-0"),
                                 "synchronization_ref": ref("sync")},
        "job_facts": {
            "accepted": True, "outcome_ref": ref("outcome"),
            "disposition_ref": ref("disposition"), "candidate_ref": ref("candidate"),
            "verification_ref": ref("verification"), "review_ref": ref("review"),
            "restoration_ref": ref("restoration"), "synchronization_ref": ref("sync"),
            "synchronization_completion_ref": ref("sync-done"),
            "synchronize_context": {"invocation_id": "sync-inv"},
            "completion_refs": [ref("completion-1"), ref("restore-done")],
            "lad_park_ref": ref("lad-park"),
        },
        "verification_ref": ref("verification"),
        "verification": {
            "candidate_id": SHA, "status": "verified", "observed_head": OID,
            "observed_source_sha256": source,
            "review_refs": [ref("review")], "checks_refs": [ref("check-1")],
            "materialization_id": "m-1",
        },
        "review": {
            "candidate_id": SHA, "input_id": None, "verdict": "ACCEPT",
            "materialization_id": "m-1", "patch_ref": ref("delta"),
            "candidate_sha256": source, "checks_refs": [ref("check-1")],
        },
        "restoration": {"operation_ref": ref("restore-op"),
                        "completion_ref": ref("restore-done"),
                        "plan_ref": {"path": "op-7.restore-plan.json",
                                     "sha256": "8" * 64}},
        "restoration_op": {"operation": "restore", "materialization_id": "m-1",
                           "operation_id": "op-7",
                           "write_intent_ref": ref("restore-intent")},
        "checks": [(accepted, check)],
        "tree": tree,
        "sync": {"status": "accepted", "candidate_ref": ref("candidate"),
                 "tree_ref": ref("sync-tree"), "closure_ref": ref("sync-closure")},
        "sync_tree": {"entries": [foreign, entry], "baseline_links": []},
        "sync_closure": {"closed": True},
        "foreign_paths": ["foreign.txt"],
        "restore_plan_ref": {"path": "op-7.restore-plan.json", "sha256": "8" * 64},
        "restore_plan": {"products_after": {}},
        "restore_intent": {"invocation": {"invocation_id": "restore-inv"}},
        "restore_completion": {"invocation_id": "restore-inv",
                               "effective_writer": "stopped"},
        "sync_completion": {"invocation_id": "sync-inv",
                            "effective_writer": "stopped"},
    }
    return values, ref


def test_f1_binding_requires_one_subject_and_exact_equality():
    values, ref = _f1_records()
    bound = cd.check_f1_binding(**values)
    assert bound["closure_refs"] == values["disposition"]["closure_refs"]
    assert bound["check_refs"] == [ref("check-1")]
    assert bound["sync_completion_ref"] == ref("sync-done")
    assert bound["restore_completion_ref"] == ref("restore-done")
    tampered = [
        ("outcome", "review_ref", ref("other-review"),
         "delivery_outcome_disposition_mismatch"),
        ("outcome", "restoration_ref", ref("other-restore"),
         "delivery_outcome_disposition_mismatch"),
        ("disposition", "closure_refs", [ref("completion-1")],
         "delivery_outcome_disposition_mismatch"),
        ("job_facts", "outcome_ref", ref("another-outcome"),
         "delivery_job_facts_mismatch"),
        ("job_facts", "synchronization_ref", ref("sync-2"),
         "delivery_job_facts_mismatch"),
        ("job_facts", "accepted", False, "delivery_job_facts_mismatch"),
        ("verification", "observed_head", "c" * 40, "delivery_verification_mismatch"),
        ("verification", "review_refs", [ref("unrelated")],
         "delivery_verification_mismatch"),
        ("review", "candidate_id", "e" * 64, "delivery_review_mismatch"),
        ("review", "materialization_id", "m-2", "delivery_review_mismatch"),
        ("review", "patch_ref", ref("other-delta"), "delivery_review_mismatch"),
        ("review", "candidate_sha256", "9" * 64, "delivery_review_mismatch"),
        ("review", "checks_refs", [], "delivery_review_mismatch"),
        ("restoration_op", "operation", "import", "delivery_restoration_unproven"),
        ("restoration_op", "materialization_id", "m-2",
         "delivery_restoration_unproven"),
        ("restoration_op", "operation_id", "op-8", "delivery_restoration_unproven"),
        ("restoration", "completion_ref", ref("unadopted"),
         "delivery_restoration_unproven"),
        ("sync", "candidate_ref", ref("other"), "delivery_synchronization_unproven"),
        ("sync", "status", "restored_unaccepted",
         "delivery_synchronization_unproven"),
        ("sync_closure", "closed", False, "delivery_synchronization_unproven"),
        ("job_facts", "synchronization_completion_ref", None,
         "delivery_synchronization_unproven"),
    ]
    for record, key, value, code in tampered:
        changed = copy.deepcopy(values)
        changed[record][key] = value
        with pytest.raises(cd.DeliveryError, match=code):
            cd.check_f1_binding(**changed)
    # A structurally valid, passing check for another subject never binds.
    for field, value in (
        ("candidate_id", "e" * 64), ("materialization_id", "m-2"),
        ("head_sha", "c" * 40), ("source_before_sha256", "9" * 64),
        ("source_after_sha256", "9" * 64), ("matched_failure_ids", ["f"]),
        ("status", "failed"),
    ):
        changed = copy.deepcopy(values)
        changed["checks"][0][1][field] = value
        with pytest.raises(cd.DeliveryError, match="delivery_check_subject_mismatch"):
            cd.check_f1_binding(**changed)
    changed = copy.deepcopy(values)
    changed["checks"][0][0]["subject_ref"] = ref("another-candidate")
    with pytest.raises(cd.DeliveryError, match="delivery_check_subject_mismatch"):
        cd.check_f1_binding(**changed)
    # A substituted earlier same-job completion (another producer's stopped
    # completion) cannot stand in for the restore or sync producer.
    for record, field, value, code in (
        ("restore_completion", "invocation_id", "check-inv",
         "delivery_restoration_unproven"),
        ("restore_completion", "effective_writer", "running",
         "delivery_restoration_unproven"),
        ("sync_completion", "invocation_id", "restore-inv",
         "delivery_synchronization_unproven"),
        ("sync_completion", "effective_writer", "unknown",
         "delivery_synchronization_unproven"),
    ):
        changed = copy.deepcopy(values)
        changed[record][field] = value
        with pytest.raises(cd.DeliveryError, match=code):
            cd.check_f1_binding(**changed)
    changed = copy.deepcopy(values)
    changed["restore_intent"]["invocation"]["invocation_id"] = "other-inv"
    with pytest.raises(cd.DeliveryError, match="delivery_restoration_unproven"):
        cd.check_f1_binding(**changed)
    changed = copy.deepcopy(values)
    changed["job_facts"]["synchronize_context"] = {"invocation_id": "restore-inv"}
    changed["sync_completion"]["invocation_id"] = "restore-inv"
    with pytest.raises(cd.DeliveryError, match="delivery_synchronization_unproven"):
        cd.check_f1_binding(**changed)
    # A synchronized tree that differs from the accepted candidate refuses.
    changed = copy.deepcopy(values)
    changed["sync_tree"]["entries"][1] = dict(
        changed["sync_tree"]["entries"][1], sha256="0" * 64
    )
    with pytest.raises(cd.DeliveryError, match="delivery_synchronization_unproven"):
        cd.check_f1_binding(**changed)
    # A review verdict alone cannot stand in for the verified subject.
    changed = copy.deepcopy(values)
    changed["verification"]["candidate_id"] = "e" * 64
    with pytest.raises(cd.DeliveryError, match="delivery_verification_mismatch"):
        cd.check_f1_binding(**changed)


def test_first_snapshot_requires_both_live_heads_at_anchor():
    record = {"development": {"git": {"head": OID}},
              "validation": {"git": {"head": OID}}}
    cd.require_anchor_heads(record, OID)
    for side in ("development", "validation"):
        drifted = copy.deepcopy(record)
        drifted[side]["git"]["head"] = "c" * 40  # a descendant of the anchor
        with pytest.raises(cd.DeliveryError, match="workarea_head_not_anchor"):
            cd.require_anchor_heads(drifted, OID)


def test_store_continuity_refuses_drift_between_steps():
    base = {".": ("directory", 0o755, None), "HEAD": ("file", 0o644, "h"),
            "objects": ("directory", 0o755, None)}
    after = dict(base) | {"objects/ab": ("directory", 0o755, None),
                          "objects/ab/cd": ("file", 0o444, "c")}
    stored = {"base": cd.entries_record(base), "after": cd.entries_record(after),
              "p-exec": {"store_entries_ref": "after"},
              "p-old": {"status": "passed"}}

    class Home:
        def read_ref(self, ref):
            return copy.deepcopy(stored[ref])

    basis = {"store_entries_ref": "base",
             "target": {"branch": "refs/heads/millrace/delivery"}}
    plan = {"object_format": "sha1", "commit": "c" * 40, "store": "/owned/store"}
    home = Home()
    check = cd.check_store_continuity
    check(home, basis, [], plan, base)  # unchanged approved base
    changed = dict(base) | {"HEAD": ("file", 0o644, "other")}
    unrelated = dict(base) | {"objects/zz": ("file", 0o444, "z")}
    for current in (changed, unrelated, {k: v for k, v in base.items()
                                         if k != "HEAD"}):
        with pytest.raises(cd.DeliveryError, match="retained_store_changed"):
            check(home, basis, [], plan, current)
    # After a recorded execute, the exact verified post-execute state is the
    # only acceptable start for inspection or settlement.
    observed = [{"process_ref": "p-exec", "status": "observed",
                 "operation": "execute"}]
    check(home, basis, observed, plan, after)
    for current in (base, after | {"objects/zz": ("file", 0o444, "z")},
                    after | {"objects/ab/cd": ("file", 0o644, "c")}):
        with pytest.raises(cd.DeliveryError, match="retained_store_changed"):
            check(home, basis, observed, plan, current)
    # A reservation-only interrupted execute keeps the approved base as anchor.
    reserved = [{"process_ref": None, "status": "reserved", "operation": "execute"}]
    check(home, basis, reserved, plan, base)
    with pytest.raises(cd.DeliveryError, match="retained_store_changed"):
        check(home, basis, reserved, plan, unrelated)
    # A recorded process without verified store facts cannot anchor anything.
    with pytest.raises(cd.DeliveryError, match="retained_store_unproven"):
        check(home, basis, [{"process_ref": "p-old", "status": "observed",
                             "operation": "prepare"}], plan, base)


def test_absence_or_application_must_match_live_store_facts():
    consistent = cd.observation_consistent
    assert consistent("execute", "applied", "complete", "applied", False)
    assert consistent("inspect", "applied", "unchanged", "applied", False)
    assert consistent("inspect", "not_applied", "unchanged", "not_applied", True)
    assert consistent("prepare", "prepared", "unchanged", "not_applied", True)
    assert consistent("inspect", "uncertain", None, "uncertain", False)
    # A false-negative inspection (C or its ref is live) contradicts absence;
    # it is fenced and never permits an identical retry.
    for args in (
        ("inspect", "not_applied", "unchanged", "applied", True),
        ("inspect", "not_applied", "unchanged", "uncertain", True),
        ("inspect", "not_applied", "unchanged", "not_applied", False),
        ("prepare", "prepared", "unchanged", "uncertain", True),
        ("inspect", "applied", "complete", "applied", False),
        ("execute", "applied", "object_only", "uncertain", False),
    ):
        assert not consistent(*args), args


def test_execution_tuple_requires_full_state_home_equality():
    execution = Path("/owned/e")
    descriptor = {"execution_home": str(execution), "instance_id": "i",
                  "state_home": "/owned/e/state"}
    record = {"admission_ref": {"path": "a.json", "sha256": SHA},
              "state_home": "/owned/e/state"}
    state = {"admission_ref": record["admission_ref"],
             "execution": {"execution_home": str(execution), "instance_id": "i",
                           "state_home": "/owned/e/state"}}
    cd.check_execution_tuple(execution, record, descriptor, state)
    for changed in (
        {**state, "execution": {**state["execution"], "state_home": "/other/state"}},
        {**state, "execution": {**state["execution"], "instance_id": "j"}},
        {**state, "admission_ref": {"path": "b.json", "sha256": SHA}},
    ):
        with pytest.raises(cd.DeliveryError, match="execution_identity_conflict"):
            cd.check_execution_tuple(execution, record, descriptor, changed)
    with pytest.raises(cd.DeliveryError, match="execution_identity_conflict"):
        cd.check_execution_tuple(
            execution, record | {"state_home": "/other/state"}, descriptor, state
        )


def test_grant_and_authority_issuers_are_nonblank_text():
    grant = {"grant_id": "g-1", "issuer": "operator"}
    cd._validate_issuers(grant, {"issuer": "operator"})
    for bad_grant, bad_authority, code in (
        ({**grant, "grant_id": " "}, {"issuer": "x"}, "invalid_workarea_grant"),
        ({**grant, "issuer": ""}, {"issuer": "x"}, "invalid_workarea_grant"),
        ({**grant, "issuer": None}, {"issuer": "x"}, "invalid_workarea_grant"),
        (grant, {"issuer": "  "}, "invalid_delivery_authority"),
        (grant, {"issuer": "a\0b"}, "invalid_delivery_authority"),
    ):
        with pytest.raises(CicdV2Error, match=code):
            cd._validate_issuers(bad_grant, bad_authority)


def test_decision_replay_recovers_after_state_save_before_marker():
    decision = {
        "format": cd.DECISION, "request_id": "approve-1", "candidate_id": SHA,
        "input_id": None, "kind": "approve_delivery", "expected_state_version": 2,
        "basis_sha256": SHA, "permission_ref": {"path": "p.json", "sha256": SHA},
        "evidence_refs": [],
    }

    class Home:
        def read_ref(self, ref):
            return copy.deepcopy(stored[ref["path"]])

    stored = {"d1.json": decision}
    state = {"decision_refs": [{"path": "d1.json", "sha256": SHA}]}
    # The exact winning request replays; a later version mismatch is moot.
    assert cd.replay_decision(Home(), state, decision) is True
    assert cd.replay_decision(Home(), {"decision_refs": []}, decision) is False
    assert cd.replay_decision(
        Home(), state, decision | {"request_id": "approve-2"}
    ) is False
    with pytest.raises(cd.DeliveryError, match="decision_conflict"):
        cd.replay_decision(Home(), state, decision | {"expected_state_version": 3})


def test_output_or_store_fence_is_durable_across_history():
    class Home:
        def read_ref(self, ref):
            return processes[ref]

    processes = {"p1": {"status": "passed"},
                 "p2": {"fence": "undeclared_effect_output"},
                 "p3": {"status": "passed"}}
    rows = [{"process_ref": "p1"}, {"process_ref": None}, {"process_ref": "p2"},
            {"process_ref": "p3"}]
    assert cd.effect_fence(Home(), rows) == "undeclared_effect_output"
    assert cd.effect_fence(Home(), rows[:2]) is None
    processes["p2"] = {"fence": "invented"}
    with pytest.raises(cd.DeliveryError, match="effect_history_conflict"):
        cd.effect_fence(Home(), rows)
    assert cd.APPLIED_TRANSITION == {"execute": "complete", "inspect": "unchanged"}


def test_owned_outputs_compare_exact_entries_not_names(tmp_path):
    workspace = tmp_path / "main"
    store = workspace / "candidate-delivery" / SHA / "store.git"
    (store / "objects").mkdir(parents=True)
    run = workspace / "candidate-delivery" / SHA / "runs" / "inv"
    run.mkdir(parents=True)
    (workspace / "old.json").write_bytes(b"retained")

    class Home:
        pass

    home = Home()
    home.workspace = workspace
    before = cd.owned_entries(home, store)
    declared = {"r.effect-result.json", "r.effect-result.evidence.json"}
    (workspace / "r.effect-result.json").write_bytes(b"{}")
    (store / "objects" / "ignored").write_bytes(b"store has its own check")
    assert cd.undeclared_changes(before, cd.owned_entries(home, store), declared) == []
    (run / "rogue.txt").write_bytes(b"nested write in cwd")
    (workspace / "candidate-delivery" / SHA / "nested.bin").write_bytes(b"x")
    (workspace / "old.json").write_bytes(b"same name, new bytes")
    after = cd.owned_entries(home, store)
    assert cd.undeclared_changes(before, after, declared) == [
        f"candidate-delivery/{SHA}/nested.bin",
        f"candidate-delivery/{SHA}/runs/inv/rogue.txt",
        "old.json",
    ]
    (workspace / "old.json").write_bytes(b"retained")
    (workspace / "old.json").chmod(0o600)
    os.chmod(workspace / "old.json", 0o640)
    assert "old.json" in cd.undeclared_changes(
        before, cd.owned_entries(home, store), declared
    )
    os.chmod(workspace / "old.json", before["old.json"][1])
    (workspace / "r.effect-result.evidence.json").mkdir()  # declared name, wrong type
    assert "r.effect-result.evidence.json" in cd.undeclared_changes(
        before, cd.owned_entries(home, store), declared
    )


def test_valid_uncertain_observation_is_retained_but_never_accepted():
    uncertain = {"status": "uncertain", "diagnostic": "peer_uncertain"}
    applied = {"status": "applied", "diagnostic": None}
    classify = cd.classify_observation
    assert classify(process_passed=True, outputs_clean=True, result=uncertain) == (
        True, "uncertain", "peer_uncertain",
    )
    assert classify(process_passed=True, outputs_clean=True, result=applied) == (
        True, "applied", None,
    )
    # Malformed/missing reply, failed or unclosed process, or an undeclared
    # write keeps only the possible-send reservation.
    for kwargs in (
        {"process_passed": True, "outputs_clean": True, "result": None},
        {"process_passed": False, "outputs_clean": True, "result": applied},
        {"process_passed": True, "outputs_clean": False, "result": applied},
    ):
        assert classify(**kwargs) == (False, "uncertain", None)
    # A retained uncertain execute stays inspect-only after acceptance.

    class Home:
        def read_ref(self, ref):
            return {"status": ref}

    rows = [
        {"operation": "prepare", "status": "accepted", "result_ref": "prepared"},
        {"operation": "execute", "status": "accepted", "result_ref": "uncertain"},
    ]
    assert effects._disposition(Home(), rows, "commit") == "inspect"


# ------------------------------------------------------------ F1 journeys

def _factory_support():
    pytest.importorskip("millrace_os", reason="optional actual public OS/Core proof")
    import factory_support

    return factory_support


def _cli(argv, capsys):
    from millrace_plus.cicd_cli import main

    capsys.readouterr()  # discard earlier fixture output
    code = main(argv)
    captured = capsys.readouterr()
    return code, (json.loads(captured.out) if code == 0 else json.loads(captured.err))


def _write(path: Path, value) -> Path:
    path.write_bytes(canonical(value))
    return path


def _git(root: Path, *args: str) -> bytes:
    env = {
        "PATH": os.defpath, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    return subprocess.run(
        ["git", "--git-dir=" + str(root), *args], env=env, cwd=root,
        capture_output=True, check=True,
    ).stdout


def _settled_f1(fs, runtime):
    f = fs.provision(runtime, products=True)
    first = fs.task(f.root, "one")
    from millrace_plus.factory_cli import main as factory_main

    assert factory_main(["submit", "--factory-home", str(f.home), "--input",
                         str(first)]) == 0
    run = fs.start(f)
    rows = fs.until_jobs(f, 1)
    assert [r["status"] for r in rows] == ["succeeded"]
    return f, run, rows[0]


def _park_factory(fs, f, run):
    from millrace_plus.router import control
    from millrace_plus.subworkflow_v2 import closed

    result = control.cancel_run(
        f.instance, run, state_home=f.state, request_id=uuid.uuid4().hex
    )
    assert result["status"] in {"applied", "queued"}, result
    f.public.until(
        lambda: closed(control.inspect_run(f.instance, run, state_home=f.state)),
        seconds=60,
    )
    return fs._join_factory_holders(f)


def _admission(f, job, root: Path, *, execute_argv=None):
    from millrace_plus import factory_runtime as factory

    home = factory.Home(f.home)
    facts = home.facts(home.state(job["task_id"]))
    outcome_ref = facts["outcome_ref"]
    candidate = home.ci.read_ref(home.read_ref(outcome_ref)["candidate_ref"])
    cid = candidate["candidate_id"]
    ci = home.ci
    base = copy.deepcopy(ci.config["commands"][0])
    commands = {}
    for name in ("prepare", "execute", "inspect"):
        command = copy.deepcopy(base)
        argv = [sys.executable, "-I", "-m", "millrace_plus.cicd_candidate_delivery",
                "{request_file}", "{result_file}"]
        if name == "execute" and execute_argv is not None:
            argv = execute_argv
        command.update(id="retained-" + name, argv=argv, cwd=".",
                       expected_products=[], timeout_seconds=60)
        commands[name] = command
    execution = root / "delivery-e"
    value = {
        "format": cd.ADMISSION,
        "admission_id": "admission-" + cid[:8],
        "issuer": "fixture operator (local only)",
        "candidate_id": cid,
        "workflow_home": str(ci.home),
        "execution_home": str(execution),
        "factory": {"factory_home": str(home.home), "job_id": job["task_id"],
                    "outcome_ref": outcome_ref},
        "donor": "validation",
        "delivery_ref": "refs/heads/millrace/candidate-" + cid[:12],
        "identity": {
            "author": {"name": "Fixture Author", "email": "author@example.invalid",
                       "timestamp": 1764000000, "offset": "+0000"},
            "committer": {"name": "Fixture Operator",
                          "email": "operator@example.invalid",
                          "timestamp": 1764000060, "offset": "-0130"},
        },
        "message": "Deliver accepted F1 candidate\n\nCandidate: " + cid + "\n",
        "adapters": {"commit": commands},
        "outputs": {"repository_root": str(cd.store_root(ci, cid))},
        "grant": {
            "format": cd.GRANT, "grant_id": "grant-" + cid[:8],
            "issuer": "fixture operator", "candidate_id": cid,
            "development_root": str(f.dev), "validation_root": str(f.val),
            "factory_home": str(home.home),
            "lad_service_home": str(home.config["development_lane"]["service_home"]),
            "covers": ["before_snapshots", "retained_tree_commit", "after_snapshots"],
        },
        "authority": {
            "format": cd.AUTHORITY, "issuer": "fixture operator", "candidate_id": cid,
            "workflow_home": str(ci.home), "execution_home": str(execution),
            "operations": list(cd.OPERATIONS),
            "storage_root": "candidate-delivery/" + cid,
            "definition_sha256": cd.definition_sha256(),
        },
        "hosted": None,
        "wait_policy": None,
        "credential_locator": None,
    }
    return value, execution, cid


class _Executor:
    """Own one public start/resume call in a tracked thread and join it."""

    def __init__(self, call):
        self.results, self.errors = [], []

        def run():
            try:
                self.results.append(call())
            except BaseException as exc:  # noqa: BLE001 - re-raised on join
                self.errors.append(exc)

        self.thread = threading.Thread(target=run, daemon=False)
        self.thread.start()

    def join(self, public):
        public.until(lambda: not self.thread.is_alive(), seconds=120)
        self.thread.join()
        assert not self.errors, self.errors
        return self.results


def _run_e(public, instance, state_home, *, run_id=None):
    """Start or resume E through public Core controls; wait for a new boundary."""
    from millrace_plus.router import control

    view = control.inspect_instance(instance, state_home=state_home)
    request_id = uuid.uuid4().hex
    seen = 0
    if run_id is None:
        executor = _Executor(lambda: control.start_run(
            instance, state_home=state_home, request_id=request_id,
            expected_state_version=view["state_version"],
        ))
    else:
        current = control.inspect_run(instance, run_id, state_home=state_home)
        seen = len(current["invocations"])
        executor = _Executor(lambda: control.resume_plane(
            instance, run_id, plane_id="main", state_home=state_home,
            request_id=request_id,
            expected_state_version=current["state_version"],
        ))

    def settled():
        runs = control.inspect_instance(instance, state_home=state_home)["runs"]
        if run_id is None and len(runs) == len(view["runs"]):
            return None
        target = run_id or runs[-1]["id"]
        current = control.inspect_run(instance, target, state_home=state_home)
        if run_id is not None and not any(
            row["request_id"] == request_id and row["status"] == "applied"
            for row in current["controls"]
        ):
            return None
        if (
            len(current["invocations"]) > seen
            and current["status"] in {"paused", "succeeded", "failed", "cancelled"}
            and not current.get("inflight_invocations")
            and all(row.get("writer_state") == "stopped"
                    for row in current["invocations"])
        ):
            return current
        return None

    final = public.until(settled, seconds=600)
    executor.join(public)
    return final


def _diagnose(f, cid, view, capsys):
    code, observed = _cli(
        ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
    )
    hold = observed.get("hold") if code == 0 else observed
    rows = [
        (row.get("node"), row.get("outcome"), row.get("summary"), row.get("transport"),
         row.get("classification"))
        for row in view.get("completions", [])[-6:]
    ]
    return json.dumps({"hold": hold, "completions": rows}, default=str)


def _approve(home, state, status, root: Path, request_id: str):
    basis_ref = status["delivery_basis_ref"]
    plan_ref = status["commit_plan_ref"]
    common = {
        "issuer": "fixture operator",
        "input_id": None,
        "candidate_id": state["candidate_id"],
        "patch_sha256": home.read_ref(basis_ref)["patch_sha256"],
        "source_after_sha256": home.read_ref(basis_ref)["source_after_sha256"],
        "config_sha256": home.config_sha256,
        "effects": [{"kind": "commit", "target": status["target"]}],
        "authority_ref": state["admission_ref"],
    }
    approval = {"format": effects.APPROVAL, "approval_id": "approval-" + request_id,
                **common, "evidence_refs": [basis_ref, plan_ref]}
    approval_ref = home.retain(approval)
    permission = {"format": effects.PERMISSION,
                  "permission_id": "permission-" + request_id, **common,
                  "approval_ref": approval_ref}
    permission_ref = home.retain(permission)
    decision = {
        "format": cd.DECISION, "request_id": request_id,
        "candidate_id": state["candidate_id"], "input_id": None,
        "kind": "approve_delivery", "expected_state_version": state["version"],
        "basis_sha256": state["hold_ref"]["sha256"], "permission_ref": permission_ref,
        "evidence_refs": [],
    }
    return _write(root / (request_id + ".decision.json"), decision), permission


def _snapshot_now(f):
    from millrace_plus.cicd_v2_runtime import V2Home

    home = V2Home(f.ci.home)
    return {
        "dev": cd.repository_state(f.dev),
        "val": cd.repository_state(f.val),
        "dev_source": cd._workarea(home, f.dev)["snapshot_sha256"],
        "val_source": cd._workarea(home, f.val)["snapshot_sha256"],
    }


def test_installed_candidate_delivery_commits_exact_tree_and_replays(
    runtime, tmp_path, capsys
):
    fs = _factory_support()
    from millrace_plus.cicd_v2_runtime import V2Home

    f, run, job = _settled_f1(fs, runtime)
    try:
        value, execution, cid = _admission(f, job, tmp_path)
        # Writers are not parked yet: exclusion refuses before any snapshot.
        with pytest.raises((cd.DeliveryError, CicdV2Error)):
            cd.exclusion(value)
        _park_factory(fs, f, run)
        before = _snapshot_now(f)
        admission = _write(tmp_path / "admission.json", value)
        # Corrupt F1 evidence (changed outcome digest) refuses registration.
        corrupt = copy.deepcopy(value)
        corrupt["factory"]["outcome_ref"]["sha256"] = "0" * 64
        code, refusal = _cli(
            ["init-delivery", "--workflow-home", str(f.ci.home), "--execution-home",
             str(execution), "--admission",
             str(_write(tmp_path / "bad.json", corrupt))],
            capsys,
        )
        assert code == 2 and refusal["code"] != "usage_error"
        assert not execution.exists()
        argv = ["init-delivery", "--workflow-home", str(f.ci.home),
                "--execution-home", str(execution), "--admission", str(admission)]
        code, created = _cli(argv, capsys)
        assert code == 0 and created["status"] == "registered", created
        code, replay = _cli(argv, capsys)
        assert code == 0 and replay == created
        conflicting = dict(value, admission_id="another-admission")
        code, refusal = _cli(
            argv[:-1] + [str(_write(tmp_path / "conflict.json", conflicting))], capsys
        )
        assert (code, refusal["code"]) == (2, "candidate_delivery_conflict")
        from millrace_plus.router import control

        instance = created["instance_id"]
        state_home = execution / "state"
        assert control.inspect_instance(instance, state_home=state_home)["runs"] == []
        home = V2Home(f.ci.home)
        assert not home.intake.tasks()  # no CI intake item or second claim
        # Missing owner lock: an external holder blocks the workarea comparison.
        facts = cd.admit(home, value)
        excluded = cd.exclusion(value)
        with home.lock():
            with pytest.raises(Exception) as busy:
                cd.snapshot(V2Home(f.ci.home), value, facts, excluded, "probe")
        assert getattr(busy.value, "code", None) in {
            "workarea_lock_unavailable", "target_busy",
        }
        # First run: freeze the exact plan, then hold for operator approval.
        view = _run_e(f.public, instance, state_home)
        assert view["status"] == "paused", view
        code, observed = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        assert code == 0, observed
        state = observed["state"]
        assert state["input_id"] is None and observed["hold"]["hold_reason"] == (
            "delivery_requires_operator"
        )
        plan = home.read_ref(observed["commit_plan_ref"])
        target = observed["target"]
        assert target["mode"] == "retained_tree"
        assert target["parent_head"] == target["base_head"] == f.head
        store = Path(target["repository_root"])
        assert store.is_relative_to(home.workspace)
        assert not _git(store, "for-each-ref")  # no ref before approval
        # A mismatched permission (wrong effect target) refuses.
        decision_file, permission = _approve(home, state, observed, tmp_path, "bad")
        wrong = dict(permission, effects=[{"kind": "commit", "target": dict(
            target, parent_head="0" * 40)}])
        bad = json.loads(decision_file.read_bytes())
        bad["permission_ref"] = home.retain(wrong)
        _write(decision_file, bad)
        code, refusal = _cli(
            ["decide", "--workflow-home", str(f.ci.home), "--candidate", cid,
             "--request-id", "bad", "--decision", "approve_delivery", "--evidence",
             str(decision_file)], capsys,
        )
        assert code == 2 and refusal["code"] in {
            "action_permission_mismatch", "invalid_action_permission",
            "invalid_effect_target",
        }, refusal
        decision_file, _ = _approve(home, state, observed, tmp_path, "approve-1")
        decide = ["decide", "--workflow-home", str(f.ci.home), "--candidate", cid,
                  "--request-id", "approve-1", "--decision", "approve_delivery",
                  "--evidence", str(decision_file)]
        code, receipt = _cli(decide, capsys)
        assert code == 0, receipt
        assert _cli(decide, capsys) == (0, receipt)  # exact replay
        view = _run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "succeeded", _diagnose(f, cid, view, capsys)
        code, final = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        settlement = final["settlement"]
        assert settlement["status"] == "local_committed"
        assert settlement["commit"] == plan["commit"]
        raw = _git(store, "cat-file", "commit", plan["commit"])
        assert hashlib.sha256(raw).hexdigest() == plan["commit_bytes_sha256"]
        tree_oid = _git(store, "rev-parse", plan["commit"] + "^{tree}").strip()
        assert tree_oid.decode() == plan["tree"]
        assert _git(store, "rev-parse", plan["commit"] + "^").strip().decode() == f.head
        assert _git(store, "rev-parse", target["branch"]).strip().decode() == (
            plan["commit"]
        )
        assert not (store / "objects/info/alternates").exists()
        # The full closure of C resolves from the isolated store alone.
        assert _git(store, "rev-list", "--objects", "--missing=error", plan["commit"])
        assert not os.stat(store).st_mode & 0o222  # sealed
        # T carries the accepted delta, independent of the donor.
        tree = _git(store, "show", plan["commit"] + ":src/calc.py")
        assert tree == (f.dev / "src/calc.py").read_bytes()
        assert _snapshot_now(f) == before  # both workareas unchanged
        after = home.read_ref(settlement["after_ref"])
        basis = home.read_ref(final["delivery_basis_ref"])
        for side in ("development", "validation"):
            assert after[side] == home.read_ref(basis["before_ref"])[side]
        # Replay on a new public run settles without another effect.
        delivered = final["state"]["delivery_refs"]
        sealed = cd._rgit().store_state(store)
        view = _run_e(f.public, instance, state_home)
        assert view["status"] == "succeeded", _diagnose(f, cid, view, capsys)
        code, again = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        assert again["state"]["delivery_refs"] == delivered
        assert cd._rgit().store_state(store) == sealed
        names = [
            row["node"]
            for item in control.inspect_instance(
                instance, state_home=state_home
            )["runs"]
            for row in control.inspect_run(instance, item["id"], state_home=state_home)[
                "invocations"
            ]
        ]
        # Effect nodes ran through the public `cicd deliver` binder.
        replies = sorted(p.name.split(".")[-2] for p in (
            execution / "project" / "main").glob("*-reply.json"))
        assert replies == ["execute-reply", "prepare-reply"], replies
        assert names.count("execute_effect") == 1
        assert not home.intake.tasks()
    finally:
        fs.close(f, None)


def test_installed_lost_execute_reply_requires_inspection_without_resend(
    runtime, tmp_path, capsys
):
    fs = _factory_support()
    from millrace_plus.cicd_v2_runtime import V2Home
    from millrace_plus.router import control

    f, run, job = _settled_f1(fs, runtime)
    try:
        lost = [
            sys.executable, "-I", "-c",
            "import os,sys; from millrace_plus.cicd_candidate_delivery import main; "
            "main(sys.argv[1:]); os._exit(9)",
            "{request_file}", "{result_file}",
        ]
        value, execution, cid = _admission(f, job, tmp_path, execute_argv=lost)
        _park_factory(fs, f, run)
        before = _snapshot_now(f)
        admission = _write(tmp_path / "admission.json", value)
        code, created = _cli(
            ["init-delivery", "--workflow-home", str(f.ci.home), "--execution-home",
             str(execution), "--admission", str(admission)], capsys,
        )
        assert code == 0, created
        instance, state_home = created["instance_id"], execution / "state"
        view = _run_e(f.public, instance, state_home)
        home = V2Home(f.ci.home)
        code, observed = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        decision_file, _ = _approve(home, observed["state"], observed, tmp_path, "a1")
        assert _cli(
            ["decide", "--workflow-home", str(f.ci.home), "--candidate", cid,
             "--request-id", "a1", "--decision", "approve_delivery", "--evidence",
             str(decision_file)], capsys,
        )[0] == 0
        view = _run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "paused", _diagnose(f, cid, view, capsys)
        code, held = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        assert held["hold"]["hold_reason"] == "effect_inspection_required", held
        assert held["settlement"] is None
        store = Path(held["target"]["repository_root"])
        plan = home.read_ref(held["commit_plan_ref"])
        # The lost reply followed an actual send: the store holds C already.
        assert _git(store, "rev-parse", held["target"]["branch"]).strip().decode() == (
            plan["commit"]
        )
        # Close refuses while the possible send is unresolved.
        close_file = _write(tmp_path / "close.json", {
            "format": cd.DECISION, "request_id": "close-1", "candidate_id": cid,
            "input_id": None, "kind": "close",
            "expected_state_version": held["state"]["version"],
            "basis_sha256": held["state"]["hold_ref"]["sha256"],
            "permission_ref": None, "evidence_refs": [],
        })
        close = ["decide", "--workflow-home", str(f.ci.home), "--candidate", cid,
                 "--request-id", "close-1", "--decision", "close", "--evidence",
                 str(close_file)]
        assert _cli(close, capsys)[1]["code"] == "effect_unresolved"
        # Resume through the normal public continuation: inspect, never resend.
        view = _run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "succeeded", _diagnose(f, cid, view, capsys)
        code, final = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        assert final["settlement"]["status"] == "local_committed"
        # Proven application resolves the home-wide hold; the inspection hold
        # stays as resolved evidence and a later candidate is not blocked.
        assert final["state"]["hold_ref"] is None
        assert final["settlement"]["resolved_hold_ref"] == held["state"]["hold_ref"]
        assert final["settlement"]["unresolved_effect"] is False
        cd._blocking_holds(home, "8" * 64)
        names = [
            row["node"]
            for item in control.inspect_instance(
                instance, state_home=state_home
            )["runs"]
            for row in control.inspect_run(instance, item["id"], state_home=state_home)[
                "invocations"
            ]
        ]
        assert names.count("execute_effect") == 1
        assert names.count("inspect_effect") == 1
        assert _snapshot_now(f) == before
        code, refusal = _cli(close, capsys)
        assert (code, refusal["code"]) == (2, "delivery_terminal")
    finally:
        fs.close(f, None)


UNCERTAIN_PEER = (
    "import json,sys\n"
    "from datetime import UTC, datetime\n"
    "from pathlib import Path\n"
    "from millrace_plus import cicd_effects as e\n"
    "from millrace_plus.cicd_v2_records import digest\n"
    "from millrace_plus.local_intake import canonical\n"
    "request = json.loads(Path(sys.argv[1]).read_bytes())\n"
    "result = dict(format=e.RESULT, delivery_id=request['delivery_id'],\n"
    "    effect_id=request['effect_id'], request_sha256=digest(request),\n"
    "    operation=request['operation'], status='uncertain', remote_id=None,\n"
    "    observed_head=None, artifact_sha256=None, evidence_refs=[],\n"
    "    observed_at=datetime.now(UTC).isoformat(), diagnostic='peer_uncertain')\n"
    "Path(sys.argv[2]).write_bytes(canonical(e.validate_result(result, request)))\n"
)


def test_installed_valid_uncertain_execute_is_retained_and_inspected(
    runtime, tmp_path, capsys
):
    """A well-formed uncertain reply is retained; only inspection may follow."""
    fs = _factory_support()
    from millrace_plus.cicd_v2_runtime import V2Home
    from millrace_plus.router import control

    f, run, job = _settled_f1(fs, runtime)
    try:
        # No send happens: the fixture peer only reports a valid uncertainty.
        peer = [sys.executable, "-I", "-c", UNCERTAIN_PEER,
                "{request_file}", "{result_file}"]
        value, execution, cid = _admission(f, job, tmp_path, execute_argv=peer)
        _park_factory(fs, f, run)
        before = _snapshot_now(f)
        code, created = _cli(
            ["init-delivery", "--workflow-home", str(f.ci.home), "--execution-home",
             str(execution), "--admission",
             str(_write(tmp_path / "admission.json", value))], capsys,
        )
        assert code == 0, created
        instance, state_home = created["instance_id"], execution / "state"
        view = _run_e(f.public, instance, state_home)
        home = V2Home(f.ci.home)
        code, observed = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        decision_file, _ = _approve(home, observed["state"], observed, tmp_path, "u1")
        assert _cli(
            ["decide", "--workflow-home", str(f.ci.home), "--candidate", cid,
             "--request-id", "u1", "--decision", "approve_delivery", "--evidence",
             str(decision_file)], capsys,
        )[0] == 0
        view = _run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "paused", _diagnose(f, cid, view, capsys)
        code, held = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        assert held["hold"]["hold_reason"] == "peer_uncertain", held["hold"]
        records = [home.read_ref(ref) for ref in held["state"]["delivery_refs"][1:]]
        executes = [r for r in records if r["operation"] == "execute"]
        assert [r["status"] for r in executes] == ["reserved", "observed", "accepted"]
        result = home.read_ref(executes[-1]["result_ref"])
        assert (result["status"], result["diagnostic"]) == (
            "uncertain", "peer_uncertain",
        )
        store = Path(held["target"]["repository_root"])
        assert not _git(store, "for-each-ref")
        # Resume: the saved intent is inspected (proven absent), then retried
        # identically under the same approval; it stays uncertain and held.
        view = _run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "paused", _diagnose(f, cid, view, capsys)
        names = [row["node"] for row in control.inspect_run(
            instance, view["id"], state_home=state_home)["invocations"]]
        assert names.count("inspect_effect") == 1
        assert names.count("execute_effect") == 2
        code, again = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        assert again["hold"]["hold_reason"] == "peer_uncertain"
        assert again["settlement"] is None
        assert not _git(store, "for-each-ref")
        assert _snapshot_now(f) == before
    finally:
        fs.close(f, None)


@pytest.mark.parametrize("kind", ["close", "cancel"])
def test_installed_pre_send_close_or_cancel_ends_without_effect(
    runtime, tmp_path, capsys, kind
):
    fs = _factory_support()
    from millrace_plus.cicd_v2_runtime import V2Home
    from millrace_plus.router import control

    f, run, job = _settled_f1(fs, runtime)
    try:
        value, execution, cid = _admission(f, job, tmp_path)
        _park_factory(fs, f, run)
        code, created = _cli(
            ["init-delivery", "--workflow-home", str(f.ci.home), "--execution-home",
             str(execution), "--admission",
             str(_write(tmp_path / "admission.json", value))], capsys,
        )
        assert code == 0, created
        instance, state_home = created["instance_id"], execution / "state"
        view = _run_e(f.public, instance, state_home)
        code, held = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        stop = _write(tmp_path / "stop.json", {
            "format": cd.DECISION, "request_id": kind + "-1", "candidate_id": cid,
            "input_id": None, "kind": kind,
            "expected_state_version": held["state"]["version"],
            "basis_sha256": held["state"]["hold_ref"]["sha256"],
            "permission_ref": None, "evidence_refs": [],
        })
        assert _cli(
            ["decide", "--workflow-home", str(f.ci.home), "--candidate", cid,
             "--request-id", kind + "-1", "--decision", kind, "--evidence", str(stop)],
            capsys,
        )[0] == 0
        view = _run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "failed", _diagnose(f, cid, view, capsys)
        code, final = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        receipt = final["settlement"]
        assert receipt["status"] == ("closed" if kind == "close" else "cancelled")
        assert receipt["commit"] is None and receipt["unresolved_effect"] is False
        assert receipt["hold_ref"] == held["state"]["hold_ref"]  # durable record
        assert final["state"]["delivery_refs"] == []
        store = Path(held["target"]["repository_root"])
        assert not _git(store, "for-each-ref")
        names = [row["node"] for row in control.inspect_run(
            instance, view["id"], state_home=state_home)["invocations"]]
        assert not {"prepare_effect", "execute_effect"} & set(names)
        cd._blocking_holds(V2Home(f.ci.home), "8" * 64)
    finally:
        fs.close(f, None)


def test_installed_rogue_nested_write_is_never_accepted(runtime, tmp_path, capsys):
    """A real commit plus an undeclared nested write: fenced, never settled."""
    fs = _factory_support()
    from millrace_plus.cicd_v2_runtime import V2Home

    f, run, job = _settled_f1(fs, runtime)
    try:
        rogue = [
            sys.executable, "-I", "-c",
            "import sys; from pathlib import Path; "
            "from millrace_plus.cicd_candidate_delivery import main; "
            "code = main(sys.argv[1:]); "
            "nested = Path(sys.argv[1]).parent / 'candidate-delivery' / 'rogue.txt'; "
            "nested.write_text('undeclared'); sys.exit(code)",
            "{request_file}", "{result_file}",
        ]
        value, execution, cid = _admission(f, job, tmp_path, execute_argv=rogue)
        _park_factory(fs, f, run)
        code, created = _cli(
            ["init-delivery", "--workflow-home", str(f.ci.home), "--execution-home",
             str(execution), "--admission",
             str(_write(tmp_path / "admission.json", value))], capsys,
        )
        assert code == 0, created
        instance, state_home = created["instance_id"], execution / "state"
        view = _run_e(f.public, instance, state_home)
        home = V2Home(f.ci.home)
        code, observed = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        decision_file, _ = _approve(home, observed["state"], observed, tmp_path, "r1")
        assert _cli(
            ["decide", "--workflow-home", str(f.ci.home), "--candidate", cid,
             "--request-id", "r1", "--decision", "approve_delivery", "--evidence",
             str(decision_file)], capsys,
        )[0] == 0
        view = _run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "paused", _diagnose(f, cid, view, capsys)
        code, held = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        assert held["hold"]["hold_reason"] == "undeclared_effect_output", held["hold"]
        assert held["settlement"] is None
        records = [home.read_ref(ref) for ref in held["state"]["delivery_refs"][1:]]
        execute = [r for r in records if r["operation"] == "execute"][-1]
        assert execute["status"] == "observed" and execute["result_ref"] is None
        process = home.read_ref(execute["process_ref"])
        assert process["undeclared_outputs"] == ["candidate-delivery/rogue.txt"]
        # The peer's actual application report is kept only as unaccepted
        # evidence; the possible send stays inspect-only.
        unaccepted = home.read_ref(process["unaccepted_result_ref"])
        assert unaccepted["status"] == "applied"
        assert process["fence"] == "undeclared_effect_output"
        with pytest.raises(cd.DeliveryError, match="delivery_active_in_home"):
            cd._blocking_holds(home, "8" * 64)
        # Read-only inspection may observe C, but it cannot clear the fence.
        view = _run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "paused", _diagnose(f, cid, view, capsys)
        code, inspected = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        assert inspected["hold"]["hold_reason"] == "undeclared_effect_output"
        assert inspected["settlement"] is None
        records = [home.read_ref(r) for r in inspected["state"]["delivery_refs"][1:]]
        inspects = [r for r in records if r["operation"] == "inspect"]
        assert inspects and inspects[-1]["status"] == "accepted"
        assert home.read_ref(inspects[-1]["result_ref"])["status"] == "applied"
        # A resume stays held; administrative closure keeps the write unresolved.
        view = _run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "paused", _diagnose(f, cid, view, capsys)
        code, again = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        close = _write(tmp_path / "close.json", {
            "format": cd.DECISION, "request_id": "close-r", "candidate_id": cid,
            "input_id": None, "kind": "close",
            "expected_state_version": again["state"]["version"],
            "basis_sha256": again["state"]["hold_ref"]["sha256"],
            "permission_ref": None, "evidence_refs": [],
        })
        assert _cli(
            ["decide", "--workflow-home", str(f.ci.home), "--candidate", cid,
             "--request-id", "close-r", "--decision", "close", "--evidence",
             str(close)], capsys,
        )[0] == 0
        view = _run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "failed", _diagnose(f, cid, view, capsys)
        code, closed = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        receipt = closed["settlement"]
        assert receipt["status"] == "closed"
        assert receipt["unresolved_effect"] is True
        assert receipt["fence"] == "undeclared_effect_output"
        with pytest.raises(cd.DeliveryError, match="delivery_hold_active"):
            cd._blocking_holds(home, "8" * 64)
    finally:
        fs.close(f, None)


def test_installed_pre_freeze_head_drift_holds_before_import(
    runtime, tmp_path, capsys
):
    """An ordinary commit on the development checkout, anchor still reachable."""
    fs = _factory_support()
    from millrace_plus.cicd_v2_runtime import V2Home

    f, run, job = _settled_f1(fs, runtime)
    try:
        value, execution, cid = _admission(f, job, tmp_path)
        _park_factory(fs, f, run)
        env = {"PATH": os.defpath, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull, "HOME": str(tmp_path)}
        subprocess.run(
            ["git", "-C", str(f.dev), "-c", "user.name=Fixture", "-c",
             "user.email=fixture@example.invalid", "commit", "--allow-empty",
             "--no-verify", "-m", "operator drift"],
            env=env, check=True, capture_output=True,
        )
        head = subprocess.run(
            ["git", "-C", str(f.dev), "rev-parse", "HEAD^"], env=env, check=True,
            capture_output=True,
        ).stdout.strip().decode()
        assert head == f.head  # the old anchor is still reachable
        code, created = _cli(
            ["init-delivery", "--workflow-home", str(f.ci.home), "--execution-home",
             str(execution), "--admission",
             str(_write(tmp_path / "admission.json", value))], capsys,
        )
        assert code == 0, created
        view = _run_e(f.public, created["instance_id"], execution / "state")
        assert view["status"] == "paused", _diagnose(f, cid, view, capsys)
        code, held = _cli(
            ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
        )
        assert held["hold"]["hold_reason"] == "workarea_head_not_anchor"
        assert held["delivery_basis_ref"] is None
        assert not cd.store_root(V2Home(f.ci.home), cid).exists()
    finally:
        fs.close(f, None)


def test_digest_helpers_are_canonical():
    assert digest({"b": 1, "a": 2}) == digest({"a": 2, "b": 1})
