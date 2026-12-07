"""Fetching named inputs and current results through real Git repositories."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import (
    CLUSTER_ID,
    DISTINCT_RESULTS,
    FIRST,
    UPSTREAM,
    GitHub,
    clone_of,
    remote_origin,
    since,
    upstream,
)

from lightcone.engine import content, dataset, image, materialize
from lightcone.engine.fetch import fetch
from lightcone.engine.project import ProjectError

_FIRST = "results/baseline/first.txt"
_SECOND = "results/baseline/second.txt"


def test_fetch_brings_the_bytes_of_current_results_and_not_of_stale_ones(
    analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """A stale result's recorded bytes are not what the analysis asks for,
    and a run makes it again: fetching them is a transfer for nothing."""
    root = analysis(DISTINCT_RESULTS)
    assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    clone = clone_of(root, tmp_path)
    remote_origin(root, clone)
    spec = clone / "astra.yaml"
    spec.write_text(spec.read_text().replace("cat {inputs.first}", "cat -u {inputs.first}"))
    dataset.save(clone, [spec], "change the second recipe")

    report = fetch(clone, [])

    assert (report.fetched, report.left, report.failed) == (
        ["first#baseline"], {"second#baseline": "stale"}, {}
    )
    assert (clone / _FIRST).read_text() == "alpha\n"
    with pytest.raises(content.ContentNotFetchedError):
        content.require_fetched(clone / _SECOND)
    assert [(r.state, r.unfetched) for r in materialize.status(clone).results] == [
        ("ok", False), ("stale", False)
    ]
    assert not dataset.status(clone)
    assert fetch(clone, ["first"]).present == ["first#baseline"]


def test_fetch_brings_into_the_clone_bytes_a_repository_beside_it_holds(
    analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """The repository a clone was cloned from is a folder here: its object
    is no reason to leave the clone's stand-in, which `lc status` would
    still call unfetched."""
    root = analysis(DISTINCT_RESULTS)
    assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    clone = clone_of(root, tmp_path)

    report = fetch(clone, ["first"])

    assert (report.fetched, report.in_place) == (["first#baseline"], [])
    assert (clone / _FIRST).read_text() == "alpha\n"
    assert [r.unfetched for r in materialize.status(clone).results] == [False, True]


def test_fetch_of_a_target_fetches_it_and_not_what_it_reads(
    analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    root = analysis(DISTINCT_RESULTS)
    assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    clone = clone_of(root, tmp_path)
    remote_origin(root, clone)

    assert fetch(clone, ["second"]).fetched == ["second#baseline"]
    assert [r.unfetched for r in materialize.status(clone).results] == [True, False]


_READS = """
spec_version: "0.1.0"
inputs:
  catalog: {path: data/catalog.txt}
outputs:
  fit:
    type: data
    format: txt
    inputs: [catalog]
    recipe:
      command: cat {inputs.catalog} {inputs.catalog} > {output}
