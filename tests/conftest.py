"""Shared test fixtures for lightcone-cli tests."""

from __future__ import annotations

import shutil
import subprocess
import textwrap
import tomllib
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from lightcone.engine import dataset, project, templates
from lightcone.engine.compute.model import Identity
from lightcone.engine.plan import ResultId, Task
from lightcone.engine.project import _run as _real_run

CLUSTER_ID = Identity(provider="local", native_id="test", token="test").encode()


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def local_allocation_scope(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """Count only this session's local allocations, never the developer's or another suite's.

    Returns:
        The session's base temporary directory, for independent launchers to scope by.
    """
    from lightcone.engine.compute import local

    root = tmp_path_factory.getbasetemp()
    owners = local._running_owners
    monkeypatch.setattr(
        local, "_running_owners", lambda: [o for o in owners() if o[1].is_relative_to(root)],
    )
    monkeypatch.delenv("NERSC_HOST", raising=False)
    # The built-in local offer takes its GPUs from this mask.
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    return root


@pytest.fixture(autouse=True)
def ambient_uv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip scrubbable ``UV_*`` out of the suite's environment.

    CI pins its matrix interpreter through an ambient ``UV_PYTHON``,
    which the scrub correctly drops and reports — so without this every
    converge in the suite carries the warning and every ``warnings ==
    []`` assertion depends on the host. Derived from the scrub's own
    predicate, so a variable the allowlist later admits stops being
    stripped here for free; the scrub tests set their own variables
    back deliberately.
    """
    import os

    from lightcone.engine.project import _uv_scrubbed

    for name in [k for k in os.environ if _uv_scrubbed(k)]:
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def astra_cache(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ASTRA's cache — file hashes, papers — out of the developer's
    own, so no test reads what another run left there."""
    monkeypatch.setenv("ASTRA_CACHE_DIR", str(tmp_path_factory.mktemp("astra-cache")))


@pytest.fixture(autouse=True)
def machine_uv_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Blind the suite to the host's machine-level uv configuration.

    The advisory probe reads ``~/.config/uv/uv.toml`` and
    ``/etc/uv/uv.toml`` — host state a fixture cannot scrub through the
    environment (``/etc`` has no variable), so a developer's own config
    would add a warning to every scan. The probe's own tests monkeypatch
    the paths back to fixtures deliberately.
    """
    from lightcone.engine import identity

    monkeypatch.setattr(identity, "_machine_config_paths", tuple)


@pytest.fixture(autouse=True)
def no_github(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite off GitHub, and off the developer's own credentials.

    Nothing here may call GitHub's API, and no test may behave otherwise
    on a host where ``gh`` is logged in or a token is exported. The
    :func:`github` fixture puts a GitHub made of local repositories in
    its place.
    """
    from lightcone.engine import github as engine

    def refuse(method: str, path: str, token: str | None, body: object = None) -> object:
        raise AssertionError(f"a test called GitHub's API: {method} {path}")

    monkeypatch.setattr(engine, "_call", refuse)
    monkeypatch.setattr(engine, "has_gh", lambda: False)
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)


class GitHub:
    """A github.com made of bare repositories in a folder.

    git reaches ``https://github.com/<owner>/<name>`` there through
    ``url.<folder>.insteadOf``, so every clone, fetch and push a test
    makes is a real one; the REST API is answered from the same folder.
    The token's owner is ``alice``.
    """

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        #: Each call made to the API, as ``(method, path, body)``.
        self.calls: list[tuple[str, str, object]] = []

    def at(self, slug: str) -> Path:
        """Where ``<owner>/<name>`` is kept."""
        return self.folder / slug

    def new(self, slug: str, *, private: bool = True) -> Path:
        """Create ``<owner>/<name>``, empty, as someone does at github.com/new."""
        repository = self.at(slug)
        _must(_real_run(["git", "init", "-q", "--bare", str(repository)], cwd=self.folder), [])
        (repository / "visibility").write_text("private" if private else "public")
        return repository

    def visibility(self, slug: str) -> str:
        """Who can read ``<owner>/<name>``."""
        return (self.at(slug) / "visibility").read_text()

    def call(
        self, method: str, path: str, token: str | None, body: dict[str, object] | None = None
    ) -> tuple[int, dict[str, object]]:
        """Answer one call to the REST API."""
        self.calls.append((method, path, body))
        parts = path.strip("/").split("/")
        if path == "/user":
            return (200, {"login": "alice"}) if token else (401, {"message": "Bad credentials"})
        if method == "POST" and body is not None:
            owner = "alice" if path == "/user/repos" else parts[1]
            if self.at(f"{owner}/{body['name']}").exists():
                return 422, {
                    "message": "Repository creation failed.",
                    "errors": [{"message": "name already exists on this account"}],
                }
            self.new(f"{owner}/{body['name']}", private=bool(body["private"]))
            return 201, {}
        slug = f"{parts[1]}/{parts[2]}"
        repository = self.at(slug)
        if not repository.exists():
            return 404, {"message": "Not Found"}
        if method == "PATCH" and body is not None:
            if body.get("private") is False:
                (repository / "visibility").write_text("public")
            if "default_branch" in body:
                ref = f"refs/heads/{body['default_branch']}"
                held = _real_run(["git", "rev-parse", "-q", "--verify", ref], cwd=repository)
                if held.returncode:
                    return 422, {"message": "Validation Failed"}
                self.show_first(slug, str(body["default_branch"]))
            return 200, {}
        private = self.visibility(slug) == "private"
        if private and not token:
            return 404, {"message": "Not Found"}
        return 200, {"private": private}

    def default_branch(self, slug: str) -> str:
        """The branch ``<owner>/<name>`` shows first: its ``HEAD``, as a clone takes it."""
        head = _real_run(["git", "symbolic-ref", "--short", "HEAD"], cwd=self.at(slug))
        return str(head.stdout).strip()

    def show_first(self, slug: str, branch: str) -> None:
        """Make *branch* the one ``<owner>/<name>`` shows first."""
        ref = f"refs/heads/{branch}"
        _must(_real_run(["git", "symbolic-ref", "HEAD", ref], cwd=self.at(slug)), [])


