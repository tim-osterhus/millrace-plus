"""Trusted GitHub delivery peer for one admitted retained-tree candidate.

v0.23.3 hosted route: one configured repository, one fixed base ref at ``P``,
one create-only delivery ref, one open same-repository pull request and one
configured read-only check on the exact commit ``C``.

The peer is the only Plus process that reads the admitted credential locator.
It mints a repository-scoped GitHub App installation token in memory, passes
it to Git only through its own askpass entry point and never prints, records or
persists it. Each run records one hosted observation; the pure classifiers
below derive the effect status from that observation, and Plus re-derives it
when loading history, so a retained observation never becomes attribution.

Transport: ordinary Git over HTTPS with an explicit Git binary, an explicit
read-only ``GIT_DIR`` (the sealed bare store), an allowlisted environment,
the admitted ``core.hooksPath`` and its pinned ``pre-push`` guard. No forced
update or lease flag is ever used. REST calls use a no-proxy, no-redirect
opener. Tests replace ``TRANSPORT`` with a fake; nothing else is injectable.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import cicd_v2_records as vr

HOSTED = "millrace-plus-cicd-hosted-delivery/v1"
LOCATOR = "millrace-plus-cicd-hosted-credential-locator/v1"
WAIT_POLICY = "millrace-plus-cicd-effect-wait-policy/v1"
OBSERVATION = "millrace-plus-cicd-hosted-observation/v1"
OBSERVE_REQUEST = "millrace-plus-cicd-hosted-observe-request/v1"
GUARD = "millrace-plus-cicd-hosted-guard-receipt/v1"
KINDS = ("push", "pull_request", "remote_checks")
# The admitted actor permissions: Contents and Pull requests write, Checks and
# Actions read. Workflows is not required because the first profile refuses
# any candidate delta under .github/workflows.
PERMISSIONS = {
    "actions": "read",
    "checks": "read",
    "contents": "write",
    "metadata": "read",
    "pull_requests": "write",
}
PROTECTED = ("deletion", "update")
# Results that end the effect without another write (hold, no retry).
DISPLACEMENTS = {
    "push_ref_displaced",
    "push_receiver_rejected",
}
# Exact desired state observed after a possible write, attribution unknown:
# only administrative closure may end the graph; the write stays unresolved.
CLOSABLE = {
    "push_observed_unattributed",
    "push_up_to_date_unattributed",
    "pull_request_observed_unattributed",
}
CHECK_FAILURES = (
    "remote_check_failed",
    "remote_check_stale",
    "remote_check_ambiguous",
    "remote_check_unavailable",
    "remote_check_timeout",
)
DIAGNOSTICS = {
    "push": {
        "prepared": {None},
        "refused": {
            "hosted_identity_unproven", "hosted_controls_changed",
            "hosted_controls_unverifiable",
            "push_base_changed", "push_ref_exists", "push_object_unproven",
            "hosted_credential_unavailable", "hosted_unavailable", "hosted_timeout",
            "hosted_git_unproven",
        },
        "applied": {None},
        "not_applied": {"push_ref_displaced", "push_receiver_rejected"},
        "uncertain": {
            "push_response_unavailable", "push_up_to_date_unattributed",
            "push_acknowledged_readback_mismatch", "push_observed_unattributed",
            "push_absent_after_possible_send", "push_ref_displaced",
            "push_object_mismatch", "push_inspection_unavailable",
        },
    },
    "pull_request": {
        "prepared": {None},
        "refused": {
            "hosted_identity_unproven", "hosted_controls_changed",
            "hosted_controls_unverifiable",
            "pull_request_head_changed", "pull_request_exists",
            "pull_request_mismatch", "hosted_credential_unavailable",
            "hosted_unavailable", "hosted_timeout", "hosted_git_unproven",
        },
        "applied": {None, "pull_request_reused"},
        "not_applied": set(),
        "uncertain": {
            "pull_request_response_unavailable", "pull_request_response_conflict",
            "pull_request_mismatch", "pull_request_ambiguous",
            "pull_request_absent_after_possible_send",
            "pull_request_observed_unattributed",
            "pull_request_inspection_unavailable",
        },
    },
    "remote_checks": {
        "prepared": {None},
        "refused": {
            "hosted_identity_unproven", "hosted_controls_changed",
            "hosted_controls_unverifiable",
            "remote_check_stale", "hosted_credential_unavailable",
            "hosted_unavailable", "hosted_timeout", "hosted_git_unproven",
        },
        "applied": {None},
        "not_applied": set(),
        "pending": {"remote_check_missing", "remote_check_running"},
        "uncertain": set(CHECK_FAILURES),
    },
}
_FULL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_PR_REMOTE = re.compile(r"pull_request:[1-9][0-9]*")
_LIMIT = 8_000_000


class HostedError(Exception):
    """A stable hosted observation code (never carries secret material)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _err(code: str) -> vr.CicdV2Error:
    return vr.CicdV2Error(code)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _short(ref: str) -> str:
    return ref.removeprefix("refs/heads/")


def actor_login(slug: str) -> str:
    return slug + "[bot]"


def marker(candidate_id: str) -> str:
    """The stable delivery marker an admitted pull request body must carry."""
    return "<!-- millrace-candidate-delivery " + candidate_id + " -->"


def hook_bytes(python: str) -> bytes:
    """The exact admitted `pre-push` guard bytes for one pinned interpreter."""
    if not os.path.isabs(python) or "'" in python or "\n" in python:
        raise _err("invalid_hosted_git")
    return (
        "#!/bin/sh\nexec '" + python
        + "' -I -B -m millrace_plus.cicd_hosted_github pre-push \"$@\"\n"
    ).encode()


def _askpass_bytes(python: str) -> bytes:
    return (
        "#!/bin/sh\nexec '" + python
        + "' -I -B -m millrace_plus.cicd_hosted_github askpass \"$@\"\n"
    ).encode()


# ---------------------------------------------------------------- admission


def _ref(value: object, code: str) -> str:
    from .cicd_git_push import validate_selector

    validate_selector({"remote": "origin", "branch": value}, code)
    return str(value)


def validate_hosted(admission: Mapping[str, Any]) -> dict[str, Any]:
    """Exact hosted, wait-policy and credential-locator fieldsets for one admission."""
    code = "invalid_hosted_admission"
    cid = admission["candidate_id"]
    hosted = vr._record(
        admission["hosted"],
        (
            "format", "provider", "repository", "base_ref", "controls", "actor",
            "git", "pull_request", "check",
        ),
        HOSTED,
        code,
    )
    if hosted["provider"] != "github":
        raise _err(code)
    repo = vr._fields(
        hosted["repository"], ("full_name", "id", "owner_id", "origin"), code
    )
    full = vr._text(repo["full_name"], code)
    if not _FULL_NAME.fullmatch(full):
        raise _err(code)
    vr._positive(repo["id"], code)
    vr._positive(repo["owner_id"], code)
    if repo["origin"] != "https://github.com/" + full + ".git":
        raise _err(code)
    base = _ref(hosted["base_ref"], code)
    if base == admission["delivery_ref"]:
        raise _err(code)
    validate_controls(
        hosted["controls"], admission["delivery_ref"], base, hosted["actor"]["app_id"]
    )
    actor = vr._fields(
        hosted["actor"], ("app_id", "installation_id", "app_slug", "permissions"), code
    )
    vr._positive(actor["app_id"], code)
    vr._positive(actor["installation_id"], code)
    if not isinstance(actor["app_slug"], str) or not _SLUG.fullmatch(
        actor["app_slug"]
    ):
        raise _err(code)
    if actor["permissions"] != PERMISSIONS:
        raise _err("hosted_actor_permissions_unadmitted")
    git = vr._fields(
        hosted["git"],
        ("path", "sha256", "version", "python", "hooks_path", "pre_push_sha256"),
        code,
    )
    vr._absolute(git["path"], code)
    vr._sha(git["sha256"], code)
    vr._text(git["version"], code)
    vr._absolute(git["python"], code)
    vr._absolute(git["hooks_path"], code)
    if git["pre_push_sha256"] != _sha(hook_bytes(git["python"])):
        raise _err("hosted_guard_unadmitted")
    pull = vr._fields(hosted["pull_request"], ("title", "body", "reuse_open"), code)
    title = vr._text(pull["title"], code)
    body = vr._text(pull["body"], code)
    if "\n" in title or body.count(marker(cid)) != 1:
        raise _err(code)
    vr._bool(pull["reuse_open"], code)
    check = vr._fields(
        hosted["check"],
        (
            "check_id", "name", "app_id", "app_slug", "workflow_id", "workflow_name",
            "workflow_path", "workflow_sha256", "event", "marker",
        ),
        code,
    )
    vr._text(check["check_id"], code)
    vr._text(check["name"], code)
    vr._positive(check["app_id"], code)
    vr._positive(check["workflow_id"], code)
    vr._text(check["workflow_name"], code)
    vr._text(check["app_slug"], code)
    path = vr._relative(check["workflow_path"], code)
    if not path.startswith(".github/workflows/"):
        raise _err(code)
    vr._sha(check["workflow_sha256"], code)
    if check["event"] != "push" or check["marker"] != "verified_checkout=":
        raise _err(code)
    validate_wait_policy(admission["wait_policy"])
    locator = validate_locator(admission["credential_locator"])
    if (locator["app_id"], locator["installation_id"]) != (
        actor["app_id"], actor["installation_id"],
    ):
        raise _err("hosted_credential_mismatch")
    return hosted


RULESET_FIELDS = (
    "id", "target", "enforcement", "conditions", "rules", "bypass_actors",
    "updated_at",
)


