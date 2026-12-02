#!/usr/bin/env bash
set -euo pipefail
bundle=$1
program=$2
shift 2
version=$(python3 .github/ci/release_artifact.py version)
export MILLRACE_TEST_CORE_WHEEL="$bundle/peers/millrace_ai-0.23.2-py3-none-any.whl"
export MILLRACE_TEST_CORE_SDIST="$bundle/peers/millrace_ai-0.23.2.tar.gz"
export MILLRACE_TEST_OS_PEER_WHEEL="$bundle/peers/millrace_os-0.23.2-py3-none-any.whl"
export MILLRACE_TEST_BASELINE_PLUS_WHEEL="$bundle/peers/millrace_plus-0.23.0-py3-none-any.whl"
export MILLRACE_TEST_PLUS_WHEEL="$bundle/dist/millrace_plus-${version}-py3-none-any.whl"
export MILLRACE_TEST_PLUS_SDIST="$bundle/dist/millrace_plus-${version}.tar.gz"

# Install the current verified archives in an environment owned by this invocation.
venv="$(mktemp -d "$RUNNER_TEMP/plus-test.XXXXXX")"
trap 'rm -rf -- "$venv"' EXIT
uv venv --python 3.12 "$venv"
test -x "$venv/bin/python"
uv pip install --python "$venv/bin/python" \
  pytest==9.1.1 hatchling==1.32.4 httpx==0.28.1 \
  "$MILLRACE_TEST_CORE_WHEEL" "$MILLRACE_TEST_OS_PEER_WHEEL" "$MILLRACE_TEST_PLUS_WHEEL"

test -x "$venv/bin/$program"
env -u PYTHONPATH PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PATH="$venv/bin:$PATH" \
  "$venv/bin/$program" "$@"
