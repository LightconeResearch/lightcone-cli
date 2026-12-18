"""Tests for `lightcone.engine.run` — what `lc run` shows a command, and
what it takes back.

The project check, the view a command runs in, where a stand-in's bytes
come from, what returns to `results/`, unique task submission and remote
command forwarding. Sandbox enforcement is tested in `test_sandbox_*`.
"""

from __future__ import annotations

import errno
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from conftest import CLUSTER_ID, FIRST, SINCE, UPSTREAM, GitHub, clone_of, since, upstream

from lightcone.engine import content, dataset, materialize, plan, sources, staging
from lightcone.engine import run as engine_run
from lightcone.engine.fetch import fetch
from lightcone.engine.project import (
    ProjectError,
    current_project,
    declared_project,
    uv_prefix,
)

SPEC = """\
spec_version: "0.1.0"
inputs:
  local: {path: data/local.csv}
"""


def _tracked(root: Path) -> None:
    """Make *root* a repository tracking what is in it: ASTRA reads an
    analysis in a git working tree, and an input git does not track is no
    input."""
    for argv in (["init", "-q"], ["add", "."]):
        subprocess.run(["git", *argv], cwd=root, check=True, capture_output=True)


def _cross_device(*args: Any, **kwargs: Any) -> None:
    """Stand in for a link or a rename between two filesystems: a CI host
    has one."""
    raise OSError(errno.EXDEV, "Invalid cross-device link")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "data").mkdir(parents=True)
    (root / "data" / "local.csv").write_text("a,b\n")
    (root / "astra.yaml").write_text(SPEC)
    (root / "pyproject.toml").write_text('[project]\nname = "proj"\n')
    (root / "uv.lock").write_text("version = 1\n")
    (root / ".venv").mkdir()
    _tracked(root)
    return root


# ---- the project check ----------------------------------------------------


def test_a_directory_with_an_environment_is_a_project(project: Path) -> None:
    assert current_project(project) == project.resolve()


def test_the_spec_is_not_required(project: Path) -> None:
    """`lc run` probes the *environment*; a uv project with no
    `astra.yaml` is still runnable."""
    (project / "astra.yaml").unlink()
    assert current_project(project) == project.resolve()


def test_a_subdirectory_is_not_the_project(project: Path) -> None:
    """No walk-up, deliberately: the directory a verb is invoked from is
    the directory that is used, or it is an error."""
    nested = project / "a" / "b"
    nested.mkdir(parents=True)
    with pytest.raises(ProjectError, match="is not a Lightcone project"):
        current_project(nested)


def test_a_project_inside_another_repository_is_refused(project: Path) -> None:
    """lc runs only at the top of a repository."""
    nested = project / "sub"
    nested.mkdir()
    for name in ("pyproject.toml", "uv.lock"):
        (nested / name).write_text((project / name).read_text())
    (nested / ".venv").mkdir()
    with pytest.raises(ProjectError, match=f"inside the git repository at {project}"):
        current_project(nested)


def test_a_repository_with_submodules_is_refused(project: Path) -> None:
    (project / ".gitmodules").write_text('[submodule "m"]\n\tpath = m\n')
    with pytest.raises(ProjectError, match="has submodules"):
        declared_project(project)


def test_a_project_with_no_repository_is_told_to_build_it(project: Path) -> None:
    shutil.rmtree(project / ".git")
    with pytest.raises(ProjectError, match="missing .git"):
        declared_project(project)


def test_an_unbuilt_project_is_told_to_build_it(project: Path) -> None:
    """A fresh clone is exactly this — git carries no `.venv` — so here
    `lc init` is the whole answer, and the missing pieces are named."""
    (project / ".venv").rmdir()
    with pytest.raises(ProjectError, match="not been built yet") as raised:
        current_project(project)
    assert "missing .venv" in str(raised.value)
    assert "lc init" in str(raised.value)


def test_a_containerized_project_needs_no_host_venv(project: Path) -> None:
    """The host `.venv` is inert in containerized mode — the environment
    the verbs enter is `.lightcone/venv`, created by their own converge
    inside the image — so a clone is runnable without it."""
    (project / ".venv").rmdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "proj"\n\n[tool.lightcone.image]\napt-install = ["bc"]\n'
    )
    assert current_project(project) == project.resolve()


def test_the_wrong_directory_is_told_to_move_not_to_scaffold(tmp_path: Path) -> None:
    """The complaint that produced this split: standing in `$HOME`, being
    told to run `lc init` is advice to scaffold a project in your home
    directory. The wrong *place* deserves "go to the right one"."""
    with pytest.raises(ProjectError, match="is not a Lightcone project") as raised:
        current_project(tmp_path)
    message = str(raised.value)
    assert "cd to the root of one" in message
    assert "lc init" not in message


