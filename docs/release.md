# Millrace Plus release policy

## Publication starting with 0.23.4

1. Set the Plus package version, then push the candidate to
   `codex/v<VERSION>-plus-release` in the Plus repository.
2. Wait for that commit's **Public CI** run to succeed. Review the inventory,
   shard reports, and the `qualified-plus-attempt-<N>` artifact.
3. Tag that same commit as `v<VERSION>` while its qualified artifact remains
   available.
4. Check the tag workflow's **Verify public registry bytes and clean
   installation** step for the release result.

Public CI builds the wheel and sdist once. Independent runners install the
exact wheel with the matched Core and OS wheels and run the active suite.
Package tests exercise the exact wheel and rebuild from the exact sdist. CI
smoke-tests both archives in fresh environments. The qualification artifact holds the original
archives, their SHA-256 digests, and the package version, tag, commit, workflow,
run attempt and suite inventory digest.

The publisher accepts one successful same-repository push run of
`public-ci.yml` for the exact commit and matching release branch. It checks
the latest attempt and verifies the registered Actions archive digest and both
distribution digests. The qualified artifact is retained for 30 days, subject
to repository retention. If a rerun is needed, use **Re-run all jobs** so each
artifact and shard report comes from the same attempt. Qualify again before
tagging if the earlier artifact has expired.

The tag workflow passes the verified pair to the PyPI upload job, which uses the
`pypi` environment and OIDC. After the upload, the final job verifies both
registry downloads against the qualification digests and installs the public
wheel with the matched Core and OS wheels in a fresh environment.

## 0.23.6 release

