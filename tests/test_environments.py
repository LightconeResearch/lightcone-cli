"""The environments a run's recipes run in, shared by every run of an identity.

Real uv, git and git-annex: whether an environment is built once, what a
recipe runs in, and what is left of the researcher's ``.venv`` are questions
no stub answers.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from conftest import CLUSTER_ID

from lightcone.engine import (
    container,
    dataset,
    environments,
    identity,
    project,
    staging,
    worker,
)
from lightcone.engine import materialize as engine

#: Two results that each say which environment their recipe ran in.
_PREFIX = """
spec_version: "0.1.0"
outputs:
  prefix:
    type: metric
    format: txt
    recipe:
      command: python -c 'import sys; print(sys.prefix)' > {output}
  again:
    type: metric
    format: txt
    recipe:
      command: python -c 'import sys; print(sys.prefix)' > {output}
"""


@pytest.fixture
def root(analysis: Callable[..., Path]) -> Path:
    return analysis(_PREFIX)


def _ran_in(root: Path, name: str) -> Path:
    return Path((root / "results" / f"{name}.txt").read_text().strip())


def _envs(root: Path) -> Path:
    return (root / ".lightcone/envs").resolve()


def _named(root: Path) -> str:
    """What the project's environment is called among them: its hash."""
    return identity.environment(root).rsplit(":", 1)[-1]


def _holder(root: Path, named: str | None = None) -> Path:
    """A run's folder, naming *named* as one does once it takes its environment."""
    folder = staging.fresh(root)
    folder.mkdir()
    if named is not None:
        (folder / environments.USED).parent.mkdir()
        (folder / environments.USED).write_text(f"urn:lightcone:env:sha256:{named}")
    return folder


def _taken(root: Path, runtime: container.Runtime) -> Path:
    """The environment a run takes, which then ends and removes its folder."""
    holder = _holder(root)
    try:
        return environments.prepare(root, runtime, identity.environment(root), holder)[0].env_dir
    finally:
        shutil.rmtree(holder)


def _forged(root: Path, named: str) -> Path:
    """An environment of *named*, published as a run that built it leaves it."""
    build = _envs(root) / f"{named}.{uuid4().hex}"
    (build / "bin").mkdir(parents=True)
    (_envs(root) / named).symlink_to(build.name)
    return build


def _syncs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Every uv sync the engine runs from here on, checks included."""
    run = project._run
    seen: list[list[str]] = []

    def recorded(argv: list[str], **kwargs: Any) -> Any:
        if argv[:2] == ["uv", "sync"]:
            seen.append(list(argv))
        return run(argv, **kwargs)

    monkeypatch.setattr(project, "_run", recorded)
    return seen


def test_runs_of_one_identity_share_one_environment_built_once(
    root: Path, monkeypatch: pytest.MonkeyPatch, inline: None
) -> None:
    """Built for every run, an environment is tens of thousands of files,
    and on a cluster every byte copied. Built once for its identity, the
    next run asks uv whether it is still what the lock says, which writes
    nothing, and runs in it. The researcher's `.venv` is not touched."""
    venv = root / ".venv" / "pyvenv.cfg"
    before = venv.stat().st_mtime_ns
    syncs = _syncs(monkeypatch)
    assert engine.materialize(root, ["prefix"], cluster_id=CLUSTER_ID).made == ["prefix"]
    built = [argv for argv in syncs if "--check" not in argv]
    syncs.clear()
    assert engine.materialize(root, ["again"], cluster_id=CLUSTER_ID).made == ["again"]

    env = _ran_in(root, "prefix")
    assert env.parent == _envs(root)
    assert env.name.startswith(f"{_named(root)}.")
    assert (_envs(root) / _named(root)).resolve() == env
    assert _ran_in(root, "again") == env
    assert len(built) == 1 and all("--check" in argv for argv in syncs) and syncs
    assert venv.stat().st_mtime_ns == before
    assert not dataset.status(root)


