"""The analysis, read as a graph of tasks.

What an analysis *means* is ASTRA's to say, in two answers:
``astra.api.resolve`` gives every result of the analysis, each with
where its bytes and its record go, what each entry of its output's
``inputs`` reads, and its command as it runs; ``astra.api.status`` says
how each result's record stands. Each names the commit it was read at,
and the two must agree. None of that is re-derived here, and every path
is already measured from the project root.

The planner looks up each resolved input or result by its ASTRA reference
and gives the task its file and revision alongside the working directory
and resource request. The checker's report is kept beside the
tasks, and :func:`classify` is what a run makes of each status in it.

Every result of the working tree is a task, whichever analysis it belongs
to: the project's or a sub-analysis it declares by path. Each such
analysis is inside the project's folder, so whatever a run reads or
writes of the working tree is there, and nowhere else. A result from a
commit is no task: it is read, never built, as its record at that commit
gives it. Whatever a recipe reads at another commit, of the project's own
history or of another repository, a run places under :data:`COMMITS`, and
ASTRA's command names it there. ASTRA enforces the repository boundary and
read-only commits, and reads another repository's commit from its own
cache. A verb that transfers bytes lets it fetch one the cache lacks,
running git itself, in lc's process (:func:`asking_astra`); every other
verb asks it offline.

Nothing here schedules anything. ASTRA lists each result after every
result it reads, and the graph keeps that order, which is all ``--check``
needs; at execution time ordering is Dask's job.
"""

from __future__ import annotations

import os
import posixpath
import threading
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, fields, is_dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from lightcone.engine import code, dataset, github, identity, project
from lightcone.engine.content import Digest
from lightcone.engine.project import SPEC_FILENAME, ProjectError

if TYPE_CHECKING:
    from astra.api import Commit, Place, ResolvedAnalysis, Result, Source, Status, StatusReport

#: A result's id, as ASTRA gives it — ``fit#baseline``, or ``fit`` for an
#: output built once; ``stage.fit#u1`` for a sub-analysis's result — which
#: is also its task's.
ResultId = str

#: Where a run places each file a recipe reads at another commit, from the
#: run's project root: ASTRA names it at ``<COMMITS>/<commit id>/<path>``,
#: its path in that commit.
COMMITS = ".lightcone/commits"

#: ASTRA's git reads lc's environment, which :func:`asking_astra` sets for
#: one question at a time: two threads asking at once would each put back
#: what the other set.
_ASKING = threading.Lock()

#: Of what ASTRA notes for an author, the two a run would silently live
#: with: an output nothing plans, and a command that runs code from outside
#: its analysis.
_NOTED = ("UNPLANNED_OUTPUT", "CODE_OUTSIDE_ANALYSIS")


@dataclass(frozen=True)
class SourceFile:
    """A repository-relative file selected for a recipe, at the revision that owns it."""

    path: str
    commit: Commit | None

    @property
    def qualified(self) -> str:
        """The project path, qualified by its revision for historical files."""
        return f"{self.commit.id}:{self.path}" if self.commit else self.path

    @property
    def run_path(self) -> str:
        """Where the recipe can read this file inside the run checkout."""
        return f"{COMMITS}/{self.commit.id}/{self.path}" if self.commit else self.path