@pytest.fixture
def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitHub:
    """Stand a local :class:`GitHub` in for github.com, with a token to create with.

    The global git configuration is replaced by one that sends github.com
    there, and carries the identity a clone commits with.
    """
    from lightcone.engine import github as engine

    hub = GitHub(tmp_path / "github.com")
    hub.folder.mkdir()
    config = tmp_path / "gitconfig"
    config.write_text(
        f'[url "{hub.folder}/"]\n\tinsteadOf = https://github.com/\n'
        "[user]\n\tname = Test\n\temail = t@example.com\n"
        "[init]\n\tdefaultBranch = main\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GH_TOKEN", "a-token")
    monkeypatch.setattr(engine, "_call", hub.call)
    return hub


@pytest.fixture(autouse=True)
def tools(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Fake every external tool convergence shells out to, so the suite is
    hermetic — no network, no real resolution, no subprocesses.

    Models each tool's observable effect: ``uv lock`` writes ``uv.lock``,
    ``uv sync`` materializes ``.venv``, ``git init`` makes ``.git``,
    ``git annex init`` marks the repository annexed. The ``--check``
    probes and ``git config --get annex.uuid`` answer from what those
    left behind — enough for the convergence tests; drift is exercised by
    tests that stub ``_run`` themselves, since only uv can really tell a
    stale lock from a current one, and only git can really answer an
    ignore rule.

    Returns the recorded argv lists, so a test can assert on *which* tools
    ran with *which* flags. :func:`uv_calls` narrows that to uv.
    """
    calls: list[list[str]] = []
    # Repositories `git annex init` has been run in. Kept in memory
    # rather than on disk because `.git` is a *file* in a linked
    # worktree, so there is nowhere inside it to leave a marker.
    annexed: set[Path] = set()
    # What `git config` has been told, per repository — the annex filter
    # converges through a config write and a config read, and a fake that
    # forgot the write would report the same item repaired forever.
    config: dict[tuple[Path, str], str] = {}

    def fake_run(argv: list[str], *, cwd: Path, **_: object) -> MagicMock:
        calls.append(list(argv))
        project = _project(argv) if "--project" in argv else cwd
        if argv[0] == "uv" and "--check" in argv:
            artifact = "uv.lock" if argv[1] == "lock" else ".venv"
            return MagicMock(returncode=0 if (project / artifact).exists() else 1)
        if argv[:2] == ["uv", "lock"]:
            # Only has to exist and be non-empty — convergence parses no lock.
            (project / "uv.lock").write_text("version = 1\n")
        elif argv[:2] == ["uv", "sync"]:
            (project / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
        elif argv[:2] == ["git", "init"]:
            (cwd / ".git").mkdir(exist_ok=True)
        elif argv[:3] == ["git", "annex", "init"]:
            annexed.add(_repo(cwd))
        elif argv[:2] == ["git", "config"] and argv[-1] == "annex.uuid":
            return MagicMock(returncode=0 if _repo(cwd) in annexed else 1)
        elif argv[:3] == ["git", "config", "--local"] and "--get" in argv:
            # The key is last; the flags in between are git's own reading
            # conventions (`--type=bool`), which the store does not model
            # because the engine only ever writes one value.
            value = config.get((_repo(cwd), argv[-1]))
            code = 0 if value is not None else 1
            return MagicMock(returncode=code, stdout=(value or "") + "\n", stderr="")
        elif argv[:2] == ["git", "config"] and len(argv) == 4 and not argv[2].startswith("-"):
            config[(_repo(cwd), argv[2])] = argv[3]
        elif argv[:2] == ["git", "check-ignore"]:
            return _fake_check_ignore(cwd, argv[-1])
        return MagicMock(returncode=0, stdout="", stderr="")

    from lightcone.engine import project

    monkeypatch.setattr(project, "_run", fake_run)
    # Narrowly, for two reasons. `project.shutil` *is* the global
    # `shutil` module, so a blanket fake here patches `shutil.which` for
    # the whole suite — it did, and the sandbox tests built their exec
    # set from it, every tool resolving to a path that exists on Linux
    # and not on macOS, so the enforcement suite tested a policy no user
    # would ever get. And the answer is never invented: convergence asks
    # only *whether* uv, git and git-annex exist, and `_run` is faked
    # too, so nothing ever execs what comes back. Where the tool is
    # really installed, that is what is returned; where it is not, the
    # stub says so rather than naming a plausible path that isn't there.
    real_which = shutil.which

    def fake_which(name: str, path: str | None = None) -> str | None:
        if name in ("uv", "git", "git-annex"):
            return real_which(name) or f"/stub/{name}"
        return real_which(name, path=path)

    monkeypatch.setattr(project.shutil, "which", fake_which)
    return calls


class _Inline:
    """Run a graph in this thread, in the order it was submitted.

    Submission is topological, so a dependent is submitted only after its
    upstreams have already run — which means the "handles" it is passed
    are the upstream results themselves, exactly what the worker expects.
    """

    def validate(self, tasks: Iterable[Task]) -> dict[ResultId, dict[str, float]]:
        """Run fixture tasks without a finite cluster resource envelope."""
        return {task.id: {} for task in tasks}

    def submit(
        self, fn: Callable[..., object], *args: object, key: str, resources: dict[str, float],
    ) -> object:
        return fn(*args)

    def completed(self, handles: list[object]) -> Iterator[object]:
        yield from handles


@pytest.fixture
def inline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the Dask cluster with an in-thread scheduler — the one
    monkeypatch point `cluster_for_run` exists to be."""
    from lightcone.engine import materialize

    @contextmanager
    def fake(cluster_id: str) -> Iterator[_Inline]:
        assert cluster_id == CLUSTER_ID
        yield _Inline()

    monkeypatch.setattr(materialize, "cluster_for_run", fake)


@pytest.fixture
def cluster_id(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Borrow a real small Dask cluster through the explicit connection seam."""
    from distributed import Client, LocalCluster

    from lightcone.engine import compute

    with LocalCluster(
        n_workers=1, threads_per_worker=2, processes=False, dashboard_address=None,
        resources={"CPU": 2, "MEMORY": 1024**3},
    ) as cluster:
        @contextmanager
        def connect(value: str) -> Iterator[Client]:
            assert value == CLUSTER_ID
            with Client(cluster, set_as_default=False) as client:
                yield client

        monkeypatch.setattr(compute, "connect", connect)
        yield CLUSTER_ID


@pytest.fixture
def real_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt out of :func:`tools`, and run the real git and git-annex.

    The hermetic default is right for convergence, which needs only each
    tool's observable effect. Storage is not: what ``git annex add`` does
    to a working tree *is* the thing under test, and no fake can tell you
    whether a file ended up as an annex symlink or as a blob in git.
    """
    from lightcone.engine import project

    monkeypatch.setattr(project, "_run", _real_run)


@pytest.fixture
def analysis(tmp_path: Path, real_tools: None) -> Callable[..., Path]:
    """Build a real, committed lc project — the one fixture that runs a graph.

    Everything is genuine: a uv environment, a git repository with an
    annex, an ``astra.yaml``, and a first commit. That is the price of
    testing execution at all — the questions are whether a recipe runs
    under the boundary, whether bytes land in the annex, and whether the
    tree is clean afterwards, and no stub answers any of them.

    It is cheap anyway: the project declares no dependencies, so `uv lock`
    and `uv sync` together cost milliseconds.
    """

    def build(spec: str, files: dict[str, str] | None = None) -> Path:
        root = tmp_path / "analysis"
        for name in ("results", "data"):
            (root / name).mkdir(parents=True, exist_ok=True)

        (root / "pyproject.toml").write_text(
            '[project]\nname = "analysis"\nversion = "0.1.0"\n'
            'requires-python = ">=3.11"\ndependencies = []\n'
        )
        (root / ".python-version").write_text(templates.python_version())
        (root / ".gitattributes").write_text(templates.read("gitattributes.tmpl"))
        (root / ".gitignore").write_text(templates.read("gitignore.tmpl"))
        (root / "astra.yaml").write_text(textwrap.dedent(spec))
        for name, text in (files or {}).items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text))

        for argv in (["uv", "lock", "-q"], ["uv", "sync", "-q", "--locked", "--exact"]):
            _must(project._run([*argv, "--project", str(root)], cwd=root), argv)
        dataset.init_git(root)
        for key, value in (("user.email", "t@example.com"), ("user.name", "Test")):
            dataset._git(["config", key, value], cwd=root)
        dataset.init_annex(root)
        (root / ".datalad").mkdir(exist_ok=True)
        (root / ".datalad" / "config").write_text(
            templates.datalad_config(dataset_id="4b7b5c1e-0000-4000-8000-000000000000")
        )
        dataset.save(root, [root], "scaffold")
        return root

    return build


