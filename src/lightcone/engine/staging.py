"""A pinned, private checkout shared by all tasks of one execution.

The project is the top of its repository, so a run's checkout is the
repository at the run's commit, under :data:`RUNS`. The driver alone
prepares it and talks to git-annex. Annex filters and hooks are disabled
in linked worktrees: otherwise git-annex populates them by copy and
rewrites their .git file. Exact keys come from the pinned commit, and
contentlocation names each object's file. A registered input can be read
directly from its archive on the shared filesystem. Other missing objects
are fetched once per requested key. The checkout links to the selected
files, granted individually by the execution boundary.

What a recipe reads at another commit of the project's history is placed
under :data:`plan.COMMITS` in the checkout, and only that: no recipe runs
on a commit's files, so nothing else of the commit is checked out. One of
another repository is given the same way, from lc's clone of that
repository (:func:`dataset.hold`) in the project's place. A probe's view
is given each file the analysis declares at another commit the same way,
from what this machine holds.

Each task keeps its claim, its outcome and its finished result in a folder
of its own (:func:`folder`). Fresh results stay there until the driver
stops waiting for tasks, outside every writable result directory, with
symlinks at their places for their readers, so a downstream recipe cannot
write through an input. Collection then renames each into the researcher's
tree and commits it, in graph order. A rename, because git-annex copies a
file that has a second link into its annex instead of keeping the file as
its object (measured); and at the end, because a rename takes the file from
under whatever still reads it.

A directory lock serializes collectors, not execution, and is made anew
for each result (:func:`collecting`): a check that the result's place is
as the run's commit had it, the rename and the commit. So a lock that
changes is a collector at work, which is waited for, and one that stays
the same was left by a collector that was killed: it is refused, before a
run starts as well (:func:`require_no_collector`), and removed by hand,
once its driver has stopped.

The driver decides, before any task runs, how each result it may make is
committed, and keeps those commit messages in the checkout
(:data:`MESSAGES`): what a run made is committed the same way whoever
collects it.

Successful runs remove their checkout. Interrupted or uncollected runs are
kept, locked in git, since an unreported worker may still be writing. We do
not guess liveness from a PID, elapsed time, or a reused allocation name:
the researcher says a run has stopped by collecting it (:func:`retained`),
which commits what its tasks finished and removes the checkout.
"""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING
from uuid import uuid4

from lightcone.engine import (
    container,
    content,
    dataset,
    environments,
    github,
    plan,
    project,
    sources,
)
from lightcone.engine.project import ProjectError

if TYPE_CHECKING:
    from astra.api import Commit

RUNS = ".lightcone/runs"

#: Where a run's tasks keep their claims, outcomes and results, from its root.
TASKS = ".lightcone/tasks"

#: The commit message of each result a run may make, by id, from its root.
MESSAGES = ".lightcone/messages.json"

#: The collectors' lock, a directory in the repository's git metadata: made
#: atomically on every filesystem, and no file of the working tree.
_LOCK = "lc-collecting"


@dataclass
class Stage:
    """One execution's tree and the repository it will collect into.

    Used as a context manager, it is removed on the way out unless it is
    :attr:`busy`: then an error keeps it, and says so.
    """

    project: Path
    root: Path
    commit: str
    branch: str
    #: A task may still be writing here, or it holds uncollected results.
    busy: bool = False

    def __enter__(self) -> Stage:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if not self.busy:
            self.close()
        elif isinstance(error, Exception):
            then = (
                f"`lc collect {self.root.name}` commits what they finished"
                if (self.root / MESSAGES).is_file() else "remove them"
            )
            raise ProjectError(
                f"{error}. Run files retained at {self.root}; once its tasks stop, {then}."
            ) from error

    def close(self) -> None:
        """Remove the checkout, once no task can still be using it.

        A checkout git could not remove stays where it is, for whoever
        closed it to say: its results are committed by then, and failing
        the run for a folder would lose the report of them.
        """
        dataset._git_ok(
            [*dataset.PLAIN, "worktree", "remove", "--force", "--force", str(self.root)],
            cwd=self.project,
        )