@dataclass(frozen=True)
class Task:
    """One planned result: everything needed to make it."""

    #: The project root, which every place ASTRA gives is measured from.
    root: Path
    #: ASTRA's account of the result: its id, its place, what each entry
    #: of its output's ``inputs`` reads, and its command.
    result: Result
    #: The folder its recipe runs in: its output's analysis's.
    workdir: Path
    sources: tuple[tuple[Source, SourceFile], ...]
    #: Its output's type in the analysis, which says where its bytes are kept.
    output_type: str
    #: ASTRA's declaration; executor support is checked only when executing.
    resources: dict[str, Any] = field(default_factory=dict)

    def at(self, root: Path) -> Task:
        """Use ASTRA's same paths and command in another checkout.

        Args:
            root: The project root in that checkout.

        Returns:
            This task with its filesystem lookups rooted there.
        """
        return replace(self, root=root, workdir=root / self.workdir.relative_to(self.root))

    @cached_property
    def inputs(self) -> dict[str, Path]:
        """The file each entry reads in this checkout, at the path ASTRA rendered."""
        return {source.entry: self.root / file.run_path for source, file in self.sources}

    @property
    def id(self) -> ResultId:
        """The result's id, which is this task's."""
        return self.result.id

    @property
    def place(self) -> Place:
        """The single place ASTRA gives the result in its producer's folder."""
        place, = self.result.places
        return place

    @property
    def path(self) -> Path:
        """The result's file, at the place ASTRA gives it."""
        return self.root / self.place.file_path

    @property
    def record_path(self) -> Path:
        """Where ASTRA's record of the result goes."""
        return self.root / self.place.record_path

    @property
    def code_path(self) -> Path:
        """Where the code ledger of the result goes: the code its recipe ran."""
        return self.root / code.ledger_path(self.place.record_path)

    @property
    def name(self) -> str:
        """Its id without the universe, which a target may give instead:
        ``fit`` or ``stage.fit``."""
        return self.id.partition("#")[0]

    @property
    def command(self) -> str:
        """Its recipe's command as it runs: a shell command, run in
        :attr:`workdir`, which its paths are measured from."""
        assert self.result.command is not None  # ASTRA gives every working-tree result a command
        return self.result.command

    @property
    def produced_by(self) -> dict[str, ResultId]:
        """The entries of ``inputs`` another task produces, and which one."""
        return {s.entry: s.result for s in self.result.inputs if s.result is not None}

    @property
    def depends_on(self) -> tuple[ResultId, ...]:
        """The tasks that must be made first, deduplicated, in order."""
        return tuple(dict.fromkeys(self.produced_by.values()))

    def owns(self, path: Path) -> bool:
        """Whether *path* is one of this result's own files: its file, its
        record, or its code ledger.

        Nothing else a recipe writes beside its result is the result's:
        no output declares it, and no record names it.

        Args:
            path: A file, from the filesystem root.

        Returns:
            True for a file this result's run writes or replaces.
        """
        return path in (self.path, self.record_path, self.code_path)

    @property
    def pathspecs(self) -> list[str]:
        """Every file this result owns (:meth:`owns`), as git pathspecs
        taken to the letter.

        Never the parent directory: siblings share it, and under Dask they
        are in flight — ``git clean`` on it would delete a running task's
        bytes.
        """
        return [
            f":(literal){declared_path(self.root, path)}"
            for path in (self.path, self.record_path, self.code_path)
        ]


@dataclass(frozen=True)
class Graph:
    """Every task a run could make, each after the tasks it reads."""

    tasks: dict[ResultId, Task]
    #: ASTRA's checker's report when the graph was read: how each result
    #: stands and where its bytes are, and where each input's are. The
    #: state a run starts from.
    checked: StatusReport
    #: The file of each analysis read from the working tree, from the
    #: project root: what the commit a record names has to hold.
    specs: tuple[str, ...] = (SPEC_FILENAME,)
    #: Each declared input, including at a pinned revision, by the
    #: name a target gives it, its id, after its analysis's key where
    #: that is not the project's own (``catalog``, ``stage.catalog``) →
    #: ASTRA's ref for it, and its file from the project root.
    inputs: dict[str, tuple[str, SourceFile]] = field(default_factory=dict)
    #: What ASTRA notes about the analysis that a run would silently live
    #: with.
    notes: tuple[str, ...] = ()

    def closure(self, targets: list[ResultId]) -> Graph:
        """Narrow the graph to *targets* and what they depend on.

        Asking for a result asks for what it is made of; anything less
        runs a recipe against inputs that were never brought up to date.

        Args:
            targets: The ids of the results asked for.

        Returns:
            A graph holding *targets* plus their transitive dependencies,
            in the same order.
        """
        wanted: set[ResultId] = set()
        pending = list(targets)
        while pending:
            key = pending.pop()
            if key in wanted:
                continue
            wanted.add(key)
            # A result from a commit is read, never made: no task.
            pending.extend(dep for dep in self.tasks[key].depends_on if dep in self.tasks)
        return replace(self, tasks={k: t for k, t in self.tasks.items() if k in wanted})

    def resolve(self, targets: list[str]) -> list[ResultId]:
        """Turn what a user typed into result ids.

        Args:
            targets: Each a result's id (``fit#baseline``), or its name
                alone (``fit``) — matching it in every universe that
                builds it.

        Returns:
            The matching ids, in the order given.

        Raises:
            ProjectError: If a target matches nothing. Quietly making
                nothing is the least useful thing a build tool can do.
        """
        keys: list[ResultId] = []
        for target in targets:
            matched = [key for key, task in self.tasks.items() if target in (key, task.name)]
            if not matched:
                known = ", ".join(sorted(self.tasks)) or "none"
                raise ProjectError(f"no result matches `{target}`. Available: {known}")
            keys.extend(matched)
        return keys


