"""Unit coverage for `build-pyz` and for what the built artifacts carry.

The dependency pins, and a real staging of the
package into a zipapp (with pip's vendoring step stubbed out, so no network).
The wheel/sdist case builds for real with ``python -m build --no-isolation``
and skips when `build`/`hatchling` are not installed (the `dev` extra has both).

Run from the repo root: ``python -m pytest tests/``.
"""

import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"

from dotagents.cli import build_pyz
from dotagents.cli.build_pyz import BuildPyz

#: Files planted in a copy of the tree that must never reach an artifact.
PRIVATE = ("AGENTS.local.md", "config.local.toml", "CLAUDE.md", "CLAUDE.local.md")


def test_no_tools_bundling_surface():
    """The repo's `tools/` is CI tooling and is not shipped in the .pyz.

    Cheap guard for the part of that promise a unit test can see: the command
    exposes no `--tools-dir` knob and never references a `_tools` destination.
    (That the built archive actually contains no tools/ entry is asserted by
    tools/pyz_smoke.sh, run in CI against a real build.)
    """
    assert not hasattr(BuildPyz, "tools_dir")
    source = (SRC / "dotagents" / "cli" / "build_pyz.py").read_text(encoding="utf-8")
    # Only the explanatory comment may mention it -- no code path may.
    code = "\n".join(
        line for line in source.splitlines() if not line.lstrip().startswith("#")
    )
    assert "_tools" not in code
    assert "tools_dir" not in code


def test_vendored_pins_are_the_declared_floors():
    """The .pyz vendors the FLOOR of each range pyproject.toml declares.

    The two copies are maintained by hand; a floor raised without moving the
    pin ships a zipapp bundling a version `pip install dotagents-cli` refuses.
    """
    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    floors = dict(re.findall(r"""["'](duho|pathapi|distlib|ruamel.yaml|tomli)>=([^,;"'\s]+)""", text))
    # The .pyz carries ruamel.yaml 0.19.1, the first release with no compiled package, while pip
    # installs take any release from 0.18.0 on.
    assert (floors.pop("ruamel.yaml"), BuildPyz.ruamel_yaml_version) == ("0.18.0", "0.19.1")
    assert floors == {
        "duho": BuildPyz.duho_version,
        "pathapi": BuildPyz.pathapi_version,
        "distlib": BuildPyz.distlib_version,
        "tomli": BuildPyz.tomli_version,
    }


def test_the_extras_build_pyz_vendors_are_pyprojects():
    """`--extras NAME` vendors what `pip install dotagents-cli[NAME]` installs,
    each at its floor; the two lists are kept by hand, so they are compared."""
    try:
        import tomllib
    except ImportError:  # Python < 3.11
        import tomli as tomllib
    declared = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    for name, requirements in build_pyz.EXTRA_REQUIREMENTS.items():
        assert list(requirements) == declared[name], name
    for name in ("uri", "http", "sftp", "s3", "repo"):
        assert name in build_pyz.EXTRA_REQUIREMENTS
    assert build_pyz._floor_pin("objpath[s3]>=0.1.0,<0.2") == "objpath[s3]==0.1.0"


def _copy_tree(dest: Path) -> Path:
    """A copy of the buildable project (no VCS, no .gitignore) with private
    files planted at the root and inside the package."""
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy2(REPO / name, dest / name)
    shutil.copytree(SRC, dest / "src", ignore=ignore)
    pkg = dest / "src" / "dotagents"
    for name in PRIVATE:
        (pkg / name).write_text("private\n", encoding="utf-8")
        (dest / name).write_text("private\n", encoding="utf-8")
    # `CLAUDE*` is case-sensitive: a lower-case module name is ordinary code.
    (pkg / "claude_probe.py").write_text("", encoding="utf-8")
    return dest


def _assert_clean(names: "list[str]", prefix: str) -> None:
    basenames = [n.rsplit("/", 1)[-1] for n in names]
    leaked = [n for n in names if re.search(r"\.local\.|(^|/)CLAUDE", n)]
    assert not leaked, "private files shipped: %s" % leaked
    assert prefix + "dotagents/AGENTS.md" in names
    assert prefix + "dotagents/py.typed" in names
    assert "claude_probe.py" in basenames


def test_pyz_leaves_private_files_out(tmp_path, monkeypatch):
    """A locally built pyz never carries `*.local.*` or `CLAUDE*` files.

    The package is staged exactly as a real build does; only pip's vendoring
    of duho/pathapi is stubbed, which touches nothing under test here.
    """
    (tmp_path / "proj").mkdir()
    proj = _copy_tree(tmp_path / "proj")
    fake_module = proj / "src" / "dotagents" / "cli" / "build_pyz.py"
    monkeypatch.setattr(build_pyz, "__file__", str(fake_module))
    calls = []
    monkeypatch.setattr(
        build_pyz.subprocess, "call", lambda argv, *a, **k: calls.append(argv) or 0
    )
    cmd = BuildPyz()
    cmd.out = tmp_path / "out" / "dotagents.pyz"
    assert cmd() == 0
    assert calls and "--target" in calls[0]
    names = zipfile.ZipFile(cmd.out).namelist()
    _assert_clean(names, "")


def test_wheel_and_sdist_leave_private_files_out(tmp_path):
    """`python -m build` output carries the package and no private files,
    on the pyproject excludes alone (the copy has no .gitignore)."""
    pytest.importorskip("build")
    pytest.importorskip("hatchling")
    proj = tmp_path / "proj"
    proj.mkdir()
    _copy_tree(proj)
    out = tmp_path / "dist"
    proc = subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation", "--sdist", "--wheel",
         "--outdir", str(out), str(proj)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    (wheel,) = out.glob("*.whl")
    (sdist,) = out.glob("*.tar.gz")
    _assert_clean(zipfile.ZipFile(wheel).namelist(), "")
    with tarfile.open(sdist) as tar:
        members = [m.name.split("/", 1)[1] for m in tar.getmembers() if "/" in m.name]
    _assert_clean(members, "src/")
    metadata = zipfile.ZipFile(wheel).read(
        next(n for n in zipfile.ZipFile(wheel).namelist() if n.endswith(".dist-info/METADATA"))
    ).decode("utf-8")
    assert "License-Expression: MIT" in metadata
    # The version is single-sourced from `dotagents.__version__`.
    from dotagents import __version__

    assert "\nVersion: %s\n" % __version__ in metadata
    assert wheel.name.startswith("dotagents_cli-%s-" % __version__)
