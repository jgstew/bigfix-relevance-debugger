"""Repo config that has to agree across files, so CI's gates can't contradict each other."""

from __future__ import annotations

import datetime
import json
import re
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement

ROOT = Path(__file__).parents[2]


def locked_version(package: str) -> str:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    return next(p["version"] for p in lock["package"] if p["name"] == package)


def pre_commit_rev_version(repo: str) -> str:
    """The `# vX.Y.Z` comment on a SHA-pinned hook repo's `rev:` line."""
    config = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    match = re.search(
        rf"repo:\s*https://github\.com/{re.escape(repo)}\s*\n\s*rev:\s*\S+\s*#\s*v?(\S+)", config
    )
    assert match, f"no SHA-pinned rev with a version comment for {repo}"
    return match.group(1)


def test_requires_python_is_3_11_5():
    # The floor across jgstew's BigFix tools: dependencies have started to need
    # 3.11.5 (every fixed soupsieve, for one), and a bare >=3.11 makes uv keep
    # a vulnerable release for 3.11.0-3.11.4.
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["requires-python"] == ">=3.11.5"


def test_pre_commit_ruff_matches_the_locked_ruff():
    # test.yaml runs `uv run ruff` (uv.lock) and pre-commit.yaml runs the
    # ruff-pre-commit hook; both gate a release, so a formatting difference
    # between two ruff versions would fail one of them whatever the code says.
    assert pre_commit_rev_version("astral-sh/ruff-pre-commit") == locked_version("ruff")


# jgstew's own libraries: this app is developed alongside them and often
# needs a release the day it ships, so they skip the cooldown.
JGSTEW_PACKAGES = {
    "bigfix-relevance-analyzer",
    "bigfix-remote-client-relevance",
    "bigfix-remote-session-relevance",
}


def uv_settings() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"]


def test_dependencies_have_a_seven_day_cooldown():
    assert uv_settings()["exclude-newer"] == "7 days"


# Temporary exemptions, each until its pinned floor is 7 days old: the
# cooldown came in after these floors were raised to releases from that week.
# Remove the entry (here and in pyproject.toml) once its date has passed.
TEMPORARY: dict[str, datetime.date] = {}


def test_jgstew_packages_and_only_they_skip_the_cooldown():
    exempt = uv_settings()["exclude-newer-package"]
    assert exempt == dict.fromkeys(JGSTEW_PACKAGES | set(TEMPORARY), "0 days")


def test_no_temporary_exemption_outlives_its_date():
    expired = sorted(name for name, until in TEMPORARY.items() if datetime.date.today() > until)
    assert not expired, (
        f"cooldown exemptions past their date: {expired}; remove them from "
        "exclude-newer-package in pyproject.toml and from TEMPORARY here, then `uv lock`"
    )


def test_every_jgstew_package_is_a_dependency():
    # a library dropped from the dependencies shouldn't keep its exemption
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    names = {re.split(r"[\[<>=!~; ]", d, maxsplit=1)[0] for d in project["dependencies"]}
    assert names >= JGSTEW_PACKAGES


def test_jgstew_dependencies_allow_minor_updates_but_not_the_next_major():
    # Same-major releases of jgstew's libraries are taken as they come (and
    # skip the cooldown); a new major is a breaking change to adopt on purpose.
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    for dep in project["dependencies"]:
        name = re.split(r"[\[<>=!~; ]", dep, maxsplit=1)[0]
        if name not in JGSTEW_PACKAGES:
            continue
        floor = re.search(r">=\s*(\d+)[.\d]*", dep)
        assert floor, f"{dep}: no >= floor"
        assert re.search(rf",\s*<\s*{int(floor.group(1)) + 1}(\.0)*\s*$", dep), (
            f"{dep}: needs an upper bound of <{int(floor.group(1)) + 1}"
        )


# --- mobile: the headless modules ship to iOS and Android without NiceGUI ----

MOBILE_PLATFORMS = ("arm64-apple-ios", "arm64-apple-ios-simulator", "aarch64-linux-android")


def dependencies() -> list[Requirement]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    return [Requirement(d) for d in project["dependencies"]]


@pytest.mark.parametrize(
    ("sys_platform", "wanted"),
    [("ios", False), ("android", False), ("darwin", True), ("linux", True), ("win32", True)],
)
def test_nicegui_is_desktop_only(sys_platform, wanted):
    [nicegui] = [r for r in dependencies() if r.name == "nicegui"]
    assert nicegui.marker is not None
    assert nicegui.marker.evaluate({"sys_platform": sys_platform}) is wanted