def clone_of(root: Path, into: Path) -> Path:
    """Clone *root* into a usable annexed repository, as a colleague would.

    The identity is set because `clone` does not copy one and
    `annex init` makes a commit — so without it this fails on any host
    with no usable global identity, CI included. No annex content is
    fetched: a fresh clone holds pointers.
    """
    cloned = into / "clone"
    dataset._git(["clone", "-q", str(root), str(cloned)], cwd=into)
    for key, value in (("user.email", "t@example.com"), ("user.name", "Test")):
        dataset._git(["config", key, value], cwd=cloned)
    dataset._git(["annex", "init", "-q", "clone"], cwd=cloned)
    return cloned


def remote_origin(root: Path, clone: Path) -> None:
    """Reach the fixture as a network remote so the test exercises a transfer."""
    url = "https://example.test/analysis"
    dataset._git(["config", f"url.{root}.insteadOf", url], cwd=clone)
    dataset._git(["remote", "set-url", "origin", url], cwd=clone)


#: Two results in one universe, with the second reading the first.
CHAIN = """
spec_version: "0.1.0"

decisions:
  method:
    options:
      alpha: {}
      beta: {}

outputs:
  first:
    type: data
    format: txt
    decisions: [method]
    recipe:
      command: echo {decisions.method} > {output}

  second:
    type: data
    format: txt
    inputs: [first]
    recipe:
      command: cat {inputs.first} > {output}

universes:
  baseline:
    decisions: {method: alpha}
"""

