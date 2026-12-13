"""Make the selected ASTRA results and inputs available to a reader.

Selection follows the shared project plan. A registered file verified where it is,
and a file at another commit whose object the clone holds, satisfy a request in place.
Git-annex brings the rest into the clone, by project path or historical key, even from
a repository beside it: otherwise the working tree would keep its stand-in. A named
input of another repository is fetched the same way into lc's clone of that repository.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from lightcone.engine import dataset, plan, project, sources
from lightcone.engine.project import ProjectError


@dataclass
class FetchReport:
    """Availability and transfer outcomes for the selected inputs and results."""

    #: Each result or input whose bytes it fetched, by id.
    fetched: list[str] = field(default_factory=list)
    #: Those whose bytes this clone already held.
    present: list[str] = field(default_factory=list)
    #: Verified local sources that can be read without transferring content.
    in_place: list[str] = field(default_factory=list)
    #: Results that are stale or missing, so not fetched: a run makes them
    #: again — id → state.
    left: dict[str, str] = field(default_factory=dict)
    #: Not fetched — id → why.
    failed: dict[str, str] = field(default_factory=dict)
    #: Which of the ids above are inputs': the ones a target named.
    inputs: list[str] = field(default_factory=list)
    #: The lock scan's prose, and what ASTRA notes for the author.
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Whether each requested transfer succeeded."""
        return not self.failed

    def as_dict(self) -> dict[str, Any]:
        """Return the report as JSON-ready data.

        Returns:
            Every field, with ``ok`` first.
        """
        return {"ok": self.ok, **asdict(self)}


def fetch(root: Path, targets: Sequence[str]) -> FetchReport:
    """Make current results and named inputs readable, fetching any missing bytes.

    A named input uses the file at its declared revision; one of another
    repository is fetched into lc's clone of that repository, which holds
    its commit (:func:`dataset.holding`). A selected result is
    eligible when its recorded state is current or behind. A registered file
    is read in place from a verified mount; git-annex brings anything else
    this clone lacks into it.

    Args:
        root: The project root.
        targets: Each a result's id, an output's for its result in every
            universe, or an input's; empty means every result. Only
            these: what they read is not fetched with them, as a run
            would make it.

    Returns:
        What was fetched, what was already here, and what was not fetched,
        and why.

    Raises:
        ProjectError: If git-annex is not installed, or not set up in a
            clone that lacks a result's bytes, the analysis or the lock
            cannot be read, or a target matches nothing.
    """
    project.require_git_annex()
    report = FetchReport()
    graph, environment = plan.inspect(root, report.warnings, enable_remotes=True)
    # ASTRA refuses an analysis in which an input and an output share an
    # id (`AMBIGUOUS_ID`), so a target names one or the other.
    named = {name for key, task in graph.tasks.items() for name in (key, task.name)}
    for target in targets:
        if target not in graph.inputs and target not in named:
            raise ProjectError(
                f"no result or input matches `{target}`. Results: "
                f"{', '.join(sorted(graph.tasks)) or 'none'}. Inputs: "
                f"{', '.join(sorted(graph.inputs)) or 'none'}."
            )
    report.inputs = [target for target in dict.fromkeys(targets) if target in graph.inputs]
    results = [target for target in targets if target not in graph.inputs]
    asked = set(graph.resolve(results)) if targets else set(graph.tasks)
    wanted: dict[plan.SourceFile, list[str]] = {}
    local: dict[plan.SourceFile, list[str]] = {}
    present_results = []
    # Another repository's, by its address and commit: what is here, and what is not.
    theirs: dict[tuple[str, str], tuple[dict[plan.SourceFile, list[str]],
                                        dict[plan.SourceFile, list[str]]]] = {}
    for name in report.inputs:
        ref, file = graph.inputs[name]
        kept = graph.checked.inputs.get(ref)
        here, absent = local, wanted
        if file.commit and file.commit.repository:
            here, absent = theirs.setdefault((file.commit.repository, file.commit.id), ({}, {}))
        if kept is None or kept.state == "present":
            here.setdefault(file, []).append(name)
        elif kept.kept_by != "git-annex":
            report.failed[name] = f"its bytes are kept by {kept.kept_by}, not git-annex"
        else:
            absent.setdefault(file, []).append(name)
    for found in plan.classify_tasks(root, graph, environment):
        name, held = found.task.id, found.status.bytes
        if name not in asked:
            continue
        if found.verdict.state in ("stale", "missing"):
            report.left[name] = found.verdict.state
        elif held is None or held.state == "present":
            present_results.append(name)
        elif held.kept_by != "git-annex":
            report.failed[name] = f"its bytes are kept by {held.kept_by}, not git-annex"
        else:
            file = plan.SourceFile(found.task.place.file_path, None)
            wanted.setdefault(file, []).append(name)

    _retrieve(root, local, wanted, report)
    for (url, commit), (here, absent) in theirs.items():
        try:
            clone = dataset.holding(root, url, commit, [file.path for file in (*here, *absent)])
        except ProjectError as error:
            report.failed.update(dict.fromkeys(
                (name for names in (*here.values(), *absent.values()) for name in names),
                f"{url} at {commit[:12]}: {error}",
            ))
        else:
            _retrieve(clone, here, absent, report)
    report.present.extend(present_results)
    return report