def _instant(value: object, code: str) -> float:
    if not isinstance(value, str):
        raise _err(code)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise _err(code) from exc
    if parsed.utcoffset() is None:
        raise _err(code)
    return parsed.timestamp()


def _applies(ruleset: Mapping[str, Any], ref: str) -> bool:
    names = ruleset["conditions"]["ref_name"]
    return (
        ruleset["target"] == "branch"
        and ("~ALL" in names["include"] or ref in names["include"])
        and ref not in names["exclude"] and "~ALL" not in names["exclude"]
    )


def _writers(rulesets: list, ref: str, kind: str) -> set | None:
    """Actors that may perform `kind` on `ref`: each applicable ruleset with
    that rule restricts it to its bypass list; None means unrestricted."""
    grants = [
        {actor["actor_id"] for actor in ruleset["bypass_actors"]}
        for ruleset in rulesets
        if _applies(ruleset, ref)
        and kind in {rule["type"] for rule in ruleset["rules"]}
    ]
    return set.intersection(*grants) if grants else None


def validate_controls(
    value: object, delivery_ref: str, base: str, app_id: int
) -> dict[str, Any]:
    """The operator-verified complete active ruleset capture and its protections.

    `rulesets` are the exact admin detail bytes (bypass actors included) for
    every active ruleset. Init derives the effective rules and requires: no
    update or deletion by anyone on the base or delivery ref, and creation of
    the delivery ref by the admitted App only. The live peer later matches
    each ruleset's `updated_at` (which changes on any settings edit) and any
    visible bypass list; missing evidence is unverifiable, never a match.
    """
    code = "invalid_hosted_admission"
    controls = vr._fields(
        value,
        ("ruleset_ids", "effective_rules", "admin_capture_sha256", "rulesets"),
        code,
    )
    vr._sha(controls["admin_capture_sha256"], code)
    ids = vr._list(controls["ruleset_ids"], code, nonempty=True)
    if any(type(item) is not int or item < 1 for item in ids) or ids != sorted(
        set(ids)
    ):
        raise _err(code)
    rulesets = vr._list(controls["rulesets"], code, nonempty=True)
    for ruleset in rulesets:
        vr._fields(ruleset, RULESET_FIELDS, code)
        names = vr._fields(
            vr._fields(ruleset["conditions"], ("ref_name",), code)["ref_name"],
            ("include", "exclude"), code,
        )
        for key in ("include", "exclude"):
            if not all(isinstance(item, str) for item in vr._list(names[key], code)):
                raise _err(code)
        if (
            ruleset["enforcement"] != "active"
            or ruleset["target"] not in ("branch", "tag")
            or not all(
                isinstance(rule, dict) and isinstance(rule.get("type"), str)
                for rule in vr._list(ruleset["rules"], code, nonempty=True)
            )
        ):
            raise _err(code)
        for actor in vr._list(ruleset["bypass_actors"], code):
            vr._fields(actor, ("actor_id", "actor_type", "bypass_mode"), code)
        _instant(ruleset["updated_at"], code)
    if [ruleset["id"] for ruleset in rulesets] != ids:
        raise _err(code)
    rules = vr._fields(controls["effective_rules"], (delivery_ref, base), code)
    for ref in (delivery_ref, base):
        derived = sorted(
            [ruleset["id"], rule["type"]]
            for ruleset in rulesets if _applies(ruleset, ref)
            for rule in ruleset["rules"]
        )
        if rules[ref] != derived:
            raise _err(code)
        for ruleset in rulesets:
            if _applies(ruleset, ref) and any(
                actor["actor_type"] != "Integration"
                or actor["bypass_mode"] != "always"
                for actor in ruleset["bypass_actors"]
            ):
                raise _err("hosted_controls_unprotected")
        # The delivery head and the base must stay fixed once they exist.
        if any(_writers(rulesets, ref, kind) != set() for kind in PROTECTED):
            raise _err("hosted_controls_unprotected")
    if _writers(rulesets, delivery_ref, "creation") != {app_id}:
        raise _err("hosted_controls_unprotected")
    return controls


def validate_wait_policy(value: object) -> dict[str, Any]:
    code = "invalid_wait_policy"
    policy = vr._record(
        value,
        (
            "format", "cadence_seconds", "control_interval_seconds",
            "observation_window_seconds", "bookkeeping_seconds", "provenance",
        ),
        WAIT_POLICY,
        code,
    )
    for key in (
        "cadence_seconds", "control_interval_seconds", "observation_window_seconds",
        "bookkeeping_seconds",
    ):
        vr._positive(policy[key], code)
    if (
        policy["control_interval_seconds"] > policy["cadence_seconds"]
        or policy["observation_window_seconds"] < policy["cadence_seconds"]
    ):
        raise _err(code)
    vr._text(policy["provenance"], code)
    return policy


def validate_locator(value: object) -> dict[str, Any]:
    """Nonsecret locator facts only; the key bytes are read solely by openssl."""
    code = "invalid_credential_locator"
    locator = vr._record(
        value,
        (
            "format", "kind", "app_id", "installation_id", "private_key_path",
            "openssl",
        ),
        LOCATOR,
        code,
    )
    if locator["kind"] != "github_app_installation":
        raise _err(code)
    vr._positive(locator["app_id"], code)
    vr._positive(locator["installation_id"], code)
    vr._absolute(locator["private_key_path"], code)
    tool = vr._fields(locator["openssl"], ("path", "sha256"), code)
    vr._absolute(tool["path"], code)
    vr._sha(tool["sha256"], code)
    return locator


def check_locator_scope(locator: Mapping[str, Any], roots: list[Path]) -> None:
    """The key stays outside every owned home, workarea and execution root."""
    key = Path(locator["private_key_path"])
    if any(key == root or key.is_relative_to(root) for root in roots):
        raise _err("credential_locator_overlap")


def wait_deadline_seconds(policy: Mapping[str, Any]) -> int:
    """The wait node deadline: one cadence slice plus bookkeeping."""
    return int(policy["cadence_seconds"]) + int(policy["bookkeeping_seconds"])


def pull_request_target(
    hosted: Mapping[str, Any], delivery_ref: str, plan: Mapping[str, Any],
    mode: str, number: int | None,
) -> dict[str, Any]:
    pull = hosted["pull_request"]
    return {
        "repository": hosted["repository"]["full_name"],
        "base_ref": hosted["base_ref"],
        "base_sha": plan["parent"],
        "head_ref": delivery_ref,
        "head_sha": plan["commit"],
        "title_sha256": _sha(pull["title"].encode()),
        "body_sha256": _sha(pull["body"].encode()),
        "mode": mode,
        "reuse_number": number,
    }


def validate_target(value: object, kind: str) -> dict[str, Any]:
    """CI-v2 hosted target fieldsets (scoped §7.5 amendment)."""
    code = "invalid_effect_target"
    if kind == "push":
        obj = vr._fields(
            value, ("repository", "branch", "head_sha", "expected_remote_head"), code
        )
        if not _FULL_NAME.fullmatch(vr._text(obj["repository"], code)):
            raise _err(code)
        _ref(obj["branch"], code)
        vr._revision(obj["head_sha"], code)
        # Create-only: null asserts absence and maps to the zero old OID.
        if obj["expected_remote_head"] is not None:
            raise _err(code)
        return obj
    if kind == "pull_request":
        obj = vr._fields(
            value,
            (
                "repository", "base_ref", "base_sha", "head_ref", "head_sha",
                "title_sha256", "body_sha256", "mode", "reuse_number",
            ),
            code,
        )
        if not _FULL_NAME.fullmatch(vr._text(obj["repository"], code)):
            raise _err(code)
        _ref(obj["base_ref"], code)
        _ref(obj["head_ref"], code)
        if obj["base_ref"] == obj["head_ref"]:
            raise _err(code)
        base, head = vr._revision(obj["base_sha"], code), vr._revision(
            obj["head_sha"], code
        )
        if len(base) != len(head) or base == head:
            raise _err(code)
        vr._sha(obj["title_sha256"], code)
        vr._sha(obj["body_sha256"], code)
        vr._enum(obj["mode"], ("create", "reuse"), code)
        if (obj["mode"] == "reuse") != (obj["reuse_number"] is not None):
            raise _err(code)
        if obj["reuse_number"] is not None:
            vr._positive(obj["reuse_number"], code)
        return obj
    if kind == "remote_checks":
        obj = vr._fields(value, ("repository", "head_sha", "check_ids"), code)
        if not _FULL_NAME.fullmatch(vr._text(obj["repository"], code)):
            raise _err(code)
        vr._revision(obj["head_sha"], code)
        ids = vr._list(obj["check_ids"], code, nonempty=True)
        if len(ids) != 1:
            raise _err("unsupported_until_full_ci_d1")
        vr._text(ids[0], code)
        return obj
    raise _err("unsupported_until_full_ci_d1")


def is_hosted(kind: str, target: object) -> bool:
    if kind in ("pull_request", "remote_checks"):
        return True
    return kind == "push" and isinstance(target, dict) and "repository" in target


