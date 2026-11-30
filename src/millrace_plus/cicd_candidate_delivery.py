"""Retained-tree candidate delivery for one settled F1 candidate (v0.23.3 local).

`init-delivery` admits one exact `local_candidate` outcome from a Software
Factory home whose CI v2 validation home is ``H``. It captures the admission,
registers the bundled ``cicd-delivery`` graph as a separate Core instance in
the execution home ``E`` and starts no run. ``H`` keeps a versioned delivery
state keyed by ``candidate_id`` under its evidence workspace. The CI intake is
not used: ``input_id`` stays null and no second validation claim exists.

Graph nodes run in ``E``. Each binds to E's exact public invocation; effect
history, locks and evidence remain in ``H``. The local commit writes one exact
commit object into a job-owned bare store in ``H``'s effect-owned storage,
outside both workareas, from the anchor parent ``P`` and the accepted tree
``T``. Workarea writers are excluded through public controls and the grant;
both workareas (source, products, HEAD, index, refs, reflogs and object store)
are snapshotted before the parent import and again after the commit, under the
existing nonblocking owner locks.

A hosted admission (non-null ``hosted``, ``wait_policy`` and
``credential_locator``) selects the separate ``cicd-hosted-delivery`` graph.
After the local commit it seals the store and freezes, one at a time, a
separately approved create-only ``push``, one ``pull_request`` (create or an
authorized reuse) and one read-only ``remote_checks`` effect, each pinning
its predecessor. Hosted steps use only the sealed object, retained evidence
and E's run facts; they never reopen either workarea. A local admission keeps
the original graph, v1 state and ``local_committed`` receipt unchanged.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import stat
import sys
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import check_contracts as cc
from . import cicd_effects as effects
from . import cicd_hosted_github as hg
from . import cicd_v2_records as vr
from .cicd_records import CicdError
from .cicd_source import (
    canonical_dir,
    filesystem_identity,
    git_head,
    overlap,
    snapshot_policy,
    source_identity,
    write_exact,
    write_replace,
)
from .local_intake import IntakeError, canonical, strict_json

REFUSALS = (CicdError, vr.CicdV2Error, IntakeError)

ADMISSION = "millrace-plus-cicd-candidate-delivery-admission/v1"
GRANT = "millrace-plus-cicd-workarea-grant/v1"
AUTHORITY = "millrace-plus-cicd-delivery-authority/v1"
STATE = "millrace-plus-cicd-candidate-delivery-state/v1"
# Hosted deliveries only: v1 fields plus the local receipt, the frozen but not
# yet approved successor basis, and the effect wait records.
STATE_V2 = "millrace-plus-cicd-candidate-delivery-state/v2"
HOSTED_BASIS = "millrace-plus-cicd-hosted-basis/v1"
WAIT = "millrace-plus-cicd-effect-wait/v1"
KIND_ORDER = ("commit", "push", "pull_request", "remote_checks")
EXECUTION = "millrace-plus-cicd-delivery-execution/v1"
SNAPSHOT = "millrace-plus-cicd-workarea-snapshot/v1"
EXCLUSION = "millrace-plus-cicd-workarea-exclusion/v1"
BASIS = "millrace-plus-cicd-retained-tree-basis/v1"
DELIVERY = "millrace-plus-cicd-candidate-effect-delivery/v1"
DECISION = "millrace-plus-cicd-candidate-decision/v1"
REPORT = "millrace-plus-cicd-candidate-delivery-report/v1"
RECEIPT = "millrace-plus-cicd-candidate-delivery-receipt/v1"
OPERATIONS = ("freeze_delivery", "prepare_effect", "execute_effect", "inspect_effect")
HOSTED_OPERATIONS = (*OPERATIONS, "wait_effect")
PHASES = (
    "freeze_delivery",
    "hold",
    "guard_delivery",
    "prepare_effect",
    "execute_effect",
    "inspect_effect",
    "wait_effect",
    "settle",
)
TEMPLATE = Path(__file__).parent / "cicd_delivery_graph"
HOSTED_TEMPLATE = Path(__file__).parent / "cicd_hosted_delivery_graph"
TERMINAL_RUNS = {"succeeded", "failed", "cancelled"}

__all__ = [
    "init_delivery",
    "status",
    "decide",
    "step",
    "operate_delivery",
    "definition_sha256",
    "main",
]


class DeliveryError(CicdError):
    """A stable refusal code for candidate delivery."""


def _err(code: str) -> DeliveryError:
    return DeliveryError(code)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _read(path: Path, *, limit: int | None = None) -> bytes:
    from .cicd_v2_runtime import _read as read

    return read(path, limit=limit)


def _read_template(path: Path) -> bytes:
    from .cicd_v2_runtime import _read as read

    # Wheel installers may hardlink bundled assets from their package cache.
    return read(path, allow_hardlinks=True)


def _object(raw: bytes) -> dict[str, Any]:
    value = strict_json(raw)
    if not isinstance(value, dict):
        raise _err("invalid_record")
    return value


def _now() -> str:
    return datetime.now(UTC).isoformat()


def definition_sha256() -> str:
    """The bundled delivery graph digest an operator authority pins."""
    return _sha(_read_template(TEMPLATE / "workflow.json"))


def hosted_definition_sha256() -> str:
    """The bundled hosted delivery graph template digest a hosted authority pins."""
    return _sha(_read_template(HOSTED_TEMPLATE / "workflow.json"))


def hosted_graph_bytes(policy: Mapping[str, Any]) -> bytes:
    """The captured hosted graph: the wait node deadline covers one cadence slice."""
    graph = _object(_read_template(HOSTED_TEMPLATE / "workflow.json"))
    node = graph["planes"]["main"]["nodes"]["wait_effect"]
    node["invoke"]["timeout_seconds"] = hg.wait_deadline_seconds(policy)
    return (json.dumps(graph, indent=2, sort_keys=True) + "\n").encode()


def hooks_root(home: Any, candidate_id: str) -> Path:
    return _delivery_dir(home, candidate_id) / "hosted-hooks"


def _rgit():
    try:
        from . import cicd_retained_git as rgit
    except ImportError as exc:
        raise _err("retained_git_module_unavailable") from exc
    return rgit


# ---------------------------------------------------------------- admission


def _ref_text(value: object, code: str) -> str:
    text = vr._text(value, code)
    if (
        not text.startswith("refs/heads/")
        or text == "refs/heads/"
        or any(part in {"", ".", ".."} for part in text.split("/"))
        or any(ch in text for ch in " ~^:?*[\\\x7f")
        or any(ord(ch) < 0x20 for ch in text)
        or text.endswith((".lock", "/", "."))
        or "@{" in text
    ):
        raise _err(code)
    return text


def _identity(value: object, code: str) -> dict[str, Any]:
    obj = vr._fields(value, ("author", "committer"), code)
    for side in ("author", "committer"):
        person = vr._fields(obj[side], ("name", "email", "timestamp", "offset"), code)
        vr._text(person["name"], code)
        vr._text(person["email"], code)
        if type(person["timestamp"]) is not int or person["timestamp"] < 0:
            raise _err(code)
        offset = person["offset"]
        if (
            not isinstance(offset, str)
            or len(offset) != 5
            or offset[0] not in "+-"
            or not offset[1:].isdigit()
        ):
            raise _err(code)
    return obj


def store_root(home: Any, candidate_id: str) -> Path:
    return home.workspace / "candidate-delivery" / candidate_id / "store.git"


def _delivery_dir(home: Any, candidate_id: str) -> Path:
    return home.workspace / "candidate-delivery" / candidate_id


def validate_admission(value: object, home: Any) -> dict[str, Any]:
    """Exact admission fieldset; F1 facts are checked separately by `admit`."""
    code = "invalid_delivery_admission"
    obj = vr._record(
        value,
        (
            "format", "admission_id", "issuer", "candidate_id", "workflow_home",
            "execution_home", "factory", "donor", "delivery_ref", "identity",
            "message", "adapters", "outputs", "grant", "authority", "hosted",
            "wait_policy", "credential_locator",
        ),
        ADMISSION,
        code,
    )
    vr._text(obj["admission_id"], code)
    vr._text(obj["issuer"], code)
    cid = vr._sha(obj["candidate_id"], code)
    if obj["workflow_home"] != str(home.home):
        raise _err("delivery_workflow_home_mismatch")
    vr._absolute(obj["execution_home"], code)
    factory = vr._fields(
        obj["factory"], ("factory_home", "job_id", "outcome_ref"), code
    )
    vr._absolute(factory["factory_home"], code)
    vr._text(factory["job_id"], code)
    vr._ref(factory["outcome_ref"], code)
    vr._enum(obj["donor"], ("validation", "development"), code)
    _ref_text(obj["delivery_ref"], code)
    _identity(obj["identity"], code)
    message = obj["message"]
    if not isinstance(message, str) or not message.endswith("\n") or "\0" in message:
        raise _err(code)
    hosted = obj["hosted"] is not None
    adapters = vr._fields(
        obj["adapters"], ("commit", *hg.KINDS) if hosted else ("commit",), code
    )
    rows = []
    for kind in adapters:
        adapter = vr._fields(adapters[kind], ("prepare", "execute", "inspect"), code)
        rows += [adapter[name] for name in ("prepare", "execute", "inspect")]
    vr._commands(rows, home.config["path_policy_ref"], home.policy)
    for row in rows:
        argv = row["argv"]
        if (
            row["expected_products"]
            or row["cwd"] != "."
            or argv.count("{request_file}") != 1
            or argv.count("{result_file}") != 1
            or any(
                "{" in arg or "}" in arg
                for arg in argv
                if arg not in {"{request_file}", "{result_file}"}
            )
        ):
            raise _err("invalid_delivery_adapter")
    outputs = vr._fields(obj["outputs"], ("repository_root",), code)
    if outputs["repository_root"] != str(store_root(home, cid)):
        raise _err("delivery_output_undeclared")
    grant = vr._record(
        obj["grant"],
        (
            "format", "grant_id", "issuer", "candidate_id", "development_root",
            "validation_root", "factory_home", "lad_service_home", "covers",
        ),
        GRANT,
        "invalid_workarea_grant",
    )
    _validate_issuers(grant, obj["authority"])
    if grant["candidate_id"] != cid or grant["covers"] != [
        "before_snapshots",
        "retained_tree_commit",
        "after_snapshots",
    ]:
        raise _err("invalid_workarea_grant")
    authority = vr._record(
        obj["authority"],
        (
            "format", "issuer", "candidate_id", "workflow_home", "execution_home",
            "operations", "storage_root", "definition_sha256",
        ),
        AUTHORITY,
        "invalid_delivery_authority",
    )
    if (
        authority["candidate_id"] != cid
        or authority["workflow_home"] != obj["workflow_home"]
        or authority["execution_home"] != obj["execution_home"]
        or authority["operations"]
        != list(HOSTED_OPERATIONS if hosted else OPERATIONS)
        or authority["storage_root"] != "candidate-delivery/" + cid
        or authority["definition_sha256"]
        != (hosted_definition_sha256() if hosted else definition_sha256())
    ):
        raise _err("invalid_delivery_authority")
    if not hosted:
        for key in ("hosted", "wait_policy", "credential_locator"):
            if obj[key] is not None:
                raise _err("hosted_delivery_unqualified")
        return obj
    hg.validate_hosted(obj)
    if obj["hosted"]["git"]["hooks_path"] != str(hooks_root(home, cid)):
        raise _err("delivery_output_undeclared")
    return obj


def _validate_issuers(grant: Mapping[str, Any], authority: object) -> None:
    """Grant ID and both issuers are nonblank factual text (existing rule)."""
    vr._text(grant.get("grant_id"), "invalid_workarea_grant")
    vr._text(grant.get("issuer"), "invalid_workarea_grant")
    if not isinstance(authority, dict):
        raise _err("invalid_delivery_authority")
    vr._text(authority.get("issuer"), "invalid_delivery_authority")


def _factory(admission: Mapping[str, Any]) -> Any:
    from .factory_runtime import Home

    return Home(Path(admission["factory"]["factory_home"]))


def admit(home: Any, admission: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve and verify the exact settled F1 candidate; never repairs records."""
    from . import factory_candidate as fc
    from . import factory_records as fr

    cid = admission["candidate_id"]
    if home.config["source_policy"]["mode"] != "factory":
        raise _err("delivery_requires_factory_home")
    fh = _factory(admission)
    if fh.ci.home != home.home:
        raise _err("delivery_factory_home_mismatch")
    job = admission["factory"]["job_id"]
    outcome_ref = admission["factory"]["outcome_ref"]
    outcome = fr.validate_record(
        fh.read_ref(outcome_ref), "millrace-plus-factory-outcome/v1"
    )
    rows = fh.intake.tasks(job)
    if (
        outcome["job_id"] != job
        or outcome["status"] != "local_candidate"
        or outcome["factory_id"] != fh.factory_id
        or len(rows) != 1
        or rows[0]["status"] != "succeeded"
        or fh.read_ref(outcome["terminal_receipt_ref"]) != rows[0]["terminal_receipt"]
    ):
        raise _err("delivery_outcome_not_settled")
    fc.outcome_input(fh, outcome)
    receipt = fh.read_ref(outcome["terminal_receipt_ref"])
    disposition = fr.validate_record(
        fh.read_ref(receipt["evidence_ref"]), "millrace-plus-factory-disposition/v1"
    )
    if (
        disposition["candidate_ref"] != outcome["candidate_ref"]
        or disposition["status"] != "succeeded"
        or disposition["restoration_ref"] is None
        or disposition["synchronization_ref"] is None
        or not disposition["closure_refs"]
        or outcome["restoration_ref"] is None
        or not outcome["closure_refs"]
    ):
        raise _err("delivery_outcome_evidence_incomplete")
    sync = fh.read_ref(disposition["synchronization_ref"])
    if sync.get("status") != "accepted" or sync.get("candidate_ref") != outcome[
        "candidate_ref"
    ]:
        raise _err("delivery_synchronization_unproven")
    for item in [outcome["restoration_ref"], *outcome["closure_refs"]]:
        fh.raw_ref(item)
    chain = fh.base_chain(fh.base_ref())
    matches = [row for row in chain if row["outcome_ref"] == outcome_ref]
    if len(matches) != 1:
        raise _err("delivery_base_projection_missing")
    base = matches[0]
    if (
        base["candidate_ref"] != outcome["candidate_ref"]
        or base["previous_ref"] != outcome["accepted_base_ref"]
    ):
        raise _err("delivery_base_projection_changed")
    prior_base = fr.validate_base(fh.read_ref(outcome["accepted_base_ref"]))
    if prior_base["previous_ref"] is not None or prior_base["outcome_ref"] is not None:
        # Only the configured F1 anchor is an admitted Git parent in this profile.
        raise _err("candidate_base_not_anchor")
    candidate = vr.validate_candidate(home.read_ref(outcome["candidate_ref"]))
    prior = vr.validate_candidate(home.read_ref(prior_base["candidate_ref"]))
    anchor = fh.config["anchor"]["head_sha"]
    if candidate["candidate_id"] != cid:
        raise _err("delivery_candidate_mismatch")
    if (
        candidate["anchor_head"] != anchor
        or prior["anchor_head"] != anchor
        or prior["prior_candidate_id"] is not None
        or prior["base_tree_sha256"] != prior["candidate_tree_sha256"]
        or candidate["prior_candidate_id"] != prior["candidate_id"]
        or candidate["base_tree_sha256"] != prior["candidate_tree_sha256"]
    ):
        raise _err("candidate_base_not_anchor")
    if candidate["config_ref"] != home.config_ref:
        raise _err("delivery_candidate_config_changed")
    tree = vr.validate_tree(home.read_ref(candidate["tree_manifest_ref"]))
    base_tree = vr.validate_tree(home.read_ref(prior["tree_manifest_ref"]))
    delta = vr.validate_delta(home.read_ref(candidate["delta_ref"]))
    if (
        vr.tree_digest(tree) != candidate["candidate_tree_sha256"]
        or vr.tree_digest(base_tree) != prior["candidate_tree_sha256"]
        or delta["base_tree_sha256"] != prior["candidate_tree_sha256"]
        or delta["candidate_tree_sha256"] != candidate["candidate_tree_sha256"]
        or not delta["changes"]
    ):
        raise _err("delivery_candidate_evidence_changed")
    for change in delta["changes"]:
        path = change["path"]
        if path == ".github/workflows" or path.startswith(".github/workflows/"):
            raise _err("delivery_hosted_definition_changed")
        if change["after"] is not None:
            payload = _read(home.resolve_ref(change["after"]["payload_ref"]))
            if _sha(payload) != change["after"]["sha256"]:
                raise _err("delivery_payload_changed")
    for entry in tree["entries"]:
        home.resolve_ref(entry["payload_ref"])
    verifications = []
    for ref in outcome["verification_refs"]:
        record = vr.validate_candidate_verification(home.read_ref(ref))
        if record["candidate_id"] == cid:
            verifications.append((ref, record))
    if len(verifications) != 1 or verifications[0][1]["status"] != "verified":
        raise _err("delivery_verification_unaccepted")
    verification_ref, verification = verifications[0]
    if verification["config_sha256"] != home.config_sha256:
        raise _err("delivery_verification_changed")
    job_facts = fh.facts(fh.state(job))
    review = vr.validate_review(home.read_ref(outcome["review_ref"]))
    restoration = home.read_ref(outcome["restoration_ref"])
    operation_ref = restoration.get("operation_ref")
    if not isinstance(operation_ref, dict):
        raise _err("delivery_restoration_unproven")
    restoration_op = vr.validate_materialization_operation(home.read_ref(operation_ref))
    checks = []
    for ref in verification["checks_refs"]:
        accepted = cc.validate_completion_acceptance(
            home.read_ref(ref), "public_core_completion"
        )
        receipt_ref = accepted["process_receipt_ref"]
        checks.append((accepted, vr.validate_check(home.read_ref(receipt_ref))))
    sync = fh.read_ref(disposition["synchronization_ref"])
    sync_tree = vr.validate_tree(home.read_ref(sync["tree_ref"]))
    sync_closure = home.read_ref(sync["closure_ref"])
    baseline = fh.read_ref(fh.record["development_baseline_ref"])
    plan_ref = restoration.get("plan_ref")
    if not isinstance(plan_ref, dict):
        raise _err("delivery_restoration_unproven")
    restore_plan = home.read_ref(plan_ref)
    restore_intent = home.read_ref(restoration_op["write_intent_ref"])
    restore_completion = home.read_ref(restoration["completion_ref"])
    sync_done_ref = job_facts.get("synchronization_completion_ref")
    if not isinstance(sync_done_ref, dict):
        raise _err("delivery_synchronization_unproven")
    sync_completion = home.read_ref(sync_done_ref)
    f1_refs = check_f1_binding(
        cid=cid,
        anchor=anchor,
        candidate=candidate,
        outcome_ref=outcome_ref,
        outcome=outcome,
        disposition_ref=receipt["evidence_ref"],
        disposition=disposition,
        job_facts=job_facts,
        verification_ref=verification_ref,
        verification=verification,
        review=review,
        restoration=restoration,
        restoration_op=restoration_op,
        checks=checks,
        tree=tree,
        sync=sync,
        sync_tree=sync_tree,
        sync_closure=sync_closure,
        foreign_paths=list(baseline["foreign_dirty_paths"]),
        restore_plan_ref=plan_ref,
        restore_plan=restore_plan,
        restore_intent=restore_intent,
        restore_completion=restore_completion,
        sync_completion=sync_completion,
    )
    for item in [*f1_refs["closure_refs"], restoration["completion_ref"]]:
        home.resolve_ref(item)
    dev_root = Path(fh.config["development_lane"]["target_root"])
    grant = admission["grant"]
    if (
        grant["development_root"] != str(dev_root)
        or grant["validation_root"] != str(home.target)
        or grant["factory_home"] != str(fh.home)
        or grant["lad_service_home"]
        != str(fh.config["development_lane"]["service_home"])
    ):
        raise _err("workarea_grant_mismatch")
    donor = home.target if admission["donor"] == "validation" else dev_root
    return {
        "factory": fh,
        "outcome": outcome,
        "candidate_ref": outcome["candidate_ref"],
        "candidate": candidate,
        "prior_candidate_ref": prior_base["candidate_ref"],
        "tree": tree,
        "base_tree": base_tree,
        "delta": delta,
        "verification_ref": verification_ref,
        "f1_refs": f1_refs,
        "source_after_sha256": verification["observed_source_sha256"],
        "anchor": anchor,
        "development_root": dev_root,
        "validation_root": home.target,
        "donor_root": donor,
    }


