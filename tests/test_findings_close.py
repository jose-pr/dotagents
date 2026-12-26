"""`findings done` is refused without evidence: a commit on origin, the owner's words, or a moved-to."""

import subprocess

import pytest
from _helpers import run_cmd as _run

from dotagents._closing import Evidence
from test_findings_cmd import findings_mod  # noqa: F401  (the fixture that loads the command module)

OWNER = {"owner": "leave it", "date": "2026-01-02"}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def project(tmp_path):
    """`(store_root, sha, repo)`: a clone with one pushed commit and a finding."""
    origin, repo = tmp_path / "origin.git", tmp_path / "proj"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
        git(repo, "config", key, value)
    git(repo, "remote", "add", "origin", str(origin))
    (repo / "a").write_text("a", encoding="utf-8")
    git(repo, "add", "a")
    git(repo, "commit", "-q", "-m", "a")
    git(repo, "push", "-q", "-u", "origin", "main")
    return repo / ".agents" / "findings", git(repo, "rev-parse", "HEAD"), repo


def test_done_without_evidence_points_at_review(findings_mod, project):
    root, _, _ = project
    store = findings_mod.FindingsStore(root)
    store.add("slow start", name="slow")
    with pytest.raises(SystemExit, match="findings set slow --attr status=review"):
        store.done("slow", "not a defect")
    assert (root / "active" / "slow.md").is_file()


def test_done_with_a_pushed_commit_records_it_and_reopen_drops_it(findings_mod, project):
    root, sha, _ = project
    store = findings_mod.FindingsStore(root)
    store.add("slow start", name="slow")
    done = store.done("slow", "fixed", Evidence(commits=[sha[:10]]))
    assert done.meta["commits"] == [sha]
    assert "- commit " + sha in done.path.read_text(encoding="utf-8")
    assert store.require("slow").meta["commits"] == [sha]
    assert "commits" not in store.reopen("slow").meta


def test_an_unpushed_commit_a_branch_name_and_a_named_platform_are_refused(findings_mod, project):
    root, sha, repo = project
    store = findings_mod.FindingsStore(root)
    store.add("breaks on Android", name="droid")
    with pytest.raises(SystemExit, match="--verified"):
        store.done("droid", "fixed", Evidence(commits=[sha]))
    with pytest.raises(SystemExit, match="not a commit id"):
        store.done("droid", "fixed", Evidence(commits=["main"]))
    git(repo, "commit", "-q", "--allow-empty", "-m", "local only")
    with pytest.raises(SystemExit, match="not on origin/main"):
        store.done("droid", "fixed", Evidence(commits=[git(repo, "rev-parse", "HEAD")], verified="Waydroid"))
    assert store.done("droid", "fixed", Evidence(commits=[sha], verified="Waydroid")).meta["verified"] == "Waydroid"


def test_set_cannot_close_and_review_stays_listed(findings_mod, project, capsys):
    root, _, _ = project
    F = findings_mod.Findings
    _run(F.Add, description="waits", name="waits", dir=root)
    for status in ("processed", "wontfix", "./processed"):
        with pytest.raises(SystemExit):
            _run(F.Set, name="waits", attrs=["status=" + status], dir=root)
    _run(F.Set, name="waits", attrs=["status=review"], dir=root)
    assert (root / "review" / "waits.md").is_file()
    capsys.readouterr()
    _run(F.List, dir=root)
    assert capsys.readouterr().out == "[review] waits: waits\n"
    _run(F.Done, name="waits", resolution="declined", dir=root, **OWNER)
    assert store_status(findings_mod, root, "waits") == "processed"


def store_status(findings_mod, root, name):
    return findings_mod.FindingsStore(root).require(name).status