"""


def test_fetch_brings_an_input_named_by_its_id(
    analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """An input is what its commit names, whatever reads it: fetched when
    named, to read it, and never with a result or with no target."""
    root = analysis(_READS, {"data/catalog.txt": "catalog v1\n"})
    assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    clone = clone_of(root, tmp_path)
    remote_origin(root, clone)

    assert fetch(clone, []).fetched == ["fit"]
    with pytest.raises(content.ContentNotFetchedError):
        content.require_fetched(clone / "data/catalog.txt")

    report = fetch(clone, ["catalog"])

    assert (report.fetched, report.inputs, report.ok) == (["catalog"], ["catalog"], True)
    assert (clone / "data/catalog.txt").read_text() == "catalog v1\n"
    again = fetch(clone, ["catalog", "fit"])
    assert (again.fetched, again.present) == ([], ["catalog", "fit"])
    assert not dataset.status(clone)



def test_fetch_with_no_target_brings_the_image_archive_too(
    analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """A cluster's compute nodes may reach no remote: a clone holds the
    archive every run enters once it has fetched everything."""
    root = analysis(_READS, {"data/catalog.txt": "catalog v1\n"})
    assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    pyproject = root / "pyproject.toml"
    pyproject.write_text(pyproject.read_text() + "\n[tool.lightcone.image]\napt-install = []\n")
    tag = image.tag(root)
    archive = image.archive_path(root, tag)
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"an image archive\n")
    dataset.save(root, [pyproject, archive], "declare and build an image")
    clone = clone_of(root, tmp_path)
    remote_origin(root, clone)

    named = fetch(clone, ["fit"])
    assert (named.fetched, named.image) == (["fit"], "")
    report = fetch(clone, [])

    assert (report.fetched, report.present, report.image) == ([tag], ["fit"], tag)
    assert image.archive_path(clone, tag).read_bytes() == b"an image archive\n"
    assert fetch(clone, []).present == ["fit", tag]
    assert not dataset.status(clone)

def test_fetch_of_what_names_nothing_says_what_there_is(
    analysis: Callable[..., Path], inline: None
) -> None:
    root = analysis(_READS, {"data/catalog.txt": "catalog v1\n"})

    with pytest.raises(ProjectError) as refused:
        fetch(root, ["catlog"])

    assert "no result or input matches `catlog`" in str(refused.value)
    assert "Results: fit. Inputs: catalog." in str(refused.value)


def test_an_input_nobody_holds_is_not_said_to_be_one_a_run_makes(
    analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """A clone of a clone that never fetched the input: the log names the
    first repository, which is no remote here. A result in that state is
    made again; nothing makes an input, so nothing says so."""
    root = analysis(_READS, {"data/catalog.txt": "catalog v1\n"})
    (tmp_path / "second").mkdir()
    second = clone_of(clone_of(root, tmp_path), tmp_path / "second")

    report = fetch(second, ["catalog"])

    assert report.failed == {"catalog": dataset.NO_REMOTE}


def test_fetch_brings_a_result_from_a_commit_as_it_brings_an_input(
    analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """`previous.fit` is read, never made: fetched when named, at the
    commit `previous` names, and never with no target."""
    root = analysis(FIRST)
    at = since(root)
    clone = clone_of(root, tmp_path)
    remote_origin(root, clone)
    (key,) = dataset.keys(clone, [f"{at}:results/fit.txt"]).values()

    assert fetch(clone, []).fetched == []
    assert not dataset.locations(clone, [key])

    report = fetch(clone, ["previous.fit"])

    assert (report.fetched, report.inputs, report.ok) == (["previous.fit"], [], True)
    assert dataset.locations(clone, [key])
    assert fetch(clone, ["previous.fit"]).in_place == ["previous.fit"]
    assert not dataset.status(clone)


def test_a_result_from_a_commit_its_record_does_not_hold_at_is_not_fetched(
    analysis: Callable[..., Path], inline: None
) -> None:
    """`previous.fit` was never made at the commit `previous` names, so
    nothing is built from it (STALE_INPUT), and there is nothing to fetch."""
    root = analysis(FIRST)
    since(root, made=False)

    report = fetch(root, ["previous.fit"])

    assert (report.fetched, list(report.failed)) == ([], ["previous.fit"])
    assert "STALE_INPUT" in report.failed["previous.fit"]
    with pytest.raises(ProjectError, match=r"Results: compare, fit, previous\.fit\."):
        fetch(root, ["previous.fits"])


#: Two inputs of another repository's analysis, both its one file.
_CATALOGS = ('spec_version: "0.1.0"\ninputs:\n  catalog: {path: catalog.txt}\n'
             '  stars: {path: catalog.txt}\n')


def test_an_input_of_another_repository_is_fetched_when_named(
    github: GitHub, analysis: Callable[..., Path], inline: None
) -> None:
    """Into lc's clone of that repository: one git keeps is fetched with
    its commit, and here once that clone holds it. With no target, nothing
    of it is fetched."""
    producer, reads = upstream(github, analysis, _CATALOGS, {"catalog.txt": "stars\n"})
    root = analysis(reads.replace("[upstream.fit]", "[upstream.catalog]"))

    assert fetch(root, []).ok and not (root / dataset.CLONES).exists()
    report = fetch(root, ["upstream.catalog", "upstream.stars"])

    assert report.ok, report.failed
    assert report.fetched == report.inputs == ["upstream.catalog", "upstream.stars"]
    held = dataset._git(["show", f"{dataset.head(producer)}:catalog.txt"],
                        cwd=dataset.clone_of(root, UPSTREAM))
    assert held == "stars\n"
    assert fetch(root, ["upstream.catalog"]).present == ["upstream.catalog"]


def test_a_result_of_another_repository_is_fetched_from_its_store_when_named(
    github: GitHub, analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """`upstream.fit` is read, never made: fetched into lc's clone of that
    repository, as a result from a commit of the project's own history is
    into the project, and read where it is after that."""
    root = analysis(upstream(github, analysis, FIRST, store=str(tmp_path / "store"))[1])
    at = re.findall(r'commit: "(\w+)"', (root / "astra.yaml").read_text())[0]

    report = fetch(root, ["upstream.fit"])

    assert (report.fetched, report.ok) == (["upstream.fit"], True), report.failed
    clone = dataset.clone_of(root, UPSTREAM)
    (key,) = dataset.keys(clone, [f"{at}:results/fit.txt"]).values()
    assert dataset.locations(clone, [key])
    assert fetch(root, ["upstream.fit"]).in_place == ["upstream.fit"]
    assert not dataset.status(root)


def test_an_input_of_another_repository_needs_no_committer(
    github: GitHub, analysis: Callable[..., Path], inline: None
) -> None:
    """git-annex is set up in lc's clone, where its log goes nowhere, under
    a name of lc's own."""
    _, reads = upstream(github, analysis, _CATALOGS, {"catalog.txt": "stars\n"})
    root = analysis(reads.replace("[upstream.fit]", "[upstream.catalog]"))
    for key in ("user.email", "user.name"):
        dataset._git(["config", "--unset", key], cwd=root)
    config = Path(os.environ["GIT_CONFIG_GLOBAL"])
    config.write_text(config.read_text().replace("\tname = Test\n\temail = t@example.com\n",
                                                 "\tuseConfigOnly = true\n"))
    assert not dataset._git_ok(["var", "GIT_COMMITTER_IDENT"], cwd=root)

    report = fetch(root, ["upstream.catalog"])

    assert report.fetched == ["upstream.catalog"], report.failed