def check_f1_binding(
    *, cid: str, anchor: str, candidate: Mapping[str, Any], outcome_ref: dict,
    outcome: Mapping[str, Any], disposition_ref: dict,
    disposition: Mapping[str, Any], job_facts: Mapping[str, Any],
    verification_ref: dict, verification: Mapping[str, Any],
    review: Mapping[str, Any], restoration: Mapping[str, Any],
    restoration_op: Mapping[str, Any],
    checks: list[tuple[Mapping[str, Any], Mapping[str, Any]]],
    tree: Mapping[str, Any], sync: Mapping[str, Any],
    sync_tree: Mapping[str, Any], sync_closure: Mapping[str, Any],
    foreign_paths: list[str], restore_plan_ref: dict,
    restore_plan: Mapping[str, Any], restore_intent: Mapping[str, Any],
    restore_completion: Mapping[str, Any], sync_completion: Mapping[str, Any],
) -> dict[str, Any]:
    """Prove one subject and exact equality across the settled F1 records.

    Inputs are already format-validated F1/CI records. Returns the bound refs
    pinned in the approved basis, so history cannot accept a substituted set.
    """
    shared = (
        ("candidate_ref", "candidate_ref"),
        ("accepted_base_ref", "prior_base_ref"),
        ("verification_refs", "verification_refs"),
        ("review_ref", "review_ref"),
        ("closure_refs", "closure_refs"),
        ("restoration_ref", "restoration_ref"),
    )
    if any(outcome[a] != disposition[b] for a, b in shared):
        raise _err("delivery_outcome_disposition_mismatch")
    closure = [
        *job_facts.get("completion_refs", []),
        *([job_facts["lad_park_ref"]] if job_facts.get("lad_park_ref") else []),
    ]
    if (
        job_facts.get("accepted") is not True
        or job_facts.get("outcome_ref") != outcome_ref
        or job_facts.get("disposition_ref") != disposition_ref
        or job_facts.get("candidate_ref") != disposition["candidate_ref"]
        or job_facts.get("verification_ref") != verification_ref
        or disposition["verification_refs"] != [verification_ref]
        or job_facts.get("review_ref") != disposition["review_ref"]
        or job_facts.get("restoration_ref") != disposition["restoration_ref"]
        or job_facts.get("synchronization_ref") != disposition["synchronization_ref"]
        or closure != disposition["closure_refs"]
        or not closure
    ):
        raise _err("delivery_job_facts_mismatch")
    if (
        verification["candidate_id"] != cid
        or verification["status"] != "verified"
        or verification["observed_head"] != anchor
        or outcome["review_ref"] not in verification["review_refs"]
        or not verification["checks_refs"]
        or len(checks) != len(verification["checks_refs"])
    ):
        raise _err("delivery_verification_mismatch")
    source = verification["observed_source_sha256"]
    commands = [check["command_id"] for _, check in checks]
    if len(set(commands)) != len(commands):
        raise _err("delivery_check_subject_mismatch")
    for accepted, check in checks:
        # The F1 verify producer accepts exactly these subject facts.
        if (
            accepted["subject_ref"] != outcome["candidate_ref"]
            or accepted["command_id"] != check["command_id"]
            or check["candidate_id"] != cid
            or check["input_id"] is not None
            or check["materialization_id"] != verification["materialization_id"]
            or check["head_sha"] != anchor
            or check["status"] != "passed"
            or check["matched_failure_ids"]
            or check["source_before_sha256"] != source
            or check["source_after_sha256"] != source
        ):
            raise _err("delivery_check_subject_mismatch")
    if (
        review["candidate_id"] != cid
        or review["input_id"] is not None
        or review["verdict"] != "ACCEPT"
        or review["materialization_id"] != verification["materialization_id"]
        or review["patch_ref"] != candidate["delta_ref"]
        or review["candidate_sha256"] != source
        # Same exact accepted checks; F1 orders them per its selection plan.
        or len(review["checks_refs"]) != len(verification["checks_refs"])
        or sorted(map(canonical, review["checks_refs"]))
        != sorted(map(canonical, verification["checks_refs"]))
    ):
        raise _err("delivery_review_mismatch")
    if (
        restoration_op["operation"] != "restore"
        or restoration_op["materialization_id"] != verification["materialization_id"]
        or not isinstance(restoration.get("completion_ref"), dict)
        # The adopted restore writer completion is one of the job's closures.
        or restoration["completion_ref"] not in job_facts.get("completion_refs", [])
        or restoration.get("plan_ref") != restore_plan_ref
        or restore_plan_ref["path"]
        != str(restoration_op["operation_id"]) + ".restore-plan.json"
        or not isinstance(restore_plan, dict)
    ):
        raise _err("delivery_restoration_unproven")
    foreign = set(foreign_paths)
    synced = {
        row["path"]: row for row in sync_tree["entries"] if row["path"] not in foreign
    }
    accepted_tree = {
        row["path"]: row for row in tree["entries"] if row["path"] not in foreign
    }
    if (
        sync.get("status") != "accepted"
        or sync.get("candidate_ref") != outcome["candidate_ref"]
        or synced != accepted_tree
        or sync_tree["baseline_links"] != tree["baseline_links"]
        or sync_closure.get("closed") is not True
        or not isinstance(job_facts.get("synchronization_completion_ref"), dict)
    ):
        raise _err("delivery_synchronization_unproven")
    # Completion identity: each completion is the stopped Core completion of
    # its own persisted producer invocation, never another same-job one.
    restore_invocation = (restore_intent.get("invocation") or {}).get("invocation_id")
    sync_invocation = (job_facts.get("synchronize_context") or {}).get(
        "invocation_id"
    )
    if (
        not isinstance(restore_invocation, str)
        or restore_completion.get("invocation_id") != restore_invocation
        or restore_completion.get("effective_writer") != "stopped"
    ):
        raise _err("delivery_restoration_unproven")
    if (
        not isinstance(sync_invocation, str)
        or sync_completion.get("invocation_id") != sync_invocation
        or sync_completion.get("effective_writer") != "stopped"
        or sync_invocation == restore_invocation
    ):
        raise _err("delivery_synchronization_unproven")
    return {
        "outcome_ref": outcome_ref,
        "terminal_receipt_ref": outcome["terminal_receipt_ref"],
        "disposition_ref": disposition_ref,
        "verification_ref": verification_ref,
        "review_ref": outcome["review_ref"],
        "check_refs": list(verification["checks_refs"]),
        "restoration_ref": outcome["restoration_ref"],
        "synchronization_ref": disposition["synchronization_ref"],
        "closure_refs": list(disposition["closure_refs"]),
        "materialization_id": verification["materialization_id"],
        "restore_plan_ref": restore_plan_ref,
        "restore_completion_ref": restoration["completion_ref"],
        "restore_intent_ref": restoration_op["write_intent_ref"],
        "sync_tree_ref": sync["tree_ref"],
        "sync_closure_ref": sync["closure_ref"],
        "sync_completion_ref": job_facts["synchronization_completion_ref"],
    }


# ------------------------------------------------------- workarea exclusion


def _files(root: Path, base: Path) -> list[list[Any]]:
    """Every regular file under `root` as [relative, size, sha256]; no links."""
    rows = []
    if not root.exists():
        return rows
    for directory, names, files in os.walk(root):
        current = Path(directory)
        names.sort()
        for name in [*names, *files]:
            info = (current / name).lstat()
            if stat.S_ISLNK(info.st_mode):
                raise _err("unsafe_git_repository")
        for name in sorted(files):
            path = current / name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise _err("unsafe_git_repository")
            rows.append(
                [path.relative_to(base).as_posix(), info.st_size, _sha(_read_any(path))]
            )
    return sorted(rows)


