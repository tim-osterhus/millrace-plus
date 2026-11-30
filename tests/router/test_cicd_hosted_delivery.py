"""v0.23.3 hosted candidate delivery: installed F1 -> E journeys on a fake GitHub.

Each journey settles one F1 candidate, registers the separate hosted graph in
E with the normal CLI, and drives it only through public Core controls and the
candidate-ID `status`/`decide` forms. The trusted hosted peer runs as the
admitted command in a fresh interpreter; only its transport is replaced by
`hosted_github_fake`, so pushes, the pinned pre-push guard and readbacks are
real Git against a local bare origin. Nothing here reaches a hosted service.
"""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import threading
from pathlib import Path

import hosted_github_fake as fake
import pytest
import test_cicd_candidate_delivery as local
from public_runtime_support import runtime as runtime  # noqa: F401 - fixture

from millrace_plus import cicd_candidate_delivery as cd
from millrace_plus import cicd_effects as effects
from millrace_plus import cicd_hosted_github as hg

BRANCH = "refs/heads/p03-installed-delivery"
BASE = "refs/heads/main"
WORKFLOW = b"name: Exact commit\non: push\njobs: {}\n"
GIT = None  # resolved once per process


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _git_binary() -> tuple[str, str, str]:
    global GIT
    if GIT is None:
        path = Path(subprocess.run(
            ["sh", "-c", "command -v git"], capture_output=True, check=True,
            env=fake.GIT_ENV,
        ).stdout.decode().strip()).resolve()
        version = subprocess.run(
            [str(path), "--version"], capture_output=True, check=True, env=fake.GIT_ENV
        ).stdout.decode().strip()
        GIT = (str(path), _sha(path.read_bytes()), version)
    return GIT


def _settled(fs, runtime):
    f = fs.provision(runtime, products=True,
                     extra_files={fake.WORKFLOW_PATH: WORKFLOW})
    first = fs.task(f.root, "one")
    from millrace_plus.factory_cli import main as factory_main

    assert factory_main(["submit", "--factory-home", str(f.home), "--input",
                         str(first)]) == 0
    run = fs.start(f)
    rows = fs.until_jobs(f, 1)
    assert [r["status"] for r in rows] == ["succeeded"]
    return f, run, rows[0]


def _policy(window: int = 180) -> dict:
    return {"format": hg.WAIT_POLICY, "cadence_seconds": 2,
            "control_interval_seconds": 1, "observation_window_seconds": window,
            "bookkeeping_seconds": 2,
            "provenance": "fixture cadence for offline fake checks"}


def _hosted_admission(f, job, root: Path, gh: fake.FakeGitHub, *, lose=(),
                      rogue=(), reuse_open=True, window=180, before_peer=None):
    """The Packet 01 local admission plus the exact hosted sections."""
    from millrace_plus.cicd_v2_runtime import V2Home

    value, execution, cid = local._admission(f, job, root)
    home = V2Home(f.ci.home)
    base = copy.deepcopy(home.config["commands"][0])
    adapters = {"commit": value["adapters"]["commit"]}
    for kind in hg.KINDS:
        adapters[kind] = {}
        for name in ("prepare", "execute", "inspect"):
            command = copy.deepcopy(base)
            argv = fake.launcher_argv(
                gh.root, lose=(kind, name) in lose, rogue=(kind, name) in rogue
            )
            prelude = (before_peer or {}).get((kind, name))
            if prelude is not None:
                argv[3] = argv[3].replace(
                    "code = hg.main", prelude + "\ncode = hg.main"
                )
            command.update(
                id="hosted-" + kind + "-" + name,
                argv=argv,
                cwd=".", expected_products=[], timeout_seconds=120,
            )
            adapters[kind][name] = command
    git, digest, version = _git_binary()
    import sys

    key = root / "credential" / "fake-app.pem"
    key.parent.mkdir(mode=0o700)
    key.write_bytes(b"fake key for offline tests\n")
    key.chmod(0o600)
    value.update(
        delivery_ref=BRANCH,
        adapters=adapters,
        hosted={
            "format": hg.HOSTED,
            "provider": "github",
            "repository": {"full_name": fake.FULL, "id": fake.REPO_ID,
                           "owner_id": fake.OWNER_ID,
                           "origin": "https://github.com/" + fake.FULL + ".git"},
            "base_ref": BASE,
            "controls": fake.controls(),
            "actor": {"app_id": fake.APP_ID, "installation_id": fake.INSTALLATION_ID,
                      "app_slug": fake.SLUG, "permissions": dict(hg.PERMISSIONS)},
            "git": {"path": git, "sha256": digest, "version": version,
                    "python": sys.executable,
                    "hooks_path": str(cd.hooks_root(home, cid)),
                    "pre_push_sha256": _sha(hg.hook_bytes(sys.executable))},
            "pull_request": {"title": "Deliver accepted F1 candidate",
                             "body": "Synthetic fixture delivery.\n\n"
                             + hg.marker(cid) + "\n",
                             "reuse_open": reuse_open},
            "check": {"check_id": "exact-checkout", "name": fake.CHECK,
                      "app_id": fake.ACTIONS_APP, "app_slug": "github-actions",
                      "workflow_id": fake.WORKFLOW_ID, "workflow_name": "Exact commit",
                      "workflow_path": fake.WORKFLOW_PATH,
                      "workflow_sha256": _sha(WORKFLOW), "event": "push",
                      "marker": "verified_checkout="},
        },
        wait_policy=_policy(window),
        credential_locator={
            "format": hg.LOCATOR, "kind": "github_app_installation",
            "app_id": fake.APP_ID, "installation_id": fake.INSTALLATION_ID,
            "private_key_path": str(key),
            "openssl": {"path": "/usr/bin/openssl", "sha256": "8" * 64},
        },
    )
    value["authority"].update(
        operations=list(cd.HOSTED_OPERATIONS),
        definition_sha256=cd.hosted_definition_sha256(),
    )
    return value, execution, cid


