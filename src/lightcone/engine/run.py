"""``lc run``: a command in the project's environment, on the project as it stands.

A probe reads the working tree, edits and all, and never a commit: it
needs no clean tree and no commit at all. What it adds to the tree is the
bytes of each annexed file this clone holds only a stand-in for, wherever
they are on this machine: in the clone's own annex, or in a repository
the clone has as a remote that is a folder here, such as a store on a
cluster's filesystem. git-annex says where (``contentlocation``, asked in
each). A registered file can also be read directly from its shared archive.
The local resolver checks each borrowed file as the command starts.
The probe reads it in place.

Without a container, the command runs in a *view* of the project
(:func:`view`): a folder under ``.lightcone/runs/`` holding a hard link to
each file git lists in the project, tracked or not, bar what it ignores.
A hard link is the file itself, so a program finds the same bytes from
its working directory and from its own location, and the boundary grants
the view, never the project. A stand-in is a link to its bytes instead,
and is left out where no repository on this machine holds them. A locked
file with its bytes is a relative link into the clone's annex, which
would lead nowhere from a view: the view links the object it leads to.
Where a hard link is refused, as across filesystems, the link is a
symlink, and the boundary grants what it leads to.

The command writes the view's ``results/``. A result already there is the
project's own file, so writing it in place writes the project's. Any
other regular file found there once the command reports, whatever its
exit status, is one it made, and is moved to the project's ``results/``.
A file it removed is still in the project. The view is then removed,
unless the command may still be running in it.

What the analysis declares at another commit, each file ``lc status
--files`` lists there, is in the view where a run gives it
(:func:`staging.give`), under ``.lightcone/commits/``, where this machine
holds its bytes: none is fetched. Of another repository, that is what lc's
clone of it holds, once ``lc fetch`` or a run brought it there; before,
nothing of it is shown. An analysis that does not validate shows none of
it, and the command runs all the same.

A container mounts this same view for registered files, or for what is
at another commit. Otherwise it mounts the project itself, with the bytes
of each stand-in mounted over it.

The environment and the boundary are those a recipe gets, so what a probe
is denied a recipe would be.
"""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from lightcone.engine import (
    container,
    content,
    dataset,
    environments,
    identity,
    plan,
    sandbox,
    sources,
    staging,
)
from lightcone.engine.execution_resources import TaskResources, worker_capacities
from lightcone.engine.project import (
    SPEC_FILENAME,
    ProjectError,
    current_umask,
    env_dir,
    require_uv,
    uv_prefix,
    uv_scrub_warning,
)

if TYPE_CHECKING:
    from astra.api import Commit

#: What ``OCIBackend.over`` takes.
Over = tuple[tuple[Path, Path], ...]


