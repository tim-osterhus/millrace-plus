"""Captured agy planning, strict terminal framing and owned-process dispatch."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from millrace.router.execution import (
    AdapterConfiguration,
    CompletionFacts,
    InvocationRequest,
    RouterError,
)
from plus_support import create_instance, start_run, store_path

from millrace_plus.router import antigravity as agy
from millrace_plus.router import control
from millrace_plus.router.resolver import resolve_adapter

SESSION = "a8719faf-ae1b-41a3-aa9e-04947fccbc46"
RESPONSE = '{"outcome":"READY","summary":"done","refs":[]}\n'
PROFILE = {"format": agy.PROFILE_FORMAT, "model": agy.MODEL}
INIT = {
    "event": "init",
    "conversation_id": SESSION,
    "init": {"model": agy.MODEL, "permission_mode": agy.PERMISSION_MODE},
}
STEP = {
    "event": "step_update",
    "step_update": {"conversation_id": SESSION, "tool_info": {"output": "trace"}},
}
RESULT = {
    "event": "result",
    "result": {"status": "SUCCESS", "response": RESPONSE, "conversation_id": SESSION},
}


def wire(*events):
    return b"\n".join(json.dumps(event).encode() for event in events) + b"\n"


def profile_bytes(pin=None):
    selected = {} if pin is None else {"antigravity_version": pin}
    return json.dumps({**PROFILE, **selected}).encode()


def invocation(root, executable="/absent/agy", pin=None):
    return InvocationRequest(
        "1" * 32,
        "main",
        "review",
        "revision",
        "native",
        agy.ADAPTER_ID,
        agy.ADAPTER_CONTRACT,
        executable,
        {"profile": "agy.json"},
        {"prompt": "task.txt"},
        {},
        {},
        {},
        {},
        {
            "agy.json": profile_bytes(pin),
            "task.txt": b"/do-not-expand\nReview.",
        },
        {},
        (),
        ("READY",),
        "json-v1",
        root,
        root / "invocation",
    )


def test_resolver_captured_prompt_and_exact_binding(tmp_path):
    adapter = resolve_adapter(agy.ADAPTER_ID, agy.ADAPTER_CONTRACT)
    req = invocation(tmp_path)
    adapter.validate_configuration(
        AdapterConfiguration(
            req.adapter_id,
            req.adapter_contract,
            {"native": req.binding_config},
            {("main", "review"): ("native", req.node_config)},
            {},
            {},
            {"main": {}},
            req.files,
            {},
            (),
        )
    )
    plan = adapter.plan(req)
    assert plan == adapter.plan(req)
    assert plan.argv == (req.executable, *agy.ARGS)
    assert plan.argv[1:3] == ("--model", "gemini-4-neon-high")
    assert plan.settings["effective"] == {
        "model": agy.MODEL,
        "reasoning_effort": "high",
    }
    assert "/do-not-expand" not in " ".join(plan.argv)
    stdin = plan.generated_controls[agy.INPUT_NAME]
    assert stdin.count(b"\n") == 1
    message = json.loads(stdin)
    assert message["event"] == "user"
    assert message["message"]["content"].startswith("Millrace invocation instructions.")
    assert "/do-not-expand\nReview." in message["message"]["content"]
    assert '["READY"]' in message["message"]["content"]

    for invalid in (
        replace(req, node_config={"prompt": "task.txt", "model": "substitution"}),
        replace(req, environment_names=("GEMINI_API_KEY",)),
        replace(
            req,
            files={
                **req.files,
                "agy.json": json.dumps({**PROFILE, "model": "substitution"}).encode(),
            },
        ),
    ):
        with pytest.raises(RouterError):
            adapter.plan(invalid)


def test_profile_without_a_version_keeps_its_original_plan(tmp_path):
    """Core plans again on every store reload, so these values cannot move."""
    adapter = agy.AntigravityPrintAdapter()
    plan = adapter.plan(invocation(tmp_path))
    assert plan.argv == (
        "/absent/agy",
        "--model",
        "gemini-4-neon-high",
        "--dangerously-skip-permissions",
        "--settings",
        '{"agentMode":"","enableTerminalSandbox":false,"allowNonWorkspaceAccess":true}',
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
    )
    assert plan.details == {
        "expected_version": "1.6.2",
        "workspace": str(tmp_path),
        "profile_path": "agy.json",
        "profile_sha256": (
            "2478500d60ba70c86518f15cd073ad8831e668e8bfec5f7a864f8e9144ac1989"
        ),
        "prompt_source": "task.txt",
        "prompt_source_sha256": agy.digest(b"/do-not-expand\nReview."),
        "stdin_sha256": agy.digest(plan.generated_controls[agy.INPUT_NAME]),
    }
    # A pin changes only the expected version and the captured profile's digest.
    for pin in agy.AGY_VERSIONS:
        assert adapter.plan(invocation(tmp_path, pin=pin)) == replace(
            plan,
            details={
                **plan.details,
                "expected_version": pin,
                "profile_sha256": agy.digest(profile_bytes(pin)),
            },
        )


@pytest.mark.parametrize(
    "pin",
    ["", "1.6", "1.6.1", "1.6.3", "1.6.5", "1.6.4\n", " 1.6.4", "v1.6.4", ">=1.6.2"]
    + [False, 1.6, ["1.6.4"], {"1.6.4": 1}],
)
def test_unlisted_or_malformed_version_pin_is_refused(tmp_path, pin):
    adapter = agy.AntigravityPrintAdapter()
    with pytest.raises(RouterError, match="unsupported_antigravity_version"):
        adapter.plan(invocation(tmp_path, pin=pin))
    plan = adapter.plan(invocation(tmp_path))
    changed = replace(plan, details={**plan.details, "expected_version": pin})
    with pytest.raises(RouterError, match="invalid_launch_plan"):
        agy._launch(changed)


def test_null_version_pin_and_unknown_profile_field_are_refused(tmp_path):
    adapter = agy.AntigravityPrintAdapter()
    req = invocation(tmp_path)
    for extra, code in (
        ({"antigravity_version": None}, "unsupported_antigravity_version"),
        ({"agy_version": "1.6.4"}, "invalid_fields"),
    ):
        raw = json.dumps({**PROFILE, **extra}).encode()
        with pytest.raises(RouterError) as error:
            adapter.plan(replace(req, files={**req.files, "agy.json": raw}))
        assert error.value.code == code


def test_native_stream_selects_exact_terminal_response():
    assert agy._terminal(wire(INIT, STEP, RESULT)) == (SESSION, RESPONSE.encode())


@pytest.mark.parametrize(
    "events,code",
    [
        ((INIT, STEP), "antigravity_missing_result"),
        ((RESULT,), "antigravity_invalid_stream"),
        ((INIT, RESULT, STEP), "antigravity_invalid_stream"),
        ((INIT, RESULT, RESULT), "antigravity_invalid_stream"),
        (
            (INIT, STEP, {**RESULT, "result": {**RESULT["result"], "status": "ERROR"}}),
            "antigravity_native_result_failed",
        ),
        (
            (
                INIT,
                {**RESULT, "result": {**RESULT["result"], "conversation_id": "other"}},
            ),
            "antigravity_invalid_stream",
        ),
        (
            ({**INIT, "init": {**INIT["init"], "model": "different"}}, RESULT),
            "antigravity_model_mismatch",
        ),
        (
            (
                {**INIT, "init": {**INIT["init"], "permission_mode": "request-review"}},
                RESULT,
            ),
            "antigravity_permission_mismatch",
        ),
    ],
)
def test_native_stream_refuses_ambiguous_or_failed_turns(events, code):
    with pytest.raises(RouterError, match=code):
        agy._terminal(wire(*events))


@pytest.mark.skipif(sys.platform != "linux", reason="the pinned native route is Linux")
@pytest.mark.parametrize(
    "pin,version,returncode,expected",
    [
        (None, "1.6.2", 0, "completed"),
        (None, "1.6.1", 0, "antigravity_version_mismatch"),
        (None, "1.6.4", 0, "antigravity_version_mismatch"),
        (None, "1.6.2", 1, "antigravity_nonzero_exit"),
        ("1.6.2", "1.6.2", 0, "completed"),
        ("1.6.4", "1.6.4", 0, "completed"),
        ("1.6.4", "1.6.2", 0, "antigravity_version_mismatch"),
        ("1.6.4", "1.6.5", 0, "antigravity_version_mismatch"),
        ("1.6.4", "1.6.4 ", 0, "antigravity_version_mismatch"),
        ("1.6.4", "agy 1.6.4", 0, "antigravity_version_mismatch"),
        ("1.6.4", "1.6.4\n", 0, "antigravity_version_mismatch"),
        ("1.6.4", "", 0, "antigravity_version_mismatch"),
        ("1.6.4", "1.6.4", 1, "antigravity_nonzero_exit"),
    ],
)
def test_owned_process_version_gate_and_terminal_exit(
    tmp_path, pin, version, returncode, expected
):
    executable = tmp_path / "fake-agy"
    stdin_capture = tmp_path / "stdin.jsonl"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        "if sys.argv[1:] == ['--version']:\n"
        f"    print({version!r})\n"
        "    raise SystemExit(0)\n"
        f"assert tuple(sys.argv[1:]) == {agy.ARGS!r}\n"
        f"Path({str(stdin_capture)!r}).write_bytes(sys.stdin.buffer.read())\n"
        "print('native private diagnostics', file=sys.stderr)\n"
        f"sys.stdout.buffer.write({wire(INIT, STEP, RESULT)!r})\n"
        f"raise SystemExit({returncode})\n"
    )
    executable.chmod(0o700)
    adapter = agy.AntigravityPrintAdapter()
    plan = adapter.plan(invocation(tmp_path, str(executable), pin))
    pids = []
    result = adapter.invoke(
        plan,
        cwd=tmp_path,
        env={},
        deadline=time.time() + 5,
        poll=lambda: False,
        on_started=pids.append,
    )
    completion = CompletionFacts(
        plan.invocation_id,
        pids[0] if pids else None,
        result.stdout,
        result.stderr,
        result.classification,
        result.writer_state,
        result.diagnostic,
        result.exit_code,
        result.adapter_evidence,
        "adapter",
    )
    adapter.validate_completion(plan, completion)
    assert b"native private diagnostics" not in completion.stderr
    assert result.writer_state == "stopped"
    if expected == "completed":
        assert result.classification == "completed"
        assert result.stdout == RESPONSE.encode()
        assert stdin_capture.read_bytes() == plan.generated_controls[agy.INPUT_NAME]
        with pytest.raises(RouterError, match="completion_integrity"):
            adapter.validate_completion(plan, replace(completion, stdout=b"injected"))
    else:
        assert result.diagnostic == expected
        assert result.stdout == b""
    mismatch = expected == "antigravity_version_mismatch"
    assert stdin_capture.exists() is not mismatch
    observed = result.adapter_evidence["observed_version"]
    assert observed == (None if mismatch else pin or "1.6.2")


def completed(plan, result, pids):
    return CompletionFacts(
        plan.invocation_id,
        pids[0] if pids else None,
        result.stdout,
        result.stderr,
        result.classification,
        result.writer_state,
        result.diagnostic,
        result.exit_code,
        result.adapter_evidence,
        "adapter",
    )


@pytest.fixture(params=[None, "1.6.4"], ids=["default", "pinned"])
def dispatch(tmp_path, monkeypatch, request):
    """Run a fake agy that records its cwd and environment for both processes."""
    monkeypatch.setattr(agy, "sys", SimpleNamespace(platform="linux"))
    pin = request.param
    version = pin or "1.6.2"
    executable = tmp_path / "fake-agy"
    seen, script = tmp_path / "seen.jsonl", tmp_path / "script.py"
    script.write_text("")
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "probe = sys.argv[1:] == ['--version']\n"
        f"with open({str(seen)!r}, 'a') as log:\n"
        "    log.write(json.dumps([os.getcwd(), dict(os.environ)]) + '\\n')\n"
        f"exec(Path({str(script)!r}).read_text())\n"
        "if probe:\n"
        f"    print({version!r})\n"
        "    raise SystemExit(0)\n"
        "sys.stdin.buffer.read()\n"
        f"sys.stdout.buffer.write({wire(INIT, STEP, RESULT)!r})\n"
    )
    executable.chmod(0o700)
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    adapter = agy.AntigravityPrintAdapter()
    plan = adapter.plan(invocation(workspace, str(executable), pin))

    def run(cwd, env, *, deadline=10, poll=lambda: False):
        pids = []
        result = adapter.invoke(
            plan,
            cwd=cwd,
            env=env,
            deadline=time.time() + deadline,
            poll=poll,
            on_started=pids.append,
        )
        completion = completed(plan, result, pids)
        adapter.validate_completion(plan, completion)
        records = seen.read_text().splitlines() if seen.exists() else []
        return completion, [json.loads(line) for line in records]

    return SimpleNamespace(
        run=run,
        adapter=adapter,
        plan=plan,
        version=version,
        workspace=workspace,
        executable=executable,
        script=script,
    )


def test_node_cwd_beneath_the_workspace_is_honored(dispatch):
    completion, seen = dispatch.run(dispatch.workspace / "src", {})
    assert completion.transport == "completed"
    assert [cwd for cwd, _ in seen] == [str(dispatch.workspace / "src")] * 2


def test_cwd_outside_the_workspace_stops_before_any_process(dispatch):
    completion, seen = dispatch.run(dispatch.workspace.parent, {})
    assert completion.diagnostic == "antigravity_invalid_cwd"
    assert (completion.pid, completion.writer_state, seen) == (None, "stopped", [])


@pytest.mark.parametrize("escape", ["parent", "symlink"])
def test_lexically_contained_cwd_must_be_physically_contained(dispatch, escape):
    other = dispatch.workspace.parent / "other"
    other.mkdir()
    link = dispatch.workspace / "link"
    link.symlink_to(other)
    cwd = {"parent": dispatch.workspace / "../other", "symlink": link}[escape]
    completion, seen = dispatch.run(cwd, {})
    assert completion.diagnostic == "antigravity_invalid_cwd"
    assert (completion.pid, completion.writer_state, seen) == (None, "stopped", [])


@pytest.mark.parametrize("replaced", ["cwd", "workspace"])
def test_directory_replaced_during_the_probe_stops_the_turn(dispatch, replaced):
    workspace = dispatch.workspace
    moved = {"cwd": workspace / "src", "workspace": workspace}[replaced]
    other = workspace.parent / "other"
    (other / "src").mkdir(parents=True)
    dispatch.script.write_text(
        f"moved = {str(moved)!r}\n"
        "os.rename(moved, moved + '-old')\n"
        f"os.symlink({str(other)!r}, moved)\n"
    )
    completion, seen = dispatch.run(workspace / "src", {})
    assert len(seen) == 1  # only the probe ran
    assert completion.diagnostic == "antigravity_invalid_cwd"
    assert (completion.pid, completion.writer_state) == (None, "stopped")
    assert (completion.transport, completion.exit_code) == ("execution_failure", 0)
    evidence = dict(completion.evidence)
    for changed in ({"stdout_sha256": agy.digest(b"1.6.1\n")}, {"stdout_bytes": 1}):
        process = {**evidence["process"], **changed}
        with pytest.raises(RouterError, match="completion_integrity"):
            dispatch.adapter.validate_completion(
                dispatch.plan,
                replace(completion, evidence={**evidence, "process": process}),
            )


@pytest.mark.parametrize("stage", ["probe", "main"])
@pytest.mark.parametrize(
    "script,code",
    [
        ("sys.exit(3)", "nonzero_exit"),
        ("os.kill(os.getpid(), 9)", "nonzero_exit"),
        ("time.sleep(30)", "timeout"),
        ("sys.stdout.write('x' * 9000)", "stdout_limit"),
        ("sys.stderr.write('x' * 9000)", "stderr_limit"),
        ("os.fork() or time.sleep(30); sys.exit(3)", "cleanup_unconfirmed"),
    ],
)
def test_real_process_failures_validate(dispatch, monkeypatch, stage, script, code):
    """Every fact set that a real process produces must stay acceptable."""
    for limit in ("STDOUT_LIMIT", "STDERR_LIMIT"):
        monkeypatch.setattr(agy, limit, 4096)
    dispatch.script.write_text(f"if probe is {stage == 'probe'}:\n    {script}\n")
    completion, _ = dispatch.run(
        dispatch.workspace, {}, deadline=1.5 if code == "timeout" else 10
    )
    assert completion.diagnostic == "antigravity_" + code
    assert (completion.pid is None) is (stage == "probe")


def test_undelivered_input_validates(dispatch):
    pids = []
    dispatch.script.write_text("if not probe:\n    sys.exit(0)\n")
    large = json.dumps({"event": "user", "message": {"content": "x" * 1_000_000}})
    stdin = large.encode() + b"\n"
    dispatch.plan = replace(
        dispatch.plan,
        generated_controls={agy.INPUT_NAME: stdin},
        details={**dispatch.plan.details, "stdin_sha256": agy.digest(stdin)},
    )
    result = dispatch.adapter.invoke(
        dispatch.plan,
        cwd=dispatch.workspace,
        env={},
        deadline=time.time() + 10,
        poll=lambda: False,
        on_started=pids.append,
    )
    assert result.diagnostic == "antigravity_stdin_failed"
    dispatch.adapter.validate_completion(
        dispatch.plan, completed(dispatch.plan, result, pids)
    )


def test_failed_setup_of_an_unannounced_child_validates(dispatch, monkeypatch):
    from millrace.router import process as owned

    selector, created = owned.selectors.DefaultSelector, []

    def second_fails():
        created.append(None)
        if len(created) == 2:
            raise OSError("no selector")
        return selector()

    monkeypatch.setattr(owned.selectors, "DefaultSelector", second_fails)
    completion, _ = dispatch.run(dispatch.workspace, {})
    assert completion.diagnostic == "antigravity_io_failed"
    evidence = dict(completion.evidence)
    process = evidence["process"]
    assert completion.pid is None and process["process_pid"] is not None
    assert process["stdin_delivered"] is False
    delivered = {**evidence, "process": {**process, "stdin_delivered": True}}
    with pytest.raises(RouterError, match="completion_integrity"):
        dispatch.adapter.validate_completion(
            dispatch.plan, replace(completion, evidence=delivered)
        )


@pytest.mark.parametrize("stage", ["probe", "main"])
def test_stops_before_a_child_validate(dispatch, monkeypatch, stage):
    if stage == "probe":
        cancelled, _ = dispatch.run(dispatch.workspace, {}, poll=lambda: True)
        dispatch.executable.unlink()
        missing, _ = dispatch.run(dispatch.workspace, {})
    else:
        within, checks = agy._within, []

        def after_probe(*args):
            checks.append(None)
            return within(*args)

        monkeypatch.setattr(agy, "_within", after_probe)
        cancelled, _ = dispatch.run(
            dispatch.workspace, {}, poll=lambda: len(checks) == 2
        )
        checks.clear()

        def removed(*args):
            checks.append(None)
            if len(checks) == 2:
                dispatch.executable.unlink()
            return within(*args)

        monkeypatch.setattr(agy, "_within", removed)
        missing, _ = dispatch.run(dispatch.workspace, {})
    for completion, code in (
        (cancelled, "antigravity_cancelled"),
        (missing, "antigravity_spawn_failed"),
    ):
        assert completion.diagnostic == code
        assert (completion.pid, completion.exit_code) == (None, None)
        observed = completion.evidence["observed_version"]
        assert observed == (None if stage == "probe" else dispatch.version)


def test_unrelated_credentials_reach_neither_process(dispatch):
    kept = {"HOME": "/home/operator", "PATH": "/usr/bin", "MILLRACE_SEAM_INPUT": "/s"}
    _, seen = dispatch.run(
        dispatch.workspace,
        {**kept, "OPENAI_API_KEY": "inert", "ANTHROPIC_API_KEY": "inert"},
    )
    assert len(seen) == 2
    for _, environment in seen:
        assert kept.items() <= environment.items()
        assert not {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"} & environment.keys()


def test_completion_refuses_failures_dispatch_cannot_produce(dispatch):
    good, _ = dispatch.run(dispatch.workspace, {})
    evidence = dict(good.evidence)
    process = dict(evidence["process"])

    def failed(transport, code, *, writer="stopped", exit_code=0, **changes):
        return replace(
            good,
            stdout=b"",
            stderr=f"[antigravity] {code}".encode(),
            transport=transport,
            writer_state=writer,
            diagnostic=code,
            exit_code=exit_code,
            evidence={
                **evidence,
                "final": None,
                "failure_code": code,
                "process": {**process, **changes},
            },
        )

    check = dispatch.adapter.validate_completion
    spawn = {"stop_cause": "start_failed"}
    probe = {
        "process_pid": evidence["probe_pid"],
        "stdout_bytes": 6,
        "stdout_sha256": agy.digest(f"{dispatch.version}\n".encode()),
    }
    version_mismatch = failed(
        "execution_failure", "antigravity_version_mismatch", **probe
    )
    version_mismatch = replace(
        version_mismatch,
        pid=None,
        evidence={**version_mismatch.evidence, "pid": None, "observed_version": None},
    )
    timeout = {"stop_cause": "timeout"}
    for possible in (
        failed("timeout", "antigravity_timeout", writer="may_live", **timeout),
        failed("execution_failure", "antigravity_nonzero_exit", exit_code=3),
        failed("protocol_failure", "antigravity_missing_result"),
    ):
        check(dispatch.plan, possible)
    for contradictory in (
        failed("timeout", "antigravity_timeout"),
        failed(
            "protocol_failure",
            "antigravity_invalid_stream",
            writer="may_live",
            **timeout,
        ),
        failed("timeout", "antigravity_timeout", **timeout),
        failed("protocol_failure", "antigravity_nonzero_exit", exit_code=3),
        failed("execution_failure", "antigravity_nonzero_exit"),
        failed("execution_failure", "antigravity_version_mismatch"),
        failed("protocol_failure", "antigravity_unsupported_platform"),
        failed("protocol_failure", "antigravity_missing_result", exit_code=3),
        # Facts that one owned process cannot report together.
        replace(
            good,
            evidence={
                **evidence,
                "process": {
                    **process,
                    "stdout_bytes": len(good.stdout),
                    "stdout_sha256": agy.digest(b"x"),
                },
            },
        ),
        failed("execution_failure", "antigravity_nonzero_exit", exit_code=256),
        failed("execution_failure", "antigravity_nonzero_exit", exit_code=None),
        failed("execution_failure", "antigravity_spawn_failed", **spawn),
        failed(
            "execution_failure",
            "antigravity_spawn_failed",
            writer="may_live",
            **spawn,
        ),
        failed(
            "execution_failure",
            "antigravity_nonzero_exit",
            exit_code=3,
            stdout_bytes=agy.STDOUT_LIMIT + 1,
        ),
        failed(
            "protocol_failure",
            "antigravity_stdout_limit",
            writer="may_live",
            stop_cause="stdout_overflow",
        ),
        failed(
            "execution_failure",
            "antigravity_cleanup_unconfirmed",
            writer="may_live",
            cleanup_confirmed=False,
        ),
        version_mismatch,
    ):
        with pytest.raises(RouterError, match="completion_integrity"):
            check(dispatch.plan, contradictory)


def test_completion_binds_the_version_its_own_plan_selected(dispatch):
    good, _ = dispatch.run(dispatch.workspace, {})
    other = "1.6.2" if dispatch.version == "1.6.4" else "1.6.4"
    check = dispatch.adapter.validate_completion
    other_plan = replace(
        dispatch.plan, details={**dispatch.plan.details, "expected_version": other}
    )
    relabelled = replace(good, evidence={**good.evidence, "observed_version": other})
    for plan, completion in (
        (dispatch.plan, relabelled),
        (
            dispatch.plan,
            replace(good, evidence={**good.evidence, "observed_version": None}),
        ),
        (other_plan, good),
    ):
        with pytest.raises(RouterError, match="completion_integrity"):
            check(plan, completion)

    # A refused probe holds the other version's exact bytes. It stays a mismatch
    # under its own plan and can never become one under the other plan.
    dispatch.script.write_text(f"if probe:\n    print({other!r})\n    sys.exit(0)\n")
    refused, _ = dispatch.run(dispatch.workspace, {})
    assert refused.diagnostic == "antigravity_version_mismatch"
    process = refused.evidence["process"]
    assert process["stdout_sha256"] == agy.digest(f"{other}\n".encode())
    with pytest.raises(RouterError, match="completion_integrity"):
        check(other_plan, refused)

    # Either version's digest fixes its size, in a mismatch and in a success.
    def altered(completion, **changes):
        process = {**completion.evidence["process"], **changes}
        return replace(completion, evidence={**completion.evidence, "process": process})

    check(dispatch.plan, altered(good, stdout_sha256=agy.digest(b"x")))
    for contradictory in (
        altered(refused, stdout_bytes=process["stdout_bytes"] + 1),
        *(
            altered(good, stdout_sha256=agy.digest(f"{version}{end}".encode()))
            for version in agy.AGY_VERSIONS
            for end in ("", "\n")
        ),
    ):
        with pytest.raises(RouterError, match="completion_integrity"):
            check(dispatch.plan, contradictory)


@pytest.mark.parametrize("pin", [None, "1.6.4"])
@pytest.mark.parametrize("installed", ["1.6.2", "1.6.4"])
def test_saved_run_reloads_without_a_probe(single_flow, monkeypatch, pin, installed):
    """Route a fake turn through Core, then read its store back unchanged."""
    monkeypatch.setattr(agy, "sys", SimpleNamespace(platform="linux"))
    workflow, project, home = single_flow
    executable = workflow.parent / "fake-agy"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        f"    print({installed!r})\n"
        "    raise SystemExit(0)\n"
        "sys.stdin.buffer.read()\n"
        f"sys.stdout.buffer.write({wire(INIT, STEP, RESULT)!r})\n"
    )
    executable.chmod(0o700)
    graph = json.loads(workflow.read_text())
    graph["bindings"] = {
        "native": {
            "adapter": agy.ADAPTER_ID,
            "contract": agy.ADAPTER_CONTRACT,
            "executable": str(executable),
            "config": {"profile": "agy.json"},
        }
    }
    graph["control_files"] = ["agy.json", "task.txt"]
    graph["planes"]["main"]["nodes"]["draft"]["invoke"] = {
        "binding": "native",
        "config": {"prompt": "task.txt"},
        "timeout_seconds": 10,
    }
    graph["limits"]["max_elapsed_seconds"] = 30
    workflow.write_text(json.dumps(graph))
    (workflow.parent / "agy.json").write_bytes(profile_bytes(pin))
    (workflow.parent / "task.txt").write_text("Review.")
    instance = create_instance(workflow, project, state_home=home)["instance_id"]
    run = start_run(instance, state_home=home)
    expected = pin or "1.6.2"
    matched = installed == expected
    (saved,) = run["invocations"]
    evidence = saved["adapter_evidence"]
    assert run["status"] == ("succeeded" if matched else "paused")
    assert evidence["observed_version"] == (expected if matched else None)
    assert evidence["failure_code"] == (
        None if matched else "antigravity_version_mismatch"
    )

    path = store_path(instance, home)

    def dump():
        with sqlite3.connect(path) as db:
            return list(db.iterdump())

    def reload():
        return control.inspect_run(instance, run["id"], state_home=home)

    before = dump()
    executable.unlink()
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("probe"))
    for _ in range(2):
        assert reload()["invocations"] == run["invocations"]
        assert dump() == before
    other = "1.6.2" if expected == "1.6.4" else "1.6.4"
    with sqlite3.connect(path) as db:
        identity, raw = db.execute("SELECT id,body FROM invocations").fetchone()
        body = json.loads(raw)
        body["adapter_evidence"]["observed_version"] = other
        db.execute(
            "UPDATE invocations SET body=? WHERE id=?", (json.dumps(body), identity)
        )
    with pytest.raises(RouterError) as error:
        reload()
    assert error.value.code in {"completion_integrity", "invocation_integrity"}
