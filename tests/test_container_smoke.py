"""The runtime's answer — the one file that can say the container layer works.

Everything here builds a real image, saves a real archive into a real
annexed repository, and runs real commands through a real runtime's mount
table. Gated exactly like the sandbox enforcement suite: hosts without a
runtime skip, and ``LC_CONTAINER_TESTS_REQUIRED=1`` (set in Linux CI)
turns that skip into a hard failure, with two tests covering the guard
itself — an unfailing guard is worse than none.

Parameterized over the runtimes actually present, because a leak or an
asymmetry only docker catches is still a bug.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import clone_of

from lightcone.engine import container, content, dataset, identity, image, publish
from lightcone.engine import materialize as engine
from lightcone.engine import run as engine_run
from lightcone.engine.project import ProjectError, child_env
from lightcone.engine.register import register

REQUIRED_ENV = "LC_CONTAINER_TESTS_REQUIRED"

_SPEC = """
spec_version: "0.1.0"
inputs:
  seed: {path: data/catalog.fits}
outputs:
  catalog:
    type: data
    format: fits
    inputs: [seed]
    recipe:
      command: test -L {inputs.seed} && cp {inputs.seed} {output}
  sums:
    type: metric
    format: txt
    inputs: [catalog]
    recipe:
      command: >-
        test -L {inputs.catalog} && cat {inputs.catalog} >/dev/null && echo "2+2" | bc > {output}