# =============================================================================
# Building the graph
# =============================================================================


def inspect(
    root: Path, warnings: list[str], *, targets: Sequence[str] = (), enable_remotes: bool = False,
) -> tuple[Graph, str]:
    """Load the selected graph and the environment used to classify its results.

    Args:
        root: The project root.
        warnings: Receives lock advisories and notes from ASTRA.
        targets: Results to include with their dependencies. Empty selects every result.
        enable_remotes: Enable declared read remotes, and let ASTRA fetch
            another repository's commit its cache lacks, for a command that
            may transfer content.
    """
    scan = identity.scan_lock(root)
    if scan.refusals:
        raise ProjectError(
            "the lock has dependencies that cannot be audited, so a result's "
            "identity would not mean anything:\n  "
            + "\n  ".join(scan.refusals)
            + "\nPublish them, or vendor them into the project."
        )
    if scan.sdist_built:
        warnings.append(
            "built from source at sync time, so identity covers the sdist and "
            f"not the build of it: {', '.join(scan.sdist_built)}"
        )
    if scan.non_default_groups:
        warnings.append(
            "dependency groups outside uv's default set are installable states "
            f"the environment's identity does not distinguish: {', '.join(scan.non_default_groups)}"
        )
    if scan.machine_config:
        warnings.append(
            "machine-level uv configuration steers install settings underneath "
            "the project's own, and env_version cannot see it: "
            + "; ".join(scan.machine_config)
        )

    environment = identity.environment(root)
    if dataset.is_annexed(root):
        # Before ASTRA's checker reads the place of each result: a file
        # whose bytes are here, left as a stand-in, reads as one to fetch.
        dataset.populate(root)
        if enable_remotes:
            dataset.enable_store(root)
    graph = build(root, offline=not enable_remotes)
    warnings.extend(graph.notes)
    if targets:
        graph = graph.closure(graph.resolve(list(targets)))
    return graph, environment


def resolved(root: Path, *, offline: bool = True) -> ResolvedAnalysis:
    """Resolve the analysis, with what it reads at other commits.

    Args:
        root: The project root.
        offline: Read another repository's commit only from ASTRA's cache,
            as every verb but those that transfer bytes does.
    """
    from astra import api

    with asking_astra(root, offline=offline):
        return api.resolve(root, commits=COMMITS, offline=offline)


def checked(root: Path, *, offline: bool = True) -> tuple[ResolvedAnalysis, StatusReport]:
    """Resolve the analysis and ask ASTRA's checker about the same commit.

    Where the analysis declares another repository, what the checker says
    may name its address: it is taken without the credentials that address
    carries, so that nothing lc shows of it, a warning or
    ``lc status --json``, carries them.

    Args:
        root: The project root.
        offline: As :func:`resolved`.
    """
    from astra import api

    analysis = resolved(root, offline=offline)
    with asking_astra(root, offline=offline):
        report: StatusReport = api.status(root, offline=offline)
    if any(each.commit and each.commit.repository for each in analysis.analyses):
        report = _shown(report)
    if report.head != analysis.head:
        # The statuses are of another commit's results than the ones resolved.
        raise ProjectError(
            f"The repository moved from {analysis.head} to {report.head} while lc was "
            "reading the analysis. Run again."
        )
    return analysis, report


