# Local hardware demo

`millrace demo --no-open` starts an isolated OS service and a command-only
hardware workflow, then saves a standalone HTML report, JSON report and compact
execution record in a new directory under `./millrace-demo-results`. Use
`--output DIR` to select the parent directory. Existing results are preserved.

The command requires Python 3.12 or newer and compatible Core, Plus and OS
packages. It checks their public contracts, so their version numbers need not
match. The `millrace` package pins one exact set of all three, which can be older
than the newest Plus release. To choose versions yourself, use the Core and OS
versions listed for your Plus version in the [release policy](release.md). Check
[PyPI](https://pypi.org/project/millrace/) for what is available.

The report contains bounded hardware observations and provisional memory/context
estimates from packaged references. It runs no model or benchmark and reports
throughput as unknown. Missing hardware information produces explicit unknowns.

A terminal keeps the completed result available until Enter, browser Finish or
Ctrl-C. Enter and Finish during work request cancellation. Noninteractive use
finishes after the finite graph. `--no-open` suppresses browser opening only;
the command prints a local single-use authentication link. That link expires
and is never saved with exports. The saved HTML works after the service stops.

No native process runs by default. `--native ADAPTER` selects one optional
attempt and displays its permissions, inherited configuration and possible
billing. Noninteractive selection requires `--consent-native`; interactive
selection asks once. `--profile FILE` supplies an existing nonsecret profile.
Claude and OpenCode support their documented inherited settings. An attempt
without a profile expects Claude Code 2.1.305 or OpenCode 1.19.3. An explicit
Claude profile can select 2.1.296 instead. If the installed version differs, the
attempt stops before a model request and the report keeps its baseline. Pi/Codex
selection currently reports configuration-required because a profile alone
cannot resolve their required host aliases. No login, version, readiness or
credential probe runs during passive selection. `--no-web` requests prose
based on the captured baseline; it does not change native tool permissions.
See [what has been tested](#what-has-been-tested) before relying on a native
attempt.

Explicit Claude profiles accept `model` and `reasoning_effort`. Supported effort
values are `low`, `medium`, `high`, `xhigh` and `max`. The legacy key `effort`
is refused. Omitted settings inherit the native configuration. Consent and
captured launch settings use the same canonical keys; selected settings do not
attest effective provider behavior.

The coordinator captures the baseline at its authored pause gate and publishes
its exact producer and digests through generic workflow outputs before resuming.
Native proposals cannot replace baseline facts or estimates. Cancellation never
starts fallback work. The demo owns one foreground OS child, its private state
and one Core run; an existing OS service is unaffected.

`--keep-demo` preserves the private state after supported shutdown. Default
cleanup requires public writer closure, every exact OS-call join, OS worker
drain, exact child exit, durable export verification and unchanged root ownership
identity. Uncertain shutdown or failed export retains state and prints its
recovery location. Valid late join observations are retained as facts, but
deadline expiry still prevents successful closeout and deletion.
`retention.reason` records `keep_demo` first, then `closure_unconfirmed` when
closure proof is incomplete. With positive closure facts, a safe recorded error
explains retention; otherwise `ownership_unconfirmed` records failed removal.
The final annotation refreshes the record's `error` with the safe error detected
before the annotation is written, for example `export_failed` after a verified
export is followed by a failed output write. `retention.reason` keeps the
precedence above, so `keep_demo` or `closure_unconfirmed` still wins and an earlier
safe error keeps precedence over a later one. If the annotation cannot be saved,
the earlier saved record (`cleanup: pending`) remains.
No process is killed by a saved PID, and no stale-state reaper is installed.

Exit 0 means a valid complete report and confirmed shutdown. Exit 1 means
startup, graph, export or shutdown was incomplete. Exit 2 means invalid usage
or incompatible components. Enter/Finish while active returns 130 after
confirmed cancellation, or 1 when cancellation/export/shutdown is incomplete.
Ctrl-C returns 130 and records the actual closure/export disposition. Inspect
`execution.json` for `stop_source`, public request receipts and closure facts;
a report or server exit alone proves no writer closure.

## What has been tested

- **Model-free demo.** Public CI runs the complete command-only demo on Linux
  with the built Plus wheel and the matched Core and OS wheels. No model or
  provider account is involved.
- **Native attempt.** Automated tests simulate the native result. The live checks
  used only Claude Code 2.1.305 on Linux with an existing login, on local builds
  made before 0.23.2 was published. They covered proposals with and without web
  research, fallback after a rejected proposal, and cancellation. They were not
  repeated on 0.23.6.
- **Not checked live.** OpenCode in the demo, and any native attempt on macOS.

The demo does not verify the claims or sources in a native proposal.