def test_an_environment_changed_since_it_was_built_is_built_again(
    root: Path, inline: None
) -> None:
    """A published environment is never synced again, since a repair would
    rewrite it under another run's recipes. One someone installed into is
    no longer what the lock says: a run builds another, and says so."""
    engine.materialize(root, ["prefix"], cluster_id=CLUSTER_ID)
    first = _ran_in(root, "prefix")
    extra = next(first.glob("lib/python*/site-packages")) / "extra-1.0.dist-info"
    extra.mkdir()
    (extra / "METADATA").write_text("Metadata-Version: 2.1\nName: extra\nVersion: 1.0\n")
    (extra / "INSTALLER").write_text("uv\n")
    (extra / "RECORD").write_text("")

    report = engine.materialize(root, ["again"], cluster_id=CLUSTER_ID)

    assert report.made == ["again"]
    assert _ran_in(root, "again") not in (first, Path())
    assert any("changed; built a new" in w for w in report.warnings)
    assert extra.is_dir()


def test_a_package_gets_an_environment_of_its_own_in_each_run(
    root: Path, inline: None
) -> None:
    """uv installs a package into its environment from the tree that
    synced it, so one shared would run another tree's code: a packaged
    project's environment is built in each run's checkout, as before."""
    pyproject = root / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text()
        + '\n[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        + '\n[tool.hatch.build.targets.wheel]\npackages = ["src/analysis"]\n'
    )
    (root / "src" / "analysis").mkdir(parents=True)
    (root / "src" / "analysis" / "__init__.py").write_text("")
    project._run(["uv", "lock", "-q", "--project", str(root)], cwd=root)
    dataset.save(root, [root], "make the project a package")

    assert engine.materialize(root, ["prefix"], cluster_id=CLUSTER_ID).made == ["prefix"]

    ran_in = _ran_in(root, "prefix")
    assert ran_in.name == ".venv"
    assert ran_in.parent.parent == (root / staging.RUNS).resolve()
    assert not (root / ".lightcone/envs").exists() or not list(_envs(root).iterdir())