#: Give the second result distinct bytes so git-annex can fetch it independently.
DISTINCT_RESULTS = CHAIN.replace("cat {inputs.first} >", "cat {inputs.first} {inputs.first} >")


#: An analysis whose one result, made once, says it was made first.
FIRST = """
spec_version: "0.1.0"
outputs:
  fit:
    type: data
    format: txt
    recipe:
      command: echo first > {output}
"""

#: The same analysis later, `fit` made otherwise, and `compare` reading it
#: beside the `fit` it had at an earlier commit, given as `%s`.
SINCE = """
spec_version: "0.1.0"
analyses:
  previous: {path: ., commit: "%s"}
outputs:
  fit:
    type: data
    format: txt
    recipe:
      command: echo second > {output}
  compare:
    type: report
    format: txt
    inputs: [fit, previous.fit]
    recipe:
      command: cat {inputs} > {output}
"""


def since(root: Path, *, made: bool = True) -> str:
    """Commit the project as :data:`FIRST` has it — `fit` made there, unless
    not *made* — then declare that commit as `previous` (:data:`SINCE`).

    Returns:
        The commit `previous` is declared at.
    """
    if made:
        from lightcone.engine import materialize

        assert materialize.materialize(root, [], cluster_id=CLUSTER_ID).ok
    at = dataset.head(root)
    spec = root / "astra.yaml"
    spec.write_text(SINCE % at)
    dataset.save(root, [spec], "compare with an earlier commit")
    return at


#: Where GitHub holds the other repository an analysis reads.
UPSTREAM = "https://github.com/alice/upstream"

#: An analysis that copies `fit` of :data:`UPSTREAM`, at a commit given as
#: `%s`.
READS_UPSTREAM = f"""
spec_version: "0.1.0"
analyses:
  upstream: {{url: "{UPSTREAM}", commit: "%s"}}
outputs:
  copy:
    type: data
    format: txt
    inputs: [upstream.fit]
    recipe:
      command: cat {{inputs}} > {{output}}
"""


