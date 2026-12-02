"""Bind Plus release distributions to the successful Public CI run that tested them."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import ZipFile

WORKFLOW = ".github/workflows/public-ci.yml"
PACKAGE = "millrace-plus"
MANIFEST = "qualification.json"
MIN_RELEASE = (0, 23, 4)


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def is_digest(value):
    return (
        isinstance(value, str)
        and re.fullmatch("[0-9a-f]{64}", value)
        and value != "0" * 64
    )


def require(condition, message):
    if not condition:
        raise ValueError(message)


def names(version):
    return (
        f"millrace_plus-{version}-py3-none-any.whl",
        f"millrace_plus-{version}.tar.gz",
    )


def version_parts(version):
    require(
        re.fullmatch(
            r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version
        ),
        f"Invalid final release version {version!r}",
    )
    return tuple(map(int, version.split(".")))


def package_version():
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    require(project["name"] == PACKAGE, "Wrong project name")
    version_parts(project["version"])
    return project["version"]


def branch_for(version):
    return f"codex/v{version}-plus-release"


def archive_hashes(directory, version):
    filenames = names(version)
    require(
        {p.name for p in directory.iterdir()} == set(filenames),
        "Invalid distribution set",
    )
    return {name: sha256((directory / name).read_bytes()) for name in filenames}


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def release_context(env, version, *, publishing=False):
    require(
        version_parts(version) >= MIN_RELEASE,
        "Publication requires Plus 0.23.4 or newer",
    )
    require(
        env["GITHUB_EVENT_NAME"] == "push", "Release evidence requires a push event"
    )
    tag = f"v{version}"
    branch = branch_for(version)
    expected_ref = f"refs/tags/{tag}" if publishing else f"refs/heads/{branch}"
    require(env["GITHUB_REF"] == expected_ref, f"Expected {expected_ref}")
    commit = git("rev-parse", "HEAD")
    require(
        re.fullmatch("[0-9a-f]{40}", commit) and commit == env["GITHUB_SHA"],
        "Wrong checkout",
    )
    if publishing:
        require(
            git("rev-parse", expected_ref + "^{}") == commit,
            "Tag does not match checkout",
        )
    else:
        ref = f"{env['GITHUB_REPOSITORY']}/{WORKFLOW}@{expected_ref}"
        require(env["GITHUB_WORKFLOW_REF"] == ref, "Wrong workflow ref")
        require(env["GITHUB_WORKFLOW_SHA"] == commit, "Wrong workflow commit")
        require(
            not git("status", "--porcelain", "--untracked-files=all"),
            "Dirty release source",
        )
    return {
        "package": PACKAGE,
        "version": version,
        "tag": tag,
        "commit": commit,
        "repository": env["GITHUB_REPOSITORY"],
        "repository_id": int(env["GITHUB_REPOSITORY_ID"]),
        "workflow": WORKFLOW,
        "event": "push",
        "ref": f"refs/heads/{branch}",
    }


def artifact_name(attempt):
    return f"qualified-plus-attempt-{attempt}"


def same_repo(repo, identity):
    return (repo["id"], repo["full_name"]) == (
        identity["repository_id"],
        identity["repository"],
    )


def producer_id(run, identity, workflow_id):
    branch = branch_for(identity["version"])
    allowed_paths = {
        WORKFLOW,
        f"{WORKFLOW}@{branch}",
        f"{WORKFLOW}@refs/heads/{branch}",
    }
    require(
        run["workflow_id"] == workflow_id and run["path"] in allowed_paths,
        "Wrong producer workflow",
    )
    require(
        same_repo(run["repository"], identity)
        and same_repo(run["head_repository"], identity),
        "Wrong producer repository",
    )
    require(
        (run["event"], run["head_branch"], run["head_sha"])
        == ("push", branch, identity["commit"]),
        "Wrong producer event, ref or commit",
    )
    require(
        (run["status"], run["conclusion"]) == ("completed", "success"),
        "Producer attempt has not completed successfully",
    )
    run_id, attempt = run["id"], run["run_attempt"]
    require(
        all(type(value) is int and value > 0 for value in (run_id, attempt)),
        "Invalid producer run or attempt",
    )
    return run_id, attempt


def one(response, key):
    rows = response[key]
    require(
        response["total_count"] == 1 and len(rows) == 1, f"Expected exactly one {key}"
    )
    return rows[0]


def select_artifact(artifact, identity):
    require(artifact["expired"] is False, "Qualified release artifact expired")
    require(
        artifact["name"] == artifact_name(identity["run_attempt"]),
        "Wrong artifact attempt",
    )
    run = artifact["workflow_run"]
    require(
        (
            run["id"],
            run["repository_id"],
            run["head_repository_id"],
            run["head_branch"],
            run["head_sha"],
        )
        == (
            identity["run_id"],
            identity["repository_id"],
            identity["repository_id"],
            branch_for(identity["version"]),
            identity["commit"],
        ),
        "Qualified release artifact belongs to another run",
    )
    digest = artifact["digest"]
    require(
        isinstance(digest, str)
        and digest.startswith("sha256:")
        and is_digest(digest[7:]),
        "Qualified artifact has no SHA-256 digest",
    )
    require(type(artifact["id"]) is int and artifact["id"] > 0, "Wrong artifact ID")
    return artifact["id"], digest[7:]


def parse_manifest(pairs):
    result = {}
    for name, value in pairs:
        require(name not in result, f"Duplicate manifest field {name}")
        result[name] = value
    return result


def validate_manifest(manifest, identity):
    require(
        manifest.keys()
        == identity.keys() | {"archives", "coverage", "inventory_sha256"}
        and all(
            type(manifest[field]) is type(value) and manifest[field] == value
            for field, value in identity.items()
        ),
        "Qualification manifest has the wrong identity",
    )
    archives = manifest["archives"]
    require(
        archives.keys() == set(names(identity["version"])), "Invalid manifest file set"
    )
    require(
        all(is_digest(digest) for digest in archives.values()),
        "Unfrozen archive digest",
    )
    require(is_digest(manifest["inventory_sha256"]), "Invalid test inventory digest")
    coverage = manifest["coverage"]
    require(
        coverage.keys() == {"cases", "passed", "skipped"}, "Invalid coverage fields"
    )
    for key in ("cases", "passed", "skipped"):
        require(
            type(coverage[key]) is int and coverage[key] >= 0, f"Invalid {key} coverage"
        )
    require(
        coverage["cases"] == coverage["passed"] + coverage["skipped"]
        and coverage["passed"] > 0,
        "Invalid matched-suite coverage",
    )
    return archives


def checked_bundle(raw, expected_digest, identity):
    require(sha256(raw) == expected_digest, "Qualified Actions archive digest mismatch")
    with ZipFile(io.BytesIO(raw)) as bundle:
        members = (*names(identity["version"]), MANIFEST)
        require(
            sorted(bundle.namelist()) == sorted(members), "Invalid qualification bundle"
        )
        manifest = json.loads(bundle.read(MANIFEST), object_pairs_hook=parse_manifest)
        expected = validate_manifest(manifest, identity)
        files = {name: bundle.read(name) for name in expected}
    require(
        {name: sha256(data) for name, data in files.items()} == expected,
        "Qualified distribution digest mismatch",
    )
    return files


def fetch_github(env, path, *, archive=False):
    request = Request(f"https://api.github.com/repos/{env['GITHUB_REPOSITORY']}{path}")
    # Artifact downloads redirect to short-lived object storage. Send the
    # repository token only on the initial GitHub API request.
    request.add_unredirected_header("Authorization", f"Bearer {env['GH_TOKEN']}")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    request.add_header("Accept", "application/vnd.github+json")
    with urlopen(request, timeout=60) as response:
        return response.read() if archive else json.load(response)


def resolve_bundle(identity, fetch):
    workflow = fetch(f"/actions/workflows/{Path(WORKFLOW).name}")
    require(workflow["path"] == WORKFLOW, "Wrong registered producer workflow")
    workflow_id = workflow["id"]
    query = urlencode(
        {
            "branch": branch_for(identity["version"]),
            "event": "push",
            "head_sha": identity["commit"],
            "per_page": 100,
        }
    )
    runs = f"/actions/workflows/{workflow_id}/runs?{query}"
    run_id, attempt = producer_id(
        one(fetch(runs), "workflow_runs"), identity, workflow_id
    )
    identity = {**identity, "run_id": run_id, "run_attempt": attempt}
    query = urlencode({"name": artifact_name(attempt), "per_page": 100})
    artifact = one(fetch(f"/actions/runs/{run_id}/artifacts?{query}"), "artifacts")
    artifact_id, digest = select_artifact(artifact, identity)
    files = checked_bundle(
        fetch(f"/actions/artifacts/{artifact_id}/zip", archive=True), digest, identity
    )
    # Re-read the selection in case a rerun or a second push started during download.
    require(
        producer_id(one(fetch(runs), "workflow_runs"), identity, workflow_id)
        == (run_id, attempt),
        "Producer attempt changed during validation",
    )
    print(
        f"Qualified Public CI run {run_id} attempt {attempt}, "
        f"artifact {artifact_id} (sha256:{digest})"
    )
    return files


def pack(version, dist, prepared, inventory, coverage, output):
    identity = release_context(os.environ, version)
    identity["run_id"] = int(os.environ["GITHUB_RUN_ID"])
    identity["run_attempt"] = int(os.environ["GITHUB_RUN_ATTEMPT"])
    approved = archive_hashes(dist, version)
    require(
        json.loads(prepared.read_text()) == approved,
        "Build changed after qualification",
    )
    summary = json.loads(coverage.read_text())
    manifest = {
        **identity,
        "archives": approved,
        "coverage": {
            key: sum(row[key] for row in summary.values())
            for key in ("cases", "passed", "skipped")
        },
        "inventory_sha256": sha256(inventory.read_bytes()),
    }
    validate_manifest(manifest, identity)
    output.mkdir()
    for name in approved:
        shutil.copyfile(dist / name, output / name)
    (output / MANIFEST).write_text(
        json.dumps(manifest, sort_keys=True, indent=2) + "\n"
    )


def resolve(version, output):
    env = os.environ
    identity = release_context(env, version, publishing=True)
    files = resolve_bundle(
        identity, lambda *args, **kwargs: fetch_github(env, *args, **kwargs)
    )
    output.mkdir()
    for name, data in files.items():
        (output / name).write_bytes(data)
    with Path(env["GITHUB_OUTPUT"]).open("a") as stream:
        wheel, sdist = names(version)
        for key, value in {
            "version": version,
            "wheel": wheel,
            "sdist": sdist,
            "wheel_sha": sha256(files[wheel]),
            "sdist_sha": sha256(files[sdist]),
        }.items():
            print(f"{key}={value}", file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version")
    commands.add_parser("candidate")
    for name, fields in {
        "hashes": ("dist",),
        "pack": ("dist", "prepared", "inventory", "coverage", "output"),
        "resolve": ("output",),
    }.items():
        cmd = commands.add_parser(name)
        for field in fields:
            cmd.add_argument(field, type=Path)
    args = parser.parse_args()
    version = package_version()
    if args.command == "version":
        print(version)
    elif args.command == "candidate":
        candidate = (
            version_parts(version) >= MIN_RELEASE
            and os.environ["GITHUB_EVENT_NAME"] == "push"
            and os.environ["GITHUB_REF"] == f"refs/heads/{branch_for(version)}"
        )
        print(f"candidate={str(candidate).lower()}")
    elif args.command == "hashes":
        print(json.dumps(archive_hashes(args.dist, version), sort_keys=True))
    elif args.command == "pack":
        pack(
            version,
            args.dist,
            args.prepared,
            args.inventory,
            args.coverage,
            args.output,
        )
    elif args.command == "resolve":
        resolve(version, args.output)


if __name__ == "__main__":
    main()