def _status(f, cid, capsys):
    code, observed = local._cli(
        ["status", "--workflow-home", str(f.ci.home), "--candidate", cid], capsys
    )
    assert code == 0, observed
    return observed


def _decide(f, cid, request_id, kind, path, capsys):
    return local._cli(
        ["decide", "--workflow-home", str(f.ci.home), "--candidate", cid,
         "--request-id", request_id, "--decision", kind, "--evidence", str(path)],
        capsys,
    )


def _approve_next(home, observed, root: Path, request_id: str, *,
                  kind=None, target=None, evidence=None):
    """Approve the frozen successor basis exactly (or a test variant)."""
    state, basis = observed["state"], observed["next_basis"]
    commit = home.read_ref(state["basis_ref"])
    required = [observed["next_basis_ref"], basis["predecessor_ref"]]
    if basis["wait_policy_ref"] is not None:
        required.append(basis["wait_policy_ref"])
    common = {
        "issuer": "fixture operator",
        "input_id": None,
        "candidate_id": state["candidate_id"],
        "patch_sha256": commit["patch_sha256"],
        "source_after_sha256": commit["source_after_sha256"],
        "config_sha256": home.config_sha256,
        "effects": [{"kind": kind or basis["kind"],
                     "target": target or basis["target"]}],
        "authority_ref": state["admission_ref"],
    }
    approval = {"format": effects.APPROVAL, "approval_id": "approval-" + request_id,
                **common, "evidence_refs": required if evidence is None else evidence}
    permission = {"format": effects.PERMISSION,
                  "permission_id": "permission-" + request_id, **common,
                  "approval_ref": home.retain(approval)}
    decision = {
        "format": cd.DECISION, "request_id": request_id,
        "candidate_id": state["candidate_id"], "input_id": None,
        "kind": "approve_delivery", "expected_state_version": state["version"],
        "basis_sha256": state["hold_ref"]["sha256"],
        "permission_ref": home.retain(permission), "evidence_refs": [],
    }
    return local._write(root / (request_id + ".decision.json"), decision)


def _stop(f, cid, observed, root, request_id, kind, capsys):
    path = local._write(root / (request_id + ".json"), {
        "format": cd.DECISION, "request_id": request_id, "candidate_id": cid,
        "input_id": None, "kind": kind,
        "expected_state_version": observed["state"]["version"],
        "basis_sha256": observed["state"]["hold_ref"]["sha256"],
        "permission_ref": None, "evidence_refs": [],
    })
    return _decide(f, cid, request_id, kind, path, capsys)


def _start(f, fs, run, job, tmp_path, capsys, **options):
    """Park F1, seed the fake origin at P, register E; return the context."""
    gh = fake.FakeGitHub(tmp_path / "github")
    value, execution, cid = _hosted_admission(f, job, tmp_path, gh, **options)
    local._park_factory(fs, f, run)
    gh.create(base_ref=BASE, parent=f.head, checkout=f.val)
    code, created = local._cli(
        ["init-delivery", "--workflow-home", str(f.ci.home), "--execution-home",
         str(execution), "--admission",
         str(local._write(tmp_path / "admission.json", value))], capsys,
    )
    assert code == 0, created
    return gh, cid, created["instance_id"], execution / "state"


