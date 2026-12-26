"""A pinned Antigravity stream-json turn using Core's owned process boundary."""

from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from . import CoreContractError, require_core, require_owned_process

require_core()
from millrace.router.execution import (  # noqa: E402
    AdapterConfiguration,
    AdapterResult,
    CompletionFacts,
    InvocationRequest,
    LaunchPlan,
    RouterError,
)

from .configuration import fields, prompt, relative, strict_json, text  # noqa: E402
from .native_diagnostic import digest  # noqa: E402
from .setting_layers import merge_setting_layers  # noqa: E402
from .stream_records import FramingError, JsonLineRecords  # noqa: E402

if TYPE_CHECKING:
    from millrace.router.process import ProcessResult

ADAPTER_ID = "antigravity_print"
ADAPTER_CONTRACT = "millrace-antigravity-print/v1"
PROFILE_FORMAT = "millrace-antigravity-print-profile/v1"
RESULT_FORMAT = "millrace-antigravity-print-result/v1"
# A profile without `antigravity_version` keeps its original 1.6.2 meaning.
AGY_VERSION = "1.6.2"
AGY_VERSIONS = (AGY_VERSION, "1.6.4")
MODEL = "gemini-4-neon-high"
PERMISSION_MODE = "always-proceed"
INPUT_NAME = "antigravity-input.jsonl"
PROMPT_LIMIT = 1024 * 1024
INPUT_LIMIT = 2 * 1024 * 1024
STDOUT_LIMIT = 16 * 1024 * 1024
STDERR_LIMIT = 1024 * 1024
PROBE_LIMIT = 4096
RESPONSE_LIMIT = 64 * 1024
SESSION = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
SHA256 = re.compile(r"[0-9a-f]{64}")
ROUTE_OVERRIDES = {
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_CSRF_TOKEN",
    "ANTIGRAVITY_LS_ADDRESS",
    "ANTIGRAVITY_PROJECT_ID",
    "GEMINI_API_KEY",
    "GEMINI_BASE_URL",
    "GOOGLE_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_QUOTA_PROJECT",
    "GOOGLE_GENAI_USE_VERTEXAI",
}
# The unrestricted turn sees only these names. Other allowlisted names, such as
# another adapter's provider key, stay out of the probe and the main process.
ENVIRONMENT = frozenset(
    {
        "DBUS_SESSION_BUS_ADDRESS",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LOGNAME",
        "MILLRACE_SEAM_INPUT",
        "PATH",
        "SHELL",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        "TERM",
        "TMPDIR",
        "TZ",
        "USER",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
        "XDG_STATE_HOME",
    }
)
ARGS = (
    "--model",
    MODEL,
    "--dangerously-skip-permissions",
    "--settings",
    '{"agentMode":"","enableTerminalSandbox":false,"allowNonWorkspaceAccess":true}',
    "--input-format",
    "stream-json",
    "--output-format",
    "stream-json",
)
STOP_CAUSES = {
    "cancelled": ("cancelled", "antigravity_cancelled"),
    "timeout": ("timeout", "antigravity_timeout"),
    "start_failed": ("execution_failure", "antigravity_spawn_failed"),
    "unsupported_platform": ("execution_failure", "antigravity_unsupported_platform"),
    "stdout_overflow": ("protocol_failure", "antigravity_stdout_limit"),
    "stderr_overflow": ("protocol_failure", "antigravity_stderr_limit"),
    "stdin_failed": ("execution_failure", "antigravity_stdin_failed"),
    "io_failed": ("execution_failure", "antigravity_io_failed"),
}
# Failures of a cleanly closed main process, found while reading its stream.
STREAM_FAILURES = {
    "antigravity_invalid_response",
    "antigravity_invalid_stream",
    "antigravity_missing_result",
    "antigravity_model_mismatch",
    "antigravity_native_result_failed",
    "antigravity_permission_mismatch",
}
# Refusals before any process starts.
PREFLIGHT_FAILURES = {
    "antigravity_core_absent",
    "antigravity_core_contract_mismatch",
    "antigravity_core_contract_missing",
    "antigravity_core_process_mismatch",
    "antigravity_core_process_missing",
    "antigravity_core_process_version",
    "antigravity_invalid_cwd",
    "antigravity_route_override",
    "antigravity_unsupported_platform",
}
# Stops that Core can observe before it has a child, and those that need none.
CHILDLESS_STOPS = {"cancelled", "timeout", "start_failed", "unsupported_platform"}
SPAWN_STOPS = {"start_failed", "unsupported_platform"}
PROCESS_FIELDS = {
    "process_pid",
    "stdout_bytes",
    "stdout_sha256",
    "stderr_bytes",
    "stderr_sha256",
    "cleanup_confirmed",
    "cleanup_forced",
    "stop_cause",
    "stdin_delivered",
}
EVIDENCE_FIELDS = {
    "format",
    "invocation_id",
    "observed_version",
    "pid",
    "probe_pid",
    "process",
    "final",
    "failure_code",
    "external_effects",
}
LAUNCH_FIELDS = {
    "expected_version",
    "workspace",
    "profile_path",
    "profile_sha256",
    "prompt_source",
    "prompt_source_sha256",
    "stdin_sha256",
}