def fresh(root: Path) -> Path:
    """Name a folder of its own for one execution, under :data:`RUNS`.

    Args:
        root: The researcher's project root.

    Returns:
        A path nothing is at yet, for the caller to make.

    Raises:
        ProjectError: If git does not ignore :data:`RUNS`: what an execution
            puts there would count as the researcher's changes.
    """
    if dataset.ignore_rule(root, RUNS + "/") is None:
        raise ProjectError(".lightcone/runs/ must be ignored before execution; run `lc init`")
    base = root / RUNS
    base.mkdir(parents=True, exist_ok=True)
    # Stop uv's config discovery before it reaches the researcher's live tree.
    (base / "uv.toml").touch()
    return base / uuid4().hex


def take(root: Path, commit: str) -> Stage:
    """Make one detached checkout of the project's repository.

    Args:
        root: The researcher's project root.
        commit: The commit every recipe and record of this run uses.

    Returns:
        The private checkout. The caller owns its lifetime.
    """
    tree = fresh(root)
    branch = dataset._git(["rev-parse", "--symbolic-full-name", "HEAD"], cwd=root).strip()
    dataset._git(
        [*dataset.PLAIN, "worktree", "add", "-q", "--detach", "--lock", str(tree), commit],
        cwd=root,
    )
    return Stage(root, tree, commit, branch)


def retained(root: Path, run: str) -> Stage:
    """Take up a run's checkout that its driver left behind.

    Args:
        root: The researcher's project root.
        run: The checkout's name under :data:`RUNS`.

    Returns:
        The checkout, to be collected into the branch checked out now.

    Raises:
        ProjectError: If no run of that name is retained here.
    """
    tree = root / RUNS / run
    if not run or "/" in run or not (tree / MESSAGES).is_file():
        raise ProjectError(f"no run `{run}` is retained in {root / RUNS}")
    branch = dataset._git(["rev-parse", "--symbolic-full-name", "HEAD"], cwd=root).strip()
    return Stage(root, tree, dataset.head(tree), branch)


def prepare(
    stage: Stage,
    runtime: container.Runtime,
    environment: str,
    files: Iterable[plan.SourceFile],
) -> tuple[container.Runtime, list[str], dict[plan.SourceFile, sources.LocalFile]]:
    """Give a run's checkout what its recipes read, and its environment.

    The one sequence for whoever owns a run, the driver and the rerun
    entry point: both place the same files, and both say which could not
    be fetched.

    Args:
        stage: The run's checkout.
        runtime: The execution world, as resolved in the project.
        environment: The IRI of the run's environment.
        files: Each file a recipe of the run reads, at the commit that owns it.

    Returns:
        The runtime in the checkout, with its complete environment; what
        to tell the researcher: each file that could not be fetched, which
        the task that reads it then fails on, and what
        :func:`environments.prepare` warns of; and each registered file
        read in place, which the recipe verifies again when it opens it.
    """
    files = list(files)
    read: set[str] = set()
    trees: dict[Commit, set[str]] = {}
    for file in files:
        (read if file.commit is None else trees.setdefault(file.commit, set())).add(file.path)
    warnings, here = fill(stage, sorted(read))
    at = {}
    for commit, paths in trees.items():
        more, at[commit] = give(stage.project, stage.root, commit, sorted(paths))
        warnings += more
    in_place = {
        file: source for file in files
        if (source := (at[file.commit] if file.commit else here).get(file.path))
    }
    runtime, more = environments.prepare(
        stage.project, runtime.at(stage.root), environment, stage.root
    )
    return runtime, warnings + more, in_place