"""


def _available() -> list[str]:
    """The runtimes this host can actually run, probed once at collection.

    podman-hpc exists only where a site installed it (NERSC login nodes),
    so its parametrization never fires in CI — running this suite on such
    a host is the site spike.
    """
    found = []
    if shutil.which("podman-hpc"):
        found.append("podman-hpc")
    if shutil.which("podman"):
        found.append("podman")
    try:
        if (
            shutil.which("docker")
            and subprocess.run(["docker", "info"], capture_output=True, timeout=10).returncode == 0
        ):
            found.append("docker")
    except subprocess.TimeoutExpired:
        pass  # a hung daemon at collection time must not hang the suite
    return found


_RUNTIMES = _available()


def _gate(available: list[str]) -> None:
    if available:
        return
    if os.environ.get(REQUIRED_ENV):
        pytest.fail(
            f"{REQUIRED_ENV} is set but this host has no container runtime. "
            "Container tests must not be skipped on CI."
        )
    pytest.skip("no container runtime here")


@pytest.fixture(params=_RUNTIMES or [""])
def runtime(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """One available runtime, with the others hidden from detection."""
    _gate(_RUNTIMES)
    name = str(request.param)
    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda tool, path=None: (
            None
            if tool in ("podman-hpc", "podman", "docker") and tool != name
            else real_which(tool, path=path)
        ),
    )
    return name


@pytest.fixture
def cproject(analysis: Callable[..., Path]) -> Path:
    """A real committed project, containerized after its scaffold commit —
    the way a real project escalates: edit pyproject, commit, build."""
    root = analysis(_SPEC, files={"data/catalog.fits": "stars\n"})
    text = (root / "pyproject.toml").read_text()
    (root / "pyproject.toml").write_text(text + '\n[tool.lightcone.image]\napt-install = ["bc"]\n')
    dataset.save(root, [root], "containerize")
    return root


def _inspect_id(runtime: str, reference: str) -> str:
    argv = [runtime, "image", "inspect", "--format", "{{.Id}}", reference]
    out = subprocess.run(argv, capture_output=True, text=True, check=True).stdout.strip()
    return out.removeprefix("sha256:")


# ---- lc build ---------------------------------------------------------------


def test_build_commits_the_exact_bytes_and_leaves_the_tree_clean(
    runtime: str, cproject: Path
) -> None:
    resolved, action = container.build(cproject)

    assert action == "built"
    archive = image.archive_path(cproject, resolved.image_tag)
    assert archive.is_file()
    assert not dataset.status(cproject), "the archive commit left the tree dirty"
    # The user never sees a Containerfile — not in the tree, not beside
    # the archive.
    assert not list(cproject.rglob("Containerfile"))
    # Execution pins the id the runtime's own store gives the image the
    # build made — the image id, or under Docker's containerd store its
    # manifest's digest.
    assert resolved.store_id == _inspect_id(runtime, resolved.image_tag)
    # And the image carries its own identity.
    label = subprocess.run(
        [
            runtime,
            "image",
            "inspect",
            "--format",
            '{{index .Config.Labels "io.lightcone.image"}}',
            resolved.store_id,
        ],  # fmt: skip
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert json.loads(label) == json.loads(image.identity_document(cproject) or "")

    _, again = container.build(cproject)
    assert again == "present"


# ---- lc run: the probe ------------------------------------------------------


def test_the_probe_and_its_boundary(runtime: str, cproject: Path, cluster_id: str) -> None:
    """One image, the probe's whole contract — each denial beside the
    mutation check that proves the same reach works where it should.

    `lc run` never builds: the first probe refuses naming `lc build`, and
    succeeding after one is the mutation check. The mounts are the
    mechanism: an undeclared host file simply is not there (while the
    host itself reads it fine). The network is not controlled here any
    more than on the host mechanisms — `allowed`, symmetrically."""
    with pytest.raises(ProjectError, match="lc build"):
        engine_run.probe(cproject, ["bc", "--version"], cluster_id=cluster_id)

    container.build(cproject)
    outcome = engine_run.probe(cproject, ["bc", "--version"], cluster_id=cluster_id)
    assert outcome.returncode == 0
    assert outcome.attestation.mechanism == runtime
    assert outcome.attestation.network == "allowed"
    assert outcome.attestation.fs == "declared"

    linked = engine_run.probe(
        cproject, ["bash", "-c",
                   "ln -s ../data/catalog.fits results/input; cat results/input"],
        cluster_id=cluster_id,
    )
    assert linked.returncode == 0
    denied_input = engine_run.probe(
        cproject, ["bash", "-c",
                   "ln -s ../data/catalog.fits results/input; echo corrupt > results/input"],
        cluster_id=cluster_id,
    )
    assert denied_input.returncode != 0
    assert (cproject / "data/catalog.fits").read_text() == "stars\n"

    outside = Path.home() / ".lc-smoke-outside.txt"
    outside.write_text("host secret\n")
    try:
        denied = engine_run.probe(cproject, ["cat", str(outside)], cluster_id=cluster_id)
        assert denied.returncode != 0
        assert outside.read_text() == "host secret\n"  # the host itself can
    finally:
        outside.unlink()

    # The rootfs is read-only: a write outside the declared set is a
    # loud denial, not bytes vanishing with the container. The mutation
    # check is the same write into results/, which must succeed.
    rootfs = engine_run.probe(cproject, ["bash", "-c", "mkdir /output"], cluster_id=cluster_id)
    assert rootfs.returncode != 0
    results = engine_run.probe(
        cproject, ["bash", "-c", "touch results/probe-write"], cluster_id=cluster_id
    )
    assert results.returncode == 0
    (cproject / "results" / "probe-write").unlink()

    loopback = engine_run.probe(
        cproject,
        ["python", "-c", 'import socket; socket.socket().bind(("127.0.0.1", 0))'],
        cluster_id=cluster_id,
    )
    assert loopback.returncode == 0

    # A file the project holds only a stand-in for is shown its bytes where
    # another repository of this machine keeps them: mounted over it, with
    # nothing fetched. The same read on the host is the stand-in's.
    beside = clone_of(cproject, cproject.parent)
    dataset._git(["annex", "get", "-q", "data/catalog.fits"], cwd=beside)
    dataset._git(["remote", "add", "beside", str(beside)], cwd=cproject)
    dataset._git(["annex", "drop", "-q", "--force", "data/catalog.fits"], cwd=cproject)
    assert content.standin(cproject / "data/catalog.fits") == "git-annex"
    shown = engine_run.probe(
        cproject, ["bash", "-c", "test \"$(cat data/catalog.fits)\" = stars"],
        cluster_id=cluster_id,
    )
    assert shown.returncode == 0, shown.notes
    assert content.standin(cproject / "data/catalog.fits") == "git-annex"


# ---- lc materialize ---------------------------------------------------------


def test_materialize_end_to_end_in_the_image(runtime: str, cproject: Path, cluster_id: str) -> None:
    """The whole layer at once: the driver builds and commits the image,
    converges the in-image environment, runs the recipe behind the mount
    table, records the environment the image is part of, and leaves the
    tree clean — through the real Dask cluster, not a stub."""
    report = engine.materialize(cproject, [], cluster_id=cluster_id)

    assert report.ok, report.warnings
    assert report.made == ["catalog", "sums"]
    assert (cproject / "results/sums.txt").read_text() == "4\n"
    assert not dataset.status(cproject)

    archive = image.archive_path(cproject, image.tag(cproject))
    assert archive.is_file()
    made = json.loads((cproject / ".astra/records/sums.txt.json").read_text())
    assert made["generated_by"]["environment"]["iri"] == identity.environment(cproject)

    # The record lists the archive, so a rerun's `datalad get` fetches
    # the exact bytes before the worker runs. Parsed rather than matched
    # as text, because the record is datalad's format, not ours.
    record = dataset._git(["log", "-1", "--format=%B"], cwd=cproject)
    body = record.partition("=== Do not change lines below ===")[2].partition("^^^")[0]
    assert json.loads(body)["extra_inputs"] == [archive.relative_to(cproject).as_posix()]


def test_a_checkpoint_on_scratch_is_carried_on_from_in_the_image(
    runtime: str, cproject: Path, cluster_id: str, tmp_path: Path
) -> None:
    """`.lightcone/checkpoints` a symlink to a scratch filesystem: the
    container is given the folder there at the path `LC_CHECKPOINT` names,
    and the next run finishes from what the first saved."""
    spec = cproject / "astra.yaml"
    spec.write_text(spec.read_text().replace(
        "test -L {inputs.seed} && cp {inputs.seed} {output}",
        'if test -e "$LC_CHECKPOINT/half"; then cp "$LC_CHECKPOINT/half" {output}; '
        'else cp {inputs.seed} "$LC_CHECKPOINT/half"; exit 3; fi',
    ))
    dataset.save(cproject, [spec], "stop once")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (cproject / ".lightcone").mkdir(exist_ok=True)
    (cproject / ".lightcone" / "checkpoints").symlink_to(scratch)

    stopped = engine.materialize(cproject, ["catalog"], cluster_id=cluster_id)

    assert stopped.failed == ["catalog"], stopped.warnings
    (saved,) = (scratch / "results/catalog.fits").iterdir()
    assert (saved / "half").read_text() == "stars\n"

    finished = engine.materialize(cproject, [], cluster_id=cluster_id)

    assert finished.made == ["catalog", "sums"], finished.warnings
    assert (cproject / "results/catalog.fits").read_text() == "stars\n"
    assert not (scratch / "results/catalog.fits").exists()
    assert not dataset.status(cproject)


def test_registered_input_is_read_in_place_in_the_image(
    runtime: str, cproject: Path, cluster_id: str, tmp_path: Path,
) -> None:
    raw = tmp_path / "archive" / "night.fits"
    raw.parent.mkdir()
    raw.write_text("external exposure")
    sibling = raw.with_name("another.fits")
    sibling.write_text("private")
    register(cproject, str(raw), "data/renamed.fits")
    spec = cproject / "astra.yaml"
    spec.write_text(spec.read_text().replace("data/catalog.fits", "data/renamed.fits")
                    .replace("cp {inputs.seed} {output}",
                             "cat {inputs.seed} > {output} && echo done >> {output}"))
    dataset.save(cproject, [cproject], "use the archived exposure")
    container.build(cproject)
    probe = engine_run.probe(
        cproject,
        ["sh", "-c", 'cat data/renamed.fits && test ! -e "$1" && test ! -w data/renamed.fits',
         "probe", str(sibling)],
        cluster_id=cluster_id,
    )
    assert probe.returncode == 0, probe.notes
    report = engine.materialize(cproject, ["catalog"], cluster_id=cluster_id)
    assert report.ok, report.warnings
    assert (cproject / "results/catalog.fits").read_text() == raw.read_text() + "done\n"
    key = dataset.annexed(cproject)["data/renamed.fits"]
    assert not dataset.locations(cproject, [key])
    assert not dataset.status(cproject)
    preview = publish.publish(cproject, check=True)
    archive = image.archive_path(cproject, image.tag(cproject)).relative_to(cproject)
    assert preview.unsent[archive.as_posix()] == "image"
    assert "data/renamed.fits" in preview.failed


def test_a_rerun_on_a_clone_fetches_the_archive_and_reproduces(
    runtime: str,
    cproject: Path,
    tmp_path: Path,
    engine_dist: Path,
    cluster_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record's whole claim, on the machine that matters: a clone with
    no annex content and no local image. `datalad rerun` fetches the
    archive through the annex (it is in `extra_inputs`), the worker loads
    it and syncs `.lightcone/venv` in-image, and the output reproduces."""
    pytest.importorskip("datalad")
    if runtime != _RUNTIMES[0]:
        # The rerun is a subprocess and detects the host's preferred
        # runtime for itself — a monkeypatch cannot reach it, so running
        # this under any other parameter would silently retest the first.
        pytest.skip("the rerun subprocess always uses the host's preferred runtime")
    monkeypatch.setattr(
        engine, "_engine_requirement", lambda: f"lightcone-cli @ {engine_dist.as_uri()}"
    )
    report = engine.materialize(cproject, [], cluster_id=cluster_id)
    assert report.ok, report.warnings
    archive = image.archive_path(cproject, image.tag(cproject)).relative_to(cproject)
    made = json.loads((cproject / ".astra/records/sums.txt.json").read_text())

    clone = tmp_path / "clone"
    dataset._git(["clone", "-q", str(cproject), str(clone)], cwd=tmp_path)
    for key, value in (("user.email", "t@example.com"), ("user.name", "Test")):
        dataset._git(["config", key, value], cwd=clone)
    dataset._git(["annex", "init", "-q", "clone"], cwd=clone)
    # No annex content: the archive here is a pointer until rerun gets it.
    with pytest.raises(content.ContentNotFetchedError):
        content.require_fetched(clone / archive)

    proc = subprocess.run(
        [sys.executable, "-c", "from datalad.api import rerun; rerun('HEAD')"],
        cwd=clone,
        capture_output=True,
        text=True,
        env=child_env(),
    )

    assert proc.returncode == 0, proc.stderr
    rerun = json.loads((clone / ".astra/records/sums.txt.json").read_text())
    assert rerun["content_hash"] == made["content_hash"]
    assert not dataset.status(clone)


# ---- the guard on this file itself -----------------------------------------


def test_the_ci_guard_fails_rather_than_skipping(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one test here that must pass everywhere: CI cannot go green by
    skipping the rest. Without this, `LC_CONTAINER_TESTS_REQUIRED` is a
    comment."""
    monkeypatch.setenv(REQUIRED_ENV, "1")
    with pytest.raises(pytest.fail.Exception, match="must not be skipped"):
        _gate([])


def test_without_the_guard_a_runtimeless_host_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    """And off CI it stays a skip — a laptop without podman should run the
    rest of the suite, not fail it."""
    monkeypatch.delenv(REQUIRED_ENV, raising=False)
    with pytest.raises(pytest.skip.Exception):
        _gate([])