def _contract(adapter_id: str, contract: str) -> None:
    if (adapter_id, contract) != (ADAPTER_ID, ADAPTER_CONTRACT):
        raise RouterError("unsupported_adapter_contract")


def _check_environment(names: Mapping[str, str] | tuple[str, ...]) -> None:
    if ROUTE_OVERRIDES.intersection(names):
        raise RouterError("antigravity_route_override")


def _captured(
    config: Mapping[str, object],
    key: str,
    files: Mapping[str, bytes],
) -> tuple[str, bytes]:
    path = relative(fields(config, {key})[key])
    raw = files.get(path)
    if type(raw) is not bytes:
        raise RouterError("missing_control")
    if len(raw) > PROMPT_LIMIT:
        raise RouterError("antigravity_control_limit")
    return path, raw


def _version_outputs(version: str) -> dict[str, int]:
    """The digest and size of each `--version` output accepted for one pin."""
    return {
        digest(raw): len(raw) for raw in (version.encode(), f"{version}\n".encode())
    }


def _binding(
    config: Mapping[str, object],
    files: Mapping[str, bytes],
) -> tuple[str, bytes, str]:
    path, raw = _captured(config, "profile", files)
    profile = fields(strict_json(raw), {"format", "model"}, {"antigravity_version"})
    if profile["format"] != PROFILE_FORMAT or profile["model"] != MODEL:
        raise RouterError("invalid_antigravity_profile")
    version = profile.get("antigravity_version", AGY_VERSION)
    if version not in AGY_VERSIONS:
        raise RouterError("unsupported_antigravity_version")
    return path, raw, str(version)


def _task(
    config: Mapping[str, object],
    files: Mapping[str, bytes],
) -> tuple[str, bytes]:
    path, raw = _captured(config, "prompt", files)
    try:
        text(raw.decode("utf-8-sig").strip())
    except (UnicodeError, RouterError) as exc:
        raise RouterError("invalid_antigravity_prompt") from exc
    return path, raw


def _settings() -> dict[str, object]:
    return merge_setting_layers(
        ("model", "reasoning_effort"),
        ("profile", {"model": MODEL, "reasoning_effort": "high"}),
    )


def _launch(plan: LaunchPlan) -> tuple[dict[str, object], bytes]:
    _contract(plan.adapter_id, plan.adapter_contract)
    details = fields(plan.details, LAUNCH_FIELDS)
    if (
        details["expected_version"] not in AGY_VERSIONS
        or not Path(text(details["workspace"])).is_absolute()
        or not plan.argv
        or plan.argv[1:] != ARGS
        or plan.settings != _settings()
        or plan.environment
        or set(plan.generated_controls) != {INPUT_NAME}
    ):
        raise RouterError("invalid_launch_plan")
    text(plan.argv[0])
    for key in ("profile_path", "prompt_source"):
        relative(details[key])
    for key in ("profile_sha256", "prompt_source_sha256", "stdin_sha256"):
        if not SHA256.fullmatch(text(details[key])):
            raise RouterError("invalid_launch_plan")
    stdin = plan.generated_controls[INPUT_NAME]
    if type(stdin) is not bytes or not 0 < len(stdin) <= INPUT_LIMIT:
        raise RouterError("invalid_launch_plan")
    if digest(stdin) != details["stdin_sha256"]:
        raise RouterError("invalid_launch_plan")
    return details, stdin