def _commit(f, cid, instance, state_home, tmp_path, capsys):
    """Freeze, approve and run the local commit; returns the push-basis hold."""
    from millrace_plus.cicd_v2_runtime import V2Home

    view = local._run_e(f.public, instance, state_home)
    assert view["status"] == "paused", local._diagnose(f, cid, view, capsys)
    observed = _status(f, cid, capsys)
    home = V2Home(f.ci.home)
    decision, _ = local._approve(home, observed["state"], observed, tmp_path, "c1")
    assert _decide(f, cid, "c1", "approve_delivery", decision, capsys)[0] == 0
    view = local._run_e(f.public, instance, state_home, run_id=view["id"])
    assert view["status"] == "paused", local._diagnose(f, cid, view, capsys)
    observed = _status(f, cid, capsys)
    assert observed["hold"]["hold_reason"] == "push_requires_operator", observed["hold"]
    assert observed["settlement"] is None
    assert observed["local_receipt"]["status"] == "local_committed"
    return view, observed, home


def _advance(f, cid, instance, state_home, view, tmp_path, capsys, request_id,
             expect_hold):
    home = __import__("millrace_plus.cicd_v2_runtime", fromlist=["V2Home"]).V2Home(
        f.ci.home
    )
    observed = _status(f, cid, capsys)
    decision = _approve_next(home, observed, tmp_path, request_id)
    code, receipt = _decide(f, cid, request_id, "approve_delivery", decision, capsys)
    assert code == 0, receipt
    view = local._run_e(f.public, instance, state_home, run_id=view["id"])
    observed = _status(f, cid, capsys)
    if expect_hold is not None:
        assert view["status"] == "paused", local._diagnose(f, cid, view, capsys)
        assert observed["hold"]["hold_reason"] == expect_hold, observed["hold"]
    return view, observed


def _nodes(instance, state_home):
    from millrace_plus.router import control

    return [
        row["node"]
        for item in control.inspect_instance(instance, state_home=state_home)["runs"]
        for row in control.inspect_run(instance, item["id"], state_home=state_home)[
            "invocations"
        ]
    ]


def _no_token(*roots: Path) -> None:
    needle = fake.FAKE_TOKEN.encode()
    for root in roots:
        for path in root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                assert needle not in path.read_bytes(), path


def test_installed_hosted_delivery_creates_branch_pr_and_exact_check(
    runtime, tmp_path, capsys
):
    fs = local._factory_support()
    from millrace_plus.cicd_v2_runtime import V2Home

    f, run, job = _settled(fs, runtime)
    try:
        gh, cid, instance, state_home = _start(f, fs, run, job, tmp_path, capsys)
        view, observed, home = _commit(f, cid, instance, state_home, tmp_path, capsys)
        plan = home.read_ref(observed["commit_plan_ref"])
        c = plan["commit"]
        # The push basis came from one read-only observation: absent ref, base P.
        basis = observed["next_basis"]
        assert basis["kind"] == "push" and basis["target"] == {
            "repository": fake.FULL, "branch": BRANCH, "head_sha": c,
            "expected_remote_head": None,
        }
        seen = home.read_ref(basis["observation_ref"])
        assert seen["refs_before"] == {"branch": None, "base": f.head}
        assert gh.tip(BRANCH) is None
        # F1 may write its workareas after the local commit window: hosted
        # steps use only the sealed object and retained evidence.
        (f.dev / "after-commit-window.txt").write_text("later F1 work\n")
        # Missing approval: a resume stays held and runs no effect node.
        view = local._run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "paused"
        hold = _status(f, cid, capsys)["hold"]
        assert hold["hold_reason"] == "push_requires_operator"
        assert _nodes(instance, state_home).count("execute_effect") == 1
        # A wrong part approval (the PR kind) or one without the predecessor
        # evidence refuses.
        wrong = _approve_next(home, observed, tmp_path, "wrong", kind="remote_checks",
                              target={"repository": fake.FULL, "head_sha": c,
                                      "check_ids": ["exact-checkout"]})
        code, refusal = _decide(f, cid, "wrong", "approve_delivery", wrong, capsys)
        assert code == 2 and refusal["code"] == "action_permission_mismatch", refusal
        bare = _approve_next(home, observed, tmp_path, "bare",
                             evidence=[observed["next_basis_ref"]])
        code, refusal = _decide(f, cid, "bare", "approve_delivery", bare, capsys)
        assert code == 2 and refusal["code"] == "delivery_approval_basis_missing"
        view, observed = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                                  "push-1", "pull_request_requires_operator")
        assert gh.tip(BRANCH) == c
        assert gh.tip(BASE) == f.head
        assert observed["next_basis"]["target"]["mode"] == "create"

        def pass_check_later():
            fake.wait_for(lambda: any(
                call[1].endswith("/check-runs") for call in gh.read()["calls"]
            ), seconds=300)
            gh.set_check(c, status="completed", conclusion="success")

        view, observed = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                                  "pr-1", "remote_checks_requires_operator")
        pulls = gh.read()["pulls"]
        assert len(pulls) == 1 and pulls[0]["head"]["sha"] == c
        assert observed["next_basis"]["context"]["pull_request"]["number"] == 1
        helper = threading.Thread(target=pass_check_later, daemon=True)
        helper.start()
        view, observed = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                                  "checks-1", None)
        helper.join(timeout=60)
        assert view["status"] == "succeeded", local._diagnose(f, cid, view, capsys)
        receipt = observed["settlement"]
        assert receipt["status"] == "hosted_delivered", receipt
        assert receipt["commit"] == c and receipt["unresolved_effect"] is False
        hosted = receipt["hosted"]
        assert hosted["branch"] == BRANCH
        assert [row["kind"] for row in hosted["effects"]] == list(hg.KINDS)
        assert all(row["status"] == "applied" for row in hosted["effects"])
        assert hosted["pull_request"]["number"] == 1
        assert hosted["check"]["check_run"]["conclusion"] == "success"
        assert len(observed["waits"]) >= 1  # the pending check was waited on
        nodes = _nodes(instance, state_home)
        assert "wait_effect" in nodes
        assert nodes.count("execute_effect") == 4  # one per approved effect
        _no_token(f.ci.home, state_home.parent)
        # Replay on a new public run settles without another effect.
        view = local._run_e(f.public, instance, state_home)
        assert view["status"] == "succeeded"
        assert _nodes(instance, state_home).count("execute_effect") == 4
        cd._blocking_holds(V2Home(f.ci.home), "8" * 64)
    finally:
        fs.close(f, None)