def test_the_default_is_the_working_directory(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(project)
    assert current_project() == project.resolve()


def test_a_declared_project_needs_only_what_git_carries(project: Path) -> None:
    """The weaker question, and the difference between the two: a clone
    holds the lock and no `.venv`, and the worker entry point builds one
    rather than refusing."""
    (project / ".venv").rmdir()
    assert declared_project(project) == project.resolve()
    with pytest.raises(ProjectError, match="not been built yet"):
        current_project(project)


def test_a_declared_project_still_needs_the_lock(project: Path) -> None:
    """It is weaker, not absent: without `uv.lock` there is no environment
    to converge and nothing to be exact about."""
    (project / "uv.lock").unlink()
    with pytest.raises(ProjectError, match="not been built yet") as raised:
        declared_project(project)
    assert "missing uv.lock" in str(raised.value)


@pytest.fixture
def runnable_project(analysis: Any) -> Path:
    return analysis(SPEC, {"data/local.csv": "a,b\n"})


# ---- the uv hop -----------------------------------------------------------


def test_uv_is_pinned_to_the_project_and_refuses_to_drift(project: Path) -> None:
    """uv's own walk-up discovery is never trusted, and a stale lock must
    be uv's loud error rather than a silent relock."""
    prefix = uv_prefix(project)
    assert prefix[:2] == ["uv", "run"]
    assert "--locked" in prefix
    assert prefix[prefix.index("--project") + 1] == str(project)
    assert prefix[-1] == "--"


def test_a_worker_does_not_sync_the_prepared_environment(project: Path) -> None:
    """The driver converges once; concurrent workers must not rewrite it."""
    assert "--no-sync" in uv_prefix(project)
    assert "--exact" not in uv_prefix(project)


def test_the_probe_reports_the_uv_scrub_in_its_notes(
    runnable_project: Path, monkeypatch: pytest.MonkeyPatch, cluster_id: str
) -> None:
    """The probe is what builds the child environment, so the scrub's
    fact rides its outcome — the caller prints notes verbatim, and no
    verb has to remember to ask."""
    from lightcone.engine import run as engine_run
    from lightcone.engine import sandbox
    from lightcone.engine.sandbox.model import Attestation

    monkeypatch.setenv("UV_NO_BINARY", "1")
    outcome = sandbox.Outcome(
        returncode=0, attestation=Attestation(mechanism="none", fs="open"),
        notes=("denial", "", "remedy", "", "trailer"),
    )
    monkeypatch.setattr(sandbox, "run", lambda *a, **k: outcome)

    outcome = engine_run.probe(runnable_project, ["true"], cluster_id=cluster_id)

    assert sum("UV_NO_BINARY" in note for note in outcome.notes) == 1
    assert outcome.notes[-5:] == ("denial", "", "remedy", "", "trailer")


def test_a_forwarding_deadline_is_not_reported_as_uv_output(
    runnable_project: Path, monkeypatch: pytest.MonkeyPatch, cluster_id: str
) -> None:
    from lightcone.engine import container, sandbox
    from lightcone.engine.compute.output import Forwarder
    from lightcone.engine.sandbox.model import Attestation

    monkeypatch.setattr(container, "converge", lambda runtime: ["Resolved 1 package"])
    monkeypatch.setattr(Forwarder, "wait", lambda self, task: False)
    monkeypatch.setattr(sandbox, "run", lambda *a, **k: sandbox.Outcome(
        returncode=0, attestation=Attestation(mechanism="none", fs="open"),
    ))

    outcome = engine_run.probe(runnable_project, ["true"], cluster_id=cluster_id)

    assert outcome.notes[:2] == (
        "uv: Resolved 1 package",
        "remote output forwarding did not finish before its deadline",
    )


def test_missing_driver_tool_is_reported_before_contacting_compute(
    runnable_project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lightcone.engine import compute

    def unavailable() -> None:
        raise ProjectError("uv is missing")

    def unexpected(*args: Any) -> None:
        pytest.fail("contacted compute before checking driver tools")

    monkeypatch.setattr(engine_run, "require_uv", unavailable)
    monkeypatch.setattr(compute, "connect", unexpected)
    with pytest.raises(ProjectError, match="uv is missing"):
        engine_run.probe(runnable_project, ["true"], cluster_id="unused")


def test_remote_probe_forwards_both_streams_and_exit_status(
    runnable_project: Path, monkeypatch: pytest.MonkeyPatch, cluster_id: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from lightcone.engine import container
    from lightcone.engine.sandbox.boundary import Unavailable
    from lightcone.engine.sandbox.model import Capability

    monkeypatch.setattr(engine_run, "uv_prefix", lambda *a, **k: [])
    monkeypatch.setattr(container, "backend", lambda _, **__: Unavailable(Capability("none")))
    outcome = engine_run.probe(
        runnable_project,
        [sys.executable, "-c", (
            "import sys; print('remote stdout'); print('remote stderr', file=sys.stderr); "
            "assert sys.stdin.read() == ''; sys.exit(7)"
        )],
        cluster_id=cluster_id,
    )
    output = capsys.readouterr()
    assert "remote stdout\n" in output.out
    assert "remote stderr\n" in output.err
    assert outcome.returncode == 7


def test_an_unavailable_cluster_fails_before_environment_preparation(
    runnable_project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lightcone.engine import compute, container

    def unavailable(value: str) -> None:
        raise ProjectError("allocation is pending")

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("project preparation ran before cluster validation")

    monkeypatch.setattr(compute, "connect", unavailable)
    monkeypatch.setattr(container, "runtime_for_run", unexpected)
    with pytest.raises(ProjectError, match="pending"):
        engine_run.probe(runnable_project, ["true"], cluster_id="pending")


def test_a_remote_task_exception_is_an_engine_error_and_leaves_compute_available(
    runnable_project: Path, monkeypatch: pytest.MonkeyPatch, cluster_id: str,
) -> None:
    from lightcone.engine import compute, container
    from lightcone.engine.sandbox.boundary import Unavailable

    monkeypatch.setattr(engine_run, "uv_prefix", lambda *a, **k: ["/nonexistent-lc-test-uv"])
    monkeypatch.setattr(container, "backend", lambda _, **__: Unavailable())
    with pytest.raises(ProjectError, match="cluster execution failed") as raised:
        engine_run.probe(runnable_project, ["true"], cluster_id=cluster_id)
    assert "did not stop the allocation" in str(raised.value)
    with compute.connect(cluster_id) as client:
        assert client.scheduler_info()["workers"]


def test_each_invocation_gets_new_task_keys_and_keeps_the_cluster_alive(
    runnable_project: Path, cluster_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from distributed import Client

    from lightcone.engine import compute, container
    from lightcone.engine.sandbox.boundary import Unavailable

    monkeypatch.setattr(engine_run, "uv_prefix", lambda *a, **k: [])
    monkeypatch.setattr(container, "backend", lambda _, **__: Unavailable())
    keys = []
    submit = Client.submit

    def record(client: Any, *args: Any, **kwargs: Any) -> Any:
        keys.append(kwargs["key"])
        assert "workers" not in kwargs
        return submit(client, *args, **kwargs)

    monkeypatch.setattr(Client, "submit", record)
    for _ in range(2):
        assert engine_run.probe(runnable_project, ["true"], cluster_id=cluster_id).returncode == 0
    assert len(keys) == 2 and keys[0] != keys[1]

    with compute.connect(cluster_id) as client:
        assert client.scheduler_info()["workers"]


# ---- the view ---------------------------------------------------------------


def test_a_view_is_a_hard_link_to_each_file_git_lists(runnable_project: Path) -> None:
    """Tracked or not, bar what git ignores: the project as it stands, with
    no commit read and no byte copied. Nothing of it is a symlink, so the
    boundary has nothing to grant beside the view."""
    root = runnable_project
    (root / "astra.yaml").write_text(SPEC + "# edited\n")
    (root / "new.py").write_text("print('new')\n")
    with engine_run.view(root, {}, [root]) as shown:
        for name in ("astra.yaml", "new.py", "data/local.csv", "uv.lock"):
            assert (shown.root / name).samefile(root / name), name
            assert not (shown.root / name).is_symlink(), name
        assert (shown.root / "results").is_dir()
        for name in (".venv", ".git", ".lightcone"):
            assert not (shown.root / name).exists(), name
        assert shown.read == []
    assert not shown.root.exists()
    assert (root / "new.py").read_text() == "print('new')\n"


def test_a_view_needs_no_commit(project: Path, real_tools: None) -> None:
    (project / ".gitignore").write_text(".lightcone/\n.venv/\n")
    notes: list[str] = []
    held, places, _ = sources.working_tree(project, notes)
    with engine_run.view(project, held, places) as shown:
        assert (shown.root / "astra.yaml").samefile(project / "astra.yaml")
    assert not notes


def test_a_file_git_lists_and_the_tree_lacks_is_left_out(runnable_project: Path) -> None:
    (runnable_project / "astra.yaml").unlink()
    with engine_run.view(runnable_project, {}, [runnable_project]) as shown:
        assert not os.path.lexists(shown.root / "astra.yaml")


def test_a_locked_file_is_a_link_to_its_bytes_and_not_into_an_annex_the_view_lacks(
    runnable_project: Path, cluster_id: str, capfd: pytest.CaptureFixture[str],
) -> None:
    """A locked file is a relative link into `.git/annex`, as DataLad
    saves one. A view holds no `.git`, so the same link there dangles."""
    dataset._git(["annex", "lock", "--", "data/local.csv"], cwd=runnable_project)
    assert (runnable_project / "data/local.csv").is_symlink()
    held, places, _ = sources.working_tree(runnable_project, [])
    assert held == {}
    with engine_run.view(runnable_project, held, places) as shown:
        shown_file = shown.root / "data/local.csv"
        assert not shown_file.is_symlink() and shown_file.read_text() == "a,b\n"
        assert shown.read == []
    outcome = engine_run.probe(runnable_project, ["cat", "data/local.csv"],
                               cluster_id=cluster_id)
    assert outcome.returncode == 0, outcome.notes
    assert "a,b" in capfd.readouterr().out


def test_a_standin_is_a_link_to_its_bytes_in_a_repository_beside_the_clone(
    runnable_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The clone holds a stand-in, and the repository it was cloned from, a
    folder of this machine, holds the bytes: the view links to them where
    they are. Nothing is fetched, and the clone is left as it was."""
    from lightcone.engine import project as project_module

    clone = clone_of(runnable_project, tmp_path)
    assert content.standin(clone / "data/local.csv") == "git-annex"
    calls: list[list[str]] = []
    run = project_module._run

    def capture(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        return run(argv, **kwargs)

    monkeypatch.setattr(project_module, "_run", capture)
    notes: list[str] = []
    held, places, _ = sources.working_tree(clone, notes)
    assert places == [clone, runnable_project] and not notes
    with engine_run.view(clone, held, places) as shown:
        linked = shown.root / "data/local.csv"
        assert linked.read_text() == "a,b\n"
        assert linked.samefile(held["data/local.csv"]) and not linked.is_symlink()
        assert held["data/local.csv"].is_relative_to(runnable_project / ".git/annex/objects")
        assert shown.read == []
    assert content.standin(clone / "data/local.csv") == "git-annex"
    assert not any(verb in argv for argv in calls for verb in ("get", "copy", "smudge"))


def test_a_standin_no_repository_here_holds_is_left_out(
    runnable_project: Path, tmp_path: Path,
) -> None:
    """The command is told there is no such file, which is true of this
    machine, where a stand-in would read as a line of text for its data."""
    clone = clone_of(runnable_project, tmp_path)
    dataset._git(["remote", "remove", "origin"], cwd=clone)
    held, places, _ = sources.working_tree(clone, [])
    assert held == {"data/local.csv": None} and places == [clone]
    with engine_run.view(clone, held, places) as shown:
        assert not os.path.lexists(shown.root / "data/local.csv")
        assert (shown.root / "astra.yaml").is_file()


def test_a_repository_that_cannot_be_asked_is_named_and_the_rest_still_shown(
    runnable_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clone = clone_of(runnable_project, tmp_path)
    locations = dataset.locations

    def refuse(directory: Path, keys: Any) -> dict[str, Path]:
        if directory == runnable_project:
            raise ProjectError("detected dubious ownership")
        return locations(directory, keys)

    monkeypatch.setattr(dataset, "locations", refuse)
    notes: list[str] = []
    held, _, _ = sources.working_tree(clone, notes)
    assert held == {"data/local.csv": None}
    assert notes == [f"could not look for data in {runnable_project}: detected dubious ownership"]


def test_where_a_hard_link_is_refused_the_link_is_a_symlink_the_boundary_grants(
    runnable_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Across filesystems, a store on scratch. What is granted is one path
    in each repository, however many files the view links there."""
    clone = clone_of(runnable_project, tmp_path)
    held, places, _ = sources.working_tree(clone, [])

    monkeypatch.setattr(os, "link", _cross_device)
    with engine_run.view(clone, held, places) as shown:
        linked = shown.root / "data/local.csv"
        assert linked.is_symlink() and linked.read_text() == "a,b\n"
        assert (shown.root / "astra.yaml").is_symlink()
        assert shown.read == [clone, held["data/local.csv"]]
    assert (clone / "astra.yaml").is_file()
    assert held["data/local.csv"].read_text() == "a,b\n"


def test_what_the_command_made_in_results_moves_to_the_project(
    runnable_project: Path, tmp_path: Path,
) -> None:
    """A file the view was given is the project's own or a stand-in's
    bytes, and stays where it is; any other is the command's. One it
    removed is still in the project."""
    clone = clone_of(runnable_project, tmp_path)
    key = dataset.annexed(clone)["data/local.csv"]
    for name in ("results/kept.txt", "results/rewritten.txt", "results/replaced.txt",
                 "results/removed.txt"):
        (clone / name).parent.mkdir(exist_ok=True)
        (clone / name).write_text("before\n")
    # A result this clone holds only a stand-in for, as after a `git pull`.
    (clone / "results/unfetched.txt").write_text(f"/annex/objects/{key}\n")
    held, places, _ = sources.working_tree(clone, [])
    held["results/unfetched.txt"] = held["data/local.csv"]
    with engine_run.view(clone, held, places) as shown:
        results = shown.root / "results"
        assert (results / "unfetched.txt").read_text() == "a,b\n"
        (results / "rewritten.txt").write_text("in place\n")
        (results / "replaced.txt").unlink()
        (results / "replaced.txt").write_text("made again\n")
        (results / "removed.txt").unlink()
        (results / "sub").mkdir()
        (results / "sub/new.txt").write_text("new\n")
        os.link(results / "sub/new.txt", results / "sub/twin.txt")
        shown.collect()
    assert (clone / "results/kept.txt").read_text() == "before\n"
    assert (clone / "results/rewritten.txt").read_text() == "in place\n"
    assert (clone / "results/replaced.txt").read_text() == "made again\n"
    assert (clone / "results/removed.txt").read_text() == "before\n"
    assert (clone / "results/sub/new.txt").read_text() == "new\n"
    assert (clone / "results/sub/twin.txt").read_text() == "new\n"
    assert content.standin(clone / "results/unfetched.txt") == "git-annex"
    assert held["data/local.csv"].read_text() == "a,b\n"
    assert not shown.root.exists()


def test_a_result_made_again_is_never_written_over_the_one_in_the_project(
    runnable_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the run folders on another filesystem a move is a copy, and the
    result in the project may be a committed one: read-only, and the same
    file as its object in the annex."""
    result = runnable_project / "results/out.txt"
    result.write_text("committed\n")
    kept = tmp_path / "object"
    os.link(result, kept)
    result.chmod(0o444)

    with engine_run.view(runnable_project, {}, [runnable_project]) as shown:
        made = shown.root / "results/out.txt"
        made.unlink()
        made.write_text("made again\n")
        monkeypatch.setattr(os, "rename", _cross_device)
        shown.collect()
    assert result.read_text() == "made again\n"
    assert kept.read_text() == "committed\n"


def test_a_view_a_command_may_still_use_is_kept_and_the_error_says_where(
    runnable_project: Path,
) -> None:
    with pytest.raises(ProjectError, match="cluster execution failed. The probe's folder is kept"):
        with engine_run.view(runnable_project, {}, [runnable_project]) as shown:
            shown.busy = True
            raise ProjectError("cluster execution failed")
    assert (shown.root / "astra.yaml").is_file()
    shutil.rmtree(shown.root)

    with pytest.raises(ProjectError, match="^uv failed$"):
        with engine_run.view(runnable_project, {}, [runnable_project]) as shown:
            raise ProjectError("uv failed")
    assert not shown.root.exists()


# ---- the probe, whole -------------------------------------------------------


def test_the_probe_runs_in_a_view_and_leaves_the_project_as_it_was(
    runnable_project: Path, cluster_id: str, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str], runner: CliRunner,
) -> None:
    from lightcone.cli.commands import main

    monkeypatch.chdir(runnable_project)
    probe = runner.invoke(main, ["run", cluster_id, "--", "bash", "-c",
                                      "test ! -L data/local.csv && cat data/local.csv && pwd"])
    assert probe.exit_code == 0, probe.output
    shown = probe.output + capfd.readouterr().out
    assert "a,b" in shown and staging.RUNS in shown
    assert not dataset.status(runnable_project)
    assert not [path for path in (runnable_project / staging.RUNS).iterdir() if path.is_dir()]


def test_the_probe_sees_edits_and_returns_what_it_made_even_on_failure(
    runnable_project: Path, cluster_id: str, monkeypatch: pytest.MonkeyPatch, runner: CliRunner,
) -> None:
    from lightcone.cli.commands import main

    (runnable_project / "code.py").write_text("under development\n")
    monkeypatch.chdir(runnable_project)
    for _ in range(2):  # a second probe finds the first one's result, and makes it again
        result = runner.invoke(main, [
            "run", cluster_id, "--", "bash", "-c",
            "rm -f results/probe.txt; cat code.py > results/probe.txt; exit 7",
        ])
        assert result.exit_code == 7, result.output
        assert (runnable_project / "results/probe.txt").read_text() == "under development\n"
    assert (runnable_project / "code.py").read_text() == "under development\n"
    assert not [path for path in (runnable_project / staging.RUNS).iterdir() if path.is_dir()]


def test_the_probe_reads_a_standin_under_the_real_boundary(
    runnable_project: Path, tmp_path: Path, cluster_id: str,
    capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole path, sandbox included: the bytes are in another
    repository of this machine, and the command reads them at the file's
    own place while the clone keeps its stand-in."""
    from lightcone.engine import container
    from lightcone.engine.sandbox.boundary import Unavailable

    clone = clone_of(runnable_project, tmp_path)
    outcome = engine_run.probe(clone, ["cat", "data/local.csv"], cluster_id=cluster_id)
    assert outcome.returncode == 0, outcome.notes
    assert "a,b" in capfd.readouterr().out
    assert content.standin(clone / "data/local.csv") == "git-annex"
    # The boundary grants the view and never the project, where the same
    # file is the stand-in. The mutation check is the same read unconfined.
    outside = ["cat", str(clone / "data/local.csv")]
    denied = engine_run.probe(clone, outside, cluster_id=cluster_id)
    if denied.attestation.fs == "declared":
        assert denied.returncode != 0
    monkeypatch.setattr(container, "backend", lambda _, **__: Unavailable())
    assert engine_run.probe(clone, outside, cluster_id=cluster_id).returncode == 0
    assert "/annex/objects/" in capfd.readouterr().out


def test_the_probe_reads_what_a_recipe_reads_at_another_commit_where_a_run_gives_it(
    analysis: Any, inline: None, cluster_id: str, tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """`compare` reads `previous.fit` at the commit `previous` names: a
    probe finds it where a run would, under the real boundary, in a
    repository beside the clone too. Nothing is fetched, and a clone no
    repository of this machine holds it for is not given it."""
    root = analysis(FIRST)
    at = since(root)
    given = f"{plan.COMMITS}/{at}/results/fit.txt"
    clone = clone_of(root, tmp_path)
    (key,) = dataset.keys(clone, [f"{at}:results/fit.txt"]).values()

    for project in (root, clone):
        outcome = engine_run.probe(project, ["cat", given], cluster_id=cluster_id)
        assert outcome.returncode == 0, outcome.notes
        assert "first" in capfd.readouterr().out

    assert not dataset.locations(clone, [key])
    dataset._git(["remote", "remove", "origin"], cwd=clone)
    assert engine_run.probe(clone, ["test", "-e", given], cluster_id=cluster_id).returncode == 1
    assert not dataset.locations(clone, [key])


def test_the_probe_reads_a_file_git_keeps_at_another_commit(
    analysis: Any, inline: None, cluster_id: str, capfd: pytest.CaptureFixture[str],
) -> None:
    """A report is kept in git, and written from its commit, as a run
    writes it, the project's index untouched."""
    root = analysis(FIRST.replace("type: data", "type: report"))
    at = since(root)
    assert not dataset.keys(root, [f"{at}:results/fit.txt"])

    outcome = engine_run.probe(root, ["cat", f"{plan.COMMITS}/{at}/results/fit.txt"],
                               cluster_id=cluster_id)

    assert outcome.returncode == 0, outcome.notes
    assert "first" in capfd.readouterr().out
    assert not dataset.status(root)


def test_a_result_from_a_commit_is_given_whatever_its_record_says(
    analysis: Any, inline: None, cluster_id: str, capfd: pytest.CaptureFixture[str],
) -> None:
    """`fit` is stale at the commit `previous` names, its recipe changed
    there since it was made: a run reads it nowhere (STALE_INPUT), but a
    probe shows it, its bytes being here, as it shows a stale result of
    the working tree."""
    root = analysis(FIRST)
    assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    spec = root / "astra.yaml"
    spec.write_text(FIRST.replace("echo first", "echo again"))
    dataset.save(root, [spec], "make fit otherwise, and leave it as it is")
    at = dataset.head(root)
    spec.write_text(SINCE % at)
    dataset.save(root, [spec], "compare with it")
    given = f"{plan.COMMITS}/{at}/results/fit.txt"

    outcome = engine_run.probe(root, ["cat", given], cluster_id=cluster_id)

    assert outcome.returncode == 0, outcome.notes
    assert "first" in capfd.readouterr().out


def test_an_input_declared_at_another_commit_is_given_before_any_recipe_reads_it(
    analysis: Any, cluster_id: str, capfd: pytest.CaptureFixture[str],
) -> None:
    """A probe is where a recipe that will read it is written: what
    `lc status --files` lists at a commit, and `lc fetch` brings, is
    there to read."""
    root = analysis(
        'spec_version: "0.1.0"\ninputs:\n  catalog: {path: data/catalog.txt}\n',
        {"data/catalog.txt": "stars\n"},
    )
    at = dataset.head(root)
    spec = root / "astra.yaml"
    spec.write_text(f'spec_version: "0.1.0"\nanalyses:\n  previous: {{path: ., commit: "{at}"}}\n')
    dataset.save(root, [spec], "declare it, and read nothing of it yet")
    given = f"{plan.COMMITS}/{at}/data/catalog.txt"

    outcome = engine_run.probe(root, ["cat", given], cluster_id=cluster_id)

    assert outcome.returncode == 0, outcome.notes
    assert "stars" in capfd.readouterr().out


def test_a_result_never_made_at_its_commit_leaves_the_probe_to_run(
    analysis: Any, inline: None, cluster_id: str,
) -> None:
    """`compare` reads `previous.fit`, never made at that commit: there is
    no file to give, and the command runs."""
    root = analysis(FIRST)
    at = since(root, made=False)

    outcome = engine_run.probe(
        root, ["test", "-e", f"{plan.COMMITS}/{at}/results/fit.txt"], cluster_id=cluster_id,
    )

    assert outcome.returncode == 1, outcome.notes


def test_an_analysis_that_does_not_validate_shows_nothing_at_another_commit(
    runnable_project: Path, cluster_id: str,
) -> None:
    """A probe is for trying things while the analysis is half written."""
    (runnable_project / "astra.yaml").write_text(SPEC + "outputs: {fit: {type: nonsense}}\n")

    outcome = engine_run.probe(runnable_project, ["true"], cluster_id=cluster_id)

    assert outcome.returncode == 0, outcome.notes
    assert any(n.startswith("nothing at another commit is shown:") for n in outcome.notes)


def test_the_probe_reads_another_repositorys_files_once_lc_fetch_brought_them(
    github: GitHub, analysis: Any, inline: None, cluster_id: str, tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """From lc's clone of that repository, where a run gives them, under the
    real boundary: an annexed result, and an input git keeps. A probe
    fetches nothing, not even the commit: before ASTRA's cache holds it,
    the probe says `lc fetch` fetches it; before lc's clone holds it,
    nothing of it is shown and nothing is said."""
    spec = upstream(github, analysis, FIRST + "inputs:\n  catalog: {path: catalog.txt}\n",
                    {"catalog.txt": "stars\n"}, store=str(tmp_path / "store"))[1]
    at = re.findall(r'commit: "(\w+)"', spec)[0]
    root = analysis(spec)
    given = [f"{plan.COMMITS}/{at}/{path}" for path in ("results/fit.txt", "catalog.txt")]
    # 1 where neither is there, with any coreutils: `cat` of two missing
    # files exits 2 with uutils 0.10 (Ubuntu 26.04), 1 with GNU's.
    either = ["test", "-e", given[0], "-o", "-e", given[1]]

    cold = engine_run.probe(root, either, cluster_id=cluster_id)
    assert fetch(root, []).ok
    unfetched = engine_run.probe(root, either, cluster_id=cluster_id)

    assert (cold.returncode, unfetched.returncode) == (1, 1)
    assert any("`lc fetch` fetches that commit" in note for note in cold.notes), cold.notes
    assert not [note for note in unfetched.notes if at[:12] in note or "upstream" in note]
    assert not (root / dataset.CLONES).exists()
    assert fetch(root, ["upstream.fit"]).ok
    clone = dataset.clone_of(root, UPSTREAM)
    assert dataset.locations(clone, list(dataset.keys(clone, [f"{at}:results/fit.txt"]).values()))
    capfd.readouterr()
    outcome = engine_run.probe(root, ["cat", *given], cluster_id=cluster_id)
    assert outcome.returncode == 0, outcome.notes
    assert capfd.readouterr().out.splitlines()[-2:] == ["first", "stars"]


def test_the_probe_is_granted_another_repositorys_objects_apart_from_the_projects(
    github: GitHub, analysis: Any, inline: None, cluster_id: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """lc's clone of that repository is in the project's folder: one grant
    for links into both annexes would be the whole project."""
    from lightcone.engine import sandbox
    from lightcone.engine.sandbox.model import Attestation

    spec = upstream(github, analysis, FIRST, store=str(tmp_path / "store"))[1]
    at = re.findall(r'commit: "(\w+)"', spec)[0]
    root = analysis(spec)
    assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    mine = dataset.head(root)
    (root / "astra.yaml").write_text(
        spec.replace("analyses:\n", f'analyses:\n  previous: {{path: ., commit: "{mine}"}}\n')
        + "  again:\n    type: data\n    format: txt\n    inputs: [previous.copy]\n"
          "    recipe:\n      command: cat {inputs} > {output}\n"
    )
    dataset.save(root, [root / "astra.yaml"], "read the copy as it was")
    clone = dataset.clone_of(root, UPSTREAM)
    objects = [
        path for place, file in ((root, f"{mine}:results/copy.txt"),
                                 (clone, f"{at}:results/fit.txt"))
        for path in dataset.locations(place, list(dataset.keys(place, [file]).values())).values()
    ]
    seen: dict[str, Any] = {}

    def run(backend: Any, policy: Any, argv: Any, **kwargs: Any) -> sandbox.Outcome:
        seen.update(read=policy.read)
        return sandbox.Outcome(0, Attestation(mechanism="landlock", fs="declared"))

    monkeypatch.setattr(sandbox, "run", run)

    assert engine_run.probe(root, ["true"], cluster_id=cluster_id).returncode == 0

    assert len(objects) == 2 and root.resolve() not in seen["read"]
    for each in objects:
        assert any(each.is_relative_to(granted) and granted.is_relative_to(root.resolve())
                   for granted in seen["read"]), (each, seen["read"])


def test_the_probe_works_where_no_hard_link_can_be_made(
    runnable_project: Path, tmp_path: Path, cluster_id: str,
    capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every link a symlink, as with the project on one filesystem and its
    run folders on another: the command reads the same files through what
    the view names to grant, and what it made still returns."""
    clone = clone_of(runnable_project, tmp_path)

    monkeypatch.setattr(os, "link", _cross_device)
    outcome = engine_run.probe(
        clone, ["bash", "-c", "cat data/local.csv astra.yaml > results/made.txt"],
        cluster_id=cluster_id,
    )
    assert outcome.returncode == 0, outcome.notes
    assert (clone / "results/made.txt").read_text() == "a,b\n" + SPEC


def test_a_container_is_shown_the_bytes_over_each_standin_that_is_a_file(
    runnable_project: Path, tmp_path: Path, cluster_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No view in a container: the project is mounted, and a mount covers a
    stand-in. One that is a link, a locked file, is left as it is, since a
    runtime would follow it into the annex to make the file it mounts on."""
    from lightcone.engine import container, environments, sandbox
    from lightcone.engine.sandbox.model import Attestation

    clone = clone_of(runnable_project, tmp_path)
    key = dataset.annexed(clone)["data/local.csv"]
    locked = clone / "data/locked.csv"
    locked.symlink_to(f"../.git/annex/objects/Xx/Yy/{key}/{key}")
    dataset._git(["add", "data/locked.csv"], cwd=clone)
    seen: dict[str, Any] = {}

    def run(backend: Any, policy: Any, argv: Any, **kwargs: Any) -> sandbox.Outcome:
        seen.update(backend=backend, cwd=kwargs["cwd"], read=policy.read)
        return sandbox.Outcome(0, Attestation(mechanism="podman", fs="declared"))

    resolved = container.Runtime(clone, "containerized", clone / ".lightcone/venv", "podman",
                                 store_id="image")
    monkeypatch.setattr(container, "runtime_for_run", lambda root, **_: resolved)
    def prepare(project: Path, runtime: Any, env: str, holder: Path) -> Any:
        # The project is mounted, so the probe holds a folder of its own to
        # name its environment in.
        seen.update(holder=holder, held=holder.is_dir())
        return runtime, []

    monkeypatch.setattr(environments, "prepare", prepare)
    monkeypatch.setattr(container, "uid_flags", lambda runtime: [])
    monkeypatch.setattr(sandbox, "run", run)

    assert engine_run.probe(clone, ["true"], cluster_id=cluster_id).returncode == 0

    (bytes_,) = dataset.locations(runnable_project, [key]).values()
    assert seen["backend"].over == ((bytes_, clone / "data/local.csv"),)
    # A declared input is granted with the tree: a mount of its own would be
    # a second one of the place its bytes are shown at, which a runtime
    # refuses.
    assert seen["cwd"] == clone and clone in seen["read"]
    assert clone / "data/local.csv" not in seen["read"]
    assert seen["held"] and seen["holder"].parent == clone / staging.RUNS
    assert not [path for path in (clone / ".lightcone").glob("runs/*") if path.is_dir()]


def test_a_container_is_given_what_is_read_at_another_commit_in_a_view(
    analysis: Any, inline: None, cluster_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mount of the project would hold nothing at `.lightcone/commits/`:
    the container mounts the view, which does, and is granted the bytes
    its link there leads to."""
    from lightcone.engine import container, environments, sandbox
    from lightcone.engine.sandbox.model import Attestation

    root = analysis(FIRST)
    at = since(root)
    (key,) = dataset.keys(root, [f"{at}:results/fit.txt"]).values()
    (bytes_,) = dataset.locations(root, [key]).values()
    seen: dict[str, Any] = {}

    def run(backend: Any, policy: Any, argv: Any, **kwargs: Any) -> sandbox.Outcome:
        seen.update(cwd=kwargs["cwd"], read=policy.read)
        return sandbox.Outcome(0, Attestation(mechanism="podman", fs="declared"))

    resolved = container.Runtime(root, "containerized", root / ".lightcone/venv", "podman",
                                 store_id="image")
    monkeypatch.setattr(container, "runtime_for_run", lambda root, **_: resolved)
    monkeypatch.setattr(environments, "prepare", lambda project, runtime, *_: (runtime, []))
    monkeypatch.setattr(container, "uid_flags", lambda runtime: [])
    monkeypatch.setattr(sandbox, "run", run)

    assert engine_run.probe(root, ["true"], cluster_id=cluster_id).returncode == 0

    assert seen["cwd"].parent == root / staging.RUNS
    assert any(bytes_.resolve().is_relative_to(granted) for granted in seen["read"])
