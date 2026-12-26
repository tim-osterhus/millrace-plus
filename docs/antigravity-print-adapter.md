# Antigravity CLI adapter

Plus provides `antigravity_print` / `millrace-antigravity-print/v1` for one
fresh Antigravity CLI 1.6.2 or 1.6.4 turn on Linux with `gemini-4-neon-high`.
Install the optional `agy` executable and prepare its cached Google
subscription login in the selected user's home before dispatch. Use Core
0.23.2 or later with the public `owned-process-v1` helper.

List the following profile and the task prompt in the graph's `control_files`.
The graph binding selects the executable and profile.

```json
{
  "adapter": "antigravity_print",
  "contract": "millrace-antigravity-print/v1",
  "executable": "agy",
  "config": {"profile": "profiles/agy.json"}
}
```

The captured `profiles/agy.json` selects the exact model and CLI version.

```json
{"format": "millrace-antigravity-print-profile/v1", "model": "gemini-4-neon-high", "antigravity_version": "1.6.4"}
```

`antigravity_version` is optional and accepts exactly `"1.6.2"` or `"1.6.4"`.
A profile without it selects 1.6.2, so existing profiles, plans and saved runs
keep their meaning. Any other value is refused with
`unsupported_antigravity_version`. A Plus release without this field refuses a
profile that contains it, including when it reloads a saved run. To move an
existing instance to 1.6.4, submit and accept a revision with the changed
profile.

Set the node's `invoke.binding` to the binding name and its `invoke.config`
to `{"prompt":"prompts/review.md"}`. Use `result: "json-v1"` and declare the
valid outcomes. The captured profile is the only model and version setting. The
turn runs in the node's `cwd`, which must stay beneath the plane workspace. The
adapter checks the physical directory again before each launch and otherwise
stops with `antigravity_invalid_cwd`. The turn itself can still reach other
paths. Use a known executable or host locator when selecting an installation.

Declare the environment names the native login needs, typically `HOME`. Both
native processes receive only the declared names in this list, plus Core's
`PATH` and `MILLRACE_SEAM_INPUT`: `HOME`, `USER`, `LOGNAME`, `SHELL`, `TERM`,
`TMPDIR`, `TZ`, `LANG`, `LC_ALL`, `LC_CTYPE`, `SSL_CERT_FILE`, `SSL_CERT_DIR`,
`DBUS_SESSION_BUS_ADDRESS` and the `XDG_CACHE_HOME`, `XDG_CONFIG_HOME`,
`XDG_DATA_HOME`, `XDG_RUNTIME_DIR` and `XDG_STATE_HOME` directories. Other
declared names, including another adapter's provider key, are withheld. The
adapter refuses explicit Google API key, ADC and known route override variables.

Plus first runs `agy --version` and compares its exact output to the profile's
version. If the probe exits zero within its output limits, any other output
stops the turn with `antigravity_version_mismatch`. A nonzero exit, an output
overflow or another process failure keeps its own diagnostic, such as
`antigravity_nonzero_exit` or `antigravity_stdout_limit`. Each of these stops
the turn before a model request. The CLI can update itself, so check the
installed version before dispatch. After a match, Plus passes one wrapped
user message as newline-delimited JSON on stdin and closes the pipe. The
prompt body is absent from argv. The model is selected by
`--model gemini-4-neon-high`. The CLI receives session-only full tool
permissions, including an unrestricted terminal and access outside the
current workspace. Use a trusted, isolated checkout and a work order that
limits the review to its declared inputs and result writes.

Success requires an opening event with the selected model and
`always-proceed` permission mode, one matching terminal `SUCCESS` event,
zero exit, and natural process group closure. Core parses the exact terminal
response and selects the outcome. Progress, raw diagnostic text and native
tool output are excluded from the completion payload. Failure records
retain fixed codes, byte counts and stream digests. Foreground closure
leaves detached work and external effects unknown.

See Google's [headless CLI documentation](https://antigravity.google/docs/cli/headless/)
for stdin and stream framing. A reported model and version identify CLI
observations. A separate installed proof establishes actual account
entitlement and usable access to the review inputs. It applies only to the
exact CLI version and route it used. Accepting a version here does not
qualify it.