def test_installed_presend_push_refusal_can_close_without_home_fence(
    runtime, tmp_path, capsys
):
    fs = local._factory_support()
    f, run, job = _settled(fs, runtime)
    try:
        # The execute launcher runs after successful preparation. Change the
        # fake host's controls before the trusted peer has a chance to send.
        drift = (
            "with fake.FakeGitHub(fake.Path(sys.argv[2])).edit() as value:\n"
            "    value['rulesets'][0]['enforcement'] = 'disabled'"
        )
        gh, cid, instance, state_home = _start(
            f, fs, run, job, tmp_path, capsys,
            before_peer={("push", "execute"): drift},
        )
        view, _, home = _commit(f, cid, instance, state_home, tmp_path, capsys)
        view, observed = _advance(
            f, cid, instance, state_home, view, tmp_path, capsys,
            "push-1", "hosted_controls_changed",
        )
        refused = home.read_ref(observed["state"]["delivery_refs"][-1])
        assert (refused["operation"], refused["status"]) == ("execute", "accepted")
        assert home.read_ref(refused["result_ref"])["status"] == "refused"
        observation = home.read_ref(
            refused["retained_evidence_refs"][1]["retained_ref"]
        )
        assert observation["push"] is None
        assert gh.tip(BRANCH) is None and gh.tip(BASE) == f.head
        assert not gh.read()["pulls"]
        code, decision = _stop(f, cid, observed, tmp_path, "close-1", "close", capsys)
        assert code == 0, decision
        view = local._run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "failed"
        receipt = _status(f, cid, capsys)["settlement"]
        assert receipt["status"] == "closed" and receipt["unresolved_effect"] is False
        assert receipt["fence"] is None
        nodes = _nodes(instance, state_home)
        assert nodes.count("execute_effect") == 2  # local commit and refused push
        assert "inspect_effect" not in nodes
        cd._blocking_holds(home, "8" * 64)
    finally:
        fs.close(f, None)