def probe(project: Path, command: Sequence[str], *, cluster_id: str) -> sandbox.Outcome:
    """Run a sandboxed command on one worker of the selected cluster.

    Args:
        project: The shared project root.
        command: Command argv; no implicit shell is opened.
        cluster_id: The name or immutable ID returned by ``lc compute launch``.

    Returns:
        The command's exit status, sandbox attestation and diagnostic notes.

    Raises:
        ProjectError: If the cluster or its workers cannot execute this project.
    """
    from lightcone.engine import compute
    from lightcone.engine.compute.output import call, forwarding

    require_uv()
    notes: list[str] = []
    with compute.connect(cluster_id) as client:
        resources = TaskResources().requirements(
            worker_capacities(client.scheduler_info()["workers"]), whole_worker=True,
        )
        runtime = container.runtime_for_run(project, build=False)
        use_gpus = resources.get("GPU", 0) > 0 and runtime.supports_gpus
        if resources.get("GPU", 0) > 0 and not use_gpus:
            notes.append(
                f"GPU access is not supported by {runtime.runtime}; this probe runs without GPUs"
            )
        held, places, readonly = sources.working_tree(project, notes)
        at = _at_commits(project, notes)

        def submit(runtime: container.Runtime, paths: list[Path], over: Over) -> sandbox.Outcome:
            with forwarding(client) as output:
                future = client.submit(
                    call, _probe, output.topic, "probe", runtime, paths, over, tuple(command),
                    use_gpus, readonly, current_umask(),
                    key=f"lc-{uuid4().hex}-probe", pure=False, resources=resources,
                )
                try:
                    outcome: sandbox.Outcome = future.result()
                except ProjectError:
                    raise
                except Exception as exc:
                    raise ProjectError(
                        f"cluster execution failed: {exc}. {compute.UNSTOPPED}"
                    ) from exc
                if not output.wait("probe"):
                    notes.append("remote output forwarding did not finish before its deadline")
            return outcome

        if runtime.mode == "containerized" and not readonly and not at:
            # The project itself is mounted: a folder of the probe's own
            # names its environment, for as long as the probe uses it.
            holder = staging.fresh(project)
            holder.mkdir()
            try:
                runtime, warnings = environments.prepare(
                    project, runtime, identity.environment(project), holder,
                )
                notes.extend(warnings)
                # A mount covers a file that is there. A locked stand-in is a link,
                # which a runtime follows into the annex to make the file it lacks.
                over = tuple((file, project / name) for name, file in held.items()
                             if file is not None and not (project / name).is_symlink())
                outcome = submit(runtime, [], over)
            finally:
                shutil.rmtree(holder, ignore_errors=True)
        else:
            with view(project, held, places) as shown:
                # By the repository each link leads into: lc's clone of another is
                # in the project's folder, and one grant for both would be the project.
                linked: dict[Path, list[str]] = {}
                for commit, paths in at.items():
                    given, registered = staging.give(project, shown.root, commit, paths,
                                                     fetch=False)
                    notes += [note for note in given if note not in notes]
                    tree = shown.root / plan.COMMITS / commit.id
                    home = (dataset.clone_of(project, commit.repository) if commit.repository
                            else project)
                    linked.setdefault(home, []).extend(
                        os.path.realpath(tree / path) for path in paths
                        if (tree / path).is_symlink()
                    )
                    readonly.update({f"{plan.COMMITS}/{commit.id}/{path}": source
                                     for path, source in registered.items()})
                for home, links in linked.items():
                    shown.read += _granted(links, places if home == project
                                           else [home.resolve(), *dataset.beside(home)])
                runtime, warnings = environments.prepare(
                    project, replace(runtime, root=shown.root, env_dir=env_dir(shown.root)),
                    identity.environment(shown.root), shown.root,
                )
                notes.extend(warnings)
                shown.busy = True
                outcome = submit(runtime, shown.read, ())
                shown.collect()
                shown.busy = False
    if warning := uv_scrub_warning():
        notes.append(warning)
    return replace(outcome, notes=(*notes, *outcome.notes))


def _at_commits(project: Path, notes: list[str]) -> dict[Commit, list[str]]:
    """What the analysis declares at other commits, by commit: each input
    declared there and each result read from there, as ``lc status
    --files`` lists them, so that a probe reads what ``lc fetch`` brought.

    Whatever its record says, as a file of the working tree is: a probe
    shows what is here, and ``lc status`` says what stands. A result never
    made at its commit has no file there, and is left out. A commit of
    another repository is asked of lc's clone of it: one that clone does
    not hold yet is left out, as a probe fetches nothing. An analysis that
    cannot be read gives nothing, and the note says why.
    """
    if not (project / SPEC_FILENAME).is_file():
        return {}
    try:
        analysis = plan.resolved(project)
    except ProjectError as error:
        notes.append(f"nothing at another commit is shown: {error}")
        return {}
    files = [file for _, file in plan.named_inputs(analysis).values()] + [
        plan.SourceFile(result.places[0].file_path, result.commit) for result in analysis.results
    ]
    refs = list(dict.fromkeys(
        (file.commit, file.path) for file in files if file.commit is not None
    ))
    trees: dict[Commit, list[str]] = {}
    for repository in dict.fromkeys(commit.repository for commit, _ in refs):
        home = dataset.clone_of(project, repository) if repository else project
        if not (home / ".git").exists():
            continue
        asked = [(commit, path) for commit, path in refs if commit.repository == repository]
        found = dataset._git(
            ["cat-file", "--batch-check=%(objectname)"], cwd=home,
            stdin="".join(f"{commit.id}:{path}\n" for commit, path in asked),
        )
        for (commit, path), line in zip(asked, found.splitlines(), strict=True):
            if not line.endswith(" missing"):
                trees.setdefault(commit, []).append(path)
    return trees