def test_only_nicegui_is_left_off_mobile():
    """The headless modules need every other dependency on iOS and Android too."""
    assert [r.name for r in dependencies() if r.marker is not None] == ["nicegui"]


@pytest.mark.parametrize("path", [".github/workflows/test.yaml", "scripts/ci_local.sh"])
def test_ci_and_ci_local_resolve_for_every_mobile_platform(path):
    """AGENTS.md: change test.yaml and ci_local.sh together."""
    text = (ROOT / path).read_text(encoding="utf-8")
    assert "--only-binary :all:" in text
    for platform in MOBILE_PLATFORMS:
        assert platform in text, f"{path} doesn't resolve for {platform}"


def workflow(name: str) -> str:
    return (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")


def smoke_oses(event_name: str, macos_input: object) -> list[str]:
    """Evaluate test.yaml's smoke `os:` matrix expression for one trigger.

    GitHub's `&&`/`||` return an operand, as Python's `and`/`or` do, and an
    input a trigger doesn't define is null, so translating the expression is
    enough to check which runners each trigger gets.
    """
    match = re.search(r"^\s*os:\s*\$\{\{(.+)\}\}\s*$", workflow("test.yaml"), re.MULTILINE)
    assert match, "test.yaml's smoke matrix `os:` isn't a single ${{ }} expression"
    expr = (
        match.group(1)
        .replace("fromJSON", "json_loads")
        .replace("github.event_name", "event_name")
        .replace("inputs.macos", "macos")
        .replace("&&", " and ")
        .replace("||", " or ")
    )
    names = {"json_loads": json.loads, "event_name": event_name, "macos": macos_input}
    return eval(expr, {"__builtins__": {}}, names)  # our own workflow file, no builtins


@pytest.mark.parametrize(
    ("event_name", "macos_input", "wanted"),
    [
        ("pull_request", None, True),
        ("push", None, False),
        # a release run calls test.yaml with the caller's event and its input
        ("push", False, False),
        ("workflow_dispatch", False, False),
        ("workflow_dispatch", True, True),
    ],
)
def test_macos_smoke_runs_by_default_only_on_pull_requests(event_name, macos_input, wanted):
    """macOS runners queue for a long time, so main and release runs opt in to them."""
    oses = smoke_oses(event_name, macos_input)
    assert {"ubuntu-latest", "windows-latest"} <= set(oses)
    assert ("macos-26-intel" in oses) is wanted


@pytest.mark.parametrize("name", ["test.yaml", "tag_and_release.yaml"])
def test_manual_and_called_runs_can_opt_in_to_macos(name):
    """Each `macos` input is a boolean that defaults to off."""
    text = workflow(name)
    triggers = (
        ["workflow_dispatch", "workflow_call"] if name == "test.yaml" else ["workflow_dispatch"]
    )
    for trigger in triggers:
        block = re.search(rf"^  {trigger}:\n((?:    .*\n|\n)+)", text, re.MULTILINE)
        assert block, f"{name} has no {trigger} inputs"
        assert re.search(
            r"macos:\n(?:\s+description:.*\n)?\s+type: boolean\n\s+default: false", block.group(1)
        ), f"{name}'s {trigger} has no boolean `macos` input defaulting to false"


def test_release_passes_its_macos_choice_to_the_test_gate():
    text = workflow("tag_and_release.yaml")
    gate = re.search(r"^  test:\n((?:    .*\n)+)", text, re.MULTILINE)
    assert gate
    # `== true`: on a push the input is null, which must mean false
    assert "macos: ${{ inputs.macos == true }}" in gate.group(1)


def test_every_pytest_run_measures_branch_coverage_against_a_floor():
    """Issue 60: CI's plain `pytest` measures coverage and fails below the floor.

    The floor is only ever raised, so this pins that there is one, not its value.
    """
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "--cov" in config["tool"]["pytest"]["ini_options"]["addopts"].split()
    coverage = config["tool"]["coverage"]
    assert coverage["run"]["source"] == ["bigfix_relevance_debugger"]
    assert coverage["run"]["branch"] is True
    assert coverage["report"]["fail_under"] > 0
    assert "uv run --frozen pytest\n" in workflow("test.yaml")
    assert "coverage report --format=markdown" in workflow("test.yaml")
