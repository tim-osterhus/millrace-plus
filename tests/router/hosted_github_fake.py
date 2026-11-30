"""A deterministic fake GitHub for the v0.23.3 hosted delivery peer.

It replaces only ``cicd_hosted_github.TRANSPORT``: the real peer, classifiers,
pre-push guard and Git commands run unchanged against a local bare "origin"
over the ``file`` protocol. REST state lives in one JSON file that tests
seed and inspect; branch activity is derived from the origin's reflog. No
credential, network or hosted account is used.

Launch a patched peer in a fresh interpreter (as the admitted command) with
``launcher_argv(root, after=...)``; it loads this file by path, so no test path
manipulation is needed.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FULL = "tim-osterhus/millrace-v0233-delivery-qualification"
REPO_ID = 1471238192
OWNER_ID = 7728150
APP_ID = 5962238
INSTALLATION_ID = 186710842
SLUG = "tim-millrace-h0-delivery"
ACTIONS_APP = 15368
CHECK = "Verify exact checkout"
WORKFLOW_ID = 433413185
WORKFLOW_PATH = ".github/workflows/exact-checkout.yml"
RULESETS = [28280013, 28280036, 28280037, 28280206, 28280483, 28280484, 28280485]
_PROBES = [
    "refs/heads/h0-probe-create", "refs/heads/p03-installed-delivery",
    "refs/heads/h0-probe-race-before", "refs/heads/h0-probe-race-after",
]
_RACES = ["refs/heads/h0-probe-race-before", "refs/heads/h0-probe-race-after"]


def _ruleset(rid, target, include, exclude, types, bypass, stamp):
    return {
        "id": rid, "target": target, "enforcement": "active",
        "conditions": {"ref_name": {"include": include, "exclude": exclude}},
        "rules": [{"type": kind} for kind in types],
        "bypass_actors": [
            {"actor_id": actor, "actor_type": "Integration", "bypass_mode": "always"}
            for actor in bypass
        ],
        "updated_at": stamp,
    }


# The operator-verified admin detail shape of the Packet 02 fixture rulesets.
RULESET_DETAILS = [
    _ruleset(28280013, "branch", ["refs/heads/main", "refs/heads/h0-probe-create",
                                  "refs/heads/p03-installed-delivery"], [],
             ["update", "deletion"], [], "2026-11-27T18:41:04.374-10:00"),
    _ruleset(28280036, "branch", ["~ALL"], _PROBES, ["creation"], [],
             "2026-11-27T18:42:08.136-10:00"),
    _ruleset(28280037, "tag", ["~ALL"], [], ["creation"], [],
             "2026-11-27T18:42:08.943-10:00"),
    _ruleset(28280206, "branch", _RACES, [], ["deletion"], [],
             "2026-11-27T18:45:00.000-10:00"),
    _ruleset(28280483, "branch", ["refs/heads/h0-probe-create",
                                  "refs/heads/p03-installed-delivery"], [],
             ["creation"], [APP_ID], "2026-11-27T19:00:00.000-10:00"),
    _ruleset(28280484, "branch", _RACES, [], ["creation"], [APP_ID, 5962248],
             "2026-11-27T19:00:01.000-10:00"),
    _ruleset(28280485, "branch", _RACES, [], ["update"], [APP_ID],
             "2026-11-27T19:00:02.000-10:00"),
]


def controls() -> dict:
    """The admission `hosted.controls` for this fake (complete capture)."""
    return {
        "ruleset_ids": list(RULESETS),
        "effective_rules": {
            "refs/heads/p03-installed-delivery": BRANCH_RULES["p03-installed-delivery"],
            "refs/heads/main": BRANCH_RULES["main"],
        },
        "admin_capture_sha256": "9" * 64,
        "rulesets": [dict(row) for row in RULESET_DETAILS],
    }
BRANCH_RULES = {
    "main": [[28280013, "deletion"], [28280013, "update"], [28280036, "creation"]],
    "p03-installed-delivery": [
        [28280013, "deletion"], [28280013, "update"], [28280483, "creation"]
    ],
}
FAKE_TOKEN = "fake-installation-token-for-offline-tests-only-0000"
GIT_ENV = {
    "PATH": os.defpath, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
}


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def git(git_dir: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "--git-dir=" + str(git_dir), *args], env=GIT_ENV, input=data,
        capture_output=True, check=True,
    ).stdout


class FakeGitHub:
    """Shared fake state: `root/github.json` and `root/origin.git`."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.state_path = root / "github.json"
        self.origin = root / "origin.git"

    # -- setup (test process)

    def create(
        self, *, base_ref: str, parent: str, parent_store: Path | None = None,
        checkout: Path | None = None,
    ) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--quiet", "--bare", "--template=", str(self.origin)],
            env=GIT_ENV, check=True,
        )
        git(self.origin, "config", "core.logAllRefUpdates", "always")
        if checkout is not None:
            # Fetch the checkout's HEAD: read-only for the source workarea.
            git(self.origin, "fetch", "--quiet", "--no-tags", str(checkout),
                "HEAD:" + base_ref)
        else:
            subprocess.run(
                ["git", "--git-dir=" + str(parent_store), "push", "--quiet",
                 str(self.origin), parent + ":" + base_ref],
                env=GIT_ENV, check=True, capture_output=True,
            )
        assert self.tip(base_ref) == parent
        self.write({
            "repository": {"id": REPO_ID, "full_name": FULL, "owner": {"id": OWNER_ID},
                           "private": False, "visibility": "public"},
            "rulesets": [dict(row) for row in RULESET_DETAILS],
            # The scoped App view may omit bypass actors; `updated_at` remains.
            "show_bypass": True,
            "rules": BRANCH_RULES,
            "pulls": [],
            "next_pull": 1,
            "pull_create": "ok",
            "check_runs": {},
            "actions_runs": {},
            "jobs": {},
            "logs": {},
            "activity_available": True,
            "push_actor": SLUG + "[bot]",
            "calls": [],
        })

    def read(self) -> dict[str, Any]:
        return json.loads(self.state_path.read_text())

    def write(self, value: dict[str, Any]) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(value, sort_keys=True))
        os.replace(tmp, self.state_path)

    @contextmanager
    def edit(self):
        with (self.root / "github.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            value = self.read()
            try:
                yield value
            finally:
                # A simulated lost reply still persists what the host applied.
                self.write(value)

    def tip(self, ref: str) -> str | None:
        rows = git(self.origin, "for-each-ref", "--format=%(objectname)", ref)
        return rows.decode().strip() or None

    def set_ref(self, ref: str, oid: str) -> None:
        git(self.origin, "update-ref", ref, oid)

    def add_pull(self, *, head_ref: str, base_ref: str, state: str = "open",
                 title: str = "foreign", body: str = "foreign",
                 author: str = "someone") -> int:
        with self.edit() as value:
            number = value["next_pull"]
            value["next_pull"] += 1
            value["pulls"].append(self._pull(value, number, head_ref, base_ref, title,
                                             body, author, state))
        return number

    def _pull(self, value, number, head_ref, base_ref, title, body, author, state):
        return {
            "id": 9_000_000 + number, "number": number, "node_id": "PR_" + str(number),
            "html_url": "https://github.com/" + FULL + "/pull/" + str(number),
            "state": state, "merged_at": None, "draft": False,
            "title": title, "body": body,
            "user": {"login": author},
            "created_at": _now(),
            "head": {"ref": head_ref, "sha": self.tip("refs/heads/" + head_ref),
                     "repo": {"id": REPO_ID}},
            "base": {"ref": base_ref, "sha": self.tip("refs/heads/" + base_ref),
                     "repo": {"id": REPO_ID}},
        }

    def set_check(self, sha: str, *, status: str, conclusion: str | None = None,
                  marker: str | None = None, app_id: int = ACTIONS_APP,
                  branch: str = "p03-installed-delivery") -> None:
        """One Actions check run (and its run, job and log) for commit `sha`."""
        run_id, job_id, suite = 46_110_497_900, 140_872_717_400, 124_741_091_800
        with self.edit() as value:
            value["check_runs"][sha] = [{
                "id": job_id, "name": CHECK, "head_sha": sha, "status": status,
                "conclusion": conclusion,
                "app": {"id": app_id, "slug": "github-actions"},
                "check_suite": {"id": suite},
                "details_url": "https://github.com/" + FULL + "/actions/runs/"
                + str(run_id) + "/job/" + str(job_id),
            }]
            value["actions_runs"][str(run_id)] = {
                "id": run_id, "run_attempt": 1, "head_sha": sha, "event": "push",
                "workflow_id": WORKFLOW_ID, "path": WORKFLOW_PATH,
                "head_branch": branch, "repository": {"id": REPO_ID},
                "head_repository": {"id": REPO_ID}, "check_suite_id": suite,
                "status": status, "conclusion": conclusion,
            }
            value["jobs"][str(run_id)] = [{
                "id": job_id, "run_id": run_id, "run_attempt": 1, "head_sha": sha,
                "name": CHECK,
                "status": status, "conclusion": conclusion,
                "check_run_url": "https://api.github.com/repos/" + FULL
                + "/check-runs/" + str(job_id),
            }]
            value["logs"][str(job_id)] = (
                "2026-11-28T05:00:00.0000000Z verified_checkout="
                + (marker or sha) + "\n"
            )

    # -- transport (peer process)


class FakeTransport:
    api_base = "https://api.github.com"

    def __init__(self, fake: FakeGitHub) -> None:
        self.fake = fake

    def resolved_url(self, origin: str) -> str:
        assert origin == "https://github.com/" + FULL + ".git", origin
        return "file://" + str(self.fake.origin)

    def protocol_args(self) -> list[str]:
        # Git still receives the admitted HTTPS origin; only this fake rewrites
        # it to the local bare origin over the `file` protocol.
        return [
            "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
            "-c", "url." + self.resolved_url("https://github.com/" + FULL + ".git")
            + ".insteadOf=https://github.com/" + FULL + ".git",
        ]

    def askpass(self) -> bool:
        return False

    def token(self, locator, hosted, scratch, deadline):
        from millrace_plus import cicd_hosted_github as hg

        # The real owner-only locator check runs; nothing is signed.
        hg._owner_only_key(Path(locator["private_key_path"]))
        actor = hosted["actor"]
        return FAKE_TOKEN, {
            "app_id": actor["app_id"], "installation_id": actor["installation_id"],
            "app_slug": actor["app_slug"], "permissions": dict(hg.PERMISSIONS),
            "repository_ids": [hosted["repository"]["id"]],
        }

    def api(self, method, path, *, token, deadline, payload=None, raw=False):
        from millrace_plus import cicd_hosted_github as hg

        if token != FAKE_TOKEN:
            return 401, None
        parsed = urllib.parse.urlsplit(path)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        route = parsed.path.removeprefix("/repos/" + FULL)
        with self.fake.edit() as value:
            value["calls"].append([method, route])
            mode = value.get("api_mode", {}).get(route.split("/")[1] if "/" in route
                                                 else "repo")
            if mode == "timeout":
                raise hg.HostedError("hosted_timeout")
            if mode == "unavailable":
                raise hg.HostedError("hosted_unavailable")
            return self._route(value, method, route, query, payload, raw)

    def _route(self, value, method, route, query, payload, raw):
        from millrace_plus import cicd_hosted_github as hg

        if route == "":
            return 200, value["repository"]
        if route == "/rulesets":
            return 200, [
                {key: row[key] for key in ("id", "enforcement", "updated_at")
                 if key in row}
                for row in value["rulesets"]
            ]
        match = re.fullmatch(r"/rulesets/(\d+)", route)
        if match:
            rows = [row for row in value["rulesets"] if row["id"] == int(match[1])]
            if not rows:
                return 404, None
            row = dict(rows[0])
            if not value["show_bypass"]:
                row.pop("bypass_actors")
            return 200, row
        match = re.fullmatch(r"/rules/branches/(.+)", route)
        if match:
            rows = value["rules"].get(urllib.parse.unquote(match[1]), [])
            return 200, [{"ruleset_id": r[0], "type": r[1]} for r in rows]
        if route == "/pulls" and method == "GET":
            owner, _, branch = query["head"].partition(":")
            inject = value.pop("inject_pull", None)
            if inject is not None:
                # A foreign exact PR appears between the push and the PR freeze.
                number = value["next_pull"]
                value["next_pull"] += 1
                value["pulls"].append(self.fake._pull(
                    value, number, inject["head_ref"], inject["base_ref"],
                    "foreign", "foreign", "someone", "open",
                ))
            rows = [row for row in value["pulls"] if row["head"]["ref"] == branch]
            if query.get("state") != "all":
                rows = [
                    row for row in rows if row["state"] == query.get("state", "open")
                ]
            return 200, rows
        if route == "/pulls" and method == "POST":
            mode = value["pull_create"]
            if mode == "refuse":
                return 422, {"message": "Validation Failed"}
            number = value["next_pull"]
            value["next_pull"] += 1
            row = self.fake._pull(
                value, number, payload["head"], payload["base"], payload["title"],
                payload["body"], SLUG + "[bot]", "open",
            )
            value["pulls"].append(row)
            if mode == "lost":
                raise hg.HostedError("hosted_timeout")
            return 201, row
        match = re.fullmatch(r"/pulls/(\d+)", route)
        if match:
            rows = [row for row in value["pulls"] if row["number"] == int(match[1])]
            return (200, rows[0]) if rows else (404, None)
        match = re.fullmatch(r"/commits/([0-9a-f]+)/check-runs", route)
        if match:
            rows = [
                row for row in value["check_runs"].get(match[1], [])
                if row["name"] == query.get("check_name")
            ]
            return 200, {"total_count": len(rows), "check_runs": rows}
        match = re.fullmatch(r"/actions/runs/(\d+)", route)
        if match:
            row = value["actions_runs"].get(match[1])
            return (200, row) if row else (404, None)
        match = re.fullmatch(r"/actions/runs/(\d+)/attempts/(\d+)/jobs", route)
        if match:
            rows = value["jobs"].get(match[1], [])
            return 200, {"total_count": len(rows), "jobs": rows}
        match = re.fullmatch(r"/actions/jobs/(\d+)/logs", route)
        if match and raw:
            return 302, value["logs"].get(match[1], "").encode()
        if route == "/activity":
            if not value["activity_available"]:
                return 503, None
            return 200, self._activity(value, query["ref"])
        return 404, None

    def _activity(self, value, ref):
        log = self.fake.origin / "logs" / ref
        if not log.exists():
            return []
        rows = []
        for index, line in enumerate(log.read_text().splitlines()):
            meta, _, _ = line.partition("\t")
            old, new, *rest = meta.split(" ")
            stamp = int(rest[-2])
            rows.append({
                "id": 52_206_000_000 + index, "ref": ref, "before": old, "after": new,
                "activity_type": "branch_creation" if set(old) == {"0"} else "push",
                "actor": {"login": value["push_actor"]},
                "timestamp": datetime.fromtimestamp(stamp, UTC).isoformat().replace(
                    "+00:00", "Z"
                ),
            })
        return rows


def install(root: str) -> None:
    from millrace_plus import cicd_hosted_github as hg

    hg.TRANSPORT = FakeTransport(FakeGitHub(Path(root)))


LAUNCHER = (
    "import importlib.util, os, sys\n"
    "spec = importlib.util.spec_from_file_location('hosted_github_fake', sys.argv[1])\n"
    "fake = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(fake)\n"
    "fake.install(sys.argv[2])\n"
    "from millrace_plus import cicd_hosted_github as hg\n"
    "code = hg.main(sys.argv[4:])\n"
    "if sys.argv[3] == 'lose' and code == 0:\n"
    "    os._exit(9)\n"
    "if sys.argv[3] == 'rogue':\n"
    "    from pathlib import Path\n"
    "    nested = Path(sys.argv[4]).parent / 'candidate-delivery' / 'rogue.txt'\n"
    "    nested.write_text('undeclared')\n"
    "sys.exit(code)\n"
)


def launcher_argv(root: Path, *, lose: bool = False, rogue: bool = False) -> list[str]:
    """The admitted fake-peer command: real peer code, fake transport only.

    `lose` drops the reply after the peer finished; `rogue` adds one
    undeclared write in H's evidence workspace after a normal reply.
    """
    mode = "lose" if lose else ("rogue" if rogue else "keep")
    return [
        sys.executable, "-I", "-c", LAUNCHER, str(Path(__file__).resolve()),
        str(root), mode, "{request_file}", "{result_file}",
    ]


def wait_for(predicate, seconds: float = 30.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("condition not reached")