def validate_result_fields(
    result: Mapping[str, Any], request: Mapping[str, Any]
) -> None:
    code = "invalid_hosted_result"
    kind, status, diag = request["kind"], result["status"], result["diagnostic"]
    target = request["target"]
    allowed = DIAGNOSTICS[kind].get(status)
    if allowed is None or diag not in allowed or result["artifact_sha256"] is not None:
        raise _err(code)
    if len(result["evidence_refs"]) != 2:
        raise _err("effect_evidence_missing")
    if status == "applied":
        if result["observed_head"] != target["head_sha"]:
            raise _err(code)
        remote = result["remote_id"]
        if kind == "push" and remote != target["branch"]:
            raise _err(code)
        if kind == "pull_request" and (
            not isinstance(remote, str) or not _PR_REMOTE.fullmatch(remote)
            or (diag == "pull_request_reused") != (target["mode"] == "reuse")
        ):
            raise _err(code)
        if kind == "remote_checks" and (
            not isinstance(remote, str) or not remote.isdigit()
        ):
            raise _err(code)
    elif result["remote_id"] is not None or result["observed_head"] is not None:
        raise _err(code)


# ---------------------------------------------------------------- classifiers


def _pr_exact(pr: Mapping[str, Any] | None, x: Mapping[str, Any]) -> bool:
    return (
        isinstance(pr, dict)
        and pr.get("state") == "open"
        and pr.get("merged_at") is None
        and type(pr.get("id")) is int and pr["id"] > 0
        and type(pr.get("number")) is int and pr["number"] > 0
        and pr.get("html_url") == (
            "https://github.com/" + x["repository"]["full_name"]
            + "/pull/" + str(pr["number"])
        )
        and pr.get("base_sha") == x["base_sha"]
        and pr.get("base_ref") == _short(x["base_ref"])
        and pr.get("base_repo_id") == x["repository"]["id"]
        and pr.get("head_ref") == _short(x["branch"])
        and pr.get("head_repo_id") == x["repository"]["id"]
        and pr.get("head_sha") == x["head_sha"]
    )


def _pr_attributed(pr: Mapping[str, Any], x: Mapping[str, Any]) -> bool:
    created = pr.get("created_at")
    return (
        _pr_exact(pr, x)
        and pr.get("title_sha256") == x["title_sha256"]
        and pr.get("body_sha256") == x["body_sha256"]
        and pr.get("author_login") == x["actor_login"]
        and isinstance(created, str)
        and _seconds(created) >= _seconds(x["not_before"])
    )


def _seconds(value: str) -> int:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return int(parsed.timestamp())


def _identity_ok(o: Mapping[str, Any], x: Mapping[str, Any]) -> str | None:
    """The common pre-send refusal from identity, controls and Git checks."""
    for error in o["errors"]:
        if error in {
            "hosted_credential_unavailable", "hosted_timeout", "hosted_unavailable",
            "hosted_git_unproven",
        }:
            return error
    if o["repository"] != x["repository"]:
        return "hosted_identity_unproven"
    if o["controls"] == "unverifiable":
        return "hosted_controls_unverifiable"
    if o["controls"] != "matched":
        return "hosted_controls_changed"
    return None


def _object_exact(item: object, x: Mapping[str, Any]) -> bool:
    """Hosted C read back into a fresh empty store: bytes, tree, sole parent P,
    the pinned workflow and an unchanged workflow directory against P."""
    return item == {
        "commit": x["head_sha"],
        "commit_bytes_sha256": x["commit_bytes_sha256"],
        "tree": x["tree"],
        "parents": [x["base_sha"]],
        "workflow_sha256": x["workflow_sha256"],
        "workflows_unchanged": True,
        "received_from_host": True,
    }


def _bound_guard(
    o: Mapping[str, Any], x: Mapping[str, Any]
) -> str | None:
    """The guard receipt's disposition, only when it binds this exact intent.

    The typed remote is always the admitted origin. Without URL rewriting Git
    passes it twice; the offline fake rewrites only to a local `file://`
    origin, which the qualified protocol allowlist can never reach.
    """
    guard = o.get("guard")
    origin = x["origin"]
    remote = guard.get("remote") if isinstance(guard, dict) else None
    if (
        not isinstance(guard, dict)
        or guard.get("format") != GUARD
        or guard.get("effect_id") != o["effect_id"]
        or guard.get("execute_sha256") != o["intent_sha256"]
        or not isinstance(remote, list) or len(remote) != 2
        or remote[0] != origin
        or not (remote[1] == origin or str(remote[1]).startswith("file:///"))
        or guard.get("origin") != origin
    ):
        return None
    rows = guard.get("updates")
    if not isinstance(rows, list) or len(rows) != 1:
        return None
    row = rows[0]
    if not isinstance(row, list) or len(row) != 4:
        return None
    c, branch = x["head_sha"], x["branch"]
    if (
        row[:3] != [c, c, branch]
        or not isinstance(row[3], str) or not _OID.fullmatch(row[3])
        or len(row[3]) != len(c)
        or [guard.get("new"), guard.get("ref"), guard.get("advertised_old")] != row[1:]
    ):
        return None
    disposition = "allow" if row[3] == x["zero"] else "refuse"
    return disposition if guard.get("disposition") == disposition else None


def push_args(x: Mapping[str, Any]) -> list[str]:
    """The exact saved non-force push command after the pinned Git options."""
    return [
        "push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no",
        "--signed=false", x["origin"], x["head_sha"] + ":" + x["branch"],
    ]


def classify_push(op: str, o: Mapping[str, Any], x: Mapping[str, Any]) -> tuple:
    """(status, diagnostic, remote_id, observed_head) for one push observation."""
    c = x["head_sha"]
    applied = ("applied", None, x["branch"], c)
    if op in ("prepare", "observe") or (op == "execute" and o.get("push") is None):
        refusal = _identity_ok(o, x)
        before = o.get("refs_before")
        if refusal is None and not isinstance(before, dict):
            refusal = "hosted_unavailable"
        if refusal is None and before.get("base") != x["base_sha"]:
            refusal = "push_base_changed"
        if refusal is None and before.get("branch") is not None:
            refusal = "push_ref_exists"
        if refusal is None and o.get("store") != {
            "commit_bytes_sha256": x["commit_bytes_sha256"],
            "workflow_sha256": x["workflow_sha256"],
        }:
            refusal = "push_object_unproven"
        if refusal is not None:
            return ("refused", refusal, None, None)
        if op == "execute":
            # Every pre-send check passed but no push was attempted.
            return ("refused", "hosted_unavailable", None, None)
        return ("prepared", None, None, None)
    after = o.get("refs_after")
    tip = after.get("branch", "unavailable") if isinstance(after, dict) else (
        "unavailable"
    )
    fixed_base = isinstance(after, dict) and after.get("base") == x["base_sha"]
    exact = fixed_base and tip == c and _object_exact(o.get("hosted_object"), x)
    if op == "execute":
        push = o["push"]
        # The receipt binds only together with the exact saved push command.
        guard = _bound_guard(o, x) if push.get("args") == push_args(x) else None
        rows = push.get("rows", [])
        if not isinstance(rows, list) or not all(
            isinstance(row, list) and len(row) == 3 for row in rows
        ):
            rows = [["?", "", ""]]
        refspec = c + ":" + x["branch"]
        if guard != "allow":
            if exact:
                return ("uncertain", "push_observed_unattributed", None, None)
            if (
                guard == "refuse" and push.get("exit_code") not in (0, None)
                and not any(row[0] != "!" for row in rows)
            ):
                return ("not_applied", "push_ref_displaced", None, None)
            return ("uncertain", "push_response_unavailable", None, None)
        if (
            push.get("exit_code") == 0
            and rows == [["*", refspec, "[new branch]"]]
        ):
            if exact:
                return applied
            return ("uncertain", "push_acknowledged_readback_mismatch", None, None)
        if len(rows) == 1 and rows[0][:2] == ["=", refspec] and exact:
            # Up to date is no creation acknowledgment: an exact hosted C at
            # the ref (fixed base, bytes, tree, parent) is observation only.
            return ("uncertain", "push_up_to_date_unattributed", None, None)
        if (
            len(rows) == 1 and rows[0][:2] == ["!", refspec]
            and len(rows[0]) == 3 and rows[0][2].startswith("[remote rejected]")
            and push.get("exit_code") not in (0, None)
        ):
            if exact:
                return ("uncertain", "push_observed_unattributed", None, None)
            if tip in (c, "unavailable"):
                return ("uncertain", "push_response_unavailable", None, None)
            return ("not_applied", "push_receiver_rejected", None, None)
        return ("uncertain", "push_response_unavailable", None, None)
    # inspect: independent readback after a possible send.
    if _identity_ok(o, x) is not None or tip == "unavailable" or not fixed_base:
        return ("uncertain", "push_inspection_unavailable", None, None)
    if tip is None:
        return ("uncertain", "push_absent_after_possible_send", None, None)
    if tip != c:
        return ("uncertain", "push_ref_displaced", None, None)
    if not exact:
        return ("uncertain", "push_object_mismatch", None, None)
    # A matching activity event can corroborate the ref, but cannot identify this send.
    return ("uncertain", "push_observed_unattributed", None, None)


def pull_request_plan(
    o: Mapping[str, Any], x: Mapping[str, Any], reuse_open: bool
) -> tuple[str, int | None, str | None]:
    """Freeze-time create/reuse choice from an exact all-state head lookup."""
    status, diag, _, _ = classify_pull_request(
        "observe", o, x | {"mode": "create", "reuse_number": None}
    )
    listing = o.get("listing_before")
    if status == "prepared":
        return "create", None, None
    if (
        diag == "pull_request_exists" and isinstance(listing, list)
        and len(listing) == 1 and _pr_exact(listing[0], x)
        # An independent fresh GET of the same PR must agree with the row.
        and o.get("readback") == listing[0]
    ):
        if reuse_open:
            return "reuse", int(listing[0]["number"]), None
        return "hold", None, "pull_request_reuse_unauthorized"
    return "hold", None, diag


