"""Tests for integration release settings."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import yaml

INTEGRATION_PATH = (
    Path(__file__).parents[1] / "custom_components" / "ocea_smart_building"
)
CI_WORKFLOW_PATH = Path(__file__).parents[1] / ".github" / "workflows" / "ci.yml"
RELEASE_WORKFLOW_PATH = (
    Path(__file__).parents[1] / ".github" / "workflows" / "release.yml"
)


def _assert_ci_quality_gate(workflow: str) -> None:
    """Assert the CI workflow keeps every required validation."""
    assert "uses: actions/checkout@v6" in workflow
    assert "fetch-depth: 2" in workflow
    assert (
        "uses: astral-sh/setup-uv@08807647e7069bb48b6ef5acd8ec9567f424441b"
        in workflow
    )
    assert 'python-version: "3.14.2"' in workflow
    assert "--with homeassistant==2026.7.3" in workflow
    assert "--with pytest-homeassistant-custom-component" in workflow
    assert "python -m pytest -q" in workflow
    assert 'uvx --from "openapi-spec-validator==0.7.2"' in workflow
    assert "openapi-spec-validator docs/api/openapi.yaml" in workflow
    assert "uses: actions/setup-go@v6" in workflow
    assert 'go-version: "1.26.1"' in workflow
    assert '--with "jsonschema==4.25.1" --with pyyaml' in workflow
    assert "python scripts/validate_api_fixtures.py" in workflow
    assert 'uvx --from "ruff==0.16.1"' in workflow
    assert "ruff check custom_components tests" in workflow
    assert "--with mypy==1.18.2" in workflow
    assert "python -m mypy --strict --disallow-any-explicit --follow-imports=silent" in workflow
    assert "custom_components/ocea_smart_building/ocea" in workflow
    assert "--with pytest-cov==7.1.0" in workflow
    assert "--cov=custom_components.ocea_smart_building.ocea" in workflow
    assert "python3 scripts/check_ocea_coverage.py" in workflow
    assert "python -m compileall -q custom_components tests ocea_cli.py" in workflow
    assert "python3 -m json.tool" in workflow
    assert "custom_components/ocea_smart_building/manifest.json" in workflow
    assert "custom_components/ocea_smart_building/strings.json" in workflow
    assert "custom_components/ocea_smart_building/translations/en.json" in workflow
    assert "custom_components/ocea_smart_building/translations/fr.json" in workflow
    assert "git diff --check HEAD^ HEAD" in workflow


def _load_constants() -> ModuleType:
    """Load integration constants without importing Home Assistant."""
    spec = importlib.util.spec_from_file_location(
        "ocea_smart_building_const",
        INTEGRATION_PATH / "const.py",
    )
    assert spec is not None
    assert spec.loader is not None
    constants = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(constants)
    return constants


def test_manifest_and_user_agent_versions_are_aligned() -> None:
    """Test manifest, integration, and User-Agent versions match."""
    manifest = json.loads(
        (INTEGRATION_PATH / "manifest.json").read_text(encoding="utf-8")
    )
    constants = _load_constants()

    assert constants.INTEGRATION_VERSION == manifest["version"]
    assert manifest["name"] == "OCEA Smart Building"
    assert f"Home-Assistant-OCEA-Smart-Building/{manifest['version']}" in constants.UA


def test_release_workflow_is_tag_only() -> None:
    """Test normal branch pushes cannot publish a GitHub release."""
    workflow = RELEASE_WORKFLOW_PATH.read_text(encoding="utf-8")

    assert 'tags:\n      - "v*.*.*"' in workflow
    assert "branches:" not in workflow
    assert "permissions:\n  contents: write" in workflow
    assert "uses: actions/checkout@v4" in workflow
    assert "fetch-depth: 0" in workflow
    assert 're.fullmatch(r"v\\d+\\.\\d+\\.\\d+", tag)' in workflow
    assert 'manifest["version"] != version' in workflow
    assert "constants.INTEGRATION_VERSION != version" in workflow
    assert "expected_user_agent not in constants.UA" in workflow
    assert '--title "OCEA Smart Building $GITHUB_REF_NAME"' in workflow
    assert 'gh release create "$GITHUB_REF_NAME"' in workflow
    assert '--verify-tag' in workflow
    assert '--latest' in workflow
    assert "previous_tag=$(git describe --tags" in workflow
    assert "/compare/$previous_tag...$GITHUB_REF_NAME" in workflow


def test_ci_workflow_validates_main_and_pull_requests() -> None:
    """Test CI runs the required checks without publishing releases."""
    workflow = CI_WORKFLOW_PATH.read_text(encoding="utf-8")

    assert "push:\n    branches:\n      - main" in workflow
    assert "pull_request:\n    branches:\n      - main" in workflow
    assert "workflow_dispatch:" in workflow
    assert "cancel-in-progress: true" in workflow
    assert "permissions:\n  contents: read" in workflow
    _assert_ci_quality_gate(workflow)
    assert "gh release create" not in workflow


def test_ci_runs_quality_scale_tests_as_a_blocking_part_of_pytest() -> None:
    """Ensure the complete pytest suite runs once and cannot be ignored."""
    workflow = yaml.load(CI_WORKFLOW_PATH.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["validate"]
    assert job.get("continue-on-error", "false") == "false"
    pytest_steps = [
        step for step in job["steps"] if "python -m pytest" in step.get("run", "")
    ]
    assert len(pytest_steps) == 1
    step = pytest_steps[0]
    command = step["run"].replace("${{ runner.temp }}", "/tmp").split()
    pytest_args = command[command.index("pytest") + 1:]
    assert pytest_args[0] == "-q"
    assert all(
        argument.startswith(("--cov=", "--cov-report="))
        for argument in pytest_args[1:]
    )
    assert step.get("continue-on-error", "false") == "false"
    assert not step.get("if")


def test_ci_checks_openapi_key_order() -> None:
    """Keep recursive OpenAPI key ordering as a blocking CI check."""
    workflow = yaml.load(CI_WORKFLOW_PATH.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["validate"]["steps"]
    checks = [step for step in steps if step.get("name") == "Check OpenAPI key order"]
    assert len(checks) == 1
    step = checks[0]
    assert step["run"] == (
        "go run github.com/mikefarah/yq/v4@v4.45.4 -e "
        """'[.. | select(tag == "!!map") | ((keys | to_json) == """
        """(keys | sort | to_json))] | all' docs/api/openapi.yaml"""
    )
    assert step.get("continue-on-error", "false") == "false"
    assert not step.get("if")
