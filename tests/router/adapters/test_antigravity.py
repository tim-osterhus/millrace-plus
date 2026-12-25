"""Captured agy planning, strict terminal framing and owned-process dispatch."""

from __future__ import annotations

import json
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

from millrace_plus.router import antigravity as agy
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


def request(root, executable="/absent/agy"):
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
            "agy.json": json.dumps(PROFILE).encode(),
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
    req = request(tmp_path)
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
    "version,returncode,expected",
    [
        ("1.6.2", 0, "completed"),
        ("1.6.1", 0, "antigravity_version_mismatch"),
        ("1.6.2", 1, "antigravity_nonzero_exit"),
    ],
)
def test_owned_process_version_gate_and_terminal_exit(
    tmp_path, version, returncode, expected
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
    plan = adapter.plan(request(tmp_path, str(executable)))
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
    assert stdin_capture.exists() == (version == "1.6.2")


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


@pytest.fixture
def dispatch(tmp_path, monkeypatch):
    """Run a fake agy that records its cwd and environment for both processes."""
    monkeypatch.setattr(agy, "sys", SimpleNamespace(platform="linux"))
    executable = tmp_path / "fake-agy"
    seen = tmp_path / "seen.jsonl"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"with open({str(seen)!r}, 'a') as log:\n"
        "    log.write(json.dumps([os.getcwd(), dict(os.environ)]) + '\\n')\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    print('1.6.2')\n"
        "    raise SystemExit(0)\n"
        "sys.stdin.buffer.read()\n"
        f"sys.stdout.buffer.write({wire(INIT, STEP, RESULT)!r})\n"
    )
    executable.chmod(0o700)
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    adapter = agy.AntigravityPrintAdapter()
    plan = adapter.plan(request(workspace, str(executable)))

    def run(cwd, env):
        pids = []
        result = adapter.invoke(
            plan,
            cwd=cwd,
            env=env,
            deadline=time.time() + 10,
            poll=lambda: False,
            on_started=pids.append,
        )
        completion = completed(plan, result, pids)
        adapter.validate_completion(plan, completion)
        records = seen.read_text().splitlines() if seen.exists() else []
        return completion, [json.loads(line) for line in records]

    return SimpleNamespace(run=run, adapter=adapter, plan=plan, workspace=workspace)


def test_node_cwd_beneath_the_workspace_is_honored(dispatch):
    completion, seen = dispatch.run(dispatch.workspace / "src", {})
    assert completion.transport == "completed"
    assert [cwd for cwd, _ in seen] == [str(dispatch.workspace / "src")] * 2


def test_cwd_outside_the_workspace_stops_before_any_process(dispatch):
    completion, seen = dispatch.run(dispatch.workspace.parent, {})
    assert completion.diagnostic == "antigravity_invalid_cwd"
    assert (completion.pid, completion.writer_state, seen) == (None, "stopped", [])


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
    ):
        with pytest.raises(RouterError, match="completion_integrity"):
            check(dispatch.plan, contradictory)
