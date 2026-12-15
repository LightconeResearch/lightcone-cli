"""The specification's ways of composing analyses, run end to end.

An analysis declares sub-analyses by path, or reads another commit of the
project's own history or of another repository. Each runs on a real
project: we check where its results and records land, what each recipe
read, and whether ASTRA finds it all unchanged afterwards.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from astra.api import Commit
from conftest import (
    CLUSTER_ID,
    FIRST,
    READS_UPSTREAM,
    UPSTREAM,
    GitHub,
    clone_of,
    since,
    upstream,
)

from lightcone.engine import dataset, plan, project, publish, sources, staging, templates, worker
from lightcone.engine import materialize as engine
from lightcone.engine.fetch import fetch
from lightcone.engine.project import ProjectError, child_env

#: An analysis another declares: an output per universe, which says where
#: its recipe ran.
_STAGE = """
spec_version: "0.1.0"
decisions:
  d:
    options: {a: {}, b: {}}
outputs:
  out:
    type: data
    format: txt
    decisions: [d]
    recipe:
      command: echo {decisions.d} > {output} && pwd >> {output}
"""

#: The root defines every universe, and reads `stage` with and without a pin.
_DRIVES = """
spec_version: "0.1.0"
analyses:
  stage: {path: stage}
outputs:
  both:
    type: data
    format: txt
    inputs: [stage.out, stage.out#v1]
    recipe:
      command: cat {inputs} > {output}
universes:
  u1:
    decisions: {stage.d: a}
  v1:
    decisions: {stage.d: b}
"""


def _lines(path: Path) -> list[str]:
    return path.read_text().splitlines()


# ---- analyses declared by path ------------------------------------------------


def test_sub_analysis_results_have_one_task_and_place_for_all_readers(
    analysis: Callable[..., Path], inline: None
) -> None:
    """All universes belong to the project, and sub-analysis results stay
    in their producer's folder. Reading one twice makes it once. Each
    record is committed with its result and ASTRA finds it unchanged."""
    root = analysis(
        _DRIVES,
        {
            "stage/astra.yaml": _STAGE,
            ".gitattributes": templates.read("gitattributes.tmpl")
            + "stage/results/** annex.largefiles=anything\n",
        },
    )
    tasks = plan.build(root).tasks

    report = engine.materialize(root, [], cluster_id=CLUSTER_ID)

    assert sorted(report.made) == [
        "both#u1", "both#v1", "stage.out#u1", "stage.out#v1",
    ], report.warnings
    first, second = tasks["stage.out#u1"], tasks["stage.out#v1"]
    assert first.path.is_relative_to(root / "stage" / "results")
    assert second.path.is_relative_to(root / "stage" / "results")
    workdir = Path(_lines(first.path)[1])
    assert workdir.name == "stage" and workdir.is_relative_to(root / staging.RUNS)
    assert _lines(first.path) == ["a", str(workdir)]
    assert _lines(second.path) == ["b", str(workdir)]
    assert _lines(tasks["both#u1"].path) == ["a", str(workdir), "b", str(workdir)]
    assert all(task.record_path.is_file() for task in tasks.values())
    assert not dataset.status(root)
    assert engine.check(root, []).up_to_date


def test_switches_and_multiple_routes_use_astras_single_result(
    analysis: Callable[..., Path], inline: None
) -> None:
    """ASTRA resolves switch inputs and duplicate declarations; lc schedules
    each producer once and records the bytes each authored entry read."""
    from astra import api

    spec = _DRIVES.replace(
        "  stage: {path: stage}", "  stage: {path: stage}\n  via: {path: stage}"
    ).replace(
        "outputs:",
        "decisions:\n  choice:\n    options: {current: {}, pinned: {}, other: {}}\n"
        "switches:\n  chosen:\n    decision: choice\n"
        "    cases: {current: via.out, pinned: stage.out#v1, other: extra}\noutputs:\n"
        "  extra:\n    type: report\n    format: txt\n    recipe: {command: 'echo x > {output}'}",
    ).replace("[stage.out, stage.out#v1]", "[chosen, via.out#v1]")
    spec = spec.replace("{stage.d: a}", "{stage.d: a, choice: current}").replace(
        "{stage.d: b}", "{stage.d: b, choice: pinned}"
    )
    root = analysis(spec, {
        "stage/astra.yaml": _STAGE,
        ".gitattributes": templates.read("gitattributes.tmpl")
        + "stage/results/** annex.largefiles=anything\n",
    })
    graph = plan.build(root)
    assert graph.tasks["both#u1"].produced_by == {
        "chosen": "stage.out#u1", "via.out#v1": "stage.out#v1",
    }
    assert graph.tasks["both#v1"].depends_on == ("stage.out#v1",)

    report = engine.materialize(root, [], cluster_id=CLUSTER_ID)

    # An untargeted lc run also builds an output that no switch case takes.
    assert set(report.made) == {"both#u1", "both#v1", "stage.out#u1", "stage.out#v1", "extra"}
    for universe, words in (("u1", ["a", "b"]), ("v1", ["b", "b"])):
        result = graph.tasks[f"both#{universe}"]
        assert _lines(result.path)[::2] == words
        recorded = json.loads(result.record_path.read_text())
        assert [item["entry"] for item in recorded["generated_by"]["inputs"]] == [
            "chosen", "via.out#v1",
        ]
    assert all(state.state == "unchanged" for state in api.status(root).statuses.values())
    assert not dataset.status(root)


def test_a_sub_analysis_result_at_a_commit_is_read_without_running_its_recipe(
    analysis: Callable[..., Path], inline: None
) -> None:
    """A historical declaration names the repository root; the staged
    reader reaches its sub-analysis there, with no task for that result."""
    root = analysis(_DRIVES, {
        "stage/astra.yaml": _STAGE,
        ".gitattributes": templates.read("gitattributes.tmpl")
        + "stage/results/** annex.largefiles=anything\n",
    })
    assert engine.materialize(root, ["stage.out#v1"], cluster_id=CLUSTER_ID).ok
    at = dataset.head(root)
    original = (root / "stage/results/v1/out.txt").read_bytes()
    spec = root / "astra.yaml"
    spec.write_text(_READS_AN_INPUT.replace("previous.catalog", "previous.stage.out#v1") % at)
    dataset.save(root, [spec], "read the historical sub-analysis result")
    assert set(plan.build(root).tasks) == {"copy"}

    report = engine.materialize(root, [], cluster_id=CLUSTER_ID)

    assert report.made == ["copy"], (report.failed, report.warnings)
    assert (root / "results/copy.txt").read_bytes() == original
    assert engine.check(root, []).up_to_date
    assert not dataset.status(root)


def test_edits_in_a_sub_analysis_are_left_for_the_user_to_commit(
    analysis: Callable[..., Path], inline: None
) -> None:
    """A dirty result or note in a sub-analysis is the researcher's work,
    so a run refuses it without changing anything."""
    root = analysis(
        _DRIVES,
        {
            "stage/astra.yaml": _STAGE,
            ".gitattributes": templates.read("gitattributes.tmpl")
            + "stage/results/** annex.largefiles=anything\n",
        },
    )
    assert engine.materialize(root, [], cluster_id=CLUSTER_ID).ok
    (root / "stage/.astra/records/v1/out.txt.json").unlink()
    (root / "stage/results/v1/out.txt").unlink()
    (root / "stage/results/v1/out.txt").write_text("hal")
    (root / "stage/results/v1/out.tmp").write_text("partial\n")
    (root / "stage/notes.md").write_text("in progress\n")

    with pytest.raises(ProjectError) as raised:
        engine.materialize(root, [], cluster_id=CLUSTER_ID)

    message = str(raised.value)
    assert "stage/notes.md" in message and "stage/results/v1/out.tmp" in message
    assert "discard" not in message


def test_a_file_left_beside_a_declared_analysiss_result_is_not_called_an_edit(
    analysis: Callable[..., Path], inline: None
) -> None:
    """A recipe of `stage` writes a file beside its result, in `stage`'s
    `results/`: the run says it was left where results go, and does not
    report it as code edited while the run was in flight."""
    root = analysis(
        _DRIVES,
        {
            "stage/astra.yaml": _STAGE.replace("&& pwd >>", "&& pwd > {output}.idx && pwd >>"),
            ".gitattributes": templates.read("gitattributes.tmpl")
            + "stage/results/** annex.largefiles=anything\n",
        },
    )

    report = engine.materialize(root, ["stage.out#v1"], cluster_id=CLUSTER_ID)

    assert report.made == ["stage.out#v1"], (report.failed, report.warnings)
    [left] = [w for w in report.warnings if "stage/results/v1/out.txt.idx" in w]
    assert "discarded undeclared files" in left
    assert not any("edited while the run was in flight" in w for w in report.warnings)


def test_a_declared_analysis_whose_results_nothing_annexes_is_refused(
    analysis: Callable[..., Path],
) -> None:
    """Lightcone's `.gitattributes` lines annex the project's own
    `results/`, not `stage`'s: the refusal names the line that does."""
    root = analysis(_DRIVES, {"stage/astra.yaml": _STAGE})

    with pytest.raises(ProjectError) as raised:
        engine.materialize(root, [], cluster_id=CLUSTER_ID)

    assert "stage/results/u1/out.txt would be committed to git itself" in str(raised.value)
    assert "add `stage/results/** annex.largefiles=anything`" in str(raised.value)


def test_root_and_sub_analysis_results_each_need_an_annex_rule(
    analysis: Callable[..., Path],
) -> None:
    """A rule for the sub-analysis does not annex the root's results."""
    attributes = templates.read("gitattributes.tmpl").replace(
        "results/** annex.largefiles=anything\n", ""
    )
    root = analysis(
        _DRIVES,
        {
            "stage/astra.yaml": _STAGE,
            ".gitattributes": attributes + "stage/results/** annex.largefiles=anything\n",
        },
    )
    result = plan.declared_path(root, plan.build(root).tasks["both#u1"].path)

    with pytest.raises(ProjectError) as raised:
        engine.materialize(root, [], cluster_id=CLUSTER_ID)

    assert f"{result} would be committed to git itself" in str(raised.value)
    assert "stage/results/v1" not in str(raised.value)
    assert "add `" not in str(raised.value)


def test_a_declared_analysis_git_does_not_hold_is_refused(
    analysis: Callable[..., Path], inline: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`stage/astra.yaml` is on disk but ignored and untracked: the tree is
    clean, and the commit a record names holds no `stage` to check its
    results against. A run is refused, and so is a rerun."""
    root = analysis(_DRIVES, {"stage/astra.yaml": _STAGE})
    (root / ".gitignore").write_text((root / ".gitignore").read_text() + "stage/astra.yaml\n")
    dataset._git(["rm", "-q", "--cached", "stage/astra.yaml"], cwd=root)
    dataset._git(["add", ".gitignore"], cwd=root)
    dataset._git(["commit", "-q", "-m", "stop tracking stage"], cwd=root)
    assert not dataset.status(root)

    with pytest.raises(ProjectError, match="stage/astra.yaml — not in git"):
        engine.materialize(root, [], cluster_id=CLUSTER_ID)
    monkeypatch.chdir(root)
    assert worker.main(["stage.out#u1"]) == 2


# ---- analyses declared with a commit ------------------------------------------

_READS_AN_INPUT = """
spec_version: "0.1.0"
analyses:
  previous: {path: ., commit: "%s"}
outputs:
  copy:
    type: data
    format: txt
    inputs: [previous.catalog]
    recipe:
      command: cat {inputs} > {output}
"""


def test_a_new_run_does_not_read_what_a_leftover_run_was_given(
    analysis: Callable[..., Path], inline: None
) -> None:
    """Each run places what it reads at another commit in its own tree: a
    file a leftover run was given, edited since, is never what a new run's
    recipe reads."""
    root = analysis(
        'spec_version: "0.1.0"\ninputs:\n  catalog: {path: data/catalog.txt}\n',
        {"data/catalog.txt": "stars\n"},
    )
    at = dataset.head(root)
    spec = root / "astra.yaml"
    spec.write_text(_READS_AN_INPUT % at)
    dataset.save(root, [spec], "copy the catalog as it was")
    assert engine.materialize(root, [], cluster_id=CLUSTER_ID).ok
    leftover = staging.take(root, dataset.head(root))
    staging.give(root, leftover.root, Commit(at), ["data/catalog.txt"])
    cached = leftover.root / plan.COMMITS / at / "data/catalog.txt"
    cached.unlink()  # never edit an annex object in place
    cached.write_text("tampered\n")
    spec.write_text(spec.read_text().replace("cat {inputs}", "cat -u {inputs}"))
    dataset.save(root, [spec], "copy it again")

    report = engine.materialize(root, [], cluster_id=CLUSTER_ID)

    assert report.made == ["copy"], (report.failed, report.warnings)
    assert (root / "results" / "copy.txt").read_text() == "stars\n"
    assert cached.read_text() == "tampered\n"
    leftover.close()


_LFS = (
    "version https://git-lfs.github.com/spec/v1\n"
    f"oid sha256:{'0' * 64}\nsize 12\n"
)


def test_a_file_here_is_available_locally_whichever_tool_keeps_it_and_at_whichever_commit(
    analysis: Callable[..., Path], inline: None
) -> None:
    """Whether git or git-annex keeps a file says how it is here, not
    whether: `lc status --files` gives that in `verification`. A Git LFS
    stand-in is no file whose bytes are here, nor is one this user cannot
    read, or one in a folder they cannot enter."""
    root = analysis(
        'spec_version: "0.1.0"\ninputs:\n'
        "  catalog: {path: data/catalog.txt}\n  notes: {path: notes.txt}\n",
        {"data/catalog.txt": "stars\n", "notes.txt": "kept in git\n", "lfs.txt": _LFS,
         "closed.txt": "theirs\n", "closed/theirs.txt": "theirs\n"},
    )
    at = dataset.head(root)
    spec = root / "astra.yaml"
    spec.write_text(_READS_AN_INPUT.replace("[previous.catalog]", "[previous.notes]") % at)
    dataset.save(root, [spec], "copy the notes as they were")

    (root / "closed.txt").chmod(0)
    (root / "closed").chmod(0o600)
    paths = (
        "data/catalog.txt", f"{at}:notes.txt", "notes.txt", "lfs.txt", "closed.txt",
        "closed/theirs.txt",
    )
    facts = sources.file_status(root, paths)
    (root / "closed").chmod(0o700)

    assert [(fact["availability"], fact["verification"]) for fact in facts] == [
        ("available locally", "annex object"),
        ("available locally", "git blob"),
        ("available locally", "indexed git blob"),
        ("unavailable here", "unverified"),
        ("unavailable here", "unverified"),
        ("unavailable here", "unverified"),
    ]


def test_a_bytes_free_clone_gives_the_tree_of_a_past_commit_from_what_it_fetches(
    analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """The clone holds pointers only. The content of the past commit's
    result is fetched into the clone, from wherever the clone fetches its
    own, and linked where the recipe reads it."""
    root = analysis(FIRST)
    since(root)
    assert engine.materialize(root, [], cluster_id=CLUSTER_ID).ok
    clone = clone_of(root, tmp_path)
    spec = clone / "astra.yaml"
    spec.write_text(spec.read_text().replace("cat {inputs}", "cat -u {inputs}"))
    dataset.save(clone, [spec], "compare again")

    report = engine.materialize(clone, [], cluster_id=CLUSTER_ID)

    assert report.made == ["compare"], (report.failed, report.warnings)
    assert _lines(clone / "results" / "compare.txt") == ["second", "first"]
    assert not dataset.status(clone)


def test_the_recorded_command_gives_a_past_commits_tree_on_a_fresh_clone(
    analysis: Callable[..., Path],
    inline: None,
    tmp_path: Path,
    engine_dist: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`datalad rerun` knows nothing of another commit's files: it fetches
    the files of the dataset the run record lists, and runs the worker,
    which gives what the recipe reads at the past commit as a run does."""
    pytest.importorskip("datalad")
    monkeypatch.setattr(
        engine, "_engine_requirement", lambda: f"lightcone-cli @ {engine_dist.as_uri()}"
    )
    root = analysis(FIRST)
    since(root)
    assert engine.materialize(root, ["compare"], cluster_id=CLUSTER_ID).ok
    original = json.loads((root / ".astra/records/compare.txt.json").read_text())
    clone = clone_of(root, tmp_path)
    assert not (clone / plan.COMMITS).exists()

    proc = subprocess.run(
        [sys.executable, "-c", "from datalad.api import rerun; rerun('HEAD')"],
        cwd=clone,
        capture_output=True,
        text=True,
        env=child_env(),
    )

    assert proc.returncode == 0, proc.stderr
    assert not (clone / plan.COMMITS).exists()
    rerun = json.loads((clone / ".astra/records/compare.txt.json").read_text())
    assert rerun["content_hash"] == original["content_hash"]
    assert _lines(clone / "results" / "compare.txt") == ["second", "first"]


# ---- an analysis declared from another repository -----------------------------

_REPORT = FIRST.replace("type: data", "type: report")
_CATALOG = 'spec_version: "0.1.0"\ninputs:\n  catalog: {path: catalog.txt}\n'


def test_a_result_git_keeps_at_another_repositorys_commit_is_read(
    github: GitHub, analysis: Callable[..., Path], inline: None
) -> None:
    """A run gives it from lc's clone of that repository, which holds that
    commit and has nothing checked out; the project's repository gains
    nothing of it."""
    _, spec = upstream(github, analysis, _REPORT)
    at = re.findall(r'commit: "(\w+)"', spec)[0]
    root = analysis(spec)

    report = engine.materialize(root, [], cluster_id=CLUSTER_ID)

    assert report.made == ["copy"], (report.failed, report.warnings)
    assert (root / "results" / "copy.txt").read_text() == "first\n"
    assert engine.check(root, []).up_to_date
    assert not dataset.status(root)
    assert not dataset._git_ok(["cat-file", "-e", f"{at}^{{commit}}"], cwd=root)
    assert [each.name for each in dataset.clone_of(root, UPSTREAM).iterdir()] == [".git"]


def test_an_input_of_another_repository_is_read_as_its_results_are(
    github: GitHub, analysis: Callable[..., Path], inline: None
) -> None:
    """From lc's clone of that repository, by its address."""
    _, spec = upstream(github, analysis, _CATALOG, {"catalog.txt": "stars\n"})
    root = analysis(spec.replace("[upstream.fit]", "[upstream.catalog]"))

    report = engine.materialize(root, [], cluster_id=CLUSTER_ID)

    assert report.made == ["copy"], (report.failed, report.warnings)
    assert (root / "results" / "copy.txt").read_text() == "stars\n"
    assert engine.check(root, []).up_to_date
    assert not dataset.status(root)


def test_a_file_of_another_repository_is_read_as_git_holds_it_whatever_this_machine_filters(
    github: GitHub, analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """A Git LFS filter this machine's own attributes require on that file,
    and which would fail, does not stop a run reading it: git-annex's
    attributes in lc's clone come first."""
    _, spec = upstream(github, analysis, _REPORT + "inputs:\n  notes: {path: notes.bin}\n",
                       {"notes.bin": "kept in git\n"})
    root = analysis(spec.replace("[upstream.fit]", "[upstream.notes]"))
    attributes = tmp_path / "attributes"
    attributes.write_text("notes.bin filter=lfs\n")
    with Path(os.environ["GIT_CONFIG_GLOBAL"]).open("a") as config:
        config.write(f"[core]\n\tattributesFile = {attributes}\n"
                     '[filter "lfs"]\n\tsmudge = false\n\trequired = true\n')

    report = engine.materialize(root, [], cluster_id=CLUSTER_ID)

    assert report.made == ["copy"], (report.failed, report.warnings)
    assert (root / "results" / "copy.txt").read_text() == "kept in git\n"



def test_a_result_git_annex_keeps_at_another_repositorys_commit_is_fetched_from_its_store(
    github: GitHub, analysis: Callable[..., Path], inline: None, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Into lc's clone of that repository, by key and once, with that
    repository's `git-annex` branch: a second run fetches neither."""
    root = analysis(upstream(github, analysis, FIRST, store=str(tmp_path / "store"))[1])
    real, ran = project._run, []

    def recording(argv: list[str], **kwargs: object) -> object:
        ran.append(argv)
        return real(argv, **kwargs)  # type: ignore[arg-type]

    def fetches() -> int:
        return len([argv for argv in ran if "get" in argv or any(
            a.endswith(":refs/remotes/origin/git-annex") for a in argv)])

    monkeypatch.setattr(project, "_run", recording)
    report = engine.materialize(root, [], cluster_id=CLUSTER_ID)
    assert report.made == ["copy"], (report.failed, report.warnings)
    assert (root / "results" / "copy.txt").read_text() == "first\n"
    assert fetches() == 2

    assert engine.materialize(root, ["copy"], refresh=True, cluster_id=CLUSTER_ID).made
    assert fetches() == 2


def test_a_result_no_store_holds_at_another_repositorys_commit_is_named(
    github: GitHub, analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """With git-annex's reason: a run makes nothing from it, until that
    repository is published with a store, which lc's clone, set up
    before, enables as a clone does once a pull brings it."""
    producer, spec = upstream(github, analysis, FIRST)
    at = re.findall(r'commit: "(\w+)"', spec)[0]
    root = analysis(spec)
    said = f"{UPSTREAM} at {at[:12]}: could not fetch historical content SHA256E-"

    report = engine.materialize(root, [], cluster_id=CLUSTER_ID)

    assert (report.made, report.blocked, report.ok) == ([], ["copy"], False)
    assert any(note.startswith(said) for note in report.warnings), report.warnings
    project.converge(producer)
    dataset.save(producer, [producer], "what lc init scaffolds")
    store = str(tmp_path / "store")
    assert publish.publish(producer, "github.com/alice/upstream", visibility="private",
                           data=store).ok
    assert engine.materialize(root, [], cluster_id=CLUSTER_ID).made == ["copy"]


def test_a_locked_file_of_another_repository_is_given_as_its_object(
    github: GitHub, analysis: Callable[..., Path], inline: None, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run links its object, as it links one of the project's own
    commits: a container is shown a link's target alone, at its real path.
    Two commits of that repository are held by one clone, and a file they
    share is one object there, fetched once."""
    producer, spec = upstream(github, analysis, FIRST, store=str(tmp_path / "store"))
    unlocked = re.findall(r'commit: "(\w+)"', spec)[0]
    dataset._git(["annex", "lock", "-q", "results/fit.txt"], cwd=producer)
    dataset._git(["commit", "-q", "-m", "lock fit"], cwd=producer)
    assert publish.publish(producer).ok
    locked = dataset.head(producer)
    root = analysis(spec)
    stage = staging.take(root, dataset.head(root))
    real, ran = project._run, []

    def recording(argv: list[str], **kwargs: object) -> object:
        ran.append(argv)
        return real(argv, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(project, "_run", recording)
    for commit in (locked, unlocked):
        given = staging.give(root, stage.root, Commit(commit, UPSTREAM), ["results/fit.txt"])
        assert given == ([], {})

    assert len([argv for argv in ran if "get" in argv]) == 1

    target = (stage.root / plan.COMMITS / locked / "results" / "fit.txt").readlink()
    assert target.is_absolute() and not target.is_symlink()
    assert target.read_text() == "first\n"
    assert target == (stage.root / plan.COMMITS / unlocked / "results" / "fit.txt").readlink()
    clone = dataset.clone_of(root, UPSTREAM)
    assert target.is_relative_to(clone)
    # Set up as convergence sets up a clone of a project on GitHub.
    assert dataset._git(["config", "remote.origin.annex-ignore"], cwd=clone).strip() == "true"


def test_another_repository_a_run_cannot_reach_is_said_so_in_astras_words(
    github: GitHub, analysis: Callable[..., Path], inline: None
) -> None:
    """ASTRA says it could not fetch the commit, and `lc fetch` could not
    either."""
    root = analysis(READS_UPSTREAM % ("0" * 40))

    with pytest.raises(ProjectError, match="REMOTE_UNREACHABLE") as refused:
        engine.materialize(root, [], cluster_id=CLUSTER_ID)

    assert "lc fetch" not in str(refused.value)


def test_a_verb_that_fetches_nothing_names_lc_fetch_for_a_commit_astra_lacks(
    github: GitHub, analysis: Callable[..., Path], inline: None
) -> None:
    """`lc status`, `lc status --files` and `materialize --check` read
    another repository's commit only from ASTRA's cache: where it lacks
    it, each refuses in ASTRA's words and names `lc fetch`, though the
    repository is there to fetch from. `lc fetch`, with no target, fetches
    it, and nothing of its files."""
    root = analysis(upstream(github, analysis, _REPORT)[1])

    for read in (engine.status, lambda at: engine.check(at, []),
                 lambda at: sources.file_status(at, ())):
        with pytest.raises(ProjectError, match="REMOTE_UNREACHABLE") as refused:
            read(root)
        assert "`lc fetch` fetches that commit" in str(refused.value)

    assert fetch(root, []).ok
    assert [found.result for found in engine.status(root).results] == ["copy"]
    assert not (root / dataset.CLONES).exists()


def test_another_repository_out_of_reach_after_reading_blocks_only_what_reads_it(
    github: GitHub, analysis: Callable[..., Path], inline: None
) -> None:
    """ASTRA's cache holds its commit and lc's clone nothing of it: a run
    makes what reads nothing of it, and names the repository and the
    commit it could not fetch, with what git said."""
    _, spec = upstream(github, analysis, _REPORT)
    at = re.findall(r'commit: "(\w+)"', spec)[0]
    root = analysis(spec + "  own:\n    type: data\n    format: txt\n    recipe:\n"
                           "      command: echo own > {output}\n")
    plan.build(root, offline=False)
    shutil.rmtree(github.at("alice/upstream"))
    said = f"{UPSTREAM} at {at[:12]}: git could not fetch it: "

    report = engine.materialize(root, [], cluster_id=CLUSTER_ID)

    assert (report.made, report.blocked) == (["own"], ["copy"]), (report.failed, report.warnings)
    assert any(note.startswith(said) for note in report.warnings), report.warnings


def test_astra_reaches_another_repository_as_lc_does(
    github: GitHub, analysis: Callable[..., Path], inline: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Asked online, ASTRA runs git in lc's process, in lc's environment:
    with lc's options for reaching a remote, ssh in batch mode say, after
    any configuration the environment already gives git, and no program
    asked for a password. The environment is as it was afterwards. Asked
    offline, nothing is set."""
    from astra import api

    root = analysis(upstream(github, analysis, _REPORT)[1])
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.directory")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "*")
    monkeypatch.delenv("GIT_ASKPASS", raising=False)
    before, real, seen = dict(os.environ), api.resolve, []

    def resolve(*args: object, **kwargs: object) -> object:
        seen.append(dict(os.environ))
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(api, "resolve", resolve)

    plan.resolved(root, offline=False)
    plan.resolved(root)

    online, offline = seen
    given = {online[f"GIT_CONFIG_KEY_{at}"]: online[f"GIT_CONFIG_VALUE_{at}"]
             for at in range(int(online["GIT_CONFIG_COUNT"]))}
    assert given["safe.directory"] == "*" and given["core.sshCommand"] == dataset.ssh(root)
    assert (online["GIT_ASKPASS"], online["GIT_TERMINAL_PROMPT"]) == ("", "0")
    assert offline == dict(os.environ) == before


def test_two_runs_setting_up_lcs_clone_at_once_share_one(
    github: GitHub, analysis: Callable[..., Path], inline: None
) -> None:
    """Each sets one up in a folder of its own: the first moved into place
    is the clone, and the other is taken away."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    spec = upstream(github, analysis, _REPORT)[1]
    at = re.findall(r'commit: "(\w+)"', spec)[0]
    root = analysis(spec)
    clone = dataset.clone_of(root, UPSTREAM)
    ready = Barrier(2, timeout=30)

    def hold() -> bool:
        ready.wait()
        return dataset.hold(root, UPSTREAM, at, ["results/fit.txt"])

    for _ in range(8):
        shutil.rmtree(root / dataset.CLONES, ignore_errors=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            done = [pool.submit(hold) for _ in range(2)]
        assert not [each.exception() for each in done if each.exception()]
        assert dataset._git_ok(["cat-file", "-e", f"{at}^{{commit}}"], cwd=clone)
        assert [each.name for each in clone.parent.iterdir()] == [clone.name]


def test_a_repositorys_credentials_are_never_shown(
    github: GitHub, analysis: Callable[..., Path], inline: None
) -> None:
    """A user or token its address carries is left out of what lc says, as
    for any remote's, and out of ASTRA's words."""
    github.new("alice/upstream")
    url = "https://alice:s3cret@github.com/alice/upstream"
    dataset._git(["config", "--global", "--add", f"url.{github.folder}/.insteadOf",
                  "https://alice:s3cret@github.com/"], cwd=github.folder)
    root = analysis(READS_UPSTREAM.replace(UPSTREAM, url) % ("0" * 40))
    stage = staging.take(root, dataset.head(root))

    (said,), _ = staging.give(root, stage.root, Commit("0" * 40, url), ["results/fit.txt"])
    with pytest.raises(ProjectError) as refused:
        plan.build(root)

    assert said.startswith(f"{UPSTREAM} at 000000000000: git could not fetch it: "), said
    assert "s3cret" not in said
    assert "github.com/alice/upstream" in str(refused.value)
    assert "s3cret" not in str(refused.value)


def test_what_astras_checker_says_of_another_repository_carries_no_credentials(
    github: GitHub, analysis: Callable[..., Path], inline: None
) -> None:
    """`fit`'s record there names a commit that repository no longer holds,
    its history rewritten: ASTRA's checker says so, naming the repository,
    and lc takes what it says without the credentials the address carries,
    in what it warns of and what `lc fetch` says."""
    producer, spec = upstream(github, analysis, _REPORT)
    tree = dataset._git(["rev-parse", "HEAD^{tree}"], cwd=producer).strip()
    alone = dataset._git(["commit-tree", tree, "-m", "squashed"], cwd=producer).strip()
    shutil.rmtree(github.at("alice/upstream"))
    github.new("alice/upstream")
    dataset._git(["push", "-q", "origin", f"{alone}:refs/heads/main", "git-annex"], cwd=producer)
    dataset._git(["config", "--global", "--add", f"url.{github.folder}/.insteadOf",
                  "https://alice:s3cret@github.com/"], cwd=github.folder)
    url = "https://alice:s3cret@github.com/alice/upstream"
    root = analysis((READS_UPSTREAM % alone).replace(UPSTREAM, url))

    report = engine.materialize(root, [], cluster_id=CLUSTER_ID)
    failed = fetch(root, ["upstream.fit"]).failed

    assert (report.made, report.blocked) == ([], ["copy"])
    said = [*report.warnings, *failed.values(), json.dumps(plan.build(root).checked.to_json())]
    assert any(f"`{UPSTREAM}` hasn't the record's commit" in each for each in said), said
    assert not [each for each in said if "s3cret" in each]


def test_the_rerun_entry_point_fetches_what_it_reads_of_another_repository(
    github: GitHub, analysis: Callable[..., Path], inline: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As a run does, in the same place: a fresh clone of the project has
    no clone of that repository."""
    root = analysis(upstream(github, analysis, _REPORT)[1])
    assert engine.materialize(root, [], cluster_id=CLUSTER_ID).ok
    shutil.rmtree(root / dataset.CLONES)
    monkeypatch.chdir(root)
    for own in ("results/copy.txt", ".astra/records/copy.txt.json"):
        (root / own).unlink()

    assert worker.main(["copy"]) == 0
    assert (root / "results" / "copy.txt").read_text() == "first\n"


def test_status_lists_what_is_read_of_another_repository_as_lcs_clone_holds_it(
    github: GitHub, analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """As it lists a file at another commit of the project's own history:
    by the id it is read as, a named input of it whether read or not, with
    that repository's address, without its credentials, as its source. It
    is to fetch until lc's clone holds its commit, then here where that
    clone, or a repository beside it, its store in a folder say, holds its
    bytes, as a probe reads them. Nothing is asked of that repository."""
    spec = upstream(github, analysis, FIRST + "inputs:\n  catalog: {path: catalog.txt}\n",
                    {"catalog.txt": "stars\n"}, store=str(tmp_path / "store"))[1]
    at = re.findall(r'commit: "(\w+)"', spec)[0]
    dataset._git(["config", "--global", "--add", f"url.{github.folder}/.insteadOf",
                  "https://alice:s3cret@github.com/"], cwd=github.folder)
    url = "https://alice:s3cret@github.com/alice/upstream"
    root = analysis(spec.replace(UPSTREAM, url))
    assert fetch(root, []).ok

    def facts() -> dict[str, dict[str, object]]:
        return {str(fact["path"]): fact for fact in sources.file_status(root, ())}

    unread, fit = facts()[f"{at}:catalog.txt"], facts()[f"{at}:results/fit.txt"]
    assert (unread["ids"], unread["sources"]) == (["upstream.catalog"], [UPSTREAM])
    assert (unread["availability"], unread["verification"]) == ("fetch needed", "unverified")
    assert (fit["ids"], fit["availability"], fit["key"]) == (["upstream.fit"], "fetch needed", None)
    dataset.hold(root, url, at, ["results/fit.txt"])
    shutil.rmtree(github.at("alice/upstream"))

    unread, fit = facts()[f"{at}:catalog.txt"], facts()[f"{at}:results/fit.txt"]

    assert not dataset.locations(dataset.clone_of(root, url), [str(fit["key"])])
    assert (fit["availability"], fit["verification"]) == ("available locally", "annex object")
    assert str(fit["key"]).startswith("SHA256E-") and fit["sources"] == [UPSTREAM]
    assert (unread["availability"], unread["verification"]) == ("available locally", "git blob")
    (asked,) = sources.file_status(root, (f"{at}:results/fit.txt",))
    assert asked["ids"] == ["upstream.fit"]