def test_installed_lost_push_reply_is_inspected_never_resent_and_unresolved(
    runtime, tmp_path, capsys
):
    fs = local._factory_support()
    from millrace_plus.cicd_v2_runtime import V2Home

    f, run, job = _settled(fs, runtime)
    try:
        gh, cid, instance, state_home = _start(
            f, fs, run, job, tmp_path, capsys, lose={("push", "execute")}
        )
        view, observed, home = _commit(f, cid, instance, state_home, tmp_path, capsys)
        c = home.read_ref(observed["commit_plan_ref"])["commit"]
        view, observed = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                                  "push-1", "effect_inspection_required")
        assert gh.tip(BRANCH) == c  # the lost reply followed an actual send
        code, refusal = _stop(f, cid, observed, tmp_path, "close-0", "close", capsys)
        assert (code, refusal["code"]) == (2, "effect_unresolved")
        # The public continuation inspects. Exact hosted C plus a matching
        # activity event is observation only: attribution stays unknown.
        view = local._run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "paused", local._diagnose(f, cid, view, capsys)
        observed = _status(f, cid, capsys)
        assert observed["hold"]["hold_reason"] == "push_observed_unattributed"
        nodes = _nodes(instance, state_home)
        assert nodes.count("execute_effect") == 2  # commit and one push, no resend
        assert nodes.count("inspect_effect") == 1
        # A resume stays held without another write.
        view = local._run_e(f.public, instance, state_home, run_id=view["id"])
        assert _nodes(instance, state_home).count("execute_effect") == 2
        observed = _status(f, cid, capsys)
        code, receipt = _stop(f, cid, observed, tmp_path, "close-1", "close", capsys)
        assert code == 0, receipt
        view = local._run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "failed"
        final = _status(f, cid, capsys)["settlement"]
        assert final["status"] == "closed" and final["commit"] == c
        assert final["unresolved_effect"] is True
        assert final["fence"] == "push_observed_unattributed"
        with pytest.raises(cd.DeliveryError, match="delivery_hold_active"):
            cd._blocking_holds(V2Home(f.ci.home), "8" * 64)
    finally:
        fs.close(f, None)


def test_installed_lost_pr_reply_is_observed_but_never_attributed(
    runtime, tmp_path, capsys
):
    fs = local._factory_support()
    f, run, job = _settled(fs, runtime)
    try:
        gh, cid, instance, state_home = _start(f, fs, run, job, tmp_path, capsys)
        view, observed, home = _commit(f, cid, instance, state_home, tmp_path, capsys)
        c = home.read_ref(observed["commit_plan_ref"])["commit"]
        view, observed = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                                  "push-1", "pull_request_requires_operator")
        # GitHub applies the create, but its reply is lost.
        with gh.edit() as value:
            value["pull_create"] = "lost"
        view, observed = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                                  "pr-1", "pull_request_response_unavailable")
        assert len(gh.read()["pulls"]) == 1
        view = local._run_e(f.public, instance, state_home, run_id=view["id"])
        observed = _status(f, cid, capsys)
        # The marker body and App author match, but that is not attribution.
        assert observed["hold"]["hold_reason"] == "pull_request_observed_unattributed"
        assert len(gh.read()["pulls"]) == 1  # never created twice
        code, receipt = _stop(f, cid, observed, tmp_path, "close-1", "close", capsys)
        assert code == 0, receipt
        view = local._run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "failed"
        final = _status(f, cid, capsys)["settlement"]
        assert final["status"] == "closed" and final["unresolved_effect"] is True
        assert final["fence"] == "pull_request_observed_unattributed"
        assert final["commit"] == c
        statuses = [(row["kind"], row["status"]) for row in final["hosted"]["effects"]]
        assert statuses == [("push", "applied"), ("pull_request", "uncertain")]
    finally:
        fs.close(f, None)


def test_installed_reused_pr_and_failed_check_end_in_durable_hold(
    runtime, tmp_path, capsys
):
    fs = local._factory_support()
    from millrace_plus.cicd_v2_runtime import V2Home

    f, run, job = _settled(fs, runtime)
    try:
        gh, cid, instance, state_home = _start(f, fs, run, job, tmp_path, capsys)
        view, observed, home = _commit(f, cid, instance, state_home, tmp_path, capsys)
        c = home.read_ref(observed["commit_plan_ref"])["commit"]
        # An exact open same-repository PR appears between the push and the
        # PR freeze; its fresh GET agrees with the unique listed row.
        with gh.edit() as value:
            value["inject_pull"] = {"head_ref": "p03-installed-delivery",
                                    "base_ref": "main"}
        view, observed = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                                  "push-1", "pull_request_requires_operator")
        number = gh.read()["pulls"][0]["number"]
        target = observed["next_basis"]["target"]
        assert (target["mode"], target["reuse_number"]) == ("reuse", number)
        view, observed = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                                  "pr-1", "remote_checks_requires_operator")
        assert len(gh.read()["pulls"]) == 1  # reused, never created
        gh.set_check(c, status="completed", conclusion="failure")
        view, observed = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                                  "checks-1", None)
        assert view["status"] == "failed", local._diagnose(f, cid, view, capsys)
        receipt = observed["settlement"]
        assert receipt["status"] == "held" and receipt["fence"] == "remote_check_failed"
        assert receipt["hosted"]["check"]["check_run"]["conclusion"] == "failure"
        assert receipt["hosted"]["pull_request"]["mode"] == "reuse"
        assert receipt["hosted"]["pull_request"]["number"] == number
        assert observed["state"]["hold_ref"] is not None
        # Reopened after restart: the durable hold blocks new delivery, and a
        # resume keeps the same terminal receipt.
        reopened = cd.load_state(V2Home(f.ci.home), cid)
        assert reopened["settlement_ref"] == observed["state"]["settlement_ref"]
        with pytest.raises(cd.DeliveryError, match="delivery_hold_active"):
            cd._blocking_holds(V2Home(f.ci.home), "8" * 64)
        view = local._run_e(f.public, instance, state_home)
        assert view["status"] == "failed"
        assert _status(f, cid, capsys)["settlement"] == receipt
    finally:
        fs.close(f, None)