def classify_pull_request(
    op: str, o: Mapping[str, Any], x: Mapping[str, Any]
) -> tuple:
    reuse = x["mode"] == "reuse"
    if op in ("prepare", "observe") or (op == "execute" and o.get("create") is None
                                        and not reuse):
        refusal = _identity_ok(o, x)
        before = o.get("refs_before")
        if refusal is None and not isinstance(before, dict):
            refusal = "hosted_unavailable"
        if refusal is None and (
            before.get("branch") != x["head_sha"] or before.get("base") != x["base_sha"]
        ):
            refusal = "pull_request_head_changed"
        listing = o.get("listing_before")
        if refusal is None and not isinstance(listing, list):
            refusal = "hosted_unavailable"
        if refusal is None:
            if reuse:
                if (
                    listing != [o.get("readback")]
                    or not _pr_exact(o.get("readback"), x)
                    or o["readback"].get("number") != x["reuse_number"]
                ):
                    refusal = "pull_request_mismatch"
            elif listing:
                refusal = "pull_request_exists"
        if refusal is not None:
            return ("refused", refusal, None, None)
        if op == "execute":
            return ("refused", "hosted_unavailable", None, None)
        return ("prepared", None, None, None)
    after = o.get("listing_after")
    before = o.get("refs_before")
    fixed = isinstance(before, dict) and (before.get("branch"), before.get("base")) == (
        x["head_sha"], x["base_sha"]
    )
    if reuse:
        readback = o.get("readback")
        if (
            _identity_ok(o, x) is None
            and fixed
            and _pr_exact(readback, x)
            and readback.get("number") == x["reuse_number"]
            and after == [readback]
        ):
            return ("applied", "pull_request_reused",
                    "pull_request:" + str(readback["id"]), x["head_sha"])
        return ("uncertain", "pull_request_mismatch", None, None)
    if op == "execute":
        create = o["create"]
        response = create.get("response")
        readback = o.get("readback")
        if create.get("status") == 201 and isinstance(response, dict):
            if (
                fixed
                and isinstance(readback, dict)
                and _pr_attributed(response, x)
                and readback.get("number") == response.get("number")
                and readback.get("id") == response.get("id")
                and _pr_attributed(readback, x)
                and after == [readback]
            ):
                return ("applied", None, "pull_request:" + str(readback["id"]),
                        x["head_sha"])
            return ("uncertain", "pull_request_mismatch", None, None)
        if create.get("status") == 422:
            return ("uncertain", "pull_request_response_conflict", None, None)
        return ("uncertain", "pull_request_response_unavailable", None, None)
    if _identity_ok(o, x) is not None or not isinstance(after, list):
        return ("uncertain", "pull_request_inspection_unavailable", None, None)
    if not after:
        return ("uncertain", "pull_request_absent_after_possible_send", None, None)
    if len(after) > 1:
        return ("uncertain", "pull_request_ambiguous", None, None)
    pr = after[0]
    if not _pr_exact(pr, x) or not fixed:
        return ("uncertain", "pull_request_mismatch", None, None)
    if o.get("readback") != pr:
        return ("uncertain", "pull_request_inspection_unavailable", None, None)
    # Any actor with the admitted credentials could have sent matching create content.
    return ("uncertain", "pull_request_observed_unattributed", None, None)


def classify_checks(op: str, o: Mapping[str, Any], x: Mapping[str, Any]) -> tuple:
    c = x["head_sha"]
    check = x["check"]
    refs = o.get("refs")
    pr = o.get("readback")
    fixed = (
        isinstance(refs, dict)
        and refs.get("branch") == c
        and refs.get("base") == x["base_sha"]
        and _pr_exact(pr, x)
        and pr.get("number") == x["pull_request"]["number"]
        and pr.get("id") == x["pull_request"]["id"]
        and o.get("workflow_sha256") == check["workflow_sha256"]
    )
    if op in ("prepare", "observe"):
        refusal = _identity_ok(o, x)
        if refusal is None and not fixed:
            refusal = "remote_check_stale"
        if refusal is not None:
            return ("refused", refusal, None, None)
        return ("prepared", None, None, None)
    if "hosted_timeout" in o["errors"]:
        return ("uncertain", "remote_check_timeout", None, None)
    if _identity_ok(o, x) is not None:
        return ("uncertain", "remote_check_unavailable", None, None)
    if not fixed:
        return ("uncertain", "remote_check_stale", None, None)
    runs = o.get("check_runs")
    if not isinstance(runs, list):
        return ("uncertain", "remote_check_unavailable", None, None)
    named = [row for row in runs if row.get("name") == check["name"]]
    trusted = [
        row for row in named
        if row.get("app_id") == check["app_id"]
        and row.get("app_slug") == check["app_slug"]
    ]
    if len(named) != len(trusted) or len(trusted) > 1:
        return ("uncertain", "remote_check_ambiguous", None, None)
    if not trusted:
        return ("pending", "remote_check_missing", None, None)
    run = trusted[0]
    if run.get("head_sha") != c:
        return ("uncertain", "remote_check_stale", None, None)
    if run.get("status") != "completed":
        return ("pending", "remote_check_running", None, None)
    if run.get("conclusion") != "success":
        return ("uncertain", "remote_check_failed", None, None)
    proof = o.get("actions")
    if not isinstance(proof, dict) or not _checkout_proven(proof, run, x):
        return ("uncertain", "remote_check_ambiguous", None, None)
    return ("applied", None, str(run["id"]), c)