def test_the_rerun_entry_point_shares_it_and_leaves_the_researchers_venv(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rerun gets a private tree and the shared environment by name."""
    venv = root / ".venv" / "pyvenv.cfg"
    before = venv.stat().st_mtime_ns
    monkeypatch.chdir(root)

    assert worker.main(["prefix"]) == 0

    assert _ran_in(root, "prefix").parent == _envs(root)
    assert venv.stat().st_mtime_ns == before


def test_two_runs_that_build_one_environment_at_once_each_finish_theirs(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither waits for the other, and neither is handed one half built:
    each builds at a path of its own, and the name leads to whichever was
    whole last."""
    runtime = container.runtime_for_run(root, build=False)
    name = identity.environment(root)
    converge = container.converge
    inner: list[Path] = []

    def and_another_meanwhile(world: container.Runtime) -> list[str]:
        if not inner:
            inner.append(Path())
            inner[0] = environments.prepare(root, runtime, name, _holder(root))[0].env_dir
        return converge(world)

    monkeypatch.setattr(container, "converge", and_another_meanwhile)

    outer = environments.prepare(root, runtime, name, _holder(root))[0].env_dir

    assert outer != inner[0]
    assert (outer / "pyvenv.cfg").is_file() and (inner[0] / "pyvenv.cfg").is_file()
    assert (_envs(root) / _named(root)).resolve() == outer


def test_a_build_cut_short_leaves_nothing_to_be_taken_for_an_environment(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupt too: the name leads to a whole environment, or to none."""
    runtime = container.runtime_for_run(root, build=False)

    def interrupted(world: container.Runtime) -> list[str]:
        (world.env_dir / "bin").mkdir(parents=True)
        raise KeyboardInterrupt

    monkeypatch.setattr(container, "converge", interrupted)

    with pytest.raises(KeyboardInterrupt):
        environments.prepare(root, runtime, identity.environment(root), _holder(root))

    assert list(_envs(root).iterdir()) == []


def test_an_environment_no_run_names_is_removed_when_a_run_takes_one(
    root: Path, inline: None
) -> None:
    """One the project moved away from, or a run cut short left: made again
    from uv's cache, it is cheap. The run's own stays, for the next."""
    _envs(root).mkdir(parents=True)
    gone = _forged(root, "0" * 64)

    assert engine.materialize(root, ["prefix"], cluster_id=CLUSTER_ID).made == ["prefix"]

    assert not gone.exists() and not (_envs(root) / ("0" * 64)).is_symlink()
    assert sorted(_envs(root).iterdir()) == sorted(
        [_envs(root) / _named(root), _ran_in(root, "prefix")]
    )


def test_a_run_that_is_kept_keeps_the_environment_it_names(root: Path) -> None:
    """A retained run's tasks may still be running on a cluster: what they
    run in stays until its folder is removed."""
    _envs(root).mkdir(parents=True)
    kept = _forged(root, "0" * 64)
    retained = _holder(root, "0" * 64)
    runtime = container.runtime_for_run(root, build=False)

    _taken(root, runtime)
    assert kept.is_dir() and (_envs(root) / ("0" * 64)).resolve() == kept

    shutil.rmtree(retained)
    _taken(root, runtime)
    assert not kept.exists()


def test_a_spare_build_goes_once_no_other_run_names_its_environment(root: Path) -> None:
    """Runs that start at once each build their own, and the name leads to
    one: the others are another run's while it names their identity, and
    nobody's after."""
    runtime = container.runtime_for_run(root, build=False)
    published = _taken(root, runtime)
    spare = _envs(root) / f"{_named(root)}.{uuid4().hex}"
    (spare / "bin").mkdir(parents=True)
    other = _holder(root, _named(root))

    assert _taken(root, runtime) == published
    assert spare.is_dir()

    shutil.rmtree(other)
    assert _taken(root, runtime) == published
    assert not spare.exists()


def test_a_run_that_names_its_environment_while_another_sweeps_keeps_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It names its environment before it looks for one. Named after the
    sweep read the runs, it may have found the environment before its name
    was taken away: the sweep reads the runs again before it removes any."""
    _envs(root).mkdir(parents=True)
    held = _forged(root, "0" * 64)
    named = environments._named
    reads: list[set[str]] = []

    def and_a_run_names_it_meanwhile(runs: Path, besides: Path | None = None) -> set[str]:
        found = named(runs, besides)
        if not reads:
            _holder(root, "0" * 64)
        reads.append(found)
        return found

    monkeypatch.setattr(environments, "_named", and_a_run_names_it_meanwhile)
    runtime = container.runtime_for_run(root, build=False)

    environments.prepare(root, runtime, identity.environment(root), _holder(root))

    assert "0" * 64 not in reads[0]
    assert not (_envs(root) / ("0" * 64)).is_symlink()
    assert held.is_dir()


def test_an_editable_package_imports_the_pinned_code(
    root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    from conftest import _Inline

    config = root / "pyproject.toml"
    config.write_text(config.read_text() + (
        '\n[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
        '\n[tool.hatch.build.targets.wheel]\npackages = ["src/analysis"]\n'
    ))
    module = root / "src/analysis/__init__.py"
    module.parent.mkdir(parents=True)
    module.write_text("VALUE = 'pinned'\n")
    spec = root / "astra.yaml"
    spec.write_text(_PREFIX.replace(
        "import sys; print(sys.prefix)", "import analysis; print(analysis.VALUE)",
    ))
    assert project._run(["uv", "lock", "--project", str(root)], cwd=root).returncode == 0
    dataset.save(root, [root], "make a package")

    class Edit(_Inline):
        def submit(self, fn: Any, *args: Any, key: str, resources: dict[str, float]) -> Any:
            module.write_text("VALUE = 'live edit'\n")
            return super().submit(fn, *args, key=key, resources=resources)

    @contextmanager
    def cluster(cluster_id: str) -> Iterator[_Inline]:
        yield Edit()

    monkeypatch.setattr(engine, "cluster_for_run", cluster)
    report = engine.materialize(root, ["prefix"], cluster_id=CLUSTER_ID)
    assert report.made == ["prefix"], report.warnings
    assert (root / "results/prefix.txt").read_text() == "pinned\n"
    assert module.read_text() == "VALUE = 'live edit'\n"
