# Millrace Plus release policy

## 0.23.3 release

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

Public CI and the `v0.23.3` publication workflow verify the public Core wheel and
sdist and the public OS wheel by registry status and SHA-256. Both run the full
matched Plus suite and check every collected case for failures, errors, and
unexpected skips. [Public validation](public-validation.md)

Publication verifies that the tag and package version match the checked commit.
It builds Plus and checks both artifacts against the frozen SHA-256 manifest.
An all-zero placeholder digest fails validation. The publish job checks the
artifact set and digests again before uploading.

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