def _checkout_proven(
    proof: Mapping[str, Any], run: Mapping[str, Any], x: Mapping[str, Any]
) -> bool:
    check, c = x["check"], x["head_sha"]
    actions, jobs, log = proof.get("run"), proof.get("jobs"), proof.get("log")
    if not isinstance(actions, dict) or not isinstance(jobs, list) or not isinstance(
        log, dict
    ):
        return False
    if any(
        type(run.get(key)) is not int or run[key] < 1
        for key in ("id", "run_id", "job_id", "check_suite_id")
    ):
        return False
    attempt = actions.get("run_attempt")
    matched = [
        job for job in jobs if isinstance(job, dict) and job.get("id") == run["job_id"]
    ]
    if type(attempt) is not int or attempt < 1 or len(matched) != 1:
        return False
    job = matched[0]
    path = check["workflow_path"]
    return (
        actions.get("id") == run.get("run_id")
        and actions.get("head_sha") == c
        and actions.get("event") == check["event"]
        and actions.get("workflow_id") == check["workflow_id"]
        and actions.get("path") in (path, path + "@" + x["branch"])
        and actions.get("head_branch") == _short(x["branch"])
        and actions.get("repository_id") == x["repository"]["id"]
        and actions.get("head_repository_id") == x["repository"]["id"]
        and actions.get("check_suite_id") == run.get("check_suite_id")
        and actions.get("status") == "completed"
        and actions.get("conclusion") == "success"
        and job.get("run_attempt") == attempt
        and job.get("run_id") == run.get("run_id")
        and job.get("head_sha") == c
        and job.get("name") == check["name"]
        and job.get("check_run_id") == run.get("id")
        and job.get("status") == "completed"
        and job.get("conclusion") == "success"
        and log.get("markers") == [c]
        and isinstance(log.get("sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", log["sha256"]) is not None
    )


def classify(kind: str, op: str, o: Mapping[str, Any], x: Mapping[str, Any]) -> tuple:
    if kind == "push":
        return classify_push(op, o, x)
    if kind == "pull_request":
        return classify_pull_request(op, o, x)
    return classify_checks(op, o, x)


# ---------------------------------------------------------------- expected facts


def expected(home: Any, request: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic expected facts for one hosted request from H's records."""
    from . import cicd_candidate_delivery as cd

    basis = cd.validate_hosted_basis_record(home.read_ref(request["evidence_refs"][0]))
    return expected_for(home, basis, request["target"])


def expected_for(
    home: Any, basis: Mapping[str, Any], target: Mapping[str, Any]
) -> dict[str, Any]:
    admission = home.read_ref(basis["admission_ref"])
    commit_basis = home.read_ref(basis["commit_basis_ref"])
    plan = home.read_ref(commit_basis["commit_plan_ref"])
    hosted = admission["hosted"]
    repo = hosted["repository"]
    facts = {
        "repository": {
            "id": repo["id"], "full_name": repo["full_name"],
            "owner_id": repo["owner_id"],
        },
        "branch": admission["delivery_ref"],
        "origin": repo["origin"],
        "base_ref": hosted["base_ref"],
        "base_sha": plan["parent"],
        "head_sha": plan["commit"],
        "zero": "0" * len(plan["commit"]),
        "commit_bytes_sha256": plan["commit_bytes_sha256"],
        "tree": plan["tree"],
        "workflow_sha256": hosted["check"]["workflow_sha256"],
        "actor_login": actor_login(hosted["actor"]["app_slug"]),
        "not_before": basis["observed_at"] or "1970-01-01T00:00:00+00:00",
        "title_sha256": _sha(hosted["pull_request"]["title"].encode()),
        "body_sha256": _sha(hosted["pull_request"]["body"].encode()),
        "mode": target.get("mode", "create"),
        "reuse_number": target.get("reuse_number"),
        "pull_request": basis["context"].get("pull_request"),
        "check": hosted["check"],
    }
    return facts


def validate_evidence(
    home: Any, result: Mapping[str, Any], request: Mapping[str, Any], refs: list
) -> None:
    """Re-derive the hosted status from its retained observation."""
    from .cicd_effects import EVIDENCE

    if len(refs) != 2:
        raise _err("invalid_hosted_evidence")
    proof = vr._record(
        home.read_ref(refs[0]),
        (
            "format", "effect_id", "intent_sha256", "target_sha256", "status",
            "remote_id", "observed_head",
        ),
        EVIDENCE,
        "invalid_effect_evidence",
    )
    expect = {
        "effect_id": request["effect_id"],
        "intent_sha256": vr.digest(dict(request) | {"operation": "execute"}),
        "target_sha256": vr.digest(request["target"]),
        "status": result["status"],
        "remote_id": result["remote_id"],
        "observed_head": result["observed_head"],
    }
    if any(proof[key] != value for key, value in expect.items()):
        raise _err("effect_evidence_mismatch")
    observation = validate_observation(home.read_ref(refs[1]))
    if (
        observation["kind"] != request["kind"]
        or observation["operation"] != request["operation"]
        or observation["effect_id"] != request["effect_id"]
        or observation["intent_sha256"] != expect["intent_sha256"]
        or observation["target_sha256"] != expect["target_sha256"]
    ):
        raise _err("invalid_hosted_evidence")
    derived = classify(
        request["kind"], request["operation"], observation, expected(home, request)
    )
    if derived != tuple(
        result[key] for key in ("status", "diagnostic", "remote_id", "observed_head")
    ):
        raise _err("hosted_classification_mismatch")


OBSERVATION_FIELDS = (
    "format", "kind", "operation", "effect_id", "intent_sha256", "target_sha256",
    "actor", "repository", "controls", "refs_before", "store", "guard", "push",
    "refs_after", "hosted_object", "activity", "listing_before", "create",
    "readback", "listing_after", "refs", "workflow_sha256", "check_runs",
    "actions", "errors", "observed_at",
)


def validate_observation(value: object) -> dict[str, Any]:
    obs = vr._record(value, OBSERVATION_FIELDS, OBSERVATION, "invalid_hosted_evidence")
    vr._enum(obs["kind"], KINDS, "invalid_hosted_evidence")
    vr._enum(
        obs["operation"], ("observe", "prepare", "execute", "inspect"),
        "invalid_hosted_evidence",
    )
    if not isinstance(obs["errors"], list) or not all(
        isinstance(item, str) for item in obs["errors"]
    ):
        raise _err("invalid_hosted_evidence")
    vr._time(obs["observed_at"], "invalid_hosted_evidence")
    return obs


def blank_observation(kind: str, operation: str, request: Mapping[str, Any]) -> dict:
    obs = dict.fromkeys(OBSERVATION_FIELDS)
    execute = dict(request) | {"operation": "execute"}
    obs.update(
        format=OBSERVATION,
        kind=kind,
        operation=operation,
        effect_id=request.get("effect_id"),
        intent_sha256=vr.digest(execute) if "effect_id" in request else None,
        target_sha256=vr.digest(request["target"]),
        errors=[],
    )
    return obs


# ---------------------------------------------------------------- transport


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class GitHubTransport:
    """The qualified route: api.github.com and HTTPS Git, no proxy or redirect."""

    api_base = "https://api.github.com"

    def __init__(self) -> None:
        self.http = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()
        )

    def resolved_url(self, origin: str) -> str:
        """The URL Git actually contacts (no rewriting on the qualified route)."""
        return origin

    def protocol_args(self) -> list[str]:
        return ["-c", "protocol.allow=never", "-c", "protocol.https.allow=always"]

    def askpass(self) -> bool:
        return True

    def api(
        self, method: str, path: str, *, token: str | None, deadline: float,
        payload: object | None = None, raw: bool = False,
    ) -> tuple[int, Any]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "millrace-plus-cicd-delivery",
        }
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        body = None if payload is None else json.dumps(payload).encode()
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.api_base + path, data=body, headers=headers, method=method
        )
        timeout = min(18.0, _remaining(deadline))
        try:
            with self.http.open(request, timeout=timeout) as response:
                status, data = response.status, response.read(_LIMIT + 1)
        except urllib.error.HTTPError as error:
            if raw and error.code == 302:
                return 302, self._log(error.headers.get("Location", ""), deadline)
            try:
                data = error.read(_LIMIT + 1)
            except OSError:
                data = b""
            return error.code, _json_or_none(data)
        except TimeoutError as exc:
            raise HostedError("hosted_timeout") from exc
        except (OSError, urllib.error.URLError) as exc:
            if "timed out" in str(exc):
                raise HostedError("hosted_timeout") from exc
            raise HostedError("hosted_unavailable") from exc
        if len(data) > _LIMIT:
            raise HostedError("hosted_unavailable")
        return status, data if raw else _json_or_none(data)

    def _log(self, location: str, deadline: float) -> bytes:
        parsed = urllib.parse.urlsplit(location)
        host = parsed.hostname or ""
        if not (
            parsed.scheme == "https" and parsed.username is None
            and parsed.port is None
            and host.endswith(
                (".actions.githubusercontent.com", ".blob.core.windows.net")
            )
        ):
            raise HostedError("hosted_unavailable")
        try:
            with self.http.open(location, timeout=min(18.0, _remaining(deadline))) as r:
                data = r.read(_LIMIT + 1)
        except TimeoutError as exc:
            raise HostedError("hosted_timeout") from exc
        except OSError as exc:
            raise HostedError("hosted_unavailable") from exc
        if len(data) > _LIMIT:
            raise HostedError("hosted_unavailable")
        return data

    def token(
        self, locator: Mapping[str, Any], hosted: Mapping[str, Any], scratch: Path,
        deadline: float,
    ) -> tuple[str, dict[str, Any]]:
        """Mint one repository-scoped installation token held only in memory."""
        key = Path(locator["private_key_path"])
        tool = Path(locator["openssl"]["path"])
        _owner_only_key(key)
        _pinned_tool(tool, locator["openssl"]["sha256"])
        now = int(time.time())
        claims = json.dumps(
            {"iat": now - 60, "exp": now + 480, "iss": str(locator["app_id"])}
        ).encode()
        message = b"eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9." + _b64(claims)
        code, signature, _ = _command(
            [str(tool), "dgst", "-sha256", "-sign", str(key)], scratch,
            {"PATH": os.defpath, "LC_ALL": "C", "HOME": str(scratch)}, deadline,
            data=message,
        )
        if code != 0 or not signature:
            raise HostedError("hosted_credential_unavailable")
        assertion = (message + b"." + _b64(signature)).decode("ascii")
        actor = hosted["actor"]
        repo = hosted["repository"]
        status, app = self.api("GET", "/app", token=assertion, deadline=deadline)
        if status != 200 or not isinstance(app, dict) or app.get("id") != actor[
            "app_id"
        ] or app.get("slug") != actor["app_slug"]:
            raise HostedError("hosted_credential_unavailable")
        status, install = self.api(
            "GET", "/app/installations/" + str(actor["installation_id"]),
            token=assertion, deadline=deadline,
        )
        if (
            status != 200 or not isinstance(install, dict)
            or install.get("app_id") != actor["app_id"]
            or install.get("repository_selection") != "selected"
            or install.get("suspended_at") is not None
            or install.get("permissions") != PERMISSIONS
        ):
            raise HostedError("hosted_credential_unavailable")
        status, issued = self.api(
            "POST",
            "/app/installations/" + str(actor["installation_id"]) + "/access_tokens",
            token=assertion, deadline=deadline,
            payload={"repository_ids": [repo["id"]], "permissions": PERMISSIONS},
        )
        token = issued.get("token") if isinstance(issued, dict) else None
        if (
            status != 201 or not isinstance(token, str)
            or not re.fullmatch(r"[\x21-\x7e]{32,512}", token)
            or issued.get("permissions") != PERMISSIONS
            or issued.get("repository_selection") != "selected"
        ):
            raise HostedError("hosted_credential_unavailable")
        status, scope = self.api(
            "GET", "/installation/repositories?per_page=2", token=token,
            deadline=deadline,
        )
        rows = scope.get("repositories") if isinstance(scope, dict) else None
        if (
            status != 200 or scope.get("total_count") != 1 or not isinstance(rows, list)
            or len(rows) != 1 or rows[0].get("id") != repo["id"]
        ):
            raise HostedError("hosted_credential_unavailable")
        facts = {
            "app_id": actor["app_id"],
            "installation_id": actor["installation_id"],
            "app_slug": actor["app_slug"],
            "permissions": dict(PERMISSIONS),
            "repository_ids": [repo["id"]],
        }
        return token, facts


TRANSPORT: Any = GitHubTransport()


def _canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _json_or_none(data: bytes) -> Any:
    try:
        return json.loads(data) if data else None
    except ValueError:
        return None


def _b64(raw: bytes) -> bytes:
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def _remaining(deadline: float) -> float:
    remaining = deadline - time.time()
    if remaining <= 0:
        raise HostedError("hosted_timeout")
    return remaining


def _owner_only_key(key: Path) -> None:
    try:
        info = key.lstat()
    except OSError as exc:
        raise HostedError("hosted_credential_unavailable") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
        or info.st_nlink != 1
        or key.resolve() != key
    ):
        raise HostedError("hosted_credential_unavailable")


def _pinned_tool(path: Path, digest: str) -> None:
    try:
        info = path.lstat()
        raw = path.read_bytes() if stat.S_ISREG(info.st_mode) else b""
    except OSError as exc:
        raise HostedError("hosted_git_unproven") from exc
    if not stat.S_ISREG(info.st_mode) or _sha(raw) != digest or not os.access(
        path, os.X_OK
    ):
        raise HostedError("hosted_git_unproven")


