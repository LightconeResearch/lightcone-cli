"""Utilities to manage a Lightcone project.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from functools import cache, partial
from pathlib import Path
from typing import Literal

from lightcone.engine import dataset, templates

SPEC_FILENAME = "astra.yaml"


class ProjectError(Exception):
    """A project cannot be read or converged."""


# =============================================================================
# The convergence report
# =============================================================================


@dataclass
class ConvergenceReport:
    """What a convergence did, or — in check mode — would have done.

    ``warnings`` carries problems convergence can *see* but must not fix;
    they are advisory and never affect ``converged``. ``blocked`` is
    different: an item convergence cannot complete at all, which does
    count — a report must never claim a project is converged while
    something convergence is responsible for is absent.
    """

    created: list[str] = field(default_factory=list)
    repaired: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    #: Whether the project is online at all: its ``origin`` is a repository
    #: on GitHub. No part of ``converged``: a project is whole without it.
    online: bool = False

    @property
    def converged(self) -> bool:
        """Whether the project needed nothing done to it.

        Note the tense: after a write run that created files this is
        ``False``. It reports what convergence *found*, not whether the
        project is now good.
        """
        return not self.created and not self.repaired and not self.blocked

    def as_dict(self) -> dict[str, object]:
        """Return the report as JSON-ready data, ``converged`` first.

        Built from :func:`dataclasses.asdict`, so a field added to the
        report cannot silently go missing from ``lc init --json``.

        Returns:
            Every field, with ``converged`` first.
        """
        return {"converged": self.converged, **asdict(self)}


class _Converger:
    """Decide-then-maybe-write, so check mode reuses the real decisions.

    Every item routes through :meth:`item`, :meth:`file`, or
    :meth:`blocked`, which record the outcome first and only then apply it
    when ``write`` is set. That is what keeps ``lc init --check`` honest: it
    is the same code path with side effects switched off, not a second
    implementation.
    """

    def __init__(self, *, write: bool) -> None:
        self.write = write
        self.report = ConvergenceReport()

    def item(
        self,
        name: str,
        present: bool,
        apply: Callable[[], object],
        *,
        is_current: Callable[[], bool] | None = None,
    ) -> None:
        """Converge something whose *presence* is the question.

        Args:
            name: What to call it in the report.
            present: Whether it is already there.
            apply: Creates or repairs it. Called only when writing.
            is_current: Makes it a *derived* artifact instead, one whose
                agreement with its inputs is the question — a ``uv.lock``
                that no longer matches ``pyproject.toml`` is exactly as
                unconverged as a missing one, and reports as ``repaired``.
                Consulted only when present, so a fresh project pays no
                probe.
        """
        if not present:
            self.report.created.append(name)
        elif is_current is None or is_current():
            self.report.unchanged.append(name)
            return
        else:
            self.report.repaired.append(name)
        if self.write:
            apply()

    def file(
        self,
        name: str,
        path: Path,
        template: Callable[[], str],
        repair: Callable[[str], str | None] | None = None,
    ) -> None:
        """Create a file from a template, or offer it to a repair.

        Args:
            name: What to call it in the report.
            path: Where it goes. Parent directories are created, so a
                managed file never depends on an earlier item.
            template: Renders the file. A thunk rather than a string, so
                check mode renders nothing and a steady-state run renders
                only what it writes.
            repair: Receives the current text and returns the fixed text,
                or ``None`` when the file is already fine. Must be
                conservative by construction.
        """
        if not path.exists():
            self.report.created.append(name)
            if self.write:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(template())
        elif repair is not None and (fixed := repair(path.read_text())) is not None:
            self.report.repaired.append(name)
            if self.write:
                path.write_text(fixed)
        else:
            self.report.unchanged.append(name)

    def blocked(self, name: str, reason: str) -> None:
        """Record an item convergence cannot complete, and why.

        Stronger than :meth:`warn`: the project is not converged, so
        ``--check`` fails rather than reporting a file that is not there.

        Args:
            name: What to call it in the report.
            reason: What the user must do, recorded as a warning.
        """
        self.report.blocked.append(name)
        self.report.warnings.append(reason)

    def warn(self, message: str) -> None:
        """Record something convergence can see but must not fix."""
        self.report.warnings.append(message)


# =============================================================================
# Convergence
# =============================================================================


def converge(directory: Path, *, write: bool = True) -> ConvergenceReport:
    """Converge a directory into an ASTRA project. Idempotent.

    Creates whatever is missing, repairs the pieces lightcone manages, and
    never overwrites a file the user owns. A directory that already holds
    an ``astra.yaml`` is adopted, not rejected. Project files are left
    uncommitted for the user to review, including in a new repository.

    Args:
        directory: The project root, created if absent.
        write: False for check mode, which touches nothing — not even the
            directory — and reports what a real run would have done.

    Returns:
        What was created, repaired, left alone or blocked, plus warnings.

    Raises:
        ProjectError: If uv, git or git-annex is missing, or any of them
            fails.
    """
    directory = directory.resolve()

    require_uv()
    require_git()
    require_git_annex()

    c = _Converger(write=write)
    if warning := uv_scrub_warning():
        c.warn(warning)
    if refusal := _misplaced(directory):
        # Nothing is written, so nothing lands in another repository.
        c.blocked(".git", refusal)
        return c.report

    if write:
        directory.mkdir(parents=True, exist_ok=True)

    def spec() -> None:
        # astra's own scaffold, the one `astra init` writes: an empty
        # astra.yaml, and nothing else. `astra.api` loads the whole library,
        # so it is imported here, where a spec is really written.
        from astra import api

        api.init_analysis(directory)

    c.item("astra.yaml", (directory / SPEC_FILENAME).exists(), spec)
    _converge_uv_project(c, directory)
    c.file(
        ".gitignore",
        directory / ".gitignore",
        partial(templates.read, "gitignore.tmpl"),
        repair=templates.gitignore_repair,
    )
    _converge_dataset(c, directory)
    _converge_tracked_dir(c, directory, "data", partial(templates.read, "data-README.md.tmpl"))
    _converge_tracked_dir(
        c, directory, "results", partial(templates.read, "results-README.md.tmpl")
    )
    # The MyST report is a recommended add-on on top of the spec, not part
    # of it — which is why it is scaffolded here and not by `astra init`.
    c.file("myst.yml", directory / "myst.yml", partial(templates.read, "myst.yml.tmpl"))
    c.file(
        "index.md",
        directory / "index.md",
        lambda: templates.index_md(title=directory.name or "My Analysis"),
    )

    # Lock and sync last: they are the expensive steps, and they are
    # meaningless until pyproject.toml and .python-version exist.
    c.item(
        "uv.lock",
        (directory / "uv.lock").exists(),
        lambda: _uv(c, ["lock"], directory=directory),
        is_current=lambda: _lock_is_current(directory),
    )
    # Locking is resolution and works on the bare host in both modes; a
    # *sync* of a containerized project is the host-sync deadlock in
    # miniature — the lock's system-level dependencies (the reason the
    # project containerized at all) are not on the host, so the sync
    # fails and `--check` would report unconverged forever. The
    # environment converge in containerized mode belongs to the verbs,
    # which run it inside the image.
    if mode(directory) == "direct":
        c.item(
            ".venv",
            (directory / ".venv").exists(),
            lambda: _uv(c, _SYNC_ARGS, directory=directory),
            is_current=lambda: _env_is_current(directory),
        )

    return c.report


def require_uv() -> None:
    """Refuse early when uv is absent — it is the environment substrate.

    Raises:
        ProjectError: If uv is not on ``PATH``.
    """
    if shutil.which("uv") is None:
        raise ProjectError(
            "uv is required (the environment substrate). Install it: "
            "https://docs.astral.sh/uv/getting-started/installation/"
        )


def require_git() -> None:
    """Refuse early when git is absent.

    The one tool uv cannot install, and the only admitted exception to an
    otherwise uv-installable stack.

    Raises:
        ProjectError: If git is not on ``PATH``.
    """
    if shutil.which("git") is None:
        raise ProjectError(
            "git is required (results are versioned in the repository). "
            "Install it: https://git-scm.com/downloads"
        )


#: The oldest git-annex lc runs: 10.20261026 is the first that sends
#: nothing, to any remote, from a clone with a special remote it has not
#: confirmed (CVE-2026-112818). With an older one, a clone would publish
#: to wherever the repository's history says.
_ANNEX = (10, 20261026)

#: Where a git-annex that new comes from. A system tool with its own
#: binary, not a Python library: the PyPI wheels need glibc 2.34, which
#: EL8 hosts lack, and a distribution's own package is usually older
#: than the floor.
_ANNEX_INSTALL = (
    "Install it from conda-forge (`conda install -c conda-forge git-annex`), git-annex's "
    "standalone build (https://git-annex.branchable.com/install/), or, on a host with "
    "glibc 2.34 or later, with lc itself: `uv tool install --with-executables-from "
    "git-annex 'lightcone-cli[bundled-annex]'`."
)


#: How lc asks which git-annex it runs: the one git-annex command that
#: :func:`_run` lets through unchecked, since it is the check.
_ANNEX_VERSION = ["git", "annex", "version", "--raw"]


@cache
def require_git_annex() -> None:
    """Refuse when git-annex is missing, or older than lc runs.

    Probed by the name git itself searches for: ``git annex`` is git
    finding a ``git-annex`` executable on ``PATH``, not a builtin.
    git-annex is a system requirement, which no install of lc puts there
    unless asked to, so this is the one check of it, made once a process:
    :func:`_run` asks it before every git-annex command, and a verb that
    would otherwise change something before its first asks it up front.

    Raises:
        ProjectError: If ``git-annex`` is not on ``PATH``, or is older than
            :data:`_ANNEX`.
    """
    if shutil.which("git-annex") is None:
        raise ProjectError(
            "git-annex is required (it stores the bytes results are made of) and is not "
            f"on PATH. {_ANNEX_INSTALL}"
        )
    raw = _run(_ANNEX_VERSION, cwd=Path.cwd()).stdout.strip()
    found = re.match(r"(\d+)\.(\d+)", raw)
    if found is None or (int(found[1]), int(found[2])) < _ANNEX:
        raise ProjectError(
            f"lc runs git-annex {_ANNEX[0]}.{_ANNEX[1]} or later, the first that sends "
            f"nothing to a store a clone has not confirmed, and found {raw or 'none'}. "
            f"{_ANNEX_INSTALL}"
        )


def uv_prefix(directory: Path) -> list[str]:
    """Build the ``uv run`` hop that pins a command to a project.

    ``--locked`` makes a stale lock uv's loud error rather than a silent
    relock, and ``--project`` is explicit because uv's walk-up discovery
    is never trusted. ``--no-sync`` because the driver converges the
    environment before submitting anything; a per-task sync would have
    concurrent workers writing the same ``.venv``.

    Args:
        directory: The project to pin to.

    Returns:
        The argv prefix, ending in ``--``.
    """
    return ["uv", "run", "--locked", "--no-sync", "--project", str(directory), "--"]


def sync(directory: Path, env: dict[str, str]) -> list[str]:
    """Make the host environment match ``uv.lock``. Direct mode's converge.

    Both entry points that execute recipes converge before they start,
    rather than checking and refusing: workers pass ``--no-sync``, so
    nothing else would notice a lock edited without a sync, and a record
    naming an environment the recipe did not run under is the identity
    model saying something untrue. The containerized twin is
    ``container.sync``, which runs the same uv command inside the image —
    callers pick by :func:`mode`, because only they know whether an image
    has been ensured.

    Args:
        directory: The project root.
        env: The environment to run uv in; its ``UV_PROJECT_ENVIRONMENT``
            names the environment synced.

    Returns:
        Whatever uv warned about.

    Raises:
        ProjectError: If uv fails.
    """
    return _check_call(
        ["uv", *_SYNC_ARGS, "--project", str(directory)], cwd=directory, env=env
    )


def _converge_uv_project(c: _Converger, directory: Path) -> None:
    """pyproject.toml + .python-version — the environment definition.

    An existing ``pyproject.toml`` is the user's: read, never edited.
    """
    c.file(
        "pyproject.toml",
        directory / "pyproject.toml",
        lambda: templates.pyproject(name=project_name(directory)),
    )
    c.file(".python-version", directory / ".python-version", templates.python_version)


def _converge_tracked_dir(
    c: _Converger, directory: Path, name: str, readme: Callable[[], str]
) -> None:
    """A directory the repository tracks, plus the README that makes it exist.

    Git carries no empty directories, so a tracked directory that starts
    empty needs a file to survive a clone. The README is that file, and it
    is also where what belongs in the directory is written down.
    """
    path = directory / name
    if path.exists() and not path.is_dir():
        c.blocked(f"{name}/", f"{name} exists but is not a directory.")
        return
    c.item(f"{name}/", path.is_dir(), path.mkdir)
    c.file(f"{name}/README.md", path / "README.md", readme)


def _converge_dataset(c: _Converger, directory: Path) -> None:
    """The repository: git for the pointers, git-annex for the bytes.

    The project is the top of its repository (:func:`_misplaced`), so the
    repository is the directory's own ``.git``: a folder, or a file in a
    linked worktree, hence ``exists`` rather than ``is_dir``.

    Then the two files that make the storage policy: ``.gitattributes``
    routes results and inputs into the annex and keeps records in git,
    and ``.datalad/config`` carries a dataset id — the one thing a git +
    git-annex repository lacks to *be* a DataLad dataset, so a project is
    one from birth rather than by later adoption. The id is generated
    once and never regenerated, because ``file`` writes only what is
    missing; the run record reads it back through ``dataset.dataset_id``.
    """
    c.item(".git", (directory / ".git").exists(), lambda: dataset.init_git(directory))
    # After the item above, so a fresh project has a repository to annex.
    # `annexed` is read *before* the item applies: in write mode the init
    # runs inline, and the filter item below must still know whether this
    # run created the annex (created) or found one (repaired).
    annexed = _can_ask_git(directory) and dataset.is_annexed(directory)
    # Read here for the same reason: setting git-annex up settles part of it.
    settled = not (_can_ask_git(directory) and dataset.unsettled(directory))

    def annex() -> None:
        # Settled first: asked to set itself up beside an `origin` on
        # GitHub, git-annex asks GitHub whether it holds bytes (measured),
        # and this has to work offline.
        dataset.settle(directory)
        dataset.init_annex(directory)

    c.item("git-annex", annexed, annex)
    # The one thing `git annex init` does not set, and the reason it
    # matters is in `dataset.set_annex_filter_required`.
    c.item(
        "annex-filter",
        annexed,
        lambda: dataset.set_annex_filter_required(directory),
        is_current=lambda: dataset.annex_filter_required(directory),
    )
    attributes = directory / ".gitattributes"
    # Read before the repair, not after: the check is on the text a repair
    # would leave behind, and check mode never writes one.
    authored = attributes.read_text() if attributes.exists() else ""
    c.file(
        ".gitattributes",
        attributes,
        partial(templates.read, "gitattributes.tmpl"),
        repair=templates.gitattributes_repair,
    )
    if misplaced := templates.gitattributes_disorder(authored):
        c.blocked(
            ".gitattributes",
            f".gitattributes would put `{misplaced}` after a line that has to "
            "come before it, and git-annex takes the last match — so results "
            "would be committed to git as plain blobs instead of reaching the "
            "annex. Convergence only ever appends, so it cannot reorder a file "
            "the user wrote. Put lightcone's lines in this order:\n  "
            + "\n  ".join(templates.entries("gitattributes.tmpl")),
        )
    c.file(
        ".datalad/config",
        directory / ".datalad" / "config",
        lambda: templates.datalad_config(dataset_id=str(uuid.uuid4())),
    )
    # What a clone keeps of where the project is published, which no clone
    # gets from another. After git-annex is set up, which is what enables
    # the store the project declares.
    if _can_ask_git(directory) and dataset.target(directory) is not None:
        c.report.online = True
        c.item(
            "publication settings",
            settled and not dataset.unsettled(directory),
            lambda: dataset.settle(directory),
        )
    _converge_committable(c, directory)


def _converge_committable(c: _Converger, directory: Path) -> None:
    """Refuse to call a project converged while its results are unignorable.

    Results and declared inputs are committed, so an ignore rule covering
    either is not a preference — it is a project where materializing
    reports success and commits nothing, silently, because ``git add``
    skips ignored paths without a word.

    A repair is not available: ``.gitignore`` convergence only ever
    appends, deliberately, so a rule the user wrote — or one an older
    scaffold wrote before results were tracked — stays until they delete
    it. Blocked rather than warned, because it is convergence failing at
    something it is responsible for.
    """
    if not _can_ask_git(directory):
        return
    for name in ("results", "data"):
        # Asked with the trailing slash, because the rule that matters most
        # here — the `results/*` an older lc scaffold wrote — ignores the
        # directory's *contents*, and does not match the bare name at all.
        if rule := dataset.ignore_rule(directory, f"{name}/"):
            c.blocked(
                f"{name}/",
                f"{name}/ is git-ignored by `{rule}`, so nothing in it can be "
                f"committed — and {name}/ is versioned in the repository. "
                "Delete that line and run `lc init` again.",
            )


def _misplaced(directory: Path) -> str | None:
    """Why *directory* cannot hold a project, or None where it can.

    lc runs at the top of a git repository that has no submodules: every
    path a record names, the dirty-tree check and the checkout a run takes
    are the repository's, from its top. A folder in no repository is not
    misplaced, since ``lc init`` makes it one. A pure filesystem question,
    so check mode answers it for a directory that does not exist yet.
    """
    if (directory / ".gitmodules").exists():
        return f"{directory} has submodules, and lc runs only on a repository without them."
    if not (directory / ".git").exists() and (
        enclosing := next((p for p in directory.parents if (p / ".git").exists()), None)
    ):
        return (
            f"{directory} is inside the git repository at {enclosing}, and lc runs only at "
            "the top of a repository."
        )
    return None


def _can_ask_git(directory: Path) -> bool:
    """Whether git can be *run* here: check mode creates no directory, and
    a directory with no ``.git`` has no repository yet."""
    return directory.is_dir() and (directory / ".git").exists()


def mode(directory: Path) -> Literal["direct", "containerized"]:
    """Read which execution world this project declares.

    Derived, never configured: a ``[tool.lightcone.image]`` table in
    ``pyproject.toml`` *is* the escalation to containerized mode, and
    deleting it is the way back. Presence only — what the table means is
    :mod:`~lightcone.engine.image`'s question, asked by the verbs that
    consume it, so an invalid declaration refuses there with the line at
    fault rather than here with none.

    Args:
        directory: The project root.

    Returns:
        ``"containerized"`` if the table is declared, else ``"direct"`` —
        including for a directory with no ``pyproject.toml`` yet, which is
        what lets convergence scaffold one.

    Raises:
        ProjectError: If ``pyproject.toml`` is not valid TOML.
    """
    # image.py is the table's one reader; imported lazily because it
    # imports ProjectError from here.
    from lightcone.engine import image

    return "direct" if image._table(directory) is None else "containerized"


def env_dir(directory: Path) -> Path:
    """Locate the project environment for this project's mode.

    The one spelling of where the environment lives. Direct mode syncs
    ``.venv`` on the host; containerized mode syncs ``.lightcone/venv``
    *inside* the image, against the baked interpreter — so its symlinks
    dangle on the host, deliberately, and the host ``.venv`` (if any) is
    inert. Two directories, because sharing one means every sync flips it
    between worlds and breaks whichever side is not looking.

    Args:
        directory: The project root.

    Returns:
        The environment prefix for the current mode.
    """
    if mode(directory) == "containerized":
        return directory / ".lightcone" / "venv"
    return directory / ".venv"


def project_name(directory: Path) -> str:
    """Derive a project name from a directory name.

    Args:
        directory: The project root.

    Returns:
        A PEP 503-ish name, or ``analysis`` if nothing usable remains.
    """
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", directory.name).strip("-._").lower()
    return name or "analysis"


#: The repository, and what it carries of the environment. ``astra.yaml``
#: is deliberately not among them — a command can be probed in any uv
#: project, spec or no spec.
_DECLARED_FILES = (".git", "pyproject.toml", "uv.lock")

#: …plus the built environment. ``.venv`` is the one piece that is local
#: state rather than repository content, which is the whole difference
#: between the two questions below.
_ENVIRONMENT_FILES = (*_DECLARED_FILES, ".venv")


def declared_project(directory: Path | None = None) -> Path:
    """Take a directory as a project root, needing only what git carries.

    The weaker of the two questions: it asks whether the project is
    *declared*, not whether it is built. That is what the worker entry
    point needs — a clone holds the lock and no ``.venv``, and the worker
    converges the environment for itself a moment later.

    Args:
        directory: Defaults to the working directory.

    Returns:
        The resolved project root.

    Raises:
        ProjectError: If ``pyproject.toml`` or ``uv.lock`` is absent.
    """
    return _project_root(directory, _DECLARED_FILES)


def current_project(directory: Path | None = None) -> Path:
    """Take a directory as the project root, built environment and all.

    The question every verb that runs something asks, and the stronger of
    the two: a ``.venv`` that is not there is not something these callers
    are going to create. In containerized mode the host ``.venv`` is
    inert and never required — the environment those verbs enter is
    ``.lightcone/venv``, which their own converge creates inside the
    image, so only what the repository carries is asked for.

    Args:
        directory: Defaults to the working directory.

    Returns:
        The resolved project root.

    Raises:
        ProjectError: If any of the required environment is absent.
    """
    resolved = (directory or Path.cwd()).resolve()
    if mode(resolved) == "containerized":
        return _project_root(resolved, _DECLARED_FILES)
    return _project_root(resolved, _ENVIRONMENT_FILES)


def _project_root(directory: Path | None, required: Sequence[str]) -> Path:
    """Check *directory* against *required* and resolve it.

    There is no walk-up: the directory you are in is the directory that is
    used, or it is an error.

    Raises:
        ProjectError: If anything in *required* is absent, or the directory
            is not the top of a repository without submodules
            (:func:`_misplaced`). A directory with no project markers is
            the wrong *place*, while one that declares a project but lacks
            a piece of the environment is the right place, not yet
            converged.
    """
    directory = (directory or Path.cwd()).resolve()
    if not ((directory / "pyproject.toml").exists() or (directory / SPEC_FILENAME).exists()):
        raise ProjectError(
            f"{directory} is not a Lightcone project — `lc run` uses the "
            "directory it is invoked from, and there is no project here. "
            "cd to the root of one and try again."
        )
    if refusal := _misplaced(directory):
        raise ProjectError(refusal)
    if missing := [name for name in required if not (directory / name).exists()]:
        raise ProjectError(
            f"{directory} is a Lightcone project that has not been built yet "
            f"— missing {', '.join(missing)}. Run `lc init` here first."
        )
    return directory


# =============================================================================
# The external-tool seam
# =============================================================================


def _run(
    argv: list[str],
    *,
    cwd: Path,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """One seam for every external tool convergence invokes.

    Tests monkeypatch this, so the suite never shells out and every call is
    inspectable. Every git-annex command lc runs passes here, so here is
    where one is refused while :func:`require_git_annex` refuses.

    Run in *env*, :func:`child_env` unless given.
    """
    if argv != _ANNEX_VERSION and _git_command(argv) == "annex":
        require_git_annex()
    return subprocess.run(
        argv,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env=child_env() if env is None else env,
        input=stdin,
    )


def _git_command(argv: list[str]) -> str:
    """The command a git invocation runs: its first word that is neither an
    option nor the value of ``-c`` or ``-C``. Empty for any other tool."""
    if argv[0] != "git":
        return ""
    words = iter(argv[1:])
    for word in words:
        if word in ("-c", "-C"):
            next(words, None)
        elif not word.startswith("-"):
            return word
    return ""


#: The ambient ``UV_*`` variables :func:`child_env` keeps. Plumbing only —
#: where bytes come from and how fast, never *what* a sync installs: the
#: cache location (shared-filesystem hosts point it at scratch), network
#: timeouts and concurrency, TLS trust, air-gap mode, and index
#: credentials. Anything with install semantics (``UV_NO_BINARY``,
#: ``UV_PYTHON``, ``UV_INDEX_URL``, …) is dropped: the same settings are
#: hashed into ``env_version`` when a project declares them, so an ambient
#: spelling would steer a sync while every hash agrees nothing changed.
_UV_KEPT = frozenset(
    {
        "UV_CACHE_DIR",
        "UV_HTTP_TIMEOUT",
        "UV_REQUEST_TIMEOUT",
        "UV_CONCURRENT_BUILDS",
        "UV_CONCURRENT_DOWNLOADS",
        "UV_CONCURRENT_INSTALLS",
        "UV_NATIVE_TLS",
        "UV_INSECURE_HOST",
        "UV_OFFLINE",
        # How package content lands (hardlink/copy/symlink) — the same
        # line the install-settings hash draws: `link-mode` is not an
        # audited setting either.
        "UV_LINK_MODE",
        # The managed-interpreter store — the shared-filesystem story
        # `UV_CACHE_DIR` is kept for, and *which* interpreter is pinned
        # by `.python-version`, not by where its bytes live. There is no
        # project-level spelling for this one, so scrubbing it would
        # come with a remedy that does not exist.
        "UV_PYTHON_INSTALL_DIR",
        # Where the pinned interpreter downloads from, not which one.
        "UV_PYTHON_INSTALL_MIRROR",
        # Auth plumbing, the credentials family.
        "UV_KEYRING_PROVIDER",
        # uv's own recursion guard, set on every `uv run` child — lc
        # itself frequently *is* one. Dropping it disables the guard and
        # makes the scrub report uv's variable as the user's.
        "UV_RUN_RECURSION_DEPTH",
    }
)


def _uv_scrubbed(name: str) -> bool:
    """Decide whether one ambient variable is dropped by the UV scrub."""
    if not name.startswith("UV_"):
        return False
    # UV_INTERNAL__* is uv talking to its own children, never a setting.
    if name in _UV_KEPT or name.startswith("UV_INTERNAL__"):
        return False
    # Index credentials (UV_INDEX_<NAME>_USERNAME / _PASSWORD) are how a
    # private registry authenticates; the registry itself is the
    # project's `[tool.uv.index]` to declare.
    return not (
        name.startswith("UV_INDEX_") and name.endswith(("_USERNAME", "_PASSWORD"))
    )


#: Where apptainer keeps its cache, scratch and configuration: the
#: ``APPTAINER_*`` variables :func:`child_env` keeps, under both spellings.
#: Every other one is an option of apptainer's command line given another
#: way, and reaches whatever apptainer runs, ``--containall`` or not:
#: ``APPTAINER_BIND`` is ``--bind``, ``APPTAINER_NV`` is ``--nv``,
#: ``APPTAINER_OVERLAY`` is ``--overlay``, and ``APPTAINERENV_*`` puts a
#: variable in the container past ``--env``. A recipe could reach through
#: them what its record attests it never touched.
_APPTAINER_KEPT = frozenset(
    f"{spelling}_{setting}"
    for spelling in ("APPTAINER", "SINGULARITY")
    for setting in ("CACHEDIR", "TMPDIR", "CONFIGDIR")
)


def _apptainer_scrubbed(name: str) -> bool:
    """Decide whether one ambient variable is an apptainer option."""
    return name.startswith(("APPTAINER", "SINGULARITY")) and name not in _APPTAINER_KEPT


def child_env() -> dict[str, str]:
    """Build the environment external tools run in.

    Ours, minus ``VIRTUAL_ENV`` and minus every ``UV_*`` variable outside
    the :data:`_UV_KEPT` plumbing allowlist. Every uv invocation names its
    project explicitly, so an activated environment elsewhere is never
    what we mean — and an ambient install setting would change what a
    sync installs without moving ``env_version``, which is the identity
    hole the scrub closes.

    ``GIT_TERMINAL_PROMPT`` is off for every tool: nothing lc runs waits
    on anyone, so a credential git lacks is its refusal, never a prompt.
    git asks a program before its terminal, whatever that variable says:
    ``GIT_ASKPASS``, ``core.askPass``, then ``SSH_ASKPASS``, which a
    desktop session sets to a dialog (*measured*). An empty
    ``GIT_ASKPASS`` has it ask none of them (*measured*).
    And no apptainer option outside :data:`_APPTAINER_KEPT`: whatever
    apptainer runs is given what its command line says, and nothing else.

    Returns:
        The current environment without ``VIRTUAL_ENV``, scrubbed ``UV_*``
        or apptainer's options, and with git's prompts off.
    """
    return {
        **{
            k: v
            for k, v in os.environ.items()
            if k != "VIRTUAL_ENV" and not _uv_scrubbed(k) and not _apptainer_scrubbed(k)
        },
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
    }


def current_umask() -> int:
    """Read this process's file-creation mask, which only setting it reveals.

    Read where a run is launched, and handed to every recipe and probe it
    runs: compute runtimes start their Dask workers under ``077`` to keep
    their credentials private, and what a recipe writes into the project
    would otherwise come out of it unreadable by the group the project is
    shared with — and so would the annex objects made from it.

    Returns:
        The mask.
    """
    mask = os.umask(0o077)
    os.umask(mask)
    return mask


def uv_scrub_warning() -> str:
    """Compose the dropped-ambient-variables warning, once for every verb.

    A user whose ``UV_PYTHON`` or ``UV_INDEX_URL`` stopped steering uv
    deserves a pointer to why on *whichever* verb they hit first —
    ``lc init`` resolving against the wrong index fails with uv's raw
    error otherwise. One spelling here, and one predicate with
    :func:`child_env`, so the verbs cannot drift from each other or the
    report from the scrub. Empty variables steer nothing and are not
    reported.

    Returns:
        The warning, or ``""`` when nothing non-empty was dropped.
    """
    if dropped := sorted(k for k, v in os.environ.items() if v and _uv_scrubbed(k)):
        return (
            f"ignored ambient {', '.join(dropped)} — an install setting is "
            "the project's to declare (pyproject.toml), and an ambient one "
            "would steer uv without moving env_version"
        )
    return ""


def _check_call(
    argv: list[str], *, cwd: Path, env: dict[str, str] | None = None
) -> list[str]:
    """Run a tool, surfacing a nonzero exit as :class:`ProjectError`.

    Nothing convergence shells out to is allowed to fail silently: a
    broken lock, or a ``git init`` that didn't happen, would surface later
    as something far more confusing. Returns the tool's own warnings.
    """
    proc = _run(argv, cwd=cwd, env=env)
    if proc.returncode != 0:
        raise ProjectError(f"`{' '.join(argv)}` failed:\n{proc.stderr.strip()}")
    return tool_warnings(proc.stderr)


def tool_warnings(stderr: str) -> list[str]:
    """Lift a tool's warnings out of its progress output.

    uv interleaves warnings with progress, so relaying the whole stream
    would bury them under a line per installed package. A warning is a
    line starting ``warning:`` plus its continuations, which uv indents by
    at least two — one space is uv's own change list (`` + pkg==1.0``).

    The one that must reach the user: when the uv cache and the project
    are on different filesystems, uv silently falls back to copying every
    package, and nothing else would say so.

    Args:
        stderr: A tool's captured stderr.

    Returns:
        One entry per warning, continuations folded in.
    """
    found: list[str] = []
    for line in stderr.splitlines():
        if line.startswith("warning:"):
            found.append(line.removeprefix("warning:").strip())
        elif found and line.startswith(("  ", "\t")) and line.strip():
            found[-1] += " " + line.strip()
    return found


def _is_current(argv: list[str], *, directory: Path) -> bool:
    """Ask uv whether an artifact still agrees with its inputs.

    A nonzero exit is the answer "no", not a failure, so unlike
    :func:`_check_call` this never raises. Both probes are uv's own
    no-write verification (confirmed read-only against uv 0.12.3), so the
    answer is uv's rather than a heuristic of ours.
    """
    return _run(["uv", *argv, "--project", str(directory)], cwd=directory).returncode == 0


def _lock_is_current(directory: Path) -> bool:
    """Whether ``uv.lock`` still agrees with ``pyproject.toml``."""
    return _is_current(["lock", "--check"], directory=directory)


def _env_is_current(directory: Path) -> bool:
    """Whether ``.venv`` still satisfies ``uv.lock``.

    Set-level, not byte-level: uv catches packages the lock requires and
    the environment lacks, but not extras installed by hand. What bounds
    what a recipe can import is the sandbox, not this probe.
    """
    return _is_current(["sync", "--locked", "--exact", "--check"], directory=directory)


# --locked so a drifted lock is an error rather than a silent relock;
# --exact because a plain sync is additive, and because it is what puts the
# environment back in agreement with the lock after anything a run did to
# it; --compile-bytecode to pay compilation once here rather than on the
# first import of every run.
_SYNC_ARGS = ["sync", "--locked", "--exact", "--compile-bytecode"]


def _uv(c: _Converger, args: list[str], *, directory: Path) -> None:
    """Run uv against *directory*, recording anything it warns about.

    Every invocation carries an explicit ``--project``: uv's own walk-up
    discovery is never trusted. Nothing about linking or caching
    is overridden — uv's defaults already share package content between
    projects — and ``--system-site-packages`` is never used, since it would
    make packages outside the lock importable, which is what the
    environment model exists to prevent.
    """
    for warning in _check_call(["uv", *args, "--project", str(directory)], cwd=directory):
        c.warn(f"uv: {warning}")