def fill(stage: Stage, paths: Sequence[str]) -> tuple[list[str], dict[str, sources.LocalFile]]:
    """Expose selected content using pinned annex keys and read-only symlink targets.

    Args:
        stage: The run's checkout.
        paths: Declared files to make readable, from the project root. Those
            whose objects this clone lacks are fetched, as ``lc fetch``
            fetches them: a copy a remote lost leaves git-annex's log, so
            the result is ``missing`` from then on, and made again.

    Returns:
        Fetch failures, for the driver to report while independent tasks
        run, and each registered file read in place, by path.
    """
    annexed = (
        dataset.annexed(stage.project, stage.commit) if dataset.is_annexed(stage.project) else {}
    )
    wanted = set(paths)
    needed = {path: key for path, key in annexed.items() if path in wanted}
    locations, warnings, in_place = _objects(stage.project, needed, by_key=False)
    for path in annexed:
        (stage.root / path).unlink(missing_ok=True)
        if path in needed and needed[path] in locations:
            (stage.root / path).symlink_to(locations[needed[path]])
    # Files another tool keeps are never mistaken for their pointers. A fetched
    # LFS file is admitted only if it matches the oid in the pinned pointer.
    for name in wanted - annexed.keys():
        here = stage.root / name
        there = stage.project / name
        if content.standin(here) == "Git LFS":
            oid = next((s.removeprefix("oid ") for s in here.read_text().splitlines()
                        if s.startswith("oid ")), "")
            if there.is_file() and content.digest_file(there)[0] == oid:
                here.unlink()
                here.symlink_to(there.resolve())
        elif not os.path.lexists(here) and there.is_file():
            here.parent.mkdir(parents=True, exist_ok=True)
            here.symlink_to(there.resolve())
    # Build backends may ask git for a version. These link substitutions are
    # execution plumbing, not edits to the commit they should describe.
    tracked = dataset._git([*dataset.PLAIN, "ls-files", "-z"], cwd=stage.root).split("\0")
    masked = sorted((wanted | annexed.keys()) & set(tracked))
    if masked:
        marked = project._run(
            ["git", *dataset.PLAIN, "update-index", "--assume-unchanged", "-z", "--stdin"],
            cwd=stage.root, stdin="".join(f"{path}\0" for path in masked),
        )
        if marked.returncode != 0:
            raise ProjectError(f"cannot prepare the checkout's index: {marked.stderr.strip()}")
    return warnings, in_place


def give(
    project: Path, root: Path, commit: Commit, paths: Sequence[str], *, fetch: bool = True,
) -> tuple[list[str], dict[str, sources.LocalFile]]:
    """Place the files a run reads at another commit where ASTRA names them.

    Under :data:`plan.COMMITS` in the checkout, and only those files: a file
    git-annex keeps is a symlink to its object, fetched by key into the
    project's annex, and one git keeps is written from the commit, the
    project's index untouched. A commit of another repository is given
    the same way from lc's clone of that repository, in the project's
    place, once it holds that commit (:func:`dataset.hold`): one that
    cannot be fetched holds back only what reads it.

    Args:
        project: The researcher's project.
        root: The run's checkout, or a probe's view.
        commit: A commit of the project's history, or of another
            repository.
        paths: The files read there, from the top of its tree.
        fetch: Whether to fetch what this machine lacks, and resolve each
            registered file now, as a run does. A probe does neither: it
            is given an object where a repository here holds it, and no
            other, and resolves a registered file as its command starts.

    Returns:
        Fetch failures, for the driver to report while independent tasks
        run, each naming another repository and its commit, without the
        credentials its address may carry; and each registered file read
        in place, by path.

    Raises:
        ProjectError: If git cannot write a file of it. ASTRA has read the
            commit and found each declared file there before a run starts.
    """
    tree = root / plan.COMMITS / commit.id
    home, of = project, ""
    if commit.repository:
        home = dataset.clone_of(project, commit.repository)
        of = f"{commit.repository} at {commit.id[:12]}: "
        if fetch:
            try:
                dataset.hold(project, commit.repository, commit.id, paths)
            except ProjectError as error:
                return [github.without_credentials(of + str(error))], {}
    named = (
        dataset.keys(home, [f"{commit.id}:{path}" for path in paths])
        if dataset.is_annexed(home) else {}
    )
    annexed = {path: key for path in paths if (key := named.get(f"{commit.id}:{path}"))}
    # By key: a path at another commit may name another key in the working tree.
    locations, warnings, in_place = _objects(home, annexed, by_key=True, fetch=fetch)
    for path, key in annexed.items():
        if key in locations:
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            (tree / path).symlink_to(locations[key])
    if kept := sorted(set(paths) - annexed.keys()):
        tree.mkdir(parents=True, exist_ok=True)
        # `restore` takes the index's lock even to leave the index alone (measured).
        written = dataset._run(
            [*dataset.PLAIN, "--literal-pathspecs", f"--work-tree={tree}", "restore",
             f"--source={commit.id}", "--worktree", "--pathspec-from-file=-",
             "--pathspec-file-nul"],
            cwd=home, stdin="".join(f"{path}\0" for path in kept),
        )  # fmt: skip
        if written.returncode != 0:
            raise ProjectError(f"git could not give {commit.id}'s files: {written.stderr.strip()}")
    return [github.without_credentials(of + warning) for warning in warnings], in_place


