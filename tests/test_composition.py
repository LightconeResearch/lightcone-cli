"""The specification's ways of composing analyses, run end to end.

An analysis declares sub-analyses by path, or reads another commit of the
project's own history. Each runs on a real project: we check where its
results and records land, what each recipe read, and whether ASTRA finds
it all unchanged afterwards.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import CLUSTER_ID, FIRST, clone_of, since

from lightcone.engine import dataset, plan, sources, staging, templates, worker
from lightcone.engine import materialize as engine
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
    staging.give(root, leftover.root, at, ["data/catalog.txt"])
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


_READS_UPSTREAM = """
spec_version: "0.1.0"
analyses:
  upstream: {url: "%s", commit: "%s"}
outputs:
  copy:
    type: data
    format: txt
    inputs: [upstream.fit]
    recipe:
      command: cat {inputs} > {output}
"""


def test_an_analysis_declared_from_another_repository_is_refused(
    analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """lc reads other commits from the project's own history only."""
    upstream = analysis(FIRST)
    made_at = dataset.head(upstream)
    upstream = upstream.rename(tmp_path / "upstream")
    root = analysis(_READS_UPSTREAM % (upstream.as_uri(), made_at))

    with pytest.raises(ProjectError, match="`upstream` is declared from another repository"):
        engine.materialize(root, [], cluster_id=CLUSTER_ID)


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