def _read_any(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(fd)


def repository_state(root: Path) -> dict[str, Any]:
    """HEAD, raw and logical index, refs, reflogs, config and object store."""
    from .factory_candidate import index_identity

    git = root / ".git"
    info = git.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise _err("unsupported_workarea_repository")
    if (git / "objects/info/alternates").exists():
        raise _err("unsupported_workarea_repository")

    def raw(name: str) -> str | None:
        path = git / name
        return _sha(_read_any(path)) if path.exists() else None

    return {
        "head_file_sha256": raw("HEAD"),
        "head": git_head(root),
        "index_file_sha256": raw("index"),
        "logical_index_sha256": index_identity(root),
        "config_sha256": raw("config"),
        "packed_refs_sha256": raw("packed-refs"),
        "refs": _files(git / "refs", git),
        "logs": _files(git / "logs", git),
        "objects": _files(git / "objects", git),
        "locks": sorted(
            path.relative_to(git).as_posix()
            for path in git.rglob("*.lock")
        ),
    }


def _workarea(home: Any, root: Path) -> dict[str, Any]:
    view = snapshot_policy(root, home.policy, home.guards)
    return {
        "root": str(root),
        "identity": filesystem_identity(root),
        "source_sha256": source_identity(view),
        "snapshot_sha256": vr.digest(view),
        "git": repository_state(root),
    }


def _run_facts(instance: str, state_home: Path) -> dict[str, Any]:
    from .router import control

    view = control.inspect_instance(instance, state_home=state_home)
    runs = []
    for row in view["runs"]:
        status = row.get("status")
        if status not in TERMINAL_RUNS and status != "paused":
            raise _err("workarea_writer_live")
        # A terminal run status alone does not prove its writers stopped.
        run = control.inspect_run(instance, str(row["id"]), state_home=state_home)
        if (
            run.get("status") != status
            or run.get("inflight_invocations")
            or any(
                item.get("writer_state") != "stopped" for item in run["invocations"]
            )
        ):
            raise _err("workarea_writer_live")
        if any(item.get("status") == "queued" for item in run.get("controls", [])):
            raise _err("workarea_control_queued")
        runs.append({"id": row["id"], "status": status})
    return {
        "instance_id": instance,
        "state_home": str(state_home),
        "runs": runs,
        "state_version": view.get("state_version"),
    }


def _local_exclusion(fh: Any, lane: Any) -> dict[str, Any]:
    """Read-only local facts rechecked under both owner locks."""
    from . import factory_candidate as fc

    if fh.active() is not None:
        raise _err("factory_job_active")
    if any(row["status"] == "queued" for row in fh.intake.tasks()):
        raise _err("factory_job_queued")
    if any(
        row["status"] in {"queued", "claimed", "running", "held"}
        for row in lane.service.intake.tasks()
    ):
        raise _err("lad_task_active")
    lease = fc.materialization(fh)
    if lease is not None and lease["state"] != "restored":
        raise _err("ci_materialization_active")
    return {
        "factory_tasks": sorted(
            [row["task_id"], row["status"]] for row in fh.intake.tasks()
        ),
        "lad_tasks": sorted(
            [row["task_id"], row["status"]] for row in lane.service.intake.tasks()
        ),
        "materialization_id": None if lease is None else lease["materialization_id"],
    }


def exclusion(admission: Mapping[str, Any]) -> dict[str, Any]:
    """Public-control proof that Factory and LAD writers are parked (no locks)."""
    from .factory_lad import Lane

    fh = _factory(admission)
    descriptor = _object(_read(fh.home / "execution.json"))
    factory = _run_facts(
        str(descriptor["instance_id"]), Path(str(descriptor["state_home"]))
    )
    lane = Lane(fh)
    proof = lane.parked(None, caller_deadline=time.monotonic() + 30)
    if not proof["closed"]:
        raise _err(str(proof.get("reason") or "lad_lane_not_parked"))
    parent = proof.get("parent") or {}
    return {
        "format": EXCLUSION,
        "factory": factory,
        "lad_parent": _parent_facts(parent),
        "local": _local_exclusion(fh, lane),
    }


def _parent_facts(parent: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "instance_id": parent.get("instance_id"),
        "run_id": parent.get("id"),
        "status": parent.get("status"),
        "controls_sha256": vr.digest(parent.get("controls", [])),
    }


@contextmanager
def workarea_locks(home: Any, admission: Mapping[str, Any]) -> Iterator[Any]:
    """Both existing nonblocking owner locks; never held across control calls."""
    from .factory_lad import Lane
    from .lad_service import target_lock

    fh = _factory(admission)
    lane = Lane(fh)
    try:
        with home.lock(), target_lock(
            lane.service.config, protected_roots=(fh.home, home.home)
        ):
            yield fh, lane
    except IntakeError as exc:
        raise _err("workarea_lock_unavailable") from exc
    except (CicdError, vr.CicdV2Error) as exc:
        if getattr(exc, "code", None) in {"target_busy", "target_owner_changed"}:
            raise _err("workarea_lock_unavailable") from exc
        raise


def snapshot(
    home: Any, admission: Mapping[str, Any], facts: Mapping[str, Any],
    excluded: Mapping[str, Any], phase: str,
) -> dict[str, Any]:
    """Both workarea snapshots under the grant and both owner locks."""
    from .router import control
    from .subworkflow_v2 import closed

    grant = admission["grant"]
    if (
        str(facts["development_root"]) != grant["development_root"]
        or str(facts["validation_root"]) != grant["validation_root"]
    ):
        raise _err("workarea_grant_mismatch")
    factory = excluded["factory"]
    if not factory["runs"]:
        raise _err("workarea_exclusion_unproven")
    last = factory["runs"][-1]["id"]
    with workarea_locks(home, admission) as (fh, lane):
        local = _local_exclusion(fh, lane)
        if local != excluded["local"]:
            raise _err("workarea_exclusion_changed")
        # Brief local parent read, as F1 synchronization does under its lock.
        _, parent = lane.runtime.parent(_deadline=time.monotonic() + 30)
        if (
            _parent_facts(parent) != excluded["lad_parent"]
            or parent["status"] != "paused"
            or not closed(parent, attention=True)
        ):
            raise _err("workarea_exclusion_changed")
        state_home = Path(factory["state_home"])
        if _run_facts(factory["instance_id"], state_home) != factory:
            raise _err("workarea_exclusion_changed")
        current = control.inspect_run(
            factory["instance_id"], last, state_home=state_home
        )
        try:
            # Core controller/append exclusion for the Factory instance while
            # both workareas are read; no Core mutator runs inside this scope.
            with control.exclusive_run_snapshot(
                factory["instance_id"], last, state_home=state_home,
                expected_state_version=current["state_version"],
            ) as view:
                if (
                    view.get("status") != factory["runs"][-1]["status"]
                    or view.get("inflight_invocations")
                    or any(
                        row.get("writer_state") != "stopped"
                        for row in view["invocations"]
                    )
                ):
                    raise _err("workarea_exclusion_changed")
                record = {
                    "format": SNAPSHOT,
                    "candidate_id": admission["candidate_id"],
                    "phase": phase,
                    "grant_id": grant["grant_id"],
                    "development": _workarea(home, facts["development_root"]),
                    "validation": _workarea(home, facts["validation_root"]),
                    "local": local,
                }
        except REFUSALS:
            raise
        except Exception as exc:
            code = getattr(exc, "code", None)
            if not isinstance(code, str):
                raise
            raise _err("workarea_exclusion_unproven") from exc
    return record


def require_anchor_heads(record: Mapping[str, Any], anchor: str) -> None:
    for side in ("development", "validation"):
        if record[side]["git"]["head"] != anchor:
            raise _err("workarea_head_not_anchor")


def _same_workareas(before: Mapping[str, Any], after: Mapping[str, Any]) -> None:
    for side in ("development", "validation"):
        if before[side] != after[side]:
            raise _err("workarea_changed")
    if before["local"] != after["local"]:
        raise _err("workarea_exclusion_changed")


def _same_exclusion(before: Mapping[str, Any], after: Mapping[str, Any]) -> None:
    if before != after:
        raise _err("workarea_exclusion_changed")


# ---------------------------------------------------------------- state


def _state_path(home: Any, cid: str) -> Path:
    vr._sha(cid, "invalid_candidate_id")
    return home.workspace / "candidate-delivery" / (cid + ".state.json")


STATE_FIELDS = (
    "format", "candidate_id", "input_id", "version", "phase",
    "admission_ref", "execution", "basis_ref", "delivery_refs",
    "decision_refs", "applied_decision_ids", "hold_ref", "settlement_ref",
)
STATE_V2_FIELDS = (
    *STATE_FIELDS, "local_receipt_ref", "next_basis_ref", "wait_refs", "fence_ref",
)
OBSERVATION_FENCE = "millrace-plus-cicd-hosted-observation-fence/v1"


def validate_state(value: object) -> dict[str, Any]:
    code = "invalid_delivery_state"
    v2 = isinstance(value, dict) and value.get("format") == STATE_V2
    obj = vr._record(
        value, STATE_V2_FIELDS if v2 else STATE_FIELDS, STATE_V2 if v2 else STATE, code
    )
    if v2:
        for key in ("local_receipt_ref", "next_basis_ref", "fence_ref"):
            if obj[key] is not None:
                vr._ref(obj[key], code)
        vr._refs(obj["wait_refs"], code)
    vr._sha(obj["candidate_id"], code)
    if obj["input_id"] is not None:
        raise _err("delivery_input_subject_forbidden")
    if type(obj["version"]) is not int or obj["version"] < 1:
        raise _err(code)
    vr._enum(obj["phase"], PHASES, code)
    vr._ref(obj["admission_ref"], code)
    vr._fields(obj["execution"], ("execution_home", "instance_id", "state_home"), code)
    for key in ("basis_ref", "hold_ref", "settlement_ref"):
        if obj[key] is not None:
            vr._ref(obj[key], code)
    vr._refs(obj["delivery_refs"], code)
    vr._refs(obj["decision_refs"], code)
    vr._list(obj["applied_decision_ids"], code)
    return obj


def load_state(home: Any, cid: str) -> dict[str, Any] | None:
    path = _state_path(home, cid)
    if not path.exists():
        return None
    state = validate_state(_object(_read(path)))
    if state["candidate_id"] != cid:
        raise _err("delivery_state_subject_mismatch")
    for key in (
        "admission_ref", "basis_ref", "hold_ref", "settlement_ref",
        "local_receipt_ref", "next_basis_ref", "fence_ref",
    ):
        if state.get(key) is not None:
            home.resolve_ref(state[key])
    for item in [
        *state["delivery_refs"], *state["decision_refs"], *state.get("wait_refs", [])
    ]:
        home.resolve_ref(item)
    return state


def save_state(home: Any, state: dict[str, Any], expected: int | None) -> dict:
    current = load_state(home, state["candidate_id"])
    if (current is None) != (expected is None) or (
        current is not None and current["version"] != expected
    ):
        raise _err("stale_delivery_state")
    saved = state | {"version": 1 if expected is None else expected + 1}
    validate_state(saved)
    write_replace(_state_path(home, state["candidate_id"]), canonical(saved))
    return saved


def _admission(home: Any, state: Mapping[str, Any]) -> dict[str, Any]:
    return validate_admission(home.read_ref(state["admission_ref"]), home)


# ---------------------------------------------------------------- init


def _create_execution(
    home: Any, execution_home: Path, admission_ref: dict, cid: str,
    admission: Mapping[str, Any] | None = None,
):
    from .router import control

    hosted = admission is not None and admission["hosted"] is not None
    template = HOSTED_TEMPLATE if hosted else TEMPLATE
    graph_bytes = (
        hosted_graph_bytes(admission["wait_policy"]) if hosted
        else _read_template(TEMPLATE / "workflow.json")
    )

    record = {
        "format": EXECUTION,
        "execution_home": str(execution_home),
        "workflow_home": str(home.home),
        "candidate_id": cid,
        "admission_ref": admission_ref,
        "state_home": str(execution_home / "state"),
        "create_request_id": uuid.uuid5(
            uuid.UUID(hex=cid[:32]), "candidate-delivery:" + str(execution_home)
        ).hex,
    }
    marker = execution_home / "delivery.json"
    if marker.exists():
        if _read(marker) != canonical(record):
            raise _err("execution_identity_conflict")
    else:
        if execution_home.exists() and any(execution_home.iterdir()):
            raise _err("execution_home_not_empty")
        execution_home.mkdir(mode=0o700, exist_ok=True)
        (execution_home / "project" / "main").mkdir(parents=True)
        shutil.copytree(template, execution_home / "workflow")
        if hosted:
            (execution_home / "workflow" / "workflow.json").write_bytes(graph_bytes)
        write_exact(marker, canonical(record), "execution_identity_conflict")
    workflow = execution_home / "workflow"
    graph_raw = _read(workflow / "workflow.json")
    if graph_raw != graph_bytes:
        raise _err("delivery_definition_changed")
    graph = _object(graph_raw)
    hashes = {name: _sha(_read(workflow / name)) for name in graph["control_files"]}
    for name, digest in hashes.items():
        if _sha(_read_template(template / name)) != digest:
            raise _err("delivery_control_changed")
    settings = {
        "path": list(
            dict.fromkeys([str(Path(sys.executable).parent), *os.get_exec_path()])
        ),
        "env_allowlist": ["HOME"],
        "host_paths": {"cicd_workflow_home": str(home.home)},
    }
    state_home = execution_home / "state"
    receipt = control.create_instance(
        workflow / "workflow.json",
        execution_home / "project",
        state_home=state_home,
        request_id=record["create_request_id"],
        expected_state_version=0,
        path=tuple(settings["path"]),
        env_allowlist=tuple(settings["env_allowlist"]),
        host_paths=settings["host_paths"],
    )
    if receipt.get("status") != "applied":
        raise _err(str(receipt.get("code") or "instance_create_refused"))
    workspace = execution_home / "project" / "main"
    receipt_raw = canonical(receipt)
    write_exact(
        workspace / "create-receipt.json", receipt_raw, "execution_identity_conflict"
    )
    instance = str(receipt["instance_id"])
    validation = control.validate_revision(instance, state_home=state_home)
    if validation.get("valid") is not True:
        raise _err("captured_revision_invalid")
    descriptor_path = execution_home / "execution.json"
    if descriptor_path.exists():
        previous = _object(_read(descriptor_path))
        ref = previous["validation_ref"]
        retained = _object(_read(workspace / ref["path"]))
        if (
            previous.get("instance_id") != instance
            or retained["draft_revision"]["files"]
            != validation["draft_revision"]["files"]
        ):
            raise _err("captured_revision_changed")
        return previous
    raw = canonical(validation)
    write_exact(workspace / (_sha(raw) + ".json"), raw)
    descriptor = {
        "format": "millrace-plus-local-execution/v1",
        "execution_home": str(execution_home),
        "instance_id": instance,
        "state_home": str(state_home),
        "project_root": str(execution_home / "project"),
        "host_paths": settings["host_paths"],
        "control_hashes": hashes,
        "poll_seconds": 1,
        "validated_draft_id": validation["revision_id"],
        "validation_ref": cc.make_ref(_sha(raw) + ".json", raw),
    }
    write_exact(descriptor_path, canonical(descriptor), "execution_identity_conflict")
    return descriptor


def _blocking_holds(home: Any, cid: str) -> None:
    directory = home.workspace / "candidate-delivery"
    if not directory.exists():
        return
    for path in sorted(directory.glob("*.state.json")):
        other = path.name.removesuffix(".state.json")
        if other == cid:
            continue
        state = load_state(home, other)
        if state is None:
            continue
        if state["settlement_ref"] is None:
            raise _err("delivery_active_in_home")
        # Only a settled delivery with no unresolved write lets a later
        # candidate in. An unknown or unresolved receipt fails closed.
        receipt = home.read_ref(state["settlement_ref"])
        resolved = receipt.get("unresolved_effect") is False
        if receipt.get("format") != RECEIPT or not resolved:
            raise _err("delivery_hold_active")
        if receipt["status"] == "local_committed" and state["hold_ref"] is not None:
            raise _err("delivery_hold_active")
        if receipt["status"] == "held":
            # A terminal hosted hold (nonpassing check or expired wait) stays
            # durable in H and blocks new delivery admission.
            raise _err("delivery_hold_active")


def init_delivery(
    workflow_home: Path, execution_home: Path, admission_file: Path
) -> dict[str, Any]:
    """Capture one admission and register the delivery graph in E; start no run."""
    from .cicd_v2_runtime import V2Home

    home = V2Home(workflow_home)
    raw = _read(admission_file.absolute())
    admission = validate_admission(_object(raw), home)
    execution_home = canonical_dir(
        str(execution_home.absolute()), "invalid_execution_home", directory=False
    )
    if str(execution_home) != admission["execution_home"]:
        raise _err("delivery_execution_home_mismatch")
    cid = admission["candidate_id"]
    facts = admit(home, admission)
    for root in (home.home, facts["development_root"], facts["validation_root"]):
        if overlap(execution_home, root):
            raise _err("execution_home_overlap")
    hosted = admission["hosted"] is not None
    if hosted:
        hg.check_locator_scope(
            admission["credential_locator"],
            [
                home.home, facts["development_root"], facts["validation_root"],
                execution_home, Path(admission["factory"]["factory_home"]),
            ],
        )
    with home.state_lock():
        state = load_state(home, cid)
        admission_ref = home.retain_bytes(raw, ".delivery-admission.json")
        if state is not None:
            if state["admission_ref"] != admission_ref or state["execution"][
                "execution_home"
            ] != str(execution_home):
                raise _err("candidate_delivery_conflict")
        else:
            _blocking_holds(home, cid)
        states = (home.workspace / "candidate-delivery").glob("*.state.json")
        for path in sorted(states):
            other = load_state(home, path.name.removesuffix(".state.json"))
            if (
                other is not None
                and other["candidate_id"] != cid
                and other["execution"]["execution_home"] == str(execution_home)
            ):
                raise _err("execution_identity_conflict")
        descriptor = _create_execution(
            home, execution_home, admission_ref, cid, admission
        )
        execution = {
            "execution_home": str(execution_home),
            "instance_id": descriptor["instance_id"],
            "state_home": descriptor["state_home"],
        }
        if hosted:
            _delivery_dir(home, cid).mkdir(parents=True, exist_ok=True)
            hg.install_hooks(
                hooks_root(home, cid), admission["hosted"]["git"]["python"]
            )
        if state is None:
            _delivery_dir(home, cid).mkdir(parents=True, exist_ok=True)
            fresh = {
                "format": STATE_V2 if hosted else STATE,
                "candidate_id": cid,
                "input_id": None,
                "version": 1,
                "phase": "freeze_delivery",
                "admission_ref": admission_ref,
                "execution": execution,
                "basis_ref": None,
                "delivery_refs": [],
                "decision_refs": [],
                "applied_decision_ids": [],
                "hold_ref": None,
                "settlement_ref": None,
            }
            if hosted:
                fresh |= {
                    "local_receipt_ref": None, "next_basis_ref": None, "wait_refs": [],
                    "fence_ref": None,
                }
            state = save_state(home, fresh, None)
        elif state["execution"] != execution:
            raise _err("execution_identity_conflict")
    return {
        "candidate_id": cid,
        "admission_ref": admission_ref,
        "execution_home": str(execution_home),
        "instance_id": execution["instance_id"],
        "state_version": state["version"],
        "status": "registered",
    }


# ---------------------------------------------------------------- runtime


def check_execution_tuple(
    execution_home: Path, record: Mapping[str, Any],
    descriptor: Mapping[str, Any], state: Mapping[str, Any],
) -> None:
    """E's delivery record and descriptor must equal H's captured tuple."""
    expected = {
        "execution_home": str(execution_home),
        "instance_id": descriptor.get("instance_id"),
        "state_home": descriptor.get("state_home"),
    }
    if (
        state["execution"] != expected
        or state["admission_ref"] != record.get("admission_ref")
        or record.get("state_home") != descriptor.get("state_home")
        or descriptor.get("execution_home") != str(execution_home)
    ):
        raise _err("execution_identity_conflict")


class CandidateRuntime:
    """One delivery graph operation in E; effect records/locks stay in H."""

    def __init__(self, execution_home: Path, controls: Path | None = None) -> None:
        from .cicd_v2_runtime import V2Home
        from .router import control

        self.control = control
        self.execution_home = canonical_dir(
            str(execution_home), "invalid_execution_home"
        )
        self.record = _object(_read(self.execution_home / "delivery.json"))
        if self.record.get("format") != EXECUTION or self.record.get(
            "execution_home"
        ) != str(self.execution_home):
            raise _err("invalid_delivery_execution")
        self.home = V2Home(Path(self.record["workflow_home"]))
        self.candidate_id = vr._sha(self.record["candidate_id"], "invalid_candidate_id")
        self.descriptor = _object(_read(self.execution_home / "execution.json"))
        self.instance_id = str(self.descriptor["instance_id"])
        self.state_home = Path(str(self.descriptor["state_home"]))
        self.controls = controls or self.execution_home / "workflow"
        # Bind E to H's captured immutable tuple before any public fact lookup.
        state = load_state(self.home, self.candidate_id)
        if state is None:
            raise _err("delivery_state_missing")
        check_execution_tuple(
            self.execution_home, self.record, self.descriptor, state
        )

    # Core facts for effects._completion(runtime, record)
    def _run(self, run_id: str) -> dict[str, Any]:
        return self.control.inspect_run(
            self.instance_id, run_id, state_home=self.state_home
        )

    def current(self, node: str) -> dict[str, Any]:
        from .cicd_candidates import bind_invocation

        return bind_invocation(
            self.execution_home,
            "main",
            node,
            self.controls / "scripts" / "step.py",
            os.getpid(),
            Path.cwd(),
        )

    def state(self) -> dict[str, Any]:
        state = load_state(self.home, self.candidate_id)
        if state is None:
            raise _err("delivery_state_missing")
        check_execution_tuple(
            self.execution_home, self.record, self.descriptor, state
        )
        return state

    def admission(self, state: Mapping[str, Any]) -> dict[str, Any]:
        return _admission(self.home, state)

    def _save(self, state: dict[str, Any], **changes: Any) -> dict[str, Any]:
        return save_state(self.home, state | changes, state["version"])

    def _stopped(self, state: Mapping[str, Any], mine: Mapping[str, Any]) -> None:
        runs = {str(mine["run_id"])}
        if state["delivery_refs"]:
            for _, operations, _ in segments(self, state):
                runs.update(str(row["invocation"]["run_id"]) for row in operations)
        for run_id in runs:
            view = self._run(run_id)
            for row in view["invocations"]:
                if row["id"] != mine["invocation_id"] and row.get(
                    "writer_state"
                ) != "stopped":
                    raise _err("writer_not_stopped")

    def report(
        self, state: Mapping[str, Any], status: str, reason: str | None
    ) -> dict[str, Any]:
        basis = None if state["basis_ref"] is None else self.home.read_ref(
            state["basis_ref"]
        )
        return {
            "format": REPORT,
            "candidate_id": state["candidate_id"],
            "input_id": None,
            "state_version": state["version"],
            "status": status,
            "hold_reason": reason,
            "admission_ref": state["admission_ref"],
            "basis_ref": state["basis_ref"],
            "commit_plan_ref": None if basis is None else basis["commit_plan_ref"],
            "delivery_refs": state["delivery_refs"],
            "recorded_at": _now(),
        }

    def hold(self, state: dict[str, Any], reason: str) -> dict[str, Any]:
        if state["hold_ref"] is not None:
            current = self.home.read_ref(state["hold_ref"])
            if current["hold_reason"] == reason and current["delivery_refs"] == state[
                "delivery_refs"
            ]:
                return {"outcome": "HOLD", "summary": reason, "refs": []}
        report = self.home.retain(self.report(state, "held", reason))
        self._save(state, hold_ref=report, phase="hold")
        return {"outcome": "HOLD", "summary": reason, "refs": []}


def _out(outcome: str, summary: str | None = None) -> dict[str, Any]:
    return {"outcome": outcome, "summary": summary or outcome, "refs": []}


# ---------------------------------------------------------------- basis


def _read_payload(home: Any):
    def read(ref: dict) -> bytes:
        return _read(home.resolve_ref(ref))

    return read


def _target(admission: Mapping[str, Any], facts: Mapping[str, Any], plan: dict) -> dict:
    return effects._target(
        {
            "repository_root": admission["outputs"]["repository_root"],
            "branch": admission["delivery_ref"],
            "base_head": facts["anchor"],
            "mode": "retained_tree",
            "candidate_tree_sha256": facts["candidate"]["candidate_tree_sha256"],
            "parent_head": plan["parent"],
        }
    )


def validate_basis(runtime: CandidateRuntime, state: Mapping[str, Any]) -> dict:
    home = runtime.home
    basis = vr._record(
        home.read_ref(state["basis_ref"]),
        (
            "format", "candidate_id", "input_id", "admission_ref", "authority_sha256",
            "config_ref", "candidate_ref", "delta_ref", "verification_ref",
            "patch_sha256", "source_after_sha256", "target", "commit_plan_ref",
            "import_ref", "parent_ref", "store_state_ref", "exclusion_ref",
            "before_ref", "execution", "f1_refs", "store_entries_ref",
        ),
        BASIS,
        "invalid_delivery_basis",
    )
    admission = runtime.admission(state)
    if (
        basis["candidate_id"] != state["candidate_id"]
        or basis["input_id"] is not None
        or basis["admission_ref"] != state["admission_ref"]
        or basis["authority_sha256"] != vr.digest(admission["authority"])
        or basis["config_ref"] != home.config_ref
        or basis["execution"] != state["execution"]
        or basis["patch_sha256"] != basis["delta_ref"]["sha256"]
    ):
        raise _err("delivery_basis_changed")
    plan = home.read_ref(basis["commit_plan_ref"])
    target = effects._target(basis["target"])
    if (
        target["repository_root"] != admission["outputs"]["repository_root"]
        or target["branch"] != admission["delivery_ref"]
        or target["parent_head"] != plan["parent"]
        or target["base_head"] != plan["parent"]
        or target["candidate_tree_sha256"] != plan["candidate_tree_sha256"]
        or plan["delta_sha256"] != basis["delta_ref"]["sha256"]
    ):
        raise _err("delivery_basis_changed")
    for key in (
        "candidate_ref", "delta_ref", "verification_ref", "import_ref",
        "parent_ref", "store_state_ref", "exclusion_ref", "before_ref",
        "store_entries_ref",
    ):
        home.resolve_ref(basis[key])
    bound = basis["f1_refs"]
    if (
        not isinstance(bound, dict)
        or bound.get("verification_ref") != basis["verification_ref"]
    ):
        raise _err("delivery_basis_changed")
    for key in (
        "outcome_ref", "terminal_receipt_ref", "disposition_ref", "review_ref",
        "restoration_ref", "synchronization_ref", "restore_plan_ref",
        "restore_completion_ref", "sync_tree_ref", "sync_closure_ref",
        "sync_completion_ref", "restore_intent_ref",
    ):
        home.resolve_ref(bound[key])
    for item in [*bound["check_refs"], *bound["closure_refs"]]:
        home.resolve_ref(item)
    return basis


def freeze(runtime: CandidateRuntime, mine: Mapping[str, Any]) -> dict[str, Any]:
    """Snapshot, import P, verify P, freeze the exact commit plan; then hold.

    On the hosted route, after the local commit, this node freezes the next
    hosted effect's basis instead (`freeze_next`).
    """
    home = runtime.home
    with home.state_lock():
        state = runtime.state()
        if state["basis_ref"] is not None:
            if state.get("local_receipt_ref") is not None and state.get(
                "next_basis_ref"
            ) is None and state["settlement_ref"] is None:
                successor = True
            else:
                return _out("HOLD", "delivery_requires_operator")
        else:
            successor = False
        admission = runtime.admission(state)
    if successor:
        return freeze_next(runtime, mine)
    facts = admit(home, admission)
    excluded = exclusion(admission)
    before = snapshot(home, admission, facts, excluded, "before")
    # Both live checkouts must still be at the chosen F1 anchor; a reachable
    # old anchor is not enough. Later snapshots must equal this one.
    require_anchor_heads(before, facts["anchor"])
    rgit = _rgit()
    store = store_root(home, state["candidate_id"])
    scratch = _delivery_dir(home, state["candidate_id"]) / (
        "freeze-" + str(mine["invocation_id"])
    )
    scratch.mkdir(mode=0o700, parents=True)
    deadline = float(mine["deadline"])

    def work(name: str) -> Path:
        # Each Git call receives its own empty owner-private directory.
        path = scratch / name
        path.mkdir(mode=0o700)
        return path

    try:
        record = rgit.import_parent(
            facts["donor_root"], facts["anchor"], store, work("import"),
            deadline=deadline,
        )
        parent = rgit.verify_parent(
            store, record, facts["base_tree"], work("verify"), _read_payload(home),
            deadline=deadline,
        )
        plan = rgit.freeze_plan(
            store,
            record,
            base_tree=facts["base_tree"],
            candidate_tree=facts["tree"],
            delta=facts["delta"],
            read_payload=_read_payload(home),
            identity=admission["identity"],
            message=admission["message"].encode("utf-8"),
            work=work("plan"),
            deadline=deadline,
        )
        store_state = rgit.store_state(store)
        approved_entries = rgit.store_entries(store)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    # Import reads only; the workareas must be identical after it.
    after_import = snapshot(home, admission, facts, excluded, "after_import")
    _same_workareas(before, after_import)
    _same_exclusion(excluded, exclusion(admission))
    plan_ref = home.retain(plan)
    basis = {
        "format": BASIS,
        "candidate_id": state["candidate_id"],
        "input_id": None,
        "admission_ref": state["admission_ref"],
        "authority_sha256": vr.digest(admission["authority"]),
        "config_ref": home.config_ref,
        "candidate_ref": facts["candidate_ref"],
        "delta_ref": facts["candidate"]["delta_ref"],
        "verification_ref": facts["verification_ref"],
        "patch_sha256": facts["candidate"]["delta_ref"]["sha256"],
        "source_after_sha256": facts["source_after_sha256"],
        "target": _target(admission, facts, plan),
        "commit_plan_ref": plan_ref,
        "import_ref": home.retain(record),
        "parent_ref": home.retain(parent),
        "store_state_ref": home.retain(store_state),
        "store_entries_ref": home.retain(entries_record(approved_entries)),
        "exclusion_ref": home.retain(excluded),
        "before_ref": home.retain(before),
        "execution": state["execution"],
        "f1_refs": facts["f1_refs"],
    }
    with home.state_lock():
        state = runtime.state()
        if state["basis_ref"] is not None:
            raise _err("delivery_basis_conflict")
        basis_ref = home.retain(basis)
        state = runtime._save(state, basis_ref=basis_ref)
        return runtime.hold(state, "delivery_requires_operator")


def freeze_next(runtime: CandidateRuntime, mine: Mapping[str, Any]) -> dict:
    """Freeze the next hosted basis from one read-only observation; then hold.

    The observation runs the kind's admitted `prepare` command with an observe
    request: it reads the repository identity, controls, the base at P and the
    delivery ref (and, for a pull request, the exact head across all states).
    """
    home = runtime.home
    with home.state_lock():
        state = runtime.state()
        rows = segments(runtime, state)
        _, operations, last = rows[-1]
        for _, ops, _ in rows:
            effects._processes_closed(home, ops)
            for row in ops:
                effects._completion(runtime, row)
        if _state_fence(home, state) is not None:
            return runtime.hold(state, _state_fence(home, state))
        if (
            state.get("local_receipt_ref") is None
            or state.get("next_basis_ref") is not None
            or _kind_disposition(home, operations, last) != "complete"
            or len(rows) >= len(KIND_ORDER)
        ):
            return runtime.hold(
                state, _hold_reason(home, state, "delivery_requires_operator")
            )
        kind = KIND_ORDER[len(rows)]
        admission = runtime.admission(state)
        plan = home.read_ref(validate_basis(runtime, state)["commit_plan_ref"])
        predecessor = state["delivery_refs"][-1]
        try:
            _sealed_unchanged(home, state)
        except REFUSALS as exc:
            return runtime.hold(state, exc.code)
    basis = {
        "format": HOSTED_BASIS,
        "candidate_id": state["candidate_id"],
        "input_id": None,
        "kind": kind,
        "admission_ref": state["admission_ref"],
        "commit_basis_ref": state["basis_ref"],
        "predecessor_ref": predecessor,
        "target": hosted_target(admission, plan, kind),
        "local_receipt_ref": state["local_receipt_ref"],
        "observation_ref": None,
        "observation_process_ref": None,
        "observed_at": None,
        "wait_policy_ref": None,
        "context": {},
        "hosted_sha256": vr.digest(admission["hosted"]),
    }
    if kind == "remote_checks":
        basis["wait_policy_ref"] = home.retain(admission["wait_policy"])
        basis["context"] = {
            "pull_request": _pull_request_identity(home, operations[-1])
        }
    else:
        observed = _observe(runtime, mine, state, basis)
        if isinstance(observed, str):
            with home.state_lock():
                return runtime.hold(runtime.state(), observed)
        if observed[0] == "fence":
            with home.state_lock():
                latest = runtime._save(runtime.state(), fence_ref=observed[1])
                return runtime.hold(latest, _state_fence(home, latest))
        observation, observation_ref, process_ref = observed
        basis.update(
            observation_ref=observation_ref,
            observation_process_ref=process_ref,
            observed_at=observation["observed_at"],
        )
        facts = hg.expected_for(home, basis, basis["target"])
        if kind == "push":
            status, diag, _, _ = hg.classify("push", "observe", observation, facts)
            if status != "prepared":
                with home.state_lock():
                    return runtime.hold(runtime.state(), diag or "push_basis_unproven")
        else:
            mode, number, diag = hg.pull_request_plan(
                observation, facts, admission["hosted"]["pull_request"]["reuse_open"]
            )
            if mode == "hold":
                with home.state_lock():
                    return runtime.hold(
                        runtime.state(), diag or "pull_request_basis_unproven"
                    )
            basis["target"] = hosted_target(admission, plan, kind, mode, number)
    with home.state_lock():
        latest = runtime.state()
        if latest != state:
            raise _err("effect_state_changed")
        ref = home.retain(basis)
        validate_hosted_basis(runtime, latest, ref, kind, predecessor, rows[-1])
        state = runtime._save(latest, next_basis_ref=ref)
        return runtime.hold(state, kind + "_requires_operator")


def _observe(
    runtime: CandidateRuntime, mine: Mapping[str, Any], state: Mapping[str, Any],
    basis: Mapping[str, Any],
) -> tuple | str:
    """Run the admitted read-only observation; returns a hold code on doubt."""
    from . import cicd_v2_checks as checks

    home = runtime.home
    kind = basis["kind"]
    admission = runtime.admission(state)
    store = Path(home.read_ref(state["local_receipt_ref"])["target"]["repository_root"])
    request = {
        "format": hg.OBSERVE_REQUEST,
        "candidate_id": state["candidate_id"],
        "kind": kind,
        "admission_ref": state["admission_ref"],
        "commit_basis_ref": state["basis_ref"],
        "predecessor_ref": basis["predecessor_ref"],
        "target": basis["target"],
        "invocation_id": mine["invocation_id"],
        "pid": mine["pid"],
        "deadline": mine["deadline"],
    }
    with home.state_lock():
        request_ref = home.retain(request)
        result_path = home.workspace / (
            request_ref["sha256"] + "-" + str(mine["invocation_id"])
            + ".observe-result.json"
        )
        run_dir = _run_dir(home, state["candidate_id"], str(mine["invocation_id"]))
        if result_path.exists() or run_dir.exists():
            raise _err("effect_operation_already_started")
        command = _expanded(
            home, _command(admission, "prepare", kind), request_ref, result_path
        )
        run_dir.mkdir(mode=0o700, parents=True)
    sealed = _rgit().store_state(store)
    owned_before = owned_entries(home, store)
    with checks.TermPropagation() as term:
        observed = checks.run_command(
            run_dir, home.policy, command, home.guards,
            base_environment=os.environ,
            deadline=min(mine["deadline"], time.time() + command["timeout_seconds"]),
            cancelled=term.cancelled, on_started=term.started,
        )
        term.pid = None
    declared = {result_path.relative_to(home.workspace).as_posix()}
    undeclared = undeclared_changes(owned_before, owned_entries(home, store), declared)
    try:
        store_ok = _rgit().store_state(store) == sealed
    except REFUSALS:
        store_ok = False
    process = {k: v for k, v in observed.items() if k not in {"stdout", "stderr"}}
    process.update(
        cwd=str(run_dir),
        stdout_ref=home.retain_bytes(observed["stdout"], ".stdout"),
        stderr_ref=home.retain_bytes(observed["stderr"], ".stderr"),
        store_unchanged=store_ok,
        request_ref=request_ref,
    )
    if undeclared:
        process["undeclared_outputs"] = undeclared
    process_ref = home.retain(process)
    if undeclared or not store_ok:
        # Durable: an unexplained write in H is never re-observed past.
        fence = {
            "format": OBSERVATION_FENCE,
            "candidate_id": state["candidate_id"],
            "kind": kind,
            "reason": "undeclared_effect_output" if undeclared
            else "effect_store_inconsistent",
            "request_ref": request_ref,
            "process_ref": process_ref,
            "recorded_at": _now(),
        }
        return "fence", home.retain(fence)
    if observed["status"] != "passed":
        return "hosted_observation_unproven"
    try:
        raw = _read(result_path, limit=home.guards.get("input"))
        observation = hg.validate_observation(strict_json(raw))
    except (OSError, ValueError, *REFUSALS):
        return "hosted_observation_unproven"
    if (
        observation["kind"] != kind
        or observation["operation"] != "observe"
        or observation["target_sha256"] != vr.digest(basis["target"])
    ):
        return "hosted_observation_unproven"
    return observation, home.retain_bytes(raw, ".json"), process_ref


def hosted_peer_context(
    home: Any, value: object, request_path: Path, result_path: Path
) -> dict[str, Any]:
    """Bind one trusted hosted peer process to H's exact saved request."""
    if not isinstance(value, dict):
        raise _err("invalid_effect_request")
    if value.get("format") == hg.OBSERVE_REQUEST:
        return _observe_context(home, value, request_path, result_path)
    request = effects.validate_request(value)
    cid = request["candidate_id"]
    if cid is None or request["kind"] not in hg.KINDS:
        raise _err("delivery_subject_mismatch")
    with home.state_lock():
        state = load_state(home, cid)
        if state is None:
            raise _err("delivery_state_missing")
        runtime = CandidateRuntime(Path(state["execution"]["execution_home"]))
        delivery, operations, kind = segments(runtime, state)[-1]
        last = operations[-1] if operations else None
        if last is None:
            raise _err("effect_send_not_reserved")
        invocation = last["invocation"]
        stem = request["effect_id"] + "-" + invocation["invocation_id"]
        run_dir = _run_dir(home, cid, invocation["invocation_id"])
        intent = home.read_ref(delivery["intent_ref"])
        if (
            request["kind"] != kind
            or intent | {"operation": request["operation"]} != request
            or last["status"] != "reserved"
            or last["operation"] != request["operation"]
            or home.resolve_ref(last["request_ref"]) != request_path
            or result_path != home.workspace / (stem + ".effect-result.json")
            or result_path.exists()
            or invocation["pid"] != os.getppid()
            or Path.cwd() != run_dir
        ):
            raise _err("effect_context_changed")
        admission = _admission(home, state)
        receipt = home.read_ref(state["local_receipt_ref"])
        intent_path = home.resolve_ref(delivery["intent_ref"])
        intent_raw = _read(intent_path)
        facts = hg.expected(home, request)
        deadline = float(invocation["deadline"])
        if kind == "remote_checks" and request["operation"] == "inspect" and (
            _check_window_started(operations)
        ):
            deadline = min(deadline, _check_deadline(
                home, operations, _wait_policy(runtime, state)
            ))
    return {
        "kind": kind,
        "operation": request["operation"],
        "request": request,
        "hosted": admission["hosted"],
        "locator": admission["credential_locator"],
        "store": Path(receipt["target"]["repository_root"]),
        "expected": facts,
        "deadline": deadline,
        "scratch": str(run_dir.parent / (run_dir.name + ".hosted-scratch")),
        "intent_path": str(intent_path),
        "intent_sha256": _sha(intent_raw),
    }


def _observe_context(
    home: Any, value: Mapping[str, Any], request_path: Path, result_path: Path
) -> dict[str, Any]:
    code = "invalid_observe_request"
    request = vr._record(
        value,
        (
            "format", "candidate_id", "kind", "admission_ref", "commit_basis_ref",
            "predecessor_ref", "target", "invocation_id", "pid", "deadline",
        ),
        hg.OBSERVE_REQUEST,
        code,
    )
    cid = vr._sha(request["candidate_id"], code)
    vr._enum(request["kind"], ("push", "pull_request"), code)
    invocation = vr._text(request["invocation_id"], code)
    with home.state_lock():
        state = load_state(home, cid)
        if state is None:
            raise _err("delivery_state_missing")
        raw = _read(request_path)
        run_dir = _run_dir(home, cid, invocation)
        if (
            request_path != home.workspace / (_sha(raw) + ".json")
            or result_path != home.workspace / (
                _sha(raw) + "-" + invocation + ".observe-result.json"
            )
            or result_path.exists()
            or request["pid"] != os.getppid()
            or Path.cwd() != run_dir
            or state.get("next_basis_ref") is not None
            or state.get("local_receipt_ref") is None
            or not state["delivery_refs"]
            or state["delivery_refs"][-1] != request["predecessor_ref"]
            or request["admission_ref"] != state["admission_ref"]
            or request["commit_basis_ref"] != state["basis_ref"]
        ):
            raise _err("effect_context_changed")
        admission = _admission(home, state)
        plan = home.read_ref(home.read_ref(state["basis_ref"])["commit_plan_ref"])
        if request["target"] != hosted_target(admission, plan, request["kind"]):
            raise _err("effect_context_changed")
        receipt = home.read_ref(state["local_receipt_ref"])
        provisional = {
            "admission_ref": state["admission_ref"],
            "commit_basis_ref": state["basis_ref"],
            "observed_at": None,
            "context": {},
        }
        facts = hg.expected_for(home, provisional, request["target"])
    return {
        "kind": request["kind"],
        "operation": "observe",
        "request": request,
        "hosted": admission["hosted"],
        "locator": admission["credential_locator"],
        "store": Path(receipt["target"]["repository_root"]),
        "expected": facts,
        "deadline": float(request["deadline"]),
        "scratch": str(run_dir.parent / (run_dir.name + ".hosted-scratch")),
        "intent_path": None,
        "intent_sha256": None,
    }


def current_basis(runtime: CandidateRuntime, state: Mapping[str, Any]) -> dict:
    """Recheck exclusion, both workareas and the store against the basis."""
    home = runtime.home
    basis = validate_basis(runtime, state)
    admission = runtime.admission(state)
    facts = admit(home, admission)
    if facts["f1_refs"] != basis["f1_refs"]:
        raise _err("delivery_f1_binding_changed")
    excluded = home.read_ref(basis["exclusion_ref"])
    _same_exclusion(excluded, exclusion(admission))
    before = home.read_ref(basis["before_ref"])
    current = snapshot(home, admission, facts, excluded, "current")
    _same_workareas(before, current)
    return basis, current


# ---------------------------------------------------------------- history


def _command(
    admission: Mapping[str, Any], name: str, kind: str = "commit"
) -> dict[str, Any]:
    return copy.deepcopy(admission["adapters"][kind][name])


def _run_dir(home: Any, cid: str, invocation_id: str) -> Path:
    vr._text(invocation_id, "invalid_effect_context")
    if "/" in invocation_id or invocation_id in {".", ".."}:
        raise _err("invalid_effect_context")
    return _delivery_dir(home, cid) / "runs" / invocation_id


def _expanded(home: Any, command: dict, request_ref: dict, result: Path) -> dict:
    replacements = {
        "{request_file}": str(home.resolve_ref(request_ref)),
        "{result_file}": str(result),
    }
    command["argv"] = [replacements.get(arg, arg) for arg in command["argv"]]
    return command


def history(
    runtime: CandidateRuntime, state: Mapping[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The current (last) delivery segment and its operation chain."""
    delivery, operations, _ = segments(runtime, state)[-1]
    return delivery, operations


def segments(
    runtime: CandidateRuntime, state: Mapping[str, Any]
) -> list[tuple[dict[str, Any], list[dict[str, Any]], str]]:
    """Validate every delivery segment: commit, then push, PR and checks.

    Each successor starts with its own approved delivery record and requires
    its predecessor to be an accepted application with closed processes.
    """
    home = runtime.home
    refs = state["delivery_refs"]
    if not refs:
        raise _err("delivery_missing")
    starts = [
        index for index, ref in enumerate(refs)
        if home.read_ref(ref).get("format") == DELIVERY
    ]
    admission = runtime.admission(state)
    limit = len(KIND_ORDER) if admission["hosted"] is not None else 1
    if not starts or starts[0] != 0 or len(starts) > limit:
        raise _err("effect_history_conflict")
    bounds = [*starts, len(refs)]
    rows: list[tuple[dict[str, Any], list[dict[str, Any]], str]] = []
    for index, (first, last) in enumerate(zip(bounds, bounds[1:], strict=False)):
        kind = KIND_ORDER[index]
        if rows:
            prior = rows[-1]
            if _kind_disposition(home, prior[1], prior[2]) != "complete":
                raise _err("hosted_prior_effect_unproven")
            effects._processes_closed(home, prior[1])
        delivery, operations = _segment(
            runtime, state, admission, refs, first, last, kind,
            rows[-1] if rows else None,
        )
        rows.append((delivery, operations, kind))
    return rows


def _segment(
    runtime: CandidateRuntime, state: Mapping[str, Any],
    admission: Mapping[str, Any], refs: list, first: int, last: int, kind: str,
    prior: tuple | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    home = runtime.home
    delivery = vr._record(
        home.read_ref(refs[first]),
        (
            "format", "delivery_id", "candidate_id", "input_id", "basis_ref",
            "permission_ref", "decision_ref", "intent_ref",
        ),
        DELIVERY,
        "invalid_delivery",
    )
    intent = effects.validate_request(home.read_ref(delivery["intent_ref"]), "execute")
    commit_basis = validate_basis(runtime, state)
    if kind == "commit":
        basis, basis_ref, prior_refs = commit_basis, state["basis_ref"], []
        required = None
    else:
        basis_ref = delivery["basis_ref"]
        basis = validate_hosted_basis(
            runtime, state, basis_ref, kind, refs[first - 1], prior
        )
        prior_refs = [refs[first - 1]]
        required = _successor_evidence(basis_ref, basis)
    if (
        delivery["candidate_id"] != state["candidate_id"]
        or delivery["input_id"] is not None
        or delivery["basis_ref"] != basis_ref
        or delivery["delivery_id"] != intent["delivery_id"]
        or delivery["delivery_id"]
        != vr.digest(
            {
                "candidate_id": state["candidate_id"],
                "basis_ref": basis_ref,
                "permission_ref": delivery["permission_ref"],
            }
        )
        or intent["kind"] != kind
        or intent["candidate_id"] != state["candidate_id"]
        or intent["input_id"] is not None
        or intent["target"] != basis["target"]
        or intent["patch_sha256"] != commit_basis["patch_sha256"]
        or intent["source_after_sha256"] != commit_basis["source_after_sha256"]
        or intent["config_sha256"] != home.config_sha256
        or intent["permission_ref"] != delivery["permission_ref"]
        or intent["evidence_refs"] != [basis_ref]
        or intent["prior_effect_refs"] != prior_refs
    ):
        raise _err("delivery_authority_changed")
    decision = validate_decision(home.read_ref(delivery["decision_ref"]))
    if (
        decision["kind"] != "approve_delivery"
        or decision["request_id"] not in state["applied_decision_ids"]
        or delivery["decision_ref"] not in state["decision_refs"]
        or decision["permission_ref"] != delivery["permission_ref"]
    ):
        raise _err("delivery_authority_changed")
    _authorized(
        home, state, commit_basis, decision, kind=kind, target=basis["target"],
        required=required,
    )
    operations: list[dict[str, Any]] = []
    previous = refs[first]
    for ref in refs[first + 1:last]:
        record = effects._operation_record(home.read_ref(ref))
        if (
            record["format"] != effects.RETAINED_OPERATION
            or record["previous_ref"] != previous
            or record["intent_ref"] != delivery["intent_ref"]
            or record["delivery_id"] != delivery["delivery_id"]
        ):
            raise _err("effect_history_conflict")
        request = effects.validate_request(
            home.read_ref(record["request_ref"]), record["operation"]
        )
        if request != intent | {"operation": record["operation"]}:
            raise _err("effect_intent_changed")
        vr._enum(
            record["status"], ("reserved", "observed", "accepted"),
            "invalid_effect_operation",
        )
        context = vr._fields(
            record["invocation"],
            (
                "instance_id", "state_home", "run_id", "plane_id", "node", "attempt",
                "invocation_id", "revision_id", "controls_root", "pid", "cwd",
                "argv", "deadline", "public_run_ref",
            ),
            "invalid_effect_context",
        )
        if (
            context["instance_id"] != runtime.instance_id
            or context["state_home"] != str(runtime.state_home)
            or context["plane_id"] != "main"
            or context["node"] != record["operation"] + "_effect"
        ):
            raise _err("effect_context_changed")
        # Candidate commands resolve only from the captured admission.
        command = _command(admission, record["operation"], kind)
        result_path = home.workspace / (
            intent["effect_id"] + "-" + context["invocation_id"]
            + ".effect-result.json"
        )
        command = _expanded(home, command, record["request_ref"], result_path)
        if (
            record["command_id"] != command["id"]
            or record["argv_sha256"] != vr.digest(command["argv"])
            or record["command_sha256"]
            != cc.execution_sha256(cc.execution_of(command, policy=home.policy))
        ):
            raise _err("effect_command_changed")
        prior_row = operations[-1] if operations else None
        same = prior_row is not None and prior_row["invocation"] == context
        if same:
            allowed = {"reserved": "observed", "observed": "accepted"}
            if record["status"] != allowed.get(prior_row["status"]) or any(
                record[key] != prior_row[key]
                for key in (
                    "format", "operation", "request_ref", "command_id",
                    "command_sha256", "argv_sha256",
                )
            ):
                raise _err("effect_history_conflict")
            if record["status"] == "accepted" and any(
                record[key] != prior_row[key]
                for key in ("process_ref", "result_ref", "retained_evidence_refs")
            ):
                raise _err("effect_result_mismatch")
        elif (
            record["status"] != "reserved"
            or record["process_ref"] is not None
            or record["result_ref"] is not None
            or not _admits(home, operations, kind, record["operation"])
        ):
            raise _err("effect_history_conflict")
        if record["status"] == "reserved" and record["completion_ref"] is not None:
            raise _err("effect_history_conflict")
        if record["status"] == "accepted" and (
            record["completion_ref"] is None or record["result_ref"] is None
        ):
            raise _err("effect_history_conflict")
        for key in ("process_ref", "result_ref", "completion_ref"):
            if record[key] is not None:
                home.resolve_ref(record[key])
        if record["result_ref"] is not None:
            result = effects.validate_result(
                home.read_ref(record["result_ref"]), request
            )
            effects._result_evidence(
                home, result, request, record["retained_evidence_refs"]
            )
            if kind == "commit":
                _result_plan(home, basis, result)
        elif record["retained_evidence_refs"] != []:
            raise _err("invalid_retained_effect_evidence")
        if record["process_ref"] is not None:
            process = home.read_ref(record["process_ref"])
            if (
                process["command_sha256"] != record["command_sha256"]
                or vr.digest(process["argv"]) != record["argv_sha256"]
                or process.get("cwd")
                != str(_run_dir(home, state["candidate_id"], context["invocation_id"]))
            ):
                raise _err("effect_command_changed")
            if record["result_ref"] is not None and (
                process["status"] != "passed" or process.get("undeclared_outputs")
                or (kind != "commit" and process.get("store_unchanged") is not True)
            ):
                raise _err("effect_process_unproven")
            if process.get("unaccepted_result_ref") is not None:
                if record["result_ref"] is not None:
                    raise _err("effect_history_conflict")
                home.resolve_ref(process["unaccepted_result_ref"])
        operations.append(record)
        previous = ref
    return delivery, operations


def _kind_disposition(home: Any, operations: list[dict[str, Any]], kind: str) -> str:
    """Next step for one segment; hosted kinds add wait, terminal and displaced."""
    if kind == "commit":
        return effects._disposition(home, operations, "commit")
    if not operations:
        return "prepare"
    last = operations[-1]
    sent = any(row["operation"] == "execute" for row in operations)
    if last["status"] != "accepted":
        return "inspect" if sent else "held"
    result = home.read_ref(last["result_ref"])
    status, diag = result["status"], result["diagnostic"]
    if status == "applied":
        return "complete"
    if last["operation"] == "prepare":
        return "execute" if status == "prepared" else "held"
    if kind == "remote_checks":
        # Read-only: a check outcome never maps to not_applied or a retry.
        if status == "pending":
            return "wait"
        if diag == "remote_check_failed" or status == "refused":
            return "terminal"
        return "inspect"
    if last["operation"] == "execute" and status == "refused":
        # Hosted evidence validation proves this refusal preceded any send.
        return "held"
    if diag in hg.DISPLACEMENTS and status == "not_applied":
        # Only a proven non-send (guard refusal or receiver rejection) is
        # displaced; an uncertain displacement after a possible send stays
        # inspect-only and fenced.
        return "displaced"
    # A hosted write never retries from absence or a missing receipt: only a
    # bound guard refusal or receiver rejection proves non-application, and
    # both are displacements that hold.
    return "inspect" if sent else "held"


def _admits(home: Any, operations: list, kind: str, name: str) -> bool:
    choice = _kind_disposition(home, operations, kind)
    if name == "inspect":
        return choice == "inspect" or (kind == "remote_checks" and choice == "wait")
    return choice == name


HOSTED_BASIS_FIELDS = (
    "format", "candidate_id", "input_id", "kind", "admission_ref",
    "commit_basis_ref", "predecessor_ref", "target", "local_receipt_ref",
    "observation_ref", "observation_process_ref", "observed_at", "wait_policy_ref",
    "context", "hosted_sha256",
)


def validate_hosted_basis_record(value: object) -> dict[str, Any]:
    code = "invalid_hosted_basis"
    basis = vr._record(value, HOSTED_BASIS_FIELDS, HOSTED_BASIS, code)
    vr._enum(basis["kind"], hg.KINDS, code)
    if basis["input_id"] is not None or not isinstance(basis["context"], dict):
        raise _err(code)
    for key in ("admission_ref", "commit_basis_ref", "predecessor_ref",
                "local_receipt_ref"):
        vr._ref(basis[key], code)
    for key in ("observation_ref", "observation_process_ref", "wait_policy_ref"):
        if basis[key] is not None:
            vr._ref(basis[key], code)
    if basis["observed_at"] is not None:
        vr._time(basis["observed_at"], code)
    hg.validate_target(basis["target"], basis["kind"])
    return basis


def _pull_request_identity(home: Any, record: Mapping[str, Any]) -> dict[str, Any]:
    """The accepted PR segment's exact PR, from its retained observation."""
    result = home.read_ref(record["result_ref"])
    observation = home.read_ref(record["retained_evidence_refs"][1]["retained_ref"])
    rows = observation.get("listing_after")
    if not isinstance(rows, list) or len(rows) != 1:
        raise _err("hosted_prior_effect_unproven")
    pr = rows[0]
    if result["remote_id"] != "pull_request:" + str(pr.get("id")):
        raise _err("hosted_prior_effect_unproven")
    return {"id": pr["id"], "number": pr["number"], "html_url": pr["html_url"]}


def hosted_target(
    admission: Mapping[str, Any], plan: Mapping[str, Any], kind: str,
    mode: str = "create", number: int | None = None,
) -> dict[str, Any]:
    hosted = admission["hosted"]
    full = hosted["repository"]["full_name"]
    if kind == "push":
        return {
            "repository": full,
            "branch": admission["delivery_ref"],
            "head_sha": plan["commit"],
            "expected_remote_head": None,
        }
    if kind == "pull_request":
        return hg.pull_request_target(
            hosted, admission["delivery_ref"], plan, mode, number
        )
    return {
        "repository": full,
        "head_sha": plan["commit"],
        "check_ids": [hosted["check"]["check_id"]],
    }


def validate_hosted_basis(
    runtime: Any, state: Mapping[str, Any], ref: dict, kind: str,
    predecessor_ref: dict, prior: tuple | None,
) -> dict[str, Any]:
    """Recompute every hosted basis fact from H's retained records."""
    home = runtime.home
    basis = validate_hosted_basis_record(home.read_ref(ref))
    admission = _admission(home, state)
    commit_basis = home.read_ref(state["basis_ref"])
    plan = home.read_ref(commit_basis["commit_plan_ref"])
    context: dict[str, Any] = {}
    if kind == "remote_checks":
        if prior is None or prior[2] != "pull_request":
            raise _err("hosted_prior_effect_unproven")
        context = {"pull_request": _pull_request_identity(home, prior[1][-1])}
    target = basis["target"]
    expect = hosted_target(
        admission, plan, kind, target.get("mode", "create"), target.get("reuse_number")
    )
    if (
        basis["candidate_id"] != state["candidate_id"]
        or basis["kind"] != kind
        or basis["admission_ref"] != state["admission_ref"]
        or basis["commit_basis_ref"] != state["basis_ref"]
        or basis["predecessor_ref"] != predecessor_ref
        or basis["local_receipt_ref"] != state.get("local_receipt_ref")
        or basis["hosted_sha256"] != vr.digest(admission["hosted"])
        or target != expect
        or basis["context"] != context
    ):
        raise _err("delivery_basis_changed")
    receipt = home.read_ref(basis["local_receipt_ref"])
    if receipt.get("format") != RECEIPT or receipt.get("status") != "local_committed":
        raise _err("delivery_basis_changed")
    wait = None
    if kind == "remote_checks":
        wait = home.read_ref(basis["wait_policy_ref"]) if basis[
            "wait_policy_ref"
        ] is not None else None
        if wait != admission["wait_policy"] or basis["observation_ref"] is not None:
            raise _err("delivery_basis_changed")
        return basis
    if basis["wait_policy_ref"] is not None or basis["observation_ref"] is None:
        raise _err("delivery_basis_changed")
    observation = hg.validate_observation(home.read_ref(basis["observation_ref"]))
    process = home.read_ref(basis["observation_process_ref"])
    if (
        observation["kind"] != kind
        or observation["operation"] != "observe"
        or observation["observed_at"] != basis["observed_at"]
        or process.get("status") != "passed"
        or process.get("undeclared_outputs")
        or process.get("store_unchanged") is not True
    ):
        raise _err("delivery_basis_changed")
    observe_target = hosted_target(admission, plan, kind)
    if observation["target_sha256"] != vr.digest(observe_target):
        raise _err("delivery_basis_changed")
    facts = hg.expected_for(home, basis, observe_target)
    if kind == "push":
        if hg.classify("push", "observe", observation, facts)[0] != "prepared":
            raise _err("delivery_basis_changed")
    else:
        choice = hg.pull_request_plan(
            observation, facts, admission["hosted"]["pull_request"]["reuse_open"]
        )
        if choice != (target["mode"], target["reuse_number"], None):
            raise _err("delivery_basis_changed")
    return basis


def _successor_evidence(ref: dict, basis: Mapping[str, Any]) -> list[dict]:
    required = [ref, basis["predecessor_ref"]]
    if basis["wait_policy_ref"] is not None:
        required.append(basis["wait_policy_ref"])
    return required


def _result_plan(home: Any, basis: Mapping[str, Any], result: Mapping[str, Any]):
    if result["status"] != "applied":
        return
    plan = home.read_ref(basis["commit_plan_ref"])
    if {result["observed_head"], result["remote_id"]} != {plan["commit"]}:
        raise _err("effect_evidence_mismatch")


def accept_observation(runtime: CandidateRuntime, state: dict) -> dict:
    _, operations = history(runtime, state)
    if not operations:
        return state
    last = operations[-1]
    completion = effects._completion(runtime, last)
    if last["status"] != "observed" or last["result_ref"] is None:
        return state
    done = completion["completion"]
    result = runtime.home.read_ref(last["result_ref"])
    if (
        done.get("classification") != "semantic"
        or done.get("transport") != "completed"
        or done.get("outcome") != result["status"].upper()
    ):
        return state
    record = last | {
        "status": "accepted",
        "completion_ref": runtime.home.retain(completion),
        "previous_ref": state["delivery_refs"][-1],
    }
    return runtime._save(
        state, delivery_refs=[*state["delivery_refs"], runtime.home.retain(record)]
    )


# ---------------------------------------------------------------- decisions


def validate_decision(value: object) -> dict[str, Any]:
    code = "invalid_delivery_decision"
    obj = vr._record(
        value,
        (
            "format", "request_id", "candidate_id", "input_id", "kind",
            "expected_state_version", "basis_sha256", "permission_ref",
            "evidence_refs",
        ),
        DECISION,
        code,
    )
    vr._text(obj["request_id"], code)
    vr._sha(obj["candidate_id"], code)
    if obj["input_id"] is not None:
        raise _err("delivery_input_subject_forbidden")
    vr._enum(obj["kind"], ("approve_delivery", "close", "cancel"), code)
    if type(obj["expected_state_version"]) is not int:
        raise _err(code)
    vr._sha(obj["basis_sha256"], code)
    if (obj["kind"] == "approve_delivery") != (obj["permission_ref"] is not None):
        raise _err(code)
    if obj["permission_ref"] is not None:
        vr._ref(obj["permission_ref"], code)
    vr._refs(obj["evidence_refs"], code)
    return obj


def _authorized(
    home: Any, state: Mapping[str, Any], basis: Mapping[str, Any],
    decision: Mapping[str, Any], *, kind: str = "commit",
    target: Mapping[str, Any] | None = None, required: list | None = None,
) -> dict[str, Any]:
    """One exact part approval: its kind and realized target, never another's."""
    permission = effects.validate_permission(home.read_ref(decision["permission_ref"]))
    approval = effects.validate_approval(home.read_ref(permission["approval_ref"]))
    # The delivery-only authority is the captured admission itself.
    authority_ref = state["admission_ref"]
    expected = {
        "input_id": None,
        "candidate_id": state["candidate_id"],
        "patch_sha256": basis["patch_sha256"],
        "source_after_sha256": basis["source_after_sha256"],
        "config_sha256": home.config_sha256,
        "effects": [
            {"kind": kind, "target": basis["target"] if target is None else target}
        ],
        "authority_ref": authority_ref,
    }
    if any(
        permission[key] != value or approval[key] != value
        for key, value in expected.items()
    ):
        raise _err("action_permission_mismatch")
    if permission["issuer"] != approval["issuer"]:
        raise _err("action_approval_mismatch")
    if required is None:
        required = [state["basis_ref"], basis["commit_plan_ref"]]
    for item in required:
        if item not in approval["evidence_refs"]:
            raise _err("delivery_approval_basis_missing")
    for item in approval["evidence_refs"]:
        home.resolve_ref(item)
    return permission


def decide(workflow_home: Path, candidate_id: str, value: object) -> dict[str, Any]:
    """Record one candidate decision; approval freezes the exact saved intent."""
    from .cicd_v2_runtime import V2Home

    home = V2Home(workflow_home)
    record = validate_decision(value)
    if record["candidate_id"] != candidate_id:
        raise _err("decision_argument_mismatch")
    key = vr.digest(record["request_id"])[:32]
    with home.state_lock():
        state = load_state(home, candidate_id)
        if state is None:
            raise _err("delivery_state_missing")
        path = _delivery_dir(home, candidate_id) / (key + ".decision.json")
        receipt = {
            "format": "millrace-plus-cicd-candidate-decision-receipt/v1",
            "candidate_id": candidate_id,
            "request_id": record["request_id"],
            "kind": record["kind"],
            "decision_sha256": vr.digest(record),
        }
        if path.exists():
            if _read(path) != canonical(record):
                raise _err("decision_conflict")
            return receipt
        if replay_decision(home, state, record):
            # Crash after the state save but before the marker: same receipt,
            # and the marker is repaired idempotently.
            write_exact(path, canonical(record), "decision_conflict")
            return receipt
        if state["settlement_ref"] is not None:
            raise _err("delivery_terminal")
        if record["expected_state_version"] != state["version"]:
            raise _err("stale_delivery_state")
        held = state["hold_ref"]
        if held is None or record["basis_sha256"] != held["sha256"]:
            raise _err("decision_basis_mismatch")
        for item in record["evidence_refs"]:
            home.resolve_ref(item)
        pending = [
            validate_decision(home.read_ref(ref))
            for ref in state["decision_refs"]
        ]
        if any(d["request_id"] not in state["applied_decision_ids"] for d in pending):
            raise _err("decision_pending")
        decision_ref = home.retain(record)
        if record["kind"] == "approve_delivery" and state.get("next_basis_ref"):
            state = _approve_successor(home, state, record, decision_ref)
        elif record["kind"] == "approve_delivery":
            if state["delivery_refs"] or state["basis_ref"] is None:
                raise _err("delivery_already_approved")
            runtime = _Reader(home, state)
            basis = validate_basis(runtime, state)
            _authorized(home, state, basis, record)
            delivery_id = vr.digest(
                {
                    "candidate_id": candidate_id,
                    "basis_ref": state["basis_ref"],
                    "permission_ref": record["permission_ref"],
                }
            )
            request = {
                "format": effects.REQUEST,
                "operation": "execute",
                "delivery_id": delivery_id,
                "effect_id": "0" * 64,
                "kind": "commit",
                "input_id": None,
                "candidate_id": candidate_id,
                "patch_sha256": basis["patch_sha256"],
                "source_after_sha256": basis["source_after_sha256"],
                "config_sha256": home.config_sha256,
                "permission_ref": record["permission_ref"],
                "target": basis["target"],
                "prior_effect_refs": [],
                "evidence_refs": [state["basis_ref"]],
            }
            request["effect_id"] = effects.effect_identity(request)
            effects.validate_request(request)
            delivery = {
                "format": DELIVERY,
                "delivery_id": delivery_id,
                "candidate_id": candidate_id,
                "input_id": None,
                "basis_ref": state["basis_ref"],
                "permission_ref": record["permission_ref"],
                "decision_ref": decision_ref,
                "intent_ref": home.retain(request),
            }
            state = save_state(
                home,
                state | {
                    "delivery_refs": [home.retain(delivery)],
                    "decision_refs": [*state["decision_refs"], decision_ref],
                    "applied_decision_ids": [
                        *state["applied_decision_ids"], record["request_id"]
                    ],
                    "hold_ref": None,
                    "phase": "guard_delivery",
                },
                state["version"],
            )
        else:
            if state["delivery_refs"]:
                # A possible send must be inspected before any closure decision.
                # Only an exact observed target with unknown attribution may be
                # closed administratively; the write then stays unresolved.
                runtime = CandidateRuntime(Path(state["execution"]["execution_home"]))
                delivery, operations, kind = segments(runtime, state)[-1]
                if (
                    _kind_disposition(home, operations, kind) == "inspect"
                    and not _read_only(home, delivery, kind)
                    and _closable(home, operations) is None
                ):
                    raise _err("effect_unresolved")
            state = save_state(
                home,
                state | {"decision_refs": [*state["decision_refs"], decision_ref]},
                state["version"],
            )
        write_exact(path, canonical(record), "decision_conflict")
    return receipt


def _approve_successor(
    home: Any, state: dict[str, Any], record: Mapping[str, Any], decision_ref: dict
) -> dict[str, Any]:
    """Approve the frozen next hosted effect; it pins its exact predecessor."""
    runtime = CandidateRuntime(Path(state["execution"]["execution_home"]))
    rows = segments(runtime, state)
    _, operations, last_kind = rows[-1]
    effects._processes_closed(home, operations)
    for row in operations:
        effects._completion(runtime, row)
    if (
        _kind_disposition(home, operations, last_kind) != "complete"
        or len(rows) >= len(KIND_ORDER)
    ):
        raise _err("hosted_prior_effect_unproven")
    kind = KIND_ORDER[len(rows)]
    report = home.read_ref(state["hold_ref"])
    if report.get("hold_reason") != kind + "_requires_operator":
        raise _err("decision_basis_mismatch")
    ref = state["next_basis_ref"]
    predecessor = state["delivery_refs"][-1]
    basis = validate_hosted_basis(runtime, state, ref, kind, predecessor, rows[-1])
    commit_basis = validate_basis(runtime, state)
    _authorized(
        home, state, commit_basis, record, kind=kind, target=basis["target"],
        required=_successor_evidence(ref, basis),
    )
    delivery_id = vr.digest(
        {
            "candidate_id": state["candidate_id"],
            "basis_ref": ref,
            "permission_ref": record["permission_ref"],
        }
    )
    request = {
        "format": effects.REQUEST,
        "operation": "execute",
        "delivery_id": delivery_id,
        "effect_id": "0" * 64,
        "kind": kind,
        "input_id": None,
        "candidate_id": state["candidate_id"],
        "patch_sha256": commit_basis["patch_sha256"],
        "source_after_sha256": commit_basis["source_after_sha256"],
        "config_sha256": home.config_sha256,
        "permission_ref": record["permission_ref"],
        "target": basis["target"],
        "prior_effect_refs": [predecessor],
        "evidence_refs": [ref],
    }
    request["effect_id"] = effects.effect_identity(request)
    effects.validate_request(request)
    intent_ref = home.retain(request)
    # The pinned guard and the peer read this same retained execute request.
    os.chmod(home.resolve_ref(intent_ref), 0o400, follow_symlinks=False)
    delivery = {
        "format": DELIVERY,
        "delivery_id": delivery_id,
        "candidate_id": state["candidate_id"],
        "input_id": None,
        "basis_ref": ref,
        "permission_ref": record["permission_ref"],
        "decision_ref": decision_ref,
        "intent_ref": intent_ref,
    }
    return save_state(
        home,
        state | {
            "delivery_refs": [*state["delivery_refs"], home.retain(delivery)],
            "decision_refs": [*state["decision_refs"], decision_ref],
            "applied_decision_ids": [
                *state["applied_decision_ids"], record["request_id"]
            ],
            "hold_ref": None,
            "next_basis_ref": None,
            "phase": "guard_delivery",
        },
        state["version"],
    )


def _read_only(home: Any, delivery: Mapping[str, Any], kind: str) -> bool:
    """Effects that never write: the check, and an authorized PR reuse."""
    if kind == "remote_checks":
        return True
    return kind == "pull_request" and home.read_ref(delivery["intent_ref"])[
        "target"
    ]["mode"] == "reuse"


def _closable(home: Any, operations: list[dict[str, Any]]) -> str | None:
    """The exact-observation diagnostic that permits administrative closure."""
    if not operations or operations[-1]["status"] != "accepted":
        return None
    result = home.read_ref(operations[-1]["result_ref"])
    if result["status"] == "uncertain" and result["diagnostic"] in hg.CLOSABLE:
        return str(result["diagnostic"])
    return None


def replay_decision(
    home: Any, state: Mapping[str, Any], record: Mapping[str, Any]
) -> bool:
    """True when this exact request already won in durable state."""
    for ref in state["decision_refs"]:
        saved = validate_decision(home.read_ref(ref))
        if saved["request_id"] != record["request_id"]:
            continue
        if canonical(saved) != canonical(record):
            raise _err("decision_conflict")
        return True
    return False


class _Reader:
    """Read-only facade for status/decide basis checks without a Core instance."""

    def __init__(self, home: Any, state: Mapping[str, Any]) -> None:
        self.home = home
        self._state = state

    def admission(self, state: Mapping[str, Any]) -> dict[str, Any]:
        return _admission(self.home, state)


def status(workflow_home: Path, candidate_id: str) -> dict[str, Any]:
    from .cicd_v2_runtime import V2Home

    home = V2Home(workflow_home)
    state = load_state(home, candidate_id)
    if state is None:
        raise _err("delivery_state_missing")
    reader = _Reader(home, state)
    _admission(home, state)
    basis = None if state["basis_ref"] is None else validate_basis(reader, state)
    decisions = [
        validate_decision(home.read_ref(ref)) for ref in state["decision_refs"]
    ]
    return {
        "candidate_id": candidate_id,
        "input_id": None,
        "state": state,
        "delivery_basis_ref": state["basis_ref"],
        "commit_plan_ref": None if basis is None else basis["commit_plan_ref"],
        "target": None if basis is None else basis["target"],
        "hold": None if state["hold_ref"] is None else home.read_ref(state["hold_ref"]),
        "settlement": None
        if state["settlement_ref"] is None
        else home.read_ref(state["settlement_ref"]),
        "decisions": decisions,
        "local_receipt": None
        if state.get("local_receipt_ref") is None
        else home.read_ref(state["local_receipt_ref"]),
        "next_basis_ref": state.get("next_basis_ref"),
        "next_basis": None
        if state.get("next_basis_ref") is None
        else home.read_ref(state["next_basis_ref"]),
        "waits": [home.read_ref(ref) for ref in state.get("wait_refs", [])],
    }


# ---------------------------------------------------------------- nodes


def _stops(runtime: CandidateRuntime, state: Mapping[str, Any]) -> list[dict]:
    rows = [
        validate_decision(runtime.home.read_ref(ref))
        for ref in state["decision_refs"]
    ]
    return [
        row for row in rows
        if row["kind"] in {"close", "cancel"}
        and row["request_id"] not in state["applied_decision_ids"]
    ]


def _hosted(runtime: Any, state: Mapping[str, Any]) -> bool:
    return runtime.admission(state)["hosted"] is not None


def _sealed_unchanged(home: Any, state: Mapping[str, Any]) -> None:
    """Hosted steps use only the sealed object; any store change holds."""
    receipt = home.read_ref(state["local_receipt_ref"])
    store = Path(receipt["target"]["repository_root"])
    if _rgit().store_state(store) != home.read_ref(receipt["sealed_store_ref"]):
        raise _err("retained_store_changed")


def _state_fence(home: Any, state: Mapping[str, Any]) -> str | None:
    """A durable pre-approval observation fence (undeclared write or store drift)."""
    ref = state.get("fence_ref")
    return None if ref is None else str(home.read_ref(ref)["reason"])


def _first_fence(home: Any, rows: list, state: Mapping[str, Any] | None = None):
    if state is not None and _state_fence(home, state) is not None:
        return _state_fence(home, state)
    for _, operations, _ in rows:
        fence = effect_fence(home, operations)
        if fence is not None:
            return fence
    return None


def _hold_reason(home: Any, state: Mapping[str, Any], default: str) -> str:
    if state["hold_ref"] is None:
        return default
    return str(home.read_ref(state["hold_ref"])["hold_reason"])


def _last_diagnostic(home: Any, operations: list[dict[str, Any]]) -> str | None:
    ref = operations[-1]["result_ref"] if operations else None
    return None if ref is None else home.read_ref(ref)["diagnostic"]


def reconcile(runtime: CandidateRuntime, mine: Mapping[str, Any]) -> dict:
    home = runtime.home
    with home.state_lock():
        state = runtime.state()
        runtime._stopped(state, mine)
        if state["delivery_refs"]:
            state = accept_observation(runtime, state)
        if state["settlement_ref"] is not None or _stops(runtime, state):
            return _out("SETTLE_READY")
        if state["basis_ref"] is None:
            return _out("FREEZE_READY")
        if state.get("next_basis_ref") is not None:
            # A frozen successor waits for its own operator approval.
            return runtime.hold(
                state, _hold_reason(home, state, "delivery_requires_operator")
            )
        if not state["delivery_refs"]:
            return runtime.hold(state, "delivery_requires_operator")
        _, operations, kind = segments(runtime, state)[-1]
        try:
            effects._processes_closed(home, operations)
        except vr.CicdV2Error as exc:
            return runtime.hold(state, exc.code)
        choice = _kind_disposition(home, operations, kind)
        if choice == "inspect" and kind == "remote_checks" and (
            _window_closed(runtime, state, operations)
            or _expired(home, state, operations) is not None
        ):
            return _out("DELIVERY_READY", "remote_check_window_closed")
        if choice == "inspect":
            return _out("EFFECT_UNKNOWN", "inspect_saved_effect")
        if choice in {"prepare", "execute", "complete", "wait", "terminal"}:
            return _out("DELIVERY_READY", "delivery_saved")
        if choice == "displaced":
            return runtime.hold(
                state, _last_diagnostic(home, operations) or "effect_displaced"
            )
        return runtime.hold(
            state, _last_diagnostic(home, operations) or "effect_preparation_uncertain"
        )


def guard(runtime: CandidateRuntime, mine: Mapping[str, Any]) -> dict:
    home = runtime.home
    with home.state_lock():
        state = runtime.state()
        runtime._stopped(state, mine)
        state = accept_observation(runtime, state)
        rows = segments(runtime, state)
        _, operations, kind = rows[-1]
        for _, ops, _ in rows:
            effects._processes_closed(home, ops)
            for row in ops:
                effects._completion(runtime, row)
        choice = _kind_disposition(home, operations, kind)
        if _stops(runtime, state):
            return _out("STOP", "operator_stop")
        fenced = _first_fence(home, rows, state)
        if fenced is not None and choice != "inspect":
            # Later read-only evidence may be appended but cannot clear it.
            return runtime.hold(state, fenced)
        if kind == "remote_checks" and choice in {"wait", "inspect"} and (
            _expired(home, state, operations) is not None
            or _window_closed(runtime, state, operations)
        ):
            # A selected check past its approved window ends in the terminal
            # held path, never a generic node error.
            if _expired(home, state, operations) is None:
                state = _record_expiry(runtime, state, rows[-1][0], operations)
            runtime.hold(state, "remote_check_wait_expired")
            return _out("TERMINAL_HOLD", "remote_check_wait_expired")
        if choice in {"inspect", "held", "displaced"}:
            reason = _last_diagnostic(home, operations)
            if reason is None and fenced is not None:
                reason = fenced
            return runtime.hold(
                state,
                reason
                or (
                    "effect_inspection_required"
                    if choice == "inspect"
                    else "effect_preparation_uncertain"
                ),
            )
        if kind == "remote_checks" and choice == "wait":
            return _out("WAIT", _last_diagnostic(home, operations) or "pending")
        if choice == "terminal":
            reason = _last_diagnostic(home, operations) or "remote_check_failed"
            runtime.hold(state, reason)
            return _out("TERMINAL_HOLD", reason)
        if kind != "commit" or (
            choice == "complete" and state.get("local_receipt_ref") is not None
        ):
            return _hosted_guard(runtime, state, rows, kind, choice)
    # Workarea and exclusion checks use control calls and owner locks only.
    # A repeated after-commit snapshot compares with the before snapshot.
    try:
        basis, current = current_basis(runtime, state)
    except REFUSALS as exc:
        with home.state_lock():
            return runtime.hold(runtime.state(), exc.code)
    rgit = _rgit()
    plan = home.read_ref(basis["commit_plan_ref"])
    store = Path(basis["target"]["repository_root"])
    scratch = _delivery_dir(home, state["candidate_id"]) / (
        "guard-" + str(mine["invocation_id"])
    )
    scratch.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        observed = rgit.observe(
            store, plan, basis["target"]["branch"], scratch,
            deadline=float(mine["deadline"]),
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    expected = "applied" if choice == "complete" else "not_applied"
    with home.state_lock():
        state = runtime.state()
        if observed != expected:
            return runtime.hold(state, "retained_store_changed")
        _, operations = history(runtime, state)
        try:
            # No post-hoc seal: the store must equal the last verified state.
            check_store_continuity(
                home, basis, operations, plan, rgit.store_entries(store)
            )
        except REFUSALS as exc:
            return runtime.hold(state, exc.code)
        if choice in {"prepare", "execute"}:
            return _out(
                "PREPARE_REQUIRED" if choice == "prepare" else "AUTHORIZED",
                "exact_saved_effect",
            )
        # The commit applied: repeat both workarea snapshots under exclusion.
        sealed = rgit.seal(store)
        receipt = {
            "format": RECEIPT,
            "candidate_id": state["candidate_id"],
            "input_id": None,
            "status": "local_committed",
            "commit": plan["commit"],
            "target": basis["target"],
            "basis_ref": state["basis_ref"],
            "delivery_refs": state["delivery_refs"],
            "after_ref": home.retain(current | {"phase": "after_commit"}),
            "sealed_store_ref": home.retain(sealed),
            "hold_ref": None,
            # A prior inspection hold is resolved by this proven application.
            "resolved_hold_ref": state["hold_ref"],
            "unresolved_effect": False,
            "fence": None,
            "decision_request_id": None,
            "hosted": None,
            "recorded_at": _now(),
        }
        if _hosted(runtime, state):
            # Hosted route: the local receipt is retained, not terminal.
            runtime._save(
                state, local_receipt_ref=home.retain(receipt), hold_ref=None,
                phase="guard_delivery",
            )
            return _out("FREEZE_NEXT", "push_basis_required")
        state = runtime._save(
            state, settlement_ref=home.retain(receipt), hold_ref=None, phase="settle"
        )
    return _out("COMPLETE")


def _hosted_guard(
    runtime: CandidateRuntime, state: dict, rows: list, kind: str, choice: str
) -> dict:
    """Hosted steps: the sealed store and retained evidence only (lock held)."""
    home = runtime.home
    try:
        _sealed_unchanged(home, state)
    except REFUSALS as exc:
        return runtime.hold(state, exc.code)
    if choice in {"prepare", "execute"}:
        return _out(
            "PREPARE_REQUIRED" if choice == "prepare" else "AUTHORIZED",
            "exact_saved_effect",
        )
    if choice != "complete":
        return runtime.hold(state, "effect_preparation_uncertain")
    if kind != "remote_checks":
        return _out("FREEZE_NEXT", KIND_ORDER[len(rows)] + "_basis_required")
    local = home.read_ref(state["local_receipt_ref"])
    receipt = {
        "format": RECEIPT,
        "candidate_id": state["candidate_id"],
        "input_id": None,
        "status": "hosted_delivered",
        "commit": local["commit"],
        "target": local["target"],
        "basis_ref": state["basis_ref"],
        "delivery_refs": state["delivery_refs"],
        "after_ref": local["after_ref"],
        "sealed_store_ref": local["sealed_store_ref"],
        "hold_ref": None,
        "resolved_hold_ref": state["hold_ref"],
        "unresolved_effect": False,
        "fence": None,
        "decision_request_id": None,
        "hosted": hosted_facts(home, state, rows),
        "recorded_at": _now(),
    }
    runtime._save(
        state, settlement_ref=home.retain(receipt), hold_ref=None, phase="settle"
    )
    return _out("COMPLETE")


def hosted_facts(home: Any, state: Mapping[str, Any], rows: list) -> dict[str, Any]:
    """Positive hosted facts from accepted results and retained observations."""
    admission = _admission(home, state)
    hosted = admission["hosted"]
    effects_rows = []
    pull, check = None, None
    for delivery, operations, kind in rows[1:]:
        last = next(
            (row for row in reversed(operations) if row["result_ref"] is not None),
            None,
        )
        entry = {
            "kind": kind,
            "delivery_id": delivery["delivery_id"],
            "intent_ref": delivery["intent_ref"],
            "status": None, "diagnostic": None, "remote_id": None,
            "observed_head": None, "result_ref": None, "observation_ref": None,
        }
        if last is not None:
            result = home.read_ref(last["result_ref"])
            observation_ref = last["retained_evidence_refs"][1]["retained_ref"]
            entry.update(
                status=result["status"], diagnostic=result["diagnostic"],
                remote_id=result["remote_id"], observed_head=result["observed_head"],
                result_ref=last["result_ref"], observation_ref=observation_ref,
            )
            observation = home.read_ref(observation_ref)
            if kind == "pull_request" and result["status"] == "applied":
                pull = _pull_request_identity(home, last) | {
                    "mode": home.read_ref(delivery["intent_ref"])["target"]["mode"]
                }
            if kind == "remote_checks":
                runs = observation.get("check_runs") or []
                selected = [
                    row for row in runs
                    if row.get("name") == hosted["check"]["name"]
                    and row.get("app_id") == hosted["check"]["app_id"]
                ]
                actions = observation.get("actions") or {}
                check = {
                    "check_id": hosted["check"]["check_id"],
                    "check_run": selected[0] if len(selected) == 1 else None,
                    "run": actions.get("run"),
                    "jobs": actions.get("jobs"),
                    "log_sha256": (actions.get("log") or {}).get("sha256"),
                }
        effects_rows.append(entry)
    return {
        "repository": {
            key: hosted["repository"][key] for key in ("id", "full_name", "owner_id")
        },
        "branch": admission["delivery_ref"],
        "base_ref": hosted["base_ref"],
        "actor": {
            key: hosted["actor"][key]
            for key in ("app_id", "installation_id", "app_slug")
        },
        "local_receipt_ref": state.get("local_receipt_ref"),
        "effects": effects_rows,
        "pull_request": pull,
        "check": check,
        "wait_refs": list(state.get("wait_refs", [])),
    }


def hold_node(runtime: CandidateRuntime, mine: Mapping[str, Any]) -> dict:
    with runtime.home.state_lock():
        state = runtime.state()
        if state["hold_ref"] is None:
            runtime.hold(state, "effect_inspection_required")
        return _out("WAIT_OPERATOR")


def _expired(
    home: Any, state: Mapping[str, Any], operations: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """The expiry record for this check effect's approved window, if recorded."""
    if not operations:
        return None
    effect = home.read_ref(operations[0]["request_ref"])["effect_id"]
    for ref in state.get("wait_refs", []):
        record = home.read_ref(ref)
        if record.get("status") == "expired" and record.get("effect_id") == effect:
            return record | {"ref": ref}
    return None


def _window_closed(
    runtime: CandidateRuntime, state: Mapping[str, Any], operations: list
) -> bool:
    """The selected check effect observed once and its approved window ended."""
    if not _check_window_started(operations):
        return False
    return time.time() >= _check_deadline(
        runtime.home, operations, _wait_policy(runtime, state)
    )


def _record_expiry(
    runtime: CandidateRuntime, state: dict, delivery: Mapping[str, Any],
    operations: list,
) -> dict[str, Any]:
    """Durable expiry for a late observation or closure (lock held)."""
    home = runtime.home
    intent = home.read_ref(delivery["intent_ref"])
    accepted = [row for row in operations if row["status"] == "accepted"]
    deadline = _check_deadline(home, operations, _wait_policy(runtime, state))
    record = {
        "format": WAIT,
        "candidate_id": state["candidate_id"],
        "delivery_id": intent["delivery_id"],
        "effect_id": intent["effect_id"],
        "kind": "remote_checks",
        "pending_result_ref": accepted[-1]["result_ref"],
        "policy_ref": home.read_ref(delivery["basis_ref"])["wait_policy_ref"],
        "status": "expired",
        "due_at": None,
        "deadline_at": datetime.fromtimestamp(deadline, UTC).isoformat(),
        "recorded_at": _now(),
    }
    return runtime._save(
        state, wait_refs=[*state.get("wait_refs", []), home.retain(record)]
    )


def _terminal(
    runtime: CandidateRuntime, state: Mapping[str, Any]
) -> tuple[str, list, dict | None] | None:
    """A nonpassing read-only check or an expired wait ends in a held receipt."""
    if not state["delivery_refs"] or state.get("local_receipt_ref") is None:
        return None
    home = runtime.home
    rows = segments(runtime, state)
    _, operations, kind = rows[-1]
    if kind != "remote_checks":
        return None
    choice = _kind_disposition(home, operations, kind)
    if choice == "terminal":
        return _last_diagnostic(home, operations) or "remote_check_failed", rows, None
    if choice in {"wait", "inspect"}:
        expired = _expired(home, state, operations)
        if expired is not None:
            return "remote_check_wait_expired", rows, expired
    return None


def settle(runtime: CandidateRuntime, mine: Mapping[str, Any]) -> dict:
    """Finish a delivery, record a terminal hold, or close after closure.

    An unresolved possible send (inspect disposition) is never closed here: it
    stays fenced in H, except an exact observed target with unknown
    attribution, which closes with the write recorded as unresolved.
    """
    home = runtime.home
    with home.state_lock():
        state = runtime.state()
        runtime._stopped(state, mine)
        if state["settlement_ref"] is not None:
            receipt = home.read_ref(state["settlement_ref"])
            if receipt["status"] in {"local_committed", "hosted_delivered"}:
                return _out("SETTLED")
            return _out("HELD" if receipt["status"] == "held" else "CLOSED")
        stops = _stops(runtime, state)
        if not stops:
            terminal = _terminal(runtime, state)
            if terminal is None:
                raise _err("settlement_unavailable")
            return _terminal_hold(runtime, state, *terminal)
        commit, fenced, closable = None, None, None
        rows: list = []
        if state["delivery_refs"]:
            rows = segments(runtime, state)
            delivery, operations, kind = rows[-1]
            for _, ops, _ in rows:
                effects._processes_closed(home, ops)
                for row in ops:
                    effects._completion(runtime, row)
            choice = _kind_disposition(home, operations, kind)
            fenced = _first_fence(home, rows, state)
            if choice == "inspect" and not _read_only(home, delivery, kind):
                closable = _closable(home, operations)
                if closable is None:
                    return runtime.hold(state, "effect_unresolved")
            basis = validate_basis(runtime, state)
            try:
                if state.get("local_receipt_ref") is not None:
                    _sealed_unchanged(home, state)
                else:
                    check_store_continuity(
                        home, basis, rows[0][1],
                        home.read_ref(basis["commit_plan_ref"]),
                        _rgit().store_entries(
                            Path(basis["target"]["repository_root"])
                        ),
                    )
            except REFUSALS as exc:
                # Drift after a possible send stays unresolved through closure.
                fenced = fenced or exc.code
            if len(rows) > 1 or choice == "complete":
                commit = home.read_ref(basis["commit_plan_ref"])["commit"]
        hold = state["hold_ref"] or home.retain(
            runtime.report(state, "held", "operator_" + stops[0]["kind"])
        )
        fence = fenced or closable
        receipt = {
            "format": RECEIPT,
            "candidate_id": state["candidate_id"],
            "input_id": None,
            "status": "closed" if stops[0]["kind"] == "close" else "cancelled",
            "commit": commit,
            "target": None
            if state["basis_ref"] is None
            else home.read_ref(state["basis_ref"])["target"],
            "basis_ref": state["basis_ref"],
            "delivery_refs": state["delivery_refs"],
            "after_ref": None,
            "sealed_store_ref": None,
            "hold_ref": hold,
            "resolved_hold_ref": None,
            # Closure refuses an inspect disposition unless the exact target
            # was observed. An output, store or attribution fence stays
            # unresolved: administrative closure never clears it.
            "unresolved_effect": fence is not None,
            "fence": fence,
            "decision_request_id": stops[0]["request_id"],
            "hosted": hosted_facts(home, state, rows) if len(rows) > 1 else None,
            "recorded_at": _now(),
        }
        runtime._save(
            state,
            hold_ref=hold,
            settlement_ref=home.retain(receipt),
            applied_decision_ids=[
                *state["applied_decision_ids"], stops[0]["request_id"]
            ],
            phase="settle",
        )
        return _out("CLOSED")


def _terminal_hold(
    runtime: CandidateRuntime, state: dict, reason: str, rows: list,
    expired: dict | None,
) -> dict:
    """Terminal held delivery receipt (lock held); the hold stays durable in H."""
    home = runtime.home
    for _, ops, _ in rows:
        effects._processes_closed(home, ops)
        for row in ops:
            effects._completion(runtime, row)
    if state["hold_ref"] is None or home.read_ref(state["hold_ref"])[
        "hold_reason"
    ] != reason:
        runtime.hold(state, reason)
        state = runtime.state()
    local = home.read_ref(state["local_receipt_ref"])
    facts = hosted_facts(home, state, rows)
    facts["expiry_ref"] = None if expired is None else expired["ref"]
    receipt = {
        "format": RECEIPT,
        "candidate_id": state["candidate_id"],
        "input_id": None,
        "status": "held",
        "commit": local["commit"],
        "target": local["target"],
        "basis_ref": state["basis_ref"],
        "delivery_refs": state["delivery_refs"],
        "after_ref": local["after_ref"],
        "sealed_store_ref": local["sealed_store_ref"],
        "hold_ref": state["hold_ref"],
        "resolved_hold_ref": None,
        "unresolved_effect": False,
        "fence": reason,
        "decision_request_id": None,
        "hosted": facts,
        "recorded_at": _now(),
    }
    runtime._save(state, settlement_ref=home.retain(receipt), phase="settle")
    return _out("HELD", reason)


def _wait_policy(runtime: CandidateRuntime, state: Mapping[str, Any]) -> dict:
    return hg.validate_wait_policy(runtime.admission(state)["wait_policy"])


def _parse(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _wait_facts(
    runtime: CandidateRuntime, state: dict, operations: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], float, float]:
    """(state, wait record, due time, initial deadline); lock held."""
    home = runtime.home
    policy = _wait_policy(runtime, state)
    delivery, _, _ = segments(runtime, state)[-1]
    intent = home.read_ref(delivery["intent_ref"])
    pending_ref = operations[-1]["result_ref"]
    pending = home.read_ref(pending_ref)
    deadline = _check_deadline(home, operations, policy)
    due = _parse(pending["observed_at"]) + policy["cadence_seconds"]
    waits = [home.read_ref(ref) for ref in state.get("wait_refs", [])]
    current = next(
        (row for row in waits if row["pending_result_ref"] == pending_ref
         and row["status"] == "waiting"),
        None,
    )
    if current is None:
        current = {
            "format": WAIT,
            "candidate_id": state["candidate_id"],
            "delivery_id": intent["delivery_id"],
            "effect_id": intent["effect_id"],
            "kind": "remote_checks",
            "pending_result_ref": pending_ref,
            "policy_ref": home.read_ref(delivery["basis_ref"])["wait_policy_ref"],
            "status": "waiting",
            "due_at": datetime.fromtimestamp(due, UTC).isoformat(),
            "deadline_at": datetime.fromtimestamp(deadline, UTC).isoformat(),
            "recorded_at": _now(),
        }
        state = runtime._save(
            state, wait_refs=[*state.get("wait_refs", []), home.retain(current)],
            phase="wait_effect",
        )
    # Recorded times round-trip through ISO text; compare at millisecond grain.
    if abs(_parse(current["deadline_at"]) - deadline) > 0.001 or (
        waits and abs(_parse(waits[0]["deadline_at"]) - deadline) > 0.001
    ):
        raise _err("effect_wait_changed")
    return state, current, due, deadline


def _check_deadline(
    home: Any, operations: list[dict[str, Any]], policy: Mapping[str, Any]
) -> float:
    """The approved observation window ends a fixed time after the first
    accepted check observation; restarts and later results keep it."""
    first = next(
        home.read_ref(row["result_ref"]) for row in operations
        if row["status"] == "accepted" and row["operation"] != "prepare"
    )
    return _parse(first["observed_at"]) + policy["observation_window_seconds"]


def _check_window_started(operations: list[dict[str, Any]]) -> bool:
    return any(
        row["status"] == "accepted" and row["operation"] != "prepare"
        for row in operations
    )


def wait_node(runtime: CandidateRuntime, mine: Mapping[str, Any]) -> dict:
    """Wait one cadence slice for a pending check; due permits only inspection."""
    home = runtime.home
    with home.state_lock():
        state = runtime.state()
        runtime._stopped(state, mine)
        state = accept_observation(runtime, state)
        _, operations, kind = segments(runtime, state)[-1]
        if kind != "remote_checks" or _kind_disposition(
            home, operations, kind
        ) != "wait" or _stops(runtime, state):
            return _out("INTERRUPTED", "wait_not_selected")
        state, record, due, deadline = _wait_facts(runtime, state, operations)
        policy = _wait_policy(runtime, state)
    end = float(mine["deadline"]) - policy["bookkeeping_seconds"]

    def control() -> bool:
        view = runtime._run(str(mine["run_id"]))
        return bool(
            view.get("run_gate") or view.get("cancel_requested") or any(
                row.get("status") == "queued" for row in view.get("controls", [])
            )
        )

    while True:
        now = time.time()
        if now >= deadline:
            break
        if now >= due:
            return _out("DUE", "remote_check_due")
        if control():
            return _out("INTERRUPTED", "control_pending")
        if now >= end:
            return _out("INTERRUPTED", "wait_slice_exhausted")
        time.sleep(
            max(0.05, min(policy["control_interval_seconds"], due - now,
                          deadline - now, end - now))
        )
    with home.state_lock():
        state = runtime.state()
        expiry = record | {"status": "expired", "recorded_at": _now()}
        state = runtime._save(
            state, wait_refs=[*state.get("wait_refs", []), home.retain(expiry)]
        )
        runtime.hold(state, "remote_check_wait_expired")
    return _out("EXPIRED", "remote_check_wait_expired")


def operation(
    runtime: CandidateRuntime, name: str, invocation: dict[str, Any],
    supplied: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One effect operation; the durable reservation precedes any possible send."""
    from . import cicd_v2_checks as checks

    home = runtime.home
    check_deadline = None
    with home.state_lock():
        state = runtime.state()
        runtime._stopped(state, invocation)
        state = accept_observation(runtime, state)
        rows = segments(runtime, state)
        delivery, operations, kind = rows[-1]
        effects._processes_closed(home, operations)
        for _, ops, _ in rows[:-1]:
            for row in ops:
                effects._completion(runtime, row)
        choice = _kind_disposition(home, operations, kind)
        if name not in {"prepare", "execute", "inspect"}:
            raise _err("effect_operation_mismatch")
        if name != "inspect" and choice != name:
            raise _err("effect_inspection_required")
        if name == "inspect" and (
            not _admits(home, operations, kind, "inspect")
            or not any(row["operation"] == "execute" for row in operations)
        ):
            raise _err("effect_send_not_reserved")
        if name != "inspect" and _stops(runtime, state):
            raise _err("operator_decision_pending")
        fenced = _first_fence(home, rows, state)
        if fenced is not None and name != "inspect":
            raise _err(fenced)
        if kind == "remote_checks" and name == "inspect" and (
            _check_window_started(operations)
        ):
            due = None
            if choice == "wait":
                # Due permits only read-only inspection of the pending check.
                state, _, due, check_deadline = _wait_facts(runtime, state, operations)
            else:
                check_deadline = _check_deadline(
                    home, operations, _wait_policy(runtime, state)
                )
            now = time.time()
            if now >= check_deadline:
                raise _err("remote_check_window_closed")
            if due is not None and now < due:
                raise _err("effect_wait_not_due")
    fresh = runtime.current(name + "_effect")
    if any(fresh[key] != invocation[key] for key in fresh if key != "public_run_ref"):
        raise _err("effect_context_changed")
    if name != "inspect" and kind == "commit":
        try:
            current_basis(runtime, state)
        except REFUSALS as exc:
            with home.state_lock():
                runtime.hold(runtime.state(), exc.code)
            return _out("REFUSED", exc.code)
    with home.state_lock():
        latest = runtime.state()
        if latest != state:
            raise _err("effect_state_changed")
        admission = runtime.admission(state)
        basis = validate_basis(runtime, state)
        plan = home.read_ref(basis["commit_plan_ref"])
        rgit = _rgit()
        store = Path(basis["target"]["repository_root"])
        sealed = None
        try:
            if kind == "commit":
                # The store must still be exactly the last verified state (or
                # the approved base plus only C/ref after an interrupted execute).
                store_before = rgit.store_entries(store)
                check_store_continuity(home, basis, operations, plan, store_before)
            else:
                _sealed_unchanged(home, state)
                sealed = rgit.store_state(store)
        except REFUSALS as exc:
            runtime.hold(state, exc.code)
            raise
        intent = home.read_ref(delivery["intent_ref"])
        request = effects.validate_request(intent | {"operation": name}, name)
        if supplied is not None and supplied != request:
            raise _err("effect_intent_changed")
        if check_deadline is not None and time.time() >= check_deadline:
            raise _err("remote_check_window_closed")
        request_ref = home.retain(request)
        stem = request["effect_id"] + "-" + invocation["invocation_id"]
        result_path = home.workspace / (stem + ".effect-result.json")
        evidence_path = result_path.with_suffix(".evidence.json")
        observation_path = result_path.with_suffix(".observation.json")
        run_dir = _run_dir(home, state["candidate_id"], invocation["invocation_id"])
        if (
            result_path.exists() or evidence_path.exists()
            or observation_path.exists() or run_dir.exists()
        ):
            raise _err("effect_operation_already_started")
        command = _expanded(
            home, _command(admission, name, kind), request_ref, result_path
        )
        record = {
            "format": effects.RETAINED_OPERATION,
            "delivery_id": delivery["delivery_id"],
            "intent_ref": delivery["intent_ref"],
            "operation": name,
            "request_ref": request_ref,
            "command_id": command["id"],
            "command_sha256": cc.execution_sha256(
                cc.execution_of(command, policy=home.policy)
            ),
            "argv_sha256": vr.digest(command["argv"]),
            "invocation": invocation,
            "process_ref": None,
            "result_ref": None,
            "retained_evidence_refs": [],
            "completion_ref": None,
            "status": "reserved",
            "previous_ref": state["delivery_refs"][-1],
        }
        state = runtime._save(
            state,
            delivery_refs=[*state["delivery_refs"], home.retain(record)],
            phase=name + "_effect",
        )
        run_dir.mkdir(mode=0o700, parents=True)
    owned_before = owned_entries(home, store)
    with checks.TermPropagation() as term:
        observed = checks.run_command(
            run_dir,
            home.policy,
            command,
            home.guards,
            base_environment=os.environ,
            deadline=min(
                invocation["deadline"], time.time() + command["timeout_seconds"]
            ),
            cancelled=term.cancelled,
            on_started=term.started,
        )
        term.pid = None
    # Compare effect-owned outputs before this process retains its own records.
    workspace = home.workspace
    declared = {
        result_path.relative_to(workspace).as_posix(),
        evidence_path.relative_to(workspace).as_posix(),
    }
    if kind != "commit":
        declared.add(observation_path.relative_to(workspace).as_posix())
    undeclared = undeclared_changes(
        owned_before, owned_entries(home, store), declared
    )
    process = {k: v for k, v in observed.items() if k not in {"stdout", "stderr"}}
    process["cwd"] = str(run_dir)
    process["stdout_ref"] = home.retain_bytes(observed["stdout"], ".stdout")
    process["stderr_ref"] = home.retain_bytes(observed["stderr"], ".stderr")
    if kind == "commit":
        store_after = rgit.store_entries(store)
        try:
            transition = rgit.validate_store_transition(
                store_before, store_after, plan, basis["target"]["branch"]
            )
        except vr.CicdV2Error:
            transition = None
        process["store_transition"] = transition
        # The exact post-operation store; the next step must start from it.
        process["store_entries_ref"] = home.retain(entries_record(store_after))
        store_ok = transition == "unchanged" or (name == "execute" and transition)
    else:
        try:
            store_ok = rgit.store_state(store) == sealed
        except REFUSALS:
            store_ok = False
        transition = "unchanged" if store_ok else None
        process["store_unchanged"] = store_ok
    result, result_ref, retained = None, None, []
    try:
        raw = _read(result_path, limit=home.guards.get("input"))
        result, result_ref, retained = effects._retain_result(home, raw, request)
        if kind == "commit":
            _result_plan(home, basis, result)
    except (OSError, ValueError, *REFUSALS):
        result, result_ref, retained = None, None, []
    fence = None
    if undeclared:
        fence = "undeclared_effect_output"
    elif not store_ok:
        fence = "effect_store_inconsistent"
    if undeclared:
        process["undeclared_outputs"] = undeclared
    consistent = True
    checked = {"applied", "not_applied", "prepared"}
    if kind == "commit" and result is not None and result["status"] in checked:
        # Re-observe independently. Applied needs exact C and its ref (execute:
        # complete transition; inspect: unchanged). Absence needs the exact
        # approved base with neither C nor the ref.
        base = load_entries(home, basis["store_entries_ref"])
        consistent = observation_consistent(
            name,
            result["status"],
            transition,
            _observe_store(
                rgit, home, state["candidate_id"], invocation, store, plan,
                basis["target"]["branch"],
            ),
            store_after == base,
        )
        if not consistent:
            fence = fence or "effect_store_inconsistent"
    if fence is not None:
        # Durable: no later inspection or resume can settle past this fence.
        process["fence"] = fence
        process["diagnostic"] = process.get("diagnostic") or fence
    # Use the parent runner's clock to bound acceptance, including a child
    # that exits during deadline cleanup or returns a backdated result.
    late_check = (
        check_deadline is not None and _parse(observed["finished_at"]) >= check_deadline
    )
    if late_check and process["diagnostic"] is None:
        process["diagnostic"] = "remote_check_window_closed"
    keep, status, diagnostic = classify_observation(
        process_passed=observed["status"] == "passed" and not late_check,
        outputs_clean=not undeclared and bool(store_ok) and consistent,
        result=result,
    )
    if result_ref is not None and not keep:
        # Faithful raw evidence only; it never becomes an accepted observation.
        process["unaccepted_result_ref"] = result_ref
    with home.state_lock():
        latest = runtime.state()
        if latest != state:
            raise _err("effect_state_changed")
        runtime._save(
            state,
            delivery_refs=[
                *state["delivery_refs"],
                home.retain(
                    record | {
                        "status": "observed",
                        "process_ref": home.retain(process),
                        "result_ref": result_ref if keep else None,
                        "retained_evidence_refs": retained if keep else [],
                        "previous_ref": state["delivery_refs"][-1],
                    }
                ),
            ],
        )
    outcome = OUTCOMES.get(status, "UNCERTAIN")
    return {"outcome": outcome, "summary": diagnostic or status, "refs": []}


APPLIED_TRANSITION = {"execute": "complete", "inspect": "unchanged"}
STORE_ENTRIES = "millrace-plus-cicd-retained-store-entries/v1"


def entries_record(entries: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "format": STORE_ENTRIES,
        "entries": {path: list(facts) for path, facts in sorted(entries.items())},
    }


def load_entries(home: Any, ref: dict) -> dict[str, tuple]:
    record = vr._record(
        home.read_ref(ref), ("format", "entries"), STORE_ENTRIES,
        "invalid_retained_store_entries",
    )
    entries = record["entries"]
    if not isinstance(entries, dict) or any(
        not isinstance(facts, list) or len(facts) != 3 for facts in entries.values()
    ):
        raise _err("invalid_retained_store_entries")
    return {path: tuple(facts) for path, facts in entries.items()}


def check_store_continuity(
    home: Any, basis: Mapping[str, Any], operations: list[dict[str, Any]],
    plan: Mapping[str, Any], current: Mapping[str, Any],
) -> None:
    """Refuse store drift between steps.

    The anchor is the approved base, then each recorded post-operation store.
    After it, only an execute reserved without a recorded observation may have
    added exactly C and its create-only ref; otherwise the store is unchanged.
    """
    anchor = load_entries(home, basis["store_entries_ref"])
    pending = False
    for row in operations:
        if row["process_ref"] is not None:
            ref = home.read_ref(row["process_ref"]).get("store_entries_ref")
            if ref is None:
                raise _err("retained_store_unproven")
            anchor, pending = load_entries(home, ref), False
        elif row["status"] == "reserved" and row["operation"] == "execute":
            pending = True
    try:
        transition = _rgit().validate_store_transition(
            anchor, dict(current), dict(plan), basis["target"]["branch"]
        )
    except vr.CicdV2Error as exc:
        raise _err("retained_store_changed") from exc
    if transition != "unchanged" and not pending:
        raise _err("retained_store_changed")


def observation_consistent(
    name: str, status: str, transition: str | None, live: str, base_unchanged: bool,
) -> bool:
    """Whether a reported status agrees with independent live store facts."""
    if status == "applied":
        return transition == APPLIED_TRANSITION.get(name) and live == "applied"
    if status in {"not_applied", "prepared"}:
        return transition == "unchanged" and live == "not_applied" and base_unchanged
    return True
FENCES = ("undeclared_effect_output", "effect_store_inconsistent")


def effect_fence(home: Any, operations: list[dict[str, Any]]) -> str | None:
    """The first recorded output or store fence in this delivery's history."""
    for row in operations:
        if row["process_ref"] is None:
            continue
        fence = home.read_ref(row["process_ref"]).get("fence")
        if fence is not None:
            if fence not in FENCES:
                raise _err("effect_history_conflict")
            return str(fence)
    return None


def classify_observation(
    *, process_passed: bool, outputs_clean: bool, result: Mapping[str, Any] | None,
) -> tuple[bool, str, str | None]:
    """Return (retain, status, diagnostic) for one stopped adapter observation.

    A validated result from a passed, output-clean process is retained as is,
    including a valid `uncertain` one: it stays inspect-only and is never
    accepted as applied. A malformed or missing result, a failed or unclosed
    process, or an undeclared write keeps only the possible-send reservation.
    """
    if result is None or not process_passed or not outputs_clean:
        return False, "uncertain", None
    return True, str(result["status"]), result["diagnostic"]


def owned_entries(home: Any, store: Path) -> dict[str, list[Any]]:
    """Every entry under H's evidence workspace: kind, mode and exact content.

    The job-owned store is compared separately through the retained Git
    transition check. Links are recorded without following them.
    """
    root = home.workspace
    entries: dict[str, list[Any]] = {}
    for directory, names, files in os.walk(root):
        current = Path(directory)
        if current == store:
            names[:] = []
            continue
        for name in sorted(names) + sorted(files):
            path = current / name
            if path == store:
                continue
            info = path.lstat()
            relative = path.relative_to(root).as_posix()
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISLNK(info.st_mode):
                entries[relative] = ["link", mode, _sha(os.fsencode(os.readlink(path)))]
            elif stat.S_ISDIR(info.st_mode):
                entries[relative] = ["directory", mode, None]
            elif stat.S_ISREG(info.st_mode):
                entries[relative] = ["file", mode, _sha(_read_any(path))]
            else:
                entries[relative] = ["special", mode, None]
        names[:] = [n for n in names if not (current / n).is_symlink()]
    return entries


def undeclared_changes(
    before: Mapping[str, Any], after: Mapping[str, Any], declared: set[str]
) -> list[str]:
    """Paths changed, deleted or added other than exact new declared files."""
    changed = [path for path, facts in before.items() if after.get(path) != facts]
    added = [
        path
        for path, facts in after.items()
        if path not in before and not (path in declared and facts[0] == "file")
    ]
    return sorted(changed + added)


def _observe_store(rgit, home, cid, invocation, store, plan, ref) -> str:
    work = _delivery_dir(home, cid) / ("verify-" + str(invocation["invocation_id"]))
    work.mkdir(mode=0o700)
    try:
        return rgit.observe(
            store, plan, ref, work, deadline=float(invocation["deadline"])
        )
    except (OSError, *REFUSALS):
        return "uncertain"
    finally:
        shutil.rmtree(work, ignore_errors=True)


def operate_delivery(
    execution_home: Path, request: dict[str, Any], invocation: dict[str, Any],
    controls: Path,
) -> dict[str, Any]:
    """`cicd deliver`/`inspect-delivery` candidate dispatch through E's binding."""
    effects.validate_request(request)
    runtime = CandidateRuntime(execution_home, controls)
    if request["candidate_id"] != runtime.candidate_id:
        raise _err("delivery_subject_mismatch")
    outcome = operation(runtime, request["operation"], invocation, supplied=request)
    with runtime.home.state_lock():
        state = runtime.state()
        _, operations = history(runtime, state)
    last = operations[-1] if operations else None
    if (
        last is None
        or last["invocation"]["invocation_id"] != invocation["invocation_id"]
        or last["operation"] != request["operation"]
    ):
        # No reservation for this invocation: never return an older result.
        raise _err(str(outcome["summary"]))
    if last["result_ref"] is not None:
        return runtime.home.read_ref(last["result_ref"])
    process = runtime.home.read_ref(last["process_ref"])
    # The CLI reply for an unaccepted observation carries no evidence; the
    # retained process record keeps the actual technical facts.
    if hg.is_hosted(request["kind"], request["target"]):
        # Hosted results always carry their evidence pair, so this reply is
        # an unretained placeholder that only routes the node to UNCERTAIN.
        return unaccepted_reply(request, process.get("diagnostic"))
    return effects.validate_result(
        {
            "format": effects.RESULT,
            "delivery_id": request["delivery_id"],
            "effect_id": request["effect_id"],
            "request_sha256": vr.digest(request),
            "operation": request["operation"],
            "status": "uncertain",
            "remote_id": None,
            "observed_head": None,
            "artifact_sha256": None,
            "evidence_refs": [],
            "observed_at": _now(),
            "diagnostic": process.get("diagnostic") or "effect_response_unavailable",
        },
        request,
    )


UNACCEPTED = "millrace-plus-cicd-unaccepted-effect-reply/v1"


def unaccepted_reply(request: Mapping[str, Any], diagnostic: str | None) -> dict:
    return {
        "format": UNACCEPTED,
        "delivery_id": request["delivery_id"],
        "effect_id": request["effect_id"],
        "request_sha256": vr.digest(request),
        "operation": request["operation"],
        "status": "uncertain",
        "diagnostic": diagnostic or "effect_response_unavailable",
    }


OUTCOMES = {
    "prepared": "PREPARED",
    "applied": "APPLIED",
    "not_applied": "NOT_APPLIED",
    "pending": "PENDING",
    "refused": "REFUSED",
}


def _cli_effect(runtime: CandidateRuntime, node: str) -> dict[str, Any]:
    """Run an effect node through the public `cicd deliver` invocation binder.

    The CLI runs in this same captured process, so it binds the actual Core
    invocation (PID, argv, cwd and controls) exactly as an operator command
    from this node would. Its own stdout/stderr are kept out of the envelope.
    """
    import contextlib
    import io

    from .cicd_cli import main as cli

    name = node.removesuffix("_effect")
    home = runtime.home
    with home.state_lock():
        state = runtime.state()
        delivery, _ = history(runtime, state)
        request = effects.validate_request(
            home.read_ref(delivery["intent_ref"]) | {"operation": name}, name
        )
        request_ref = home.retain(request)
    script = runtime.controls / "scripts" / "step.py"
    result_file = runtime.execution_home / "project" / "main" / (
        request["effect_id"] + "-" + uuid.uuid4().hex + "." + name + "-reply.json"
    )
    argv = [
        "inspect-delivery" if name == "inspect" else "deliver",
        "--workflow-home", str(home.home),
        "--request", str(home.resolve_ref(request_ref)),
        "--result", str(result_file),
        "--execution-home", str(runtime.execution_home),
        "--node", node,
        "--plane", "main",
        "--script", str(script),
    ]
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli(argv)
    if code != 0:
        try:
            reason = strict_json(err.getvalue().strip().splitlines()[-1].encode())
            reason = reason["code"]
        except (IndexError, ValueError, KeyError, TypeError, *REFUSALS):
            reason = "delivery_cli_failed"
        if node == "inspect_effect" and reason == "remote_check_window_closed":
            return _out("UNCERTAIN", reason)
        raise _err(str(reason))
    reply = _object(_read(result_file))
    if reply.get("format") == UNACCEPTED:
        if reply != unaccepted_reply(request, reply.get("diagnostic")):
            raise _err("effect_result_mismatch")
        return _out("UNCERTAIN", str(reply["diagnostic"]))
    result = effects.validate_result(reply, request)
    status = result["status"]
    return _out(OUTCOMES.get(status, "UNCERTAIN"), result["diagnostic"] or status)


def step(node: str, controls: Path) -> dict[str, Any]:
    """Execute one deterministic delivery node from its pinned controls."""
    workspace = Path.cwd()
    runtime = CandidateRuntime(workspace.parent.parent, controls)
    if workspace != runtime.execution_home / "project" / "main":
        raise _err("invalid_workspace")
    mine = runtime.current(node)
    if node == "reconcile":
        return reconcile(runtime, mine)
    if node == "freeze_delivery":
        try:
            return freeze(runtime, mine)
        except REFUSALS as exc:
            with runtime.home.state_lock():
                return runtime.hold(runtime.state(), exc.code)
    if node == "guard_delivery":
        return guard(runtime, mine)
    if node in {"prepare_effect", "execute_effect", "inspect_effect"}:
        return _cli_effect(runtime, node)
    if node == "hold":
        return hold_node(runtime, mine)
    if node == "wait_effect":
        return wait_node(runtime, mine)
    if node == "settle":
        return settle(runtime, mine)
    raise _err("unknown_delivery_node")


# ---------------------------------------------------------------- peer


def main(argv: list[str] | None = None) -> int:
    """Trusted retained-tree commit adapter: `{request_file} {result_file}`.

    It runs in its own empty private directory. It writes only the declared
    result/evidence files and, for execute, the exact commit object and the
    create-only store ref.
    """
    from .cicd_v2_runtime import V2Home

    try:
        request_path, result_path = map(Path, sys.argv[1:] if argv is None else argv)
        home = V2Home(request_path.parents[2])
        request = effects.validate_request(_object(_read(request_path)))
        operation_name = request["operation"]
        cid = request["candidate_id"]
        if cid is None:
            return 1
        with home.state_lock():
            state = load_state(home, cid)
            if state is None:
                return 1
            reader = _Reader(home, state)
            basis = validate_basis(reader, state)
            refs = state["delivery_refs"]
            last = effects._operation_record(home.read_ref(refs[-1]))
            stem = request["effect_id"] + "-" + last["invocation"]["invocation_id"]
            run_dir = _run_dir(home, cid, last["invocation"]["invocation_id"])
            if (
                request["kind"] != "commit"
                or request["target"] != basis["target"]
                or last["status"] != "reserved"
                or last["operation"] != operation_name
                or home.resolve_ref(last["request_ref"]) != request_path
                or result_path != home.workspace / (stem + ".effect-result.json")
                or result_path.exists()
                or last["invocation"]["pid"] != os.getppid()
                or Path.cwd() != run_dir
            ):
                return 1
            plan = home.read_ref(basis["commit_plan_ref"])
            deadline = float(last["invocation"]["deadline"])
        rgit = _rgit()
        store = Path(basis["target"]["repository_root"])
        ref = basis["target"]["branch"]
        scratch = run_dir.parent / (run_dir.name + ".git-scratch")
        scratch.mkdir(mode=0o700)
        (scratch / "observe").mkdir(mode=0o700)
        (scratch / "execute").mkdir(mode=0o700)
        try:
            status = rgit.observe(
                store, plan, ref, scratch / "observe", deadline=deadline
            )
            if operation_name == "prepare":
                status = "prepared" if status == "not_applied" else "refused"
            elif operation_name == "execute":
                status = (
                    rgit.execute(
                        store, plan, ref, scratch / "execute", deadline=deadline
                    )
                    if status == "not_applied"
                    else "refused"
                )
        except (OSError, ValueError, *REFUSALS):
            status = "refused" if operation_name == "prepare" else "uncertain"
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        observed = plan["commit"] if status == "applied" else None
        evidence = []
        if status in {"applied", "not_applied"}:
            proof = {
                "format": effects.EVIDENCE,
                "effect_id": request["effect_id"],
                "intent_sha256": vr.digest(request | {"operation": "execute"}),
                "target_sha256": vr.digest(request["target"]),
                "status": status,
                "remote_id": observed,
                "observed_head": observed,
            }
            raw = canonical(proof)
            path = result_path.with_suffix(".evidence.json")
            write_exact(path, raw)
            evidence = [cc.make_ref(path.name, raw)]
        result = {
            "format": effects.RESULT,
            "delivery_id": request["delivery_id"],
            "effect_id": request["effect_id"],
            "request_sha256": vr.digest(request),
            "operation": operation_name,
            "status": status,
            "remote_id": observed,
            "observed_head": observed,
            "artifact_sha256": None,
            "evidence_refs": evidence,
            "observed_at": _now(),
            "diagnostic": None
            if status in {"prepared", "applied", "not_applied"}
            else "retained_tree_unproven",
        }
        write_exact(result_path, canonical(effects.validate_result(result, request)))
        return 0
    except (OSError, ValueError, KeyError, IndexError, *REFUSALS):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