def _probe(
    runtime: container.Runtime, paths: list[Path], over: Over, command: tuple[str, ...],
    use_gpus: bool, readonly: Mapping[str, sources.LocalFile], umask: int,
    *, output: Callable[[str, bytes], None],
) -> sandbox.Outcome:
    """Execute the prepared probe under the launcher's file-creation mask, as a
    recipe is; the driver alone converges its environment."""
    paths = list(paths)
    notes = []
    for name, source in readonly.items():
        # A Dask retry reuses this view, including links from the previous attempt.
        link = runtime.root / name
        try:
            target = source.resolve()
        except ProjectError as error:
            link.unlink(missing_ok=True)
            notes.append(f"{name} is unavailable in this probe: {error}")
            continue
        # The private view only grants the resolved file, even inside writable results/.
        link.parent.mkdir(parents=True, exist_ok=True)
        if not (link.is_symlink() and Path(os.readlink(link)) == target):
            link.unlink(missing_ok=True)
            link.symlink_to(target)
        paths.append(target)
    built = container.policy_for(runtime, paths, use_gpus=use_gpus)
    with sandbox.scope(built) as policy:
        outcome = sandbox.run(
            container.backend(runtime, workdir=runtime.root, umask=umask, over=over), policy,
            command, cwd=runtime.root, prefix=uv_prefix(runtime.root), env=runtime.env,
            output=output, umask=umask,
        )
    return replace(outcome, notes=(*notes, *outcome.notes))


@dataclass
class View:
    """A folder that shows the project as it stands, made by :func:`view`."""

    project: Path
    root: Path
    #: What its symlinks lead to, for the boundary to grant beside it.
    read: list[Path] = field(default_factory=list)
    #: The files its ``results/`` held when it was made, by inode.
    given: frozenset[int] = frozenset()
    #: The command may still be running in it, or it holds what the command made.
    busy: bool = False

    def collect(self) -> None:
        """Move what the command made in ``results/`` to the project's.

        A file the view was given is the project's own, or a stand-in's
        bytes: whatever was written to it is already where it belongs.
        """
        for path in list((self.root / "results").rglob("*")):
            status = path.lstat()
            if stat.S_ISREG(status.st_mode) and status.st_ino not in self.given:
                target = self.project / path.relative_to(self.root)
                target.parent.mkdir(parents=True, exist_ok=True)
                # Across filesystems a move is a copy, and the file it would
                # write may be a committed result: its object in the annex.
                target.unlink(missing_ok=True)
                shutil.move(path, target)


def _granted(linked: Sequence[str], places: Sequence[Path]) -> list[Path]:
    """What the boundary grants for links to *linked*: one folder or file
    of each place they lead into, so that a tree of any size is a few
    grants (Landlock's policy travels as one argument)."""
    return [
        Path(os.path.commonpath(group))
        for within in (os.path.join(each, "") for each in places)
        if (group := [path for path in linked if path.startswith(within)])
    ]


@contextmanager
def view(
    project: Path, held: Mapping[str, Path | None], places: Sequence[Path],
) -> Iterator[View]:
    """Make a view of the project, and remove it once nothing uses it.

    Args:
        project: The project root.
        held: Each stand-in of the working tree → the file that holds its
            bytes, resolved, or None.
        places: The project and the repositories beside it. A symlink of
            the view leads into one of them, and what the view names to
            grant is one folder or file of each, so that a tree of any
            size is a few grants.

    Yields:
        The view. Left :attr:`View.busy`, it is kept, and an error says so.
    """
    shown = View(project, staging.fresh(project))
    try:
        listed = dataset._git(
            ["ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=project,
        )
        # Plain strings from here: a tree is tens of thousands of files.
        linked: list[str] = []
        given: set[int] = set()
        folders: set[str] = set()
        for name in dict.fromkeys(filter(None, listed.split("\0"))):
            source = os.path.join(project, name)
            if name in held:
                # A stand-in: its bytes, or nothing where no repository here has them.
                if (found := held[name]) is None:
                    continue
                source = str(found)
            elif content.locked(source) and os.path.exists(source):
                # A locked file is a relative link into the clone's annex,
                # which leads nowhere from here: the object it leads to.
                source = os.path.realpath(source)
            elif not os.path.lexists(source):
                # A file git lists that the tree no longer has.
                continue
            place = os.path.join(shown.root, name)
            if (folder := os.path.dirname(place)) not in folders:
                os.makedirs(folder, exist_ok=True)
                folders.add(folder)
            try:
                os.link(source, place, follow_symlinks=False)
            except OSError:
                os.symlink(source, place)
                linked.append(source if name in held else os.path.realpath(source))
            else:
                if name.startswith("results/"):
                    given.add(os.lstat(place).st_ino)
        os.makedirs(os.path.join(shown.root, "results"), exist_ok=True)
        shown.read = _granted(linked, places)
        shown.given = frozenset(given)
        yield shown
    except Exception as error:
        if not shown.busy:
            raise
        raise ProjectError(
            f"{error}. The probe's folder is kept at {shown.root}; remove it once its "
            "command has stopped."
        ) from error
    finally:
        if not shown.busy:
            shutil.rmtree(shown.root, ignore_errors=True)