def _objects(
    root: Path, wanted: Mapping[str, str], *, by_key: bool, fetch: bool = True,
) -> tuple[dict[str, Path], list[str], dict[str, sources.LocalFile]]:
    """Locate pins for this revision. Only an explicit fetch transfers registered inputs.

    Args:
        root: The researcher's project.
        wanted: Each file, by path → its key.
        by_key: Fetch what is absent by key, not by its path in the working tree.
        fetch: Whether to fetch what this clone lacks and resolve each
            registered file, or, as a probe, to read what a repository
            beside the clone holds where it is and leave registered files
            to its command (``in_place``).

    Returns:
        Each key's file, a failure for each file not fetched, and each
        registered file read in place, by path.
    """
    keys = sorted(set(wanted.values()))
    warnings: list[str] = []
    local = sources.local_files(root, keys, warnings)
    locations: dict[str, Path] = {}
    absent = []
    for key, source in local.items():
        if source.external and not fetch:
            continue
        if source.external:
            try:
                locations[key] = source.resolve()
            except ProjectError as error:
                warnings.append(str(error))
        elif source.here is not None:
            locations[key] = source.here
        elif not fetch:
            with suppress(ProjectError):
                locations[key] = source.resolve()
        else:
            absent.append(key)
    in_place = {path: local[key] for path, key in wanted.items() if local[key].external}
    if absent and not by_key:
        missing = set(absent)
        paths = [path for path, key in wanted.items() if key in missing]
        failed = dataset.get(root, paths)
        warnings += [f"{path}: could not be fetched — {why}" for path, why in failed.items()]
    elif absent:
        for key, why in dataset.get(root, absent, by_key=True).items():
            warnings.append(f"could not fetch historical content {key}: {why}")
    locations.update(dataset.locations(root, absent))
    return locations, warnings, in_place


def folder(task: plan.Task) -> Path:
    """Where a task of a run keeps its claim, its outcome and its finished
    result: named by its id's hash, since an id is no file name."""
    return task.root / TASKS / hashlib.sha256(task.id.encode()).hexdigest()


def seal(task: plan.Task) -> None:
    """Keep a completed payload outside every recipe's writable result directory.

    Args:
        task: The completed result in the run tree, already hashed and recorded.
    """
    payload = folder(task) / "result"
    payload.parent.mkdir(parents=True, exist_ok=True)
    task.path.rename(payload)
    task.path.symlink_to(payload)


def _lock(root: Path) -> Path:
    """The directory whose making reserves collection into *root*'s repository."""
    return Path(dataset._git(["rev-parse", "--absolute-git-dir"], cwd=root).strip()) / _LOCK


def _held(lock: Path) -> tuple[int, int] | None:
    """Which making of the lock is there, if any: a collector makes it anew
    for each result."""
    try:
        status = lock.stat()
    except FileNotFoundError:
        return None
    return status.st_ino, status.st_mtime_ns