def _response(value: object) -> bytes:
    try:
        raw = text(value).encode("utf-8")
    except (UnicodeError, RouterError) as exc:
        raise RouterError("antigravity_invalid_response") from exc
    if not raw.strip() or len(raw) > RESPONSE_LIMIT:
        raise RouterError("antigravity_invalid_response")
    return raw


def _terminal(raw: bytes) -> tuple[str, bytes]:
    """Accept one matching init/result pair and an exact native response."""
    conversation: str | None = None
    terminal: dict[str, object] | None = None

    def consume(record: dict[str, object]) -> None:
        nonlocal conversation, terminal
        event = record.get("event")
        if terminal is not None:
            raise RouterError("antigravity_invalid_stream")
        if conversation is None:
            if event != "init":
                raise RouterError("antigravity_invalid_stream")
            payload = record.get("init")
            if not isinstance(payload, dict):
                raise RouterError("antigravity_invalid_stream")
            identity = record.get("conversation_id")
            if not isinstance(identity, str) or not SESSION.fullmatch(identity):
                raise RouterError("antigravity_invalid_stream")
            if payload.get("model") != MODEL:
                raise RouterError("antigravity_model_mismatch")
            if payload.get("permission_mode") != PERMISSION_MODE:
                raise RouterError("antigravity_permission_mismatch")
            conversation = identity
        elif event == "step_update":
            step = record.get("step_update")
            if (
                not isinstance(step, dict)
                or step.get("conversation_id") != conversation
            ):
                raise RouterError("antigravity_invalid_stream")
        elif event == "result":
            payload = record.get("result")
            if (
                not isinstance(payload, dict)
                or payload.get("conversation_id") != conversation
            ):
                raise RouterError("antigravity_invalid_stream")
            terminal = payload
        else:
            raise RouterError("antigravity_invalid_stream")

    records = JsonLineRecords(total_limit=STDOUT_LIMIT, record_limit=INPUT_LIMIT)
    try:
        records.feed(raw, consume)
        records.finish(consume)
    except FramingError as exc:
        raise RouterError("antigravity_invalid_stream") from exc
    if conversation is None or terminal is None:
        raise RouterError("antigravity_missing_result")
    if terminal.get("status") != "SUCCESS" or "error" in terminal:
        raise RouterError("antigravity_native_result_failed")
    return conversation, _response(terminal.get("response"))


def _within(workspace: str, cwd: Path) -> bool:
    """Whether `cwd` is now a physical directory beneath the captured workspace.

    Core resolves both when it prepares the node. Each launch checks again,
    because a directory can be replaced after that.
    """
    try:
        return cwd.is_dir() and cwd.resolve(strict=True).is_relative_to(workspace)
    except (OSError, RuntimeError):
        return False


def _process_facts(result: ProcessResult) -> dict[str, object]:
    return {
        "process_pid": result.pid,
        "stdout_bytes": result.stdout_bytes,
        "stderr_bytes": result.stderr_bytes,
        "stdout_sha256": result.stdout_sha256 if result.stdout_bytes else None,
        "stderr_sha256": result.stderr_sha256 if result.stderr_bytes else None,
        "cleanup_confirmed": result.cleanup_confirmed,
        "cleanup_forced": result.cleanup_forced,
        "stop_cause": result.stop_cause,
        "stdin_delivered": result.stdin_delivered,
    }


def _process_status(
    facts: Mapping[str, object], exit_code: int | None
) -> tuple[str, str | None, str]:
    """Derive (transport, failure, writer); dispatch and validation share this."""
    stop = facts["stop_cause"]
    unsettled = stop is not None or (
        not facts["cleanup_confirmed"] or facts["cleanup_forced"]
    )
    writer = "may_live" if facts["process_pid"] is not None and unsettled else "stopped"
    if stop is not None:
        transport, code = STOP_CAUSES.get(str(stop), STOP_CAUSES["io_failed"])
        return transport, code, writer
    if unsettled:
        return "execution_failure", "antigravity_cleanup_unconfirmed", writer
    if exit_code != 0:
        return "execution_failure", "antigravity_nonzero_exit", writer
    return "completed", None, writer