def upstream(
    github: GitHub, analysis: Callable[..., Path], spec: str,
    files: dict[str, str] | None = None, *, store: str = "",
) -> tuple[Path, str]:
    """Make *spec*'s results in a repository of its own, and put it on GitHub
    at :data:`UPSTREAM`: with a plain ``git push``, its commits and
    git-annex's branch, or published with its data in *store*.

    Returns:
        The repository, and :data:`READS_UPSTREAM` declaring it at the
        commit its results were made at.
    """
    from lightcone.engine import materialize, publish

    made = analysis(spec, files)
    assert materialize.materialize(made, [], cluster_id=CLUSTER_ID).ok
    at = dataset.head(made)
    made = made.rename(made.parent / "upstream")
    if store:
        project.converge(made)
        dataset.save(made, [made], "what lc init scaffolds")
        assert publish.publish(made, UPSTREAM.removeprefix("https://"), visibility="private",
                               data=store).ok
    else:
        github.new("alice/upstream")
        dataset._git(["remote", "add", "origin", UPSTREAM], cwd=made)
        dataset._git(["push", "-q", "origin", "HEAD", "git-annex"], cwd=made)
    return made, READS_UPSTREAM % at


def with_idna(root: Path) -> Path:
    """Have the project at *root* depend on idna, locked, synced and committed.

    A recipe that imports it runs only in the environment the lock
    describes: an empty one, which `uv run --no-sync` creates where there
    is none, fails the import. Resolving it needs the package index.
    """
    pyproject = root / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace("dependencies = []", 'dependencies = ["idna"]')
    )
    for argv in (["uv", "lock", "-q"], ["uv", "sync", "-q", "--locked", "--exact"]):
        _must(project._run([*argv, "--project", str(root)], cwd=root), argv)
    dataset.save(root, [root], "depend on idna")
    return root


def locked_version(root: Path, name: str) -> str:
    """The version the lock at *root* pins the package *name* at."""
    lock = tomllib.loads((root / "uv.lock").read_text())
    return str(next(package["version"] for package in lock["package"] if package["name"] == name))


def _must(proc: object, argv: list[str]) -> None:
    if getattr(proc, "returncode", 1) != 0:
        raise AssertionError(f"{' '.join(argv)} failed:\n{getattr(proc, 'stderr', '')}")


def _repo(cwd: Path) -> Path:
    """The work tree *cwd* is in — an annex belongs to the repository, not
    to the directory the command happened to run from."""
    return next((p for p in [cwd, *cwd.parents] if (p / ".git").exists()), cwd)


def _fake_check_ignore(cwd: Path, path: str) -> MagicMock:
    """A deliberately literal stand-in for ``git check-ignore -v``.

    Not gitignore semantics — those belong to git, and the tests that need
    them use a real repository. This recognises exactly the shapes that put
    ``results/`` out of reach: the ``results/*`` an older lc scaffold wrote,
    and the ``results/`` or ``results`` someone writes by hand.
    """
    ignore = cwd / ".gitignore"
    if not ignore.exists():
        return MagicMock(returncode=1, stdout="", stderr="")
    wanted = path.rstrip("/")
    for number, line in enumerate(ignore.read_text().splitlines(), start=1):
        if (pattern := line.strip()) and pattern.rstrip("*").rstrip("/") == wanted:
            return MagicMock(
                returncode=0, stdout=f".gitignore:{number}:{pattern}\t{path}\n", stderr=""
            )
    return MagicMock(returncode=1, stdout="", stderr="")


def _project(argv: list[str]) -> Path:
    """The project root a uv invocation was pointed at."""
    return Path(argv[argv.index("--project") + 1])


def uv_calls(calls: list[list[str]]) -> list[list[str]]:
    """Just the uv invocations, with the leading ``uv`` stripped."""
    return [c[1:] for c in calls if c[0] == "uv"]


def probes(calls: list[list[str]]) -> list[list[str]]:
    """Just the read-only ``--check`` probes."""
    return [c for c in uv_calls(calls) if "--check" in c]


@pytest.fixture(scope="session")
def engine_dist(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the exact working code for DataLad replay.

    Development records install the engine from a direct git requirement.
    Here the corresponding direct wheel requirement includes uncommitted
    code too. uv permits URL dependencies of a direct requirement, whereas
    an index release cannot carry them.

    Returns:
        The built wheel, installed by its URI in the rerun.
    """
    dist = tmp_path_factory.mktemp("engine-dist")
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(dist)],
        cwd=Path(__file__).parent.parent,
        check=True,
        capture_output=True,
        text=True,
    )
    return next(dist.glob("*.whl"))
