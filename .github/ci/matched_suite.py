"""Plan and verify the matched public pytest suite across independent runners."""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from collections import Counter
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

SESSIONS = {
    "main": [
        "tests/router",
        "tests/test_package_metadata.py",
        "tests/test_public_package_boundary.py",
        "tests/test_agent_skill_assets.py",
        "tests/test_public_test_support_boundary.py",
    ],
    "demo": ["tests/demo"],
}
FACTORY = "tests/router/test_factory_journeys.py"
HELD_LAD = (
    f"{FACTORY}::test_held_lad_retains_parent_joins_across_operator_and_idle_expiry"
)
REAL_EXPIRY = (
    f"{FACTORY}::test_lad_then_expired_os_observations_allow_next_job_and_normal_stop"
)

# Groups use per-file wall times from the two successful 0.23.3 CI logs.
# The Factory module alone took 68–79 minutes, so it is split by test ID.
SHARD_FILES = {
    "factory": {FACTORY},
    "factory-expiry": set(),
    "factory-next-lad": set(),
    "lad-workflow": {"tests/router/test_lad_workflow.py"},
    "lad-service": {
        "tests/router/test_lad_service_runtime.py",
        "tests/router/test_lad_engineering_feedback.py",
    },
    "lad-journeys": {
        "tests/router/test_lad_service_journeys.py",
        "tests/router/test_cicd_effects_workflow.py",
    },
    "cicd-hosted": {
        "tests/router/test_cicd_hosted_delivery.py",
        "tests/router/test_cicd_v2_recovery.py",
    },
    "main": set(),
    "demo": set(),
}
ALLOWED_SKIPS = {
    "test_paperclip_plugin": ("task-owned pinned Node/loader profile is unavailable",),
    "test_lad_compatibility": (
        "Exact retained old Core inputs required for v7 integration",
    ),
    "test_cicd_push_workflow": ("requires the admitted B0 receiver on omarchy-1",),
    "test_forge_distribution": (
        "no real CPython 3.11 available",
        "unrun: no admitted artifact manifest named by",
    ),
    "test_forge_responses": (
        "could not import 'forge'",
        "this case requires the pinned Forge SDK",
    ),
    "test_millforge_configuration": (
        "public digest vectors require explicit Millforge and Node",
    ),
    "test_millforge_distribution": (
        "installed M4 proof requires explicit prebuilt artifact inputs",
    ),
}


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")


def read_json(path):
    return json.loads(path.read_text())


def require_exact(expected, actual, context):
    expected_counts = Counter(iter(expected))
    actual_counts = Counter(iter(actual))
    if expected_counts != actual_counts:
        missing = list((expected_counts - actual_counts).elements())
        extra = list((actual_counts - expected_counts).elements())
        raise ValueError(
            f"{context}: {len(missing)} missing {missing[:5]}, "
            f"{len(extra)} extra {extra[:5]}"
        )


def shard_for(node):
    filename = node.split("::", 1)[0]
    if filename.startswith("tests/demo/"):
        return "demo"
    if node == f"{HELD_LAD}[next-lad]":
        return "factory-next-lad"
    if node in {REAL_EXPIRY, f"{HELD_LAD}[expiry]"}:
        return "factory-expiry"
    return next(
        (shard for shard, files in SHARD_FILES.items() if filename in files), "main"
    )


class Suite:
    def __init__(self, selected=None):
        self.selected = None if selected is None else set(selected)
        self.collected = []
        self.reports = []

    def pytest_collection_modifyitems(self, config, items):
        if self.selected is not None:
            deselected = [item for item in items if item.nodeid not in self.selected]
            items[:] = [item for item in items if item.nodeid in self.selected]
            config.hook.pytest_deselected(items=deselected)

    def pytest_collection_finish(self, session):
        self.collected = [item.nodeid for item in session.items]

    def pytest_runtest_logreport(self, report):
        reason = None
        if report.skipped:
            reason = (
                report.longrepr[-1]
                if isinstance(report.longrepr, tuple)
                else str(report.longrepr)
            )
        self.reports.append(
            {
                "node": report.nodeid,
                "phase": report.when,
                "outcome": report.outcome,
                "skip": reason,
                "xfail": getattr(report, "wasxfail", None),
                "seconds": report.duration,
            }
        )


def check_installed_origins(stage):
    environment = Path(sys.prefix).resolve()
    for package in ("millrace", "millrace_os", "millrace_plus"):
        spec = find_spec(package)
        if spec is None or not spec.origin:
            raise ValueError(f"Missing installed {package}")
        if not Path(spec.origin).resolve().is_relative_to(environment):
            raise ValueError(
                f"{package} is outside the matched environment: {spec.origin}"
            )
        print(f"Matched {package} ({stage}): {spec.origin}")


def run_pytest(suite, args):
    import pytest

    check_installed_origins("before pytest")
    code = pytest.main(["-o", "pythonpath=", *args], plugins=[suite])
    if code:
        raise SystemExit(code)
    check_installed_origins("after pytest")