def _shown(value: Any) -> Any:
    """*value*, each string it holds without the credentials an address may
    carry: ASTRA's model, walked as its own ``to_json`` walks it."""
    if isinstance(value, str):
        return github.without_credentials(value)
    if is_dataclass(value) and not isinstance(value, type):
        return replace(value, **{each.name: _shown(getattr(value, each.name))
                                 for each in fields(value) if each.init})
    if isinstance(value, Mapping):
        return {key: _shown(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(_shown(item) for item in value)
    return value


def named_inputs(analysis: ResolvedAnalysis) -> dict[str, tuple[str, SourceFile]]:
    """Map the IDs accepted by fetch and shown by status to ASTRA's refs and files."""
    return {
        ".".join(filter(None, (each.key, item.ref.rpartition(".")[2]))):
            (item.ref, SourceFile(item.path, each.commit))
        for each in analysis.analyses for item in each.inputs
    }


def build(root: Path, *, offline: bool = True) -> Graph:
    """Read a project's analysis into a graph of tasks.

    Args:
        root: The project root.
        offline: As :func:`resolved`.

    Returns:
        One task per result of the working tree, each after the tasks it
        reads, with ASTRA's checker's report and the notes a run reports.

    Raises:
        ProjectError: If there is no analysis, ASTRA finds it invalid, or
            the repository moved between ASTRA's two answers.
    """
    analysis, report = checked(root, offline=offline)
    return Graph(
        tasks=tasks(root, analysis),
        checked=report,
        specs=tuple(
            posixpath.normpath(posixpath.join(each.folder, SPEC_FILENAME))
            for each in analysis.analyses
            if each.commit is None
        ),
        inputs=named_inputs(analysis),
        notes=tuple(note.message for note in analysis.notes if note.code in _NOTED),
    )


def tasks(root: Path, analysis: ResolvedAnalysis) -> dict[ResultId, Task]:
    """One task per result of the working tree an analysis builds, in ASTRA's order.

    Args:
        root: The project root, which every task is rooted at.
        analysis: ASTRA's resolution of the project.

    Returns:
        Each task, by its result's id.
    """
    outputs = {
        output.ref: (each.folder, output) for each in analysis.analyses for output in each.outputs
    }
    inputs = dict(named_inputs(analysis).values())
    result_files = {
        result.id: SourceFile(result.places[0].file_path, result.commit)
        for result in analysis.results
    }
    built: dict[ResultId, Task] = {}
    for result in analysis.results:
        if result.commit is not None:
            # A result from a commit is never built: what reads it reads it
            # as its record at that commit gives it (REBUILT_FROM_COMMIT).
            continue
        folder, output = outputs[result.output]
        sources = []
        for source in result.inputs:
            if source.input is not None:
                file = inputs[source.input]
            else:
                assert source.result is not None
                file = result_files[source.result]
            sources.append((source, file))
        built[result.id] = Task(
            root=root,
            result=result,
            workdir=root / folder,
            sources=tuple(sources),
            output_type=output.type,
            resources=(
                {k: v for k, v in asdict(output.resources).items() if v is not None}
                if output.resources
                else {}
            ),
        )
    return built


@contextmanager
def asking_astra(root: Path, *, offline: bool = True) -> Iterator[None]:
    """Turn what ASTRA raises about a project into a ``ProjectError``.

    One place, because every question lc puts to ASTRA can fail the same
    ways, and each must reach the user as the same clean refusal rather
    than as another package's traceback, without the credentials an
    address may carry.

    Offline, ASTRA reads another repository's commit only from its cache,
    and says one it lacks cannot be fetched: the refusal adds that
    ``lc fetch`` fetches it. Online, ASTRA fetches it, running git itself,
    in lc's process: for as long as it is asked, that git reaches a remote
    as every tool lc runs does (:func:`dataset.reaching`) and waits on no
    one (:func:`~lightcone.engine.project.child_env`). The environment is
    the process's: one thread asks at a time, and each variable set for
    ASTRA is put back afterwards.

    Args:
        root: The project root, for naming a missing analysis.
        offline: Whether ASTRA is asked offline (:func:`resolved`).

    Raises:
        ProjectError: If there is no analysis, ASTRA finds it invalid, or
            git or ASTRA's cache cannot be used.
    """
    from astra import api

    if not (root / SPEC_FILENAME).is_file():
        raise ProjectError(f"{root}: no {SPEC_FILENAME} — there is no analysis to materialize.")
    with nullcontext() if offline else _ASKING:
        given = {} if offline else {
            **{key: value for key, value in project.child_env().items()
               if os.environ.get(key) != value},
            **dataset.plain_env(os.environ, dataset.reaching(root)),
        }
        before = {key: os.environ.get(key) for key in given}
        os.environ.update(given)
        try:
            yield
        except api.InvalidAnalysisError as e:
            # In ASTRA's own words: one line per broken rule, placed in its file.
            listed = "\n".join(
                f"  {d.location.file}:{d.location.line or 0}:{d.location.column or 0} "
                f"{d.code} {d.message}"
                for d in e.report.diagnostics
                if d.level == "error"
            )
            # Offline, ASTRA says so on the project's own declaration of the
            # analysis a URL is on the way to: of that analysis, or of one it
            # leads to.
            if offline and any(
                d.code == "REMOTE_UNREACHABLE"
                and (d.location.pointer or "").rpartition("/")[0] == "/analyses"
                for d in e.report.diagnostics
            ):
                listed += "\nThis verb fetches nothing: `lc fetch` fetches that commit."
            raise ProjectError(
                f"{root / SPEC_FILENAME} does not validate, so there is nothing to materialize "
                f"from it:\n{github.without_credentials(listed)}"
            ) from e
        except (api.NoAnalysisError, api.GitError, api.CacheError, OSError) as e:
            raise ProjectError(github.without_credentials(str(e))) from e
        finally:
            for key, value in before.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def declared_path(root: Path, path: Path) -> str:
    """Name *path* the way the analysis declared it: from the project root.

    Deliberately **not** resolved. Every declared input under ``data/`` is
    an annex symlink, so resolving would name
    ``.git/annex/objects/SHA256E-…`` — the storage rather than the input,
    and a path no one can fetch.

    Args:
        root: The project root.
        path: A file of the project.

    Returns:
        A POSIX path, relative to *root*.
    """
    return path.relative_to(root).as_posix()


# =============================================================================
# How a result stands — one rule, and it is the only place the rule lives
# =============================================================================
#
# ASTRA's checker says what a result is: ``missing`` where it has no valid
# record, ``stale`` where something it is made from has changed since the
# commit its record names, ``unchanged`` otherwise, which lc calls ``ok``.
# A runner adds one state, ``behind``: ok, but made under another
# environment than the project's. Nothing about it is wrong — its record's commit recreates that
# environment — so it is reported, and remade only when a run asks.
#
# lc also calls ``stale`` a result whose place holds bytes that are neither
# its record's nor a stand-in for them (ASTRA's ``ABSENT_RESULT``): written
# over by hand, or never there. The checker keeps that apart from the
# state, as a warning about the bytes, since nothing the result is made
# from has changed. To whoever reads ``lc status`` the result there is not
# the one its recipe made, and no clone can fetch the one it did, so a run
# makes it again.
#
# Whether the bytes a clone lacks can be fetched is a runner's to say, and
# lc calls ``missing`` a result made, but whose bytes neither this clone
# nor any of its remotes holds (``remotes``): a run can only make it again.
# One a remote holds stands as it is. A run fetches it where a recipe reads
# it, and nowhere else: what is current needs no compute, only a transfer,
# which ``lc fetch`` makes.
#
# A result that is ``stale`` only through what it reads is ok again
# once each of those is made with the bytes its record gives, which only a
# task knows, once they are made (``read``).

#: Where a result stands: the checker's three states, its ``unchanged``
#: called ``ok``, and ``behind``.
State = Literal["ok", "behind", "stale", "missing"]


@dataclass(frozen=True)
class Verdict:
    """One result's state, and the sentence explaining it."""

    state: State
    #: Why, for every state but ``ok``.
    why: str = ""
    #: Stale only through what it reads, and nothing else wrong with it:
    #: made again with the bytes its record gives, those leave it standing.
    through_reads: bool = False

    def calls_for_a_remake(self, *, refresh: bool) -> bool:
        """Whether a run would make this result again.

        ``stale`` and ``missing`` always; any state when explicitly refreshed.

        Args:
            refresh: Whether the caller explicitly asked to remake this result.

        Returns:
            Whether to run the recipe.
        """
        return refresh or self.state in ("stale", "missing")


def classify(
    *,
    found: Status,
    environment: str,
    remotes: Sequence[str] | None = None,
    read: Mapping[str, Digest] | None = None,
    code_changed: Sequence[str] = (),
) -> Verdict:
    """Decide where a result stands, from what ASTRA's checker found of it.

    The driver and a task differ by one value here, never by logic:
    ``read``, which only a task knows. Without it the checker's
    ``stale_inputs`` are taken as they are.

    Args:
        found: What ASTRA's checker found of the result before the run.
        environment: The IRI of the project's environment as it now is.
        remotes: Where this clone lacks the bytes its record gives, the
            remotes that hold them (``dataset.holders``); none at all
            makes the result missing. None where nothing was asked: the
            bytes are here, or its place holds others.
        read: The bytes of each result this one reads, by entry of its
            output's ``inputs``, once a run has made or kept each of them.
        code_changed: The files of the result's code ledger not as its
            recipe ran them (:func:`code.changed`), which the driver finds.

    Returns:
        The state, with the reason for any but ``ok``.
    """
    broken = [diagnostic.message for diagnostic in found.why if diagnostic.level == "error"]
    absent = [diagnostic.message for diagnostic in found.why if diagnostic.code == "ABSENT_RESULT"]
    if found.state == "missing":
        return Verdict("missing", "; ".join(broken))
    record = found.record
    assert record is not None  # the checker gives one wherever a result is not missing
    if remotes is not None and not remotes:
        return Verdict("missing", dataset.NO_REMOTE)
    if read is not None:
        recorded = {
            item.entry: (item.content_hash, item.size) for item in record.generated_by.inputs
        }
        reads = [
            f"`{entry}` was remade with other bytes than this result read"
            for entry, digest in read.items()
            if recorded.get(entry) != digest
        ]
    else:
        reads = [f"`{entry}` has changed since this result read it" for entry in found.stale_inputs]
    ran = [f"the code `{name}` has changed since this result was made" for name in code_changed]
    if broken or reads or absent or ran:
        return Verdict(
            "stale",
            "; ".join(broken + ran + reads + absent),
            through_reads=not (broken or absent or ran),
        )
    if record.generated_by.environment.iri != environment:
        return Verdict("behind", "made under an earlier environment")
    return Verdict("ok")


@dataclass(frozen=True)
class Classified:
    """One task, and where its result stands before the run."""

    task: Task
    #: What ASTRA's checker found of the result.
    status: Status
    #: Where this clone lacks the bytes its record gives, the remotes that
    #: hold them; None where nothing was asked (`plan.classify`).
    remotes: tuple[str, ...] | None
    #: Where it stands. Where something upstream may be remade, as the
    #: checker found it: only the task, once that has been made, can say
    #: more.
    verdict: Verdict
    #: A task upstream of this one that may run, or empty.
    upstream: ResultId
    #: Whether this result was explicitly requested with ``--refresh``.
    refresh: bool
    #: The files of its code ledger not as its recipe ran them.
    code_changed: tuple[str, ...] = ()

    def may_run(self) -> bool:
        """Whether a run has to hand this task to a worker."""
        return bool(self.upstream) or self.verdict.calls_for_a_remake(refresh=self.refresh)

    def certain(self) -> bool:
        """Whether a run is sure to make this result again: nothing it
        makes first can leave it standing."""
        through = not self.refresh and self.verdict.through_reads and bool(self.upstream)
        return self.verdict.calls_for_a_remake(refresh=self.refresh) and not through


def classify_tasks(
    root: Path, graph: Graph, environment: str, *, refresh: Collection[ResultId] = (),
) -> list[Classified]:
    """Classify every task of *graph*, upstream first.

    The walk every mode shares, so there is one answer to "what is this
    result" and not one per verb: what ASTRA's checker found of each, and
    where git-annex finds the bytes this clone lacks, through the one
    rule. A result that reads one a run may remake may run too, whatever
    it is now: whether it stands once that is made is the task's to say.

    Args:
        root: The project root.
        graph: The tasks to classify, each after the tasks it reads.
        environment: The IRI of the project's environment.
        refresh: The results explicitly requested with ``--refresh``. Their
            dependencies are remade only where stale or missing.

    Returns:
        One entry per task, in the graph's order.

    Raises:
        ProjectError: If this clone lacks a result's bytes and git-annex
            is not set up in it, to say where they are.
    """
    # Asked once, of every result whose place holds a git-annex stand-in
    # for the bytes its record gives. Not of one whose place holds other
    # bytes: a run makes that again, whoever holds the recorded ones. Not
    # in a clone git-annex was never set up in either: asking would set it
    # up, without the rest of what `lc init` converges.
    away = {
        key: declared_path(root, task.path)
        for key, task in graph.tasks.items()
        if (found := graph.checked.statuses[key]).state != "missing"
        and found.bytes is not None
        and found.bytes.state == "absent"
        and found.bytes.kept_by == "git-annex"
        and not any(diagnostic.code == "ABSENT_RESULT" for diagnostic in found.why)
    }
    if away and not dataset.is_annexed(root):
        raise ProjectError(
            "git-annex is not set up in this clone, so lc cannot tell where the bytes of "
            "the results it lacks are — `lc init` sets it up."
        )
    held = dataset.holders(root, list(away.values()))
    refreshed = set(refresh)
    may_run: set[ResultId] = set()
    classified = []
    for key, task in graph.tasks.items():
        found = graph.checked.statuses[key]
        remotes = held.get(away[key]) if key in away else None
        ran = code.changed(root, task.code_path) if found.state == "unchanged" else ()
        entry = Classified(
            task,
            found,
            remotes,
            classify(found=found, environment=environment, remotes=remotes, code_changed=ran),
            next((dep for dep in task.depends_on if dep in may_run), ""),
            key in refreshed,
            ran,
        )
        if entry.may_run():
            may_run.add(key)
        classified.append(entry)
    return classified