class AntigravityPrintAdapter:
    adapter_id = ADAPTER_ID
    adapter_contract = ADAPTER_CONTRACT

    def validate_configuration(self, config: AdapterConfiguration) -> None:
        _contract(config.adapter_id, config.adapter_contract)
        _check_environment(config.environment_names)
        for layer in (config.runtime, config.workflow, *config.planes.values()):
            fields(layer, set())
        for binding in config.bindings.values():
            _binding(binding, config.files)
        for node in config.nodes.values():
            _task(node[1], config.files)

    def plan(self, request: InvocationRequest) -> LaunchPlan:
        _contract(request.adapter_id, request.adapter_contract)
        _check_environment(request.environment_names)
        for layer in (request.runtime, request.workflow, request.plane):
            fields(layer, set())
        profile_path, profile, version = _binding(request.binding_config, request.files)
        prompt_path, task = _task(request.node_config, request.files)
        if request.result_contract != "json-v1" or not request.outcomes:
            raise RouterError("invalid_antigravity_result_contract")
        message = {
            "event": "user",
            "message": {"content": prompt(task, request.outcomes).decode()},
        }
        stdin = (
            json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode()
        if len(stdin) > INPUT_LIMIT:
            raise RouterError("antigravity_control_limit")
        return LaunchPlan(
            request.invocation_id,
            ADAPTER_ID,
            ADAPTER_CONTRACT,
            (request.executable, *ARGS),
            {},
            {INPUT_NAME: stdin},
            _settings(),
            {
                "expected_version": version,
                "workspace": str(request.project_root),
                "profile_path": profile_path,
                "profile_sha256": digest(profile),
                "prompt_source": prompt_path,
                "prompt_source_sha256": digest(task),
                "stdin_sha256": digest(stdin),
            },
        )

    def invoke(
        self,
        plan: LaunchPlan,
        *,
        cwd: Path,
        env: Mapping[str, str],
        deadline: float,
        poll: Callable[[], bool],
        on_started: Callable[[int], None],
    ) -> AdapterResult:
        details, stdin = _launch(plan)
        workspace = text(details["workspace"])
        version = text(details["expected_version"])
        evidence: dict[str, object] = {
            "format": RESULT_FORMAT,
            "invocation_id": plan.invocation_id,
            "observed_version": None,
            "pid": None,
            "probe_pid": None,
            "process": None,
            "final": None,
            "failure_code": None,
            "external_effects": "unknown",
        }

        def result(
            transport: str,
            code: str | None,
            writer: str = "stopped",
            *,
            returncode: int | None = None,
            response: bytes = b"",
        ) -> AdapterResult:
            evidence["failure_code"] = code
            return AdapterResult(
                response,
                f"[antigravity] {code}".encode() if code else b"",
                transport,
                writer,
                code or "",
                returncode,
                evidence,
            )

        if sys.platform != "linux":
            return result("execution_failure", "antigravity_unsupported_platform")
        if not _within(workspace, cwd):
            return result("execution_failure", "antigravity_invalid_cwd")
        try:
            _check_environment(env)
            require_owned_process()
        except (CoreContractError, RouterError) as exc:
            code = (
                exc.code if isinstance(exc, RouterError) else "antigravity_" + exc.code
            )
            return result("execution_failure", code)

        native_env = {key: value for key, value in env.items() if key in ENVIRONMENT}
        from .process import ProcessRequest, run_owned_process

        def run(is_probe: bool) -> ProcessResult:
            stdout_limit = PROBE_LIMIT if is_probe else STDOUT_LIMIT
            return run_owned_process(
                ProcessRequest(
                    (plan.argv[0], "--version") if is_probe else plan.argv,
                    cwd,
                    native_env,
                    None if is_probe else stdin,
                    min(deadline, time.time() + 5) if is_probe else deadline,
                    stdin_limit=INPUT_LIMIT,
                    stdout_capture_limit=stdout_limit,
                    stderr_capture_limit=1,
                    stdout_fail_limit=stdout_limit,
                    stderr_fail_limit=PROBE_LIMIT if is_probe else STDERR_LIMIT,
                ),
                poll=poll,
                on_started=(lambda pid: None) if is_probe else announced,
            )

        def announced(pid: int) -> None:
            evidence["pid"] = pid
            on_started(pid)

        probe = run(is_probe=True)
        facts = _process_facts(probe)
        evidence.update(probe_pid=probe.pid, process=facts)
        transport, code, writer = _process_status(facts, probe.exit_code)
        if code is not None:
            return result(transport, code, writer, returncode=probe.exit_code)
        if digest(probe.stdout) not in _version_outputs(version):
            return result(
                "execution_failure", "antigravity_version_mismatch", returncode=0
            )
        if not _within(workspace, cwd):
            return result("execution_failure", "antigravity_invalid_cwd", returncode=0)

        evidence["observed_version"] = version
        process = run(is_probe=False)
        evidence["process"] = facts = _process_facts(process)
        transport, code, writer = _process_status(facts, process.exit_code)
        if code is not None:
            return result(transport, code, writer, returncode=process.exit_code)
        try:
            conversation, response = _terminal(process.stdout)
        except RouterError as exc:
            return result("protocol_failure", exc.code, returncode=0)
        evidence["final"] = {
            "conversation_id": conversation,
            "model": MODEL,
            "permission_mode": PERMISSION_MODE,
            "status": "SUCCESS",
            "response_sha256": digest(response),
        }
        return result("completed", None, returncode=0, response=response)

    def validate_completion(
        self, plan: LaunchPlan, completion: CompletionFacts
    ) -> None:
        try:
            details, _ = _launch(plan)
            version = text(details["expected_version"])
            e = fields(completion.evidence, EVIDENCE_FIELDS)
            if (
                e["format"] != RESULT_FORMAT
                or e["invocation_id"] != plan.invocation_id
                or completion.invocation_id != plan.invocation_id
                or completion.origin != "adapter"
                or e["external_effects"] != "unknown"
                or e["pid"] != completion.pid
                or e["observed_version"] not in (None, version)
            ):
                raise RouterError("completion_integrity")
            process = _validate_process(e, completion, _version_outputs(version))
            if completion.transport == "completed":
                final = fields(
                    e["final"],
                    {
                        "conversation_id",
                        "model",
                        "permission_mode",
                        "status",
                        "response_sha256",
                    },
                )
                if (
                    e["observed_version"] != version
                    or completion.pid is None
                    or type(completion.exit_code) is not int
                    or completion.exit_code != 0
                    or completion.writer_state != "stopped"
                    or e["failure_code"] is not None
                    or completion.diagnostic
                    or completion.stderr
                    # The stream holds the JSON-encoded response inside its events.
                    or process["stdout_bytes"] <= len(completion.stdout)
                    or final["model"] != MODEL
                    or final["permission_mode"] != PERMISSION_MODE
                    or final["status"] != "SUCCESS"
                    or not SESSION.fullmatch(text(final["conversation_id"]))
                    or final["response_sha256"]
                    != digest(_response(completion.stdout.decode("utf-8")))
                ):
                    raise RouterError("completion_integrity")
            else:
                code = text(e["failure_code"])
                if (
                    e["final"] is not None
                    or completion.stdout
                    or re.fullmatch(r"antigravity_[a-z_]{1,64}", code) is None
                    or completion.diagnostic != code
                    or completion.stderr != f"[antigravity] {code}".encode()
                ):
                    raise RouterError("completion_integrity")
        except (RouterError, TypeError, ValueError, KeyError, IndexError) as exc:
            raise RouterError("completion_integrity") from exc


def _validate_process(
    evidence: dict[str, object],
    completion: CompletionFacts,
    accepted: Mapping[str, int],
) -> dict[str, object]:
    p = fields(evidence["process"], PROCESS_FIELDS) if evidence["process"] else {}
    probe_pid = evidence["probe_pid"]
    process_pid = p.get("process_pid")
    for pid in (probe_pid, process_pid, completion.pid):
        if pid is not None and (type(pid) is not int or pid <= 0):
            raise RouterError("completion_integrity")
    if evidence["observed_version"] is None:
        if completion.pid is not None or process_pid != probe_pid:
            raise RouterError("completion_integrity")
    elif probe_pid is None or (
        completion.pid is not None and process_pid != completion.pid
    ):
        raise RouterError("completion_integrity")
    if p:
        for stream in ("stdout", "stderr"):
            size, hashed = p[f"{stream}_bytes"], p[f"{stream}_sha256"]
            if (
                type(size) is not int
                or size < 0
                or (
                    hashed is not None
                    if size == 0
                    else not isinstance(hashed, str) or not SHA256.fullmatch(hashed)
                )
            ):
                raise RouterError("completion_integrity")
        for key in ("cleanup_confirmed", "cleanup_forced", "stdin_delivered"):
            if type(p[key]) is not bool:
                raise RouterError("completion_integrity")
        stop = p["stop_cause"]
        if stop is not None and stop not in STOP_CAUSES:
            raise RouterError("completion_integrity")
        _validate_facts(evidence, p, completion)
    _validate_status(evidence, p, completion, accepted)
    return p


def _validate_facts(
    evidence: Mapping[str, object],
    process: dict[str, object],
    completion: CompletionFacts,
) -> None:
    """Refuse facts that Core's owned process cannot report together."""
    probe = evidence["observed_version"] is None
    stop, exit_code = process["stop_cause"], completion.exit_code
    confirmed, forced = process["cleanup_confirmed"], process["cleanup_forced"]
    sizes = (process["stdout_bytes"], process["stderr_bytes"])
    limits = (PROBE_LIMIT, PROBE_LIMIT) if probe else (STDOUT_LIMIT, STDERR_LIMIT)
    over = [size > limit for size, limit in zip(sizes, limits, strict=True)]
    delivered = process["stdin_delivered"]
    # A negative code names a signal. A normal exit status is one byte.
    if exit_code is not None and (type(exit_code) is not int or exit_code > 255):
        raise RouterError("completion_integrity")
    # A known digest fixes its size, whichever version the plan selected.
    for version in AGY_VERSIONS:
        known = _version_outputs(version)
        if known.get(process["stdout_sha256"], sizes[0]) != sizes[0]:
            raise RouterError("completion_integrity")
    if process["process_pid"] is None:
        # Nothing was spawned. Only the probe has no input left to deliver.
        valid = (
            stop in CHILDLESS_STOPS
            and exit_code is None
            and sizes == (0, 0)
            and confirmed
            and not forced
            and delivered is probe
        )
    else:
        valid = (
            stop not in SPAWN_STOPS
            # Confirmed cleanup includes the reaped root and its exit code.
            and not (confirmed and exit_code is None)
            and not (stop == "stdout_overflow" and not over[0])
            and not (stop == "stderr_overflow" and not over[1])
            and not (stop == "stdin_failed" and delivered)
            and not (probe and not delivered)
            # An unannounced child exists only when its setup failed, before input.
            and (
                probe
                or completion.pid is not None
                or (stop == "io_failed" and not delivered)
            )
        )
        if stop is None:
            # The root exited by itself, within its limits and with its input
            # delivered. Core signals such a group only after a nonzero exit.
            valid = (
                valid
                and exit_code is not None
                and not any(over)
                and delivered
                and (exit_code != 0 or (confirmed and not forced))
            )
    if not valid:
        raise RouterError("completion_integrity")


def _validate_status(
    evidence: Mapping[str, object],
    process: Mapping[str, object],
    completion: CompletionFacts,
    accepted: Mapping[str, int],
) -> None:
    """Accept only a transport, failure and writer that dispatch can produce."""
    actual = (completion.transport, evidence["failure_code"], completion.writer_state)
    if not process:
        valid = (
            evidence["observed_version"] is None
            and evidence["probe_pid"] is None
            and completion.exit_code is None
            and evidence["failure_code"] in PREFLIGHT_FAILURES
            and actual[::2] == ("execution_failure", "stopped")
        )
    else:
        expected = _process_status(process, completion.exit_code)
        if expected[1] is not None:
            valid = actual == expected
        elif process["process_pid"] is None:
            valid = False
        elif evidence["observed_version"] is None:
            # A clean probe ends here on its version, or on a replaced `cwd`.
            code = (
                "antigravity_invalid_cwd"
                if process["stdout_sha256"] in accepted
                else "antigravity_version_mismatch"
            )
            valid = actual == ("execution_failure", code, "stopped")
        elif completion.transport == "completed":
            valid = actual == expected
        else:
            valid = evidence["failure_code"] in STREAM_FAILURES and actual[::2] == (
                "protocol_failure",
                "stopped",
            )
    if not valid:
        raise RouterError("completion_integrity")