def collect(session, output):
    with Path("pyproject.toml").open("rb") as file:
        paths = tomllib.load(file)["tool"]["pytest"]["ini_options"]["testpaths"]
    require_exact(paths, SESSIONS["main"] + SESSIONS["demo"], "configured testpaths")
    suite = Suite()
    run_pytest(suite, ["-q", "--collect-only", *SESSIONS[session]])
    if not suite.collected:
        raise ValueError(f"Empty {session} collection")
    write_json(output, suite.collected)


def assigned(plan):
    nodes = plan["main"] + plan["demo"]
    require_exact(set(nodes), nodes, "session collection")
    if not plan["main"] or not plan["demo"]:
        raise ValueError("Both collection sessions must contain cases")
    if any(shard_for(node) == "demo" for node in plan["main"]) or any(
        shard_for(node) != "demo" for node in plan["demo"]
    ):
        raise ValueError("Demo cases must use their own pytest session")
    by_shard = {name: [] for name in SHARD_FILES}
    for node in nodes:
        by_shard[shard_for(node)].append(node)
    if any(not ids for ids in by_shard.values()):
        raise ValueError("Every configured shard must contain cases")
    return by_shard


def plan(main, demo, output):
    value = {"main": read_json(main), "demo": read_json(demo)}
    for name, nodes in assigned(value).items():
        print(f"{name}: {len(nodes)} cases")
    write_json(output, value)


def run_shard(shard, plan_path, output):
    nodes = assigned(read_json(plan_path))[shard]
    files = dict.fromkeys(node.split("::", 1)[0] for node in nodes)
    suite = Suite(nodes)
    # Socket fixtures need a short AF_UNIX path. The runner owns this directory.
    with TemporaryDirectory(prefix="mp.", dir="/tmp") as base:
        run_pytest(
            suite,
            [
                "-x",
                "-v",
                "-ra",
                "--durations=15",
                f"--basetemp={base}/t",
                *files,
            ],
        )
    require_exact(nodes, suite.collected, f"{shard} selection")
    write_json(output, suite.reports)


def verify_reports(name, expected, reports):
    phases = {}
    for report in reports:
        node, phase = report["node"], report["phase"]
        steps = phases.setdefault(node, {})
        if phase in steps:
            raise ValueError(f"{name}: duplicate {phase} report for {node}")
        if report["xfail"] is not None:
            raise ValueError(f"{name}: unexpected xfail or xpass for {node}")
        steps[phase] = report
    require_exact(expected, phases, f"{name} execution")
    skipped = 0
    for node, steps in phases.items():
        outcomes = {phase: step["outcome"] for phase, step in steps.items()}
        if outcomes == {"setup": "passed", "call": "passed", "teardown": "passed"}:
            continue
        if outcomes == {"setup": "skipped", "teardown": "passed"}:
            reason = steps["setup"]["skip"]
        elif outcomes == {"setup": "passed", "call": "skipped", "teardown": "passed"}:
            reason = steps["call"]["skip"]
        else:
            raise ValueError(f"{name}: unexpected outcomes {outcomes} for {node}")
        path = Path(node.split("::", 1)[0])
        allowed = (
            ALLOWED_SKIPS.get(path.stem, ())
            if path.parent == Path("tests/router")
            else ()
        )
        if not isinstance(reason, str) or not any(entry in reason for entry in allowed):
            raise ValueError(f"{name}: unexpected skip {node}: {reason}")
        skipped += 1
    return {
        "cases": len(expected),
        "passed": len(expected) - skipped,
        "skipped": skipped,
    }


def audit(plan_path, reports_dir, output):
    shards = assigned(read_json(plan_path))
    require_exact(
        (f"{name}.json" for name in shards),
        (path.name for path in reports_dir.iterdir()),
        "shard reports",
    )
    summary = {}
    for name, nodes in shards.items():
        summary[name] = verify_reports(
            name, nodes, read_json(reports_dir / f"{name}.json")
        )
        print(f"{name}: {summary[name]}")
    total = {key: sum(row[key] for row in summary.values())
             for key in ("cases", "passed", "skipped")}
    print(f"Matched inventory: {total}")
    write_json(output, summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collect_args = commands.add_parser("collect")
    collect_args.add_argument("session", choices=SESSIONS)
    collect_args.add_argument("output", type=Path)
    plan_args = commands.add_parser("plan")
    for field in ("main", "demo", "output"):
        plan_args.add_argument(field, type=Path)
    shard_args = commands.add_parser("run")
    shard_args.add_argument("shard", choices=SHARD_FILES)
    shard_args.add_argument("plan", type=Path)
    shard_args.add_argument("output", type=Path)
    audit_args = commands.add_parser("audit")
    for field in ("plan", "reports", "output"):
        audit_args.add_argument(field, type=Path)
    args = parser.parse_args()
    if args.command == "collect":
        collect(args.session, args.output)
    elif args.command == "plan":
        plan(args.main, args.demo, args.output)
    elif args.command == "run":
        run_shard(args.shard, args.plan, args.output)
    elif args.command == "audit":
        audit(args.plan, args.reports, args.output)


if __name__ == "__main__":
    main()