def test_fetching_an_input_does_not_set_git_annex_up_behind_lc_inits_back(
    analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """Asked to fetch in a clone it was never set up in, git-annex sets
    itself up (measured), without the flag that makes a missing filter
    loud: the next `git add` could then put raw bytes in git."""
    root = analysis(_READS, {"data/catalog.txt": "catalog v1\n"})
    clone = tmp_path / "plain"
    dataset._git(["clone", "-q", str(root), str(clone)], cwd=tmp_path)

    with pytest.raises(ProjectError, match="`lc init` sets it up"):
        fetch(clone, ["catalog"])

    assert not dataset.is_annexed(clone)


def test_a_result_its_remote_lost_is_missing_once_a_fetch_finds_out(
    analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """The log says what was last heard of a remote, and `git annex get`
    fails alike on a remote that lost a copy and on one it cannot reach.
    Asked, the remote says which: what it lost is missing from then on."""
    root = analysis(DISTINCT_RESULTS)
    assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    clone = clone_of(root, tmp_path)
    remote_origin(root, clone)
    key = dataset._git(["annex", "lookupkey", _FIRST], cwd=root).strip()
    stored = root / dataset._git(["annex", "contentlocation", key], cwd=root).strip()
    stored.parent.chmod(0o755)
    stored.unlink()  # behind git-annex's back: its log still says root holds it

    report = fetch(clone, [])

    assert (list(report.failed), report.fetched) == (["first#baseline"], ["second#baseline"])
    assert report.failed["first#baseline"].startswith(dataset.NO_REMOTE)
    assert "lc materialize" in report.failed["first#baseline"]
    states = [(r.result, r.state) for r in materialize.status(clone).results]
    assert states == [("first#baseline", "missing"), ("second#baseline", "ok")]


def test_a_remote_that_cannot_be_reached_is_left_as_the_log_has_it(
    analysis: Callable[..., Path], inline: None, tmp_path: Path
) -> None:
    """Unreachable is not lost: what the remote holds may be fetched later,
    and calling it missing would have a run make it again."""
    root = analysis(DISTINCT_RESULTS)
    assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    clone = clone_of(root, tmp_path)
    dataset._git(["remote", "set-url", "origin", str(tmp_path / "gone")], cwd=clone)

    report = fetch(clone, ["first"])

    assert list(report.failed) == ["first#baseline"]
    assert "origin" in report.failed["first#baseline"]
    assert not report.ok
    first = materialize.status(clone).results[0]
    assert (first.state, first.unfetched, first.remotes) == ("ok", True, ["origin"])
