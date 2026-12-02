"""Check release handoff and exact shard coverage using local fixture data."""

from __future__ import annotations

import copy
import io
import json
import runpy
from pathlib import Path
from zipfile import ZipFile

import pytest

CI = Path(__file__).resolve().parents[2] / ".github/ci"
release = runpy.run_path(str(CI / "release_artifact.py"))
suite = runpy.run_path(str(CI / "matched_suite.py"))


@pytest.fixture
def producer():
    repo = {"id": 7, "full_name": "example/plus"}
    commit = "a" * 40
    branch = "codex/v0.23.4-plus-release"
    workflow = release["WORKFLOW"]
    identity = {
        "package": "millrace-plus",
        "version": "0.23.4",
        "tag": "v0.23.4",
        "commit": commit,
        "repository": repo["full_name"],
        "repository_id": repo["id"],
        "workflow": workflow,
        "event": "push",
        "ref": f"refs/heads/{branch}",
    }
    run = {
        "id": 20,
        "run_attempt": 2,
        "workflow_id": 10,
        "path": f"{workflow}@{branch}",
        "repository": copy.deepcopy(repo),
        "head_repository": copy.deepcopy(repo),
        "event": "push",
        "head_branch": branch,
        "head_sha": commit,
        "status": "completed",
        "conclusion": "success",
    }
    artifact = {
        "id": 30,
        "name": "qualified-plus-attempt-2",
        "expired": False,
        "workflow_run": {
            "id": run["id"],
            "repository_id": repo["id"],
            "head_repository_id": repo["id"],
            "head_branch": branch,
            "head_sha": commit,
        },
    }
    archives = dict(
        zip(release["names"]("0.23.4"), (b"wheel bytes", b"sdist bytes"), strict=True)
    )
    manifest = {
        **identity,
        "run_id": 20,
        "run_attempt": 2,
        "archives": {name: release["sha256"](data) for name, data in archives.items()},
        "coverage": {"cases": 12, "passed": 11, "skipped": 1},
        "inventory_sha256": "1" * 64,
    }
    return identity, run, artifact, manifest, archives


def fixture_api(producer, *, run_count=1, artifact_count=1, changed_attempt=False):
    identity, run, artifact, manifest, archives = producer
    zipped = io.BytesIO()
    with ZipFile(zipped, "w") as bundle:
        for filename, data in archives.items():
            bundle.writestr(filename, data)
        bundle.writestr("qualification.json", json.dumps(manifest))
    data = zipped.getvalue()
    artifact.setdefault("digest", "sha256:" + release["sha256"](data))
    run_calls = 0

    def fetch(path, *, archive=False):
        nonlocal run_calls
        if path == "/actions/workflows/public-ci.yml":
            return {"id": 10, "path": identity["workflow"]}
        if path.startswith("/actions/workflows/10/runs?"):
            assert "branch=codex%2Fv0.23.4-plus-release" in path
            assert f"head_sha={identity['commit']}" in path and "event=push" in path
            run_calls += 1
            if changed_attempt and run_calls > 1:
                return {"total_count": 1, "workflow_runs": [{**run, "run_attempt": 3}]}
            return {"total_count": run_count, "workflow_runs": [run] * run_count}
        if path.startswith("/actions/runs/20/artifacts?"):
            assert "name=qualified-plus-attempt-2" in path
            return {
                "total_count": artifact_count,
                "artifacts": [artifact] * artifact_count,
            }
        assert path == "/actions/artifacts/30/zip" and archive
        return data

    return fetch


def test_resolves_only_the_qualified_pair(producer):
    assert release["resolve_bundle"](producer[0], fixture_api(producer)) == producer[4]


@pytest.mark.parametrize(
    "field,wrong,reason",
    [
        ("head_sha", "b" * 40, "event, ref or commit"),
        ("head_branch", "codex/other", "event, ref or commit"),
        ("event", "pull_request", "event, ref or commit"),
        ("head_repository", {"id": 8, "full_name": "fork/plus"}, "repository"),
        ("workflow_id", 11, "workflow"),
        ("path", ".github/workflows/other.yml", "workflow"),
        ("conclusion", "failure", "successfully"),
        ("status", "in_progress", "successfully"),
    ],
)
def test_rejects_bad_producer_identity(producer, field, wrong, reason):
    producer[1][field] = wrong
    with pytest.raises(ValueError, match=reason):
        release["resolve_bundle"](producer[0], fixture_api(producer))


@pytest.mark.parametrize(
    "kind,count",
    [
        ("run_count", 0),
        ("run_count", 2),
        ("artifact_count", 0),
        ("artifact_count", 2),
    ],
)
def test_rejects_missing_or_ambiguous_evidence(producer, kind, count):
    with pytest.raises(ValueError, match="exactly one"):
        release["resolve_bundle"](producer[0], fixture_api(producer, **{kind: count}))


@pytest.mark.parametrize(
    "field,wrong,reason",
    [
        ("expired", True, "expired"),
        ("name", "qualified-plus-attempt-1", "attempt"),
        ("digest", None, "no SHA-256"),
        ("digest", "sha256:" + "2" * 64, "Actions archive digest"),
    ],
)
def test_rejects_bad_artifact_metadata(producer, field, wrong, reason):
    producer[2][field] = wrong
    with pytest.raises(ValueError, match=reason):
        release["resolve_bundle"](producer[0], fixture_api(producer))


def test_rejects_artifact_from_another_run(producer):
    producer[2]["workflow_run"]["id"] = 21
    with pytest.raises(ValueError, match="belongs to another run"):
        release["resolve_bundle"](producer[0], fixture_api(producer))


