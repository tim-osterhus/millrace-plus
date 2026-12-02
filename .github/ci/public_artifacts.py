"""Verify public registry archives and run isolated installed CLI smoke checks."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile

from release_artifact import PACKAGE, is_digest, names, require, sha256

PEERS = {
    "MILLRACE_TEST_CORE_WHEEL": (
        "millrace_ai-0.23.2-py3-none-any.whl",
        "bc6ccd5a3de66c32d4e9122fa467cae6f01f0fabbb541d8a83893ab40542b41a",
    ),
    "MILLRACE_TEST_CORE_SDIST": (
        "millrace_ai-0.23.2.tar.gz",
        "b1b8123f05ea092aca38d884dc27b853acd41ca6a1ac970842b85645c140315a",
    ),
    "MILLRACE_TEST_OS_PEER_WHEEL": (
        "millrace_os-0.23.2-py3-none-any.whl",
        "643fed8b5cc0fea1d88db35a1e6c2a9f04bbba3eca758721e57fdec5fdceba52",
    ),
    "MILLRACE_TEST_BASELINE_PLUS_WHEEL": (
        "millrace_plus-0.23.0-py3-none-any.whl",
        "5c2025e4f6d592bf4c927d659b4d729e17a62e49bc13f5b380de1b2d6bff480f",
    ),
}
SMOKE_GRAPH = "millrace_plus/workflows/cicd-v2/workflow.json"


def download(package, version, expected, directory, *, exact=False):
    with urlopen(
        f"https://pypi.org/pypi/{package}/{version}/json", timeout=60
    ) as response:
        release = json.load(response)
    require(
        (release["info"]["name"], release["info"]["version"]) == (package, version),
        f"Registry identity mismatch for {package} {version}",
    )
    if exact:
        require(
            sorted(row["filename"] for row in release["urls"]) == sorted(expected),
            f"Unexpected PyPI files for {package} {version}",
        )
    for name, digest in expected.items():
        require(is_digest(digest), f"Invalid expected SHA-256 for {name}")
        match = [row for row in release["urls"] if row["filename"] == name]
        require(len(match) == 1, f"Expected one public registry file for {name}")
        entry = match[0]
        require(
            entry["yanked"] is False and entry["digests"]["sha256"] == digest,
            f"Registry status or SHA-256 mismatch for {name}",
        )
        with urlopen(entry["url"], timeout=60) as response:
            data = response.read()
        require(sha256(data) == digest, f"Downloaded SHA-256 mismatch for {name}")
        (directory / name).write_bytes(data)
        print(f"Verified PyPI {name} (sha256:{digest})")


def download_peers(directory, *, matched_only=False):
    directory.mkdir()
    for package, version, keys in (
        (
            "millrace-ai",
            "0.23.2",
            ("MILLRACE_TEST_CORE_WHEEL", "MILLRACE_TEST_CORE_SDIST"),
        ),
        ("millrace-os", "0.23.2", ("MILLRACE_TEST_OS_PEER_WHEEL",)),
        (PACKAGE, "0.23.0", ("MILLRACE_TEST_BASELINE_PLUS_WHEEL",)),
    ):
        if not matched_only or package != PACKAGE:
            expected = dict(PEERS[key] for key in keys)
            if matched_only and package == "millrace-ai":
                expected.pop(PEERS["MILLRACE_TEST_CORE_SDIST"][0])
            download(package, version, expected, directory)


def smoke(archive, peers, version):
    with TemporaryDirectory(prefix="plus-smoke-") as temp:
        root = Path(temp)
        home = root / "home"
        home.mkdir()
        venv = root / "venv"
        python = venv / "bin/python"
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"PYTHONPATH", "VIRTUAL_ENV"}
        }
        env["HOME"] = str(home)

        def run(*args, capture=False):
            return subprocess.run(
                args, cwd=root, env=env, check=True, text=True, capture_output=capture
            ).stdout

        run("uv", "venv", "--python", "3.12", venv)
        core, os_peer = (
            peers / PEERS[key][0]
            for key in (
                "MILLRACE_TEST_CORE_WHEEL",
                "MILLRACE_TEST_OS_PEER_WHEEL",
            )
        )
        run(
            "uv",
            "pip",
            "install",
            "--python",
            python,
            f"{PACKAGE}[router] @ {archive.as_uri()}",
            core,
            os_peer,
        )
        run("uv", "pip", "check", "--python", python)
        run(
            python,
            "-I",
            "-c",
            """
import sys
from importlib.metadata import version
from pathlib import Path

import millrace, millrace_os, millrace_plus

for package, expected in (
    ("millrace-ai", "0.23.2"),
    ("millrace-os", "0.23.2"),
    ("millrace-plus", sys.argv[1]),
):
    assert version(package) == expected, package
assert millrace_plus.__version__ == sys.argv[1]
assert all(
    Path(module.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    for module in (millrace, millrace_os, millrace_plus)
)
""",
            version,
        )
        run(venv / "bin/millrace", "router", "--help")
        run(venv / "bin/millrace-os", "--help")
        cli = venv / "bin/millrace-plus"
        require(
            "init-delivery" in run(cli, "cicd", "--help", capture=True),
            "Missing CLI command",
        )
        listing = json.loads(run(cli, "catalog", "list", capture=True))
        require(
            any(row["selector"] == "bundled:cicd-v2" for row in listing["templates"]),
            "Missing catalog entry",
        )
        init = json.loads(
            run(cli, "catalog", "init", "bundled:cicd-v2", "cicd", capture=True)
        )
        require(
            init["provenance"]["template_id"] == "bundled:cicd-v2", "Wrong template"
        )
        require(
            init["provenance"]["plus_version"] == version, "Wrong installed version"
        )
        with ZipFile(archive.parent / names(version)[0]) as wheel:
            require(
                wheel.read(SMOKE_GRAPH) == (root / "cicd/workflow.json").read_bytes(),
                "Initialized graph differs from qualified wheel",
            )
        print(f"Clean install and CLI smoke passed for {archive.name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    peers = commands.add_parser("peers")
    peers.add_argument("directory", type=Path)
    peers.add_argument("--matched-only", action="store_true")
    smoke_args = commands.add_parser("smoke")
    smoke_args.add_argument("archive", type=Path)
    smoke_args.add_argument("peers", type=Path)
    smoke_args.add_argument("version")
    published = commands.add_parser("published")
    published.add_argument("directory", type=Path)
    published.add_argument("version")
    published.add_argument("wheel_sha")
    published.add_argument("sdist_sha")
    args = parser.parse_args()
    if args.command == "peers":
        download_peers(args.directory, matched_only=args.matched_only)
    elif args.command == "smoke":
        smoke(args.archive.resolve(), args.peers.resolve(), args.version)
    elif args.command == "published":
        args.directory.mkdir()
        wheel, sdist = names(args.version)
        download(
            PACKAGE,
            args.version,
            {wheel: args.wheel_sha, sdist: args.sdist_sha},
            args.directory,
            exact=True,
        )


if __name__ == "__main__":
    main()