def test_installed_late_check_window_closes_into_terminal_hold(
    runtime, tmp_path, capsys
):
    import time

    fs = local._factory_support()
    f, run, job = _settled(fs, runtime)
    try:
        gh, cid, instance, state_home = _start(
            f, fs, run, job, tmp_path, capsys, window=10
        )
        view, observed, home = _commit(f, cid, instance, state_home, tmp_path, capsys)
        view, _ = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                           "push-1", "pull_request_requires_operator")
        view, _ = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                           "pr-1", "remote_checks_requires_operator")
        with gh.edit() as value:
            value["api_mode"] = {"commits": "unavailable"}
        view, observed = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                                  "checks-1", "remote_check_unavailable")
        # The selected check's approved window ends while it is held. A later
        # resume ends in the terminal held path, not a generic node error.
        time.sleep(11)
        view = local._run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "failed", local._diagnose(f, cid, view, capsys)
        receipt = _status(f, cid, capsys)["settlement"]
        assert receipt["status"] == "held"
        assert receipt["fence"] == "remote_check_wait_expired"
        expiry = home.read_ref(receipt["hosted"]["expiry_ref"])
        assert expiry["status"] == "expired" and expiry["kind"] == "remote_checks"
        assert _nodes(instance, state_home).count("inspect_effect") == 0
    finally:
        fs.close(f, None)


def test_installed_undeclared_pre_approval_write_is_a_durable_fence(
    runtime, tmp_path, capsys
):
    fs = local._factory_support()
    from millrace_plus.cicd_v2_runtime import V2Home

    f, run, job = _settled(fs, runtime)
    try:
        # The push basis observation runs the push `prepare` command, which
        # here also writes one undeclared file in H's evidence workspace.
        gh, cid, instance, state_home = _start(
            f, fs, run, job, tmp_path, capsys, rogue={("push", "prepare")}
        )
        from millrace_plus.cicd_v2_runtime import V2Home as Home

        home = Home(f.ci.home)
        view = local._run_e(f.public, instance, state_home)
        observed = _status(f, cid, capsys)
        decision, _ = local._approve(home, observed["state"], observed, tmp_path, "c1")
        assert _decide(f, cid, "c1", "approve_delivery", decision, capsys)[0] == 0
        view = local._run_e(f.public, instance, state_home, run_id=view["id"])
        observed = _status(f, cid, capsys)
        assert observed["hold"]["hold_reason"] == "undeclared_effect_output"
        assert observed["state"]["fence_ref"] is not None
        assert observed["next_basis_ref"] is None
        fence = home.read_ref(observed["state"]["fence_ref"])
        process = home.read_ref(fence["process_ref"])
        assert process["undeclared_outputs"] == ["candidate-delivery/rogue.txt"]
        calls = len(gh.read()["calls"])
        # A resume never observes again past the fence.
        view = local._run_e(f.public, instance, state_home, run_id=view["id"])
        assert (
            _status(f, cid, capsys)["hold"]["hold_reason"] == "undeclared_effect_output"
        )
        assert len(gh.read()["calls"]) == calls
        assert gh.tip(BRANCH) is None
        observed = _status(f, cid, capsys)
        code, receipt = _stop(f, cid, observed, tmp_path, "close-1", "close", capsys)
        assert code == 0, receipt
        view = local._run_e(f.public, instance, state_home, run_id=view["id"])
        assert view["status"] == "failed"
        final = _status(f, cid, capsys)["settlement"]
        assert final["unresolved_effect"] is True
        assert final["fence"] == "undeclared_effect_output"
        with pytest.raises(cd.DeliveryError, match="delivery_hold_active"):
            cd._blocking_holds(V2Home(f.ci.home), "8" * 64)
    finally:
        fs.close(f, None)