def _retrieve(
    root: Path, local: dict[plan.SourceFile, list[str]], wanted: dict[plan.SourceFile, list[str]],
    report: FetchReport,
) -> None:
    """Resolve the selected files in place, then ask git-annex for the remaining ones."""
    refs = {file: file.qualified if file.commit else f":{file.path}" for file in (*local, *wanted)}
    annex = bool(refs) and dataset.is_annexed(root)
    if wanted and not annex:
        raise ProjectError(
            "git-annex is not set up in this clone, so nothing can be fetched into it — "
            "`lc init` sets it up."
        )
    indexed = dataset.keys(root, list(refs.values())) if annex else {}
    keys = {file: indexed[ref] for file, ref in refs.items() if ref in indexed}
    available = sources.local_files(root, keys.values(), report.warnings)
    for file, names in local.items():
        source = available.get(keys.get(file, ""))
        if source and file.commit:
            wanted[file] = names
            continue
        if source and source.external:
            try:
                replace(source, candidates=(root / file.path,)).resolve()
            except ProjectError:
                wanted[file] = names
                continue
        report.present.extend(names)

    for file, names in list(wanted.items()):
        source = available.get(keys.get(file, ""))
        # Read in place: a registered file where it is, or a file at another
        # commit whose object this clone holds. Anything else git-annex
        # brings into the clone, even from a repository beside it, or the
        # working tree would keep its stand-in.
        if source is not None and not source.external and file.commit and source.here:
            source = replace(source, candidates=(source.here,))
        elif source is not None and not source.external:
            source = None
        if source is not None:
            try:
                source.resolve(verify_object=True)
            except ProjectError:
                continue
            report.in_place.extend(names)
            del wanted[file]

    failed = dataset.get(root, [file.path for file in wanted if not file.commit])
    older = dict.fromkeys(keys[file] for file in wanted if file.commit and file in keys)
    by_key = dataset.get(root, list(older), by_key=True)
    for file, names in wanted.items():
        key = keys.get(file, "")
        source = available.get(key)
        if file.commit:
            why = by_key.get(key, "") if key else f"no git-annex key at {file.qualified}"
        else:
            why = failed.get(file.path, "")
        if not why and source and source.here is not None:
            # get can succeed immediately on an existing object that failed local verification.
            try:
                replace(source, candidates=(source.here,)).resolve(verify_object=True)
            except ProjectError as error:
                why = str(error)
        for name in names:
            if not why:
                report.fetched.append(name)
            elif why == dataset.NO_REMOTE and name not in report.inputs:
                report.failed[name] = (
                    f"{why}, and it is missing now — `lc materialize` makes it again"
                )
            else:
                report.failed[name] = f"{key}: {why}" if source and source.external else why