def require_no_collector(root: Path) -> None:
    """Refuse a run while a collector's lock stays in the repository.

    One that is the same for :data:`dataset._PATIENCE` seconds was left by
    a driver that was killed while it committed a result. Asked before
    anything runs: every result of the run would otherwise be made, and
    then refused its place.

    Args:
        root: The researcher's project root.

    Raises:
        ProjectError: If the lock is still there, unchanged.
    """
    lock = _lock(root)
    found = _held(lock)
    deadline = time.monotonic() + dataset._PATIENCE
    while found is not None and _held(lock) == found:
        if time.monotonic() >= deadline:
            raise ProjectError(
                f"another run holds the project's collection lock ({lock}), so nothing "
                "could be committed. Wait for it to end; if none is running, a run that "
                "was killed left that empty directory, and removing it is the remedy."
            )
        time.sleep(0.1)


@contextmanager
def collecting(stage: Stage, paths: Sequence[Path]) -> Iterator[None]:
    """Reserve collection for one result, and refuse a place changed since the run started.

    Args:
        stage: The execution to collect.
        paths: The result's destination paths, in the researcher's tree.

    Yields:
        With collection reserved and the destinations checked.

    Raises:
        ProjectError: A competing collector, changed history, or changed destination.
    """
    lock = _lock(stage.project)
    folder = lock.parent
    found = None
    deadline = time.monotonic() + dataset._PATIENCE
    while True:
        try:
            lock.mkdir()
            break
        except FileExistsError:
            if (now := _held(lock)) != found:
                # Another collector at work: its turn is not counted against it.
                found, deadline = now, time.monotonic() + dataset._PATIENCE
            elif time.monotonic() >= deadline:
                raise ProjectError(
                    f"another collector holds {lock}; results remain in {stage.root}. "
                    "If its driver has stopped, remove that empty lock directory."
                ) from None
            time.sleep(0.1)
    mine = _held(lock)
    try:
        branch = dataset._git(["rev-parse", "--symbolic-full-name", "HEAD"],
                              cwd=stage.project).strip()
        if branch != stage.branch or not dataset._git_ok(
            ["merge-base", "--is-ancestor", stage.commit, "HEAD"], cwd=stage.project,
        ):
            raise ProjectError("the project's branch changed or no longer holds the run's commit")
        if any((folder / name).exists() for name in (
            "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply",
        )):
            raise ProjectError("finish the merge, rebase or cherry-pick before collecting results")
        canonical = stage.project.resolve()
        if any(path.parent.resolve() != canonical / path.parent.relative_to(stage.project)
               for path in paths):
            raise ProjectError("a result destination has a symlinked parent; nothing was collected")
        names = [path.relative_to(stage.project).as_posix() for path in paths]
        changed = {path for _, path in dataset.status(stage.project, names, untracked_files=True)}
        changed.update(filter(None, dataset._git(
            ["--literal-pathspecs", "diff", "--name-only", "-z", stage.commit, "HEAD", "--",
             *names],
            cwd=stage.project,
        ).split("\0")))  # fmt: skip
        if changed:
            raise ProjectError(
                "result destinations changed during the run: " + ", ".join(sorted(changed))
            )
        yield
    finally:
        # Removed by hand while this collector was alive, the lock there
        # now is another's.
        if _held(lock) == mine:
            lock.rmdir()


@contextmanager
def collect(task: plan.Task, destination: plan.Task) -> Iterator[None]:
    """Move finished bytes for a save, returning them to staging if it fails.

    Args:
        task: The completed result in the run checkout.
        destination: The same task rooted in the researcher's tree.

    Yields:
        With the payload and records at their destinations, ready to commit.
    """
    moved: list[tuple[Path, Path]] = []
    try:
        # The sealed payload, by its place: the link to it is in a folder
        # that recipes write.
        for source, target in ((folder(task) / "result", destination.path),
                               (task.record_path, destination.record_path),
                               (task.code_path, destination.code_path)):
            target.parent.mkdir(parents=True, exist_ok=True)
            source.replace(target)
            moved.append((source, target))
        yield
    except BaseException:
        for source, target in reversed(moved):
            if target.is_file() and not target.is_symlink():
                target.replace(source)
        dataset.restore(destination.root, destination.pathspecs)
        raise
