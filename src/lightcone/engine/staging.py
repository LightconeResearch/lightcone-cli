"""A pinned, private checkout shared by all tasks of one execution.

The project is the top of its repository, so a run's checkout is the
repository at the run's commit, under :data:`RUNS`. The driver alone
prepares it and talks to git-annex. Annex filters and hooks are disabled
in linked worktrees: otherwise git-annex populates them by copy and
rewrites their .git file. Exact keys come from the pinned commit, and
contentlocation names each object's file. Only requested objects are
fetched, once per key, into the project's annex. Declared paths are
symlinks to these objects, granted individually by the execution boundary.

What a recipe reads at another commit of the project's history is placed
under :data:`plan.COMMITS` in the checkout, and only that: no recipe runs
on a commit's files, so nothing else of the commit is checked out.

Each task keeps its claim, its outcome and its finished result in a folder
of its own (:func:`folder`). Fresh results stay there until every submitted
task reports, outside every writable result directory, with symlinks at
their places for their readers, so a downstream recipe cannot write
through an input. Collection then renames them into the researcher's
tree, with per-result commits in graph order. An optimistic check refuses
changed destinations; a short directory lock serializes collectors, not
execution. A crashed collector's lock must be removed only after its
driver has stopped.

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
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from uuid import uuid4

from lightcone.engine import content, dataset, plan, project
from lightcone.engine.project import ProjectError

RUNS = ".lightcone/runs"

#: Where a run's tasks keep their claims, outcomes and results, from its root.
TASKS = ".lightcone/tasks"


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
            raise ProjectError(
                f"{error}. Run files retained at {self.root}; remove only after its tasks stop."
            ) from error

    def close(self) -> None:
        """Remove the checkout only once no task can still be using it."""
        dataset._git([*dataset.PLAIN, "worktree", "remove", "--force", "--force", str(self.root)],
                     cwd=self.project)


def take(root: Path, commit: str) -> Stage:
    """Make one detached checkout of the project's repository.

    Args:
        root: The researcher's project root.
        commit: The commit every recipe and record of this run uses.

    Returns:
        The private checkout. The caller owns its lifetime.
    """
    if dataset.ignore_rule(root, RUNS + "/") is None:
        raise ProjectError(".lightcone/runs/ must be ignored before execution; run `lc init`")
    base = root / RUNS
    base.mkdir(parents=True, exist_ok=True)
    # Stop uv's config discovery before it reaches the researcher's live tree.
    (base / "uv.toml").touch()
    tree = base / uuid4().hex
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
    if not run or "/" in run or not (tree / ".git").is_file():
        raise ProjectError(f"no run `{run}` is retained in {root / RUNS}")
    branch = dataset._git(["rev-parse", "--symbolic-full-name", "HEAD"], cwd=root).strip()
    return Stage(root, tree, dataset.head(tree), branch)


def fill(stage: Stage, paths: Sequence[str], *, probe: bool = False) -> list[str]:
    """Expose selected content using pinned annex keys and read-only symlink targets.

    Args:
        stage: The run's checkout.
        paths: Declared files to make readable, from the project root.
        probe: Expose every annexed file whose content is here, and fetch
            nothing; otherwise absent objects of *paths* are fetched.

    Returns:
        Fetch failures, for the driver to report while independent tasks run.
    """
    annexed = (
        dataset.annexed(stage.project, stage.commit) if dataset.is_annexed(stage.project) else {}
    )
    wanted = set(paths) | (annexed.keys() if probe else set())
    locations, warnings = _objects(
        stage.project, {path: annexed[path] for path in wanted & annexed.keys()}, fetch=not probe
    )
    for path, key in annexed.items():
        here = stage.root / path
        here.unlink(missing_ok=True)
        if path in wanted and key in locations:
            here.symlink_to(locations[key])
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
    return warnings


def give(stage: Stage, commit: str, paths: Sequence[str]) -> list[str]:
    """Place the files a run reads at another commit where ASTRA names them.

    Under :data:`plan.COMMITS` in the checkout, and only those files: a file
    git-annex keeps is a symlink to its object, fetched by key into the
    project's annex, and one git keeps is written from the commit, the
    project's index untouched.

    Args:
        stage: The run's checkout.
        commit: A commit of the project's history.
        paths: The files read there, from the top of its tree.

    Returns:
        Fetch failures, for the driver to report while independent tasks run.

    Raises:
        ProjectError: If git cannot write a file of it. ASTRA has read the
            commit and found each declared file there before a run starts.
    """
    tree = stage.root / plan.COMMITS / commit
    named = (
        dataset.keys(stage.project, [f"{commit}:{path}" for path in paths])
        if dataset.is_annexed(stage.project) else {}
    )
    annexed = {path: key for path in paths if (key := named.get(f"{commit}:{path}"))}
    locations, warnings = _objects(
        stage.project, {f"{commit}:{path}": key for path, key in annexed.items()}, fetch=True
    )
    for path, key in annexed.items():
        if key in locations:
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            (tree / path).symlink_to(locations[key])
    if kept := sorted(set(paths) - annexed.keys()):
        tree.mkdir(parents=True, exist_ok=True)
        written = project._run(
            ["git", *dataset.PLAIN, "--literal-pathspecs", f"--work-tree={tree}", "restore",
             f"--source={commit}", "--worktree", "--pathspec-from-file=-", "--pathspec-file-nul"],
            cwd=stage.project, stdin="".join(f"{path}\0" for path in kept),
        )  # fmt: skip
        if written.returncode != 0:
            raise ProjectError(f"git could not give {commit}'s files: {written.stderr.strip()}")
    return warnings


def _objects(
    root: Path, wanted: Mapping[str, str], *, fetch: bool
) -> tuple[dict[str, Path], list[str]]:
    """Find the object of each file in the project's annex, fetching what is absent.

    Args:
        root: The researcher's project.
        wanted: Each file, as a failure names it → its key.
        fetch: Fetch absent objects; a probe fetches nothing.

    Returns:
        Each key's object file, and a failure for each file not fetched.
    """
    keys = sorted(set(wanted.values()))
    locations = dataset.locations(root, keys)
    warnings = []
    if fetch and (absent := [key for key in keys if key not in locations]):
        # Let get ask its configured remotes even if a log is out of date.
        got = project._run(
            ["git", *dataset.reaching(root), "annex", "get", "--json", "--batch-keys"],
            cwd=root, stdin="".join(f"{key}\n" for key in absent),
        )
        locations.update(dataset.locations(root, absent))
        if lost := [key for key in absent if key not in locations]:
            held = dataset.copies(root, lost)
            for key in lost:
                why = got.stderr.strip() or (
                    dataset.NO_REMOTE if not any(held.get(key, (False, frozenset())))
                    else "the known copies could not be fetched"
                )
                files = ", ".join(sorted(path for path, each in wanted.items() if each == key))
                warnings.append(f"{files}: could not be fetched — {why}")
    return locations, warnings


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


@contextmanager
def collecting(stage: Stage, paths: Sequence[Path]) -> Iterator[None]:
    """Serialize collection and refuse destinations changed since this run started.

    Args:
        stage: The execution to collect.
        paths: Destination paths, in the researcher's tree.

    Yields:
        With collection reserved and all destinations checked.

    Raises:
        ProjectError: A competing collector, changed history, or changed destination.
    """
    folder = Path(dataset._git(["rev-parse", "--absolute-git-dir"], cwd=stage.project).strip())
    lock = folder / "lc-collecting"
    deadline = time.monotonic() + dataset._PATIENCE
    while True:
        try:
            lock.mkdir()
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise ProjectError(
                    f"another collector holds {lock}; results remain in {stage.root}. "
                    "If its driver has stopped, remove that empty lock directory and retry."
                ) from None
            time.sleep(0.1)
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
        names = {path.relative_to(stage.project).as_posix() for path in paths}
        changed = {path for _, path in dataset.status(stage.project, untracked_files=True)}
        changed.update(dataset._git(
            ["diff", "--name-only", "-z", stage.commit, "HEAD"], cwd=stage.project,
        ).split("\0"))
        if conflicts := sorted(names & changed):
            raise ProjectError(
                "result destinations changed during the run: " + ", ".join(conflicts)
            )
        yield
    finally:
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
        for source, target in zip((task.path, task.record_path),
                                  (destination.path, destination.record_path), strict=True):
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = source.resolve() if source == task.path else source
            payload.replace(target)
            moved.append((payload, target))
        yield
    except BaseException:
        for source, target in reversed(moved):
            if target.is_file() and not target.is_symlink():
                target.replace(source)
        dataset.restore(destination.root, destination.pathspecs)
        raise


def probe_files(stage: Stage) -> list[Path]:
    """Expose local files and uncommitted work for a development probe, without downloads.

    Args:
        stage: The pinned base checkout.

    Returns:
        Exact file targets the probe needs granted outside the checkout.
    """
    # Keep locally fetched inputs of other tools available too. A probe must
    # still work while its analysis is missing or being repaired.
    from astra import api

    inputs: list[str] = []
    with suppress(ProjectError):
        with plan.asking_astra(stage.project):
            analysis = api.resolve(stage.project, offline=True)
        inputs = [declared.path for each in analysis.analyses if each.commit is None
                  for declared in each.inputs]
    fill(stage, inputs, probe=True)
    # Probes intentionally see edits. Links avoid copying large uncommitted data;
    # their targets are readable, never writable, under the normal boundary.
    for _, name in dataset.status(stage.project, untracked_files=True):
        source, target = stage.project / name, stage.root / name
        if target.is_file() or target.is_symlink():
            target.unlink()
        if source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(source.resolve())
    (stage.root / "results").mkdir(exist_ok=True)
    return [path.resolve() for path in stage.root.rglob("*")
            if path.is_symlink() and path.is_file()]
