"""Tests for the scripts that build the Homebrew bundle and write the formula."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
TAG = "v9.8.7"
NAME = "ccreport-homebrew-9.8.7"
WHEEL = "ccreport-9.8.7-py3-none-any.whl"


@pytest.fixture
def tap(tmp_path: Path) -> Path:
    """Create a tap checkout that already has a formula."""
    formulas = tmp_path / "tap" / "Formula"
    formulas.mkdir(parents=True)
    (formulas / "ccreport.rb").write_text("old\n")
    return formulas.parent


def _publish(tmp_path: Path, members: list[str]) -> Path:
    """Write a release bundle with these members and return its path."""
    release = tmp_path / "releases" / TAG
    release.mkdir(parents=True)
    source = tmp_path / "source"
    source.write_text("content\n")
    bundle = release / f"{NAME}.tar.gz"
    with tarfile.open(bundle, "w:gz") as tar:
        for member in members:
            tar.add(source, f"{NAME}/{member}")
    return bundle


def _update(tmp_path: Path, tap: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(SCRIPTS / "update-homebrew"), TAG, str(tap)],
        env={**os.environ, "RELEASE_BASE_URL": (tmp_path / "releases").as_uri(), "RETRY_DELAY": "0"},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_writes_formula(tmp_path: Path, tap: Path) -> None:
    """The formula gets the bundle's URL and hash and keeps no placeholder."""
    bundle = _publish(tmp_path, [WHEEL, "requirements.txt"])
    result = _update(tmp_path, tap)
    assert result.returncode == 0, result.stderr

    formula = (tap / "Formula" / "ccreport.rb").read_text()
    digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
    assert f'  url "{bundle.as_uri()}"\n' in formula
    assert f'  sha256 "{digest}"\n' in formula
    assert "@URL@" not in formula
    assert "@SHA256@" not in formula


@pytest.mark.parametrize(
    "members", [None, ["requirements.txt"], [WHEEL], ["ccreport-9.8.6-py3-none-any.whl"]],
)
def test_bad_bundle_leaves_tap_unchanged(tmp_path: Path, tap: Path, members: list[str] | None) -> None:
    """A missing or incomplete bundle fails before the formula is written."""
    if members is not None:
        _publish(tmp_path, members)
    assert _update(tmp_path, tap).returncode != 0
    assert (tap / "Formula" / "ccreport.rb").read_text() == "old\n"


def test_error_page_leaves_tap_unchanged(tmp_path: Path, tap: Path) -> None:
    """A download that is not a tarball fails before the formula is written."""
    _publish(tmp_path, []).write_text("Not Found")
    assert _update(tmp_path, tap).returncode != 0
    assert (tap / "Formula" / "ccreport.rb").read_text() == "old\n"


def test_bundle_has_wheel_and_hashed_requirements(tmp_path: Path) -> None:
    """The bundle has the wheel and a hash for every locked dependency."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "dist").mkdir()
    shutil.copy(SCRIPTS / "homebrew-bundle", repo / "scripts")
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copy(ROOT / name, repo)
    (repo / "dist" / WHEEL).write_text("wheel\n")

    subprocess.run([str(repo / "scripts" / "homebrew-bundle"), TAG], check=True, timeout=30)

    with tarfile.open(repo / "dist" / f"{NAME}.tar.gz") as tar:
        assert f"{NAME}/{WHEEL}" in tar.getnames()
        member = tar.extractfile(f"{NAME}/requirements.txt")
        assert member is not None
        requirements = member.read().decode()
    pinned = [line for line in requirements.splitlines() if "==" in line]
    assert any(line.startswith("meteorjson==") for line in pinned)
    assert not any(line.startswith(("ccreport", "pytest")) for line in pinned)
    # pip's hash-checking mode refuses a requirement without one.
    assert all(line.endswith("\\") for line in pinned)
    assert requirements.count("--hash=sha256:") >= len(pinned)


def test_bundle_needs_the_wheel_of_that_version() -> None:
    """The bundle script fails when no wheel was built for the version."""
    result = subprocess.run(
        [str(SCRIPTS / "homebrew-bundle"), TAG], capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 1
    assert WHEEL in result.stderr