Check PyPI for release availability. The tagged publication workflow uploads the
Plus wheel and sdist qualified by Public CI. [PyPI project page](https://pypi.org/project/millrace-plus/)

| Surface | Contract |
| --- | --- |
| Plus package | `millrace-plus==0.23.6` |
| Matched Core package | `millrace-ai==0.23.3` |
| Matched OS package | `millrace-os==0.23.2` |
| Runtime dependency | None |
| Optional router dependency | `millrace-ai>=0.23.0,<0.24.0` |
| Owned-process adapter minimum (all native adapters except Pi and Claude) | `millrace-ai>=0.23.2` plus `owned-process-v1` |
| Guarded `accept_revision` minimum | `millrace-ai>=0.23.3` |
| Public execution contract | `millrace-router-execution/v2` |

This release lets an Antigravity profile pin CLI 1.6.4. Profiles without
`antigravity_version` still select 1.6.2. To move an existing instance, submit
and accept a revision with the changed profile. Plus 0.23.5 refuses that
profile, even when it reloads a saved run.
[Antigravity adapter](antigravity-print-adapter.md) · [Live evidence](#antigravity-cli-164-live-evidence)

This release also fixes a race in the `cicd` and `cicd-v2` workflows. An operator
pause of the run or its main plane could arrive after the idle `wait_event` step
started but before it first read its run. The step then failed with
`run_not_running`, and the workflow paused with a `cicd_hold`. The step now
returns a normal `WAKE`. Core keeps that result while the pause holds and routes
it to `claim` after resume. Other steps still refuse a paused run, and other
holds are unchanged. [CI/CD](cicd.md)

### Antigravity CLI 1.6.4 live evidence

These checks ran before 0.23.6 was prepared. They used an unpublished local build
whose metadata still said 0.23.5, with local Core and OS builds. The published
0.23.5 wheel is a different file and has no 1.6.4 support. The checks were not
repeated on 0.23.6.

| Item | Tested value |
| --- | --- |
| Development wheel SHA-256 | `b67afb6881e04ba0937800245e281a95541fa3335ab62c24f821aeaaca876824` |
| `millrace_plus/router/antigravity.py` SHA-256 | `8bae608c8a8f68486a65a416e4cf7e6c733b7298d5cfcd51a439c2ff48717c4b` |
| CLI and model | Antigravity CLI 1.6.4 with `gemini-4-neon-high` |

Each case ran once on one Linux host with a short task to read one file.

- **READY** — The run succeeded and its writer stopped.
- **BLOCKED** — The run paused as its graph directs, and its writer stopped.
- **Cancelled** — The adapter confirmed foreground cleanup. The run stayed paused
  with `writer_unknown` and kept its writer hold.

The checks do not cover CLI 1.6.2, other models, macOS, tasks that write files,
billing or backend identity.

## Published 0.23.5 release

Check PyPI for release availability. The tagged publication workflow uploads the
Plus wheel and sdist qualified by Public CI. [PyPI project page](https://pypi.org/project/millrace-plus/)

| Surface | Contract |
| --- | --- |
| Plus package | `millrace-plus==0.23.5` |
| Matched Core package | `millrace-ai==0.23.3` |
| Matched OS package | `millrace-os==0.23.2` |
| Runtime dependency | None |
| Optional router dependency | `millrace-ai>=0.23.0,<0.24.0` |
| Owned-process adapter minimum (all native adapters except Pi and Claude) | `millrace-ai>=0.23.2` plus `owned-process-v1` |
| Guarded `accept_revision` minimum | `millrace-ai>=0.23.3` |
| Public execution contract | `millrace-router-execution/v2` |

This release adds the Antigravity CLI adapter, the Codex CLI 0.177.3 profile
pin, host paths for persistent LAD, pinned public Factory files and the guarded
`accept_revision` precondition. Deterministic fake-process tests cover the
Antigravity and Codex adapters. They do not qualify a live route.

## Published 0.23.4 release

Plus 0.23.4 kept the 0.23.3 workflow behavior and introduced the qualified
publication steps above. [Tagged release policy](https://github.com/tim-osterhus/millrace-plus/blob/v0.23.4/docs/release.md)

## Published 0.23.3 release

Check PyPI for release availability. The tagged publication workflow verifies
and publishes the Plus wheel and sdist. [PyPI project page](https://pypi.org/project/millrace-plus/)

| Surface | Contract |
| --- | --- |
| Plus package | `millrace-plus==0.23.3` |
| Matched Core package | `millrace-ai==0.23.2` |
| Matched OS package | `millrace-os==0.23.2` |
| Runtime dependency | None |
| Optional router dependency | `millrace-ai>=0.23.0,<0.24.0` |
| Native adapter invocation minimum | `millrace-ai>=0.23.2` plus `owned-process-v1` |
| Public execution contract | `millrace-router-execution/v2` |

The tested Factory-to-GitHub setup uses OS for the F1 stage. The matched
integration suite uses the same OS wheel.
The wider optional router range serves Pi and Claude consumers. Codex,
OpenCode, Droid, Millforge, Prime, and Forge check the helper version and
capability before native preparation or launch.

### Retained-tree and GitHub delivery

`millrace-plus cicd init-delivery` seals a settled F1 candidate as an exact Git
commit in a job-owned store. It reads the donor checkout and leaves both
workareas untouched. In hosted mode, each effect has a separate operator
approval. The graph creates one branch, opens or reuses one same-repository
pull request, and verifies one selected check on the exact commit.
[Delivery contract](cicd.md#deliver-a-settled-f1-candidate-as-a-retained-tree-commit)

The installed GitHub qualification covered one synthetic run with the CI home
writer-quiet.

A separate installed test paused delivery while a second F1 CI repair ran
against the same CI home using a fake GitHub peer. Delivery resumed
after the second Factory holder joined and its writers stopped. The original
commit, tree, parent, and delivery receipt persisted through the hosted effects.

Factory `approve-delivery` still requires F2. This route ends at the open PR and
selected check. Keep the CI home writer-quiet during hosted effects.

### Publication checks

The 0.23.3 branch and tag workflows verified the public Core wheel and
sdist and the public OS wheel by registry status and SHA-256. Both ran the full
matched Plus suite and checked every collected case for failures, errors, and
unexpected skips. [Public validation](public-validation.md)

Publication verified the tag and package version against the checked commit.
The tag workflow built Plus and checked both artifacts against frozen SHA-256
digests. The publish job rechecked the artifact set and digests before upload.

The package replacement proof upgrades a digest-verified, unyanked Plus 0.23.0
wheel to the selected 0.23.3 wheel. The test checks edited copies, sibling
copies, local variants, and saved catalog settings after the upgrade.

## Published 0.23.2 release

Plus 0.23.2 paired with Core 0.23.2. Its release receipts and qualification
apply to the artifacts and routes recorded for that release.
[PyPI release](https://pypi.org/project/millrace-plus/0.23.2/) · [Tagged release policy](https://github.com/tim-osterhus/millrace-plus/blob/v0.23.2/docs/release.md)

## Published 0.23.1 release

The selected release set is Core, Plus, OS and the dependency-only bundle at 0.23.1.
The release workflow verifies artifact digests before publication. Publication receipts establish registry availability.

| Surface | Contract |
| --- | --- |
| Plus package | `millrace-plus==0.23.1` |
| Runtime dependency | None |
| Optional router dependency | `millrace-ai>=0.23.0,<0.24.0` |
| Selected Core release | `millrace-ai==0.23.1` |
| Public execution contract | `millrace-router-execution/v2` |
| Bundle | `millrace==0.23.1`: exact Core, Plus and OS pins |

Plus base provides catalog operations without Core. The router host checks execution-v2 compatibility.
The compatible-minor dependency range remains unchanged. Equal versions alone do not establish compatibility.
Tests use exact matched artifacts and isolated installations.

Publish Core first and verify its downloaded artifacts. Validate and publish Plus against that exact public wheel.
OS resolves its final public registry lock after both dependencies are public.
Publish OS next and the dependency-only bundle last. Verify public bytes after each stage.
Rebuild from the sdist and compare wheel payloads before publication.

The package replacement proof upgrades public Plus 0.23.0 to the selected 0.23.1 wheel.
Edited initialized copies, sibling copies, local variants and saved catalog settings remain unchanged.
New copies receive the selected bundled assets and source provenance.

Selected OpenCode and LAD native evidence remains limited to its accepted source, artifacts and configured routes.
The MCP command proof has separate transport, authentication and platform limits.
Live Paperclip proof is deferred. Native Learning, repair and full-factory claims remain outside the selected evidence.
Packaging checks and fake processes require no additional provider calls.
