from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tarfile
import tomllib
from importlib import import_module
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = PROJECT_ROOT / "src" / "millrace_plus" / "skills"
RELEASE_IDENTITY = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())[
    "project"
]["version"]
PACKAGE_DOCS = (
    "docs/authoring.md",
    "docs/public-validation.md",
    "docs/release.md",
    "docs/workflows.md",
    "docs/catalog.md",
    "docs/subworkflows.md",
    "docs/paperclip.md",
)


def test_millrace_plus_import_is_metadata_only(monkeypatch) -> None:
    import importlib.metadata
    import importlib.resources

    def forbidden_entry_points(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("millrace_plus import must not load entry points")

    def forbidden_resource_files(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("millrace_plus import must not read package resources")

    monkeypatch.setattr(importlib.metadata, "entry_points", forbidden_entry_points)
    monkeypatch.setattr(importlib.resources, "files", forbidden_resource_files)
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "src"))

    package_names = ("millrace", "millrace_plus")
    prior_modules = {
        name: sys.modules.pop(name) for name in package_names if name in sys.modules
    }
    try:
        module = import_module("millrace_plus")

        assert module.__version__ == RELEASE_IDENTITY
        assert module.__all__ == ("__version__",)
        assert "millrace" not in sys.modules
        assert all(
            name.startswith("_") for name in vars(module) if name != "annotations"
        )
    finally:
        for name in package_names:
            sys.modules.pop(name, None)
        sys.modules.update(prior_modules)


def test_pyproject_declares_narrow_distribution_metadata() -> None:
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())

    assert pyproject["build-system"]["build-backend"] == "hatchling.build"
    assert pyproject["project"]["name"] == "millrace-plus"
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", pyproject["project"]["version"])
    assert pyproject["project"]["requires-python"] == ">=3.11"
    assert pyproject["project"].get("dependencies", []) == []
    assert pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == [
        "src/millrace_plus"
    ]
    assert (
        "force-include" not in pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]
    )
    assert (
        "docs/*.md"
        in pyproject["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
    )

    project_metadata = pyproject["project"]
    # v0.23 successor: assert "scripts" not in project_metadata
    #   -> exact console script table
    assert project_metadata["scripts"] == {
        "millrace-plus": "millrace_plus.router.cli:cli",
    }
    # v0.23 successor: no optional-dependencies table -> exact router extra
    assert project_metadata["optional-dependencies"] == {
        "router": ["millrace-ai>=0.23.0,<0.24.0"],
    }
    assert "gui-scripts" not in project_metadata
    assert "entry-points" not in project_metadata
    assert "entry-points" not in pyproject.get("project", {})


def test_package_version_matches_release_identity() -> None:
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())
    module = import_module("millrace_plus")

    assert pyproject["project"]["version"] == RELEASE_IDENTITY
    assert module.__version__ == RELEASE_IDENTITY


