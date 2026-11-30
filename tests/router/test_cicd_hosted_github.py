"""v0.23.3 hosted peer: contracts, classifiers, guard and a fake-transport Git peer.

Everything here is offline. The fake replaces only the transport; the real
peer runs ordinary Git with the pinned pre-push guard against a local bare
origin, so exact-ref creation, guard refusal and readback are real Git facts.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import hosted_github_fake as fake
import pytest

from millrace_plus import cicd_effects as effects
from millrace_plus import cicd_hosted_github as hg
from millrace_plus.cicd_v2_records import CicdV2Error, digest
from millrace_plus.local_intake import canonical

PYTHON = sys.executable
CID = "a" * 64
ZERO = "0" * 40
BRANCH = "refs/heads/p03-installed-delivery"
BASE = "refs/heads/main"
ORIGIN = "https://github.com/" + fake.FULL + ".git"
WORKFLOW = b"name: Exact commit\non: push\n"
ENV = fake.GIT_ENV


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


# ------------------------------------------------------------ fixtures


def _git(git_dir: Path, *args: str, data: bytes | None = None) -> str:
    return fake.git(git_dir, *args, data=data).decode().strip()


def _build_store(root: Path) -> dict:
    """A bare store with P (README + workflow) and C (one added file)."""
    store = root / "store.git"
    subprocess.run(["git", "init", "--quiet", "--bare", "--template=", str(store)],
                   env=ENV, check=True)
    index = {"GIT_INDEX_FILE": str(root / "index")}

    def blob(raw: bytes) -> str:
        return _git(store, "hash-object", "-w", "--stdin", data=raw)

    def tree(entries: dict[str, str]) -> str:
        for name, oid in entries.items():
            subprocess.run(
                ["git", "--git-dir=" + str(store), "update-index", "--add",
                 "--cacheinfo", "100644," + oid + "," + name],
                env=ENV | index, check=True,
            )
        return subprocess.run(
            ["git", "--git-dir=" + str(store), "write-tree"], env=ENV | index,
            check=True, capture_output=True,
        ).stdout.decode().strip()

    ident = {"GIT_AUTHOR_NAME": "F", "GIT_AUTHOR_EMAIL": "f@example.invalid",
             "GIT_COMMITTER_NAME": "F", "GIT_COMMITTER_EMAIL": "f@example.invalid",
             "GIT_AUTHOR_DATE": "@1764000000 +0000",
             "GIT_COMMITTER_DATE": "@1764000000 +0000"}
    entries = {"README.md": blob(b"synthetic\n"), fake.WORKFLOW_PATH: blob(WORKFLOW)}
    base_tree = tree(entries)
    parent = subprocess.run(
        ["git", "--git-dir=" + str(store), "commit-tree", base_tree, "-m", "base"],
        env=ENV | ident, check=True, capture_output=True,
    ).stdout.decode().strip()
    entries["candidate.txt"] = blob(b"candidate\n")
    candidate_tree = tree(entries)
    commit = subprocess.run(
        ["git", "--git-dir=" + str(store), "commit-tree", candidate_tree, "-p", parent,
         "-m", "candidate"],
        env=ENV | ident, check=True, capture_output=True,
    ).stdout.decode().strip()
    raw = fake.git(store, "cat-file", "commit", commit)
    for path in [store, *store.rglob("*")]:
        path.chmod(0o555 if path.is_dir() else 0o444)
    return {"store": store, "parent": parent, "commit": commit,
            "tree": candidate_tree, "commit_bytes_sha256": _sha(raw)}


def _hosted(root: Path, python: str | None = None) -> dict:
    python = python or PYTHON
    hooks = root / "hosted-hooks"
    hg.install_hooks(hooks, python)
    git = Path(subprocess.run(["sh", "-c", "command -v git"], capture_output=True,
                              check=True, env=ENV).stdout.decode().strip()).resolve()
    version = subprocess.run([str(git), "--version"], capture_output=True, check=True,
                             env=ENV).stdout.decode().strip()
    return {
        "format": hg.HOSTED,
        "provider": "github",
        "repository": {"full_name": fake.FULL, "id": fake.REPO_ID,
                       "owner_id": fake.OWNER_ID,
                       "origin": "https://github.com/" + fake.FULL + ".git"},
        "base_ref": BASE,
        "controls": fake.controls(),
        "actor": {"app_id": fake.APP_ID, "installation_id": fake.INSTALLATION_ID,
                  "app_slug": fake.SLUG, "permissions": dict(hg.PERMISSIONS)},
        "git": {"path": str(git), "sha256": _sha(git.read_bytes()), "version": version,
                "python": python, "hooks_path": str(hooks),
                "pre_push_sha256": _sha(hg.hook_bytes(python))},
        "pull_request": {"title": "Deliver candidate",
                         "body": "Synthetic.\n\n" + hg.marker(CID) + "\n",
                         "reuse_open": True},
        "check": {"check_id": "exact-checkout", "name": fake.CHECK,
                  "app_id": fake.ACTIONS_APP, "app_slug": "github-actions",
                  "workflow_id": fake.WORKFLOW_ID, "workflow_name": "Exact commit",
                  "workflow_path": fake.WORKFLOW_PATH,
                  "workflow_sha256": _sha(WORKFLOW), "event": "push",
                  "marker": "verified_checkout="},
    }


def _key(root: Path) -> Path:
    key = root / "keys" / "fake-app.pem"
    key.parent.mkdir(mode=0o700)
    key.write_bytes(b"not a real key\n")
    key.chmod(0o600)
    return key


def _locator(key: Path) -> dict:
    return {"format": hg.LOCATOR, "kind": "github_app_installation",
            "app_id": fake.APP_ID, "installation_id": fake.INSTALLATION_ID,
            "private_key_path": str(key),
            "openssl": {"path": "/usr/bin/openssl", "sha256": "8" * 64}}


def _policy() -> dict:
    return {"format": hg.WAIT_POLICY, "cadence_seconds": 2,
            "control_interval_seconds": 1, "observation_window_seconds": 20,
            "bookkeeping_seconds": 2, "provenance": "fixture cadence"}


class Env:
    def __init__(self, root: Path, python: str | None = None) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.built = _build_store(root)
        self.hosted = _hosted(root, python)
        self.locator = _locator(_key(root))
        self.fake = fake.FakeGitHub(root / "github")
        self.fake.create(base_ref=BASE, parent_store=self.built["store"],
                         parent=self.built["parent"])
        hg.TRANSPORT = fake.FakeTransport(self.fake)
        self.count = 0

    def expected(self, kind: str, *, mode="create", number=None, pr=None) -> dict:
        b = self.built
        return {
            "repository": {"id": fake.REPO_ID, "full_name": fake.FULL,
                           "owner_id": fake.OWNER_ID},
            "branch": BRANCH, "base_ref": BASE, "base_sha": b["parent"],
            "origin": ORIGIN, "head_sha": b["commit"], "zero": ZERO,
            "commit_bytes_sha256": b["commit_bytes_sha256"], "tree": b["tree"],
            "workflow_sha256": _sha(WORKFLOW),
            "actor_login": hg.actor_login(fake.SLUG),
            "not_before": "2026-01-01T00:00:00+00:00",
            "title_sha256": _sha(self.hosted["pull_request"]["title"].encode()),
            "body_sha256": _sha(self.hosted["pull_request"]["body"].encode()),
            "mode": mode, "reuse_number": number, "pull_request": pr,
            "check": self.hosted["check"],
        }

    def target(self, kind: str, *, mode="create", number=None) -> dict:
        b = self.built
        if kind == "push":
            return {"repository": fake.FULL, "branch": BRANCH, "head_sha": b["commit"],
                    "expected_remote_head": None}
        if kind == "pull_request":
            return hg.pull_request_target(
                self.hosted, BRANCH, {"parent": b["parent"], "commit": b["commit"]},
                mode, number,
            )
        return {"repository": fake.FULL, "head_sha": b["commit"],
                "check_ids": ["exact-checkout"]}

    def run(self, kind: str, op: str, *, mode="create", number=None, pr=None):
        self.count += 1
        target = self.target(kind, mode=mode, number=number)
        request = _request(kind, target, op)
        intent = self.root / f"intent-{self.count}.json"
        raw = canonical(request | {"operation": "execute"})
        intent.write_bytes(raw)
        ctx = {
            "kind": kind, "operation": op, "request": request,
            "hosted": self.hosted, "locator": self.locator,
            "store": self.built["store"],
            "expected": self.expected(kind, mode=mode, number=number, pr=pr),
            "deadline": __import__("time").time() + 60,
            "scratch": str(self.root / f"scratch-{self.count}"),
            "intent_path": str(intent), "intent_sha256": _sha(raw),
        }
        observation = hg.perform(ctx)
        assert fake.FAKE_TOKEN not in canonical(observation).decode()
        assert not Path(ctx["scratch"]).exists()
        return observation, hg.classify(kind, op, observation, ctx["expected"])


def _request(kind: str, target: dict, op: str = "execute") -> dict:
    request = {
        "format": effects.REQUEST, "operation": op, "delivery_id": "c" * 64,
        "effect_id": "0" * 64, "kind": kind, "input_id": None, "candidate_id": CID,
        "patch_sha256": "d" * 64, "source_after_sha256": "e" * 64,
        "config_sha256": "f" * 64,
        "permission_ref": {"path": "permission.json", "sha256": "1" * 64},
        "target": target,
        "prior_effect_refs": [{"path": "prior.json", "sha256": "3" * 64}],
        "evidence_refs": [{"path": "basis.json", "sha256": "2" * 64}],
    }
    request["effect_id"] = effects.effect_identity(request)
    return request


@pytest.fixture
def env(tmp_path):
    original = hg.TRANSPORT
    try:
        yield Env(tmp_path / "hosted")
    finally:
        hg.TRANSPORT = original


# ------------------------------------------------------------ contracts


def test_hosted_push_target_is_create_only_with_null_old_head():
    target = {"repository": fake.FULL, "branch": BRANCH, "head_sha": "c" * 40,
              "expected_remote_head": None}
    assert effects._target(target, "push") == target
    with pytest.raises(CicdV2Error, match="invalid_effect_target"):
        effects._target(dict(target, expected_remote_head="b" * 40), "push")
    # The owned-receiver push target keeps its nonzero old-OID contract.
    owned = {"remote": "origin", "branch": BRANCH, "head_sha": "c" * 40,
             "expected_remote_head": "b" * 40}
    assert effects._target(owned, "push") == owned
    with pytest.raises(CicdV2Error):
        effects._target(dict(owned, expected_remote_head=ZERO), "push")


def test_hosted_kinds_require_the_candidate_subject():
    target = {"repository": fake.FULL, "head_sha": "c" * 40, "check_ids": ["x"]}
    assert effects.validate_request(_request("remote_checks", target))["kind"] == (
        "remote_checks"
    )
    standalone = _request("remote_checks", target)
    standalone.update(candidate_id=None, input_id="9" * 64)
    standalone["effect_id"] = effects.effect_identity(standalone)
    with pytest.raises(CicdV2Error, match="unsupported_until_full_ci_d1"):
        effects.validate_request(standalone)
    two = dict(target, check_ids=["x", "y"])
    with pytest.raises(CicdV2Error):
        effects.validate_request(_request("remote_checks", two))


def _result(request, status, *, diag=None, remote=None, head=None, refs=2):
    return {
        "format": effects.RESULT, "delivery_id": request["delivery_id"],
        "effect_id": request["effect_id"], "request_sha256": digest(request),
        "operation": request["operation"], "status": status, "remote_id": remote,
        "observed_head": head, "artifact_sha256": None,
        "evidence_refs": [{"path": f"e{i}.json", "sha256": str(i) * 64}
                          for i in range(refs)],
        "observed_at": "2026-11-28T05:00:00+00:00", "diagnostic": diag,
    }


def test_hosted_result_fields_are_exact():
    push = _request("push", {"repository": fake.FULL, "branch": BRANCH,
                             "head_sha": "c" * 40, "expected_remote_head": None})
    effects.validate_result(
        _result(push, "applied", remote=BRANCH, head="c" * 40), push
    )
    for bad in (
        _result(push, "applied", remote="other", head="c" * 40),
        _result(push, "pending", diag="remote_check_missing"),
        _result(push, "uncertain", diag="push_observed_unattributed", head="c" * 40),
        _result(push, "applied", remote=BRANCH, head="c" * 40, refs=1),
    ):
        with pytest.raises(CicdV2Error):
            effects.validate_result(bad, push)
    checks = _request("remote_checks", {"repository": fake.FULL, "head_sha": "c" * 40,
                                        "check_ids": ["x"]})
    effects.validate_result(_result(checks, "pending", diag="remote_check_running"),
                            checks)
    with pytest.raises(CicdV2Error):
        effects.validate_result(_result(checks, "not_applied"), checks)


def _admission(env: Env) -> dict:
    return {"candidate_id": CID, "delivery_ref": BRANCH, "hosted": env.hosted,
            "wait_policy": _policy(), "credential_locator": env.locator}


def test_hosted_admission_fields_are_exact(env):
    hg.validate_hosted(_admission(env))
    cases = [
        ("repository", lambda h: h["repository"].update(origin="https://x/y.git")),
        ("actor", lambda h: h["actor"]["permissions"].update(workflows="write")),
        ("controls", lambda h: h["controls"]["effective_rules"][BRANCH].pop(1)),
        ("controls", lambda h: h["controls"].pop("rulesets")),
        ("git", lambda h: h["git"].update(pre_push_sha256="0" * 64)),
        ("pull_request", lambda h: h["pull_request"].update(body="no marker")),
        ("check", lambda h: h["check"].update(event="pull_request")),
    ]
    for _, change in cases:
        admission = copy.deepcopy(_admission(env))
        change(admission["hosted"])
        with pytest.raises(CicdV2Error):
            hg.validate_hosted(admission)
    for key, value in (
        ("wait_policy", _policy() | {"control_interval_seconds": 5}),
        ("wait_policy", _policy() | {"observation_window_seconds": 1}),
        ("credential_locator", _locator(Path(env.locator["private_key_path"]))
         | {"app_id": 1}),
    ):
        with pytest.raises(CicdV2Error):
            hg.validate_hosted(_admission(env) | {key: value})


def test_credential_locator_is_owner_only_and_outside_owned_roots(env, tmp_path):
    key = Path(env.locator["private_key_path"])
    hg._owner_only_key(key)
    key.chmod(0o640)
    with pytest.raises(hg.HostedError, match="hosted_credential_unavailable"):
        hg._owner_only_key(key)
    with pytest.raises(CicdV2Error, match="credential_locator_overlap"):
        hg.check_locator_scope(env.locator, [key.parent.parent])
    hg.check_locator_scope(env.locator, [tmp_path / "elsewhere"])


# ------------------------------------------------------------ pure classifiers


def _obs(**facts):
    value = dict.fromkeys(hg.OBSERVATION_FIELDS)
    value.update(errors=[], observed_at="2026-11-28T05:00:00+00:00",
                 repository={"id": fake.REPO_ID, "full_name": fake.FULL,
                             "owner_id": fake.OWNER_ID},
                 controls="matched")
    value.update(facts)
    return value


def _x(c="c" * 40, p="b" * 40, **extra):
    value = {
        "repository": {"id": fake.REPO_ID, "full_name": fake.FULL,
                       "owner_id": fake.OWNER_ID},
        "branch": BRANCH, "base_ref": BASE, "base_sha": p, "head_sha": c, "zero": ZERO,
        "origin": ORIGIN,
        "commit_bytes_sha256": "5" * 64, "tree": "6" * 40,
        "workflow_sha256": "7" * 64, "actor_login": "app[bot]",
        "not_before": "2026-11-28T04:00:00+00:00",
        "title_sha256": "1" * 64, "body_sha256": "2" * 64, "mode": "create",
        "reuse_number": None, "pull_request": {"id": 11, "number": 3},
        "check": {"name": "Verify", "app_id": 15368, "app_slug": "github-actions",
                  "workflow_id": 4, "workflow_path": ".github/workflows/e.yml",
                  "workflow_sha256": "7" * 64, "event": "push",
                  "marker": "verified_checkout="},
    }
    value.update(extra)
    return value


def _exact_object(x):
    return {"commit": x["head_sha"], "commit_bytes_sha256": x["commit_bytes_sha256"],
            "tree": x["tree"], "parents": [x["base_sha"]],
            "workflow_sha256": x["workflow_sha256"], "workflows_unchanged": True,
            "received_from_host": True}


EFFECT, INTENT = "e" * 64, "f" * 64


def _receipt(x, old, **changes):
    """A guard receipt bound to this exact intent, ref, new OID and origin."""
    c = x["head_sha"]
    value = {"format": hg.GUARD, "effect_id": EFFECT, "execute_sha256": INTENT,
             "remote": [x["origin"], x["origin"]], "origin": x["origin"],
             "updates": [[c, c, x["branch"], old]], "advertised_old": old, "new": c,
             "ref": x["branch"], "disposition": "allow" if old == ZERO else "refuse",
             "observed_at": "2026-11-28T05:00:00+00:00"}
    value.update(changes)
    return value


def _sent(x, **facts):
    value = _obs(effect_id=EFFECT, intent_sha256=INTENT,
                 refs_before={"branch": None, "base": x["base_sha"]})
    value.update(facts)
    return value


def _push(x, code, rows):
    return {"args": hg.push_args(x), "exit_code": code, "rows": rows}


def test_push_ack_versus_up_to_date_and_rejection():
    x = _x()
    c, ref = x["head_sha"], x["head_sha"] + ":" + BRANCH
    after = {"branch": c, "base": x["base_sha"]}
    ok = _sent(x, guard=_receipt(x, ZERO), refs_after=after,
               hosted_object=_exact_object(x),
               push=_push(x, 0, [["*", ref, "[new branch]"]]))
    assert hg.classify_push("execute", ok, x) == ("applied", None, BRANCH, c)
    # Zero exit and a matching exact hosted C without a creation
    # acknowledgment: observation only, closable but never applied.
    same = dict(ok, push=_push(x, 0, [["=", ref, "[up to date]"]]))
    assert hg.classify_push("execute", same, x)[:2] == (
        "uncertain", "push_up_to_date_unattributed")
    assert "push_up_to_date_unattributed" in hg.CLOSABLE
    # Up to date without the exact hosted bytes is not closable observation.
    vague = dict(same, hosted_object=None)
    assert hg.classify_push("execute", vague, x)[:2] == (
        "uncertain", "push_response_unavailable")
    # The receiver rejected the exact ref; the tip holds a competing commit.
    stale = dict(ok, refs_after={"branch": x["base_sha"], "base": x["base_sha"]},
                 hosted_object=None,
                 push=_push(x, 1, [["!", ref, "[remote rejected] (x)"]]))
    assert hg.classify_push("execute", stale, x)[:2] == (
        "not_applied", "push_receiver_rejected")
    # Acknowledged but the independent readback differs: never applied.
    for change in ({"tree": "0" * 40}, {"workflows_unchanged": False},
                   {"received_from_host": False}):
        moved = dict(ok, hosted_object=_exact_object(x) | change)
        assert hg.classify_push("execute", moved, x)[:2] == (
            "uncertain", "push_acknowledged_readback_mismatch")
    # The base moved after the guard: never applied.
    based = dict(ok, refs_after={"branch": c, "base": "d" * 40})
    assert hg.classify_push("execute", based, x)[0] == "uncertain"
    lost = dict(ok, push=_push(x, None, []), refs_after=None)
    assert hg.classify_push("execute", lost, x)[:2] == (
        "uncertain", "push_response_unavailable")


def test_push_guard_binding_is_required_for_any_send_claim():
    x = _x()
    c, ref = x["head_sha"], x["head_sha"] + ":" + BRANCH
    ok = _sent(x, guard=_receipt(x, ZERO),
               refs_after={"branch": c, "base": x["base_sha"]},
               hosted_object=_exact_object(x),
               push=_push(x, 0, [["*", ref, "[new branch]"]]))
    for guard in (
        _receipt(x, ZERO, effect_id="0" * 64),
        _receipt(x, ZERO, execute_sha256="0" * 64),
        _receipt(x, ZERO, remote=["https://elsewhere.invalid/x.git"] * 2),
        _receipt(x, ZERO, origin="https://elsewhere.invalid/x.git"),
        _receipt(x, ZERO, updates=[[c, "d" * 40, BRANCH, ZERO]]),
        _receipt(x, ZERO, disposition="refuse"),
    ):
        # An exact hosted C stays observation; never an attributed creation.
        value = dict(ok, guard=guard)
        assert hg.classify_push("execute", value, x)[:2] == (
            "uncertain", "push_observed_unattributed")
    # A different saved command unbinds the receipt as well.
    other = dict(ok, push=dict(ok["push"], args=[*hg.push_args(x)[:-1], "+" + ref]))
    assert hg.classify_push("execute", other, x)[0] == "uncertain"


def test_push_nonapplication_needs_a_bound_guard_refusal():
    x = _x()
    displaced = _sent(x, guard=_receipt(x, x["base_sha"]),
                      refs_after={"branch": x["base_sha"], "base": x["base_sha"]},
                      push=_push(x, 1, []))
    assert hg.classify_push("execute", displaced, x)[:2] == (
        "not_applied", "push_ref_displaced")
    # A missing receipt with an absent ref after launch is no proof: hold.
    for guard, code in ((None, 128), (None, None), ({"disposition": "allow"}, 1)):
        value = _sent(
            x, guard=guard, refs_after={"branch": None, "base": x["base_sha"]},
            push=_push(x, code, []),
        )
        assert hg.classify_push("execute", value, x)[:2] == (
            "uncertain", "push_response_unavailable")
    assert None not in hg.DIAGNOSTICS["push"]["not_applied"]


def test_push_inspection_never_attributes_from_activity():
    x = _x()
    c = x["head_sha"]
    event = {"ref": BRANCH, "activity_type": "branch_creation", "before": ZERO,
             "after": c, "actor_login": "app[bot]",
             "timestamp": "2026-11-28T05:00:00Z"}
    at_c = _obs(refs_after={"branch": c, "base": x["base_sha"]},
                hosted_object=_exact_object(x),
                activity={"available": True, "events": [event]})
    # Activity corroborates the ref but cannot identify this send.
    assert hg.classify_push("inspect", at_c, x)[:2] == (
        "uncertain", "push_observed_unattributed")
    inexact = dict(at_c, hosted_object=_exact_object(x) | {"parents": ["d" * 40]})
    assert hg.classify_push("inspect", inexact, x)[:2] == (
        "uncertain", "push_object_mismatch")
    moved_base = dict(at_c, refs_after={"branch": c, "base": "d" * 40})
    assert hg.classify_push("inspect", moved_base, x)[:2] == (
        "uncertain", "push_inspection_unavailable")
    absent = _obs(refs_after={"branch": None, "base": x["base_sha"]})
    assert hg.classify_push("inspect", absent, x)[:2] == (
        "uncertain", "push_absent_after_possible_send")
    third = _obs(refs_after={"branch": "e" * 40, "base": x["base_sha"]})
    assert hg.classify_push("inspect", third, x)[:2] == (
        "uncertain", "push_ref_displaced")
    unverified = dict(at_c, controls="unverifiable")
    assert hg.classify_push("inspect", unverified, x)[:2] == (
        "uncertain", "push_inspection_unavailable")


def _pr(x, **changes):
    number = changes.get("number", 3)
    value = {"id": 11, "number": number,
             "html_url": "https://github.com/" + fake.FULL + "/pull/" + str(number),
             "state": "open",
             "merged_at": None, "draft": False, "base_ref": "main",
             "base_sha": x["base_sha"], "base_repo_id": fake.REPO_ID,
             "head_ref": "p03-installed-delivery", "head_sha": x["head_sha"],
             "head_repo_id": fake.REPO_ID, "title_sha256": x["title_sha256"],
             "body_sha256": x["body_sha256"], "author_login": "app[bot]",
             "created_at": "2026-11-28T05:00:00Z"}
    value.update(changes)
    return value


def test_pull_request_create_reuse_and_inspection():
    x = _x()
    refs = {"branch": x["head_sha"], "base": x["base_sha"]}
    pr = _pr(x)
    created = _obs(refs_before=refs, listing_before=[],
                   create={"status": 201, "response": pr}, readback=pr,
                   listing_after=[pr])
    assert hg.classify_pull_request("execute", created, x) == (
        "applied", None, "pull_request:11", x["head_sha"])
    # The recovered 201 acknowledgment needs the fresh GET to agree exactly.
    for readback in (None, _pr(x, base_sha="d" * 40), _pr(x, author_login="human")):
        value = dict(created, readback=readback)
        assert hg.classify_pull_request("execute", value, x)[:2] == (
            "uncertain", "pull_request_mismatch")
    conflict = dict(created, create={"status": 422, "response": None})
    assert hg.classify_pull_request("execute", conflict, x)[:2] == (
        "uncertain", "pull_request_response_conflict")
    # A lost create reply: matching actor, time and static marker are not
    # attribution. The exact open PR (fresh GET agreeing) is observation only.
    lost = _obs(refs_before=refs, listing_after=[pr], readback=pr)
    assert hg.classify_pull_request("inspect", lost, x)[:2] == (
        "uncertain", "pull_request_observed_unattributed")
    assert "pull_request_observed_unattributed" in hg.CLOSABLE
    disagree = dict(lost, readback=_pr(x, head_sha="e" * 40))
    assert hg.classify_pull_request("inspect", disagree, x)[:2] == (
        "uncertain", "pull_request_inspection_unavailable")
    for rows, diag in (([], "pull_request_absent_after_possible_send"),
                       ([pr, _pr(x, number=4)], "pull_request_ambiguous"),
                       ([_pr(x, state="closed")], "pull_request_mismatch"),
                       ([_pr(x, base_sha="d" * 40)], "pull_request_mismatch"),
                       ([_pr(x, html_url="u")], "pull_request_mismatch"),
                       ([_pr(x, head_sha="e" * 40)], "pull_request_mismatch")):
        value = _obs(refs_before=refs, listing_after=rows, readback=pr)
        assert hg.classify_pull_request("inspect", value, x)[:2] == ("uncertain", diag)
    # Freeze-time choice: an exact open PR, agreeing with a fresh GET, is
    # reused only under reuse authority.
    seen = _obs(refs_before=refs, listing_before=[pr], readback=pr)
    assert hg.pull_request_plan(seen, x, True) == ("reuse", 3, None)
    assert hg.pull_request_plan(seen, x, False) == (
        "hold", None, "pull_request_reuse_unauthorized")
    unread = dict(seen, readback=None)
    assert hg.pull_request_plan(unread, x, True)[0] == "hold"
    closed = _obs(refs_before=refs, listing_before=[_pr(x, state="closed")])
    assert hg.pull_request_plan(closed, x, True)[0] == "hold"
    assert hg.pull_request_plan(_obs(refs_before=refs, listing_before=[]), x, True) == (
        "create", None, None)
    reuse = dict(x, mode="reuse", reuse_number=3)
    reused = _obs(refs_before=refs, readback=pr, listing_after=[pr])
    assert hg.classify_pull_request("execute", reused, reuse)[:2] == (
        "applied", "pull_request_reused")
    moved = dict(reused, listing_after=[_pr(x, base_sha="d" * 40)])
    assert hg.classify_pull_request("execute", moved, reuse)[:2] == (
        "uncertain", "pull_request_mismatch")


def _run(x, **changes):
    value = {"id": 77, "name": "Verify", "head_sha": x["head_sha"],
             "status": "completed", "conclusion": "success", "app_id": 15368,
             "app_slug": "github-actions", "check_suite_id": 5, "run_id": 8,
             "job_id": 77}
    value.update(changes)
    return value


def _job(x, **changes):
    value = {"id": 77, "run_id": 8, "run_attempt": 2, "head_sha": x["head_sha"],
             "name": "Verify", "status": "completed", "conclusion": "success",
             "check_run_id": 77}
    value.update(changes)
    return value


def _actions(x, **changes):
    run = {"id": 8, "head_sha": x["head_sha"], "event": "push", "workflow_id": 4,
           "path": ".github/workflows/e.yml", "head_branch": "p03-installed-delivery",
           "repository_id": fake.REPO_ID, "head_repository_id": fake.REPO_ID,
           "check_suite_id": 5, "status": "completed", "conclusion": "success",
           "run_attempt": 2}
    value = {"run": run, "jobs": [_job(x)],
             "log": {"sha256": "4" * 64, "markers": [x["head_sha"]]}}
    value.update(changes)
    return value


def test_remote_check_outcomes_are_finite_and_exact():
    x = _x()
    fixed = {"refs": {"branch": x["head_sha"], "base": x["base_sha"]},
             "readback": _pr(x), "workflow_sha256": "7" * 64}
    ok = _obs(**fixed, check_runs=[_run(x)], actions=_actions(x))
    assert hg.classify_checks("execute", ok, x) == (
        "applied", None, "77", x["head_sha"]
    )
    # One selected job matches the check; other jobs of the attempt may exist.
    other = _job(x, id=90, name="Other", check_run_id=90)
    several = dict(ok, actions=_actions(x, jobs=[other, _job(x)]))
    assert hg.classify_checks("inspect", several, x)[0] == "applied"
    unproven = [
        _actions(x, log={"sha256": "4" * 64, "markers": []}),
        _actions(x, log={"sha256": "short", "markers": [x["head_sha"]]}),
        _actions(x, jobs=[_job(x, run_attempt=1)]),
        _actions(x, jobs=[_job(x, check_run_id=78)]),
        _actions(x, jobs=[_job(x), _job(x)]),
        _actions(x, jobs=[other]),
    ]
    table = [
        (dict(ok, check_runs=[]), ("pending", "remote_check_missing")),
        (dict(ok, check_runs=[_run(x, status="in_progress", conclusion=None)]),
         ("pending", "remote_check_running")),
        (dict(ok, check_runs=[_run(x, conclusion="failure")]),
         ("uncertain", "remote_check_failed")),
        (dict(ok, check_runs=[_run(x), _run(x, app_id=1, id=78)]),
         ("uncertain", "remote_check_ambiguous")),
        (dict(ok, check_runs=[_run(x, check_suite_id=0)]),
         ("uncertain", "remote_check_ambiguous")),
        (dict(ok, refs={"branch": "e" * 40, "base": x["base_sha"]}),
         ("uncertain", "remote_check_stale")),
        (
            dict(ok, readback=_pr(x, state="closed")),
            ("uncertain", "remote_check_stale"),
        ),
        (dict(ok, errors=["hosted_timeout"]), ("uncertain", "remote_check_timeout")),
        (dict(ok, errors=["hosted_unavailable"]),
         ("uncertain", "remote_check_unavailable")),
        (dict(ok, controls="unverifiable"), ("uncertain", "remote_check_unavailable")),
        *[(dict(ok, actions=item), ("uncertain", "remote_check_ambiguous"))
          for item in unproven],
    ]
    for value, expected in table:
        assert hg.classify_checks("inspect", value, x)[:2] == expected, expected


def test_controls_capture_derives_exact_fixture_protections():
    controls = fake.controls()
    assert hg.validate_controls(controls, BRANCH, BASE, fake.APP_ID) == controls
    cases = []
    for index, rid in ((0, 28280013), (4, 28280483)):
        cases.append(lambda c, i=index: c["rulesets"][i]["bypass_actors"].append(
            {"actor_id": 1, "actor_type": "Integration", "bypass_mode": "always"}))
    cases += [
        # A human or role bypass on a protecting ruleset is never admitted.
        lambda c: c["rulesets"][0]["bypass_actors"].append(
            {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}),
        # Update/deletion protection removed from the delivery ref.
        lambda c: c["rulesets"][0]["conditions"]["ref_name"]["include"].remove(BRANCH),
        # Creation by another App also allowed.
        lambda c: c["rulesets"][4]["bypass_actors"].append(
            {"actor_id": 5962248, "actor_type": "Integration", "bypass_mode": "always"}
        ),
        lambda c: c["effective_rules"][BRANCH].pop(),
        lambda c: c["rulesets"].pop(),
        lambda c: c["rulesets"][0].update(updated_at="yesterday"),
    ]
    for change in cases:
        value = copy.deepcopy(controls)
        change(value)
        with pytest.raises(CicdV2Error):
            hg.validate_controls(value, BRANCH, BASE, fake.APP_ID)


# ------------------------------------------------------------ guard and askpass


def _guard(tmp_path, stdin: str, args=None, raw=None):
    request = _request("push", {"repository": fake.FULL, "branch": BRANCH,
                                "head_sha": "c" * 40, "expected_remote_head": None})
    raw = raw or canonical(request)
    intent = tmp_path / "intent.json"
    intent.write_bytes(raw)
    receipt = tmp_path / f"guard-{len(list(tmp_path.iterdir()))}.json"
    url = "file:///origin.git"
    environ = {"MILLRACE_HOSTED_INTENT_PATH": str(intent),
               "MILLRACE_HOSTED_INTENT_SHA256": _sha(canonical(request)),
               "MILLRACE_HOSTED_GUARD_RECEIPT": str(receipt),
               "MILLRACE_HOSTED_ORIGIN": ORIGIN, "MILLRACE_HOSTED_URL": url}
    saved, saved_in = dict(os.environ), sys.stdin
    try:
        os.environ.update(environ)
        sys.stdin = io.StringIO(stdin)
        code = hg.pre_push(args if args is not None else [ORIGIN, url])
    finally:
        os.environ.clear()
        os.environ.update(saved)
        sys.stdin = saved_in
    value = json.loads(receipt.read_bytes()) if receipt.exists() else None
    return code, value


def test_pre_push_guard_allows_only_the_exact_zero_to_c_update(tmp_path):
    c = "c" * 40
    code, receipt = _guard(tmp_path, c + " " + c + " " + BRANCH + " " + ZERO + "\n")
    assert code == 0 and receipt["disposition"] == "allow"
    assert receipt["origin"] == ORIGIN
    assert stat.S_IMODE(os.stat(tmp_path / "guard-1.json").st_mode) == 0o400
    for line in (
        c + " " + c + " " + BRANCH + " " + "b" * 40 + "\n",     # advertised P
        c + " " + c + " refs/heads/other " + ZERO + "\n",        # other ref
        c + " " + "e" * 40 + " " + BRANCH + " " + ZERO + "\n",   # other commit
        "e" * 40 + " " + c + " " + BRANCH + " " + ZERO + "\n",   # other local ref
        (c + " " + c + " " + BRANCH + " " + ZERO + "\n") * 2,    # ambiguous
    ):
        code, receipt = _guard(tmp_path, line)
        assert code == 1 and receipt["disposition"] == "refuse"
    code, receipt = _guard(tmp_path, c + " " + c + " " + BRANCH + " " + ZERO + "\n",
                           args=["origin", "https://elsewhere.invalid/x.git"])
    assert code == 1 and receipt["disposition"] == "refuse"
    code, receipt = _guard(tmp_path, "", raw=b"{}")
    assert code == 1 and receipt is None


def test_askpass_answers_only_github_prompts(monkeypatch, capsys):
    monkeypatch.setattr(os, "isatty", lambda fd: False)
    monkeypatch.setenv("MILLRACE_HOSTED_GIT_TOKEN", "t" * 40)
    assert hg.askpass(["Username for 'https://github.com': "]) == 0
    assert hg.askpass(["Password for 'https://x-access-token@github.com': "]) == 0
    assert capsys.readouterr().out == "x-access-token\n" + "t" * 40 + "\n"
    assert hg.askpass(["Password for 'https://evil.invalid': "]) == 1
    monkeypatch.delenv("MILLRACE_HOSTED_GIT_TOKEN")
    assert hg.askpass(["Username for 'https://github.com': "]) == 1


# ------------------------------------------------------------ fake-transport peer


def test_peer_creates_the_exact_ref_and_reads_it_back(env):
    c = env.built["commit"]
    observation, prepared = env.run("push", "observe")
    assert prepared[0] == "prepared"
    assert observation["refs_before"] == {"branch": None, "base": env.built["parent"]}
    observation, result = env.run("push", "execute")
    assert result == ("applied", None, BRANCH, c), observation
    assert observation["guard"]["disposition"] == "allow"
    assert observation["guard"]["advertised_old"] == ZERO
    assert observation["push"]["rows"] == [["*", c + ":" + BRANCH, "[new branch]"]]
    assert env.fake.tip(BRANCH) == c
    # The guard receipt binds the exact intent, origin, ref and zero old OID.
    guard = observation["guard"]
    assert guard["remote"][0] == ORIGIN and guard["origin"] == ORIGIN
    assert guard["updates"] == [[c, c, BRANCH, ZERO]]
    assert observation["push"]["args"] == hg.push_args(env.expected("push"))
    # Hosted bytes came over the wire into a fresh store, not from the seal.
    hosted = observation["hosted_object"]
    assert hosted["received_from_host"] is True
    assert hosted["workflows_unchanged"] is True
    # A replay never sends again: the pre-send read sees the ref and refuses.
    observation, again = env.run("push", "execute")
    assert again[:2] == ("refused", "push_ref_exists")
    assert observation["push"] is None
    # Inspection after a lost reply sees the exact desired state, but even
    # matching activity cannot attribute it to this send.
    observation, inspected = env.run("push", "inspect")
    assert inspected[:2] == ("uncertain", "push_observed_unattributed")
    assert observation["activity"]["available"] is True


@pytest.mark.parametrize("moved_ref", [None, BRANCH, BASE])
def test_peer_readback_uses_sealed_git_dir_and_brackets_transfer(
    env, monkeypatch, moved_ref
):
    store = env.built["store"]
    c, p = env.built["commit"], env.built["parent"]
    fake.git(env.fake.origin, "fetch", "--no-tags", store.as_uri(), c + ":" + BRANCH)

    def inventory():
        return {
            path.relative_to(store): (
                stat.S_IMODE(path.stat().st_mode),
                path.read_bytes() if path.is_file() else None,
            )
            for path in [store, *store.rglob("*")]
        }

    before = inventory()
    run = hg._Git.run
    transferred = None

    def during_readback(git, git_dir, *args, extra=None, data=None):
        nonlocal transferred
        if "fetch" not in args:
            if args[0] in {"cat-file", "rev-parse", "rev-list"}:
                assert git_dir == store and transferred is not None
                assert extra == {"GIT_OBJECT_DIRECTORY": str(transferred)}
            return run(git, git_dir, *args, extra=extra, data=data)
        assert git_dir == store
        assert args[-2:] == (ORIGIN, c)
        objects = Path(extra["GIT_OBJECT_DIRECTORY"])
        assert objects.parent == git.scratch and not list(objects.iterdir())
        result = run(git, git_dir, *args, extra=extra, data=data)
        assert result[0] == 0
        transferred = objects
        if moved_ref is not None:
            env.fake.set_ref(moved_ref, p if moved_ref == BRANCH else c)
        return result

    monkeypatch.setattr(hg._Git, "run", during_readback)
    observation, result = env.run("push", "inspect")
    assert transferred is not None and inventory() == before
    if moved_ref is None:
        assert result[:2] == ("uncertain", "push_observed_unattributed")
        assert observation["hosted_object"] == _exact_object(env.expected("push"))
    else:
        assert observation["hosted_object"] is None
        assert observation["refs_after"] == (
            {"branch": p, "base": p}
            if moved_ref == BRANCH
            else {"branch": c, "base": c}
        )


def test_peer_refuses_a_competing_ref_before_any_send(env):
    env.fake.set_ref(BRANCH, env.built["parent"])
    observation, result = env.run("push", "execute")
    assert result[:2] == ("refused", "push_ref_exists")
    assert observation["push"] is None and observation["guard"] is None
    assert env.fake.tip(BRANCH) == env.built["parent"]


def test_peer_holds_when_repository_controls_change(env):
    with env.fake.edit() as value:
        value["rules"]["p03-installed-delivery"] = [[28280483, "creation"]]
    observation, result = env.run("push", "execute")
    assert result[:2] == ("refused", "hosted_controls_changed")
    assert env.fake.tip(BRANCH) is None


def test_peer_detects_bypass_edits_with_unchanged_ids_and_rule_types(env):
    # A visible bypass change on the same ruleset ID and rule types refuses.
    with env.fake.edit() as value:
        value["rulesets"][0]["bypass_actors"] = [
            {"actor_id": 1, "actor_type": "Integration", "bypass_mode": "always"}
        ]
    _, result = env.run("push", "execute")
    assert result[:2] == ("refused", "hosted_controls_changed")
    # When the App cannot see bypass actors, the pinned admin bytes stand only
    # while `updated_at` is unchanged; an edit changes it.
    with env.fake.edit() as value:
        value["show_bypass"] = False
        value["rulesets"][0]["updated_at"] = "2026-11-28T09:00:00.000-10:00"
    _, result = env.run("push", "execute")
    assert result[:2] == ("refused", "hosted_controls_changed")
    with env.fake.edit() as value:
        value["rulesets"][0] = dict(fake.RULESET_DETAILS[0])
    _, result = env.run("push", "observe")
    assert result[0] == "prepared"  # pinned bytes, unchanged update time
    # No update time at all is no evidence: unverifiable, never a match.
    with env.fake.edit() as value:
        del value["rulesets"][0]["updated_at"]
    _, result = env.run("push", "execute")
    assert result[:2] == ("refused", "hosted_controls_unverifiable")
    assert env.fake.tip(BRANCH) is None


def test_peer_pull_request_create_lost_reply_and_reuse(env):
    env.run("push", "execute")
    with env.fake.edit() as value:
        value["pull_create"] = "lost"
    observation, result = env.run("pull_request", "execute")
    assert result[:2] == ("uncertain", "pull_request_response_unavailable")
    # The marker body, App author and time cannot attribute a lost create.
    observation, inspected = env.run("pull_request", "inspect")
    assert inspected[:2] == ("uncertain", "pull_request_observed_unattributed")
    assert observation["readback"] == observation["listing_after"][0]
    # Freeze-time lookup finds the exact open PR: reuse needs its authority.
    observation, _ = env.run("pull_request", "observe")
    assert observation["readback"] == observation["listing_before"][0]
    x = env.expected("pull_request")
    assert hg.pull_request_plan(observation, x, True) == ("reuse", 1, None)
    _, reused = env.run("pull_request", "execute", mode="reuse", number=1)
    assert reused[:2] == ("applied", "pull_request_reused")


def test_peer_remote_check_pending_then_exact_checkout(env):
    env.run("push", "execute")
    env.run("pull_request", "execute")
    pr = env.fake.read()["pulls"][0]
    identity = {"id": pr["id"], "number": pr["number"]}
    c = env.built["commit"]
    _, missing = env.run("remote_checks", "execute", pr=identity)
    assert missing[:2] == ("pending", "remote_check_missing")
    env.fake.set_check(c, status="in_progress")
    _, running = env.run("remote_checks", "inspect", pr=identity)
    assert running[:2] == ("pending", "remote_check_running")
    env.fake.set_check(c, status="completed", conclusion="failure")
    _, failed = env.run("remote_checks", "inspect", pr=identity)
    assert failed[:2] == ("uncertain", "remote_check_failed")
    env.fake.set_check(c, status="completed", conclusion="success", marker="e" * 40)
    _, unproven = env.run("remote_checks", "inspect", pr=identity)
    assert unproven[:2] == ("uncertain", "remote_check_ambiguous")
    env.fake.set_check(c, status="completed", conclusion="success")
    observation, passed = env.run("remote_checks", "inspect", pr=identity)
    assert passed[0] == "applied", observation
    assert observation["actions"]["log"]["markers"] == [c]


def test_peer_refuses_ambient_git_hooks_or_binary_substitution(env):
    hooks = Path(env.hosted["git"]["hooks_path"])
    # An extra hook (or changed guard bytes) in the admitted hooks path refuses.
    hooks.chmod(0o700)
    (hooks / "post-checkout").write_text("#!/bin/sh\nexit 0\n")
    hooks.chmod(0o500)
    observation, result = env.run("push", "execute")
    assert result[:2] == ("refused", "hosted_git_unproven")
    assert observation["push"] is None and env.fake.tip(BRANCH) is None
    hooks.chmod(0o700)
    (hooks / "post-checkout").unlink()
    hooks.chmod(0o500)
    # A Git binary whose digest differs from the admitted one refuses.
    env.hosted["git"]["sha256"] = "0" * 64
    observation, result = env.run("push", "execute")
    assert result[:2] == ("refused", "hosted_git_unproven")
    assert env.fake.tip(BRANCH) is None


def test_peer_children_stay_in_the_supervised_group_and_time_out_boundedly(tmp_path):
    import time as clock

    code, out, _ = hg._command(
        ["/bin/sh", "-c", "ps -o pgid= -p $$"], tmp_path, {"PATH": os.defpath},
        clock.time() + 10,
    )
    # No new session: Core's owned group (the peer's) covers Git and openssl.
    assert code == 0 and int(out.strip()) == os.getpgrp()
    started = clock.monotonic()
    code, out, err = hg._command(
        ["/bin/sh", "-c", "sleep 30"], tmp_path, {"PATH": os.defpath},
        clock.time() + 1,
    )
    assert (code, out, err) == (None, b"", b"")
    assert clock.monotonic() - started < 10


def test_peer_records_a_possible_send_before_launch(env, monkeypatch):
    original = hg._command

    def failing(argv, *args, **kwargs):
        if "push" in argv:
            raise hg.HostedError("hosted_git_unproven")  # e.g. a cleanup failure
        return original(argv, *args, **kwargs)

    monkeypatch.setattr(hg, "_command", failing)
    observation, result = env.run("push", "execute")
    assert observation["push"]["args"] == hg.push_args(env.expected("push"))
    assert observation["push"]["exit_code"] is None
    # Never a pre-send refusal, and absence afterwards is not proof either.
    assert result[:2] == ("uncertain", "push_response_unavailable")
