"""Captured agy planning, strict terminal framing and owned-process dispatch."""

from __future__ import annotations

import json
import sys
import time
from dataclasses import replace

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