def test_rejects_rerun_during_download(producer):
    with pytest.raises(ValueError, match="changed during validation"):
        release["resolve_bundle"](
            producer[0], fixture_api(producer, changed_attempt=True)
        )


@pytest.mark.parametrize("field,wrong", [("run_attempt", 1), ("tag", "v0.23.5")])
def test_rejects_different_manifest_identity(producer, field, wrong):
    producer[3][field] = wrong
    with pytest.raises(ValueError, match="wrong identity"):
        release["resolve_bundle"](producer[0], fixture_api(producer))


def test_rejects_changed_distribution_bytes(producer):
    filename, *_ = producer[4]
    producer[4][filename] += b"changed"
    with pytest.raises(ValueError, match="distribution digest"):
        release["resolve_bundle"](producer[0], fixture_api(producer))


def test_shard_plan_preserves_parametrizations_and_demo_session():
    factory = suite["FACTORY"]
    held = suite["HELD_LAD"]
    main = [
        f"{factory}::test_regular",
        f"{held}[boundary]",
        f"{held}[expiry]",
        f"{held}[next-lad]",
        suite["REAL_EXPIRY"],
        "tests/router/test_lad_workflow.py::test_one",
        "tests/router/test_lad_service_runtime.py::test_one",
        "tests/router/test_lad_service_journeys.py::test_one",
        "tests/router/test_cicd_hosted_delivery.py::test_one",
        "tests/router/test_cli.py::test_one",
    ]
    demo = ["tests/demo/test_cli.py::test_one"]
    shards = suite["assigned"]({"main": main, "demo": demo})
    assert sorted(node for nodes in shards.values() for node in nodes) == sorted(
        main + demo
    )
    assert shards["demo"] == demo
    assert shards["factory-expiry"] == [f"{held}[expiry]", suite["REAL_EXPIRY"]]
    assert shards["factory-next-lad"] == [f"{held}[next-lad]"]
    with pytest.raises(ValueError, match="session collection"):
        suite["assigned"]({"main": main + main[:1], "demo": demo})
    with pytest.raises(ValueError, match="own pytest session"):
        suite["assigned"]({"main": main[:-1] + demo, "demo": main[-1:]})


def report(node, phase, outcome="passed", *, skip=None, xfail=None):
    return {
        "node": node,
        "phase": phase,
        "outcome": outcome,
        "skip": skip,
        "xfail": xfail,
    }


def test_verified_report_requires_the_same_exact_node_and_once_per_phase():
    node = "tests/router/test_cli.py::test_one[exact]"
    rows = [report(node, phase) for phase in ("setup", "call", "teardown")]
    assert suite["verify_reports"]("main", [node], rows) == {
        "cases": 1,
        "passed": 1,
        "skipped": 0,
    }
    with pytest.raises(ValueError, match="1 missing.*1 extra"):
        suite["verify_reports"]("main", [node.replace("exact", "other")], rows)
    with pytest.raises(ValueError, match="duplicate call report"):
        suite["verify_reports"]("main", [node], rows + rows[1:2])
    with pytest.raises(ValueError, match="unexpected outcomes"):
        suite["verify_reports"]("main", [node], rows[:2])
    with pytest.raises(ValueError, match="unexpected xfail"):
        suite["verify_reports"](
            "main", [node], [*rows[:1], {**rows[1], "xfail": "expected"}]
        )


def test_verified_report_checks_skip_reason_and_module():
    one = "tests/router/test_millforge_distribution.py::test_one"
    reason = "Skipped: installed M4 proof requires explicit prebuilt artifact inputs"
    rows = [report(one, "setup", "skipped", skip=reason), report(one, "teardown")]
    assert suite["verify_reports"]("main", [one], rows)["skipped"] == 1
    with pytest.raises(ValueError, match="unexpected skip"):
        suite["verify_reports"]("main", [one], [{**rows[0], "skip": "other"}, rows[1]])
    another = "tests/router/test_cli.py::test_one"
    with pytest.raises(ValueError, match="unexpected skip"):
        suite["verify_reports"](
            "main", [another], [{**row, "node": another} for row in rows]
        )


@pytest.mark.parametrize("publishing", [False, True], ids=["branch", "tag"])
def test_release_context_binds_the_checked_out_commit(
    monkeypatch, producer, publishing
):
    identity, *_ = producer
    commit = identity["commit"]
    version = identity["version"]
    ref = f"refs/tags/v{version}" if publishing else identity["ref"]
    env = {
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": ref,
        "GITHUB_SHA": commit,
        "GITHUB_REPOSITORY": identity["repository"],
        "GITHUB_REPOSITORY_ID": str(identity["repository_id"]),
        "GITHUB_WORKFLOW_REF": f"{identity['repository']}/{identity['workflow']}@{ref}",
        "GITHUB_WORKFLOW_SHA": commit,
    }

    def git(*args):
        return {
            ("rev-parse", "HEAD"): commit,
            ("rev-parse", f"{ref}^{{}}"): commit,
            ("status", "--porcelain", "--untracked-files=all"): "",
        }[args]

    context = release["release_context"]
    monkeypatch.setitem(context.__globals__, "git", git)
    assert context(env, version, publishing=publishing) == identity
    with pytest.raises(ValueError, match="Wrong checkout"):
        context({**env, "GITHUB_SHA": "b" * 40}, version, publishing=publishing)
    with pytest.raises(ValueError, match="Expected refs/"):
        context(
            {**env, "GITHUB_REF": "refs/heads/main"}, version, publishing=publishing
        )
    with pytest.raises(ValueError, match="0.23.4 or newer"):
        context(env, "0.23.3", publishing=publishing)