def test_sdist_includes_package_docs_and_skills(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTHONPATH", None)
    if "MILLRACE_TEST_PLUS_SDIST" in os.environ:
        sdist = Path(os.environ["MILLRACE_TEST_PLUS_SDIST"])
    else:
        subprocess.run(
            [
                "uv",
                "build",
                "--sdist",
                "--out-dir",
                str(tmp_path),
                "--clear",
                # v0.23 successor: uv build argv without --offline -> with --offline
                "--offline",
            ],
            cwd=PROJECT_ROOT,
            check=True,
            env=env,
        )
        sdists = sorted(tmp_path.glob("*.tar.gz"))
        assert len(sdists) == 1

        sdist = sdists[0]

    with tarfile.open(sdist) as archive:
        names = set(archive.getnames())
        skill_payloads = {}
        for skill_path in SKILL_ROOT.rglob("*"):
            if skill_path.is_file() and not skill_path.is_symlink():
                relative_path = skill_path.relative_to(PROJECT_ROOT).as_posix()
                archive_path = next(
                    name for name in names if name.endswith(f"/{relative_path}")
                )
                member = archive.extractfile(archive_path)
                assert member is not None
                skill_payloads[relative_path] = member.read()

    for ci_file in (
        "workflows/public-ci.yml",
        "ci/release_artifact.py",
        "ci/public_artifacts.py",
        "ci/matched_suite.py",
        "ci/matched_test.sh",
    ):
        assert any(name.endswith(f"/.github/{ci_file}") for name in names)
    for doc_path in PACKAGE_DOCS:
        assert any(name.endswith(f"/{doc_path}") for name in names)
    for skill_path in SKILL_ROOT.rglob("*"):
        if skill_path.is_file() and not skill_path.is_symlink():
            relative_path = skill_path.relative_to(PROJECT_ROOT).as_posix()
            assert skill_payloads[relative_path] == skill_path.read_bytes()


def test_source_tree_does_not_shadow_runtime_or_import_private_runtime_code() -> None:
    assert not (PROJECT_ROOT / "src" / "millrace").exists()

    source_files = list((PROJECT_ROOT / "src").rglob("*.py"))
    source_text = "\n".join(path.read_text() for path in source_files)

    # v0.23 successor: assert "import millrace" / "from millrace." not in source_text
    #   -> AST allowlist: no millrace imports outside router; inside router only
    #      millrace.router.{execution,process,control,cli}; no private imports
    router_root = PROJECT_ROOT / "src" / "millrace_plus" / "router"
    allowed_router_core = {
        "millrace.router.execution",
        "millrace.router.process",
        "millrace.router.control",
        "millrace.router.cli",
    }
    for path in source_files:
        text = path.read_text()
        imported: list[str] = []
        for node in ast.walk(ast.parse(text, filename=str(path))):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if node.module == "millrace.router":
                    imported.extend(
                        f"millrace.router.{alias.name}" for alias in node.names
                    )
                else:
                    imported.append(node.module)
        core_imports = {name for name in imported if name.split(".")[0] == "millrace"}
        if router_root in path.parents:
            assert core_imports <= allowed_router_core, path
            for forbidden_text in (
                "millrace.router.store",
                "millrace.router.records",
                "sqlite3",
            ):
                assert forbidden_text not in text, (path, forbidden_text)
            assert not re.search(
                r"from millrace\.router(?:\.[\w.]+)?\s+import\s+_", text
            ), path
        else:
            assert not core_imports, path
    for forbidden in (
        "millrace.kernel",
        "millrace.substrate._",
        "millrace.operator.package_doctor",
        "workflow_package_registry",
        "load_entry_point",
    ):
        assert forbidden not in source_text


def test_official_package_data_declares_selected_vendor_selection_assets() -> None:
    """Stock examples and LAD are ordinary graph folders, with distinct bounds."""
    root = PROJECT_ROOT / "src/millrace_plus/workflows"
    assert sorted(p.name for p in root.iterdir() if p.is_dir()) == [
        "cicd",
        "cicd-v2",
        "document-review",
        "hardware-demo",
        "lad",
        "lad-service",
        "software-change",
        "software-factory",
    ]
    for name in ("document-review", "software-change"):
        folder = root / name
        graph = json.loads((folder / "workflow.json").read_text())
        assert graph["format"] == "millrace-router/v3"
        assert set(graph["planes"]) == {"main"}
        assert graph["planes"]["main"]["workspace"] == "."
        assert graph["limits"] == {"max_invocations": 16, "max_elapsed_seconds": 86400}
        assert graph["defaults"]["timeout_seconds"] == 1800
        for asset in graph["control_files"]:
            assert (folder / asset).is_file(), asset
        assert all("skill" not in name for name in graph["control_files"])


def test_lad_package_inventory_matches_admitted_workflow_assets() -> None:
    root = PROJECT_ROOT / "src/millrace_plus/workflows/lad"
    roles = {
        "recon",
        "planner",
        "manager",
        "builder",
        "checker",
        "fixer",
        "doublechecker",
        "troubleshooter",
        "consultant",
        "updater",
        "learning",
        "arbiter",
    }
    expected = {
        "workflow.json",
        "README.md",
        "PROVENANCE.md",
        "provenance.json",
        "licenses/lad-factory-Apache-2.0.txt",
        "profiles/claude.json",
        "foreground/README.md",
        "learning/README.md",
        "context/contracts.md",
        "context/role-contracts.md",
        "context/routes.md",
        "context/harness.md",
        "context/routing-policy.json",
        "context/provider-policy.json",
        "templates/goal.md",
        "templates/bootstrap.md",
        "templates/state.md",
        "templates/assignment.md",
        "templates/packet.md",
        "templates/result.md",
        "scripts/lad_state.py",
        "scripts/init_session.py",
        "scripts/setup_intake.py",
        "scripts/prepare_role.py",
        "scripts/accept_role.py",
        "scripts/boundaries.py",
        "scripts/learning_seam.py",
        "scripts/session_compat.py",
        "scripts/presentation.py",
        "scripts/provider_wait.py",
        "scripts/engineering_feedback.py",
        "context/engineering-profile.example.json",
        *(f"prompts/{role}.md" for role in roles),
    }
    actual = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    assert len(expected) == 44
    assert actual == expected
    assert not any(path.is_symlink() for path in root.rglob("*"))
    graph = json.loads((root / "workflow.json").read_text())
    assert graph["format"] == "millrace-router/v4"
    assert set(graph["planes"]) == {"foreground", "learning"}
    assert graph["limits"] == {"max_parallel_invocations": 2}
    for plane in graph["planes"].values():
        for node in plane["nodes"].values():
            assert node["invoke"]["timeout_seconds"] == (
                1800 if node["invoke"]["binding"] == "claude" else 90
            )
    assert all((root / asset).is_file() for asset in graph["control_files"])
    license_text = (root / "licenses/lad-factory-Apache-2.0.txt").read_text()
    assert "Apache License" in license_text


def test_paperclip_local_esm_package_has_no_package_dependencies() -> None:
    root = PROJECT_ROOT / "src/millrace_plus/integrations/paperclip"
    package = json.loads((root / "package.json").read_text())
    assert package == {
        "name": "@millrace/paperclip-adapter",
        "version": "0.23.1",  # Retained independently versioned integration.
        "type": "module",
        "exports": {".": "./index.js"},
        "engines": {"node": ">=24.11.0"},
        "license": "Apache-2.0",
    }
    assert {path.name for path in root.iterdir()} == {
        "package.json",
        "index.js",
        "README.md",
    }


def test_plus_candidate_targets_reviewed_core_minimum_and_defers_experiment() -> None:
    """Candidate equality is insufficient; the execution contract remains required."""
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())
    assert pyproject["project"]["optional-dependencies"] == {
        "router": ["millrace-ai>=0.23.0,<0.24.0"]
    }
    assert (
        "millrace-router-execution/v2"
        in (PROJECT_ROOT / "src/millrace_plus/router/__init__.py").read_text()
    )
    workflows = PROJECT_ROOT / "src/millrace_plus/workflows"
    for folder in workflows.iterdir():
        if folder.is_dir():
            if folder.name == "hardware-demo":
                graph = json.loads((folder / "workflow.json").read_text())
                assert graph["format"] == "millrace-router/v4"
                assert graph["limits"] == {"max_parallel_invocations": 1}
                assert set(graph["planes"]) == {"main"}
                assert set(graph["bindings"]) == {"command"}
                assert not (folder / "profiles").exists()
                for asset in graph["control_files"]:
                    assert (folder / asset).is_file()
                continue
            if folder.name == "lad-service":
                graph = json.loads((folder / "workflow.json").read_text())
                assert graph["format"] == "millrace-router/v4"
                assert set(graph["planes"]) == {"service"}
                bindings = {
                    node["invoke"]["binding"]
                    for node in graph["planes"]["service"]["nodes"].values()
                }
                assert bindings == {"command"}
                assert not (folder / "profiles").exists()
                continue
            if folder.name == "cicd-v2":
                graph = json.loads((folder / "workflow.json").read_text())
                assert graph["format"] == "millrace-router/v4"
                assert set(graph["planes"]) == {"main"}
                assert set(graph["bindings"]) == {
                    "command",
                    "investigate",
                    "repair",
                    "review",
                }
                for asset in graph["control_files"]:
                    assert (folder / asset).is_file()
                continue
            if folder.name == "software-factory":
                graph = json.loads((folder / "workflow.json").read_text())
                assert graph["format"] == "millrace-router/v4"
                assert set(graph["planes"]) == {"factory"}
                bindings = {"command", "investigate", "repair", "review"}
                assert set(graph["bindings"]) == bindings
                assert {
                    node["invoke"]["binding"]
                    for node in graph["planes"]["factory"]["nodes"].values()
                } == bindings
                for name, binding in graph["bindings"].items():
                    assert binding["adapter"] == "command"
                    assert binding["contract"] == "millrace-command/v1"
                    assert binding["executable"] == (
                        "python3" if name == "command" else "cicd_agent"
                    )
                    assert binding["config"] == {}
                assert not (folder / "profiles").exists()
                for asset in graph["control_files"]:
                    assert (folder / asset).is_file()
                continue
            if folder.name == "cicd":
                graph = json.loads((folder / "workflow.json").read_text())
                assert graph["format"] == "millrace-router/v4"
                assert set(graph["planes"]) == {"main"}
                bindings = {
                    node["invoke"]["binding"]
                    for node in graph["planes"]["main"]["nodes"].values()
                }
                assert bindings == {"agent", "command"}
                assert set(graph["bindings"]) == bindings
                for binding in graph["bindings"].values():
                    assert binding["adapter"] == "command"
                    assert binding["contract"] == "millrace-command/v1"
                assert not (folder / "profiles").exists()
                continue
            profile = json.loads((folder / "profiles/claude.json").read_text())
            assert profile == {
                "format": "millrace-claude-print-profile/v1",
                "claude_version": "2.1.296",
            }
