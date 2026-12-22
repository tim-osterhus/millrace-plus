"""Direct per-host Plus resolver for exactly the accepted native contracts."""

from __future__ import annotations

from . import require_core

require_core()
from millrace.router.execution import ExecutionAdapter, RouterError  # noqa: E402

from .antigravity import AntigravityPrintAdapter  # noqa: E402
from .claude import ClaudePrintAdapter  # noqa: E402
from .codex import CodexExecAdapter  # noqa: E402
from .droid import DroidExecAdapter  # noqa: E402
from .forge import (  # noqa: E402
    ForgeRunnerAdapter,
    ForgeRunnerV2Adapter,
    ForgeRunnerV3Adapter,
)
from .millforge import MillforgeRunAdapter  # noqa: E402
from .opencode import OpenCodeRunAdapter  # noqa: E402
from .pi import PiJsonAdapter  # noqa: E402
from .prime import PrimePrintAdapter  # noqa: E402


def resolve_adapter(adapter_id: str, contract: str) -> ExecutionAdapter:
    if (adapter_id, contract) == ("pi_json", "millrace-pi-json/v1"):
        return PiJsonAdapter()
    if (adapter_id, contract) == ("codex_exec", "millrace-codex-exec/v1"):
        return CodexExecAdapter()
    if (adapter_id, contract) == ("claude_print", "millrace-claude-print/v1"):
        return ClaudePrintAdapter()
    if (adapter_id, contract) == ("antigravity_print", "millrace-antigravity-print/v1"):
        return AntigravityPrintAdapter()
    if (adapter_id, contract) == ("opencode_run", "millrace-opencode-run/v1"):
        return OpenCodeRunAdapter()
    if (adapter_id, contract) == ("droid_exec", "millrace-droid-exec/v1"):
        return DroidExecAdapter()
    if (adapter_id, contract) == ("prime_print", "millrace-prime-print/v1"):
        return PrimePrintAdapter()
    if (adapter_id, contract) == ("millforge_run", "millrace-millforge-run/v1"):
        return MillforgeRunAdapter()
    if (adapter_id, contract) == ("forge_runner", "millrace-forge-runner/v1"):
        return ForgeRunnerAdapter()
    if (adapter_id, contract) == ("forge_runner", "millrace-forge-runner/v2"):
        return ForgeRunnerV2Adapter()
    if (adapter_id, contract) == ("forge_runner", "millrace-forge-runner/v3"):
        return ForgeRunnerV3Adapter()
    raise RouterError("unsupported_adapter_contract", f"{adapter_id} {contract}")