def test_installed_pending_check_expires_into_terminal_hold(
    runtime, tmp_path, capsys
):
    fs = local._factory_support()
    f, run, job = _settled(fs, runtime)
    try:
        gh, cid, instance, state_home = _start(
            f, fs, run, job, tmp_path, capsys, window=8
        )
        view, observed, home = _commit(f, cid, instance, state_home, tmp_path, capsys)
        view, _ = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                           "push-1", "pull_request_requires_operator")
        view, _ = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                           "pr-1", "remote_checks_requires_operator")
        view, observed = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                                  "checks-1", None)
        assert view["status"] == "failed", local._diagnose(f, cid, view, capsys)
        receipt = observed["settlement"]
        assert receipt["status"] == "held"
        assert receipt["fence"] == "remote_check_wait_expired"
        expiry = home.read_ref(receipt["hosted"]["expiry_ref"])
        assert expiry["status"] == "expired" and expiry["kind"] == "remote_checks"
        first = observed["waits"][0]
        assert all(
            row["deadline_at"] == first["deadline_at"] for row in observed["waits"]
        )
        assert "wait_effect" in _nodes(instance, state_home)
    finally:
        fs.close(f, None)


def test_installed_inflight_check_inspection_cannot_succeed_after_window(
    runtime, tmp_path, capsys
):
    fs = local._factory_support()
    f, run, job = _settled(fs, runtime)
    try:
        window = 20
        late_success = (
            "gh = fake.FakeGitHub(fake.Path(sys.argv[2]))\n"
            f"gh.set_check(gh.tip({BRANCH!r}), "
            "status='completed', conclusion='success')\n"
            "api = hg.TRANSPORT.api\n"
            "def slow_log(method, path, **kwargs):\n"
            "    reply = api(method, path, **kwargs)\n"
            "    if path.endswith('/logs'):\n"
            f"        fake.time.sleep({window + 2})\n"
            "    return reply\n"
            "hg.TRANSPORT.api = slow_log"
        )
        gh, cid, instance, state_home = _start(
            f, fs, run, job, tmp_path, capsys, window=window,
            before_peer={("remote_checks", "inspect"): late_success},
        )
        view, _, home = _commit(f, cid, instance, state_home, tmp_path, capsys)
        view, _ = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                           "push-1", "pull_request_requires_operator")
        view, _ = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                           "pr-1", "remote_checks_requires_operator")
        view, observed = _advance(f, cid, instance, state_home, view, tmp_path, capsys,
                                  "checks-1", None)
        assert view["status"] == "failed", local._diagnose(f, cid, view, capsys)
        receipt = observed["settlement"]
        assert (receipt["status"], receipt["fence"]) == (
            "held", "remote_check_wait_expired"
        )
        expiry = home.read_ref(receipt["hosted"]["expiry_ref"])
        assert expiry["status"] == "expired"
        inspect = home.read_ref(observed["state"]["delivery_refs"][-1])
        assert inspect["operation"] == "inspect" and inspect["result_ref"] is None
        process = home.read_ref(inspect["process_ref"])
        assert process["status"] == "passed"  # valid late evidence, closed writer
        assert process["diagnostic"] == "remote_check_window_closed"
        assert cd._parse(process["finished_at"]) >= cd._parse(expiry["deadline_at"])
        assert home.read_ref(process["unaccepted_result_ref"])["status"] == "applied"
        assert gh.read()["check_runs"][gh.tip(BRANCH)][0]["conclusion"] == "success"
        nodes = _nodes(instance, state_home)
        assert nodes.count("inspect_effect") == 1
        assert nodes.count("execute_effect") == 4
        view = local._run_e(f.public, instance, state_home)
        assert view["status"] == "failed"
        assert _status(f, cid, capsys)["settlement"] == receipt
        assert _nodes(instance, state_home).count("inspect_effect") == 1
    finally:
        fs.close(f, None)


def test_hosted_graph_is_separate_and_local_identity_is_unchanged():
    assert cd.definition_sha256() == (
        "4cc5b4810384f7cd44c5a557cfe57d74431661c4f4e91d15fb2f5db4aefb1a7e"
    )
    graph = json.loads(cd.hosted_graph_bytes(_policy()))
    node = graph["planes"]["main"]["nodes"]["wait_effect"]
    assert node["invoke"]["timeout_seconds"] == 4
    assert set(node["outcomes"]) == {"DUE", "EXPIRED", "INTERRUPTED"}
    guard = graph["planes"]["main"]["nodes"]["guard_delivery"]["on"]
    assert guard["FREEZE_NEXT"] == {"goto": "freeze_delivery"}
    assert guard["WAIT"] == {"goto": "wait_effect"}
    assert (cd.HOSTED_TEMPLATE / "scripts/step.py").read_bytes() == (
        cd.TEMPLATE / "scripts/step.py"
    ).read_bytes()