def _command(
    argv: list[str], cwd: Path, env: Mapping[str, str], deadline: float,
    data: bytes | None = None,
) -> tuple[int | None, bytes, bytes]:
    """One child in the peer's own inherited process group.

    Git, its transport helpers and openssl stay inside the group that Core's
    owned-process runner supervises, so its closure proof covers them. A
    timeout kills the direct child and returns a lost status (`None`) without
    a second blocking read; callers treat that as a possible send.
    """
    try:
        process = subprocess.Popen(
            argv, cwd=cwd, env=dict(env), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise HostedError("hosted_git_unproven") from exc
    try:
        out, err = process.communicate(data, timeout=_remaining(deadline))
    except (subprocess.TimeoutExpired, HostedError):
        process.kill()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        return None, b"", b""
    return process.returncode, out, err


# ---------------------------------------------------------------- Git


class _Git:
    """Explicit Git binary, explicit GIT_DIR, allowlisted env, pinned hooks."""

    def __init__(
        self, hosted: Mapping[str, Any], scratch: Path, deadline: float,
        token: str | None,
    ) -> None:
        cfg = hosted["git"]
        self.path = cfg["path"]
        self.hooks = Path(cfg["hooks_path"])
        self.scratch = scratch
        self.deadline = deadline
        self.token = token
        # Git always receives the admitted origin; only a test transport may
        # rewrite it (to a local file origin) through its protocol options.
        self.origin = hosted["repository"]["origin"]
        self.url = TRANSPORT.resolved_url(self.origin)
        _pinned_tool(Path(self.path), cfg["sha256"])
        code, out, _ = _command(
            [self.path, "--version"], scratch, self._env(None), deadline
        )
        if code != 0 or out.decode("utf-8", "replace").strip() != cfg["version"]:
            raise HostedError("hosted_git_unproven")
        _hooks(self.hooks, cfg["pre_push_sha256"])
        self.askpass = None
        if token is not None and TRANSPORT.askpass():
            self.askpass = scratch / "askpass"
            self.askpass.write_bytes(_askpass_bytes(cfg["python"]))
            self.askpass.chmod(0o700)

    def _env(self, git_dir: Path | None, extra: Mapping[str, str] | None = None):
        env = {
            "PATH": os.defpath,
            "LC_ALL": "C",
            "HOME": str(self.scratch),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CEILING_DIRECTORIES": str(self.scratch.parent),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_OPTIONAL_LOCKS": "0",
        }
        if git_dir is not None:
            env["GIT_DIR"] = str(git_dir)
        if getattr(self, "askpass", None) is not None:
            env["GIT_ASKPASS"] = str(self.askpass)
            env["MILLRACE_HOSTED_GIT_TOKEN"] = str(self.token)
        return env | dict(extra or {})

    def run(
        self, git_dir: Path, *args: str, extra: Mapping[str, str] | None = None,
        data: bytes | None = None,
    ) -> tuple[int | None, bytes, bytes]:
        argv = [
            self.path, "--no-pager", "--git-dir=" + str(git_dir),
            "-c", "core.hooksPath=" + str(self.hooks),
            "-c", "credential.helper=",
            "-c", "credential.useHttpPath=true",
            "-c", "http.followRedirects=false",
            "-c", "core.fsmonitor=false",
            "-c", "push.negotiate=false",
            "-c", "push.gpgSign=false",
            "-c", "push.followTags=false",
            "-c", "push.recurseSubmodules=no",
            *TRANSPORT.protocol_args(),
            *args,
        ]
        return _command(
            argv, self.scratch, self._env(git_dir, extra), self.deadline, data=data
        )

    def checked(
        self, git_dir: Path, *args: str, extra: Mapping[str, str] | None = None,
    ) -> bytes:
        code, out, _ = self.run(git_dir, *args, extra=extra)
        if code != 0:
            raise HostedError("hosted_unavailable")
        return out

    def refs(self, git_dir: Path, wanted: Mapping[str, str]) -> dict[str, str | None]:
        """Exact advertised tips for the named refs (absent is None)."""
        code, out, _ = self.run(
            git_dir, "ls-remote", "--refs", self.origin, *wanted.values()
        )
        if code is None:
            raise HostedError("hosted_timeout")
        if code != 0:
            raise HostedError("hosted_unavailable")
        seen: dict[str, str] = {}
        for line in out.decode("ascii", "replace").splitlines():
            oid, _, ref = line.partition("\t")
            if ref not in wanted.values() or ref in seen or not _OID.fullmatch(oid):
                raise HostedError("hosted_unavailable")
            seen[ref] = oid
        return {name: seen.get(ref) for name, ref in wanted.items()}


def _hooks(path: Path, digest: str) -> None:
    try:
        info = path.lstat()
        names = sorted(item.name for item in path.iterdir())
        hook = path / "pre-push"
        hinfo = hook.lstat()
        raw = hook.read_bytes()
    except OSError as exc:
        raise HostedError("hosted_git_unproven") from exc
    if (
        not stat.S_ISDIR(info.st_mode)
        or path.resolve() != path
        or info.st_mode & 0o222
        or names != ["pre-push"]
        or not stat.S_ISREG(hinfo.st_mode)
        or hinfo.st_mode & 0o222
        or _sha(raw) != digest
        or not os.access(hook, os.X_OK)
    ):
        raise HostedError("hosted_git_unproven")


def install_hooks(path: Path, python: str) -> None:
    """Create the admitted hooks directory once (read-only, exact guard bytes)."""
    raw = hook_bytes(python)
    if path.exists():
        _hooks(path, _sha(raw))
        return
    path.mkdir(mode=0o700, parents=False)
    hook = path / "pre-push"
    fd = os.open(hook, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o500)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    path.chmod(0o500)


# ---------------------------------------------------------------- observation


def _pr_summary(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    base, head = value.get("base") or {}, value.get("head") or {}
    user = value.get("user") or {}
    return {
        "id": value.get("id"),
        "number": value.get("number"),
        "html_url": value.get("html_url"),
        "state": value.get("state"),
        "merged_at": value.get("merged_at"),
        "draft": value.get("draft"),
        "base_ref": base.get("ref"),
        "base_sha": base.get("sha"),
        "base_repo_id": (base.get("repo") or {}).get("id"),
        "head_ref": head.get("ref"),
        "head_sha": head.get("sha"),
        "head_repo_id": (head.get("repo") or {}).get("id"),
        "title_sha256": _sha(str(value.get("title")).encode()),
        "body_sha256": _sha(str(value.get("body")).encode()),
        "author_login": user.get("login"),
        "created_at": value.get("created_at"),
    }


class _Peer:
    """One hosted observation; every failure is recorded, never raised."""

    def __init__(self, ctx: Mapping[str, Any], scratch: Path) -> None:
        self.ctx = ctx
        self.hosted = ctx["hosted"]
        self.x = ctx["expected"]
        self.full = self.hosted["repository"]["full_name"]
        self.scratch = scratch
        self.deadline = float(ctx["deadline"])
        self.token: str | None = None
        self.git: _Git | None = None
        self.obs = blank_observation(ctx["kind"], ctx["operation"], ctx["request"])

    def error(self, code: str) -> None:
        if code not in self.obs["errors"]:
            self.obs["errors"].append(code)

    def api(self, method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
        return TRANSPORT.api(
            method, path, token=self.token, deadline=self.deadline, **kwargs
        )

    def start(self) -> bool:
        try:
            self.token, self.obs["actor"] = TRANSPORT.token(
                self.ctx["locator"], self.hosted, self.scratch, self.deadline
            )
        except HostedError as exc:
            self.error(exc.code if exc.code != "hosted_unavailable"
                       else "hosted_credential_unavailable")
            return False
        try:
            self.git = _Git(self.hosted, self.scratch, self.deadline, self.token)
        except HostedError as exc:
            self.error(exc.code)
            return False
        try:
            status, repo = self.api("GET", "/repos/" + self.full)
            if status == 200 and isinstance(repo, dict):
                self.obs["repository"] = {
                    "id": repo.get("id"),
                    "full_name": repo.get("full_name"),
                    "owner_id": (repo.get("owner") or {}).get("id"),
                }
            else:
                self.error("hosted_unavailable")
            self.obs["controls"] = self.controls()
        except HostedError as exc:
            self.error(exc.code)
            return False
        return True

    def controls(self) -> str:
        admitted = self.hosted["controls"]
        status, rows = self.api(
            "GET",
            "/repos/" + self.full + "/rulesets?includes_parents=true&per_page=100",
        )
        if status != 200 or not isinstance(rows, list) or len(rows) >= 100:
            raise HostedError("hosted_unavailable")
        active = sorted(
            row.get("id") for row in rows if row.get("enforcement") == "active"
        )
        if active != admitted["ruleset_ids"]:
            return "changed"
        verdict = "matched"
        for pinned in admitted["rulesets"]:
            status, live = self.api(
                "GET", "/repos/" + self.full + "/rulesets/" + str(pinned["id"])
            )
            if status != 200 or not isinstance(live, dict):
                raise HostedError("hosted_unavailable")
            if any(
                live.get(key) != pinned[key]
                for key in ("id", "target", "enforcement", "conditions")
            ) or sorted(map(_canon, live.get("rules") or [])) != sorted(
                map(_canon, pinned["rules"])
            ):
                return "changed"
            if "bypass_actors" in live and sorted(
                map(_canon, live["bypass_actors"])
            ) != sorted(map(_canon, pinned["bypass_actors"])):
                return "changed"
            try:
                stamp = _instant(live.get("updated_at"), "unverifiable")
            except vr.CicdV2Error:
                verdict = "unverifiable"
                continue
            # A settings edit (including bypass actors the App cannot see)
            # changes `updated_at`: the pinned admin bytes no longer apply.
            if stamp != _instant(pinned["updated_at"], "invalid_hosted_admission"):
                return "changed"
        for ref, expected_rows in admitted["effective_rules"].items():
            path = urllib.parse.quote(_short(ref), safe="/")
            status, rules = self.api(
                "GET", "/repos/" + self.full + "/rules/branches/" + path
            )
            if status != 200 or not isinstance(rules, list):
                raise HostedError("hosted_unavailable")
            observed = sorted(
                [row.get("ruleset_id"), row.get("type")] for row in rules
            )
            if observed != expected_rows:
                return "changed"
        return verdict

    def refs(self) -> dict[str, str | None]:
        assert self.git is not None
        return self.git.refs(
            self.ctx["store"],
            {"branch": self.x["branch"], "base": self.x["base_ref"]},
        )

    def store_facts(self) -> dict[str, str]:
        assert self.git is not None
        store, c = self.ctx["store"], self.x["head_sha"]
        raw = self.git.checked(store, "cat-file", "commit", c)
        blob = self.git.checked(
            store, "cat-file", "blob", c + ":" + self.x["check"]["workflow_path"]
        )
        return {"commit_bytes_sha256": _sha(raw), "workflow_sha256": _sha(blob)}

    def hosted_object(self) -> dict[str, Any]:
        """Read exact C from a fresh object directory with the sealed GIT_DIR."""
        assert self.git is not None
        store, c = self.ctx["store"], self.x["head_sha"]
        objects = self.scratch / "readback-objects"
        objects.mkdir(mode=0o700)
        extra = {"GIT_OBJECT_DIRECTORY": str(objects)}
        self.git.checked(
            store, "-c", "fetch.unpackLimit=1", "-c", "fetch.writeCommitGraph=false",
            "fetch", "--no-tags", "--no-write-fetch-head", "--no-auto-gc",
            "--no-recurse-submodules", "--refmap=", self.git.origin, c, extra=extra,
        )
        # The new directory had no objects. Refuse any alternate before reads.
        if os.path.lexists(objects / "info/alternates"):
            raise HostedError("hosted_git_unproven")
        raw = self.git.checked(store, "cat-file", "commit", c, extra=extra)
        tree = self.git.checked(
            store, "rev-parse", c + "^{tree}", extra=extra,
        ).decode().strip()
        parents = self.git.checked(
            store, "rev-list", "--parents", "-n", "1", c, extra=extra,
        ).decode().split()[1:]
        path = self.x["check"]["workflow_path"]
        blob = self.git.checked(store, "cat-file", "blob", c + ":" + path, extra=extra)
        folder = path.rsplit("/", 1)[0]
        workflows = [
            self.git.run(
                store, "rev-parse", "--verify", "--quiet", rev + ":" + folder,
                extra=extra,
            )
            for rev in (c, *parents[:1])
        ]
        return {
            "commit": c, "commit_bytes_sha256": _sha(raw), "tree": tree,
            "parents": parents,
            "workflow_sha256": _sha(blob),
            "workflows_unchanged": len(workflows) == 2
            and all(code == 0 for code, _, _ in workflows)
            and workflows[0][1] == workflows[1][1],
            "received_from_host": True,
        }

    def activity(self) -> dict[str, Any]:
        query = urllib.parse.urlencode(
            {"ref": self.x["branch"], "per_page": 100}
        )
        try:
            status, rows = self.api(
                "GET", "/repos/" + self.full + "/activity?" + query
            )
        except HostedError:
            return {"available": False, "events": []}
        if status != 200 or not isinstance(rows, list) or len(rows) >= 100:
            return {"available": False, "events": []}
        return {
            "available": True,
            "events": [
                {
                    "id": row.get("id"),
                    "ref": row.get("ref"),
                    "activity_type": row.get("activity_type"),
                    "before": row.get("before"),
                    "after": row.get("after"),
                    "actor_login": (row.get("actor") or {}).get("login"),
                    "timestamp": row.get("timestamp"),
                }
                for row in rows
            ],
        }

    def pulls(self) -> list[dict[str, Any]]:
        owner = self.full.split("/", 1)[0]
        query = urllib.parse.urlencode(
            {"state": "all", "head": owner + ":" + _short(self.x["branch"]),
             "per_page": 100}
        )
        status, rows = self.api("GET", "/repos/" + self.full + "/pulls?" + query)
        if status != 200 or not isinstance(rows, list) or len(rows) >= 100:
            raise HostedError("hosted_unavailable")
        return [_pr_summary(row) for row in rows]

    def pull(self, number: int) -> dict[str, Any] | None:
        status, row = self.api(
            "GET", "/repos/" + self.full + "/pulls/" + str(number)
        )
        if status == 404:
            return None
        if status != 200:
            raise HostedError("hosted_unavailable")
        return _pr_summary(row)

    # -- kinds

    def push(self) -> None:
        op = self.ctx["operation"]
        if op in ("observe", "prepare", "execute"):
            self.obs["refs_before"] = self.refs()
            self.obs["store"] = self.store_facts()
        if op != "execute":
            if op == "inspect":
                self.after()
                self.obs["activity"] = self.activity()
            return
        if classify_push("prepare", self.obs, self.x)[0] != "prepared":
            return  # pre-send refusal, nothing attempted
        receipt = self.scratch / "guard.json"
        assert self.git is not None
        args = push_args(self.x)
        # A possible send is recorded before launch: any later failure, lost
        # status or cleanup error classifies uncertain, never pre-send.
        self.obs["push"] = {"args": args, "exit_code": None, "rows": []}
        try:
            code, out, _ = self.git.run(
                self.ctx["store"], *args,
                extra={
                    "MILLRACE_HOSTED_INTENT_PATH": str(self.ctx["intent_path"]),
                    "MILLRACE_HOSTED_INTENT_SHA256": self.ctx["intent_sha256"],
                    "MILLRACE_HOSTED_GUARD_RECEIPT": str(receipt),
                    "MILLRACE_HOSTED_ORIGIN": self.git.origin,
                    "MILLRACE_HOSTED_URL": self.git.url,
                },
            )
            rows = []
            for line in out.decode("utf-8", "replace").splitlines():
                parts = line.split("\t")
                if len(parts) == 3:
                    rows.append(parts)
            self.obs["push"] = {"args": args, "exit_code": code, "rows": rows}
        finally:
            self.obs["guard"] = _guard_receipt(receipt)
        self.after()

    def after(self) -> None:
        try:
            expected = {"branch": self.x["head_sha"], "base": self.x["base_sha"]}
            self.obs["refs_after"] = self.refs()
            if self.obs["refs_after"] == expected:
                # Bracket the exact SHA transfer with fresh ref observations.
                hosted = self.hosted_object()
                self.obs["refs_after"] = self.refs()
                if self.obs["refs_after"] == expected:
                    self.obs["hosted_object"] = hosted
        except HostedError as exc:
            self.error("readback_" + exc.code)

    def pull_request(self) -> None:
        op = self.ctx["operation"]
        reuse = self.x["mode"] == "reuse"
        # The delivery ref at C and the base at P are read in every operation.
        if op in ("observe", "prepare", "execute"):
            listing = self.obs["listing_before"] = self.pulls()
            if reuse:
                self.obs["readback"] = self.pull(self.x["reuse_number"])
            elif len(listing) == 1 and isinstance(listing[0].get("number"), int):
                # A fresh GET of the one listed PR (the reuse choice needs both).
                self.obs["readback"] = self.pull(listing[0]["number"])
        # The delivery ref at C and the base at P are read after the PR reads.
        self.obs["refs_before"] = self.refs()
        if op in ("observe", "prepare"):
            return
        if op == "execute" and not reuse:
            if classify_pull_request("prepare", self.obs, self.x)[0] != "prepared":
                return
            pull = self.hosted["pull_request"]
            create: dict[str, Any] = {"status": None, "response": None}
            self.obs["create"] = create
            try:
                status, row = self.api(
                    "POST", "/repos/" + self.full + "/pulls",
                    payload={
                        "title": pull["title"], "body": pull["body"],
                        "head": _short(self.x["branch"]),
                        "base": _short(self.x["base_ref"]),
                        "draft": False, "maintainer_can_modify": False,
                    },
                )
                create["status"] = status
                create["response"] = _pr_summary(row) if status == 201 else None
            except HostedError as exc:
                self.error("create_" + exc.code)
        try:
            self.obs["listing_after"] = self.pulls()
            number = (
                self.x["reuse_number"] if reuse
                else ((self.obs.get("create") or {}).get("response") or {}).get(
                    "number"
                )
            )
            if number is None and isinstance(self.obs["listing_after"], list) and len(
                self.obs["listing_after"]
            ) == 1:
                number = self.obs["listing_after"][0].get("number")
            if isinstance(number, int):
                self.obs["readback"] = self.pull(number)
        except HostedError as exc:
            self.error("readback_" + exc.code)

    def remote_checks(self) -> None:
        op = self.ctx["operation"]
        assert self.git is not None
        self.obs["refs"] = self.refs()
        self.obs["workflow_sha256"] = self.store_facts()["workflow_sha256"]
        self.obs["readback"] = self.pull(self.x["pull_request"]["number"])
        if op in ("observe", "prepare"):
            return
        check = self.x["check"]
        query = urllib.parse.urlencode(
            {"check_name": check["name"], "filter": "all", "per_page": 100}
        )
        status, body = self.api(
            "GET",
            "/repos/" + self.full + "/commits/" + self.x["head_sha"]
            + "/check-runs?" + query,
        )
        runs = body.get("check_runs") if isinstance(body, dict) else None
        if status != 200 or not isinstance(runs, list) or body.get(
            "total_count"
        ) != len(runs):
            raise HostedError("hosted_unavailable")
        prefix = "https://github.com/" + self.full + "/actions/runs/"
        rows = []
        for row in runs:
            details = re.fullmatch(
                re.escape(prefix) + r"(\d+)/job/(\d+)", str(row.get("details_url"))
            )
            rows.append({
                "id": row.get("id"),
                "name": row.get("name"),
                "head_sha": row.get("head_sha"),
                "status": row.get("status"),
                "conclusion": row.get("conclusion"),
                "app_id": (row.get("app") or {}).get("id"),
                "app_slug": (row.get("app") or {}).get("slug"),
                "check_suite_id": (row.get("check_suite") or {}).get("id"),
                "run_id": int(details[1]) if details else None,
                "job_id": int(details[2]) if details else None,
            })
        self.obs["check_runs"] = rows
        trusted = [
            row for row in rows
            if row["name"] == check["name"] and row["app_id"] == check["app_id"]
            and row["status"] == "completed" and row["conclusion"] == "success"
            and row["run_id"] is not None
        ]
        if len(trusted) == 1 and len(rows) == 1:
            self.obs["actions"] = self.actions(trusted[0])

    def actions(self, run: Mapping[str, Any]) -> dict[str, Any]:
        base = "/repos/" + self.full + "/actions"
        status, body = self.api("GET", base + "/runs/" + str(run["run_id"]))
        if status != 200 or not isinstance(body, dict):
            raise HostedError("hosted_unavailable")
        attempt = body.get("run_attempt")
        facts: dict[str, Any] = {"run": {
            "id": body.get("id"),
            "head_sha": body.get("head_sha"),
            "event": body.get("event"),
            "workflow_id": body.get("workflow_id"),
            "path": body.get("path"),
            "head_branch": body.get("head_branch"),
            "repository_id": (body.get("repository") or {}).get("id"),
            "head_repository_id": (body.get("head_repository") or {}).get("id"),
            "check_suite_id": body.get("check_suite_id"),
            "status": body.get("status"),
            "conclusion": body.get("conclusion"),
            "run_attempt": attempt,
        }, "jobs": None, "log": None}
        status, jobs = self.api(
            "GET",
            base + "/runs/" + str(run["run_id"]) + "/attempts/" + str(attempt)
            + "/jobs?per_page=100",
        )
        rows = jobs.get("jobs") if isinstance(jobs, dict) else None
        if status != 200 or not isinstance(rows, list):
            raise HostedError("hosted_unavailable")
        check_url = TRANSPORT.api_base + "/repos/" + self.full + "/check-runs/"
        facts["jobs"] = [
            {
                "id": job.get("id"),
                "run_id": job.get("run_id"),
                # The attempt-specific endpoint still binds an omitted field.
                "run_attempt": job.get("run_attempt", attempt),
                "head_sha": job.get("head_sha"),
                "name": job.get("name"),
                "status": job.get("status"),
                "conclusion": job.get("conclusion"),
                "check_run_id": int(str(job.get("check_run_url"))[len(check_url):])
                if str(job.get("check_run_url")).startswith(check_url)
                and str(job.get("check_run_url"))[len(check_url):].isdigit()
                else None,
            }
            for job in rows
        ]
        status, log = self.api(
            "GET", base + "/jobs/" + str(run["job_id"]) + "/logs", raw=True
        )
        if status not in (200, 302) or not isinstance(log, bytes):
            raise HostedError("hosted_unavailable")
        found = re.findall(
            rb"^\S+ " + re.escape(self.x["check"]["marker"].encode())
            + rb"([0-9a-f]{40}|[0-9a-f]{64})\r?$",
            log, re.MULTILINE,
        )
        facts["log"] = {
            "sha256": _sha(log), "markers": [item.decode() for item in found]
        }
        return facts

    def run(self) -> dict[str, Any]:
        try:
            if self.start():
                getattr(self, self.ctx["kind"])()
        except HostedError as exc:
            self.error(exc.code)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.error("hosted_unavailable")
        self.obs["observed_at"] = _now()
        self.token = None
        return self.obs


def _guard_receipt(path: Path) -> dict[str, Any] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
        return {"disposition": "unreadable"}
    try:
        value = json.loads(path.read_bytes())
    except ValueError:
        return {"disposition": "unreadable"}
    if not isinstance(value, dict) or value.get("format") != GUARD:
        return {"disposition": "unreadable"}
    return value


def perform(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """Run one hosted observation in a private scratch directory."""
    scratch = Path(ctx["scratch"])
    scratch.mkdir(mode=0o700)
    try:
        return _Peer(ctx, scratch).run()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------- entry points


def _write_exact(path: Path, raw: bytes) -> None:
    from .cicd_source import write_exact

    write_exact(path, raw, "result_conflict")


def main(argv: list[str] | None = None) -> int:
    """Trusted hosted adapter: `{request_file} {result_file}`."""
    from . import cicd_candidate_delivery as cd
    from .cicd_effects import EVIDENCE, RESULT, validate_result
    from .cicd_v2_runtime import V2Home
    from .cicd_v2_runtime import _read as read
    from .local_intake import canonical, strict_json

    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["pre-push"]:
        return pre_push(args[1:])
    if args[:1] == ["askpass"]:
        return askpass(args[1:])
    try:
        request_path, result_path = map(Path, args)
        home = V2Home(request_path.parents[2])
        value = strict_json(read(request_path))
        ctx = cd.hosted_peer_context(home, value, request_path, result_path)
        observation = perform(ctx)
        request = ctx["request"]
        if ctx["operation"] == "observe":
            _write_exact(result_path, canonical(observation))
            return 0
        status, diag, remote, head = classify(
            ctx["kind"], ctx["operation"], observation, ctx["expected"]
        )
        proof = {
            "format": EVIDENCE,
            "effect_id": request["effect_id"],
            "intent_sha256": vr.digest(request | {"operation": "execute"}),
            "target_sha256": vr.digest(request["target"]),
            "status": status,
            "remote_id": remote,
            "observed_head": head,
        }
        proof_raw, obs_raw = canonical(proof), canonical(observation)
        proof_path = result_path.with_suffix(".evidence.json")
        obs_path = result_path.with_suffix(".observation.json")
        _write_exact(proof_path, proof_raw)
        _write_exact(obs_path, obs_raw)
        from .check_contracts import make_ref

        result = {
            "format": RESULT,
            "delivery_id": request["delivery_id"],
            "effect_id": request["effect_id"],
            "request_sha256": vr.digest(request),
            "operation": request["operation"],
            "status": status,
            "remote_id": remote,
            "observed_head": head,
            "artifact_sha256": None,
            "evidence_refs": [
                make_ref(proof_path.name, proof_raw), make_ref(obs_path.name, obs_raw)
            ],
            "observed_at": observation["observed_at"],
            "diagnostic": diag,
        }
        _write_exact(result_path, canonical(validate_result(result, request)))
        return 0
    except Exception:  # noqa: BLE001 - never print secret-bearing context
        return 1


def pre_push(args: list[str]) -> int:
    """The pinned sender-side guard: one exact zero-to-C update or refuse."""
    try:
        from .local_intake import canonical

        path = Path(os.environ["MILLRACE_HOSTED_INTENT_PATH"])
        raw = path.read_bytes()
        receipt_path = Path(os.environ["MILLRACE_HOSTED_GUARD_RECEIPT"])
        origin = os.environ["MILLRACE_HOSTED_ORIGIN"]
        url = os.environ["MILLRACE_HOSTED_URL"]
        if _sha(raw) != os.environ["MILLRACE_HOSTED_INTENT_SHA256"]:
            return 1
        request = json.loads(raw)
        target = request["target"]
        rows = [line.split() for line in sys.stdin.read().splitlines() if line]
        zero = "0" * len(target["head_sha"])
        update = rows[0] if len(rows) == 1 and len(rows[0]) == 4 else None
        allow = (
            args == [origin, url]
            and update is not None
            and update[:2] == [target["head_sha"], target["head_sha"]]
            and update[2] == target["branch"]
            and update[3] == zero
        )
        receipt = {
            "format": GUARD,
            "effect_id": request["effect_id"],
            "execute_sha256": _sha(raw),
            "remote": args,
            "origin": origin,
            "updates": rows,
            "advertised_old": update[3] if update else None,
            "new": update[1] if update else None,
            "ref": update[2] if update else None,
            "disposition": "allow" if allow else "refuse",
            "observed_at": _now(),
        }
        fd = os.open(
            receipt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400
        )
        try:
            os.write(fd, canonical(receipt))
            os.fsync(fd)
        finally:
            os.close(fd)
        return 0 if allow else 1
    except Exception:  # noqa: BLE001 - any doubt refuses before transfer
        return 1


def askpass(args: list[str]) -> int:
    """Answer Git's GitHub HTTPS prompts from this process's private env only."""
    prompt = args[0] if len(args) == 1 else ""
    token = os.environ.get("MILLRACE_HOSTED_GIT_TOKEN")
    if os.isatty(1) or not token:
        return 1
    if prompt.startswith("Username for 'https://github.com"):
        sys.stdout.write("x-access-token\n")
    elif prompt.startswith("Password for 'https://x-access-token@github.com"):
        sys.stdout.write(token + "\n")
    else:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