def test_state_v1_is_unchanged_and_v2_is_hosted_only():
    base = {
        "format": cd.STATE, "candidate_id": "a" * 64, "input_id": None, "version": 1,
        "phase": "freeze_delivery",
        "admission_ref": {"path": "a.json", "sha256": "1" * 64},
        "execution": {"execution_home": "/e", "instance_id": "i", "state_home": "/s"},
        "basis_ref": None, "delivery_refs": [], "decision_refs": [],
        "applied_decision_ids": [], "hold_ref": None, "settlement_ref": None,
    }
    assert cd.validate_state(base) == base
    with pytest.raises(effects.vr.CicdV2Error):
        cd.validate_state(base | {"next_basis_ref": None})
    v2 = base | {"format": cd.STATE_V2, "local_receipt_ref": None,
                 "next_basis_ref": None, "wait_refs": [], "fence_ref": None}
    assert cd.validate_state(v2) == v2
    with pytest.raises(effects.vr.CicdV2Error):
        cd.validate_state({k: v for k, v in v2.items() if k != "wait_refs"})


def test_hosted_dispositions_never_retry_a_check_or_a_displaced_write():
    class Home:
        def __init__(self, results):
            self.results = results

        def read_ref(self, ref):
            return self.results[ref]

    def rows(*items):
        return [{"operation": op, "status": "accepted", "result_ref": ref}
                for op, ref in items]

    home = Home({
        "pending": {"status": "pending", "diagnostic": "remote_check_missing"},
        "failed": {"status": "uncertain", "diagnostic": "remote_check_failed"},
        "stale": {"status": "uncertain", "diagnostic": "remote_check_stale"},
        "prepared": {"status": "prepared", "diagnostic": None},
        "rejected": {"status": "not_applied", "diagnostic": "push_receiver_rejected"},
        "unsent": {"status": "not_applied", "diagnostic": None},
        "unknown": {"status": "uncertain", "diagnostic": "push_response_unavailable"},
        "third": {"status": "uncertain", "diagnostic": "push_ref_displaced"},
        "applied": {"status": "applied", "diagnostic": None},
    })
    check = rows(("prepare", "prepared"), ("execute", "pending"))
    assert cd._kind_disposition(home, check, "remote_checks") == "wait"
    assert cd._admits(home, check, "remote_checks", "inspect")
    assert not cd._admits(home, check, "remote_checks", "execute")
    assert cd._kind_disposition(
        home, rows(("execute", "failed")), "remote_checks") == "terminal"
    assert cd._kind_disposition(
        home, rows(("execute", "stale")), "remote_checks") == "inspect"
    push = rows(("prepare", "prepared"))
    assert cd._kind_disposition(home, push + rows(("execute", "rejected")),
                                "push") == "displaced"
    # No hosted retry from a missing receipt plus absence.
    assert cd._kind_disposition(home, push + rows(("execute", "unsent")),
                                "push") == "inspect"
    assert cd._kind_disposition(home, push + rows(("execute", "unknown")),
                                "push") == "inspect"
    # A third tip seen after a possible send is never a proven displacement.
    assert cd._kind_disposition(home, push + rows(("execute", "unknown"),
                                                  ("inspect", "third")),
                                "push") == "inspect"
    assert cd._kind_disposition(home, push + rows(("execute", "applied")),
                                "push") == "complete"
    reserved = push + [{"operation": "execute", "status": "reserved",
                        "result_ref": None}]
    assert cd._kind_disposition(home, reserved, "push") == "inspect"


def test_lost_hosted_reply_routes_to_uncertain_without_a_result():
    request = {"delivery_id": "c" * 64, "effect_id": "d" * 64, "operation": "execute",
               "kind": "push"}
    reply = cd.unaccepted_reply(request, None)
    assert reply["status"] == "uncertain"
    assert reply["diagnostic"] == "effect_response_unavailable"
    assert reply["format"] != effects.RESULT  # never retained as a result


@pytest.mark.parametrize("kind", ["push", "pull_request"])
def test_hosted_execute_refusal_holds_without_possible_send(kind):
    class Home:
        def read_ref(self, ref):
            return {"status": ref, "diagnostic": "hosted_controls_changed"}

    home = Home()
    prepare = {"operation": "prepare", "status": "accepted", "result_ref": "prepared"}
    execute = {"operation": "execute", "status": "accepted", "result_ref": "refused"}
    operations = [prepare, execute]
    assert cd._kind_disposition(home, operations, kind) == "held"
    assert not cd._admits(home, operations, kind, "execute")
    assert not cd._admits(home, operations, kind, "inspect")
    operations[-1] = execute | {"result_ref": "uncertain"}
    assert cd._kind_disposition(home, operations, kind) == "inspect"
    operations[-1] = execute | {"status": "observed"}
    assert cd._kind_disposition(home, operations, kind) == "inspect"
